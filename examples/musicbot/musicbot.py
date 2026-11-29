import asyncio
import contextlib
import functools
import json
import os
import random
import sys
import time
from urllib.parse import urlparse

from rootbot.config import BotConfig, load_token
from rootbot.core.bot import Bot
from rootbot.core.client import RetryPolicy, RootApi
from rootbot.core.models import Message
from rootbot.errors import TokenMissingError, VoicePlaybackError
from rootbot.music import Lavalink, clean_query, youtube_id
from rootbot.voice.player import Player as _BasePlayer
from rootbot.voice.session import (
    FinishReason,
    PlaybackState,
    TrackProvider,
    require_ffmpeg,
)

lavalink: TrackProvider = Lavalink.from_env()


def lavalink_resolve(query):
    return lavalink.resolve(query)


def lavalink_search(query, limit=5):
    return lavalink.search(query, limit)


def open_stream(player, url, seek=0):
    video_id = youtube_id(url)
    if video_id and lavalink.available():
        return player.stream_feed(lavalink.open_stream(video_id), seek=seek)
    return player.stream_ytdlp(url, seek=seek)


class ServePlayer(_BasePlayer):
    """The serve bot's player: provider streams behind stream_url.

    The framework player's ``stream_url`` opens a URL with ffmpeg
    directly, but a music track URL is a provider locator (a
    YouTube page), not a media file. The serve player resolves it
    the way the bot always has (see ``open_stream``): the Lavalink
    stream endpoint when Lavalink is available, yt-dlp otherwise.
    The plugin hands the connection the locator URL (and, as its
    refresh callback, the same locator again): every (re)open
    resolves it fresh.
    """

    def stream_url(self, url, seek=0):
        return open_stream(self, url, seek=seek)

    async def open_url_stream(self, url, seek=0, policy=None):
        """Provider locators never go through the framework fetcher.

        A track URL here is a locator (a YouTube page), not media
        bytes: ``open_stream`` resolves it fresh (the Lavalink
        stream endpoint or a yt-dlp subprocess, piped to ffmpeg).
        The facade's URL validation has already run on the
        locator; the fetch slot of the returned pair is None.
        """
        return self.stream_url(url, seek=seek), None


# The player class the serve voice factory builds, and the class
# main()'s smoke paths use. The example's test suites replace this
# name with fakes; production uses ServePlayer.
Player = ServePlayer


def _serve_player_factory(url, jwt):
    """The Bot voice_player_factory for the serve composition.

    Reads the module-global ``Player`` at call time, so replacing
    ``musicbot.Player`` (as the test suites do) changes what every
    join and reconnect creates.
    """
    return Player(url, jwt)


def _serialized(fn):
    """Run a music command under the plugin's queue lock.

    Queue mutations take effect in the order the commands were
    issued, and two mutations never interleave at an await. The
    playback loop takes the same lock around its track-start
    section, so a track cannot start between a stop's queue clear
    and its interrupt either.

    !play and the search pick do NOT use this decorator: resolving
    a track is slow I/O and holding the lock across it serialized
    every later command behind the resolve (a !stop waited for a
    slow search). They resolve outside the lock instead and land
    the enqueue through MusicPlugin._finish_play, guarded by the
    queue generation that !stop and !clear bump.
    """

    @functools.wraps(fn)
    async def wrapper(self, *args, **kwargs):
        async with self._queue_lock_for_loop():
            return await fn(self, *args, **kwargs)

    return wrapper


HELP_TEXT = (
    "Commands: !play <url or search>, !pause, !resume, !skip, !stop, !queue, "
    "!np, !vol <0-100>, !loop <off|track|queue>, !shuffle, !autoplay, "
    "!remove <n>, !clear, !ping, !help"
)
PROVIDER_DOWN_REPLY = "Could not reach the music service. Try again in a bit."
DIRECT_URL_REPLY = (
    "Direct URLs are not enabled here. Give me a YouTube link or a search."
)
# The provider hosts a user may paste links for (Std section 4):
# YouTube proper and its subdomains, and the short host. Any other
# user-typed URL is a "direct" URL, refused unless the operator
# enabled allow_direct_urls in the serve config: an arbitrary URL
# must never reach a resolver (yt-dlp / Lavalink) just because a
# user pasted it.
PROVIDER_HOSTS = ("youtube.com", "youtu.be")


def is_provider_url(url):
    """True when ``url`` is on a provider host (see PROVIDER_HOSTS)."""
    host = (urlparse(url).hostname or "").lower()
    return any(
        host == domain or host.endswith("." + domain) for domain in PROVIDER_HOSTS
    )


PLAY_CANCELLED_REPLY = (
    "Play cancelled: the queue was stopped or cleared while that was loading."
)
VOICE_DROP_REPLY = (
    "Lost the voice connection and could not reconnect. "
    "The queue is kept; use !play to restart playback."
)
IDLE_LEAVE_SECONDS = 300
# Voice reconnect (Phase 5 follow-up): bounded attempts, delays from
# the framework's full-jitter policy (base 1s doubling, capped 30s),
# slept on the bot's Clock so tests advance them deterministically.
RECONNECT_MAX_ATTEMPTS = 5
RECONNECT_POLICY = RetryPolicy(
    max_attempts=RECONNECT_MAX_ATTEMPTS, base_delay=1.0, max_delay=30.0
)
VOICE_WATCHDOG_SECONDS = 5.0
PICK_TIMEOUT_SECONDS = 60
RESCAN_SECONDS = 60
AUTOPLAY_REFILL = 5
HISTORY_KEEP = 50
RECENT_FILTER = 10
DASHBOARD_MARKER = "music dashboard"
DASHBOARD_MIN_EDIT_SECONDS = 10
BOX_WIDTH = 34


def load_cfg():
    candidates = []
    if os.environ.get("ROOTBOT_CONFIG"):
        candidates.append(os.environ["ROOTBOT_CONFIG"])
    here = os.path.dirname(__file__)
    candidates.append(os.path.join(here, "config.json"))
    candidates.append(os.path.join(here, "..", "..", "config.json"))
    for path in candidates:
        if os.path.exists(path):
            return json.load(open(path))
    raise FileNotFoundError("config.json not found; copy config.example.json first")


async def run_blocking(fn, *args):
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, fn, *args)


def fmt_time(seconds):
    if seconds is None:
        return "--:--"
    seconds = int(seconds)
    return f"{seconds // 60}:{seconds % 60:02d}"


def progress_bar(elapsed, total):
    if not total:
        return "-" * 10
    filled = round(10 * elapsed / total)
    filled = max(0, min(10, filled))
    return "=" * filled + "-" * (10 - filled)


def fit_text(text, width):
    text = str(text)
    if len(text) > width:
        return text[: width - 3] + "..."
    return text + " " * (width - len(text))


def box_top(title):
    line = "+- " + fit_text(title, BOX_WIDTH - 8).rstrip() + " "
    return line + "-" * (BOX_WIDTH - len(line) - 1) + "+"


def box_row(text):
    return "| " + fit_text(text, BOX_WIDTH - 4) + " |"


def box_sep():
    return "+" + "-" * (BOX_WIDTH - 2) + "+"


def fenced_box(lines):
    return "```\n" + "\n".join(lines) + "\n```"


def smart_shuffle(items, avoid_first=None):
    remaining = list(items)
    result = []
    last_author = avoid_first
    while remaining:
        counts = {}
        for it in remaining:
            author = it.get("author")
            counts[author] = counts.get(author, 0) + 1
        candidates = [it for it in remaining if it.get("author") != last_author]
        if not candidates:
            candidates = remaining
        pick = max(candidates, key=lambda it: counts[it.get("author")])
        remaining.remove(pick)
        result.append(pick)
        last_author = pick.get("author")
    return result


class _BotDirectory:
    """Read-only channel/presence directory for the plugin.

    The PluginContext deliberately has no discovery surface, so
    the serve composition hands the plugin this small read-only
    view over the Bot it composed: the follow-me lookup needs a
    community's voice channels, and it is a synchronous helper
    (its callers run it in an executor), so it reads presence
    synchronously too.
    """

    def __init__(self, bot):
        self._bot = bot

    def voice_channels(self, community_id):
        comm = self._bot.communities.get(community_id) or {}
        return [ch for ch in comm.get("channels", []) if ch.get("type") == 4]

    def members(self, community_id, channel_id):
        return self._bot._voice_members(community_id, channel_id)


class _DashboardIO:
    """The dashboard's channel to the bot's chat watcher.

    DOCUMENTED EXCEPTION (guide, ADR-009): the pinned dashboard
    keeps using the Bot-internal watcher path until a future
    ``ctx.pin`` is approved. The dashboard adopts this bot's own
    earlier message carrying the marker, which the ctx.edit
    record (in-memory, per process) can never see, so it cannot
    go through the PluginContext today. The serve composition
    hands the plugin this bundle; everything else the plugin
    does goes through its PluginContext.
    """

    def __init__(self, bot):
        self._bot = bot

    @property
    def self_id(self):
        return self._bot.self_id

    def container_map(self):
        return self._bot.container_map()

    async def fetch(self, container_id, limit):
        return await run_blocking(self._bot.watcher.fetch, container_id, limit)

    async def send(self, container_id, text):
        return await run_blocking(self._bot.watcher.send, container_id, text)

    async def edit(self, container_id, message_id, text):
        return await run_blocking(
            self._bot.watcher.edit, container_id, message_id, text
        )

    async def pin(self, container_id, message_id):
        return await run_blocking(self._bot.watcher.pin, container_id, message_id)


class MusicPlugin:
    """The music bot as a plugin (Std section 4).

    All of the music state lives here, in the plugin. Everything
    it registers goes through its PluginContext, its voice goes
    through ``ctx.voice`` (join, play, pause, stop, leave), and
    its background work runs through ``ctx.spawn``. The serve
    entrypoint composes a plain Bot and loads this plugin into
    it: the plugin neither subclasses nor holds the Bot.

    Two constructor-injected bundles are the documented
    exceptions: the channel directory (the context has no
    discovery surface; follow-me needs a community's voice
    channels) and the dashboard IO (the pinned dashboard keeps
    the Bot-internal watcher path until ``ctx.pin`` is approved;
    see the guide and ADR-009). A third constructor argument,
    ``voice_backend``, is not an exception but the test
    injection point (a provisional rootbot.testing
    FakeVoiceBackend); production composition never passes one.

    Teardown follows the owner's reload decision (2026-11-29):
    stop playback, leave voice, and leave no tasks behind. The
    framework removes the plugin's handlers and sweeps any voice
    connection the plugin still holds.
    """

    name = "music"
    version = "1.0.0"
    api_version = 1
    requires_framework = ">=0.2,<0.3"
    dependencies = ()

    def __init__(self, cfg, *, directory, dashboard, voice_backend=None):
        self.cfg = cfg
        self._directory = directory
        self._dashboard = dashboard
        # Public test injection point: a rootbot.testing
        # FakeVoiceBackend (provisional) whose connections
        # preset_voice() installs. Production composition never
        # passes one; joins then go through ctx.voice as usual.
        self.voice_backend = voice_backend
        self._ctx = None
        self.queue = []
        self._conn = None
        self.current = None
        self.play_task = None
        self.voice_container = None
        self.voice_community = None
        self.loop_mode = "off"
        self.volume = 100
        self.interrupted = False
        self.leave_now = False
        self.picks = {}
        self.idle_task = None
        self.pending_voice = None
        self.autoplay = False
        self.history = []
        self.dashboard_id = None
        self.dashboard_container = None
        self.dashboard_pinned = False
        self.dashboard_last_content = None
        self.dashboard_last_edit = 0
        self._reconnect_rand = random.random
        self._watchdog_last = 0.0
        self._voice_seen_connected = False
        self._reconnect_task = None
        self._queue_lock = None
        self._queue_lock_loop = None
        self._queue_generation = 0

    @property
    def allow_direct_urls(self):
        """Whether users may paste non-provider URLs (default off).

        Read from the serve config key ``allow_direct_urls``. A
        direct URL, when enabled, goes to the resolver and then
        through play_url's framework validation like any stream
        URL; while disabled it is refused in cmd_play before any
        resolver sees it.
        """
        return bool(self.cfg.get("allow_direct_urls", False))

    @property
    def player(self):
        """The current connection's player, or None.

        Read by the dashboard paths (``playback_state`` and
        ``_elapsed``) for the two values the facade's
        plain-values surface does not expose: the player's
        paused flag while a track is loaded, and its
        played-seconds once the track's run has ended. There is
        deliberately NO setter: connections are created by
        ``ctx.voice`` or, in this example's tests, by the
        injected voice backend (see :meth:`preset_voice`). The
        boundary test names this read as an explicit exception.
        """
        return self._conn._player if self._conn is not None else None

    def preset_voice(self, player=None):
        """Install the injected voice backend's connection (tests only).

        The framework-supported test seam: with a voice backend
        injected through the constructor, this wraps the
        backend's scripted player in a real framework connection,
        exactly the state a join would have produced, so the
        example's suites can drive the engine without a live
        session. ``player``, when given, is scripted into the
        backend first. The engine itself never calls this;
        production joins go through ``ctx.voice``. Raises
        RuntimeError when no backend was injected.
        """
        if self.voice_backend is None:
            raise RuntimeError(
                "preset_voice needs an injected voice backend: pass "
                "voice_backend=... where the plugin is composed "
                "(rootbot.testing.FakeVoiceBackend)"
            )
        if player is not None:
            self.voice_backend.script(player)
        self._conn = self.voice_backend.connect(
            self.name,
            self.voice_community or self.cfg.get("community_id"),
            self.voice_container or self.cfg.get("container_id"),
        )

    async def setup(self, ctx):
        # Registration only: everything below is synchronous
        # bookkeeping through the PluginContext, attributed to
        # "music" by the framework, so the serve composition can
        # load the plugin before any event loop exists.
        self._ctx = ctx

        @ctx.event
        async def on_ready(bot):
            await self.setup_dashboard()

        @ctx.event
        async def on_tick(bot):
            await self.refresh_dashboard()
            await self.voice_watchdog()

        @ctx.event
        async def on_message(message):
            text = (message.content or "").strip()
            if len(text) == 1 and text.isdigit():
                if await self.gate(message):
                    await self.handle_pick(message, text)

        @ctx.before_dispatch
        async def _gate(ctx):
            return await self.gate(ctx.message)

        @ctx.after_dispatch
        async def _dashboard(ctx):
            await self.refresh_dashboard()

        @ctx.command("ping")
        async def _ping(ctx):
            await ctx.reply("pong")

        @ctx.command("help")
        async def _help(ctx):
            await ctx.reply(HELP_TEXT)

        @ctx.command("play")
        async def _play(ctx):
            await self.cmd_play(ctx.message, ctx.args)

        @ctx.command("pause")
        async def _pause(ctx):
            await self.cmd_pause(ctx.message)

        @ctx.command("resume")
        async def _resume(ctx):
            await self.cmd_resume(ctx.message)

        @ctx.command("skip")
        async def _skip(ctx):
            await self.cmd_skip(ctx.message)

        @ctx.command("stop")
        async def _stop(ctx):
            await self.cmd_stop(ctx.message)

        @ctx.command("queue")
        async def _queue(ctx):
            await self.cmd_queue(ctx.message)

        @ctx.command("np")
        async def _np(ctx):
            await self.cmd_np(ctx.message)

        @ctx.command("vol")
        async def _vol(ctx):
            await self.cmd_vol(ctx.message, ctx.args)

        @ctx.command("loop")
        async def _loop(ctx):
            await self.cmd_loop(ctx.message, ctx.args)

        @ctx.command("shuffle")
        async def _shuffle(ctx):
            await self.cmd_shuffle(ctx.message)

        @ctx.command("autoplay")
        async def _autoplay(ctx):
            await self.cmd_autoplay(ctx.message, ctx.args)

        @ctx.command("remove")
        async def _remove(ctx):
            await self.cmd_remove(ctx.message, ctx.args)

        @ctx.command("clear")
        async def _clear(ctx):
            await self.cmd_clear(ctx.message)

    async def teardown(self, ctx):
        self.interrupted = True
        if self._conn is not None:
            self._conn.stop()
        # The playback loop's exit path leaves voice itself when
        # leave_now is set; without it, it would schedule an idle
        # leave and linger as a task after the plugin is gone.
        self.leave_now = True
        self.cancel_idle()
        if self._reconnect_task is not None:
            self._reconnect_task.cancel()
            self._reconnect_task = None
        play_task = self.play_task
        if play_task is not None:
            play_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await play_task
        await self.leave_voice()
        self.current = None
        self.picks.clear()

    async def say(self, container_id, text):
        await self._ctx.send(container_id, text)

    @property
    def playback_state(self):
        """The typed playback state (Std section 31), derived from
        the one writer of each piece: the playback loop owns
        ``current``, the player owns ``paused``."""
        if self.current is None:
            return PlaybackState.IDLE
        player = self.player
        if player is not None and player.paused:
            return PlaybackState.PAUSED
        return PlaybackState.PLAYING

    def _elapsed(self):
        """Seconds played of the current track, for the cards.

        While the connection is mid-track its position is the
        track position (it accumulates across reconnect resumes);
        otherwise the player's own played-seconds is the value
        the cards have always shown.
        """
        if self._conn is not None and self._conn.state is not PlaybackState.IDLE:
            return self._conn.position
        player = self.player
        return player.played_seconds() if player is not None else 0

    def progress_row(self, item, elapsed, paused=False):
        total = item["duration"] / 1000 if item.get("duration") else None
        marker = "||" if paused else ">"
        return (
            f"{marker} {fmt_time(elapsed)} "
            f"{progress_bar(elapsed, total)} {fmt_time(total)}"
        )

    def np_card(self, item, elapsed):
        paused = self.playback_state is PlaybackState.PAUSED
        lines = [
            box_top("NOW PLAYING"),
            box_row(item["title"]),
            box_sep(),
            box_row(self.progress_row(item, elapsed, paused)),
            box_row(f"Vol {self.volume}  Queue: {len(self.queue)}"),
            box_sep(),
        ]
        return fenced_box(lines)

    def dashboard_target(self):
        cid = os.environ.get("ROOTBOT_DASHBOARD_CHANNEL") or self.cfg.get(
            "dashboard_container_id"
        )
        if not cid:
            return None
        community_id = self._dashboard.container_map().get(cid)
        if community_id is None:
            return None
        return cid, community_id

    def render_dashboard(self):
        lines = [box_top("MUSIC DASHBOARD")]
        if self.current:
            state = self.playback_state
            lines.append(box_row("Status: " + state.value.upper()))
            lines.append(box_row(self.current["title"]))
            lines.append(
                box_row(
                    self.progress_row(
                        self.current, self._elapsed(), state is PlaybackState.PAUSED
                    )
                )
            )
        else:
            lines.append(box_row("Status: IDLE"))
            lines.append(box_row("Nothing playing"))
            lines.append(box_row("!play <song> to start"))
        lines.append(box_sep())
        lines.append(box_row(f"Vol {self.volume}  Loop: {self.loop_mode}"))
        autoplay = "on" if self.autoplay else "off"
        lines.append(box_row(f"Autoplay: {autoplay}"))
        lines.append(box_sep())
        if self.queue:
            lines.append(box_row(f"Up next ({len(self.queue)}):"))
            for i, item in enumerate(self.queue[:5], 1):
                dur = item["duration"] / 1000 if item.get("duration") else None
                lines.append(box_row(f"{i}. {item['title']} ({fmt_time(dur)})"))
            if len(self.queue) > 5:
                lines.append(box_row(f"...and {len(self.queue) - 5} more"))
        else:
            lines.append(box_row("Queue: empty"))
        lines.append(box_sep())
        lines.append(box_row("!play !pause !skip !queue"))
        lines.append(box_row("!help for all commands"))
        lines.append(box_sep())
        return fenced_box(lines)

    async def setup_dashboard(self):
        target = self.dashboard_target()
        if not target:
            print("serve: dashboard disabled (no channel configured/found)", flush=True)
            return
        cid, _community_id = target
        self.dashboard_container = cid
        try:
            recent = await self._dashboard.fetch(cid, 50)
        except Exception as e:
            print("serve: dashboard fetch error:", repr(e), flush=True)
            return
        for m in recent:
            content = m.get("content") or ""
            if m["user_id"] == self._dashboard.self_id and DASHBOARD_MARKER in (
                content.lower()
            ):
                self.dashboard_id = m["id"]
                break
        if self.dashboard_id:
            print(f"serve: dashboard adopted message {self.dashboard_id}", flush=True)
            await self.refresh_dashboard(force=True)
            return
        content = self.render_dashboard()
        try:
            mid = await self._dashboard.send(cid, content)
        except Exception as e:
            print("serve: dashboard create error:", repr(e), flush=True)
            return
        if not mid:
            print("serve: dashboard create returned no message id", flush=True)
            return
        self.dashboard_id = mid
        self.dashboard_last_content = content
        self.dashboard_last_edit = time.time()
        print(f"serve: dashboard created message {mid}", flush=True)
        try:
            await self._dashboard.pin(cid, mid)
            self.dashboard_pinned = True
            print("serve: dashboard pinned", flush=True)
        except Exception as e:
            print(
                "serve: dashboard pin failed (continuing unpinned):",
                repr(e),
                flush=True,
            )

    async def refresh_dashboard(self, force=False):
        if not self.dashboard_id or not self.dashboard_container:
            return
        content = self.render_dashboard()
        if content == self.dashboard_last_content:
            return
        now = time.time()
        if not force and now - self.dashboard_last_edit < DASHBOARD_MIN_EDIT_SECONDS:
            return
        try:
            await self._dashboard.edit(
                self.dashboard_container,
                self.dashboard_id,
                content,
            )
        except Exception as e:
            print("serve: dashboard edit error:", repr(e), flush=True)
            return
        self.dashboard_last_content = content
        self.dashboard_last_edit = now

    def find_author_voice(self, user_id, community_id):
        for ch in self._directory.voice_channels(community_id):
            try:
                members = self._directory.members(community_id, ch["id"])
            except Exception as e:
                print("serve: presence error:", repr(e), flush=True)
                continue
            if user_id in [m.user_id for m in members]:
                return ch["id"]
        return None

    async def prepare_voice(self, msg):
        if self._conn:
            return True
        target = await run_blocking(
            self.find_author_voice, msg["user_id"], msg["community_id"]
        )
        if not target:
            await self.say(
                msg["container_id"], "Join a voice channel first, then !play."
            )
            return False
        self.pending_voice = (msg["community_id"], target)
        return True

    async def gate(self, msg):
        if not self._conn or not self.voice_container:
            return True
        try:
            members = await self._ctx.voice.members(
                self.voice_community, self.voice_container
            )
        except Exception as e:
            print("serve: gate presence error:", repr(e), flush=True)
            return True
        if msg["user_id"] in [m.user_id for m in members]:
            return True
        await self.say(msg["container_id"], "Join my voice channel to control the bot.")
        return False

    def _on_voice_event(self, event):
        print(f"serve: voice event: {event.value}", flush=True)

    async def ensure_voice(self):
        if self._conn:
            return
        if self.pending_voice:
            community_id, target = self.pending_voice
            self.pending_voice = None
        else:
            community_id, target = self.cfg["community_id"], self.cfg["container_id"]
        # A failed join raises the facade's typed error and
        # leaves nothing behind: no connection, no voice target,
        # exactly the clean state the old hand-rolled cleanup
        # produced (the facade disconnects a half-connected
        # player itself).
        conn = await self._ctx.voice.join(community_id, target)
        self._conn = conn
        self.voice_container = target
        self.voice_community = community_id
        conn.set_volume(self.volume / 100.0)
        conn.on_event(self._on_voice_event)
        print(f"serve: joined voice room {target}", flush=True)

    async def leave_voice(self):
        if self._conn:
            conn = self._conn
            self._conn = None
            self.voice_container = None
            self.voice_community = None
            await conn.leave()
            print("serve: left voice room", flush=True)

    def voice_dropped(self):
        """True when a voice session exists but its transport died.

        The signal is the connection's ``dropped`` flag (set by
        the LiveKit room's disconnect event); a connection whose
        player has no such flag reads as never dropped.
        """
        return self._conn is not None and self._conn.dropped

    async def reconnect_voice(self, notify_container=None):
        """Rejoin the current voice room after a transport drop.

        The dead connection is left first (leaving stops and
        reaps its processes), and each attempt goes through
        ensure_voice, so a failed attempt never installs a
        half-connected player. Attempts are bounded
        (RECONNECT_MAX_ATTEMPTS) with the framework's full-jitter
        backoff slept on the bot's Clock. Returns True on success.

        On exhaustion the voice state is cleared and the bot goes
        idle; the queue is kept, and when ``notify_container`` is
        given the failure is reported there. Playback state is not
        touched: resuming a track that was playing when the
        session dropped is the voice connection's own job (it
        reconnects and resumes at the position reached).
        """
        community_id, target = self.voice_community, self.voice_container
        if self._conn is not None:
            conn = self._conn
            self._conn = None
            with contextlib.suppress(Exception):
                await conn.leave()
        if not community_id or not target:
            return False
        for attempt in range(1, RECONNECT_MAX_ATTEMPTS + 1):
            if self.leave_now:
                break
            self.pending_voice = (community_id, target)
            try:
                await self.ensure_voice()
            except Exception as e:
                print(
                    f"serve: voice reconnect attempt {attempt} failed: {e!r}",
                    flush=True,
                )
            if self._conn is not None and self._conn.connected:
                print("serve: voice reconnected", flush=True)
                return True
            if attempt < RECONNECT_MAX_ATTEMPTS:
                delay = RECONNECT_POLICY.delay_for(attempt, self._reconnect_rand)
                await self._ctx.clock.sleep(delay)
        self.voice_container = None
        self.voice_community = None
        if notify_container:
            await self.say(notify_container, VOICE_DROP_REPLY)
        return False

    async def voice_watchdog(self):
        """One watchdog step: notice a dead session while idle.

        Runs from on_tick, gated to one liveness check per
        VOICE_WATCHDOG_SECONDS of bot-clock time. A drop is the
        connection's ``dropped`` flag, or ``connected`` having
        flipped to False since a previous check saw it up (the
        silent case, where the transport fired no event). Drops
        during playback belong to the voice connection, which
        owns the resume; the watchdog covers the idle session,
        where nothing else is looking at the connection. Idle-drop
        rule: try to reconnect (bounded, via reconnect_voice, in
        the background so the tick never blocks); on failure the
        voice state is cleared and the next !play rejoins from
        scratch.
        """
        now = self._ctx.clock.monotonic()
        if now - self._watchdog_last < VOICE_WATCHDOG_SECONDS:
            return
        self._watchdog_last = now
        conn = self._conn
        if conn is None:
            self._voice_seen_connected = False
            return
        if conn.connected:
            self._voice_seen_connected = True
            return
        dropped = conn.dropped or (self._voice_seen_connected)
        self._voice_seen_connected = False
        if (
            not dropped
            or self.play_task is not None
            or self._reconnect_task is not None
        ):
            return
        self._reconnect_task = self._ctx.spawn(self._watchdog_reconnect())

    async def _watchdog_reconnect(self):
        try:
            await self.reconnect_voice()
        finally:
            self._reconnect_task = None

    def cancel_idle(self):
        if self.idle_task:
            self.idle_task.cancel()
            self.idle_task = None

    def autoplay_enabled(self):
        """Autoplay where the bot is playing: a stored per-community
        setting (T5.6) wins over the runtime !autoplay toggle; with
        nothing stored the toggle is the whole story, exactly as
        before Phase 5."""
        override = self._ctx.settings(self.voice_community).autoplay
        return self.autoplay if override is None else override

    def idle_leave_seconds(self):
        """Idle-leave delay: per-community override or the default."""
        override = self._ctx.settings(self.voice_community).idle_leave_seconds
        return IDLE_LEAVE_SECONDS if override is None else override

    async def idle_leave(self):
        try:
            await self._ctx.clock.sleep(self.idle_leave_seconds())
            if self._conn and not self.current and not self.queue:
                await self.leave_voice()
                print("serve: idle auto-leave", flush=True)
        except asyncio.CancelledError:
            pass

    def schedule_idle_leave(self):
        self.cancel_idle()
        if self._ctx is not None:
            self.idle_task = self._ctx.spawn(self.idle_leave())
        else:
            self.idle_task = asyncio.ensure_future(self.idle_leave())

    async def autoplay_refill(self):
        if not self.autoplay_enabled() or self.leave_now or not self.history:
            return False
        last = self.history[-1]
        video_id = youtube_id(last["url"])
        tracks = []
        if video_id:
            mix_url = f"https://www.youtube.com/watch?v={video_id}&list=RD{video_id}"
            try:
                _kind, tracks = await run_blocking(lavalink_resolve, mix_url)
            except Exception as e:
                print("serve: autoplay load error:", repr(e), flush=True)
                tracks = []
        recent = set()
        for item in self.history[-RECENT_FILTER:]:
            vid = youtube_id(item["url"])
            if vid:
                recent.add(vid)
        fresh = []
        for track in tracks:
            vid = youtube_id(track["url"])
            if vid and vid not in recent:
                recent.add(vid)
                fresh.append(track)
            if len(fresh) >= AUTOPLAY_REFILL:
                break
        if not fresh:
            await self.say(last["container_id"], "Autoplay: no related tracks found.")
            return False
        msg = {"container_id": last["container_id"]}
        for track in fresh:
            self.queue.append(self.make_item(track, msg))
        await self.say(last["container_id"], "Autoplay: queued related tracks")
        return True

    def _queue_lock_for_loop(self):
        """The lock serializing queue mutations and playback starts.

        Created lazily per event loop: asyncio locks bind to the
        loop that first waits on them, and tests drive one bot from
        several asyncio.run() calls. Production runs a single loop
        forever, so there the lock is created exactly once.
        """
        loop = asyncio.get_running_loop()
        if self._queue_lock is None or self._queue_lock_loop is not loop:
            self._queue_lock = asyncio.Lock()
            self._queue_lock_loop = loop
        return self._queue_lock

    async def _finish_play(self, msg, generation, apply, *, needs_voice=True):
        """Land a resolved play, unless a stop/clear superseded it.

        ``generation`` is the queue generation the play started
        under, captured before resolving; ``apply`` performs the
        queue mutation (enqueue, playlist append, pick offer).
        Resolution happened outside the queue lock — it is slow
        I/O and must not serialize later commands behind it — so
        the generation is checked twice: once before joining voice
        (a superseded play does not join), and again under the
        queue lock around ``apply`` itself, which makes the check
        and the mutation atomic against the stop/clear that bumps
        the generation under the same lock. A superseded play is
        discarded with a reply: never enqueued, never started.
        """
        cid = msg["container_id"]
        if generation != self._queue_generation:
            await self.say(cid, PLAY_CANCELLED_REPLY)
            return
        if needs_voice and not await self.prepare_voice(msg):
            return
        async with self._queue_lock_for_loop():
            if generation != self._queue_generation:
                stale = True
            else:
                stale = False
                await apply()
        if stale:
            await self.say(cid, PLAY_CANCELLED_REPLY)

    def _refresh_for(self, item):
        """The play_url refresh callback for one queue item.

        The URL handed to the connection is the track's provider
        locator; the serve player resolves it fresh on every open
        (Lavalink stream or yt-dlp), so a reconnect-resume simply
        re-opens the same locator.
        """
        url = item["url"]

        async def refresh():
            return url

        return refresh

    async def playback_loop(self):
        try:
            while True:
                # The track-start section takes the queue lock, so
                # it is atomic against the serialized commands: a
                # stop either lands before it (the queue it cleared
                # stays cleared and nothing starts) or after it
                # (the started track is there for the stop to
                # interrupt). Playback itself runs unlocked.
                async with self._queue_lock_for_loop():
                    if not self.queue:
                        if not await self.autoplay_refill():
                            break
                    item = self.queue.pop(0)
                    self.current = item
                    self.history.append(item)
                    self.history = self.history[-HISTORY_KEEP:]
                    await self.ensure_voice()
                    await self.say(item["container_id"], self.np_card(item, 0))
                duration_s = item["duration"] / 1000 if item.get("duration") else None
                dur_label = f"{duration_s:.0f}s" if duration_s else "unknown"
                print(
                    f"serve: track start: {item['title']} ({dur_label})",
                    flush=True,
                )
                conn = self._conn
                while True:
                    resumed = False
                    offset = 0.0
                    played = 0.0
                    reason = "natural"
                    while True:
                        self.interrupted = False
                        await conn.play_url(
                            item["url"],
                            seek=offset,
                            refresh=self._refresh_for(item),
                        )
                        finish = await conn.wait_finished()
                        played = conn.position
                        if finish is FinishReason.DROPPED:
                            # The connection reconnected with its
                            # bounded policy and gave up: clear the
                            # voice state, keep the queue, and tell
                            # the channel (the old reconnect_voice
                            # exhaustion path, one level up).
                            dead = self._conn
                            self._conn = None
                            self.voice_container = None
                            self.voice_community = None
                            if dead is not None:
                                with contextlib.suppress(Exception):
                                    await dead.leave()
                            await self.say(item["container_id"], VOICE_DROP_REPLY)
                            reason = "dropped"
                            break
                        if finish is FinishReason.FAILED:
                            raise VoicePlaybackError(
                                f"playback failed for {item['title']!r}"
                            )
                        if finish is FinishReason.STOPPED or self.interrupted:
                            reason = "stopped" if self.leave_now else "skipped"
                            break
                        if duration_s and played < duration_s * 0.9 and not resumed:
                            resumed = True
                            offset = played
                            print(
                                f"serve: track early-eof: {item['title']} at "
                                f"{played:.0f}s of {dur_label}, resuming once",
                                flush=True,
                            )
                            continue
                        if duration_s and played < duration_s * 0.9:
                            reason = "early-eof"
                        break
                    print(
                        f"serve: track end: {item['title']} played "
                        f"{played:.0f}s of {dur_label} reason={reason}",
                        flush=True,
                    )
                    if reason in ("skipped", "stopped", "dropped"):
                        break
                    if self.loop_mode == "track":
                        continue
                    if self.loop_mode == "queue":
                        self.queue.append(item)
                    break
                self.current = None
        finally:
            self.current = None
            self.play_task = None
            if self.leave_now:
                self.leave_now = False
                await self.leave_voice()
            else:
                self.schedule_idle_leave()

    def kick_playback(self):
        self.cancel_idle()
        if not self.play_task:
            if self._ctx is not None:
                self.play_task = self._ctx.spawn(self.playback_loop())
            else:
                self.play_task = asyncio.ensure_future(self.playback_loop())

    def make_item(self, track, msg):
        return {
            "title": track["title"],
            "url": track["url"],
            "duration": track.get("duration"),
            "author": track.get("author"),
            "container_id": msg["container_id"],
        }

    async def enqueue(self, msg, track, announce=True):
        self.queue.append(self.make_item(track, msg))
        if announce and (self.current or len(self.queue) > 1):
            await self.say(
                msg["container_id"], f"Queued #{len(self.queue)}: {track['title']}"
            )
        self.kick_playback()

    async def cmd_play(self, msg, arg):
        cid = msg["container_id"]
        if not arg:
            await self.say(cid, "Usage: !play <youtube url or search terms>")
            return
        arg = clean_query(arg)
        # The queue generation this play starts under. Resolution
        # below runs outside the queue lock (slow I/O); if a !stop
        # or !clear lands while it runs, the generation moves and
        # _finish_play discards the result instead of resurrecting
        # playback the user just killed.
        generation = self._queue_generation
        if youtube_id(arg) or arg.startswith("http"):
            if (
                arg.startswith("http")
                and not is_provider_url(arg)
                and not self.allow_direct_urls
            ):
                # Refused before any resolver sees it (Std §4).
                await self.say(cid, DIRECT_URL_REPLY)
                return
            try:
                kind, tracks = await run_blocking(lavalink_resolve, arg)
            except Exception as e:
                print("serve: play resolve error:", repr(e), flush=True)
                await self.say(cid, PROVIDER_DOWN_REPLY)
                return
            if not tracks:
                await self.say(cid, "Could not find that track.")
                return
            if kind == "playlist":
                items = [self.make_item(track, msg) for track in tracks]

                async def apply_playlist():
                    for item in items:
                        self.queue.append(item)
                    await self.say(cid, f"Queued playlist: {len(tracks)} tracks")
                    self.kick_playback()

                await self._finish_play(msg, generation, apply_playlist)
            else:
                track = tracks[0]

                async def apply_track():
                    await self.enqueue(msg, track)

                await self._finish_play(msg, generation, apply_track)
            return
        try:
            results = await run_blocking(lavalink_search, arg, 5)
        except Exception as e:
            print("serve: play search error:", repr(e), flush=True)
            await self.say(cid, PROVIDER_DOWN_REPLY)
            return
        if not results:
            await self.say(cid, "Could not find that track.")
            return
        if len(results) == 1:
            track = results[0]

            async def apply_single():
                await self.enqueue(msg, track)

            await self._finish_play(msg, generation, apply_single)
            return
        lines = [box_top("PICK A TRACK")]
        for i, track in enumerate(results, 1):
            dur = track["duration"] / 1000 if track.get("duration") else None
            lines.append(box_row(f"{i}. {track['title']} ({fmt_time(dur)})"))
        lines.append(box_sep())
        lines.append(box_row(f"Reply 1-{len(results)} to pick"))
        lines.append(box_sep())
        card = fenced_box(lines)

        async def apply_pick():
            # The pick carries the search's generation: answering
            # it after a stop/clear discards instead of playing.
            self.picks[(msg["user_id"], cid)] = {
                "tracks": results,
                "expires": time.time() + PICK_TIMEOUT_SECONDS,
                "generation": generation,
            }
            await self.say(cid, card)

        await self._finish_play(msg, generation, apply_pick, needs_voice=False)

    async def handle_pick(self, msg, text):
        key = (msg["user_id"], msg["container_id"])
        pick = self.picks.get(key)
        if not pick:
            return
        if time.time() > pick["expires"]:
            del self.picks[key]
            return
        n = int(text)
        if not 1 <= n <= len(pick["tracks"]):
            return
        track = pick["tracks"][n - 1]
        del self.picks[key]
        # The tracks were resolved by the search that offered the
        # pick, so there is nothing to resolve here; the pick is
        # still a deferred enqueue from before any stop/clear that
        # landed since, so it lands through the same generation
        # guard as a fresh play.
        generation = pick.get("generation", self._queue_generation)

        async def apply_pick():
            await self.enqueue(msg, track)

        await self._finish_play(msg, generation, apply_pick)

    async def cmd_pause(self, msg):
        if not self.current or not self._conn:
            await self.say(msg["container_id"], "Nothing is playing.")
        elif self.playback_state is PlaybackState.PAUSED:
            await self.say(msg["container_id"], "Already paused.")
        else:
            self._conn.pause()
            await self.say(msg["container_id"], "Paused.")

    async def cmd_resume(self, msg):
        if not self.current or not self._conn:
            await self.say(msg["container_id"], "Nothing is playing.")
        elif self.playback_state is not PlaybackState.PAUSED:
            await self.say(msg["container_id"], "Not paused.")
        else:
            self._conn.resume()
            await self.say(msg["container_id"], "Resumed.")

    @_serialized
    async def cmd_skip(self, msg):
        if self.current and self._conn:
            self.interrupted = True
            self._conn.stop()
            await self.say(msg["container_id"], "Skipped: " + self.current["title"])
        else:
            await self.say(msg["container_id"], "Nothing is playing.")

    @_serialized
    async def cmd_stop(self, msg):
        # Bump the queue generation first (under the lock, so the
        # bump is atomic against a landing play's check): any play
        # still resolving discards its result instead of
        # enqueueing behind this stop.
        self._queue_generation += 1
        self.queue.clear()
        if self._conn:
            self.interrupted = True
            self._conn.stop()
            if self.play_task:
                self.leave_now = True
            else:
                self.cancel_idle()
                await self.leave_voice()
        await self.say(msg["container_id"], "Stopped.")

    async def cmd_queue(self, msg):
        if not self.queue and not self.current:
            await self.say(msg["container_id"], "Queue is empty.")
            return
        lines = [box_top(f"QUEUE - {len(self.queue)} TRACKS")]
        if self.current:
            lines.append(box_row("> " + self.current["title"]))
        if self.queue:
            if self.current:
                lines.append(box_sep())
            for i, item in enumerate(self.queue[:10], 1):
                dur = item["duration"] / 1000 if item.get("duration") else None
                lines.append(box_row(f"{i}. {item['title']} ({fmt_time(dur)})"))
            if len(self.queue) > 10:
                lines.append(box_row(f"...and {len(self.queue) - 10} more"))
        lines.append(box_sep())
        await self.say(msg["container_id"], fenced_box(lines))

    async def cmd_np(self, msg):
        if not self.current or not self._conn:
            await self.say(msg["container_id"], "Nothing is playing.")
            return
        await self.say(msg["container_id"], self.np_card(self.current, self._elapsed()))

    async def cmd_vol(self, msg, arg):
        cid = msg["container_id"]
        if not arg:
            await self.say(cid, f"Volume: {self.volume}%")
            return
        try:
            value = int(arg)
        except ValueError:
            await self.say(cid, "Usage: !vol <0-100>")
            return
        self.volume = max(0, min(100, value))
        if self._conn:
            self._conn.set_volume(self.volume / 100.0)
        await self.say(cid, f"Volume set to {self.volume}%")

    async def cmd_loop(self, msg, arg):
        modes = ["off", "track", "queue"]
        if arg in modes:
            self.loop_mode = arg
        elif not arg:
            self.loop_mode = modes[(modes.index(self.loop_mode) + 1) % len(modes)]
        else:
            await self.say(msg["container_id"], "Usage: !loop <off|track|queue>")
            return
        await self.say(msg["container_id"], f"Loop: {self.loop_mode}")

    @_serialized
    async def cmd_shuffle(self, msg):
        if not self.queue:
            await self.say(msg["container_id"], "Queue is empty.")
            return
        avoid = self.current.get("author") if self.current else None
        self.queue = smart_shuffle(self.queue, avoid_first=avoid)
        await self.say(msg["container_id"], "Smart-shuffled the queue.")

    async def cmd_autoplay(self, msg, arg):
        if arg == "on":
            self.autoplay = True
        elif arg == "off":
            self.autoplay = False
        elif not arg:
            self.autoplay = not self.autoplay
        else:
            await self.say(msg["container_id"], "Usage: !autoplay <on|off>")
            return
        await self.say(
            msg["container_id"], f"Autoplay: {'on' if self.autoplay else 'off'}"
        )

    @_serialized
    async def cmd_remove(self, msg, arg):
        cid = msg["container_id"]
        try:
            n = int(arg)
        except ValueError:
            await self.say(cid, "Usage: !remove <n>")
            return
        if not 1 <= n <= len(self.queue):
            await self.say(cid, "No such queue entry.")
            return
        item = self.queue.pop(n - 1)
        await self.say(cid, "Removed: " + item["title"])

    @_serialized
    async def cmd_clear(self, msg):
        # Same generation bump as !stop: a play resolving across
        # this clear discards rather than refilling the queue.
        self._queue_generation += 1
        count = len(self.queue)
        self.queue.clear()
        if count:
            await self.say(msg["container_id"], f"Cleared {count} queued track(s).")
        else:
            await self.say(msg["container_id"], "Queue is already empty.")


class ServeBot:
    """The serve composition: a plain Bot with the music plugin.

    NOT a Bot subclass (Std section 4): the Bot is composed, the
    music features live in MusicPlugin, and this class only wires
    the two together. Attribute access forwards: music state and
    behaviour (queue, the cmd_* engine, the dashboard) to
    the plugin, everything else (watcher, communities, api,
    commands, plugin management, discovery) to the Bot, so the
    serve entrypoint and this example's test suites drive the
    composition through one object, exactly as they drove the
    subclass before.

    ``voice_backend`` is the test injection point: a
    rootbot.testing FakeVoiceBackend (provisional) is bound to
    the composed Bot and handed to the plugin, whose
    preset_voice() hook then installs its connections. The serve
    entrypoint never passes one.
    """

    def __init__(self, api, cfg, *, voice_backend=None):
        bot = Bot(
            api=api,
            config=BotConfig(
                prefix="!",
                community_id=cfg.get("community_id"),
                container_id=cfg.get("container_id"),
                communities=cfg.get("communities") or [],
            ),
        )
        bot.voice_player_factory = _serve_player_factory
        if voice_backend is not None:
            voice_backend.bind(bot)
        plugin = MusicPlugin(
            cfg,
            directory=_BotDirectory(bot),
            dashboard=_DashboardIO(bot),
            voice_backend=voice_backend,
        )
        self.__dict__["_bot"] = bot
        self.__dict__["_plugin"] = plugin
        # The bot is assembled through the plugin contract: loading
        # MusicPlugin runs the registration with "music" as the
        # attribution scope. Its setup is registration-only
        # bookkeeping through the PluginContext, so the sync loader
        # can drive the (async-only) setup during __init__, before
        # any event loop exists.
        bot._load_plugin_sync(plugin)

    @property
    def bot(self):
        """The composed Bot (framework state and operations)."""
        return self.__dict__["_bot"]

    @property
    def plugin(self):
        """The music plugin (all music state and behaviour)."""
        return self.__dict__["_plugin"]

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        plugin = self.__dict__.get("_plugin")
        if plugin is not None and hasattr(plugin, name):
            return getattr(plugin, name)
        bot = self.__dict__.get("_bot")
        if bot is not None:
            return getattr(bot, name)
        raise AttributeError(name)

    def __setattr__(self, name, value):
        if name in ("_bot", "_plugin"):
            self.__dict__[name] = value
            return
        plugin = self.__dict__.get("_plugin")
        if plugin is not None and hasattr(plugin, name):
            setattr(plugin, name, value)
            return
        bot = self.__dict__.get("_bot")
        if bot is not None and hasattr(bot, name):
            setattr(bot, name, value)
            return
        if plugin is not None:
            setattr(plugin, name, value)
        else:
            self.__dict__[name] = value

    async def handle(self, msg):
        if not isinstance(msg, Message):
            msg = Message.from_dict(msg)
        await self.__dict__["_bot"].dispatch(msg)

    async def run(self):
        await self.__dict__["_bot"].start()


async def main():
    try:
        token = load_token()
    except TokenMissingError as e:
        raise SystemExit(str(e))
    cfg = load_cfg()
    api = RootApi(token)
    # Both paths below (serve, and the direct Player smoke paths)
    # convert audio with ffmpeg; fail at startup with the clear
    # message instead of mid-playback with a FileNotFoundError.
    require_ffmpeg()
    if len(sys.argv) > 1 and sys.argv[1] == "serve":
        await ServeBot(api, cfg).run()
        return
    backend, url, jwt = api.session_create(cfg["community_id"], cfg["container_id"])
    print("backend:", backend)
    # Host only, never a full URL (Std section 4): URLs in this
    # path can carry signed query strings.
    print("livekit host:", urlparse(url).hostname)
    player = Player(url, jwt)
    await player.connect()
    print("joined room as:", player.room.local_participant.identity)
    if len(sys.argv) > 1 and sys.argv[1] == "tone":
        await player.play_tone(seconds=10)
    elif len(sys.argv) > 2 and sys.argv[1] == "play":
        proc = open_stream(player, sys.argv[2])
        await player.play_process(proc)
    await player.disconnect()
    print("done")


if __name__ == "__main__":
    asyncio.run(main())
