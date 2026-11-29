"""Phase 5: voice and music interfaces (Std section 31).

Covers the voiceio protocols and process ownership (T5.1/T5.2),
the LiveKit Player and Lavalink adapting to them, playback state
(T5.3), failure behaviour (T5.5) and per-community music settings
(T5.6). Everything runs on fakes; no network, no live Root, no
Lavalink.

The livekit stub: other suites stub ``livekit`` with a bare module.
This file upgrades that stub's ``rtc`` module with the handful of
classes ``rootbot.voice.Player`` touches, so a real Player can be
constructed and driven in tests. Mutating the shared stub module
works regardless of import order, because ``rootbot.voice`` binds
the same module object.
"""

import asyncio
import io
import os
import sys
import types
from typing import ClassVar

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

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
        _FakeRoom.instances.append(self)

    async def connect(self, url, jwt):
        self.connected_to = (url, jwt)

    async def disconnect(self):
        self.connected_to = None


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

from rootbot.voiceio import (
    AudioSource,
    ChunkedStreamSource,
    OwnedProcess,
    PlaybackState,
    VoiceSession,
    live_processes,
    spawn_process,
)

SLEEP_CHILD = [sys.executable, "-c", "import time; time.sleep(30)"]
EXIT_CHILD = [sys.executable, "-c", "pass"]


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


# --- T5.1: protocols -------------------------------------------------


def test_chunked_stream_source_frames():
    async def scenario():
        source = ChunkedStreamSource(io.BytesIO(b"0123456789"), 4)
        frames = [frame async for frame in source]
        assert frames == [b"0123", b"4567", b"89"]

    asyncio.run(scenario())


def test_chunked_stream_source_is_an_audio_source():
    source = ChunkedStreamSource(io.BytesIO(b""), 4)
    assert isinstance(source, AudioSource)


def test_playback_state_values():
    assert PlaybackState.IDLE.value == "idle"
    assert PlaybackState.PLAYING.value == "playing"
    assert PlaybackState.PAUSED.value == "paused"


def test_voice_session_protocol_shape():
    class Mini:
        def __init__(self):
            self.connected = False

        async def connect(self):
            self.connected = True

        async def disconnect(self):
            self.connected = False

    assert isinstance(Mini(), VoiceSession)


# --- T5.2: subprocess ownership --------------------------------------


def test_spawn_registers_and_stop_reaps():
    owned = spawn_process(SLEEP_CHILD, name="sleeper")
    try:
        assert owned.name == "sleeper"
        assert owned in live_processes()
        assert _pid_alive(owned.pid)
    finally:
        rc = owned.stop()
    assert rc is not None
    assert owned not in live_processes()
    # Reaped, not a zombie: the pid is fully gone.
    assert not _pid_alive(owned.pid)


def test_owned_process_natural_exit_reaps():
    owned = spawn_process(EXIT_CHILD, name="quick")
    try:
        rc = owned.wait(timeout=10)
        assert rc == 0
        assert owned.reap() == 0
        assert owned not in live_processes()
        assert not _pid_alive(owned.pid)
    finally:
        owned.stop()


def test_owned_process_context_manager_stops_child():
    with spawn_process(SLEEP_CHILD, name="managed") as owned:
        assert owned in live_processes()
        pid = owned.pid
    assert owned.returncode is not None
    assert owned not in live_processes()
    assert not _pid_alive(pid)


def test_owned_process_repr_and_defaults():
    owned = spawn_process(EXIT_CHILD)
    try:
        assert owned.name == sys.executable
        assert "quick" not in repr(owned)
        assert repr(owned).startswith("OwnedProcess(name=")
        assert isinstance(owned, OwnedProcess)
    finally:
        owned.stop()
