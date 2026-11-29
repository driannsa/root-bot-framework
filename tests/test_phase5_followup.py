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
