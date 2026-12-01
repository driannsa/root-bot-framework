"""The plugin contract and its bookkeeping (Std section 4, ADR-009).

A plugin is a plain object with ``name``, ``version``,
``api_version``, ``requires_framework``, ``dependencies`` and two
async lifecycle methods, ``setup(ctx)`` and ``teardown(ctx)``. The
contract is a Protocol, not a base class: the framework's other
extension points (``SettingsStore``, the voice protocols, ``Clock``)
are Protocols too, and a plugin author should not have to inherit
from the framework to extend it.

``setup`` and ``teardown`` are **async-only** and receive a
:class:`PluginContext`, a narrow facade over the Bot's public API:
a plugin registers commands, event handlers, middleware and hooks
through it, sends messages through it, and spawns background tasks
through it. It never sees the Bot itself, the Root adapter, other
plugins, or the load/unload/shutdown machinery. Everything
registered or spawned through the context is attributed to the
plugin and is removed or cancelled when the plugin unloads.

``PLUGIN_API_VERSION`` versions this contract (the Protocol shape,
the PluginContext surface, the attribution semantics), separately
from the framework's release version. A plugin declares the API
version it was written against as ``api_version``; the loader
refuses a mismatch. ADR-009 defines what bumps the number.
``requires_framework`` is a PEP 440 specifier over the framework's
release version, evaluated with the ``packaging`` library.

Plugins are **trusted operator code** (ADR-009): they are enabled
explicitly by the operator, they run unsandboxed in the bot's
process, and the framework never downloads or executes remote
code. A plugin module is named by a dotted path the operator put
in config; the loader imports exactly that, nothing else.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import re
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from enum import StrEnum
from types import ModuleType
from typing import (
    TYPE_CHECKING,
    Any,
    Protocol,
    TypeVar,
    cast,
    overload,
    runtime_checkable,
)
from urllib.parse import urlparse

from packaging.specifiers import InvalidSpecifier, SpecifierSet

from rootbot.core.models import Channel, Message, VoiceMember
from rootbot.core.text import sanitize_mentions, split_message
from rootbot.diagnostics import SetupError, entry_for_id
from rootbot.errors import (
    PluginError,
    PluginNotLoadedError,
    PluginTimeoutError,
    PluginVersionError,
    VoiceBusyError,
    VoiceJoinError,
    VoicePlaybackError,
)
from rootbot.logging import get_logger
from rootbot.voice.fetch import FetchPipe, FetchPolicy, validate_url_syntax
from rootbot.voice.session import FinishReason, PlaybackState, VoiceEvent, VoicePlayer

if TYPE_CHECKING:
    import logging

    from rootbot.clock import Clock
    from rootbot.community_settings import CommunitySettings
    from rootbot.core.bot import (
        Bot,
        BotPermissionCheck,
        Command,
        HandlerFn,
        HookFn,
        PermissionCheck,
    )
    from rootbot.core.middleware import Middleware

__all__ = [
    "MAX_VOICE_CHANNEL_SCAN",
    "PLUGIN_API_VERSION",
    "Plugin",
    "PluginContext",
    "PluginInfo",
    "PluginState",
    "PluginStorage",
    "VoiceConnection",
    "VoiceFacade",
]

log = get_logger("rootbot.plugins")

# The plugin contract's own version (ADR-009). Bump it when the
# contract changes in a way existing plugins cannot absorb: a
# PluginContext member removed or renamed, the setup/teardown
# signatures changed, attribution semantics changed. Additive,
# optional members and new error types do not bump it.
PLUGIN_API_VERSION = 1

# The bound on VoiceFacade.find_member's scan (pre-release item 3):
# a follow-me lookup checks at most this many voice channels in a
# community, so its cost stays proportional to a constant, not to
# however many voice channels a community happens to have.
MAX_VOICE_CHANNEL_SCAN = 64

# A plugin name is a slug: lowercase letters and digits in segments
# joined by single hyphens or underscores ("music", "mod-tools",
# "dice_roller"). It keys owner commands, dependency declarations
# and per-community settings, so it must stay safe to type and to
# store: no path separators, no dots, no uppercase.
SLUG_RE = re.compile(r"^[a-z0-9]+(?:[-_][a-z0-9]+)*$")


class PluginState(StrEnum):
    """Where a plugin record sits in its lifecycle.

    ``LOADING`` is transient (setup is running). ``LOADED`` plugins
    dispatch normally. ``FAILED`` plugins registered nothing: the
    record stays so the failure (and its ``error``) stays visible,
    and so a later reload can retry. An unloaded plugin has no
    record at all, so there is no ``UNLOADED`` state.
    """

    LOADING = "loading"
    LOADED = "loaded"
    FAILED = "failed"


@runtime_checkable
class Plugin(Protocol):
    """The plugin contract (T6.1, contract v2).

    ``name`` is the plugin's identity: a slug (see ``SLUG_RE``),
    unique per bot, used by the owner ``reload`` command, by
    dependency declarations and by per-community
    ``disabled_plugins`` settings. ``version`` is the plugin's own
    version, shown in diagnostics. ``api_version`` is required and
    must equal ``PLUGIN_API_VERSION``. ``requires_framework`` is
    required and is a PEP 440 specifier over ``rootbot.__version__``
    (``">=0.2,<0.3"`` is the typical shape); an empty string is
    rejected. ``dependencies`` names other plugins that must be
    loaded first.

    ``setup`` registers everything through the PluginContext it is
    handed. ``teardown`` releases whatever registrations cannot:
    voice sessions, open files, playback machinery. It runs before
    the framework removes the plugin's registrations and cancels
    its context-spawned tasks on unload.
    """

    name: str
    version: str
    api_version: int
    requires_framework: str
    dependencies: tuple[str, ...]

    async def setup(self, ctx: PluginContext) -> None: ...

    async def teardown(self, ctx: PluginContext) -> None: ...


@dataclass(frozen=True)
class PluginInfo:
    """A read-only view of one plugin's state, for diagnostics.

    ``error`` carries the failure message when ``state`` is
    ``PluginState.FAILED`` (the setup, teardown or validation error
    that left it unloaded); it is None otherwise. ``module`` is the
    dotted path the plugin was loaded from, or None for a plugin
    loaded from an in-repo object.
    """

    name: str
    version: str
    state: PluginState
    module: str | None = None
    error: str | None = None


class PluginStorage:
    """One plugin's private key-value namespace.

    The thinnest honest storage the framework can offer a plugin:
    an in-memory dict the plugin reaches as ``ctx.storage``. Keys
    are private to the plugin (two plugins storing ``"mode"`` never
    see each other's value).

    Storage is **non-persistent**: it lives in memory only, it is
    dropped when the plugin unloads (a reload starts from an empty
    namespace), and it does not survive a bot restart. A plugin
    that needs persistence must use its own storage through its
    own code (its own file or database); the framework offers no
    durable plugin storage in v1.
    """

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def get(self, key: str, default: Any = None) -> Any:
        """The value stored under ``key``, or ``default``."""
        return self._data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        """Store ``value`` under ``key``, replacing any old value."""
        self._data[key] = value

    def delete(self, key: str) -> None:
        """Drop ``key`` if present; deleting twice is not an error."""
        self._data.pop(key, None)

    def keys(self) -> list[str]:
        """The keys currently stored, sorted."""
        return sorted(self._data)

    def __contains__(self, key: str) -> bool:
        return key in self._data


T = TypeVar("T")

# Voice reconnect (plugin voice facade): bounded attempts, delays
# from the same full-jitter shape the framework's retry policy
# uses (base 1s doubling, capped 30s), slept on the bot's Clock so
# tests advance them deterministically.
_VOICE_RECONNECT_MAX_ATTEMPTS = 5
_VOICE_RECONNECT_BASE_DELAY = 1.0
_VOICE_RECONNECT_MAX_DELAY = 30.0


_jitter_rand = random.random


def _voice_reconnect_delay(attempt: int) -> float:
    """The backoff slept before reconnect ``attempt`` (2-based)."""
    capped = min(
        _VOICE_RECONNECT_MAX_DELAY,
        _VOICE_RECONNECT_BASE_DELAY * (2.0 ** (attempt - 1)),
    )
    return capped * _jitter_rand()


class VoiceConnection:
    """One plugin's voice connection in one community (Std §4).

    A plain-values interface: the plugin sees ids, state, position
    and volume, never the player, session or transport objects
    behind them (those stay inside the framework). Instances are
    created by :meth:`VoiceFacade.join`, never constructed by
    plugin code.

    Playback model: :meth:`play_url` starts a track and returns
    once playback has STARTED; :meth:`wait_finished` reports how
    it ended. A transport drop mid-track is the connection's own
    problem: it reconnects (bounded attempts, backoff on the bot's
    clock) and resumes at the position reached, asking the
    ``refresh`` callback for a fresh URL when one was given;
    ``on_event`` callbacks hear about the drop, the reconnect and
    the give-up. Only when the reconnect gives up does
    ``wait_finished`` return ``FinishReason.DROPPED``.
    """

    def __init__(
        self,
        bot: Any,
        plugin_name: str,
        community_id: str,
        channel_id: str,
        player: VoicePlayer,
    ) -> None:
        self._bot: Bot = bot
        self._plugin_name = plugin_name
        self.community_id: str = community_id
        self.channel_id: str = channel_id
        self._player = player
        self._volume = float(getattr(player, "gain", 1.0))
        self._callbacks: list[Callable[[VoiceEvent], None]] = []
        self._left = False
        self._current_url: str | None = None
        self._refresh: Callable[[], Awaitable[str]] | None = None
        self._offset = 0.0
        self._final_position = 0.0
        self._run_task: asyncio.Task[None] | None = None
        self._finish: asyncio.Future[FinishReason] | None = None
        self._segment_started: asyncio.Event | None = None
        self._pending_start: tuple[str, float] | None = None
        self._stop_requested = False
        self._failure: BaseException | None = None
        self._last_reason: FinishReason | None = None
        self._drop_event = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wire_player()

    # -- plain-value state -------------------------------------------

    @property
    def state(self) -> PlaybackState:
        """IDLE (nothing playing), PLAYING, or PAUSED."""
        if not self._is_playing():
            return PlaybackState.IDLE
        if getattr(self._player, "paused", False):
            return PlaybackState.PAUSED
        return PlaybackState.PLAYING

    @property
    def position(self) -> float:
        """Seconds of the current (or last) track played so far."""
        if self._is_playing():
            return self._offset + max(0.0, float(self._player.played_seconds()))
        return self._final_position

    @property
    def volume(self) -> float:
        """The playback gain, 0.0 to 2.0 (see :meth:`set_volume`)."""
        return self._volume

    @property
    def current_url(self) -> str | None:
        """The URL of the current (or last) track, if any."""
        return self._current_url

    @property
    def dropped(self) -> bool:
        """True when the transport reports the session is gone."""
        return bool(getattr(self._player, "dropped", False))

    @property
    def connected(self) -> bool:
        """True while the underlying session reports connected."""
        return bool(getattr(self._player, "connected", False))

    def _is_playing(self) -> bool:
        return self._run_task is not None and not self._run_task.done()

    def _player_dropped(self) -> bool:
        return bool(getattr(self._player, "dropped", False))

    # -- events --------------------------------------------------------

    def on_event(
        self, callback: Callable[[VoiceEvent], None]
    ) -> Callable[[VoiceEvent], None]:
        """Register a lifecycle callback; returns it unchanged.

        The callback receives plain :class:`VoiceEvent` values
        (DROPPED, RECONNECTED, GAVE_UP) synchronously, on the
        event loop, as the connection's playback driver observes
        them. A callback that raises is logged and does not stop
        playback or the other callbacks.
        """
        self._callbacks.append(callback)
        return callback

    def _fire(self, event: VoiceEvent) -> None:
        for callback in list(self._callbacks):
            try:
                callback(event)
            except Exception as e:
                log.info(
                    f"serve: voice event callback for plugin "
                    f"{self._plugin_name} failed: {e!r}"
                )

    # -- transport wiring ----------------------------------------------

    def _wire_player(self) -> None:
        with contextlib.suppress(Exception):
            self._player.on_disconnect = self._on_player_disconnect

    def _on_player_disconnect(self) -> None:
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._drop_event.set)
        else:
            self._drop_event.set()

    # -- playback --------------------------------------------------------

    async def play_url(
        self,
        url: str,
        *,
        seek: float = 0.0,
        refresh: Callable[[], Awaitable[str]] | None = None,
    ) -> None:
        """Start playing ``url``; return once playback has STARTED.

        Returning means the stream is open and playing, not that
        the track finished: use :meth:`wait_finished` for the end.
        The URL is validated before anything is opened (Std §4):
        it must be http or https, carry no userinfo, use an
        allowed port, not name a playlist, and not be a literal
        address that is not public; violations raise
        :class:`VoiceUrlRejectedError`. Playback bytes are
        fetched by the framework's validating fetcher (which
        resolves, checks and pins the host's addresses itself)
        and piped to ffmpeg; ffmpeg never sees the URL, so its
        own redirect following and DNS lookups cannot reach an
        unchecked address. A rejection on a redirect hop, met
        only once the fetch is under way, ends the track as
        ``FinishReason.FAILED`` instead. ``seek`` starts the
        track that many seconds in. ``refresh`` is an optional
        async callback returning a fresh URL for this track: it is
        stored and consulted when a dropped connection reconnects
        and resumes, because a resolved stream URL may have
        expired by then; the refreshed URL goes through the same
        fetch path.

        Calling ``play_url`` while a track is playing supersedes
        it: the old track's waiters see ``FinishReason.STOPPED``
        and the new track starts. Bounded by
        ``BotConfig.plugin_voice_timeout`` (until playback start):
        on expiry PluginTimeoutError is raised and the attempt is
        stopped. A stream that cannot be opened at all raises
        VoicePlaybackError.
        """
        if self._left:
            raise VoicePlaybackError(
                "this voice connection has left its channel; join again"
            )
        # The SSRF gate (Std §4): every check that does not need
        # DNS runs here, before anything is opened. Resolution-
        # bound checks run inside the fetch, on the one resolution
        # it pins and connects to.
        validate_url_syntax(url, FetchPolicy.from_config(self._bot.config))
        if seek < 0:
            raise ValueError(f"seek must not be negative, got {seek!r}")
        self._loop = asyncio.get_running_loop()
        self._current_url = url
        self._refresh = refresh
        timeout = self._bot.config.plugin_voice_timeout
        fresh = not self._is_playing()
        if fresh:
            self._start_run((url, float(seek)))
        else:
            self._resolve_finish(FinishReason.STOPPED)
            self._pending_start = (url, float(seek))
            self._segment_started = asyncio.Event()
            with contextlib.suppress(Exception):
                self._player.stop_current()
        started = self._segment_started
        try:
            async with asyncio.timeout(timeout):
                if started is not None:
                    await started.wait()
        except TimeoutError as e:
            if fresh:
                self.stop()
            host = urlparse(url).hostname or "?"
            raise PluginTimeoutError(
                f"playback from host {host} did not start within {timeout}s"
            ) from e
        if fresh and self._failure is not None and not self._is_playing():
            host = urlparse(url).hostname or "?"
            raise VoicePlaybackError(
                f"could not start playback from host {host}: {self._failure}"
            ) from self._failure

    def _start_run(self, segment: tuple[str, float]) -> None:
        self._stop_requested = False
        self._failure = None
        self._segment_started = asyncio.Event()
        self._finish = asyncio.get_running_loop().create_future()
        self._run_task = asyncio.ensure_future(self._run(segment))

    def _resolve_finish(self, reason: FinishReason) -> None:
        self._last_reason = reason
        if self._finish is not None and not self._finish.done():
            self._finish.set_result(reason)

    async def wait_finished(self) -> FinishReason:
        """Wait for the current playback to end; say how it ended.

        Deliberately NOT bounded by
        ``BotConfig.plugin_voice_timeout``: a track is as long as
        it is, and bounding the wait would kill legitimate long
        tracks. With nothing playing, returns the most recent
        finish reason (ENDED if nothing has played yet).
        """
        finish = self._finish
        if finish is not None:
            return await finish
        if self._last_reason is not None:
            return self._last_reason
        return FinishReason.ENDED

    async def _run(self, segment: tuple[str, float]) -> None:
        try:
            reason = await self._drive(segment)
        except asyncio.CancelledError:
            self._resolve_finish(FinishReason.STOPPED)
            raise
        except Exception as e:
            self._failure = e
            self._resolve_finish(FinishReason.FAILED)
            raise
        self._resolve_finish(reason)

    async def _drive(self, segment: tuple[str, float]) -> FinishReason:
        while True:
            url, seek = segment
            self._offset = seek
            self._drop_event.clear()
            fetch_pipe: FetchPipe | None = None
            opener = getattr(self._player, "open_url_stream", None)
            if opener is not None:
                try:
                    proc, fetch_pipe = await opener(
                        url,
                        seek=seek,
                        policy=FetchPolicy.from_config(self._bot.config),
                    )
                except Exception as e:
                    self._failure = e
                    if self._segment_started is not None:
                        self._segment_started.set()
                    return FinishReason.FAILED
            else:
                # A player written against the pre-fetch protocol:
                # opening the URL is that player's own business.
                legacy = getattr(self._player, "stream_url", None)
                try:
                    if legacy is None:
                        raise VoicePlaybackError("the voice player cannot open URLs")
                    proc = legacy(url, seek=seek)
                except Exception as e:
                    self._failure = e
                    if self._segment_started is not None:
                        self._segment_started.set()
                    return FinishReason.FAILED
            try:
                play_task = asyncio.ensure_future(self._play_segment(proc, fetch_pipe))
                drop_task = asyncio.ensure_future(self._drop_event.wait())
                done, pending = await asyncio.wait(
                    {play_task, drop_task}, return_when=asyncio.FIRST_COMPLETED
                )
                for task in pending:
                    task.cancel()
                exc: BaseException | None = None
                if play_task in done and not play_task.cancelled():
                    exc = play_task.exception()
                self._final_position = self._offset + self._played_tail()
                if self._pending_start is not None:
                    segment = self._pending_start
                    self._pending_start = None
                    self._stop_requested = False
                    continue
                if self._stop_requested:
                    return FinishReason.STOPPED
                if self._player_dropped():
                    outcome, failure = await self._recover_drop()
                    if outcome == "resumed":
                        segment = (self._current_url or url, self._final_position)
                        continue
                    if outcome == "failed":
                        self._failure = failure
                        return FinishReason.FAILED
                    if outcome == "stopped":
                        return FinishReason.STOPPED
                    return FinishReason.DROPPED
                if fetch_pipe is not None and fetch_pipe.fetch.error is not None:
                    # The fetch died mid-stream (or a redirect hop
                    # was rejected): ffmpeg's EOF is a consequence,
                    # not the cause, and a truncated track is a
                    # failure, not an ending.
                    self._failure = fetch_pipe.fetch.error
                    return FinishReason.FAILED
                if exc is not None:
                    self._failure = exc
                    return FinishReason.FAILED
                return FinishReason.ENDED
            finally:
                if fetch_pipe is not None:
                    await fetch_pipe.aclose()

    async def _play_segment(
        self, proc: Any, fetch_pipe: FetchPipe | None = None
    ) -> None:
        """Run one segment's playback, signalling "started" first.

        The signal fires as the play begins (the player has been
        entered), which is what ``play_url`` waits for: by the
        time it returns, the player's own bookkeeping for the
        segment exists, so a stop lands on a playing track. With
        a fetch behind the segment, "started" additionally waits
        for the fetch's response headers to be validated, so a
        URL that cannot be fetched at all fails the start instead
        of flashing a playing state first.
        """
        if fetch_pipe is not None:
            await fetch_pipe.fetch.opened.wait()
        if self._segment_started is not None:
            self._segment_started.set()
        await self._player.play_process(proc)

    def _played_tail(self) -> float:
        try:
            return max(0.0, float(self._player.last_elapsed))
        except Exception:
            return 0.0

    async def _recover_drop(self) -> tuple[str, BaseException | None]:
        """Reconnect after a transport drop and arm the resume.

        Returns ("resumed", None) with a fresh player installed
        and the resume segment chosen, ("stopped", None) when a
        stop landed during the attempts, ("failed", error) when
        the refresh callback could not supply a playable URL, and
        ("gave_up", None) after the bounded attempts ran out.
        """
        self._fire(VoiceEvent.DROPPED)
        frozen = self._final_position
        old = self._player
        with contextlib.suppress(Exception):
            old.on_disconnect = None
        with contextlib.suppress(Exception):
            await old.disconnect()
        for attempt in range(1, _VOICE_RECONNECT_MAX_ATTEMPTS + 1):
            if self._stop_requested:
                return ("stopped", None)
            if attempt > 1:
                await self._bot.clock.sleep(_voice_reconnect_delay(attempt - 1))
            try:
                player = await self._bot._voice_create_player(
                    self.community_id, self.channel_id
                )
                await player.connect()
            except Exception as e:
                log.info(
                    f"serve: voice reconnect attempt {attempt} for "
                    f"plugin {self._plugin_name} failed: {e!r}"
                )
                continue
            self._player = player
            with contextlib.suppress(Exception):
                player.gain = self._volume
            self._wire_player()
            self._drop_event.clear()
            self._fire(VoiceEvent.RECONNECTED)
            url = self._current_url
            if self._refresh is not None:
                try:
                    url = await self._refresh()
                except Exception as e:
                    return ("failed", e)
            if url is None or urlparse(url).scheme.lower() not in ("http", "https"):
                return (
                    "failed",
                    VoicePlaybackError(
                        "refresh returned a URL that is not http or https"
                    ),
                )
            self._current_url = url
            self._final_position = frozen
            return ("resumed", None)
        self._fire(VoiceEvent.GAVE_UP)
        return ("gave_up", None)

    # -- synchronous controls (idempotent) -------------------------------

    def pause(self) -> None:
        """Pause playback. A no-op success when already paused or
        when nothing is playing."""
        if self._is_playing() and not getattr(self._player, "paused", False):
            self._player.set_paused(True)

    def resume(self) -> None:
        """Resume playback. A no-op success when not paused."""
        if self._is_playing() and getattr(self._player, "paused", False):
            self._player.set_paused(False)

    def stop(self) -> None:
        """Stop the current track (its waiters see STOPPED).

        Idempotent in effect: stopping an already-stopping or
        idle connection is a no-op success, and the connection
        itself stays joined (see :meth:`leave`)."""
        if self._is_playing():
            self._stop_requested = True
            with contextlib.suppress(Exception):
                self._player.stop_current()

    def set_volume(self, volume: float) -> None:
        """Set the playback gain: 0.0 (silent) to 2.0 (double).

        Raises ValueError outside that range (or for a non-number):
        a bad volume is a caller bug, not a runtime failure.
        """
        if isinstance(volume, bool) or not isinstance(volume, (int, float)):
            raise ValueError(f"volume must be a number, got {volume!r}")
        value = float(volume)
        if not 0.0 <= value <= 2.0:
            raise ValueError(f"volume must be between 0.0 and 2.0, got {volume!r}")
        self._volume = value
        with contextlib.suppress(Exception):
            self._player.gain = value

    async def seek(self, position: float) -> None:
        """Restart the current track at ``position`` seconds.

        The track's URL and refresh callback are kept; pending
        :meth:`wait_finished` calls resolve when the restarted
        playback ends. Bounded by ``BotConfig.plugin_voice_timeout``
        (until the restarted playback starts). Raises ValueError
        for a negative position and VoicePlaybackError when
        nothing is playing.
        """
        if self._left:
            raise VoicePlaybackError(
                "this voice connection has left its channel; join again"
            )
        if position < 0:
            raise ValueError(f"seek position must not be negative, got {position!r}")
        if not self._is_playing() or self._current_url is None:
            raise VoicePlaybackError("nothing is playing on this connection")
        self._pending_start = (self._current_url, float(position))
        self._segment_started = asyncio.Event()
        with contextlib.suppress(Exception):
            self._player.stop_current()
        timeout = self._bot.config.plugin_voice_timeout
        try:
            async with asyncio.timeout(timeout):
                await self._segment_started.wait()
        except TimeoutError as e:
            raise PluginTimeoutError(
                f"seek to {position}s did not start within {timeout}s"
            ) from e

    async def members(self) -> list[VoiceMember]:
        """The members currently in this connection's channel."""
        return await self._bot._run_sync(
            self._bot._voice_members, self.community_id, self.channel_id
        )

    async def leave(self) -> None:
        """Stop playback and leave the voice channel.

        Bounded by ``BotConfig.plugin_voice_timeout``; on expiry
        PluginTimeoutError is raised, but the community's registry
        slot is released either way, so a hung leave cannot wedge
        the community's one connection. Leaving twice is a no-op.
        Plugin unload leaves every owned connection automatically;
        calling this is for leaving early.
        """
        if self._left:
            return
        self._left = True
        timeout = self._bot.config.plugin_voice_timeout
        try:
            async with asyncio.timeout(timeout):
                await self._teardown()
        except TimeoutError as e:
            raise PluginTimeoutError(
                f"leaving voice in community {self.community_id!r} "
                f"did not finish within {timeout}s"
            ) from e
        finally:
            registry = self._bot._voice_connections
            if registry.get(self.community_id) is self:
                del registry[self.community_id]

    async def _teardown(self) -> None:
        if self._run_task is not None and not self._run_task.done():
            self._stop_requested = True
            with contextlib.suppress(Exception):
                self._player.stop_current()
            with contextlib.suppress(asyncio.CancelledError):
                await self._run_task
        with contextlib.suppress(Exception):
            await self._player.disconnect()

    async def _force_leave(self) -> None:
        """Leave, swallowing every failure (unload/disable sweeps)."""
        try:
            await self.leave()
        except Exception as e:
            log.info(
                f"serve: voice leave for plugin {self._plugin_name} "
                f"in {self.community_id} failed: {e!r}"
            )


def _community_channels(bot: Any, community_id: str) -> list[Channel] | None:
    """A community's channels as Channel objects, or None if unknown.

    The Bot's local view stores Channel objects after discovery,
    but hand-built compositions (and tests) may store raw dicts;
    both spellings are normalised here, the same way
    Bot.get_channel normalises them.
    """
    info = bot.communities.get(community_id)
    if info is None:
        return None
    channels: list[Channel] = []
    for raw in info.get("channels", []):
        channel = Channel.from_dict(raw) if isinstance(raw, dict) else raw
        if isinstance(channel, Channel):
            channels.append(channel)
    return channels


class VoiceFacade:
    """A plugin's voice entry point: ``ctx.voice`` (Std §4).

    Bound to one plugin. Joining is scoped and exclusive: a
    community has exactly ONE voice connection across all plugins,
    and a plugin disabled in a community cannot join there. The
    facade also answers presence: :meth:`members` for one known
    channel, :meth:`find_member` for a whole community.
    """

    def __init__(self, bot: Any, record: _PluginRecord) -> None:
        self._bot: Bot = bot
        self._record = record

    def _check_loaded(self) -> None:
        record = self._record
        if self._bot._plugins.get(record.name) is not record or record.state not in (
            PluginState.LOADING,
            PluginState.LOADED,
        ):
            raise PluginNotLoadedError(
                f"plugin {record.name!r} is not loaded; it cannot use voice"
            )

    async def join(self, community_id: str, channel_id: str) -> VoiceConnection:
        """Join a voice channel in a community; return the connection.

        One connection per community across ALL plugins: if the
        community is already connected, a join by another plugin
        (or by this plugin naming a different channel) raises
        VoiceBusyError; this plugin rejoining its own channel
        returns the existing connection. A plugin disabled in the
        community is refused with VoiceJoinError. Session and
        connect failures raise VoiceJoinError with the transport
        error chained; the whole join is bounded by
        ``BotConfig.plugin_voice_timeout`` (PluginTimeoutError).
        A failed join registers nothing and leaves no half-connected
        player behind.
        """
        self._check_loaded()
        name = self._record.name
        if name in self._bot.settings_for(community_id).disabled_plugins:
            raise _JoinSetupError(
                entry_for_id("RB-E013"),
                f"plugin {name!r} is disabled in community "
                f"{community_id!r}; it cannot join voice there",
            )
        existing = self._bot._voice_connections.get(community_id)
        if existing is not None and not existing._left:
            if existing._plugin_name == name and existing.channel_id == channel_id:
                return existing
            raise VoiceBusyError(
                f"community {community_id!r} already has a voice "
                f"connection (plugin {existing._plugin_name!r}, "
                f"channel {existing.channel_id!r}); there is one "
                f"connection per community across all plugins"
            )
        timeout = self._bot.config.plugin_voice_timeout
        player: VoicePlayer | None = None
        try:
            async with asyncio.timeout(timeout):
                player = await self._bot._voice_create_player(community_id, channel_id)
                try:
                    await player.connect()
                except Exception:
                    with contextlib.suppress(Exception):
                        await player.disconnect()
                    raise
        except TimeoutError as e:
            if player is not None:
                with contextlib.suppress(Exception):
                    await player.disconnect()
            raise PluginTimeoutError(
                f"plugin {name!r} voice join in community "
                f"{community_id!r} did not finish within {timeout}s"
            ) from e
        except Exception as e:
            raise _JoinSetupError(
                entry_for_id("RB-E013"),
                f"plugin {name!r} could not join voice channel "
                f"{channel_id!r} in community {community_id!r}: {e}",
            ) from e
        conn = VoiceConnection(self._bot, name, community_id, channel_id, player)
        conn._loop = asyncio.get_running_loop()
        self._bot._voice_connections[community_id] = conn
        return conn

    def connection(self, community_id: str) -> VoiceConnection | None:
        """This plugin's live connection in a community, if any."""
        conn = self._bot._voice_connections.get(community_id)
        if conn is None or conn._left or conn._plugin_name != self._record.name:
            return None
        return conn

    async def members(self, community_id: str, channel_id: str) -> list[VoiceMember]:
        """The members currently in a voice channel."""
        return await self._bot._run_sync(
            self._bot._voice_members, community_id, channel_id
        )

    async def find_member(self, community_id: str, user_id: str) -> VoiceMember | None:
        """Find a user in a community's voice channels.

        Scans the community's voice channels in channel order and
        returns the user's VoiceMember from the first channel that
        contains them, or None when they are in no voice channel
        (or the community is unknown). This is the follow-me
        lookup: it answers "which voice channel is this user in?"
        where :meth:`members` answers for one known channel.

        The scan is BOUNDED: at most ``MAX_VOICE_CHANNEL_SCAN``
        voice channels are checked per call; a community with
        more logs a warning, and the result covers only the
        scanned prefix. The cost is one presence read per scanned
        channel. A channel whose presence read fails is logged
        and skipped, so one broken channel cannot hide a user
        sitting in another.
        """
        channels = _community_channels(self._bot, community_id) or []
        voice_channels = [ch for ch in channels if ch.type == 4]
        if len(voice_channels) > MAX_VOICE_CHANNEL_SCAN:
            log.warning(
                f"serve: find_member in community {community_id!r} "
                f"scans only the first {MAX_VOICE_CHANNEL_SCAN} of "
                f"{len(voice_channels)} voice channels"
            )
            voice_channels = voice_channels[:MAX_VOICE_CHANNEL_SCAN]
        for channel in voice_channels:
            try:
                members = await self._bot._run_sync(
                    self._bot._voice_members, community_id, channel.id
                )
            except Exception as e:
                log.info(
                    f"serve: find_member presence read for channel "
                    f"{channel.id!r} in community {community_id!r} "
                    f"failed: {e!r}"
                )
                continue
            for member in members:
                if member.user_id == user_id:
                    return member
        return None


class _SentMessageLog:
    """The bounded record of message ids one plugin owns (Std §4).

    ``ctx.edit`` and ``ctx.pin`` may only act on messages the same
    plugin owns, so the context records the id of every message
    its ``send`` returns, and every id ``adopt_recent_messages``
    adopts, per container, capped at ``MAX_PER_CONTAINER`` most
    recent ids: older ids are evicted, and acting on an evicted
    id returns False like any foreign id. The record is in memory
    only: it does not persist across restarts, and it is dropped
    when the plugin unloads.
    """

    MAX_PER_CONTAINER = 100

    def __init__(self) -> None:
        self._order: dict[str, deque[str]] = {}
        self._known: dict[str, set[str]] = {}

    def add(self, container_id: str, message_id: str) -> None:
        known = self._known.setdefault(container_id, set())
        if message_id in known:
            return
        order = self._order.setdefault(container_id, deque())
        order.append(message_id)
        known.add(message_id)
        while len(order) > self.MAX_PER_CONTAINER:
            known.discard(order.popleft())

    def knows(self, container_id: str, message_id: str) -> bool:
        return message_id in self._known.get(container_id, set())


@dataclass
class _PendingEdit:
    """One coalesced edit in flight: the latest text wins."""

    text: str
    future: asyncio.Future[bool]


class PluginContext:
    """The narrow facade a plugin is handed (contract v2).

    A PluginContext exposes exactly what a plugin needs and nothing
    it must not have:

    - registration: :meth:`command`, :meth:`event`, :meth:`on`,
      :meth:`before_dispatch`, :meth:`after_dispatch`, :meth:`use`
      (mirroring the Bot's own registration methods);
    - :meth:`send` for outbound messages, and :meth:`edit` /
      :meth:`pin` for editing and pinning this plugin's own
      messages (the ownership contract is on those methods);
    - :meth:`adopt_recent_messages` for recovering this plugin's
      own earlier messages (the restart case), :attr:`self_id`
      for the bot account's user id, and :meth:`channels` for a
      community's channel list;
    - :attr:`voice`, the plugin's voice facade (join, play, leave);
    - :meth:`settings` for per-community settings (read-only);
    - :attr:`storage`, the plugin's private key-value namespace;
    - :attr:`clock`, the bot's clock (ADR-004);
    - :attr:`logger`, a logger named for the plugin;
    - :meth:`spawn` for background tasks the framework tracks.

    There is deliberately no access to the Bot, the Root adapter or
    client, other plugins, plugin loading/unloading, or shutdown.
    Everything registered or spawned through the context is
    attributed to this plugin: unload removes the registrations and
    cancels the tasks, including registrations and tasks created
    later by the plugin's own handlers (a handler that kept its
    setup context can keep using it for exactly this reason).

    This facade is not a security boundary (ADR-009): it exists
    for attribution and cleanup. A plugin's handlers receive the
    framework's regular command Context, which exposes the Bot, and
    plugin code runs unsandboxed in the bot's process regardless.
    """

    def __init__(self, bot: Any, record: _PluginRecord) -> None:
        # ``bot`` is the Bot that owns the record; it is annotated
        # loosely here because rootbot.core.bot imports this module (the
        # precise type lives on the attribute, checked internally).
        # Plugins never construct a PluginContext: the framework
        # builds one per plugin and hands it to setup/teardown.
        self._bot: Bot = bot
        self._record = record
        self.name: str = record.name
        self.logger: logging.Logger = get_logger(f"rootbot.plugin.{record.name}")
        self.storage: PluginStorage = PluginStorage(record.storage_data)
        self._voice_facade: VoiceFacade | None = None
        self._edits: dict[tuple[str, str], _PendingEdit] = {}
        # The trailing-edge window ctx.edit coalesces over: rapid
        # successive edits to one message collapse into a single
        # edit carrying the latest text. Real time (it throttles
        # API calls, like the send queue it mirrors), and short.
        self._edit_coalesce_seconds = 0.25

    @property
    def clock(self) -> Clock:
        """The bot's clock: plugin timers should read it (ADR-004)."""
        return self._bot.clock

    @property
    def voice(self) -> VoiceFacade:
        """This plugin's voice facade: join, play, leave (Std §4).

        The facade is bound to this plugin: connections it joins
        are attributed to the plugin, refused in communities where
        the plugin is disabled, and left automatically on unload.
        """
        facade = self._voice_facade
        if facade is None:
            facade = self._voice_facade = VoiceFacade(self._bot, self._record)
        return facade

    @property
    def self_id(self) -> str:
        """The bot account's own user id.

        Timing contract: the value exists once the bot's session
        is established (after login, when the Bot has started);
        accessing it before that raises RuntimeError naming the
        cause. Plugins use it to recognise their own messages and
        members without holding the Bot. Synchronous and local.
        """
        self_id = self._bot.self_id
        if self_id is None:
            raise RuntimeError(
                "the bot's session is not established yet: self_id "
                "is available once the Bot has started"
            )
        return self_id

    def channels(self, community_id: str) -> tuple[Channel, ...]:
        """A community's channels, as a read-only tuple.

        A snapshot of the Bot's local view at call time: plugins
        must not mutate the result (a tuple of frozen Channel
        objects) or rely on it staying current; call again for a
        fresher view. Voice channels carry type 4. Synchronous
        and local. An unknown community returns an empty tuple
        and is logged.
        """
        channels = _community_channels(self._bot, community_id)
        if channels is None:
            self.logger.warning(
                f"plugin {self.name}: channels requested for "
                f"unknown community {community_id}"
            )
            return ()
        return tuple(channels)

    @overload
    def command(self, name: HandlerFn) -> HandlerFn: ...

    @overload
    def command(
        self,
        name: str | None = None,
        *,
        brief: str = "",
        usage: str = "",
        cooldown: float = 0.0,
        aliases: tuple[str, ...] = (),
        owner_only: bool = False,
        cooldown_scope: str = "user",
        requires: PermissionCheck | None = None,
        bot_requires: BotPermissionCheck | None = None,
        denied_reply: str | None = None,
    ) -> Callable[[HandlerFn], HandlerFn]: ...

    def command(
        self,
        name: str | HandlerFn | None = None,
        *,
        brief: str = "",
        usage: str = "",
        cooldown: float = 0.0,
        aliases: tuple[str, ...] = (),
        owner_only: bool = False,
        cooldown_scope: str = "user",
        requires: PermissionCheck | None = None,
        bot_requires: BotPermissionCheck | None = None,
        denied_reply: str | None = None,
    ) -> Any:
        """Register a command, attributed to this plugin.

        Mirrors :meth:`rootbot.core.bot.Bot.command` exactly; the only
        difference is attribution, which is what lets unload remove
        the command and per-community settings disable it.
        """
        if callable(name):
            with self._bot._attributing(self.name):
                return self._bot.command(name)
        decorator = self._bot.command(
            name,
            brief=brief,
            usage=usage,
            cooldown=cooldown,
            aliases=aliases,
            owner_only=owner_only,
            cooldown_scope=cooldown_scope,
            requires=requires,
            bot_requires=bot_requires,
            denied_reply=denied_reply,
        )

        def attributed(fn: HandlerFn) -> HandlerFn:
            with self._bot._attributing(self.name):
                return decorator(fn)

        return attributed

    def event(
        self,
        fn: Callable[..., Awaitable[Any]] | None = None,
        *,
        name: str | None = None,
    ) -> Callable[..., Any]:
        """Register an event handler, attributed to this plugin."""
        if fn is None:
            return lambda f: self.event(f, name=name)
        with self._bot._attributing(self.name):
            return self._bot.event(fn, name=name)

    def on(self, event_name: str) -> Callable[..., Any]:
        """Decorator form of :meth:`event` with an explicit name."""
        return self.event(name=event_name)

    def before_dispatch(self, fn: HookFn) -> HookFn:
        """Register a before-dispatch hook, attributed to this plugin."""
        with self._bot._attributing(self.name):
            return self._bot.before_dispatch(fn)

    def after_dispatch(self, fn: HookFn) -> HookFn:
        """Register an after-dispatch hook, attributed to this plugin."""
        with self._bot._attributing(self.name):
            return self._bot.after_dispatch(fn)

    def use(self, middleware: Middleware) -> Middleware:
        """Register middleware, attributed to this plugin."""
        with self._bot._attributing(self.name):
            return self._bot.use(middleware)

    async def send(self, container_id: str, text: str) -> str | None:
        """Send a message to a channel or container.

        Goes through the bot's normal send path (mention guard,
        length splitting, the bounded send queue while running), so
        a plugin's output is treated exactly like the bot's own.
        Returns the message id when one is known, else None. A
        known id is recorded (bounded, in memory only) so
        :meth:`edit` and :meth:`pin` can later act on this
        plugin's own message.
        """
        message_id = await self._bot.say(container_id, text)
        if message_id is not None:
            self._record.sent_messages.add(container_id, message_id)
        return message_id

    async def edit(self, container_id: str, message_id: str, text: str) -> bool:
        """Edit a message this plugin itself sent; say if it landed.

        Ownership contract: a plugin may edit only messages it
        owns — ids its own :meth:`send` calls returned this
        session, plus its own earlier messages recorded through
        :meth:`adopt_recent_messages`. The record of owned ids is
        bounded (the last 100 per container; older ids are
        evicted) and in memory only: it does not persist across
        restarts and is dropped when the plugin unloads, so a
        message sent before a restart becomes editable again only
        by adopting it (see :meth:`adopt_recent_messages`). An
        unknown or foreign id, an id from a community where this
        plugin is disabled, and an edit the API rejects all
        return False and are logged; they never raise.

        The edit itself goes through the same outbound safety as
        :meth:`send` (mention guard, the configured length limit;
        an over-long text is applied as its first chunk, with a
        logged warning). Rapid successive edits to the same
        message are coalesced, trailing-edge: they collapse into
        one API edit carrying the latest text, and every caller
        observes that edit's outcome. This mirrors the framework's
        send path, where a bounded queue and one consumer keep a
        burst from stampeding the API.
        """
        if not self._record.sent_messages.knows(container_id, message_id):
            self.logger.warning(
                f"plugin {self.name}: edit refused: message "
                f"{message_id} in {container_id} was not sent by "
                f"this plugin (or its id has been evicted)"
            )
            return False
        community_id = self._bot.container_map().get(container_id)
        if community_id is not None and (
            self.name in self._bot.settings_for(community_id).disabled_plugins
        ):
            self.logger.warning(
                f"plugin {self.name}: edit refused: the plugin is "
                f"disabled in community {community_id}"
            )
            return False
        key = (container_id, message_id)
        pending = self._edits.get(key)
        if pending is None:
            pending = _PendingEdit(
                text=text, future=asyncio.get_running_loop().create_future()
            )
            self._edits[key] = pending
            task = asyncio.ensure_future(self._flush_edit(key, pending))
            self._record.edit_tasks.add(task)
            task.add_done_callback(self._record.edit_tasks.discard)
        else:
            pending.text = text
        return await pending.future

    async def _flush_edit(self, key: tuple[str, str], pending: _PendingEdit) -> None:
        """Perform one coalesced edit and resolve its waiters."""
        container_id, message_id = key
        result = False
        try:
            await asyncio.sleep(self._edit_coalesce_seconds)
            text = sanitize_mentions(
                pending.text, allow_mass=self._bot.config.allow_mass_mentions
            )
            chunks = split_message(text, self._bot.config.message_limit)
            watcher = self._bot.watcher
            if watcher is None:
                self.logger.warning(
                    f"plugin {self.name}: edit of {message_id} "
                    f"skipped: the bot has no chat watcher"
                )
            elif not chunks:
                self.logger.warning(
                    f"plugin {self.name}: edit of {message_id} "
                    f"skipped: the text is empty"
                )
            else:
                if len(chunks) > 1:
                    self.logger.warning(
                        f"plugin {self.name}: edit text for "
                        f"{message_id} exceeds the message limit; "
                        f"only the first chunk was applied"
                    )
                try:
                    await self._bot._run_sync(
                        watcher.edit, container_id, message_id, chunks[0]
                    )
                    result = True
                except Exception as e:
                    self.logger.warning(
                        f"plugin {self.name}: edit of message "
                        f"{message_id} failed: {e!r}"
                    )
        finally:
            self._edits.pop(key, None)
            if not pending.future.done():
                pending.future.set_result(result)

    async def adopt_recent_messages(
        self, container_id: str, limit: int = 50
    ) -> list[Message]:
        """This plugin's own recent messages in a container, adopted.

        Returns the bot account's own messages among the
        container's recent history (author == :attr:`self_id`),
        newest first, up to ``limit``. Messages from other
        authors are never returned and never adopted.

        Every returned id is ADOPTED into this plugin's editable
        set, exactly as if the plugin had sent it this session:
        :meth:`edit` and :meth:`pin` accept adopted ids. That is
        what makes the restart case work: a message the bot sent
        in an earlier process is invisible to the in-memory sent
        record until the plugin adopts it here. Adoption is
        bounded by the same per-container record cap as
        :meth:`send` (the last 100 ids; older ones are evicted).

        With no chat watcher there is nothing to fetch: an empty
        list is returned and the gap is logged. A fetch the API
        rejects propagates to the caller, as the dashboard fetch
        this replaces did: a caller that treats history as
        optional must catch it. Before the bot's session is
        established, the RuntimeError from :attr:`self_id`
        propagates: own messages cannot be recognised without
        knowing the bot's own id.
        """
        watcher = self._bot.watcher
        if watcher is None:
            self.logger.warning(
                f"plugin {self.name}: adopt_recent_messages for "
                f"{container_id} skipped: the bot has no chat watcher"
            )
            return []
        own_id = self.self_id
        fetched = await self._bot._run_sync(watcher.fetch, container_id, limit)
        own: list[Message] = []
        for raw in fetched:
            message = raw if isinstance(raw, Message) else Message.from_dict(raw)
            if message.user_id != own_id:
                continue
            own.append(message)
            self._record.sent_messages.add(container_id, message.id)
        return own

    async def pin(self, container_id: str, message_id: str) -> bool:
        """Pin a message this plugin owns; say if it landed.

        Ownership contract (shared with :meth:`edit`): a plugin
        may pin only messages it owns — messages its own
        :meth:`send` returned this session, plus its own earlier
        messages recorded through :meth:`adopt_recent_messages`.
        The record is the same bounded, in-memory one ``edit``
        uses (the last 100 ids per container, dropped on unload).
        An unknown or foreign id, an id from a community where
        this plugin is disabled, a missing chat watcher, and a
        pin the API rejects all return False and are logged; they
        never raise.
        """
        if not self._record.sent_messages.knows(container_id, message_id):
            self.logger.warning(
                f"plugin {self.name}: pin refused: message "
                f"{message_id} in {container_id} was not sent by "
                f"this plugin (or its id has been evicted, or it "
                f"was never adopted)"
            )
            return False
        community_id = self._bot.container_map().get(container_id)
        if community_id is not None and (
            self.name in self._bot.settings_for(community_id).disabled_plugins
        ):
            self.logger.warning(
                f"plugin {self.name}: pin refused: the plugin is "
                f"disabled in community {community_id}"
            )
            return False
        watcher = self._bot.watcher
        if watcher is None:
            self.logger.warning(
                f"plugin {self.name}: pin of {message_id} skipped: "
                f"the bot has no chat watcher"
            )
            return False
        try:
            return bool(
                await self._bot._run_sync(watcher.pin, container_id, message_id)
            )
        except Exception as e:
            self.logger.warning(
                f"plugin {self.name}: pin of message {message_id} failed: {e!r}"
            )
            return False

    def settings(self, community_id: str | None) -> CommunitySettings:
        """A community's settings (prefix, disabled sets, overrides).

        Read-only by design: settings belong to the operator, and a
        plugin reads them to adapt (the music bot reads its
        per-community autoplay override this way), never to rewrite
        them.
        """
        return self._bot.settings_for(community_id)

    def spawn(self, coro: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
        """Start a background task owned by this plugin.

        The task is tracked explicitly: unload and reload cancel it
        and await its cancellation, so a plugin never leaves work
        running behind it. This replaces the old setup-time
        heuristic (diffing ``asyncio.all_tasks()`` around setup),
        which could not see tasks spawned later by handlers at all.
        A task that raises has the exception logged through the
        plugin's logger (``ctx.logger``) when it finishes; finished
        tasks leave the tracked set immediately.

        Raises PluginNotLoadedError when the plugin is not currently
        loaded (a stale context kept past unload cannot start new
        work).
        """
        record = self._record
        if self._bot._plugins.get(self.name) is not record or record.state not in (
            PluginState.LOADING,
            PluginState.LOADED,
        ):
            raise PluginNotLoadedError(
                f"plugin {self.name!r} is not loaded; it cannot spawn tasks"
            )
        task: asyncio.Task[T] = asyncio.ensure_future(coro)
        record.tasks.add(task)
        task.add_done_callback(self._on_spawn_done)
        return task

    def _on_spawn_done(self, task: asyncio.Task[Any]) -> None:
        """Bookkeeping for one finished spawned task.

        The task leaves the tracked set (finished tasks never pile
        up), and a task that failed has its exception logged
        through the plugin's logger: nobody else holds the task, so
        without this the failure would surface only as an
        event-loop "exception was never retrieved" complaint, or
        not at all. A cancelled task is not a failure.
        """
        self._record.tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self.logger.error(
                f"plugin {self.name}: background task failed: {exc!r}",
                exc_info=(type(exc), exc, exc.__traceback__),
            )


class _VersionSetupError(SetupError, PluginVersionError):
    """A plugin version failure (RB-E010 / RB-E011).

    Dual inheritance, on the WaitTimeoutError precedent: the
    load path's contract raises PluginVersionError, and the
    Phase 7 wiring makes the same failure a SetupError from
    the error table, so the operator sees the stable ID and
    the table's fix-it message. Callers may catch either.
    """


class _JoinSetupError(SetupError, VoiceJoinError):
    """A refused voice join (RB-E013): a VoiceJoinError that is
    also the error table's SetupError, on the same precedent
    as _VersionSetupError."""


def check_framework_specifier(
    plugin_name: str, spec: str, framework_version: str
) -> None:
    """Validate a plugin's ``requires_framework`` (contract v2).

    The specifier is required and must be a non-empty PEP 440
    specifier that the running framework version satisfies.
    Violations raise PluginVersionError: an empty specifier, a
    malformed one, and one that excludes this framework are all
    version problems, and all fail the load loudly.

    Evaluation allows prereleases (``SpecifierSet(...,
    prereleases=True)``): a framework running a prerelease version
    (say 0.3.0a1) must not be spuriously rejected by a specifier
    that its final release would satisfy. On older packaging
    versions the default evaluation rejects prereleases, so the
    flag is set explicitly rather than inherited.
    """
    cleaned = spec.strip()
    if not cleaned:
        raise _VersionSetupError(
            entry_for_id("RB-E011"),
            f"plugin {plugin_name!r} has an empty requires_framework; "
            f"a PEP 440 specifier is required (for example '>=0.2,<0.3')",
        )
    try:
        specifier = SpecifierSet(cleaned, prereleases=True)
    except InvalidSpecifier as e:
        raise _VersionSetupError(
            entry_for_id("RB-E011"),
            f"plugin {plugin_name!r} has a malformed requires_framework "
            f"specifier {spec!r}: {e}",
        ) from e
    if not specifier.contains(framework_version):
        raise _VersionSetupError(
            entry_for_id("RB-E011"),
            f"plugin {plugin_name!r} requires framework {spec!r}, "
            f"but this is rootbot {framework_version}",
        )


def plugin_from_module(module: ModuleType, path: str) -> Plugin:
    """The plugin object a plugin module provides.

    Convention: the module defines ``PLUGIN`` (a ready instance) or
    ``Plugin`` (a class the loader instantiates with no arguments).
    Anything else is a PluginError naming the module.
    """
    candidate = getattr(module, "PLUGIN", None)
    if candidate is not None:
        return cast(Plugin, candidate)
    cls = getattr(module, "Plugin", None)
    if isinstance(cls, type):
        return cast(Plugin, cls())
    raise PluginError(
        f"plugin module {path!r} defines neither PLUGIN (an instance) "
        f"nor Plugin (a class)"
    )


@dataclass
class _PluginRecord:
    """Everything one loaded (or failed) plugin owns on a Bot.

    The registration lists are the unload contract: the Bot removes
    exactly these objects, by identity, so a plugin can never take
    another plugin's (or the bot's own) registrations down with it.
    ``tasks`` holds exactly the tasks spawned through the plugin's
    PluginContext (``ctx.spawn``); unload cancels and awaits them.
    ``storage_data`` backs the plugin's ``ctx.storage`` namespace.
    ``configured`` is True when the plugin came from
    ``BotConfig.plugins``; only configured plugins can be reloaded.
    """

    plugin: Plugin
    name: str
    version: str
    module: str | None = None
    configured: bool = False
    # Extra modules a reload of this plugin purges from
    # sys.modules, declared by its config entry ("purge_modules");
    # each is a purge root covering itself and its submodules.
    # Empty for object-loaded plugins and plain string entries.
    purge_modules: tuple[str, ...] = ()
    state: PluginState = PluginState.LOADING
    error: str | None = None
    commands: list[Command] = field(default_factory=list)
    events: list[tuple[str, Callable[..., Any]]] = field(default_factory=list)
    middleware: list[Middleware] = field(default_factory=list)
    before_hooks: list[Callable[..., Any]] = field(default_factory=list)
    after_hooks: list[Callable[..., Any]] = field(default_factory=list)
    tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    storage_data: dict[str, Any] = field(default_factory=dict)
    # The bounded record of ids this plugin's ctx.send returned,
    # backing ctx.edit's scoping; and the ctx.edit flush tasks in
    # flight, cancelled with the spawned tasks on unload.
    sent_messages: _SentMessageLog = field(default_factory=_SentMessageLog)
    edit_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    context: PluginContext | None = None

    def info(self) -> PluginInfo:
        return PluginInfo(
            name=self.name,
            version=self.version,
            state=self.state,
            module=self.module,
            error=self.error,
        )
