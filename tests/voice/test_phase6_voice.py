"""Plugin voice facade tests (Std section 4, Phase 6 follow-up).

The owner-approved PluginContext voice facade: VoiceConnection as
a plain-values interface, one connection per community across all
plugins, typed voice errors under PluginError, drop/reconnect
with a refresh callback, ctx.edit scoping and coalescing.

Everything runs on fakes; no network, no live Root, no LiveKit.
"""

import asyncio
import ipaddress
import os
import socket
import sys
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
sys.modules.setdefault("livekit", types.ModuleType("livekit"))
sys.modules.setdefault("livekit.rtc", types.ModuleType("livekit.rtc"))

from rootbot.community_settings import CommunitySettings
from rootbot.config import BotConfig
from rootbot.core.bot import Bot
from rootbot.errors import (
    PluginError,
    PluginTimeoutError,
    VoiceBusyError,
    VoiceJoinError,
    VoicePlaybackError,
    VoiceUrlRejectedError,
)
from rootbot.testing import FakeClock, FakePlayer, FakeRootApi, fake_voice_member
from rootbot.voice.fetch import FetchPipe, FetchPolicy, UrlFetch
from rootbot.voice.player import pipe_to_pcm_args
from rootbot.voice.session import FinishReason, PlaybackState, VoiceEvent

CA = "aaaaaaaa-1111-4111-8111-111111111111"
VA = "aaaaaaaa-3333-4333-8333-333333333333"
VB = "aaaaaaaa-4444-4444-8444-444444444444"
TA = "aaaaaaaa-5555-4555-8555-555555555555"
USER = "cccccccc-7777-4777-8777-777777777777"
URL = "https://example.com/song.mp3"


async def _pump(times=10):
    for _ in range(times):
        await asyncio.sleep(0)


class _Plugin:
    def __init__(self, name):
        self.name = name
        self.version = "1.0.0"
        self.api_version = 1
        self.requires_framework = ">=0.2,<0.3"
        self.dependencies = ()
        self.ctx = None

    async def setup(self, ctx):
        self.ctx = ctx

    async def teardown(self, ctx):
        pass


class BlockPlayer(FakePlayer):
    """play_process blocks until stop_current releases it."""

    def __init__(self, elapsed=100.0):
        super().__init__()
        self.elapsed = elapsed
        self.block = None
        self.stop_calls = 0

    async def play_process(self, proc):
        self.proc = proc
        self.played.append(proc)
        self.block = asyncio.Event()
        await self.block.wait()
        self.last_elapsed = self.elapsed

    def stop_current(self):
        self.stop_calls += 1
        super().stop_current()
        if self.block is not None:
            self.block.set()


class DropPlayer(FakePlayer):
    """Drops the transport mid-play, the way a dead room does."""

    def __init__(self, elapsed=30.0):
        super().__init__()
        self.elapsed = elapsed

    async def play_process(self, proc):
        self.played.append(proc)
        self.simulate_drop(elapsed=self.elapsed)
        raise RuntimeError("room disconnected")


class FinishPlayer(FakePlayer):
    async def play_process(self, proc):
        self.played.append(proc)
        self.last_elapsed = 70.0


def _bot(clock=None, **cfg_kwargs):
    api = FakeRootApi(
        communities=[],
        presence={(CA, VA): [fake_voice_member(USER, VA, CA)]},
    )
    bot = Bot(
        api=api,
        config=BotConfig(community_id=CA, container_id=VA, **cfg_kwargs),
        clock=clock or FakeClock(),
    )
    return bot


def _install_players(bot, makers):
    """Script the players the bot's voice factory hands out."""
    created = []

    def factory(url, jwt):
        player = makers[len(created)]()
        created.append(player)
        return player

    bot.voice_player_factory = factory
    return created


async def _loaded(bot, name="voicey"):
    plugin = _Plugin(name)
    await bot.load_plugin(plugin)
    return plugin


# --- Join: registry, exclusivity, gating ---------------------------------


def test_join_returns_registered_connection():
    async def scenario():
        bot = _bot()
        created = _install_players(bot, [FakePlayer])
        plugin = await _loaded(bot)
        conn = await plugin.ctx.voice.join(CA, VA)
        assert conn.community_id == CA
        assert conn.channel_id == VA
        assert conn.state is PlaybackState.IDLE
        assert conn.connected is True
        assert plugin.ctx.voice.connection(CA) is conn
        assert bot._voice_connections[CA] is conn
        assert created[0].connected is True

    asyncio.run(scenario())


def test_join_busy_across_plugins_and_channels():
    async def scenario():
        bot = _bot()
        _install_players(bot, [FakePlayer, FakePlayer])
        first = await _loaded(bot, "first")
        second = await _loaded(bot, "second")
        conn = await first.ctx.voice.join(CA, VA)
        # Another plugin, same community: busy, and distinguishable.
        with pytest.raises(VoiceBusyError):
            await second.ctx.voice.join(CA, VA)
        # The owner plugin naming a different channel: also busy.
        with pytest.raises(VoiceBusyError):
            await first.ctx.voice.join(CA, VB)
        # The owner plugin rejoining its own channel returns the
        # existing connection (documented join semantics).
        assert await first.ctx.voice.join(CA, VA) is conn
        assert issubclass(VoiceBusyError, VoiceJoinError)
        assert issubclass(VoiceJoinError, PluginError)

    asyncio.run(scenario())


def test_join_refused_when_plugin_disabled():
    async def scenario():
        bot = _bot()
        _install_players(bot, [FakePlayer])
        plugin = await _loaded(bot)
        bot.set_settings(CA, CommunitySettings(disabled_plugins=frozenset({"voicey"})))
        with pytest.raises(VoiceJoinError, match="disabled"):
            await plugin.ctx.voice.join(CA, VA)
        assert bot._voice_connections == {}

    asyncio.run(scenario())


def test_join_failures_are_typed_and_leave_nothing():
    async def scenario():
        bot = _bot()
        _install_players(bot, [lambda: FakePlayer(fail_connect=True)])
        plugin = await _loaded(bot)
        with pytest.raises(VoiceJoinError, match="could not join"):
            await plugin.ctx.voice.join(CA, VA)
        assert bot._voice_connections == {}

    asyncio.run(scenario())


def test_join_timeout_is_plugin_timeout():
    async def scenario():
        class HangPlayer(FakePlayer):
            async def connect(self):
                await asyncio.sleep(60)

        bot = _bot(plugin_voice_timeout=0.05)
        _install_players(bot, [HangPlayer])
        plugin = await _loaded(bot)
        with pytest.raises(PluginTimeoutError):
            await plugin.ctx.voice.join(CA, VA)
        assert bot._voice_connections == {}

    asyncio.run(scenario())


def test_disable_while_connected_leaves():
    async def scenario():
        bot = _bot()
        created = _install_players(bot, [FakePlayer])
        plugin = await _loaded(bot)
        conn = await plugin.ctx.voice.join(CA, VA)
        bot.set_settings(CA, CommunitySettings(disabled_plugins=frozenset({"voicey"})))
        await _pump()
        assert created[0].connected is False
        assert bot._voice_connections == {}
        assert plugin.ctx.voice.connection(CA) is None
        assert conn.state is PlaybackState.IDLE

    asyncio.run(scenario())


def test_unload_leaves_connections():
    async def scenario():
        bot = _bot()
        created = _install_players(bot, [FakePlayer])
        plugin = await _loaded(bot)
        await plugin.ctx.voice.join(CA, VA)
        await bot.unload_plugin("voicey")
        assert created[0].connected is False
        assert bot._voice_connections == {}

    asyncio.run(scenario())


# --- Playback: start semantics, finish reasons, controls -------------------


def test_play_url_returns_at_start_then_ends():
    async def scenario():
        bot = _bot()
        created = _install_players(bot, [BlockPlayer])
        plugin = await _loaded(bot)
        conn = await plugin.ctx.voice.join(CA, VA)
        # Returns while the track is still blocked inside
        # play_process: playback has started, not finished.
        await conn.play_url(URL)
        player = created[0]
        assert player.played == [URL]
        assert player.streamed == [(URL, 0.0)]
        assert conn.state is PlaybackState.PLAYING
        assert conn.current_url == URL
        player.block.set()
        assert await conn.wait_finished() is FinishReason.ENDED
        assert conn.state is PlaybackState.IDLE
        assert conn.position == 100.0

    asyncio.run(scenario())


def test_wait_finished_stopped_and_stop_idempotent():
    async def scenario():
        bot = _bot()
        created = _install_players(bot, [BlockPlayer])
        plugin = await _loaded(bot)
        conn = await plugin.ctx.voice.join(CA, VA)
        await conn.play_url(URL)
        conn.stop()
        conn.stop()  # idempotent in effect: no error, same outcome
        assert await conn.wait_finished() is FinishReason.STOPPED
        calls = created[0].stop_calls
        conn.stop()  # stopping an idle connection is a no-op success
        assert created[0].stop_calls == calls

    asyncio.run(scenario())


def test_wait_finished_failed():
    async def scenario():
        class ExplodingPlayer(FakePlayer):
            async def play_process(self, proc):
                self.played.append(proc)
                raise RuntimeError("stream died")

        bot = _bot()
        _install_players(bot, [ExplodingPlayer])
        plugin = await _loaded(bot)
        conn = await plugin.ctx.voice.join(CA, VA)
        await conn.play_url(URL)
        assert await conn.wait_finished() is FinishReason.FAILED

    asyncio.run(scenario())


def test_pause_resume_idempotent_and_state():
    async def scenario():
        bot = _bot()
        created = _install_players(bot, [BlockPlayer])
        plugin = await _loaded(bot)
        conn = await plugin.ctx.voice.join(CA, VA)
        conn.pause()  # nothing playing: no-op success
        conn.resume()
        await conn.play_url(URL)
        conn.pause()
        conn.pause()  # already paused: no-op success
        assert created[0].paused is True
        assert conn.state is PlaybackState.PAUSED
        conn.resume()
        conn.resume()  # not paused anymore: no-op success
        assert created[0].paused is False
        assert conn.state is PlaybackState.PLAYING
        conn.stop()
        assert await conn.wait_finished() is FinishReason.STOPPED

    asyncio.run(scenario())


def test_play_url_supersedes_and_old_waiters_see_stopped():
    async def scenario():
        bot = _bot()
        created = _install_players(bot, [BlockPlayer])
        plugin = await _loaded(bot)
        conn = await plugin.ctx.voice.join(CA, VA)
        await conn.play_url(URL)
        waiter = asyncio.ensure_future(conn.wait_finished())
        await _pump(3)
        other = "https://example.com/other.mp3"
        await conn.play_url(other)
        assert await waiter is FinishReason.STOPPED
        assert created[0].streamed[-1] == (other, 0.0)
        assert conn.current_url == other
        conn.stop()
        assert await conn.wait_finished() is FinishReason.STOPPED

    asyncio.run(scenario())


def test_seek_restarts_at_position():
    async def scenario():
        bot = _bot()
        created = _install_players(bot, [BlockPlayer])
        plugin = await _loaded(bot)
        conn = await plugin.ctx.voice.join(CA, VA)
        with pytest.raises(VoicePlaybackError, match="nothing is playing"):
            await conn.seek(10)
        await conn.play_url(URL)
        await conn.seek(42)
        assert created[0].streamed[-1] == (URL, 42.0)
        with pytest.raises(ValueError, match="negative"):
            await conn.seek(-1)
        conn.stop()
        assert await conn.wait_finished() is FinishReason.STOPPED

    asyncio.run(scenario())


def test_volume_validation():
    async def scenario():
        bot = _bot()
        created = _install_players(bot, [FakePlayer])
        plugin = await _loaded(bot)
        conn = await plugin.ctx.voice.join(CA, VA)
        conn.set_volume(1.5)
        assert conn.volume == 1.5
        assert created[0].gain == 1.5
        conn.set_volume(0)
        assert conn.volume == 0.0
        with pytest.raises(ValueError, match=r"between 0\.0 and 2\.0"):
            conn.set_volume(2.5)
        with pytest.raises(ValueError, match=r"between 0\.0 and 2\.0"):
            conn.set_volume(-0.1)

    asyncio.run(scenario())


def test_play_url_scheme_validation():
    async def scenario():
        bot = _bot()
        _install_players(bot, [FakePlayer])
        plugin = await _loaded(bot)
        conn = await plugin.ctx.voice.join(CA, VA)
        for bad in ("file:///etc/passwd", "ftp://x/y", "data:audio/mp3;base64,AA"):
            with pytest.raises(VoiceUrlRejectedError, match="http or https"):
                await conn.play_url(bad)
        with pytest.raises(ValueError, match="negative"):
            await conn.play_url(URL, seek=-5)

    asyncio.run(scenario())


def test_play_url_rejects_unsafe_urls_before_the_player():
    # The SSRF gate (pre-release 1): every URL determinable
    # without DNS is refused by play_url itself, and the player
    # is never asked to open anything.
    async def scenario():
        bot = _bot()
        created = _install_players(bot, [FakePlayer])
        plugin = await _loaded(bot)
        conn = await plugin.ctx.voice.join(CA, VA)
        for bad in (
            "http://127.0.0.1/x.mp3",
            "http://0x7f000001/x.mp3",
            "http://[::1]/x.mp3",
            "http://169.254.169.254/latest/meta-data",
            "http://user@example.com/x.mp3",
            "http://example.com:8080/x.mp3",
            "https://example.com/live.m3u8",
        ):
            with pytest.raises(VoiceUrlRejectedError):
                await conn.play_url(bad)
        assert created[0].streamed == []

    asyncio.run(scenario())


def test_members_via_facade_and_connection():
    async def scenario():
        bot = _bot()
        _install_players(bot, [FakePlayer])
        plugin = await _loaded(bot)
        members = await plugin.ctx.voice.members(CA, VA)
        assert [m.user_id for m in members] == [USER]
        assert members[0].channel_id == VA
        conn = await plugin.ctx.voice.join(CA, VA)
        assert await conn.members() == members

    asyncio.run(scenario())


def test_ffmpeg_protocol_whitelist():
    # ffmpeg is never handed a URL any more: the only input it
    # may open is the pipe the framework feeds it.
    args = pipe_to_pcm_args(seek=12)
    index = args.index("-protocol_whitelist")
    assert args[index + 1] == "pipe"
    assert args[args.index("-i") + 1] == "pipe:0"
    assert not any("example.com" in arg for arg in args)
    probe = args.index("-probesize")
    assert int(args[probe + 1]) == 1048576


# --- Drop / reconnect -------------------------------------------------------


def test_drop_reconnect_resumes_with_refreshed_url():
    async def scenario():
        clock = FakeClock()
        bot = _bot(clock=clock)

        class GuardedFinish(FinishPlayer):
            def stream_url(self, url, seek=0):
                if url == URL:
                    raise RuntimeError("410 gone: the original URL expired")
                return super().stream_url(url, seek=seek)

        created = _install_players(bot, [DropPlayer, GuardedFinish])
        plugin = await _loaded(bot)
        conn = await plugin.ctx.voice.join(CA, VA)
        events = []
        conn.on_event(events.append)
        fresh = "https://example.com/fresh.mp3"
        refresh_calls = []

        async def refresh():
            refresh_calls.append(1)
            return fresh

        await conn.play_url(URL, refresh=refresh)
        assert await conn.wait_finished() is FinishReason.ENDED
        assert events == [VoiceEvent.DROPPED, VoiceEvent.RECONNECTED]
        assert refresh_calls == [1]
        # The resume opened the refreshed URL at the drop position
        # (30s in), never the expired original.
        resumed = created[1]
        assert resumed.streamed == [(fresh, 30.0)]
        assert conn.position == 100.0  # 30s before the drop + 70s after

    asyncio.run(scenario())


def test_drop_gave_up_after_bounded_attempts():
    async def scenario():
        clock = FakeClock()
        bot = _bot(clock=clock)
        makers = [DropPlayer] + [lambda: FakePlayer(fail_connect=True)] * 5
        created = _install_players(bot, makers)
        plugin = await _loaded(bot)
        conn = await plugin.ctx.voice.join(CA, VA)
        events = []
        conn.on_event(events.append)
        await conn.play_url(URL)
        waiter = asyncio.ensure_future(conn.wait_finished())
        # Drive the FakeClock through the reconnect backoffs.
        # Pump until the waiter lands, however long the executor
        # round trips take: each attempt crosses one (session
        # creation), and a fixed yield budget can outrun the
        # executor thread under load, after which the old code
        # hung forever on the await below (the clock is never
        # advanced again). On exhaustion, fail with the state.
        for _ in range(100000):
            await _pump(5)
            if waiter.done():
                break
            clock.advance(30)
        assert waiter.done(), (
            f"reconnect never gave up: events={events}, "
            f"players created={len(created)}, clock at {clock.moment}"
        )
        assert await waiter is FinishReason.DROPPED
        assert events == [VoiceEvent.DROPPED, VoiceEvent.GAVE_UP]
        assert len(created) == 6  # the original + 5 reconnect attempts

    asyncio.run(scenario())


# --- ctx.edit ----------------------------------------------------------------


class _Watcher:
    def __init__(self):
        self.sent = []
        self.edited = []
        self.edit_error = None
        self._n = 0

    def send(self, container_id, text):
        self._n += 1
        mid = f"m-{self._n}"
        self.sent.append((container_id, text))
        return mid

    def edit(self, container_id, message_id, text):
        if self.edit_error is not None:
            raise self.edit_error
        self.edited.append((container_id, message_id, text))
        return message_id


def _edit_bot():
    bot = _bot()
    bot.communities = {
        CA: {"name": "Alpha", "channels": [{"id": TA, "name": "general", "type": 1}]}
    }
    watcher = _Watcher()
    bot.watcher = watcher
    return bot, watcher


def test_edit_own_message():
    async def scenario():
        bot, watcher = _edit_bot()
        plugin = await _loaded(bot)
        plugin.ctx._edit_coalesce_seconds = 0.01
        mid = await plugin.ctx.send(TA, "hello")
        assert mid == "m-1"
        assert await plugin.ctx.edit(TA, mid, "hello again") is True
        assert watcher.edited == [(TA, "m-1", "hello again")]

    asyncio.run(scenario())


def test_edit_foreign_and_other_plugin_ids_refused():
    async def scenario():
        bot, watcher = _edit_bot()
        first = await _loaded(bot, "first")
        second = await _loaded(bot, "second")
        first.ctx._edit_coalesce_seconds = 0.01
        mid = await first.ctx.send(TA, "mine")
        # An id nobody sent.
        assert await first.ctx.edit(TA, "m-999", "x") is False
        # Another plugin's id.
        assert await second.ctx.edit(TA, mid, "x") is False
        assert watcher.edited == []

    asyncio.run(scenario())


def test_edit_refused_when_disabled_in_community():
    async def scenario():
        bot, watcher = _edit_bot()
        plugin = await _loaded(bot)
        mid = await plugin.ctx.send(TA, "mine")
        bot.set_settings(CA, CommunitySettings(disabled_plugins=frozenset({"voicey"})))
        assert await plugin.ctx.edit(TA, mid, "x") is False
        assert watcher.edited == []

    asyncio.run(scenario())


def test_edit_failed_edit_returns_false():
    async def scenario():
        bot, watcher = _edit_bot()
        plugin = await _loaded(bot)
        plugin.ctx._edit_coalesce_seconds = 0.01
        mid = await plugin.ctx.send(TA, "mine")
        watcher.edit_error = RuntimeError("api down")
        assert await plugin.ctx.edit(TA, mid, "x") is False

    asyncio.run(scenario())


def test_edit_record_is_bounded():
    async def scenario():
        bot, watcher = _edit_bot()
        plugin = await _loaded(bot)
        plugin.ctx._edit_coalesce_seconds = 0.01
        ids = [await plugin.ctx.send(TA, f"msg {i}") for i in range(101)]
        # The first id fell out of the bounded record (cap 100).
        assert await plugin.ctx.edit(TA, ids[0], "x") is False
        # The most recent id is still editable.
        assert await plugin.ctx.edit(TA, ids[-1], "x") is True

    asyncio.run(scenario())


def test_edit_coalesces_to_latest_text():
    async def scenario():
        bot, watcher = _edit_bot()
        plugin = await _loaded(bot)
        plugin.ctx._edit_coalesce_seconds = 0.05
        mid = await plugin.ctx.send(TA, "mine")
        results = await asyncio.gather(
            plugin.ctx.edit(TA, mid, "one"),
            plugin.ctx.edit(TA, mid, "two"),
            plugin.ctx.edit(TA, mid, "three"),
        )
        assert results == [True, True, True]
        # One API edit, carrying the latest text.
        assert watcher.edited == [(TA, mid, "three")]

    asyncio.run(scenario())


# --- Fetched playback (pre-release 1: fetch-and-pipe) ---------------------

FETCH_HOST = "media.example"
FETCH_URL = f"http://{FETCH_HOST}/song.mp3"
FETCH_PUBLIC = ipaddress.ip_address("93.184.216.34")


class _FetchTransport:
    """Socketpair connector + scripted server, as in test_urlfetch."""

    def __init__(self):
        self.calls = []
        self.server_reader = None
        self.server_writer = None
        self._queue = None

    async def connector(
        self,
        address,
        port,
        *,
        tls,
        server_hostname,
        timeout,  # noqa: ASYNC109
    ):
        self.calls.append((str(address), port, tls, server_hostname))
        client_sock, server_sock = socket.socketpair()
        client_sock.setblocking(False)
        server_sock.setblocking(False)
        client = await asyncio.open_connection(sock=client_sock, limit=1 << 20)
        server = await asyncio.open_connection(sock=server_sock, limit=1 << 20)
        if self._queue is None:
            self._queue = asyncio.Queue()
        self._queue.put_nowait(server)
        return client

    async def read_request(self):
        if self._queue is None:
            self._queue = asyncio.Queue()
        self.server_reader, self.server_writer = await self._queue.get()
        return await self.server_reader.readuntil(b"\r\n\r\n")

    def respond(self, data):
        self.server_writer.write(data)

    def close_server(self):
        if self.server_writer is not None:
            self.server_writer.close()


async def _fetch_resolver(host):
    assert host == FETCH_HOST
    return [FETCH_PUBLIC]


class FetchingPlayer(FakePlayer):
    """A player whose URL path is the real fetcher + FetchPipe.

    The "process" handed to play_process is the pipe's read end;
    play_process drains it, so playback lasts exactly as long as
    the fetch, like ffmpeg draining a real pipe.
    """

    def __init__(self, transport):
        super().__init__()
        self.transport = transport
        self.fetched = None
        self.pipes = []

    async def open_url_stream(self, url, seek=0, policy=None):
        fetch = UrlFetch(
            url,
            policy if policy is not None else FetchPolicy(),
            resolver=_fetch_resolver,
            connector=self.transport.connector,
        )
        pipe = FetchPipe(fetch)
        self.pipes.append(pipe)
        return pipe.start(), pipe

    async def play_process(self, proc):
        self.proc = proc
        self.played.append(proc)
        loop = asyncio.get_running_loop()
        self.fetched = await loop.run_in_executor(None, proc.read)
        proc.close()
        self.last_elapsed = 70.0


def _fetch_bot(transport):
    bot = _bot()
    created = _install_players(bot, [lambda: FetchingPlayer(transport)])
    return bot, created


def test_fetched_url_plays_to_natural_end():
    async def scenario():
        transport = _FetchTransport()
        bot, created = _fetch_bot(transport)
        plugin = await _loaded(bot)
        conn = await plugin.ctx.voice.join(CA, VA)

        async def serve():
            await transport.read_request()
            transport.respond(
                b"HTTP/1.1 200 OK\r\nContent-Length: 11\r\n\r\nhello world"
            )
            transport.close_server()

        server = asyncio.ensure_future(serve())
        await conn.play_url(FETCH_URL)
        assert await conn.wait_finished() is FinishReason.ENDED
        await server
        player = created[0]
        assert player.fetched == b"hello world"
        assert player.pipes[0].task.done()

    asyncio.run(scenario())


def test_fetch_dying_mid_stream_is_failed_not_ended():
    async def scenario():
        transport = _FetchTransport()
        bot, created = _fetch_bot(transport)
        plugin = await _loaded(bot)
        conn = await plugin.ctx.voice.join(CA, VA)

        async def serve():
            await transport.read_request()
            transport.respond(
                b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n0123456789"
            )
            transport.close_server()

        server = asyncio.ensure_future(serve())
        await conn.play_url(FETCH_URL)
        # The body was truncated: ffmpeg's EOF must not read as a
        # natural ending.
        assert await conn.wait_finished() is FinishReason.FAILED
        await server

    asyncio.run(scenario())


def test_fetch_redirect_to_private_fails_the_track():
    async def scenario():
        transport = _FetchTransport()
        bot, created = _fetch_bot(transport)
        plugin = await _loaded(bot)
        conn = await plugin.ctx.voice.join(CA, VA)

        async def serve():
            await transport.read_request()
            transport.respond(
                b"HTTP/1.1 302 Found\r\n"
                b"Location: http://127.0.0.1/evil.mp3\r\n"
                b"Content-Length: 0\r\n\r\n"
            )

        server = asyncio.ensure_future(serve())
        await conn.play_url(FETCH_URL)
        assert await conn.wait_finished() is FinishReason.FAILED
        await server
        # The private hop was validated and refused pre-connect.
        assert len(transport.calls) == 1

    asyncio.run(scenario())


def test_stop_closes_the_fetch():
    async def scenario():
        transport = _FetchTransport()
        bot, created = _fetch_bot(transport)
        plugin = await _loaded(bot)
        conn = await plugin.ctx.voice.join(CA, VA)

        async def serve():
            await transport.read_request()
            transport.respond(
                b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\npartial"
            )
            # Then silence: the fetch sits in a read.

        server = asyncio.ensure_future(serve())
        await conn.play_url(FETCH_URL)
        await server
        conn.stop()
        assert await conn.wait_finished() is FinishReason.STOPPED
        player = created[0]
        assert player.pipes[0].task.done()
        # The server observed the fetch socket close.
        rest = await asyncio.wait_for(transport.server_reader.read(), 5)
        assert rest == b""
        await conn.leave()

    asyncio.run(scenario())
