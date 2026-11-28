import array
import asyncio
import contextlib
import math
import os
import struct
import subprocess
import sys
import time
from typing import Any

from livekit import rtc

__all__ = ["Player", "scale_pcm"]

SAMPLE_RATE = 48000
CHANNELS = 1
FRAME_MS = 20
SAMPLES_PER_FRAME = SAMPLE_RATE * FRAME_MS // 1000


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
    def __init__(self, url: str, jwt: str):
        self.room = rtc.Room()
        self.source = rtc.AudioSource(SAMPLE_RATE, CHANNELS)
        self.url = url
        self.jwt = jwt
        self.proc: subprocess.Popen[bytes] | None = None
        self.feed: subprocess.Popen[bytes] | None = None
        self.task = None
        self.gain: float = 1.0
        self.paused: bool = False
        self.play_started: float | None = None
        self.pause_accum: float = 0.0
        self.pause_began: float | None = None
        self.last_elapsed: float = 0.0

    async def connect(self) -> None:
        await self.room.connect(self.url, self.jwt)
        track = rtc.LocalAudioTrack.create_audio_track("music", self.source)
        opts = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        await self.room.local_participant.publish_track(track, opts)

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

    async def play_process(self, proc: subprocess.Popen[bytes]) -> None:
        self.proc = proc
        self.paused = False
        self.pause_began = None
        self.pause_accum = 0.0
        self.play_started = time.monotonic()
        chunk = SAMPLES_PER_FRAME * 2
        try:
            while True:
                if self.paused:
                    if proc.poll() is not None:
                        break
                    await asyncio.sleep(0.1)
                    continue
                stdout = proc.stdout
                if stdout is None:
                    break
                data = await asyncio.get_event_loop().run_in_executor(
                    None, stdout.read, chunk
                )
                if not data:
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

    def to_pcm(self, source_stdout: Any, seek: float = 0) -> subprocess.Popen[bytes]:
        args = ["ffmpeg", "-i", "pipe:0"]
        if seek and seek > 0:
            args += ["-ss", f"{seek:.2f}"]
        args += ["-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "pipe:1"]
        return subprocess.Popen(
            args,
            stdin=source_stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

    def stream_feed(
        self, feed_proc: subprocess.Popen[bytes], seek: float = 0
    ) -> subprocess.Popen[bytes]:
        self.feed = feed_proc
        return self.to_pcm(feed_proc.stdout, seek=seek)

    def stream_ytdlp(self, url: str, seek: float = 0) -> subprocess.Popen[bytes]:
        ytdlp_bin = os.path.join(os.path.dirname(sys.executable), "yt-dlp")
        if not os.path.exists(ytdlp_bin):
            ytdlp_bin = "yt-dlp"
        ytdlp = subprocess.Popen(
            [ytdlp_bin, "-f", "bestaudio", "-o", "-", url],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self.feed = ytdlp
        return self.to_pcm(ytdlp.stdout, seek=seek)

    def stop_current(self) -> None:
        self.set_paused(False)
        for proc in (self.proc, self.feed):
            if proc:
                with contextlib.suppress(Exception):
                    proc.kill()
        self.proc = None
        self.feed = None

    async def disconnect(self) -> None:
        self.stop_current()
        await self.room.disconnect()
