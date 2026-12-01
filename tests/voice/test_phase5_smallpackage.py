"""Pre-Phase-6 small package tests (owner decisions, 2026-11-29).

Item 1: dispatch is bounded — a semaphore caps in-flight dispatch
tasks, and pending asks are capped per user with a fail-fast typed
error. Item 2: rapid music commands (!skip twice, !play then
!stop, !skip on an empty queue, !play during a search pick) keep
the queue and playback state correct under concurrent dispatch.
Item 3: the voice watchdog stays quiet in the paused, idle and
between-track states.

Everything runs on fakes; no network, no live Root, no Lavalink.
"""

import asyncio
import os
import sys
import time
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
sys.modules.setdefault("livekit", types.ModuleType("livekit"))
sys.modules.setdefault("livekit.rtc", types.ModuleType("livekit.rtc"))

from rootbot.config import BotConfig
from rootbot.core.bot import Bot
from rootbot.errors import ConfigError, TooManyWaitersError
from rootbot.testing import (
    FakeClock,
    FakeRootApi,
    fake_channel,
    fake_community,
    fake_message,
)

CA = "aaaaaaaa-1111-4111-8111-111111111111"
TA = "aaaaaaaa-5555-4555-8555-555555555555"
TA2 = "aaaaaaaa-6666-4666-8666-666666666666"
VA = "aaaaaaaa-3333-4333-8333-333333333333"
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


def _msg_in(content, user, mid, container):
    return fake_message(mid, user, content, container, CA)


def _loop_bot(batches, clock, **cfg_kwargs):
    api = FakeRootApi(
        self_id=BOTID,
        communities=[fake_community(CA, "Alpha")],
        channels={
            CA: [
                fake_channel(TA, "general", 1, CA),
                fake_channel(TA2, "random", 1, CA),
            ]
        },
    )
    cfg = BotConfig(
        community_id=CA,
        container_id=TA,
        poll_seconds=5.0,
        rescan_seconds=0,
        **cfg_kwargs,
    )
    bot = Bot(api=api, config=cfg, clock=clock)
    bot.watcher = _ScriptedWatcher(batches)
    return bot


def _replies(bot):
    return [text for _cid, text in bot.watcher.sent]


# --- Item 1: the in-flight dispatch cap ------------------------------


def test_dispatch_cap_bounds_inflight_and_loses_nothing():
    async def scenario():
        clock = FakeClock()
        cap, total = 4, 24
        flood = [_msg("!block", USER_A, f"m{i}") for i in range(total)]
        bot = _loop_bot(
            [flood, [_msg("!ping", USER_B, "b1")]],
            clock,
            max_inflight_dispatches=cap,
        )
        state = {"active": 0, "max_active": 0, "done": 0}
        release = asyncio.Event()

        @bot.command("block")
        async def block(ctx):
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            await release.wait()
            state["active"] -= 1
            state["done"] += 1

        @bot.command("ping")
        async def ping(ctx):
            await ctx.reply("pong")

        bot.running = True
        loop_task = asyncio.ensure_future(bot._poll_loop())
        try:
            # The whole flood is dispatched from one poll batch, but
            # only `cap` handlers may be in flight at once.
            for _ in range(100):
                await _pump(5)
                if state["active"] == cap:
                    break
            assert state["active"] == cap
            assert state["max_active"] == cap
            assert state["done"] == 0
            # Release the handlers: every flooded message is handled
            # (queued on the semaphore, never dropped), and the cap
            # is never exceeded while they drain.
            release.set()
            for _ in range(200):
                await _pump(5)
                if state["done"] == total:
                    break
            assert state["done"] == total
            assert state["max_active"] <= cap
            # After the flood drains, the next poll batch — another
            # user's command — is still processed.
            clock.advance(5)
            await _wait_for(lambda: "pong" in _replies(bot))
            assert "pong" in _replies(bot)
            assert bot._waiters == []
        finally:
            bot.running = False
            await _stop_loop(loop_task, clock)

    asyncio.run(scenario())


class _BlockingWatcher:
    """poll_all() blocks the calling thread for ~0.3 s, the way a
    slow synchronous HTTP poll blocks whatever thread runs it."""

    def __init__(self):
        self.sent = []
        self.poll_calls = 0

    def poll_all(self):
        self.poll_calls += 1
        time.sleep(0.3)
        return []

    def send(self, container_id, text):
        self.sent.append((container_id, text))
        return "sent-1"


def test_blocking_poll_does_not_stall_the_event_loop():
    """Regression: _poll_loop must offload poll_all() to a worker
    thread. A synchronous 0.3 s poll on the loop thread would freeze
    every other task for its whole duration; the ticker's largest
    gap between ticks must stay far below the block (generous bound,
    well above scheduler jitter), and poll cycles must still
    complete (``_last_poll_at`` set, no poll errors)."""

    async def scenario():
        clock = FakeClock()
        bot = _loop_bot([], clock)
        bot.watcher = _BlockingWatcher()
        ticks = []

        async def ticker():
            while True:
                ticks.append(time.monotonic())
                await asyncio.sleep(0.02)

        bot.running = True
        ticker_task = asyncio.ensure_future(ticker())
        try:
            # Let the ticker record ticks before the first poll
            # starts, so a loop stall shows up as a gap between
            # ticks, not just a late first tick.
            await _pump(3)
            assert ticks
            loop_task = asyncio.ensure_future(bot._poll_loop())
            try:
                # Real-time window covering the first 0.3 s poll.
                await asyncio.sleep(0.4)
                assert bot.watcher.poll_calls >= 1
                assert bot._last_poll_at is not None
                assert bot._poll_consecutive_errors == 0
                # A second cycle still completes after the clock
                # advances past the poll interval.
                clock.advance(5)
                await asyncio.sleep(0.4)
                assert bot.watcher.poll_calls >= 2
                assert bot._poll_consecutive_errors == 0
            finally:
                bot.running = False
                await _stop_loop(loop_task, clock)
        finally:
            ticker_task.cancel()
            await asyncio.gather(ticker_task, return_exceptions=True)
        gaps = [later - earlier for earlier, later in zip(ticks, ticks[1:])]
        assert gaps, "ticker never ticked during the blocking poll"
        assert max(gaps) < 0.2, (
            f"event loop stalled during a blocking poll: "
            f"max ticker gap {max(gaps):.3f}s over {len(gaps)} gaps"
        )

    asyncio.run(scenario())


def test_dispatch_cap_config_is_validated():
    with pytest.raises(ConfigError):
        BotConfig(max_inflight_dispatches=0).validate()
    with pytest.raises(ConfigError):
        BotConfig(max_inflight_dispatches=1.5).validate()
    with pytest.raises(ConfigError):
        BotConfig(max_pending_asks_per_user=0).validate()
    with pytest.raises(ConfigError):
        BotConfig(max_pending_asks_per_user=True).validate()
    BotConfig(max_inflight_dispatches=1, max_pending_asks_per_user=3).validate()


# --- Item 1: the per-user pending-ask cap ----------------------------


def test_wait_for_user_cap_is_per_user_and_frees_on_resolve():
    async def scenario():
        bot = _loop_bot([], FakeClock())
        first = asyncio.ensure_future(bot.wait_for("on_message", user=USER_A))
        await _pump()
        assert bot._pending_waits_for(USER_A) == 1
        # A second attributed wait for the same user fails fast.
        with pytest.raises(TooManyWaitersError):
            await bot.wait_for("on_message", user=USER_A)
        # Other users, and anonymous waits, are not affected.
        other = asyncio.ensure_future(bot.wait_for("on_message", user=USER_B))
        anon = asyncio.ensure_future(bot.wait_for("on_message"))
        await _pump()
        assert len(bot._waiters) == 3
        await bot.emit("on_message", _msg("hi", USER_A, "x1"))
        await asyncio.gather(first, other, anon)
        assert bot._waiters == []
        assert bot._pending_waits_for(USER_A) == 0
        # The freed slot can be taken again.
        again = asyncio.ensure_future(bot.wait_for("on_message", user=USER_A))
        await _pump()
        assert bot._pending_waits_for(USER_A) == 1
        again.cancel()
        with pytest.raises(asyncio.CancelledError):
            await again
        assert bot._waiters == []

    asyncio.run(scenario())


def test_pending_ask_cap_is_configurable():
    async def scenario():
        bot = _loop_bot([], FakeClock(), max_pending_asks_per_user=2)
        waits = [
            asyncio.ensure_future(bot.wait_for("on_message", user=USER_A))
            for _ in range(2)
        ]
        await _pump()
        assert bot._pending_waits_for(USER_A) == 2
        with pytest.raises(TooManyWaitersError):
            await bot.wait_for("on_message", user=USER_A)
        for task in waits:
            task.cancel()
        await asyncio.gather(*waits, return_exceptions=True)
        assert bot._waiters == []

    asyncio.run(scenario())


def test_second_ask_from_same_user_fails_fast():
    async def scenario():
        bot = _loop_bot([], FakeClock())
        caught = []

        @bot.command("ask")
        async def ask(ctx):
            try:
                await ctx.ask("question?")
            except TooManyWaitersError as e:
                caught.append(e)

        first = asyncio.ensure_future(bot.dispatch(_msg("!ask", USER_A, "a1")))
        await _pump()
        assert len(bot._waiters) == 1
        # The same user asking again — here in another channel, so
        # the message itself does not answer the pending question —
        # is refused immediately: the typed error, no second prompt,
        # no second waiter. The cap is per user, not per channel.
        await bot.dispatch(_msg_in("!ask", USER_A, "a2", TA2))
        assert len(caught) == 1
        assert caught[0].user_facing is True
        assert _replies(bot) == ["question?"]
        assert len(bot._waiters) == 1
        # Another user can still ask.
        second = asyncio.ensure_future(bot.dispatch(_msg("!ask", USER_B, "b1")))
        await _pump()
        assert len(bot._waiters) == 2
        # Answering drains both waiters.
        await bot.dispatch(_msg("answer a", USER_A, "a3"))
        await bot.dispatch(_msg("answer b", USER_B, "b3"))
        await asyncio.gather(first, second)
        assert bot._waiters == []
        assert caught == caught[:1]

    asyncio.run(scenario())


def test_second_ask_refusal_reaches_the_user_in_chat():
    async def scenario():
        bot = _loop_bot([], FakeClock())

        @bot.command("ask")
        async def ask(ctx):
            await ctx.ask("question?")

        first = asyncio.ensure_future(bot.dispatch(_msg("!ask", USER_A, "a1")))
        await _pump()
        assert len(bot._waiters) == 1
        # Uncaught, the user-facing error is what dispatch replies
        # with (ADR-002 audience split), not a generic failure.
        await bot.dispatch(_msg_in("!ask", USER_A, "a2", TA2))
        replies = _replies(bot)
        assert replies[0] == "question?"
        assert any("already have a question pending" in text for text in replies)
        assert len(bot._waiters) == 1
        await bot.dispatch(_msg("answer", USER_A, "a3"))
        await first
        assert bot._waiters == []

    asyncio.run(scenario())


# --- Music-bot harness (shared by items 2 and 3) ----------------------

import threading

from examples.musicbot import musicbot as bot_module
from examples.musicbot.musicbot import ServeBot
from rootbot.testing import FakePlayer, FakeVoiceBackend, wait_until
from rootbot.voice.session import PlaybackState, live_processes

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


def serve_track(vid, title=None, duration=100_000):
    return {
        "title": title or vid,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "duration": duration,
        "author": "X",
    }


def _serve_msg(content, mid, user=USER_A):
    return fake_message(mid, user, content, TA, CA)


# --- Item 3: the watchdog stays quiet in healthy states ---------------


def _watchdog_bot():
    clock = FakeClock()
    bot = make_serve_bot(clock=clock)
    player = FakePlayer()
    player.connected = True
    bot.preset_voice(player)
    bot.voice_container = VA
    bot.voice_community = CA
    return clock, bot, player


async def _drive_watchdog(bot, clock, ticks=5):
    for _ in range(ticks):
        clock.advance(bot_module.VOICE_WATCHDOG_SECONDS + 1)
        await bot.voice_watchdog()
        await _pump()
    assert bot._reconnect_task is None


def test_watchdog_quiet_while_paused():
    async def scenario():
        clock, bot, player = _watchdog_bot()
        bot.current = bot.make_item(serve_track("v1"), MSG)
        player.set_paused(True)
        assert bot.playback_state is PlaybackState.PAUSED
        bot.play_task = asyncio.ensure_future(asyncio.sleep(3600))
        try:
            await _drive_watchdog(bot, clock)
        finally:
            bot.play_task.cancel()
            await asyncio.gather(bot.play_task, return_exceptions=True)
        assert bot._conn._player is player
        assert bot.api.session_calls == 0

    asyncio.run(scenario())


def test_watchdog_quiet_while_idle():
    async def scenario():
        clock, bot, player = _watchdog_bot()
        assert bot.playback_state is PlaybackState.IDLE
        await _drive_watchdog(bot, clock)
        # The watchdog did run (it registered the healthy session);
        # it simply never escalated to a reconnect.
        assert bot._voice_seen_connected is True
        assert bot._conn._player is player
        assert bot.api.session_calls == 0

    asyncio.run(scenario())


def test_watchdog_quiet_between_tracks():
    async def scenario():
        clock, bot, player = _watchdog_bot()
        # One track has ended, the next is queued, and the playback
        # task is between items: current is None, the task lives.
        bot.queue = [bot.make_item(serve_track("v2"), MSG)]
        bot.play_task = asyncio.ensure_future(asyncio.sleep(3600))
        try:
            await _drive_watchdog(bot, clock)
        finally:
            bot.play_task.cancel()
            await asyncio.gather(bot.play_task, return_exceptions=True)
        assert bot._conn._player is player
        assert bot.api.session_calls == 0
        assert len(bot.queue) == 1

    asyncio.run(scenario())


# --- Item 2: rapid commands keep the queue correct --------------------


class BlockingPlayer(FakePlayer):
    """play_process blocks until stop_current releases it, the way
    killing the real process ends the wait. Each call blocks on a
    fresh event, so consecutive tracks block independently."""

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


class ManualPlayer(FakePlayer):
    """play_process blocks until the test releases that call;
    stop_current only records. Used to land both !skip commands
    while the same track is still current, deterministically: the
    commands' ordering, not process teardown timing, is what the
    double-skip test pins.

    Synchronization is event-based: each play_process call appends
    a release event to ``blocks`` and a start event to ``started``;
    tests await :meth:`wait_started` instead of polling. (Blocker 1:
    the old yield-counted poll could exhaust its budget while the
    playback loop was still waiting on an executor-thread announce,
    even though playback was healthy — the wait must be measured in
    events and real time, not loop yields.)
    """

    def __init__(self):
        super().__init__()
        self.blocks = []
        self.started = []
        self.stop_calls = 0
        self._appended = asyncio.Event()

    async def play_process(self, proc):
        self.proc = proc
        self.played.append(proc)
        block = asyncio.Event()
        start = asyncio.Event()
        self.blocks.append(block)
        self.started.append(start)
        appended, self._appended = self._appended, asyncio.Event()
        appended.set()
        start.set()
        await block.wait()
        self.last_elapsed = 0.0

    async def wait_started(self, index, timeout_s=10.0):
        """Wait until play_process call ``index`` (0-based) begins.

        Event-based: sleeps on the append signal, never polls. The
        timeout is a hang guard in real seconds — the work being
        awaited is wall-clock work (announces, executor sends), so
        its latency is real time, not loop yields. On expiry the
        error names the wait and the player state, instead of
        surfacing as a bare ``assert False``.
        """

        async def _wait():
            while len(self.started) <= index:
                appended = self._appended
                if len(self.started) > index:
                    break
                await appended.wait()
            await self.started[index].wait()

        try:
            await asyncio.wait_for(_wait(), timeout_s)
        except TimeoutError:
            raise AssertionError(
                f"track {index} never started: played={self.played!r} "
                f"blocks={len(self.blocks)} stop_calls={self.stop_calls}"
            ) from None

    def stop_current(self):
        self.stop_calls += 1
        super().stop_current()


async def _cancel_playback(bot):
    if bot.play_task is not None:
        bot.play_task.cancel()
        await asyncio.gather(bot.play_task, return_exceptions=True)


def _skip_state(bot, player):
    """One-line state dump for assert messages in the skip tests."""
    current = bot.current["title"] if bot.current else None
    queue = [item["title"] for item in bot.queue]
    return (
        f"current={current!r} queue={queue!r} "
        f"stop_calls={player.stop_calls} blocks={len(player.blocks)} "
        f"played={player.played!r} live_processes={live_processes()!r}"
    )


async def _skip_twice_scenario():
    """Two !skip commands land while track A is current; playback
    must advance exactly one track. Shared by the single-run test,
    the repeat-stability regression and (in gated form) the
    slow-announce regression."""
    bot = make_serve_bot()
    bot.schedule_idle_leave = lambda: None
    bot.api.presence[(CA, VA)] = [USER_A]
    player = ManualPlayer()
    player.connected = True
    bot.preset_voice(player)
    bot.voice_container = VA
    bot.voice_community = CA
    items = [
        bot.make_item(serve_track(vid, title), MSG)
        for vid, title in (("vA", "Song A"), ("vB", "Song B"), ("vC", "Song C"))
    ]
    bot.queue = list(items)
    bot.play_task = asyncio.ensure_future(bot.playback_loop())
    try:
        # Track A is current, parked inside play_process.
        await player.wait_started(0)
        assert bot.current is items[0], (
            f"expected Song A current once its play starts: {_skip_state(bot, player)}"
        )
        # Two !skip commands land while A is still the current
        # track (the poll loop dispatches them as separate tasks).
        await asyncio.gather(
            bot.handle(_serve_msg("!skip", "s1")),
            bot.handle(_serve_msg("!skip", "s2")),
        )
        assert player.stop_calls == 2, (
            f"expected both skips to reach the player: {_skip_state(bot, player)}"
        )
        # A's process ends now: the loop consumes `interrupted`
        # once and advances exactly one track — B is not also
        # consumed by the second skip.
        player.blocks[0].set()
        await player.wait_started(1)
        assert bot.current is items[1], (
            f"expected Song B current after exactly one advance: "
            f"{_skip_state(bot, player)}"
        )
        assert bot.queue == [items[2]], (
            f"expected only Song C left in the queue: {_skip_state(bot, player)}"
        )
        assert live_processes() == [], (
            f"expected no live processes: {_skip_state(bot, player)}"
        )
    finally:
        await _cancel_playback(bot)


def test_skip_twice_in_succession_advances_once():
    asyncio.run(_skip_twice_scenario())


def test_skip_twice_scenario_repeats_cleanly():
    """Blocker 1 regression (stability): the failure was
    intermittent — a few percent of runs, only under coverage or
    load — so one green run proves little. Fifty consecutive runs
    of the scenario under the event-based waits pin the fix."""
    for _ in range(50):
        asyncio.run(_skip_twice_scenario())


def test_skip_twice_with_slow_announce_advances_once():
    """Blocker 1 regression (deterministic): Song B's now-playing
    announce is held at the plugin's async say() boundary. The
    playback loop must wait inside that announce — B already
    current, not yet started — and once the announce lands it must
    advance exactly once. This is the production behaviour the old
    yield-counted wait could not observe within its budget.

    The gate sits on MusicPlugin.say, an async boundary, and not
    on the watcher: Bot.say calls watcher.send inline on the loop
    thread, so a blocking watcher gate would freeze the whole loop
    instead of holding one announce in flight (that is how this
    test failed when it was first transplanted onto the plugin
    architecture: the gate's 30 s block starved the very wait that
    was supposed to observe it)."""

    async def scenario():
        bot = make_serve_bot()
        bot.schedule_idle_leave = lambda: None
        bot.api.presence[(CA, VA)] = [USER_A]
        player = ManualPlayer()
        player.connected = True
        bot.preset_voice(player)
        bot.voice_container = VA
        bot.voice_community = CA
        # Hold the first say() that announces Song B. The announce
        # text is the track's np card, which carries its title.
        plugin = bot.plugin
        real_say = plugin.say
        announce_entered = asyncio.Event()
        announce_release = asyncio.Event()

        async def gated_say(container_id, text):
            if "Song B" in text and not announce_entered.is_set():
                announce_entered.set()
                await announce_release.wait()
            return await real_say(container_id, text)

        plugin.say = gated_say
        items = [
            bot.make_item(serve_track(vid, title), MSG)
            for vid, title in (("vA", "Song A"), ("vB", "Song B"), ("vC", "Song C"))
        ]
        bot.queue = list(items)
        bot.play_task = asyncio.ensure_future(bot.playback_loop())
        try:
            await player.wait_started(0)
            await asyncio.gather(
                bot.handle(_serve_msg("!skip", "s1")),
                bot.handle(_serve_msg("!skip", "s2")),
            )
            assert player.stop_calls == 2, (
                f"expected both skips to reach the player: {_skip_state(bot, player)}"
            )
            player.blocks[0].set()
            try:
                await asyncio.wait_for(announce_entered.wait(), timeout=10)
            except TimeoutError:
                raise AssertionError(
                    "Song B's announce never reached the say gate: "
                    f"{_skip_state(bot, player)}"
                ) from None
            # The announce is still in flight: the advance already
            # happened (B is current) but B cannot have started.
            assert bot.current is items[1], (
                f"expected Song B current while its announce is held: "
                f"{_skip_state(bot, player)}"
            )
            assert len(player.blocks) == 1, (
                f"expected Song B not started while its announce is held: "
                f"{_skip_state(bot, player)}"
            )
            announce_release.set()
            await player.wait_started(1)
            assert bot.current is items[1], (
                f"expected Song B current after the announce lands: "
                f"{_skip_state(bot, player)}"
            )
            assert bot.queue == [items[2]], (
                f"expected only Song C left in the queue: {_skip_state(bot, player)}"
            )
            assert live_processes() == [], (
                f"expected no live processes: {_skip_state(bot, player)}"
            )
        finally:
            announce_release.set()
            await _cancel_playback(bot)

    asyncio.run(scenario())


def test_skip_on_empty_queue_is_a_no_op():
    async def scenario():
        bot = make_serve_bot()
        bot.schedule_idle_leave = lambda: None
        # Nothing playing, nothing queued.
        await bot.handle(_serve_msg("!skip", "s1"))
        assert bot.queue == []
        assert bot.current is None
        # Queued but not started: skip must not eat the queue.
        item = bot.make_item(serve_track("v1"), MSG)
        bot.queue = [item]
        await bot.handle(_serve_msg("!skip", "s2"))
        assert bot.queue == [item]
        assert bot.current is None
        texts = [text for _cid, text in bot.watcher.sent]
        assert texts == ["Nothing is playing."] * 2

    asyncio.run(scenario())


def test_play_then_stop_immediately_leaves_nothing_playing():
    async def scenario():
        bot = make_serve_bot()
        bot.schedule_idle_leave = lambda: None
        bot.api.presence[(CA, VA)] = [USER_A]
        created, orig_player = install_players([BlockingPlayer])
        orig_open = bot_module.open_stream
        orig_resolve = bot_module.lavalink_resolve
        gate = threading.Event()

        def slow_resolve(query):
            gate.wait(timeout=10)
            return "track", [serve_track("v1", "First Song")]

        bot_module.open_stream = lambda player, url, seek=0: (url, seek)
        bot_module.lavalink_resolve = slow_resolve
        try:
            play_task = asyncio.ensure_future(
                bot.handle(_serve_msg("!play https://www.youtube.com/watch?v=v1", "p1"))
            )
            await _pump(10)
            # The play is still resolving when the stop is issued.
            stop_task = asyncio.ensure_future(bot.handle(_serve_msg("!stop", "p2")))
            await _pump(10)
            gate.set()
            await asyncio.gather(play_task, stop_task)
            await wait_until(
                lambda: bot.play_task is None,
                state=lambda: f"play_task={bot.play_task!r} current={bot.current!r}",
            )
            # Whichever way the two commands interleaved, the stop
            # is the last word: nothing is playing, nobody is left
            # sitting in voice with a resurrected track.
            assert bot.current is None
            assert bot.queue == []
            assert bot.play_task is None
            assert bot._conn is None
            assert live_processes() == []
        finally:
            gate.set()
            bot_module.open_stream = orig_open
            bot_module.lavalink_resolve = orig_resolve
            bot_module.Player = orig_player
            await _cancel_playback(bot)

    asyncio.run(scenario())


def test_play_during_active_search_pick_keeps_both():
    async def scenario():
        bot = make_serve_bot()
        bot.schedule_idle_leave = lambda: None
        bot.api.presence[(CA, VA)] = [USER_A]
        created, orig_player = install_players([BlockingPlayer])
        orig_open = bot_module.open_stream
        orig_search = bot_module.lavalink_search
        orig_resolve = bot_module.lavalink_resolve
        results = [serve_track(f"s{i}", f"Search {i}") for i in range(3)]
        bot_module.open_stream = lambda player, url, seek=0: (url, seek)
        bot_module.lavalink_search = lambda query, limit=5: results
        bot_module.lavalink_resolve = lambda query: (
            "track",
            [serve_track("vd", "Direct Song")],
        )
        try:
            # A search offers a pick; before the user answers, they
            # play a direct URL; then they answer the pick.
            await bot.handle(_serve_msg("!play some terms", "q1"))
            assert (USER_A, TA) in bot.picks
            await bot.handle(
                _serve_msg("!play https://www.youtube.com/watch?v=vd", "q2")
            )
            await wait_until(
                lambda: bot.current is not None,
                state=lambda: f"current={bot.current!r} picks={list(bot.picks)!r}",
            )
            await bot.handle(_serve_msg("1", "q3"))
            assert (USER_A, TA) not in bot.picks
            # The direct track is playing; the picked track queued
            # behind it, in issue order. Nothing was lost or
            # double-queued.
            assert bot.current["title"] == "Direct Song"
            assert [item["title"] for item in bot.queue] == ["Search 0"]
            assert live_processes() == []
        finally:
            bot_module.open_stream = orig_open
            bot_module.lavalink_search = orig_search
            bot_module.lavalink_resolve = orig_resolve
            bot_module.Player = orig_player
            await _cancel_playback(bot)

    asyncio.run(scenario())
