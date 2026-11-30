"""Pre-release item 3 tests: the ctx.pin family (Std section 4).

The PluginContext surface that removes the music plugin's two
documented exceptions: ctx.pin and ctx.adopt_recent_messages
(the dashboard's _DashboardIO exception), ctx.self_id and
ctx.channels and ctx.voice.find_member (the _BotDirectory
discovery exception). Ownership is the contract throughout: a
plugin edits and pins only messages it owns — sent this session
or adopted from its own earlier messages.

Everything runs on fakes; no network, no live Root, no LiveKit.
"""

import asyncio
import logging
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
sys.modules.setdefault("livekit", types.ModuleType("livekit"))
sys.modules.setdefault("livekit.rtc", types.ModuleType("livekit.rtc"))

from rootbot.community_settings import CommunitySettings
from rootbot.config import BotConfig
from rootbot.core.bot import Bot
from rootbot.core.models import Channel
from rootbot.core.plugins import MAX_VOICE_CHANNEL_SCAN
from rootbot.testing import (
    FakeClock,
    FakeRootApi,
    fake_channel,
    fake_message,
    fake_voice_member,
)

CA = "aaaaaaaa-1111-4111-8111-111111111111"
VA = "aaaaaaaa-3333-4333-8333-333333333333"
VB = "aaaaaaaa-4444-4444-8444-444444444444"
TA = "aaaaaaaa-5555-4555-8555-555555555555"
USER = "cccccccc-7777-4777-8777-777777777777"
BOTID = "dddddddd-8888-4888-8888-888888888888"
UNKNOWN = "ffffffff-0000-4000-8000-000000000000"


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
    """A chat watcher over a scripted store, newest first."""

    def __init__(self, store=()):
        self.store = list(store)
        self.sent = []
        self.edited = []
        self.pinned = []
        self.pin_error = None
        self.pin_result = True
        self._n = 0

    def fetch(self, container_id, limit=20):
        return list(self.store)[:limit]

    def send(self, container_id, text):
        self._n += 1
        mid = f"m-{self._n}"
        self.sent.append((container_id, text))
        return mid

    def edit(self, container_id, message_id, text):
        self.edited.append((container_id, message_id, text))
        return message_id

    def pin(self, container_id, message_id):
        if self.pin_error is not None:
            raise self.pin_error
        if self.pin_result:
            self.pinned.append((container_id, message_id))
        return self.pin_result


def _bot(watcher=None, *, self_id=BOTID, api=None):
    bot = Bot(
        api=api or FakeRootApi(self_id=BOTID, communities=[]),
        config=BotConfig(community_id=CA, container_id=TA),
        clock=FakeClock(),
    )
    bot.communities = {
        CA: {"name": "Alpha", "channels": [{"id": TA, "name": "general", "type": 1}]}
    }
    bot.watcher = watcher if watcher is not None else _Watcher()
    bot.self_id = self_id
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


# --- ctx.pin -----------------------------------------------------------------


def test_pin_own_message():
    async def scenario():
        watcher = _Watcher()
        bot = _bot(watcher)
        plugin = await _loaded(bot)
        mid = await plugin.ctx.send(TA, "dashboard")
        assert await plugin.ctx.pin(TA, mid) is True
        assert watcher.pinned == [(TA, mid)]

    asyncio.run(scenario())


def test_pin_foreign_and_other_plugin_ids_refused():
    async def scenario():
        watcher = _Watcher()
        bot = _bot(watcher)
        first = await _loaded(bot, "first")
        second = await _loaded(bot, "second")
        mid = await first.ctx.send(TA, "mine")
        # An id nobody sent.
        assert await first.ctx.pin(TA, "m-999") is False
        # Another plugin's id.
        assert await second.ctx.pin(TA, mid) is False
        assert watcher.pinned == []

    asyncio.run(scenario())


def test_pin_refused_when_disabled_in_community():
    async def scenario():
        watcher = _Watcher()
        bot = _bot(watcher)
        plugin = await _loaded(bot)
        mid = await plugin.ctx.send(TA, "mine")
        bot.set_settings(CA, CommunitySettings(disabled_plugins=frozenset({"voicey"})))
        assert await plugin.ctx.pin(TA, mid) is False
        assert watcher.pinned == []

    asyncio.run(scenario())


def test_pin_adapter_failure_returns_false():
    async def scenario():
        watcher = _Watcher()
        bot = _bot(watcher)
        plugin = await _loaded(bot)
        mid = await plugin.ctx.send(TA, "mine")
        watcher.pin_error = RuntimeError("api down")
        assert await plugin.ctx.pin(TA, mid) is False
        watcher.pin_error = None
        watcher.pin_result = False
        assert await plugin.ctx.pin(TA, mid) is False
        assert watcher.pinned == []

    asyncio.run(scenario())


# --- ctx.adopt_recent_messages -------------------------------------------------


def test_adopt_after_restart_makes_own_messages_editable_and_pinnable():
    async def scenario():
        # History from an earlier process: the bot's own dashboard
        # message and a foreign message, newest first. The freshly
        # loaded plugin has sent nothing this session.
        watcher = _Watcher(store=[_own("old-2"), _foreign("old-1"), _own("old-0")])
        bot = _bot(watcher)
        plugin = await _loaded(bot)
        # Before adoption, the earlier message is not editable:
        # the in-memory record cannot see across the restart.
        assert await plugin.ctx.edit(TA, "old-2", "x") is False
        adopted = await plugin.ctx.adopt_recent_messages(TA, 50)
        # Only the bot's own messages, in fetch order.
        assert [m.id for m in adopted] == ["old-2", "old-0"]
        # Adopted ids are editable and pinnable, exactly as if the
        # plugin had sent them this session.
        assert await plugin.ctx.edit(TA, "old-2", "fresh") is True
        assert watcher.edited == [(TA, "old-2", "fresh")]
        assert await plugin.ctx.pin(TA, "old-0") is True
        assert watcher.pinned == [(TA, "old-0")]
        # The foreign message was never adopted.
        assert await plugin.ctx.edit(TA, "old-1", "x") is False
        assert await plugin.ctx.pin(TA, "old-1") is False

    asyncio.run(scenario())


def test_adopt_respects_limit():
    async def scenario():
        store = [_own(f"old-{i}") for i in range(5)]
        bot = _bot(_Watcher(store=store))
        plugin = await _loaded(bot)
        adopted = await plugin.ctx.adopt_recent_messages(TA, limit=2)
        assert [m.id for m in adopted] == ["old-0", "old-1"]

    asyncio.run(scenario())


def test_adopt_without_watcher_returns_empty():
    async def scenario():
        bot = _bot()
        bot.watcher = None
        plugin = await _loaded(bot)
        assert await plugin.ctx.adopt_recent_messages(TA) == []

    asyncio.run(scenario())


def test_adopt_fetch_failure_propagates():
    async def scenario():
        class _Down(_Watcher):
            def fetch(self, container_id, limit=20):
                raise RuntimeError("api down")

        bot = _bot(_Down())
        plugin = await _loaded(bot)
        with pytest.raises(RuntimeError, match="api down"):
            await plugin.ctx.adopt_recent_messages(TA)

    asyncio.run(scenario())


# --- ctx.self_id (timing contract) ---------------------------------------------


def test_self_id_before_session_raises():
    async def scenario():
        bot = _bot(self_id=None)
        plugin = await _loaded(bot)
        with pytest.raises(RuntimeError, match="session is not established"):
            _ = plugin.ctx.self_id
        # Adoption cannot recognise own messages without it either.
        with pytest.raises(RuntimeError, match="session is not established"):
            await plugin.ctx.adopt_recent_messages(TA)

    asyncio.run(scenario())


def test_self_id_after_session_established():
    async def scenario():
        bot = _bot(self_id=None)
        plugin = await _loaded(bot)
        bot.self_id = BOTID
        assert plugin.ctx.self_id == BOTID

    asyncio.run(scenario())


# --- ctx.channels ----------------------------------------------------------------


def test_channels_returns_read_only_snapshot():
    async def scenario():
        bot = _bot()
        bot.communities = {
            CA: {
                "name": "Alpha",
                "channels": [
                    fake_channel(TA, "general", 1, CA),
                    {"id": VA, "name": "voice", "type": 4},
                ],
            }
        }
        plugin = await _loaded(bot)
        channels = plugin.ctx.channels(CA)
        assert isinstance(channels, tuple)
        assert [c.id for c in channels] == [TA, VA]
        assert all(isinstance(c, Channel) for c in channels)
        assert channels[1].type == 4

    asyncio.run(scenario())


def test_channels_unknown_community_returns_empty():
    async def scenario():
        bot = _bot()
        plugin = await _loaded(bot)
        assert plugin.ctx.channels(UNKNOWN) == ()

    asyncio.run(scenario())


# --- ctx.voice.find_member -------------------------------------------------------


def _voice_bot(api=None, channels=None):
    bot = _bot(api=api)
    bot.communities = {
        CA: {
            "name": "Alpha",
            "channels": channels
            or [
                fake_channel(TA, "general", 1, CA),
                fake_channel(VA, "voice-a", 4, CA),
                fake_channel(VB, "voice-b", 4, CA),
            ],
        }
    }
    return bot


def test_find_member_hit_and_miss():
    async def scenario():
        api = FakeRootApi(
            self_id=BOTID,
            communities=[],
            presence={(CA, VB): [fake_voice_member(USER, VB, CA)]},
        )
        bot = _voice_bot(api=api)
        plugin = await _loaded(bot)
        found = await plugin.ctx.voice.find_member(CA, USER)
        assert found is not None
        assert found.channel_id == VB
        assert found.user_id == USER
        assert await plugin.ctx.voice.find_member(CA, "nobody") is None
        assert await plugin.ctx.voice.find_member(UNKNOWN, USER) is None

    asyncio.run(scenario())


def test_find_member_skips_broken_channel():
    async def scenario():
        class _BrokenApi(FakeRootApi):
            def webrtc_presence(self, community_id, container_id):
                if container_id == VA:
                    raise RuntimeError("presence down")
                return super().webrtc_presence(community_id, container_id)

        api = _BrokenApi(
            self_id=BOTID,
            communities=[],
            presence={(CA, VB): [fake_voice_member(USER, VB, CA)]},
        )
        bot = _voice_bot(api=api)
        plugin = await _loaded(bot)
        found = await plugin.ctx.voice.find_member(CA, USER)
        assert found is not None
        assert found.channel_id == VB

    asyncio.run(scenario())


def test_find_member_scan_is_bounded(caplog):
    async def scenario():
        total = MAX_VOICE_CHANNEL_SCAN + 6
        ids = [f"vc-{i:03d}" for i in range(total)]
        channels = [fake_channel(cid, f"voice-{i}", 4, CA) for i, cid in enumerate(ids)]
        presence = {ids[-1]: [fake_voice_member(USER, ids[-1], CA)]}
        api = FakeRootApi(
            self_id=BOTID,
            communities=[],
            presence={(CA, cid): members for cid, members in presence.items()},
        )
        bot = _voice_bot(api=api, channels=channels)
        plugin = await _loaded(bot)
        # The user sits past the cap: not covered, and a warning
        # says the scan was truncated.
        with caplog.at_level(logging.WARNING, logger="rootbot.plugins"):
            assert await plugin.ctx.voice.find_member(CA, USER) is None
        assert any("find_member" in r.message for r in caplog.records)
        # A user inside the scanned prefix is still found.
        api.set_presence(CA, ids[0], [fake_voice_member(USER, ids[0], CA)])
        found = await plugin.ctx.voice.find_member(CA, USER)
        assert found is not None
        assert found.channel_id == ids[0]

    asyncio.run(scenario())
