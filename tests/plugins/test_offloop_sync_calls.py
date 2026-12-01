"""Off-loop wrapper regressions for plugin and send paths.

The stall evidence convicted every synchronous Root API call the
plugin context and the send loop made on the event loop (watcher
edit/fetch/pin, queued sends, voice presence reads): each is a
~150 ms HTTPS round trip. They now route through Bot._run_sync.
These tests pin two properties per path: behaviour is unchanged,
and the blocking call itself executes in a worker thread.
"""

import asyncio
import os
import sys
import threading
import time
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
sys.modules.setdefault("livekit", types.ModuleType("livekit"))
sys.modules.setdefault("livekit.rtc", types.ModuleType("livekit.rtc"))

from rootbot.config import BotConfig
from rootbot.core.bot import Bot
from rootbot.testing import (
    FakeClock,
    FakeRootApi,
    fake_channel,
    fake_message,
    fake_voice_member,
)

CA = "aaaaaaaa-1111-4111-8111-111111111111"
VA = "aaaaaaaa-3333-4333-8333-333333333333"
TA = "aaaaaaaa-5555-4555-8555-555555555555"
USER = "cccccccc-7777-4777-8777-777777777777"
BOTID = "dddddddd-8888-4888-8888-888888888888"


async def _wait_for(predicate, budget=10.0):
    deadline = time.monotonic() + budget
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError(f"condition not met within {budget:.0f}s")
        await asyncio.sleep(0.002)


class _Plugin:
    def __init__(self, name="voicey"):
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


class _Watcher:
    """A scripted chat watcher that records the thread each of its
    blocking methods ran on."""

    def __init__(self, store=()):
        self.store = list(store)
        self.sent = []
        self.edited = []
        self.pinned = []
        self.threads: list[tuple[str, int]] = []
        self.pin_error = None
        self.pin_result = True
        self._n = 0

    def fetch(self, container_id, limit=20):
        self.threads.append(("fetch", threading.get_ident()))
        return list(self.store)[:limit]

    def send(self, container_id, text):
        self.threads.append(("send", threading.get_ident()))
        self._n += 1
        mid = f"m-{self._n}"
        self.sent.append((container_id, text))
        return mid

    def edit(self, container_id, message_id, text):
        self.threads.append(("edit", threading.get_ident()))
        self.edited.append((container_id, message_id, text))
        return message_id

    def pin(self, container_id, message_id):
        self.threads.append(("pin", threading.get_ident()))
        if self.pin_error is not None:
            raise self.pin_error
        if self.pin_result:
            self.pinned.append((container_id, message_id))
        return self.pin_result


def _bot(watcher=None, *, api=None):
    bot = Bot(
        api=api or FakeRootApi(self_id=BOTID, communities=[]),
        config=BotConfig(community_id=CA, container_id=TA),
        clock=FakeClock(),
    )
    bot.communities = {
        CA: {"name": "Alpha", "channels": [{"id": TA, "name": "general", "type": 1}]}
    }
    bot.watcher = watcher if watcher is not None else _Watcher()
    bot.self_id = BOTID
    return bot


async def _loaded(bot, name="voicey"):
    plugin = _Plugin(name)
    await bot.load_plugin(plugin)
    plugin.ctx._edit_coalesce_seconds = 0.01
    return plugin


def _own(mid, content="dashboard"):
    return fake_message(mid, BOTID, content, TA, CA)


def _foreign(mid, content="hello"):
    return fake_message(mid, USER, content, TA, CA)


def test_edit_flush_runs_off_loop_and_resolves():
    async def scenario():
        loop_ident = threading.get_ident()
        watcher = _Watcher()
        bot = _bot(watcher)
        plugin = await _loaded(bot)
        mid = await plugin.ctx.send(TA, "dashboard")
        assert await plugin.ctx.edit(TA, mid, "fresh") is True
        assert watcher.edited == [(TA, mid, "fresh")]
        assert ("edit", loop_ident) not in watcher.threads
        assert any(name == "edit" for name, _ in watcher.threads)

    asyncio.run(scenario())


def test_adopt_fetch_runs_off_loop_and_adopts():
    async def scenario():
        loop_ident = threading.get_ident()
        watcher = _Watcher(store=[_own("old-1"), _foreign("old-2")])
        bot = _bot(watcher)
        plugin = await _loaded(bot)
        adopted = await plugin.ctx.adopt_recent_messages(TA, 50)
        assert [m.id for m in adopted] == ["old-1"]
        assert ("fetch", loop_ident) not in watcher.threads
        # Adoption bookkeeping still lands: the adopted id is
        # editable/pinnable by this plugin.
        assert await plugin.ctx.pin(TA, "old-1") is True
        assert watcher.pinned == [(TA, "old-1")]

    asyncio.run(scenario())


def test_pin_runs_off_loop():
    async def scenario():
        loop_ident = threading.get_ident()
        watcher = _Watcher()
        bot = _bot(watcher)
        plugin = await _loaded(bot)
        mid = await plugin.ctx.send(TA, "dashboard")
        assert await plugin.ctx.pin(TA, mid) is True
        assert watcher.pinned == [(TA, mid)]
        assert ("pin", loop_ident) not in watcher.threads
        # Failure behaviour is unchanged: adapter errors return False.
        watcher.pin_error = RuntimeError("api down")
        assert await plugin.ctx.pin(TA, mid) is False

    asyncio.run(scenario())


def test_send_loop_sends_in_order_off_loop():
    async def scenario():
        loop_ident = threading.get_ident()
        watcher = _Watcher()
        bot = _bot(watcher)
        bot._send_queue = asyncio.Queue()
        await bot._send_queue.put((TA, "one"))
        await bot._send_queue.put((TA, "two"))
        task = asyncio.ensure_future(bot._send_loop())
        try:
            await _wait_for(lambda: len(watcher.sent) == 2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert watcher.sent == [(TA, "one"), (TA, "two")]
        send_threads = [t for name, t in watcher.threads if name == "send"]
        assert send_threads
        assert all(t != loop_ident for t in send_threads)

    asyncio.run(scenario())


class _PresenceApi(FakeRootApi):
    """FakeRootApi whose presence reads record their thread."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.presence_threads: list[int] = []

    def webrtc_presence(self, community_id, container_id):
        self.presence_threads.append(threading.get_ident())
        return super().webrtc_presence(community_id, container_id)


def test_members_and_find_member_read_presence_off_loop():
    async def scenario():
        loop_ident = threading.get_ident()
        api = _PresenceApi(
            self_id=BOTID,
            communities=[],
            presence={(CA, VA): [fake_voice_member(USER, VA, CA)]},
        )
        bot = _bot(api=api)
        bot.communities = {
            CA: {
                "name": "Alpha",
                "channels": [
                    fake_channel(TA, "general", 1, CA),
                    fake_channel(VA, "Room-1", 4, CA),
                ],
            }
        }
        plugin = await _loaded(bot)
        members = await plugin.ctx.voice.members(CA, VA)
        assert [m.user_id for m in members] == [USER]
        found = await plugin.ctx.voice.find_member(CA, USER)
        assert found is not None
        assert found.channel_id == VA
        assert api.presence_threads, "presence was never read"
        assert all(t != loop_ident for t in api.presence_threads)

    asyncio.run(scenario())
