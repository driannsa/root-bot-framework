"""The framework voice surface: protocols and process ownership (ADR-005).

Voice is first-class but optional. This module is the seam: it
defines what a voice session, a player, an audio source and a track
provider *are*, as :class:`typing.Protocol`s, plus the subprocess
ownership primitives every audio pipeline here needs. It imports
nothing from LiveKit and nothing from the concrete implementations
(:mod:`rootbot.voice.player`, :mod:`examples.musicbot.music`);
those adapt to the
protocols, and bot logic can be tested against the fakes in
:mod:`rootbot.testing` without either backend installed.

There is deliberately no ``Track`` protocol:
:class:`rootbot.core.models.Track`
already is the track metadata type (title, url, duration, author),
and providers return it directly.
"""

import asyncio
import contextlib
import shutil
import subprocess
from collections.abc import AsyncIterator, Callable
from enum import StrEnum
from typing import IO, Any, Protocol, runtime_checkable

from rootbot.core.models import Track
from rootbot.diagnostics import SetupError, entry_for_id
from rootbot.errors import ConfigError


class _FfmpegSetupError(SetupError, ConfigError):
    """Missing ffmpeg (RB-E005): a ConfigError (the type this
    module has always raised for it) that is also the error
    table's SetupError, on the WaitTimeoutError dual-inheritance
    precedent."""


__all__ = [
    "AudioSource",
    "ChunkedStreamSource",
    "FinishReason",
    "OwnedProcess",
    "PlaybackState",
    "TrackProvider",
    "VoiceEvent",
    "VoicePlayer",
    "VoiceSession",
    "live_processes",
    "require_ffmpeg",
    "spawn_process",
]


def require_ffmpeg() -> str:
    """The path to the ``ffmpeg`` binary, or a clear error.

    Every audio conversion in the framework shells out to ffmpeg,
    and a missing binary otherwise surfaces as a bare
    ``FileNotFoundError`` deep inside playback (that is how CI run
    #16 failed, invisibly, on all three Python legs). Call this at
    startup when voice is enabled, and at the point of conversion,
    so the failure names the problem and the fix.
    """
    path = shutil.which("ffmpeg")
    if path is None:
        raise _FfmpegSetupError(entry_for_id("RB-E005"))
    return path


@runtime_checkable
class VoiceSession(Protocol):
    """A joined voice session: connect, disconnect, report state.

    ``dropped`` is the drop-detection surface: it turns True when
    the transport reports the session is gone (or a watchdog infers
    it from ``connected`` flipping), and resets on connect and on an
    intentional disconnect. Consumers poll it; nothing here pushes.
    """

    connected: bool
    dropped: bool

    async def connect(self) -> None: ...

    async def disconnect(self) -> None: ...


@runtime_checkable
class VoicePlayer(VoiceSession, Protocol):
    """A voice session that plays audio processes into the room.

    This is the surface the music bot consumes; ``rootbot.voice.Player``
    is the LiveKit implementation. ``proc`` is the conversion process
    currently playing (ffmpeg) and ``feed`` its input process
    (curl/yt-dlp); both are owned processes, stopped and reaped by
    :meth:`stop_current`.

    A URL is opened through :meth:`open_url_stream`, never by
    handing it to ffmpeg: the implementation fetches it through
    the validating fetcher (``rootbot.voice.fetch``) and returns the
    conversion process plus the fetch pipe that owns the fetch
    task (None when the implementation opened the bytes itself,
    e.g. a provider locator resolved by a subprocess). The caller
    closes the pipe when the segment ends.
    """

    gain: float
    paused: bool
    last_elapsed: float
    on_disconnect: "Callable[[], None] | None"
    proc: "OwnedProcess | None"
    feed: "OwnedProcess | None"

    async def play_process(self, proc: "OwnedProcess") -> None: ...

    async def open_url_stream(
        self, url: str, seek: float = 0, policy: Any = None
    ) -> "tuple[OwnedProcess, Any]": ...

    def stream_feed(
        self, feed_proc: "OwnedProcess", seek: float = 0
    ) -> "OwnedProcess": ...

    def stream_ytdlp(self, url: str, seek: float = 0) -> "OwnedProcess": ...

    def stop_current(self) -> None: ...

    def set_paused(self, value: bool) -> None: ...

    def played_seconds(self) -> float: ...


@runtime_checkable
class AudioSource(Protocol):
    """Anything that yields PCM frames: an async iterator of bytes."""

    def __aiter__(self) -> AsyncIterator[bytes]: ...


@runtime_checkable
class TrackProvider(Protocol):
    """Search and resolve tracks, behind one interface (ADR-005).

    ``examples.musicbot.music.Lavalink`` is the implementation
    today. Provider
    failures are raised as classified framework errors (ADR-002):
    an unreachable provider is a ``NetworkError``, a rate limit a
    ``RateLimitError``, other HTTP failures an ``APIError``.
    """

    def resolve(self, query: str) -> tuple[str | None, list[Track]]: ...

    def search(self, query: str, limit: int = 5) -> list[Track]: ...

    def load(self, query: str) -> Track | None: ...


class PlaybackState(StrEnum):
    """The typed playback vocabulary consumers derive status from.

    The states a voice connection reports: ``IDLE`` (joined, with
    nothing playing), ``PLAYING`` (a track is streaming) and
    ``PAUSED`` (a track is loaded but held). A string enum, so the
    value compares equal to its name in lowercase ("playing") as
    well as to the member itself.
    """

    IDLE = "idle"
    PLAYING = "playing"
    PAUSED = "paused"


class FinishReason(StrEnum):
    """Why a playback a plugin was waiting on ended (Std §4).

    Returned by ``VoiceConnection.wait_finished``: ``ENDED`` (the
    track played out), ``STOPPED`` (``stop()`` was called),
    ``FAILED`` (playback raised) and ``DROPPED`` (the voice
    transport died and the bounded reconnect gave up).
    """

    ENDED = "ended"
    STOPPED = "stopped"
    FAILED = "failed"
    DROPPED = "dropped"


class VoiceEvent(StrEnum):
    """Connection lifecycle events delivered to ``on_event``
    callbacks (Std §4): the transport ``DROPPED``, the connection
    ``RECONNECTED`` (playback resumed on a fresh session), or the
    reconnect ``GAVE_UP`` after its bounded attempts."""

    DROPPED = "dropped"
    RECONNECTED = "reconnected"
    GAVE_UP = "gave_up"


class ChunkedStreamSource:
    """An :class:`AudioSource` reading fixed-size frames from a stream.

    Reads run in the default executor: a blocking ``read(n)`` on a
    pipe returns up to ``n`` bytes, short only at EOF, and an empty
    read ends the iteration. This is the read mechanism the player
    used inline before Phase 5, extracted unchanged.
    """

    def __init__(self, stream: IO[bytes], chunk_size: int) -> None:
        self._stream = stream
        self._chunk_size = chunk_size

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self

    async def __anext__(self) -> bytes:
        loop = asyncio.get_running_loop()
        data = await loop.run_in_executor(None, self._stream.read, self._chunk_size)
        if not data:
            raise StopAsyncIteration
        return data


_live: dict[int, "OwnedProcess"] = {}


class OwnedProcess:
    """A child process with exactly one owner (T5.2).

    Wraps a sync ``subprocess.Popen[bytes]`` — the streaming model
    here is sync processes whose output is read in the executor.
    Ownership means lifecycle control, not time limits: streaming
    reads never gain a timeout (a track is as long as it is), but
    every child is terminated and reaped by its owner instead of
    being left as a zombie for the garbage collector.

    ``stop()`` terminates, waits up to ``grace`` seconds, escalates
    to ``kill()``, and always reaps. ``reap()`` clears a child that
    already exited, without blocking on one still running.
    """

    def __init__(self, proc: subprocess.Popen[bytes], name: str = "") -> None:
        self._proc = proc
        self.name = name or "process"
        _live[self.pid] = self

    @property
    def pid(self) -> int:
        return self._proc.pid

    @property
    def stdout(self) -> IO[bytes] | None:
        return self._proc.stdout

    @property
    def stdin(self) -> IO[bytes] | None:
        return self._proc.stdin

    @property
    def returncode(self) -> int | None:
        return self._proc.returncode

    def poll(self) -> int | None:
        """Exit code if the child finished (which also reaps it)."""
        rc = self._proc.poll()
        if rc is not None:
            _live.pop(self.pid, None)
        return rc

    def kill(self) -> None:
        self._proc.kill()

    def terminate(self) -> None:
        self._proc.terminate()

    def wait(self, timeout: float | None = None) -> int:
        rc = self._proc.wait(timeout=timeout)
        _live.pop(self.pid, None)
        return rc

    def reap(self) -> int | None:
        """Clear the child if it already exited; never blocks."""
        return self.poll()

    def stop(self, grace: float = 0.2) -> int | None:
        """Terminate the child (kill after ``grace``) and reap it.

        After ``terminate()``, the child's stdout is closed: a
        child blocked writing to a full pipe does not act on
        SIGTERM until the write fails, and closing the parent's
        read end is what fails it (a pipe-blocked ffmpeg otherwise
        sits out the whole grace - the sequence replayed in the
        skip-stall investigation: terminate, then close, and the
        blocked writer exited within 0.5 s). Terminate goes first
        because the close can block while a reader thread is
        parked in ``read()`` on an empty pipe; a terminated child
        EOFs that read and frees the stream. The grace is short
        because the streams stopped here are throwaway audio: a
        hard kill after it loses nothing.
        """
        if self._proc.poll() is None:
            self._proc.terminate()
            stdout = self._proc.stdout
            if stdout is not None:
                with contextlib.suppress(Exception):
                    stdout.close()
            try:
                self._proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait()
        _live.pop(self.pid, None)
        return self._proc.returncode

    def __enter__(self) -> "OwnedProcess":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    def __repr__(self) -> str:
        return f"OwnedProcess(name={self.name!r}, pid={self.pid}, rc={self.returncode})"


def spawn_process(
    args: list[str],
    *,
    name: str = "",
    stdin: IO[bytes] | int | None = None,
    stdout: IO[bytes] | int | None = None,
    stderr: IO[bytes] | int | None = None,
) -> OwnedProcess:
    """The one helper every long-lived child is created through."""
    proc: subprocess.Popen[bytes] = subprocess.Popen(
        args, stdin=stdin, stdout=stdout, stderr=stderr
    )
    return OwnedProcess(proc, name=name or (args[0] if args else "process"))


def live_processes() -> list[OwnedProcess]:
    """Snapshot of owned children still running (the debug surface).

    Asking reaps any child that exited since it was last observed,
    so the list never shows zombies.
    """
    return [owned for owned in list(_live.values()) if owned.poll() is None]
