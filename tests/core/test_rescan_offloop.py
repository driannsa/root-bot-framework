"""Rescan off-loop regressions.

Bot._rescan_loop used to run discover() synchronously on the event
loop: 1 + N sequential Root API round trips (~150 ms each in the
live stall evidence) froze every other task at rescan cadence.
The discovery fetch now runs in a worker thread via Bot._run_sync;
the snapshot is applied on the loop thread (entity-cache writes,
communities swap, watcher diff), and a fetch the loop no longer
wants — cancelled or stopped mid-flight — is discarded, never
applied late.
"""

import asyncio
import os
import sys
import threading
import time
import types

import pytest

sys.modules.setdefault("livekit", types.ModuleType("livekit"))
sys.modules.setdefault("livekit.rtc", types.ModuleType("livekit.rtc"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from rootbot.adapters.root.chat import ChatWatcher
from rootbot.config import BotConfig
from rootbot.core.bot import Bot
from rootbot.core.cache import EntityCache
from rootbot.testing import (
    FakeClock,
    FakeRootApi,
    fake_channel,
    fake_community,
    fake_voice_member,
)

CA = "aaaaaaaa-1111-4111-8111-111111111111"
TA = "aaaaaaaa-5555-4555-8555-555555555555"
VA = "aaaaaaaa-3333-4333-8333-333333333333"
USER = "cccccccc-7777-4777-8777-777777777777"
BOTID = "dddddddd-8888-4888-8888-888888888888"


async def _pump(times=6):
    for _ in range(times):
        await asyncio.sleep(0)


async def _wait_for(predicate, budget=10.0):
    """Wait until predicate() holds, in real time (worker threads
    finish on wall-clock time, not on the bot's FakeClock)."""
    deadline = time.monotonic() + budget
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError(f"condition not met within {budget:.0f}s")
        await asyncio.sleep(0.002)


def _fake_api(api_cls=FakeRootApi, **kwargs):
    return api_cls(
        self_id=BOTID,
        communities=[fake_community(CA, "Alpha")],
        channels={CA: [fake_channel(TA, "general", 1, CA)]},
        **kwargs,
    )


def _bot(api, clock=None, **cfg_kwargs):
    cfg = BotConfig(community_id=CA, container_id=VA, **cfg_kwargs)
    return Bot(api=api, config=cfg, clock=clock or FakeClock())


class _BlockingApi(FakeRootApi):
    """Discovery reads block the calling thread for ~0.3 s each, the
    way slow synchronous HTTPS round trips block whatever runs them."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fetch_threads: list[int] = []

    def list_communities(self):
        self.fetch_threads.append(threading.get_ident())
        time.sleep(0.3)
        return super().list_communities()

    def list_channels(self, community_id):
        self.fetch_threads.append(threading.get_ident())
        time.sleep(0.3)
        return super().list_channels(community_id)


class _RecordingApi(FakeRootApi):
    """Discovery reads that only record the thread they ran on."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fetch_threads: list[int] = []

    def list_communities(self):
        self.fetch_threads.append(threading.get_ident())
        return super().list_communities()

    def list_channels(self, community_id):
        self.fetch_threads.append(threading.get_ident())
        return super().list_channels(community_id)


class _PresenceRecordingApi(FakeRootApi):
    """Presence reads that record the thread they ran on."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.presence_threads: list[int] = []

    def webrtc_presence(self, community_id, container_id):
        self.presence_threads.append(threading.get_ident())
        return super().webrtc_presence(community_id, container_id)


class _RecordingCache(EntityCache):
    def __init__(self):
        super().__init__()
        self.put_threads: list[int] = []

    def put_community(self, community):
        self.put_threads.append(threading.get_ident())
        super().put_community(community)

    def put_channel(self, channel):
        self.put_threads.append(threading.get_ident())
        super().put_channel(channel)


def test_blocking_rescan_fetch_does_not_stall_the_event_loop():
    """Regression: a blocking discovery fetch must not freeze the
    loop. A synchronous ~0.6 s fetch on the loop thread would show
    up as a ticker gap of that size; off-loop it stays near the
    ticker's own 20 ms cadence (generous bound, as in the poll
    regression)."""

    async def scenario():
        clock = FakeClock()
        api = _fake_api(_BlockingApi)
        bot = _bot(api, clock, rescan_seconds=30)
        ticks: list[float] = []

        async def ticker():
            while True:
                ticks.append(time.monotonic())
                await asyncio.sleep(0.02)

        bot.running = True
        ticker_task = asyncio.ensure_future(ticker())
        loop_task = None
        try:
            await _pump(3)
            assert ticks
            loop_task = asyncio.ensure_future(bot._rescan_loop())
            # Park the rescan loop in its clock sleep, then advance
            # past the rescan interval to trigger one cycle.
            await _wait_for(lambda: len(clock._waiters) > 0)
            clock.advance(31)
            await _wait_for(lambda: CA in bot.communities)
            assert api.fetch_threads, "discovery fetch never ran"
        finally:
            bot.running = False
            if loop_task is not None:
                clock.advance(60)
                await asyncio.wait_for(loop_task, timeout=10)
            ticker_task.cancel()
            await asyncio.gather(ticker_task, return_exceptions=True)
        gaps = [later - earlier for earlier, later in zip(ticks, ticks[1:])]
        assert gaps, "ticker never ticked during the blocking rescan fetch"
        assert max(gaps) < 0.2, (
            f"event loop stalled during a blocking rescan fetch: "
            f"max ticker gap {max(gaps):.3f}s over {len(gaps)} gaps"
        )

    asyncio.run(scenario())


def test_rescan_apply_runs_on_loop_thread_and_matches_sync():
    """The fetch runs in a worker thread; every state application
    (cache writes, communities swap, watcher diff) runs on the loop
    thread, and the applied state is identical to the sync path's."""

    async def scenario():
        loop_ident = threading.get_ident()
        api = _fake_api(_RecordingApi)
        bot = _bot(api)
        bot.cache = _RecordingCache()
        bot.watcher = ChatWatcher(api, {}, BOTID)
        bot.running = True
        await bot._rescan_once()

        assert api.fetch_threads, "discovery fetch never ran"
        assert all(t != loop_ident for t in api.fetch_threads)
        assert bot.cache.put_threads, "no cache writes recorded"
        assert all(t == loop_ident for t in bot.cache.put_threads)
        # TA plus VA: the configured voice container is injected
        # into the home community by discovery and watched too.
        assert bot.watcher._containers_snapshot() == {TA: CA, VA: CA}

        # Sync baseline on identical fake data.
        api2 = _fake_api(_RecordingApi)
        bot2 = _bot(api2)
        bot2.watcher = ChatWatcher(api2, {}, BOTID)
        bot2.rescan()
        assert bot.communities == bot2.communities
        assert bot.cache.get_community(CA) == bot2.cache.get_community(CA)
        assert bot.cache.get_channel(TA) == bot2.cache.get_channel(TA)
        assert bot.watcher._containers_snapshot() == (
            bot2.watcher._containers_snapshot()
        )

    asyncio.run(scenario())


class _GatedApi(FakeRootApi):
    """list_communities blocks until the test releases it."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fetch_started = threading.Event()
        self.release = threading.Event()

    def list_communities(self):
        self.fetch_started.set()
        assert self.release.wait(timeout=10)
        return super().list_communities()


def _gated_bot():
    api = _fake_api(_GatedApi)
    bot = _bot(api)
    bot.watcher = ChatWatcher(api, {}, BOTID)
    bot.running = True
    return bot, api


def test_cancelled_rescan_fetch_applies_nothing():
    """Cancelling the rescan while its fetch is in flight discards
    the fetch: when the abandoned thread later finishes, no
    communities, cache entries or watched containers appear."""

    async def scenario():
        bot, api = _gated_bot()
        task = asyncio.ensure_future(bot._rescan_once())
        await _wait_for(lambda: api.fetch_started.is_set())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        api.release.set()
        await asyncio.sleep(0.3)
        assert bot.communities == {}
        assert len(bot.cache) == 0
        assert bot.watcher._containers_snapshot() == {}

    asyncio.run(scenario())


def test_fetch_channel_reads_off_loop_and_caches():
    """fetch_channel's list_channels is a synchronous round trip in
    an async method; it routes through the same wrapper, and the
    cache write stays on the loop thread."""

    async def scenario():
        loop_ident = threading.get_ident()
        api = _fake_api(_RecordingApi)
        bot = _bot(api)
        channel = await bot.fetch_channel(CA, TA)
        assert channel is not None
        assert channel.id == TA
        assert api.fetch_threads, "list_channels never ran"
        assert all(t != loop_ident for t in api.fetch_threads)
        assert bot.cache.get_channel(TA) == channel

    asyncio.run(scenario())


def test_poll_presence_once_reads_presence_off_loop():
    """The presence loop's webrtc_presence reads route through the
    same wrapper; the priming/state application stays on the loop."""

    async def scenario():
        loop_ident = threading.get_ident()
        api = _fake_api(
            _PresenceRecordingApi,
            presence={(CA, VA): [fake_voice_member(USER, VA, CA)]},
        )
        bot = _bot(api)
        bot.self_id = BOTID
        bot.communities = {
            CA: {"name": "Alpha", "channels": [fake_channel(VA, "Room-1", 4, CA)]}
        }
        events = await bot.poll_presence_once()
        assert events == []  # the first pass only primes
        assert (CA, VA, USER) in bot._presence
        assert api.presence_threads, "presence was never read"
        assert all(t != loop_ident for t in api.presence_threads)

    asyncio.run(scenario())


def test_stopped_rescan_fetch_applies_nothing():
    """A fetch that lands after the bot stopped is discarded by the
    running check, not applied."""

    async def scenario():
        bot, api = _gated_bot()
        task = asyncio.ensure_future(bot._rescan_once())
        await _wait_for(lambda: api.fetch_started.is_set())
        bot.running = False
        api.release.set()
        await asyncio.wait_for(task, timeout=10)
        assert bot.communities == {}
        assert len(bot.cache) == 0
        assert bot.watcher._containers_snapshot() == {}

    asyncio.run(scenario())
