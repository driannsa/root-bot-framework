import array
import asyncio
import concurrent.futures
import contextlib
import math
import os
import struct
import subprocess
import sys
import threading
import time
from typing import Any

from livekit import rtc

from rootbot.voice.fetch import FetchPipe, FetchPolicy, UrlFetch
from rootbot.voice.session import (
    ChunkedStreamSource,
    OwnedProcess,
    require_ffmpeg,
    spawn_process,
)

__all__ = ["Player", "pipe_to_pcm_args", "scale_pcm"]

SAMPLE_RATE = 48000
CHANNELS = 1
FRAME_MS = 20
SAMPLES_PER_FRAME = SAMPLE_RATE * FRAME_MS // 1000

# ffmpeg only ever reads the pipe the framework feeds it (Std §4):
# playback bytes arrive through the validating fetcher
# (rootbot.voice.fetch) or a provider subprocess, never by handing
# ffmpeg a URL, so no ffmpeg-side redirect follow or DNS lookup
# can leave the checked path. The probe size bounds how much of
# the stream ffmpeg buffers while detecting the format.
FFMPEG_PIPE_WHITELIST = "pipe"
FFMPEG_PROBE_SIZE = 1048576


def pipe_to_pcm_args(seek: float = 0) -> list[str]:
    """The ffmpeg command converting pipe bytes to PCM on stdout.

    The protocol whitelist is always passed: with "pipe" as the
    only allowed protocol, ffmpeg can open nothing but the stdin
    it was given. The seek (when positive) is an output seek,
    exactly what the old URL path used.
    """
    args = [
        "ffmpeg",
        "-protocol_whitelist",
        FFMPEG_PIPE_WHITELIST,
        "-probesize",
        str(FFMPEG_PROBE_SIZE),
        "-i",
        "pipe:0",
    ]
    if seek and seek > 0:
        args += ["-ss", f"{seek:.2f}"]
    args += ["-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "pipe:1"]
    return args


# The voice layer's stop executor (Std §7 pattern, voice-owned:
# Player has no Bot reference, so it cannot use Bot._run_sync).
# Process-scoped and lazy: two workers so a stop submitted while
# a previous one is still reaping never waits behind it for long.
# The pool is never shut down; its threads are named
# "rootbot-voice-stop" and end with the process.
_STOP_EXECUTOR: concurrent.futures.ThreadPoolExecutor | None = None
_STOP_EXECUTOR_LOCK = threading.Lock()


def _get_stop_executor() -> concurrent.futures.ThreadPoolExecutor:
    global _STOP_EXECUTOR
    if _STOP_EXECUTOR is None:
        with _STOP_EXECUTOR_LOCK:
            if _STOP_EXECUTOR is None:
                _STOP_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
                    max_workers=2, thread_name_prefix="rootbot-voice-stop"
                )
    return _STOP_EXECUTOR


def scale_pcm(data: bytes, gain: float) -> bytes:
    samples = array.array("h")
    samples.frombytes(data)
    if sys.byteorder == "big":
        samples.byteswap()
    for i, v in enumerate(samples):
        nv = int(v * gain)
        if nv > 32767:
            nv = 32767
        elif nv < -32768:
            nv = -32768
        samples[i] = nv
    if sys.byteorder == "big":
        samples.byteswap()
    return samples.tobytes()


class Player:
    """The LiveKit implementation of the ``VoicePlayer`` protocol.

    Every child process (ffmpeg, yt-dlp) is an ``OwnedProcess``
    created through ``spawn_process`` (ADR-005): ``stop_current``
    terminates and reaps them, and ``play_process`` reaps the
    conversion process when playback ends.
    """

    def __init__(self, url: str, jwt: str):
        self.room = rtc.Room()
        self.source = rtc.AudioSource(SAMPLE_RATE, CHANNELS)
        self.url = url
        self.jwt = jwt
        self.proc: OwnedProcess | None = None
        self.feed: OwnedProcess | None = None
        self.task = None
        self.gain: float = 1.0
        self.paused: bool = False
        self.connected: bool = False
        self.dropped: bool = False
        self.on_disconnect: Any = None
        self.play_started: float | None = None
        self.pause_accum: float = 0.0
        self.pause_began: float | None = None
        self.last_elapsed: float = 0.0

    async def connect(self) -> None:
        await self.room.connect(self.url, self.jwt)
        track = rtc.LocalAudioTrack.create_audio_track("music", self.source)
        opts = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        await self.room.local_participant.publish_track(track, opts)
        self.connected = True
        self.dropped = False
        # Drop detection, transport side: LiveKit's Room is an event
        # emitter and fires "disconnected" when the session dies.
        # Rooms without an emitter (test doubles) are covered by the
        # consumer's watchdog polling `connected` instead.
        on = getattr(self.room, "on", None)
        if callable(on):
            on("disconnected", self._room_disconnected)

    def _room_disconnected(self, *args: Any) -> None:
        self.connected = False
        self.dropped = True
        if self.on_disconnect is not None:
            self.on_disconnect()

    async def play_tone(self, seconds: float = 10, freq: float = 440) -> None:
        total = int(SAMPLE_RATE * seconds)
        sent = 0
        while sent < total:
            frame = bytearray()
            for i in range(SAMPLES_PER_FRAME):
                v = int(12000 * math.sin(2 * math.pi * freq * (sent + i) / SAMPLE_RATE))
                frame += struct.pack("<h", v)
            await self.source.capture_frame(
                rtc.AudioFrame(bytes(frame), SAMPLE_RATE, CHANNELS, SAMPLES_PER_FRAME)
            )
            sent += SAMPLES_PER_FRAME

    def set_paused(self, value: bool) -> None:
        if value and not self.paused:
            self.paused = True
            self.pause_began = time.monotonic()
        elif not value and self.paused:
            self.paused = False
            if self.pause_began is not None:
                self.pause_accum += time.monotonic() - self.pause_began
                self.pause_began = None

    def played_seconds(self) -> float:
        if self.play_started is None:
            return 0.0
        elapsed = time.monotonic() - self.play_started - self.pause_accum
        if self.pause_began is not None:
            elapsed -= time.monotonic() - self.pause_began
        return max(0.0, elapsed)

    async def play_process(self, proc: OwnedProcess) -> None:
        self.proc = proc
        self.paused = False
        self.pause_began = None
        self.pause_accum = 0.0
        self.play_started = time.monotonic()
        chunk = SAMPLES_PER_FRAME * 2
        stdout = proc.stdout
        frames = ChunkedStreamSource(stdout, chunk) if stdout is not None else None
        iterator = frames.__aiter__() if frames is not None else None
        try:
            while True:
                if self.paused:
                    if proc.poll() is not None:
                        break
                    await asyncio.sleep(0.1)
                    continue
                if iterator is None:
                    break
                try:
                    data = await anext(iterator)
                except StopAsyncIteration:
                    break
                except (OSError, ValueError):
                    # stop_current() closes the child's stdout to
                    # unblock a pipe-blocked writer; a read racing
                    # that close fails instead of returning EOF.
                    # Both mean the track is over.
                    break
                if len(data) < chunk:
                    data = data + b"\x00" * (chunk - len(data))
                if self.gain != 1.0:
                    data = scale_pcm(data, self.gain)
                await self.source.capture_frame(
                    rtc.AudioFrame(data, SAMPLE_RATE, CHANNELS, SAMPLES_PER_FRAME)
                )
        finally:
            self.last_elapsed = self.played_seconds()
            self.play_started = None
            self.paused = False
            self.pause_began = None
            if proc.poll() is None:
                # EOF on the pipe can land a moment before the child
                # actually exits; wait briefly (in the executor, so
                # the loop never blocks) to reap it deterministically.
                # A child that outlives the wait stays owned here and
                # is stopped by stop_current()/disconnect().
                with contextlib.suppress(Exception):
                    await asyncio.get_running_loop().run_in_executor(
                        None, proc.wait, 2.0
                    )

    def to_pcm(self, source_stdout: Any, seek: float = 0) -> OwnedProcess:
        require_ffmpeg()
        return spawn_process(
            pipe_to_pcm_args(seek),
            name="ffmpeg",
            stdin=source_stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

    async def open_url_stream(
        self, url: str, seek: float = 0, policy: FetchPolicy | None = None
    ) -> tuple[OwnedProcess, FetchPipe]:
        """Fetch a URL through the validating fetcher, piped to ffmpeg.

        The URL is resolved, validated and pinned by
        :mod:`rootbot.voice.fetch`; ffmpeg receives only the fetched
        bytes (see :func:`pipe_to_pcm_args`), so it never performs
        a DNS lookup or follows a redirect itself. The conversion
        process is handed to :meth:`play_process` like any other
        playback (``stop_current`` stops it through ``self.proc``).
        The returned :class:`FetchPipe` owns the fetch task: the
        caller (the voice connection) closes it when the segment
        ends, which closes the fetch socket and gives ffmpeg its
        EOF.
        """
        require_ffmpeg()
        fetch = UrlFetch(url, policy if policy is not None else FetchPolicy())
        pipe = FetchPipe(fetch)
        reader = pipe.start()
        try:
            proc = self.to_pcm(reader, seek=seek)
        except BaseException:
            reader.close()
            await pipe.aclose()
            raise
        reader.close()
        return proc, pipe

    def stream_feed(self, feed_proc: OwnedProcess, seek: float = 0) -> OwnedProcess:
        self.feed = feed_proc
        return self.to_pcm(feed_proc.stdout, seek=seek)

    def stream_ytdlp(self, url: str, seek: float = 0) -> OwnedProcess:
        ytdlp_bin = os.path.join(os.path.dirname(sys.executable), "yt-dlp")
        if not os.path.exists(ytdlp_bin):
            ytdlp_bin = "yt-dlp"
        # --no-playlist: the URL is one track locator, never a
        # playlist to expand. --ignore-config: the operator's (or
        # the account's) yt-dlp config files must not change what
        # this invocation does (an output template or --exec in a
        # config file would otherwise ride along).
        ytdlp = spawn_process(
            [
                ytdlp_bin,
                "--no-playlist",
                "--ignore-config",
                "-f",
                "bestaudio",
                "-o",
                "-",
                url,
            ],
            name="yt-dlp",
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self.feed = ytdlp
        return self.to_pcm(ytdlp.stdout, seek=seek)

    def stop_current(self) -> None:
        self.set_paused(False)
        # Snapshot and clear before stopping: a track starting
        # immediately after this call (skip -> next track) sets
        # self.proc/self.feed again, and this stop must never
        # reach the new processes.
        procs = [proc for proc in (self.proc, self.feed) if proc is not None]
        self.proc = None
        self.feed = None
        if not procs:
            return

        def _stop_all() -> None:
            for proc in procs:
                with contextlib.suppress(Exception):
                    proc.stop()

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # No event loop on this thread: blocking here stalls
            # nobody, and callers may rely on the processes being
            # reaped when this returns.
            _stop_all()
        else:
            # On the loop: OwnedProcess.stop waits on the child,
            # and that wait must never run here (a pipe-blocked
            # child made every skip stall the loop). The stop
            # itself is Popen-only and thread-safe; it completes
            # on the voice stop executor.
            _get_stop_executor().submit(_stop_all)

    async def disconnect(self) -> None:
        self.stop_current()
        await self.room.disconnect()
        self.connected = False
        self.dropped = False
