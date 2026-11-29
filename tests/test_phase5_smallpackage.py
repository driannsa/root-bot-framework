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
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.modules.setdefault("livekit", types.ModuleType("livekit"))
sys.modules.setdefault("livekit.rtc", types.ModuleType("livekit.rtc"))

from rootbot.bot import Bot
from rootbot.config import BotConfig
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
            await _pump(20)
            assert "pong" in _replies(bot)
            assert bot._waiters == []
        finally:
            bot.running = False
            clock.advance(5)
            await asyncio.wait_for(loop_task, timeout=5)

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
