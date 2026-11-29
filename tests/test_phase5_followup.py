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
import shutil
import sys
import types

import pytest

sys.modules.setdefault("livekit", types.ModuleType("livekit"))
sys.modules.setdefault("livekit.rtc", types.ModuleType("livekit.rtc"))

from rootbot.bot import Bot
from rootbot.config import BotConfig
from rootbot.errors import ConfigError
from rootbot.testing import (
    FakeClock,
    FakeRootApi,
    fake_channel,
    fake_community,
    fake_message,
)
from rootbot.voiceio import require_ffmpeg

CA = "aaaaaaaa-1111-4111-8111-111111111111"
TA = "aaaaaaaa-5555-4555-8555-555555555555"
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
            await _pump()
            # Batch 1 dispatched: A's handler is parked in ask().
            assert done == []
            assert len(bot._waiters) == 1
            clock.advance(5)
            await _pump()
            # Batch 2: B's command ran to completion while A is
            # still waiting. On the pre-fix loop (dispatch awaited
            # inline) B could not run until A's ask resolved.
            assert done == [("b", USER_B)]
            assert len(bot._waiters) == 1
            clock.advance(5)
            await _pump()
            # Batch 3: A's answer resolves the waiter; A's handler
            # completes after B's, with the right payload.
            assert done == [("b", USER_B), ("a", "the answer")]
            assert bot._waiters == []
        finally:
            bot.running = False
            clock.advance(5)
            await asyncio.wait_for(loop_task, timeout=5)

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
        await _pump()
        assert len(bot._waiters) == 1
        # Stop the loop while the handler is still parked: the
        # in-flight dispatch is cancelled and its waiter removed,
        # so nothing outlives the loop.
        bot.running = False
        clock.advance(5)
        await asyncio.wait_for(loop_task, timeout=5)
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
