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
import subprocess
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

import pytest

from rootbot.errors import APIError, NetworkError, ProtocolError, RateLimitError
from rootbot.music import Lavalink
from rootbot.voice import Player
from rootbot.voiceio import (
    AudioSource,
    ChunkedStreamSource,
    OwnedProcess,
    PlaybackState,
    TrackProvider,
    VoicePlayer,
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


# --- T5.1/T5.2: Player adapts, processes owned -----------------------


def test_player_satisfies_protocols_and_connect_state():
    async def scenario():
        player = Player("wss://fake.invalid", "jwt")
        assert isinstance(player, VoiceSession)
        assert isinstance(player, VoicePlayer)
        assert player.connected is False
        await player.connect()
        assert player.connected is True
        assert player.room.connected_to == ("wss://fake.invalid", "jwt")
        assert len(player.room.local_participant.published) == 1
        await player.disconnect()
        assert player.connected is False

    asyncio.run(scenario())


def test_player_play_process_streams_frames_and_reaps():
    async def scenario():
        player = Player("wss://fake.invalid", "jwt")
        await player.connect()
        producer = spawn_process(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.buffer.write(bytes(4000)); "
                "sys.stdout.buffer.flush()",
            ],
            name="producer",
            stdout=subprocess.PIPE,
        )
        await player.play_process(producer)
        frames = player.source.frames
        assert len(frames) == 3
        assert all(len(f.data) == 1920 for f in frames)
        # The conversion process was reaped when playback ended.
        assert producer not in live_processes()
        assert producer.returncode == 0
        assert player.last_elapsed >= 0
        await player.disconnect()

    asyncio.run(scenario())


def test_player_stop_current_stops_and_reaps_both_processes():
    player = Player("wss://fake.invalid", "jwt")
    proc = spawn_process(SLEEP_CHILD, name="ffmpeg-ish")
    feed = spawn_process(SLEEP_CHILD, name="feed-ish")
    player.proc = proc
    player.feed = feed
    pids = (proc.pid, feed.pid)
    player.stop_current()
    assert player.proc is None
    assert player.feed is None
    assert proc.returncode is not None
    assert feed.returncode is not None
    assert proc not in live_processes()
    assert feed not in live_processes()
    assert not _pid_alive(pids[0])
    assert not _pid_alive(pids[1])


def test_player_to_pcm_spawns_owned_ffmpeg():
    player = Player("wss://fake.invalid", "jwt")
    producer = spawn_process(
        EXIT_CHILD, name="producer", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    )
    owned = player.to_pcm(producer.stdout)
    try:
        assert isinstance(owned, OwnedProcess)
        assert owned.name == "ffmpeg"
        assert owned in live_processes() or owned.returncode is not None
    finally:
        owned.stop()
        producer.stop()
    assert owned not in live_processes()


# --- T5.1/T5.5: Lavalink is a TrackProvider, failures classified -----


def _lavalink():
    return Lavalink(base_url="http://127.0.0.1:2333", password="pw")


class _FakeResponse:
    def __init__(self, body):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def read(self):
        return self._body


def test_lavalink_satisfies_track_provider():
    assert isinstance(_lavalink(), TrackProvider)


def test_lavalink_unreachable_is_network_error(monkeypatch):
    import urllib.error
    import urllib.request

    def boom(req, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    with pytest.raises(NetworkError):
        _lavalink().resolve("anything")


def test_lavalink_rate_limit_and_http_errors(monkeypatch):
    import urllib.error
    import urllib.request

    def limited(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 429, "slow down", {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", limited)
    with pytest.raises(RateLimitError):
        _lavalink().resolve("anything")

    def broken(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 500, "boom", {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", broken)
    with pytest.raises(APIError) as excinfo:
        _lavalink().resolve("anything")
    assert excinfo.value.status == 500


def test_lavalink_unreadable_body_is_protocol_error(monkeypatch):
    import urllib.request

    monkeypatch.setattr(
        urllib.request, "urlopen", lambda req, timeout=None: _FakeResponse(b"nope")
    )
    with pytest.raises(ProtocolError):
        _lavalink().resolve("anything")


def test_lavalink_resolve_success_path_unchanged(monkeypatch):
    import json as json_module
    import urllib.request

    body = json_module.dumps(
        {
            "loadType": "track",
            "data": {
                "info": {
                    "uri": "https://www.youtube.com/watch?v=abc1234",
                    "title": "Song",
                    "length": 123000,
                    "author": "Singer",
                }
            },
        }
    ).encode()
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda req, timeout=None: _FakeResponse(body)
    )
    kind, tracks = _lavalink().resolve("https://www.youtube.com/watch?v=abc1234")
    assert kind == "track"
    assert len(tracks) == 1
    assert tracks[0].title == "Song"
    assert tracks[0].duration == 123000


def test_lavalink_open_stream_is_owned():
    owned = _lavalink().open_stream("abc1234")
    try:
        assert isinstance(owned, OwnedProcess)
        assert owned.name == "curl"
    finally:
        owned.stop()
    assert owned not in live_processes()


# --- T5.1: framework fakes --------------------------------------------


def test_fake_player_is_a_voice_player():
    from rootbot.testing import FakePlayer

    fake = FakePlayer()
    assert isinstance(fake, VoiceSession)
    assert isinstance(fake, VoicePlayer)


def test_fake_player_records_playback():
    from rootbot.testing import FakePlayer

    async def scenario():
        fake = FakePlayer()
        await fake.connect()
        assert fake.connected is True
        proc = spawn_process(SLEEP_CHILD, name="owned")
        try:
            assert fake.stream_feed(proc) is proc
            await fake.play_process(proc)
            assert fake.played == [proc]
            fake.set_paused(True)
            assert fake.paused is True
            fake.last_elapsed = 12.5
            assert fake.played_seconds() == 12.5
        finally:
            await fake.disconnect()
        assert fake.connected is False
        # disconnect stopped the owned process, like the real player
        assert proc.returncode is not None
        assert proc not in live_processes()

    asyncio.run(scenario())


def test_fake_player_fail_connect():
    from rootbot.testing import FakePlayer

    async def scenario():
        fake = FakePlayer(fail_connect=True)
        with pytest.raises(RuntimeError, match="join failure"):
            await fake.connect()
        assert fake.connected is False

    asyncio.run(scenario())


def test_fake_track_provider_behaviour():
    from rootbot.models import Track
    from rootbot.testing import FakeTrackProvider

    song = Track(title="Song", url="https://example.com/song", duration=1000)
    provider = FakeTrackProvider({"query": [song]})
    assert isinstance(provider, TrackProvider)
    kind, tracks = provider.resolve("query")
    assert kind == "track"
    assert tracks == [song]
    assert provider.search("query") == [song]
    assert provider.load("query") is song
    assert provider.resolve("unknown") == (None, [])
    assert provider.load("unknown") is None
    assert provider.queries == ["query", "query", "query", "unknown", "unknown"]


def test_fake_track_provider_failure():
    from rootbot.testing import FakeTrackProvider

    provider = FakeTrackProvider()
    provider.fail_with = NetworkError("sidecar down")
    with pytest.raises(NetworkError):
        provider.resolve("query")
