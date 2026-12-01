"""Phase 5 refinement tests (owner decisions, 2026-11-29).

Item 1: track resolution happens OUTSIDE the music bot's queue
lock. The lock guards only the queue mutation itself, and a
generation counter — bumped by !stop and !clear — makes a play
whose resolve finishes after a stop/clear discard its result
instead of resurrecting playback. !stop must return immediately
while a slow resolve is still pending.

Item 2: Bot.health() distinguishes "handlers saturated" (the
dispatch cap is full and messages are waiting) from "poll
failing" (the poll loop is erroring), and both clear back to
healthy when the condition ends.

Everything runs on fakes; no network, no live Root, no Lavalink.
"""

import asyncio
import dataclasses
import os
import sys
import threading
import time
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
sys.modules.setdefault("livekit", types.ModuleType("livekit"))
sys.modules.setdefault("livekit.rtc", types.ModuleType("livekit.rtc"))

from examples.musicbot import musicbot as bot_module
from examples.musicbot.musicbot import ServeBot
from rootbot.config import BotConfig
from rootbot.core.bot import Bot, Health
from rootbot.testing import (
    FakeClock,
    FakePlayer,
    FakeRootApi,
    fake_channel,
    fake_community,
    fake_message,
    wait_until,
)
from rootbot.voice.session import live_processes

CA = "aaaaaaaa-1111-4111-8111-111111111111"
TA = "aaaaaaaa-5555-4555-8555-555555555555"
VA = "aaaaaaaa-3333-4333-8333-333333333333"
USER_A = "cccccccc-7777-4777-8777-777777777777"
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


# --- Framework harness (health tests) ---------------------------------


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


class _FlakyWatcher:
    """poll_all() raises while `failing`, then returns empty lists."""

    def __init__(self):
        self.sent = []
        self.failing = True

    def poll_all(self):
        if self.failing:
            raise RuntimeError("poll boom")
        return []

    def send(self, container_id, text):
        self.sent.append((container_id, text))
        return "sent-1"


def _msg(content, user, mid):
    return fake_message(mid, user, content, TA, CA)


def _loop_bot(watcher, clock, **cfg_kwargs):
    api = FakeRootApi(
        self_id=BOTID,
        communities=[fake_community(CA, "Alpha")],
        channels={CA: [fake_channel(TA, "general", 1, CA)]},
    )
    cfg = BotConfig(
        community_id=CA,
        container_id=TA,
        poll_seconds=5.0,
        rescan_seconds=0,
        **cfg_kwargs,
    )
    bot = Bot(api=api, config=cfg, clock=clock)
    bot.watcher = watcher
    return bot


async def _stop_loop(bot, clock, loop_task):
    bot.running = False
    # Advance while waiting: a loop caught mid-cycle enters a
    # fresh FakeClock sleep whose deadline a single, already-spent
    # advance cannot cross.
    for _ in range(500):
        if loop_task.done():
            break
        clock.advance(60)
        await asyncio.sleep(0.002)
    await asyncio.wait_for(loop_task, timeout=5)


# --- Item 2: health() separates saturation from poll failure ----------


def test_health_defaults_are_quiet_and_frozen():
    health = Health(running=False, last_poll_age=None, healthy=False)
    assert health.dispatch_inflight == 0
    assert health.dispatch_waiting == 0
    assert health.dispatch_saturated is False
    assert health.poll_consecutive_errors == 0
    assert health.last_poll_error is None
    assert health.last_poll_error_age is None
    assert health.poll_failing is False
    with pytest.raises(dataclasses.FrozenInstanceError):
        health.running = True


def test_health_reports_saturation_while_poll_is_fine():
    async def scenario():
        clock = FakeClock()
        cap, total = 2, 6
        flood = [_msg("!block", USER_A, f"m{i}") for i in range(total)]
        bot = _loop_bot(_ScriptedWatcher([flood]), clock, max_inflight_dispatches=cap)
        release = asyncio.Event()

        @bot.command("block")
        async def block(ctx):
            await release.wait()

        bot.running = True
        loop_task = asyncio.ensure_future(bot._poll_loop())
        try:
            # Handlers fill the cap and the rest of the batch waits:
            # saturated, while the poll itself is succeeding.
            await wait_until(
                lambda: bot.health().dispatch_saturated,
                state=lambda: repr(bot.health()),
            )
            health = bot.health()
            assert health.dispatch_inflight == cap
            assert health.dispatch_waiting == total - cap
            assert health.poll_failing is False
            assert health.poll_consecutive_errors == 0
            # Drain: saturation clears, counters return to zero.
            release.set()
            await wait_until(
                lambda: (
                    bot.health().dispatch_inflight == 0
                    and bot.health().dispatch_waiting == 0
                ),
                state=lambda: repr(bot.health()),
            )
            health = bot.health()
            assert health.dispatch_saturated is False
            assert health.poll_failing is False
        finally:
            release.set()
            await _stop_loop(bot, clock, loop_task)

    asyncio.run(scenario())


def test_health_reports_poll_failure_and_recovers():
    async def scenario():
        clock = FakeClock()
        watcher = _FlakyWatcher()
        bot = _loop_bot(watcher, clock)
        bot.running = True
        loop_task = asyncio.ensure_future(bot._poll_loop())
        try:
            # Several poll cycles, every one raising: the failure
            # state accumulates while dispatch sits idle.
            # Advance only once the loop is parked in its
            # FakeClock sleep: an advance that lands before the
            # sleep registers is spent without waking the loop.
            for _ in range(4):
                await _wait_for(lambda: len(clock._waiters) > 0)
                clock.advance(5)
            await _wait_for(lambda: bot._poll_consecutive_errors >= 2)
            health = bot.health()
            assert health.poll_failing is True
            assert health.poll_consecutive_errors >= 2
            assert health.last_poll_error is not None
            assert "poll boom" in health.last_poll_error
            assert health.last_poll_error_age is not None
            assert health.dispatch_inflight == 0
            assert health.dispatch_saturated is False
            # The watcher recovers: one good poll clears the streak.
            await _wait_for(lambda: len(clock._waiters) > 0)
            watcher.failing = False
            clock.advance(5)
            await _wait_for(lambda: not bot.health().poll_failing)
            health = bot.health()
            assert health.poll_consecutive_errors == 0
            assert health.dispatch_saturated is False
        finally:
            watcher.failing = False
            await _stop_loop(bot, clock, loop_task)

    asyncio.run(scenario())


# --- Music-bot harness -------------------------------------------------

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
    bot = ServeBot(FakeServeApi(), dict(CFG))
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


def serve_track(vid, title=None, duration=100_000):
    return {
        "title": title or vid,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "duration": duration,
        "author": "X",
    }


def _serve_msg(content, mid, user=USER_A):
    return fake_message(mid, user, content, TA, CA)


def _replies(bot):
    return [text for _cid, text in bot.watcher.sent]


class BlockingPlayer(FakePlayer):
    """play_process blocks until stop_current releases it."""

    def __init__(self):
        super().__init__()
        self.block = None
        self.stop_calls = 0

    async def play_process(self, proc):
        self.proc = proc
        self.played.append(proc)
        self.block = asyncio.Event()
        await self.block.wait()
        self.last_elapsed = 100.0

    def stop_current(self):
        self.stop_calls += 1
        super().stop_current()
        if self.block is not None:
            self.block.set()


async def _cancel_playback(bot):
    if bot.play_task is not None:
        bot.play_task.cancel()
        await asyncio.gather(bot.play_task, return_exceptions=True)


def _gated_resolve(gates):
    """A lavalink_resolve stand-in: queries whose URL contains a
    gated vid block on that threading.Event (resolution runs in an
    executor thread via run_blocking); others resolve at once."""

    def resolve(query):
        for vid, (entered, gate) in gates.items():
            if vid in query:
                entered.set()
                gate.wait(timeout=10)
                return "track", [serve_track(vid, f"Song {vid}")]
        raise AssertionError(f"unexpected resolve query: {query}")

    return resolve


# --- Item 1: resolve outside the lock, generation discards stale ------


def test_stop_returns_immediately_while_resolve_pending():
    async def scenario():
        bot = make_serve_bot()
        bot.schedule_idle_leave = lambda: None
        bot.api.presence[(CA, VA)] = [USER_A]
        created, orig_player = install_players([BlockingPlayer])
        orig_open = bot_module.open_stream
        orig_resolve = bot_module.lavalink_resolve
        entered, gate = threading.Event(), threading.Event()
        bot_module.open_stream = lambda player, url, seek=0: (url, seek)
        bot_module.lavalink_resolve = _gated_resolve({"v1": (entered, gate)})
        try:
            play_task = asyncio.ensure_future(
                bot.handle(_serve_msg("!play https://www.youtube.com/watch?v=v1", "p1"))
            )
            # The resolve is genuinely in flight, blocked in the
            # executor, and the gate stays shut for the whole stop.
            await wait_until(entered)
            await asyncio.wait_for(bot.handle(_serve_msg("!stop", "p2")), timeout=5)
            assert not gate.is_set()
            assert "Stopped." in _replies(bot)
            # Releasing the resolve must not resurrect anything:
            # the generation moved, so the result is discarded.
            gate.set()
            await asyncio.wait_for(play_task, timeout=5)
            assert bot.current is None
            assert bot.queue == []
            assert bot.play_task is None
            assert bot._conn is None
            assert live_processes() == []
            assert any("cancelled" in text for text in _replies(bot))
        finally:
            gate.set()
            bot_module.open_stream = orig_open
            bot_module.lavalink_resolve = orig_resolve
            bot_module.Player = orig_player
            await _cancel_playback(bot)

    asyncio.run(scenario())


def test_clear_during_pending_resolve_discards():
    async def scenario():
        bot = make_serve_bot()
        bot.schedule_idle_leave = lambda: None
        bot.api.presence[(CA, VA)] = [USER_A]
        created, orig_player = install_players([BlockingPlayer])
        orig_open = bot_module.open_stream
        orig_resolve = bot_module.lavalink_resolve
        entered, gate = threading.Event(), threading.Event()
        bot_module.open_stream = lambda player, url, seek=0: (url, seek)
        bot_module.lavalink_resolve = _gated_resolve({"v1": (entered, gate)})
        queued = bot.make_item(serve_track("v0", "Already Queued"), MSG)
        bot.queue = [queued]
        try:
            play_task = asyncio.ensure_future(
                bot.handle(_serve_msg("!play https://www.youtube.com/watch?v=v1", "p1"))
            )
            await wait_until(entered)
            # !clear also lands immediately and empties the queue.
            await asyncio.wait_for(bot.handle(_serve_msg("!clear", "p2")), timeout=5)
            assert bot.queue == []
            gate.set()
            await asyncio.wait_for(play_task, timeout=5)
            assert bot.current is None
            assert bot.queue == []
            assert bot.play_task is None
            assert bot._conn is None
            assert live_processes() == []
            assert any("cancelled" in text for text in _replies(bot))
        finally:
            gate.set()
            bot_module.open_stream = orig_open
            bot_module.lavalink_resolve = orig_resolve
            bot_module.Player = orig_player
            await _cancel_playback(bot)

    asyncio.run(scenario())


def test_concurrent_plays_enqueue_in_completion_order():
    async def scenario():
        bot = make_serve_bot()
        bot.schedule_idle_leave = lambda: None
        bot.api.presence[(CA, VA)] = [USER_A]
        created, orig_player = install_players([BlockingPlayer])
        orig_open = bot_module.open_stream
        orig_resolve = bot_module.lavalink_resolve
        entered_a, gate_a = threading.Event(), threading.Event()

        def resolve(query):
            if "vA" in query:
                entered_a.set()
                gate_a.wait(timeout=10)
                return "track", [serve_track("vA", "Song A")]
            return "track", [serve_track("vB", "Song B")]

        bot_module.open_stream = lambda player, url, seek=0: (url, seek)
        bot_module.lavalink_resolve = resolve
        try:
            # A is issued first but resolves slowly; B is issued
            # second and resolves at once. Neither waits on the
            # other's resolve: B lands first, A behind it.
            play_a = asyncio.ensure_future(
                bot.handle(_serve_msg("!play https://www.youtube.com/watch?v=vA", "p1"))
            )
            await wait_until(entered_a)
            play_b = asyncio.ensure_future(
                bot.handle(_serve_msg("!play https://www.youtube.com/watch?v=vB", "p2"))
            )
            await asyncio.wait_for(play_b, timeout=5)
            await wait_until(
                lambda: bot.current is not None and bot.current["title"] == "Song B",
                state=lambda: f"current={bot.current!r} queue={bot.queue!r}",
            )
            gate_a.set()
            await asyncio.wait_for(play_a, timeout=5)
            assert bot.current["title"] == "Song B"
            assert [item["title"] for item in bot.queue] == ["Song A"]
            assert not any("cancelled" in text for text in _replies(bot))
            assert live_processes() == []
        finally:
            gate_a.set()
            bot_module.open_stream = orig_open
            bot_module.lavalink_resolve = orig_resolve
            bot_module.Player = orig_player
            await _cancel_playback(bot)

    asyncio.run(scenario())


def test_pick_after_stop_is_discarded():
    async def scenario():
        bot = make_serve_bot()
        bot.schedule_idle_leave = lambda: None
        bot.api.presence[(CA, VA)] = [USER_A]
        created, orig_player = install_players([BlockingPlayer])
        orig_open = bot_module.open_stream
        orig_search = bot_module.lavalink_search
        results = [serve_track(f"s{i}", f"Search {i}") for i in range(3)]
        bot_module.open_stream = lambda player, url, seek=0: (url, seek)
        bot_module.lavalink_search = lambda query, limit=5: results
        try:
            await bot.handle(_serve_msg("!play some terms", "q1"))
            assert (USER_A, TA) in bot.picks
            await bot.handle(_serve_msg("!stop", "q2"))
            # The pick was offered before the stop: answering it
            # now must not resurrect playback.
            await bot.handle(_serve_msg("1", "q3"))
            assert (USER_A, TA) not in bot.picks
            assert bot.current is None
            assert bot.queue == []
            assert bot.play_task is None
            assert bot._conn is None
            assert live_processes() == []
            assert any("cancelled" in text for text in _replies(bot))
        finally:
            bot_module.open_stream = orig_open
            bot_module.lavalink_search = orig_search
            bot_module.Player = orig_player
            await _cancel_playback(bot)

    asyncio.run(scenario())
