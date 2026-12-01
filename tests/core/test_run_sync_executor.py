"""Dedicated-executor regression for Bot._run_sync.

_run_sync used to run on asyncio's shared default pool
(asyncio.to_thread). One Root API call can occupy its worker for
~100 s (a 30 s request timeout across 3 attempts, with the retry
backoff slept in the worker thread), so a run of hung calls could
starve the default pool's other tenants. _run_sync now runs on the
Bot's own ThreadPoolExecutor (max_workers=4, threads named
"rootbot-sync"); these tests pin the work to that pool by thread
name, deterministically, and pin the pool's shutdown as an
idempotent no-op once nothing was ever submitted.
"""

import asyncio
import os
import sys
import threading
import types

sys.modules.setdefault("livekit", types.ModuleType("livekit"))
sys.modules.setdefault("livekit.rtc", types.ModuleType("livekit.rtc"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from rootbot.config import BotConfig
from rootbot.core.bot import Bot
from rootbot.testing import FakeClock, FakeRootApi, fake_channel, fake_community

CA = "aaaaaaaa-1111-4111-8111-111111111111"
TA = "aaaaaaaa-5555-4555-8555-555555555555"
VA = "aaaaaaaa-3333-4333-8333-333333333333"
BOTID = "dddddddd-8888-4888-4888-888888888888"


def _bot():
    api = FakeRootApi(
        self_id=BOTID,
        communities=[fake_community(CA, "Alpha")],
        channels={CA: [fake_channel(TA, "general", 1, CA)]},
    )
    cfg = BotConfig(community_id=CA, container_id=VA)
    return Bot(api=api, config=cfg, clock=FakeClock())


def test_run_sync_executes_on_the_dedicated_pool():
    bot = _bot()

    async def scenario():
        assert bot._sync_executor is None
        name = await bot._run_sync(lambda: threading.current_thread().name)
        executor = bot._sync_executor
        assert executor is not None
        result = await bot._run_sync(lambda a, b=0: a + b, 40, b=2)
        return name, executor, result

    try:
        name, executor, result = asyncio.run(scenario())
    finally:
        bot._shutdown_sync_executor()
    # The work ran on a rootbot-sync worker: the dedicated pool,
    # never asyncio's default pool (whose threads are not named so).
    assert name.startswith("rootbot-sync")
    assert result == 42
    assert executor._max_workers == 4
    assert bot._sync_executor is None


def test_shutdown_sync_executor_is_idempotent_without_use():
    bot = _bot()
    bot._shutdown_sync_executor()
    bot._shutdown_sync_executor()
    assert bot._sync_executor is None
