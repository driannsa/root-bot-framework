"""Phase 5: voice and music interfaces (Std section 31).

Covers the voiceio protocols and process ownership (T5.1/T5.2),
the LiveKit Player and Lavalink adapting to them, playback state
(T5.3), failure behaviour (T5.5) and per-community music settings
(T5.6). Everything runs on fakes; no network, no live Root, no
Lavalink.

The livekit stub: other suites stub ``livekit`` with a bare module.
This file upgrades that stub's ``rtc`` module with the handful of
classes ``rootbot.voice.player.Player`` touches, so a real Player
can be constructed and driven in tests. Mutating the shared stub
module works regardless of import order, because
``rootbot.voice.player`` binds the same module object.
"""

import asyncio
import io
import os
import subprocess
import sys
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

import pytest

from examples.musicbot.music import Lavalink
from rootbot.errors import (
    APIError,
    ConfigError,
    NetworkError,
    ProtocolError,
    RateLimitError,
    VoiceJoinError,
    VoicePlaybackError,
)
from rootbot.voice.player import Player
from rootbot.voice.session import (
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
            self.dropped = False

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


def test_player_play_tone_captures_frames():
    async def scenario():
        player = Player("wss://fake.invalid", "jwt")
        await player.connect()
        await player.play_tone(seconds=0.1)
        frames = player.source.frames
        # 0.1s at 48kHz = 4800 samples = 5 frames of 960 samples.
        assert len(frames) == 5
        assert all(len(f.data) == 1920 for f in frames)
        await player.disconnect()

    asyncio.run(scenario())


def test_player_room_disconnect_event_marks_dropped():
    async def scenario():
        player = Player("wss://fake.invalid", "jwt")
        await player.connect()
        assert player.connected is True
        assert player.dropped is False
        assert "disconnected" in player.room.handlers
        fired = []
        player.on_disconnect = lambda: fired.append(True)
        player.room.fire("disconnected")
        assert player.connected is False
        assert player.dropped is True
        assert fired == [True]
        # An intentional disconnect is not a drop.
        await player.disconnect()
        assert player.dropped is False

    asyncio.run(scenario())


@pytest.mark.needs_ffmpeg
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


def test_player_to_pcm_without_ffmpeg_is_a_clear_error(monkeypatch):
    # The CI run #16 failure mode: no ffmpeg on PATH must surface as
    # a named, actionable error, not a bare FileNotFoundError.
    import shutil

    monkeypatch.setattr(shutil, "which", lambda name: None)
    player = Player("wss://fake.invalid", "jwt")
    producer = spawn_process(
        EXIT_CHILD, name="producer", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    )
    try:
        with pytest.raises(ConfigError, match="ffmpeg is required"):
            player.to_pcm(producer.stdout)
    finally:
        producer.stop()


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
    from rootbot.core.models import Track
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


# --- T5.3/T5.5: ServeBot state and failure behaviour ------------------

from examples.musicbot import musicbot as bot_module
from examples.musicbot.musicbot import ServeBot
from rootbot.testing import FakePlayer as FrameworkFakePlayer
from rootbot.testing import FakeVoiceBackend

CA = "aaaaaaaa-1111-4111-8111-111111111111"
CB = "bbbbbbbb-2222-4222-8222-222222222222"
VA = "aaaaaaaa-3333-4333-8333-333333333333"
VB = "bbbbbbbb-4444-4444-8444-444444444444"
TA = "aaaaaaaa-5555-4555-8555-555555555555"
USER = "cccccccc-7777-4777-8777-777777777777"
CFG = {
    "community_id": CA,
    "container_id": VA,
    "communities": [{"id": CA, "name": "Alpha"}],
}
MSG = {"user_id": USER, "container_id": TA, "community_id": CA}


class FakeServeApi:
    def __init__(self):
        self.presence = {}
        self.communities = []
        self.channels = {}
        self.session_error = None

    def webrtc_members(self, community_id, container_id):
        return list(self.presence.get((community_id, container_id), []))

    def list_communities(self):
        return list(self.communities)

    def list_channels(self, community_id):
        return list(self.channels.get(community_id, []))

    def session_create(self, community_id, container_id):
        if self.session_error is not None:
            raise self.session_error
        return 2, "wss://fake.invalid", "fake-jwt"


class StubWatcher:
    def __init__(self):
        self.sent = []

    def send(self, container_id, text):
        self.sent.append((container_id, text))


def make_serve_bot(api=None):
    bot = ServeBot(api or FakeServeApi(), dict(CFG), voice_backend=FakeVoiceBackend())
    bot.communities = {
        CA: {"name": "Alpha", "channels": [{"id": VA, "name": "va", "type": 4}]},
        CB: {"name": "Beta", "channels": [{"id": VB, "name": "vb", "type": 4}]},
    }
    bot.watcher = StubWatcher()
    return bot


def serve_track(vid, title=None):
    return {
        "title": title or vid,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "duration": 1000,
        "author": "X",
    }


def test_playback_state_transitions():
    bot = make_serve_bot()
    assert bot.playback_state is PlaybackState.IDLE
    fake = FrameworkFakePlayer()
    bot.preset_voice(fake)
    bot.current = bot.make_item(serve_track("v1"), MSG)
    assert bot.playback_state is PlaybackState.PLAYING
    fake.set_paused(True)
    assert bot.playback_state is PlaybackState.PAUSED
    assert "Status: PAUSED" in bot.render_dashboard()
    fake.set_paused(False)
    assert "Status: PLAYING" in bot.render_dashboard()
    bot.current = None
    assert bot.playback_state is PlaybackState.IDLE
    assert "Status: IDLE" in bot.render_dashboard()


def test_ensure_voice_session_create_failure_leaves_no_player():
    api = FakeServeApi()
    api.session_error = RuntimeError("SessionCreate failed")
    bot = make_serve_bot(api)

    async def scenario():
        # Through the voice facade, a join failure is the typed
        # VoiceJoinError (the transport error chained as its
        # cause), never a bare RuntimeError.
        with pytest.raises(VoiceJoinError, match="SessionCreate failed"):
            await bot.ensure_voice()

    asyncio.run(scenario())
    assert bot._conn is None
    assert bot.voice_container is None
    assert bot.voice_community is None


def test_ensure_voice_connect_failure_cleans_up():
    bot = make_serve_bot()
    cleaned = []

    class FailingPlayer:
        def __init__(self, url, jwt):
            self.gain = 1.0

        async def connect(self):
            raise RuntimeError("room connect failed")

        async def disconnect(self):
            cleaned.append(True)

    orig = bot_module.Player
    bot_module.Player = FailingPlayer
    try:

        async def scenario():
            with pytest.raises(VoiceJoinError, match="room connect failed"):
                await bot.ensure_voice()

        asyncio.run(scenario())
    finally:
        bot_module.Player = orig
    # The half-connected player was disconnected and never installed.
    assert cleaned == [True]
    assert bot._conn is None
    assert bot.voice_container is None
    assert bot.voice_community is None


def test_cmd_play_provider_down_gives_user_facing_reply():
    bot = make_serve_bot()
    bot.preset_voice(object())  # voice already up; resolve happens first anyway
    orig_resolve = bot_module.lavalink_resolve
    orig_search = bot_module.lavalink_search

    def down_resolve(q):
        raise NetworkError("sidecar down")

    def down_search(q, limit=5):
        raise RuntimeError("sidecar down")

    bot_module.lavalink_resolve = down_resolve
    bot_module.lavalink_search = down_search
    try:
        asyncio.run(bot.cmd_play(MSG, "https://www.youtube.com/watch?v=abc1234"))
        asyncio.run(bot.cmd_play(MSG, "some search terms"))
    finally:
        bot_module.lavalink_resolve = orig_resolve
        bot_module.lavalink_search = orig_search
    texts = [text for _cid, text in bot.watcher.sent]
    assert texts == [bot_module.PROVIDER_DOWN_REPLY] * 2
    assert not bot.queue
    assert bot.current is None


def test_stream_failure_mid_track_cleans_up():
    bot = make_serve_bot()
    idle = []
    bot.schedule_idle_leave = lambda: idle.append(True)

    class ExplodingPlayer(FrameworkFakePlayer):
        async def play_process(self, proc):
            self.played.append(proc)
            raise RuntimeError("stream died")

    bot.preset_voice(ExplodingPlayer())
    bot.voice_container = VA
    bot.voice_community = CA
    orig_open = bot_module.open_stream
    bot_module.open_stream = lambda player, url, seek=0: url
    try:
        bot.queue = [bot.make_item(serve_track("vSeed"), MSG)]

        async def scenario():
            task = asyncio.ensure_future(bot.playback_loop())
            # The connection reports the dead stream as
            # FinishReason.FAILED; the loop surfaces it as the
            # typed VoicePlaybackError, as join/playback failures
            # never escape the facade as bare RuntimeErrors.
            with pytest.raises(VoicePlaybackError, match="playback failed"):
                await task

        asyncio.run(scenario())
    finally:
        bot_module.open_stream = orig_open
    # The loop's finally left no half-finished playback state behind.
    assert bot.current is None
    assert bot.play_task is None
    assert idle == [True]


def test_leave_voice_disconnects_and_clears_state():
    bot = make_serve_bot()
    fake = FrameworkFakePlayer()
    bot.preset_voice(fake)
    bot.voice_container = VA
    bot.voice_community = CA

    async def scenario():
        await fake.connect()
        await bot.leave_voice()

    asyncio.run(scenario())
    assert fake.connected is False
    assert bot._conn is None
    assert bot.voice_container is None
    assert bot.voice_community is None


# --- T5.6: per-community music settings -------------------------------


def test_community_settings_music_fields_roundtrip(tmp_path):
    from rootbot.community_settings import (
        CommunitySettings,
        JsonSettingsStore,
        MemorySettingsStore,
    )

    settings = CommunitySettings(autoplay=True, idle_leave_seconds=42)
    assert CommunitySettings.from_dict(settings.to_dict()) == settings

    store = JsonSettingsStore(str(tmp_path / "settings.json"))
    store.save(CA, settings)
    assert store.load(CA) == settings
    assert store.load(CB) == CommunitySettings()

    memory = MemorySettingsStore()
    memory.save(CA, settings)
    assert memory.load(CA).autoplay is True
    assert memory.load(CA).idle_leave_seconds == 42


def test_community_settings_music_fields_tolerant_parse():
    from rootbot.community_settings import CommunitySettings

    parsed = CommunitySettings.from_dict({"autoplay": "yes", "idle_leave_seconds": -3})
    assert parsed.autoplay is None
    assert parsed.idle_leave_seconds is None
    parsed = CommunitySettings.from_dict({"idle_leave_seconds": True})
    assert parsed.idle_leave_seconds is None
    parsed = CommunitySettings.from_dict({"autoplay": False})
    assert parsed.autoplay is False


def test_music_settings_defaults_are_current_behaviour():
    bot = make_serve_bot()
    assert bot.autoplay_enabled() is False
    assert bot.idle_leave_seconds() == bot_module.IDLE_LEAVE_SECONDS == 300
    bot.autoplay = True
    assert bot.autoplay_enabled() is True


def test_music_settings_override_wins_per_community():
    from rootbot.community_settings import CommunitySettings

    bot = make_serve_bot()
    bot.autoplay = True
    bot.set_settings(CA, CommunitySettings(autoplay=False, idle_leave_seconds=7))
    bot.voice_community = CA
    assert bot.autoplay_enabled() is False
    assert bot.idle_leave_seconds() == 7
    # Another community is untouched by CA's record.
    bot.voice_community = CB
    assert bot.autoplay_enabled() is True
    assert bot.idle_leave_seconds() == 300


def test_autoplay_refill_honours_community_override():
    from rootbot.community_settings import CommunitySettings

    bot = make_serve_bot()
    bot.autoplay = True
    bot.voice_community = CA
    bot.set_settings(CA, CommunitySettings(autoplay=False))
    bot.history = [bot.make_item(serve_track("v1"), MSG)]
    assert asyncio.run(bot.autoplay_refill()) is False
    assert not bot.queue


def test_idle_leave_uses_community_override():
    from rootbot.community_settings import CommunitySettings
    from rootbot.testing import FakeClock

    bot = make_serve_bot()
    bot.set_settings(CA, CommunitySettings(idle_leave_seconds=7))
    bot.voice_community = CA
    bot.preset_voice(FrameworkFakePlayer())
    clock = FakeClock()
    bot._clock_obj = clock

    async def scenario():
        task = asyncio.ensure_future(bot.idle_leave())
        for _ in range(5):
            await asyncio.sleep(0)
        clock.advance(6)
        for _ in range(5):
            await asyncio.sleep(0)
        assert bot._conn is not None  # not yet: 6 < 7
        clock.advance(1)
        await task

    asyncio.run(scenario())
    assert bot._conn is None  # left once the override elapsed
