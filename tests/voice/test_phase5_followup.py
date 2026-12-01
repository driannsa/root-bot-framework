"""Phase 5 follow-up tests (owner decisions, 2026-11-29).

Item 0: require_ffmpeg's clear error (the CI run #16 cause was a
missing ffmpeg binary on the runner). Item 1: a pending wait_for
from one user must not stall another user's events. Item 2:
per-command permission checks (caller predicate and bot-side
predicate). Item 3: voice reconnect — drop detection, bounded
jittered backoff, queue resume.

Everything runs on fakes; no network, no live Root, no Lavalink.
"""

import asyncio
import os
import shutil
import sys
import time
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
sys.modules.setdefault("livekit", types.ModuleType("livekit"))
sys.modules.setdefault("livekit.rtc", types.ModuleType("livekit.rtc"))

from rootbot.config import BotConfig
from rootbot.core.bot import Bot
from rootbot.errors import ConfigError
from rootbot.testing import (
    FakeClock,
    FakeRootApi,
    fake_channel,
    fake_community,
    fake_message,
)
from rootbot.voice.session import require_ffmpeg

CA = "aaaaaaaa-1111-4111-8111-111111111111"
TA = "aaaaaaaa-5555-4555-8555-555555555555"
USER_A = "cccccccc-7777-4777-8777-777777777777"
USER_B = "cccccccc-1111-4111-8111-111111111111"
BOTID = "dddddddd-8888-4888-8888-888888888888"


async def _pump(times=8):
    for _ in range(times):
        await asyncio.sleep(0)


async def _wait_for(predicate, budget=10.0):
    """Wait until predicate() holds, in real time.

    Poll cycles now complete in a worker thread, so a fixed
    number of sleep(0) pumps can spin past before the thread is
    scheduled on a loaded runner (CI proved a few hundred pumps
    too few). Waiting on the condition itself is the reliable
    signal; the bot's FakeClock is not advanced by this wait.
    """
    deadline = time.monotonic() + budget
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError(f"condition not met within {budget:.0f}s")
        await asyncio.sleep(0.002)


async def _stop_loop(loop_task, clock):
    """Stop the poll loop, advancing the clock while waiting.

    A loop caught mid-cycle enters a fresh FakeClock sleep whose
    deadline a single, already-spent advance cannot cross, so
    advance repeatedly until the task finishes.
    """
    for _ in range(500):
        if loop_task.done():
            break
        clock.advance(5)
        await asyncio.sleep(0.002)
    await asyncio.wait_for(loop_task, timeout=5)


class _ScriptedWatcher:
    """poll_all() returns the scripted batches, then empty lists."""

    def __init__(self, batches):
        self.batches = list(batches)
        self.sent = []

    def poll_all(self):
        return self.batches.pop(0) if self.batches else []

    def send(self, container_id, text):
        self.sent.append((container_id, text))
        return "sent-1"


def _msg(content, user, mid):
    return fake_message(mid, user, content, TA, CA)


def _loop_bot(batches, clock):
    api = FakeRootApi(
        self_id=BOTID,
        communities=[fake_community(CA, "Alpha")],
        channels={CA: [fake_channel(TA, "general", 1, CA)]},
    )
    cfg = BotConfig(
        community_id=CA, container_id=TA, poll_seconds=5.0, rescan_seconds=0
    )
    bot = Bot(api=api, config=cfg, clock=clock)
    bot.watcher = _ScriptedWatcher(batches)
    return bot


# --- Item 0: require_ffmpeg ----------------------------------------


def test_require_ffmpeg_returns_path_when_present(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/ffmpeg")
    assert require_ffmpeg() == "/usr/bin/ffmpeg"


def test_require_ffmpeg_names_the_fix_when_absent(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(ConfigError) as excinfo:
        require_ffmpeg()
    message = str(excinfo.value)
    assert "ffmpeg" in message
    assert "apt install ffmpeg" in message
    assert "brew install ffmpeg" in message
    assert "winget install ffmpeg" in message


# --- Item 1: a pending wait_for must not stall other users ---------


def test_wait_for_one_user_does_not_stall_another_user():
    async def scenario():
        clock = FakeClock()
        bot = _loop_bot(
            [
                [_msg("!ask", USER_A, "a1")],
                [_msg("!ping", USER_B, "b1")],
                [_msg("the answer", USER_A, "a2")],
            ],
            clock,
        )
        done = []

        @bot.command("ask")
        async def ask(ctx):
            answer = await ctx.ask("question?")
            done.append(("a", answer.content))

        @bot.command("ping")
        async def ping(ctx):
            done.append(("b", ctx.author_id))

        bot.running = True
        loop_task = asyncio.ensure_future(bot._poll_loop())
        try:
            # Batch 1 dispatched: A's handler is parked in ask().
            await _wait_for(lambda: len(bot._waiters) == 1)
            assert done == []
            assert len(bot._waiters) == 1
            # Advance only once the loop is parked in its
            # FakeClock sleep: an advance that lands before the
            # sleep registers is spent without waking the loop.
            await _wait_for(lambda: len(clock._waiters) > 0)
            clock.advance(5)
            await _wait_for(lambda: done == [("b", USER_B)])
            # Batch 2: B's command ran to completion while A is
            # still waiting. On the pre-fix loop (dispatch awaited
            # inline) B could not run until A's ask resolved.
            assert done == [("b", USER_B)]
            assert len(bot._waiters) == 1
            await _wait_for(lambda: len(clock._waiters) > 0)
            clock.advance(5)
            await _wait_for(lambda: len(done) == 2 and bot._waiters == [])
            # Batch 3: A's answer resolves the waiter; A's handler
            # completes after B's, with the right payload.
            assert done == [("b", USER_B), ("a", "the answer")]
            assert bot._waiters == []
        finally:
            bot.running = False
            await _stop_loop(loop_task, clock)

    asyncio.run(scenario())


def test_poll_loop_shutdown_drains_a_blocked_dispatch():
    async def scenario():
        clock = FakeClock()
        bot = _loop_bot([[_msg("!ask", USER_A, "a1")]], clock)

        @bot.command("ask")
        async def ask(ctx):
            await ctx.ask("question?")

        bot.running = True
        loop_task = asyncio.ensure_future(bot._poll_loop())
        await _wait_for(lambda: len(bot._waiters) == 1)
        assert len(bot._waiters) == 1
        # Stop the loop while the handler is still parked: the
        # in-flight dispatch is cancelled and its waiter removed,
        # so nothing outlives the loop.
        bot.running = False
        await _stop_loop(loop_task, clock)
        assert bot._waiters == []

    asyncio.run(scenario())


# --- Item 2: per-command permission checks (T4.1 gap, T4.7 gap) ----

OWNER = "eeeeeeee-9999-4999-8999-999999999999"


def _plain_bot(**cfg_kwargs):
    api = FakeRootApi(
        self_id=BOTID,
        communities=[fake_community(CA, "Alpha")],
        channels={CA: [fake_channel(TA, "general", 1, CA)]},
    )
    cfg = BotConfig(community_id=CA, container_id=TA, **cfg_kwargs)
    bot = Bot(api=api, config=cfg, clock=FakeClock())
    bot.watcher = _ScriptedWatcher([])
    return bot


def _replies(bot):
    return [text for _cid, text in bot.watcher.sent]


def test_requires_allows_and_denies_with_reply():
    async def scenario():
        bot = _plain_bot()
        ran = []
        allowed = {"yes": False}

        @bot.command(
            "mod",
            requires=lambda ctx: allowed["yes"],
            denied_reply="Moderators only.",
        )
        async def mod(ctx):
            ran.append(ctx.author_id)

        assert await bot.dispatch(_msg("!mod", USER_A, "m1")) is False
        assert ran == []
        assert _replies(bot) == ["Moderators only."]
        allowed["yes"] = True
        assert await bot.dispatch(_msg("!mod", USER_A, "m2")) is True
        assert ran == [USER_A]

    asyncio.run(scenario())


def test_requires_denial_without_reply_is_silent():
    async def scenario():
        bot = _plain_bot()

        @bot.command("mod", requires=lambda ctx: False)
        async def mod(ctx):
            raise AssertionError("handler must not run")

        assert await bot.dispatch(_msg("!mod", USER_A, "m1")) is False
        assert _replies(bot) == []

    asyncio.run(scenario())


def test_requires_with_is_owner_uses_the_owner_concept():
    async def scenario():
        bot = _plain_bot(owner_id=OWNER)
        ran = []

        @bot.command("admin", requires=lambda ctx: ctx.is_owner)
        async def admin(ctx):
            ran.append(ctx.author_id)

        assert await bot.dispatch(_msg("!admin", USER_A, "m1")) is False
        assert await bot.dispatch(_msg("!admin", OWNER, "m2")) is True
        assert ran == [OWNER]

    asyncio.run(scenario())


def test_denied_attempt_does_not_consume_cooldown():
    async def scenario():
        bot = _plain_bot()
        allowed = {"yes": False}
        ran = []

        @bot.command("mod", cooldown=60.0, requires=lambda ctx: allowed["yes"])
        async def mod(ctx):
            ran.append(True)

        assert await bot.dispatch(_msg("!mod", USER_A, "m1")) is False
        allowed["yes"] = True
        # Had the denial consumed the 60s cooldown, this would be
        # refused as well; permission runs first, so it executes.
        assert await bot.dispatch(_msg("!mod", USER_A, "m2")) is True
        assert ran == [True]

    asyncio.run(scenario())


def test_bot_requires_reports_the_missing_capability():
    async def scenario():
        bot = _plain_bot()
        ran = []

        def bot_check(ctx):
            if ctx.community_id == CA:
                return "the manage-messages permission"
            return None

        @bot.command("purge", bot_requires=bot_check)
        async def purge(ctx):
            ran.append(True)

        assert await bot.dispatch(_msg("!purge", USER_A, "m1")) is False
        assert ran == []
        assert _replies(bot) == [
            "I can't run !purge here: I am missing the manage-messages permission."
        ]

    asyncio.run(scenario())


def test_bot_requires_satisfied_runs_the_handler():
    async def scenario():
        bot = _plain_bot()
        ran = []

        @bot.command("purge", bot_requires=lambda ctx: None)
        async def purge(ctx):
            ran.append(True)

        assert await bot.dispatch(_msg("!purge", USER_A, "m1")) is True
        assert ran == [True]
        assert _replies(bot) == []

    asyncio.run(scenario())


# --- Item 3: voice reconnect (drop detection, backoff, resume) -----

from examples.musicbot import musicbot as bot_module
from examples.musicbot.musicbot import ServeBot
from rootbot.testing import FakePlayer, FakeVoiceBackend
from rootbot.voice.session import live_processes

VA = "aaaaaaaa-3333-4333-8333-333333333333"
CFG = {
    "community_id": CA,
    "container_id": VA,
    "communities": [{"id": CA, "name": "Alpha"}],
}
MSG = {"user_id": USER_A, "container_id": TA, "community_id": CA}


class FakeServeApi:
    def __init__(self):
        self.presence = {}
        self.communities = []
        self.channels = {}
        self.session_error = None
        self.session_calls = 0

    def webrtc_members(self, community_id, container_id):
        return list(self.presence.get((community_id, container_id), []))

    def list_communities(self):
        return list(self.communities)

    def list_channels(self, community_id):
        return list(self.channels.get(community_id, []))

    def session_create(self, community_id, container_id):
        self.session_calls += 1
        if self.session_error is not None:
            raise self.session_error
        return 2, "wss://fake.invalid", "fake-jwt"


class StubWatcher:
    def __init__(self):
        self.sent = []

    def send(self, container_id, text):
        self.sent.append((container_id, text))
        return "sent-1"


def make_serve_bot(clock=None):
    bot = ServeBot(FakeServeApi(), dict(CFG), voice_backend=FakeVoiceBackend())
    bot.communities = {
        CA: {"name": "Alpha", "channels": [{"id": VA, "name": "va", "type": 4}]},
    }
    bot.watcher = StubWatcher()
    if clock is not None:
        bot._clock_obj = clock
    return bot


def install_players(makers):
    """Replace musicbot.Player with a factory over zero-arg makers."""
    created = []

    def factory(url, jwt):
        player = makers[len(created)]()
        created.append(player)
        return player

    orig = bot_module.Player
    bot_module.Player = factory
    return created, orig


def test_fake_player_simulate_drop():
    player = FakePlayer()
    fired = []
    player.on_disconnect = lambda: fired.append(True)
    asyncio.run(player.connect())
    player.simulate_drop(elapsed=12.0)
    assert player.connected is False
    assert player.dropped is True
    assert player.last_elapsed == 12.0
    assert fired == [True]


def test_drop_during_playback_reconnects_and_resumes():
    bot = make_serve_bot()
    bot.schedule_idle_leave = lambda: None

    class DropPlayer(FakePlayer):
        async def play_process(self, proc):
            self.played.append(proc)
            self.simulate_drop(elapsed=30.0)
            raise RuntimeError("room disconnected")

    class FinishPlayer(FakePlayer):
        async def play_process(self, proc):
            self.played.append(proc)
            self.last_elapsed = 70.0

    created, orig_player = install_players([FinishPlayer])
    drop = DropPlayer()
    try:
        bot.preset_voice(drop)
        bot.voice_container = VA
        bot.voice_community = CA
        track = {
            "title": "Song",
            "url": "https://www.youtube.com/watch?v=vid1",
            "duration": 100_000,
            "author": "X",
        }
        bot.queue = [bot.make_item(track, MSG)]
        asyncio.run(bot.playback_loop())
    finally:
        bot_module.Player = orig_player
    # The track resumed on the fresh player at the drop position,
    # then played out; the session and queue state are coherent.
    # (The seeks are the players' recorded stream openings: the
    # connection opens each segment through stream_url now.)
    seeks = [seek for _url, seek in drop.streamed] + [
        seek for _url, seek in created[0].streamed
    ]
    assert seeks == [0, 30.0]
    assert bot._conn._player is created[0]
    assert created[0].connected is True
    assert bot.voice_container == VA
    assert bot.current is None
    assert bot.queue == []
    assert live_processes() == []


def _reconnect_state(bot, clock, attempts):
    """One-line state dump for assert messages in the reconnect tests."""
    return (
        f"attempts={len(attempts)} clock.sleeps={clock.sleeps} "
        f"clock.moment={clock.moment} player={bot.player!r} "
        f"voice_container={bot.voice_container!r} "
        f"voice_community={bot.voice_community!r} "
        f"watcher.sent={bot.watcher.sent!r} "
        f"live_processes={live_processes()!r}"
    )


def test_reconnect_exhaustion_clears_state_and_notifies():
    clock = FakeClock()
    bot = make_serve_bot(clock=clock)
    bot._reconnect_rand = lambda: 1.0
    dead = FakePlayer()
    dead.connected = True
    bot.preset_voice(dead)
    bot.voice_container = VA
    bot.voice_community = CA
    dead.simulate_drop()
    attempts = []

    def factory(url, jwt):
        attempts.append(1)
        return FakePlayer(fail_connect=True)

    orig_player = bot_module.Player
    bot_module.Player = factory
    try:

        async def scenario():
            # Event-based drive (Blocker 1 addendum): the signal
            # that the reconnect sequence has exhausted is the
            # exhaustion notify itself, which the watcher records
            # as an asyncio.Event the moment it is sent. While
            # waiting, the harness only keeps the machinery moving:
            # pump the loop so the per-attempt executor round trips
            # (session_create) land, and advance the fake clock in
            # small steps so a backoff sleep fires whenever it
            # registers. The old driver stopped advancing the clock
            # after a fixed 300 iterations and fell back to a
            # real-time wait_for: iterations burn at loop speed, so
            # under load the budget ran out while an attempt was
            # still in its executor round trip, the backoff sleep
            # registered after the budget was gone, and nothing ever
            # advanced the clock again — the task parked in
            # FakeClock.sleep and the wait_for could only expire.
            # The 30 s bound below is a hang guard, not a behaviour
            # timeout: on expiry it raises, naming the wait and
            # showing the state.
            notified = asyncio.Event()

            class NotifyWatcher(StubWatcher):
                def send(self, container_id, text):
                    message_id = super().send(container_id, text)
                    if text == bot_module.VOICE_DROP_REPLY:
                        notified.set()
                    return message_id

            bot.watcher = NotifyWatcher()
            task = asyncio.ensure_future(bot.reconnect_voice(notify_container=TA))
            loop = asyncio.get_running_loop()
            guard = loop.time() + 30.0
            while not notified.is_set() and not task.done():
                await _pump(10)
                if notified.is_set() or task.done():
                    break
                clock.advance(0.25)
                if loop.time() > guard:
                    raise AssertionError(
                        "hang guard expired waiting for the reconnect "
                        "exhaustion notify (VOICE_DROP_REPLY) or the "
                        "reconnect task to finish: "
                        f"{_reconnect_state(bot, clock, attempts)} "
                        f"task.done()={task.done()}"
                    )
            # The notify is sent just before the return; let the
            # task hand back its result (or raise its real error).
            while not task.done():
                await _pump(10)
                if loop.time() > guard:
                    raise AssertionError(
                        "hang guard expired waiting for the reconnect "
                        "task to return after the exhaustion notify: "
                        f"{_reconnect_state(bot, clock, attempts)}"
                    )
            return task.result()

        result = asyncio.run(scenario())
    finally:
        bot_module.Player = orig_player
    assert result is False, (
        f"expected reconnect exhaustion to return False: "
        f"{_reconnect_state(bot, clock, attempts)}"
    )
    assert len(attempts) == bot_module.RECONNECT_MAX_ATTEMPTS, (
        f"expected {bot_module.RECONNECT_MAX_ATTEMPTS} join attempts: "
        f"{_reconnect_state(bot, clock, attempts)}"
    )
    # Full-jitter backoff with rand == 1: base 1s doubling, cap 30s.
    assert clock.sleeps == [1.0, 2.0, 4.0, 8.0], (
        f"expected backoff sleeps [1.0, 2.0, 4.0, 8.0]: "
        f"{_reconnect_state(bot, clock, attempts)}"
    )
    assert all(0.0 <= s <= 30.0 for s in clock.sleeps), (
        f"expected every backoff sleep within the 30s cap: "
        f"{_reconnect_state(bot, clock, attempts)}"
    )
    # Clean idle: no player, no voice target, no orphan processes,
    # and the channel was told.
    assert bot._conn is None, (
        f"expected no player after exhaustion: {_reconnect_state(bot, clock, attempts)}"
    )
    assert bot.voice_container is None, (
        f"expected the voice container cleared after exhaustion: "
        f"{_reconnect_state(bot, clock, attempts)}"
    )
    assert bot.voice_community is None, (
        f"expected the voice community cleared after exhaustion: "
        f"{_reconnect_state(bot, clock, attempts)}"
    )
    assert (TA, bot_module.VOICE_DROP_REPLY) in bot.watcher.sent, (
        f"expected the exhaustion notify to be sent: "
        f"{_reconnect_state(bot, clock, attempts)}"
    )
    assert live_processes() == [], (
        f"expected no orphan processes after exhaustion: "
        f"{_reconnect_state(bot, clock, attempts)}"
    )


def test_watchdog_detects_silent_drop_and_reconnects():
    clock = FakeClock()
    bot = make_serve_bot(clock=clock)
    live = FakePlayer()
    live.connected = True
    bot.preset_voice(live)
    bot.voice_container = VA
    bot.voice_community = CA
    created, orig_player = install_players([FakePlayer])
    try:

        async def scenario():
            await bot.voice_watchdog()
            assert bot._voice_seen_connected is True
            live.connected = False  # silent drop: no flag, no event
            clock.advance(bot_module.VOICE_WATCHDOG_SECONDS + 1)
            await bot.voice_watchdog()
            for _ in range(200):
                await _pump(5)
                if bot._reconnect_task is None:
                    break

        asyncio.run(scenario())
    finally:
        bot_module.Player = orig_player
    assert bot._conn._player is created[0]
    assert created[0].connected is True
    assert bot._reconnect_task is None


def test_watchdog_leaves_playback_drops_to_the_loop():
    clock = FakeClock()
    bot = make_serve_bot(clock=clock)
    dead = FakePlayer()
    dead.connected = True
    bot.preset_voice(dead)
    bot.voice_container = VA
    bot.voice_community = CA

    async def scenario():
        await bot.voice_watchdog()
        dead.simulate_drop()
        bot.play_task = object()  # playback is running: loop owns it
        clock.advance(bot_module.VOICE_WATCHDOG_SECONDS + 1)
        await bot.voice_watchdog()
        assert bot._reconnect_task is None

    asyncio.run(scenario())
    assert bot._conn._player is dead


# --- Item 0: coverage margin for the modules Phase 5 left thin -----
# (real behaviour tests; the ratchet stays at 81, the margin above
# it is what run #16 showed to be fragile)

import logging

from examples.musicbot.music import Lavalink
from rootbot.adapters.root import wire
from rootbot.config import dotenv_candidates, parse_dotenv
from rootbot.core.converters import convert, parse_duration
from rootbot.diagnostics import SetupError
from rootbot.errors import ConversionError
from rootbot.logging import RedactingFormatter, configure_logging


def test_wire_find_field_and_varint_descend_into_nested_messages():
    inner = wire.field_bytes(3, b"deep")
    outer = wire.field_varint(1, 42) + wire.field_bytes(2, inner)
    assert wire.find_varint(outer, 1) == 42
    assert wire.find_field(outer, 3) == b"deep"
    assert wire.find_field(outer, 9) is None
    assert wire.find_varint(outer, 9) is None
    assert wire.try_parse(b"") == []


def test_wire_guid_round_trip_and_rejects_garbage():
    guid = "aaaaaaaa-1111-4111-8111-111111111111"
    assert wire.parse_guid(wire.guid_message(guid)) == guid
    assert wire.parse_guid(b"junk") is None
    assert wire.parse_guid(wire.field_varint(1, 7)) is None


def test_wire_grpc_frame_round_trip():
    framed = wire.grpc_frame(b"abc")
    assert wire.grpc_deframe(framed) == b"abc"
    assert wire.grpc_deframe(b"\x00\x00") is None


def test_converter_error_paths_are_clear():
    with pytest.raises(ConversionError):
        convert("float", "abc")
    with pytest.raises(ConversionError):
        convert("bool", "maybe")
    with pytest.raises(ConversionError):
        convert("bogus-kind", "x")
    with pytest.raises(ConversionError):
        parse_duration("")
    with pytest.raises(ConversionError):
        parse_duration("5x")
    with pytest.raises(ConversionError):
        parse_duration("10m5")
    assert parse_duration("1h30m") == 5400.0
    assert convert("duration", "90") == 90.0


def test_parse_dotenv_skips_comments_and_unquotes(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# a comment\n"
        "\n"
        "TOKEN=abc123\n"
        'QUOTED="some value"\n'
        "SINGLE='x'\n"
        "NOEQUALS\n"
        "SPACED = spaced value \n"
    )
    assert parse_dotenv(str(env_file)) == {
        "TOKEN": "abc123",
        "QUOTED": "some value",
        "SINGLE": "x",
        "SPACED": "spaced value",
    }
    assert parse_dotenv(None) == {}
    assert parse_dotenv(str(tmp_path / "missing")) == {}


def test_dotenv_candidates_prefers_rootbot_env(monkeypatch):
    monkeypatch.setenv("ROOTBOT_ENV", "/somewhere/custom.env")
    candidates = dotenv_candidates()
    assert candidates[0] == "/somewhere/custom.env"
    assert ".env" in candidates


def test_lavalink_resolve_search_playlist_and_unknown(monkeypatch):
    lavalink = Lavalink(base_url="http://127.0.0.1:2333", password="pw")
    track_payload = {
        "encoded": "e1",
        "info": {
            "title": "Song",
            "author": "X",
            "length": 1000,
            "identifier": "vid",
            "uri": "https://www.youtube.com/watch?v=vid",
        },
    }
    monkeypatch.setattr(
        lavalink,
        "fetch",
        lambda identifier: {
            "loadType": "search",
            "data": [track_payload, track_payload],
        },
    )
    kind, tracks = lavalink.resolve("anything")
    assert kind == "search"
    assert len(tracks) == 2
    assert lavalink.load("anything").title == "Song"
    assert len(lavalink.search("anything", limit=1)) == 1
    monkeypatch.setattr(
        lavalink,
        "fetch",
        lambda identifier: {
            "loadType": "playlist",
            "data": {"tracks": [track_payload]},
        },
    )
    kind, tracks = lavalink.resolve("anything")
    assert kind == "playlist"
    assert len(tracks) == 1
    monkeypatch.setattr(
        lavalink, "fetch", lambda identifier: {"loadType": "empty", "data": {}}
    )
    assert lavalink.resolve("anything") == (None, [])
    assert lavalink.load("anything") is None


def test_lavalink_password_from_file_and_env(tmp_path, monkeypatch):
    pw_file = tmp_path / "lavalink-password"
    pw_file.write_text("from-file\n")
    lavalink = Lavalink(base_url="http://127.0.0.1:2333", password_file=str(pw_file))
    monkeypatch.delenv("LAVALINK_PASSWORD", raising=False)
    assert lavalink.password() == "from-file"
    assert lavalink.available() is True
    monkeypatch.setenv("LAVALINK_PASSWORD", "from-env")
    assert lavalink.password() == "from-env"
    empty = Lavalink(
        base_url="http://127.0.0.1:2333",
        password_file=str(tmp_path / "missing"),
    )
    monkeypatch.delenv("LAVALINK_PASSWORD", raising=False)
    # No default password file remains: an unconfigured client
    # no longer resolves to an empty password, it raises the
    # RB-E014 setup error. available() still just reports False.
    with pytest.raises(SetupError) as excinfo:
        empty.password()
    assert excinfo.value.error_id == "RB-E014"
    assert empty.available() is False


def test_configure_logging_with_format_reformats_handlers():
    logger = logging.getLogger("rootbot.bot")
    handler = logging.StreamHandler()
    logger.addHandler(handler)
    try:
        configure_logging(fmt="%(message)s")
        assert isinstance(handler.formatter, RedactingFormatter)
    finally:
        logger.removeHandler(handler)
