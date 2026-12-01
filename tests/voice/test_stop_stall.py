"""Regression tests for the voice-stop stall.

The defect (skip-stall investigation, 2026-12-01): every skip or
stop stalled the event loop for ~2 s. ``OwnedProcess.stop``
terminated the child and waited out a 2.0 s grace on the caller's
thread, and a child blocked writing to a full stdout pipe - the
normal state at stop time, because the pump is not draining the
pipe while it paces on LiveKit - never acts on SIGTERM, so the
whole grace burned on the loop.

The fix has two halves, and these tests pin both: ``stop()``
closes the child's stdout before terminating (which fails the
blocked write at once) with a short grace and kill escalation,
and ``Player.stop_current`` never runs that wait on the event
loop - off the loop it stays synchronous, on the loop the stop
completes on the voice stop executor.
"""

import asyncio
import os
import subprocess
import sys
import time
import types
from typing import ClassVar

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

_livekit = types.ModuleType("livekit")
_rtc = types.ModuleType("livekit.rtc")


class _FakeAudioSource:
    def __init__(self, sample_rate, channels):
        self.sample_rate = sample_rate
        self.channels = channels
        self.frames = []

    async def capture_frame(self, frame):
        self.frames.append(frame)


class _FakeLocalParticipant:
    def __init__(self):
        self.identity = "fake-bot"
        self.published = []

    async def publish_track(self, track, options):
        self.published.append((track, options))


class _FakeRoom:
    instances: ClassVar[list["_FakeRoom"]] = []

    def __init__(self):
        self.local_participant = _FakeLocalParticipant()
        self.connected_to = None
        self.handlers = {}
        _FakeRoom.instances.append(self)

    async def connect(self, url, jwt):
        self.connected_to = (url, jwt)

    async def disconnect(self):
        self.connected_to = None

    def on(self, event, callback):
        self.handlers.setdefault(event, []).append(callback)
        return callback

    def fire(self, event):
        for callback in self.handlers.get(event, []):
            callback()


class _FakeAudioFrame:
    def __init__(self, data, sample_rate, channels, samples):
        self.data = data
        self.sample_rate = sample_rate
        self.channels = channels
        self.samples = samples


class _FakeLocalAudioTrack:
    @staticmethod
    def create_audio_track(name, source):
        return ("track", name, source)


class _FakeTrackPublishOptions:
    def __init__(self, source=None):
        self.source = source


class _FakeTrackSource:
    SOURCE_MICROPHONE = "microphone"


_rtc.Room = _FakeRoom
_rtc.AudioSource = _FakeAudioSource
_rtc.AudioFrame = _FakeAudioFrame
_rtc.LocalAudioTrack = _FakeLocalAudioTrack
_rtc.TrackPublishOptions = _FakeTrackPublishOptions
_rtc.TrackSource = _FakeTrackSource
_livekit.rtc = _rtc
sys.modules.setdefault("livekit", _livekit)
sys.modules.setdefault("livekit.rtc", _rtc)
_existing_rtc = sys.modules["livekit.rtc"]
for _name in (
    "Room",
    "AudioSource",
    "AudioFrame",
    "LocalAudioTrack",
    "TrackPublishOptions",
    "TrackSource",
):
    if not hasattr(_existing_rtc, _name):
        setattr(_existing_rtc, _name, getattr(_rtc, _name))
sys.modules["livekit"].rtc = _existing_rtc

from rootbot.voice.player import Player
from rootbot.voice.session import live_processes, spawn_process

SLEEP_CHILD = [sys.executable, "-c", "import time; time.sleep(30)"]
EXIT_CHILD = [sys.executable, "-c", "pass"]
# Writes far more than any pipe buffer holds, flushing as it goes:
# with nobody reading, it blocks inside write() within a fraction
# of a second - the state a playing ffmpeg is in when stop hits.
BLOCKED_WRITER = [
    sys.executable,
    "-c",
    "import sys, time\n"
    "out = sys.stdout.buffer\n"
    "chunk = b'x' * 65536\n"
    "for _ in range(200):\n"
    "    out.write(chunk)\n"
    "    out.flush()\n"
    "time.sleep(30)\n",
]


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _blocked_writer(name):
    owned = spawn_process(
        BLOCKED_WRITER,
        name=name,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(0.5)  # let it fill the pipe and block in write()
    assert owned.poll() is None
    return owned


def _wait_reaped(owned, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if owned.poll() is not None:
            return True
        time.sleep(0.05)
    return owned.poll() is not None


def test_owned_process_stop_unblocks_blocked_pipe_writer_fast():
    owned = _blocked_writer("blocked-writer")
    pid = owned.pid
    started = time.monotonic()
    rc = owned.stop()
    elapsed = time.monotonic() - started
    assert rc is not None
    # The old stop burned the full 2.0 s grace on this child.
    assert elapsed < 1.0
    assert owned not in live_processes()
    assert not _pid_alive(pid)


def test_owned_process_stop_prompt_exit_unchanged():
    quick = spawn_process(EXIT_CHILD, name="quick")
    try:
        assert quick.wait(timeout=10) == 0
        started = time.monotonic()
        rc = quick.stop()
        elapsed = time.monotonic() - started
        # Already exited: stop is a no-op that returns its code.
        assert rc == 0
        assert elapsed < 0.5
        assert quick not in live_processes()
        assert not _pid_alive(quick.pid)
    finally:
        quick.stop()

    sleeper = spawn_process(SLEEP_CHILD, name="sleeper")
    try:
        started = time.monotonic()
        rc = sleeper.stop()
        elapsed = time.monotonic() - started
        # Not pipe-blocked: terminate alone ends it, promptly.
        assert rc is not None
        assert elapsed < 1.0
        assert sleeper not in live_processes()
        assert not _pid_alive(sleeper.pid)
    finally:
        sleeper.stop()


def test_player_stop_current_on_loop_does_not_stall_ticker():
    player = Player("wss://fake.invalid", "jwt")
    proc = _blocked_writer("ticker-proc")
    feed = _blocked_writer("ticker-feed")
    player.proc = proc
    player.feed = feed

    async def scenario():
        gaps: list[float] = []
        last = time.monotonic()
        ticking = True

        async def ticker():
            nonlocal last
            while ticking:
                await asyncio.sleep(0.05)
                now = time.monotonic()
                gaps.append(now - last)
                last = now

        task = asyncio.create_task(ticker())
        await asyncio.sleep(0.2)
        player.stop_current()
        await asyncio.sleep(0.8)
        ticking = False
        await task
        assert gaps, "ticker never ran"
        # The old stop_current froze the loop for the whole grace.
        assert max(gaps) < 0.3
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if proc.poll() is not None and feed.poll() is not None:
                break
            await asyncio.sleep(0.05)

    try:
        asyncio.run(scenario())
        assert proc.poll() is not None
        assert feed.poll() is not None
    finally:
        proc.stop()
        feed.stop()


def test_play_process_released_by_on_loop_stop_current():
    player = Player("wss://fake.invalid", "jwt")
    # An idle child: it writes nothing, so play_process parks in
    # a read on its stdout - the interleaving where the stop's
    # stdout close must not deadlock against the pending read.
    proc = spawn_process(
        SLEEP_CHILD,
        name="idle-proc",
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    pid = proc.pid

    async def scenario():
        await player.connect()
        play_task = asyncio.create_task(player.play_process(proc))
        await asyncio.sleep(0.3)  # play_process is blocked reading
        player.stop_current()
        # Ends promptly and cleanly: no stall, no exception from
        # the read racing the stop's stdout close.
        await asyncio.wait_for(play_task, timeout=5)

    try:
        asyncio.run(scenario())
        assert _wait_reaped(proc)
        assert proc not in live_processes()
        assert not _pid_alive(pid)
    finally:
        proc.stop()


def test_player_stop_current_offloaded_stop_reaps_no_zombie():
    player = Player("wss://fake.invalid", "jwt")
    proc = _blocked_writer("reap-proc")
    feed = _blocked_writer("reap-feed")
    player.proc = proc
    player.feed = feed
    pids = (proc.pid, feed.pid)

    async def scenario():
        player.stop_current()
        # Attributes are cleared synchronously, before the
        # offloaded stop completes.
        assert player.proc is None
        assert player.feed is None
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if proc.poll() is not None and feed.poll() is not None:
                break
            await asyncio.sleep(0.05)

    try:
        asyncio.run(scenario())
        assert _wait_reaped(proc)
        assert _wait_reaped(feed)
        assert proc not in live_processes()
        assert feed not in live_processes()
        # Reaped, not zombies: the pids are fully gone.
        assert not _pid_alive(pids[0])
        assert not _pid_alive(pids[1])
    finally:
        proc.stop()
        feed.stop()
