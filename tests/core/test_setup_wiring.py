"""Phase 7 held slice: SetupError wiring at the Bot call sites.

RB-E002 (bad token) and RB-E003 (Root unreachable) are raised
by Bot.start's first live API call, RB-E012 (nothing to listen
to) by start's discovery check, and RB-E006 (voice extra
missing) by the lazy player import in _voice_create_player.
Each is the error table's SetupError carrying its stable ID.
"""

import asyncio
import sys

import pytest

from rootbot.config import BotConfig
from rootbot.core.bot import Bot
from rootbot.diagnostics import SetupError
from rootbot.errors import AuthError, NetworkError
from rootbot.testing import FakeRootApi

CA = "11111111-1111-1111-1111-111111111111"
TA = "22222222-2222-2222-2222-222222222222"


class _AuthFailApi(FakeRootApi):
    def self_id(self):
        raise AuthError("GetSelf failed: HTTP 401")


class _NetworkFailApi(FakeRootApi):
    def self_id(self):
        raise NetworkError("connection refused", service="root", method="GetSelf")


def test_start_bad_token_is_rb_e002():
    bot = Bot(api=_AuthFailApi(), config=BotConfig(community_id=CA, container_id=TA))
    with pytest.raises(SetupError) as excinfo:
        asyncio.run(bot.start())
    assert "RB-E002" in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, AuthError)


def test_start_root_unreachable_is_rb_e003():
    bot = Bot(api=_NetworkFailApi(), config=BotConfig(community_id=CA, container_id=TA))
    with pytest.raises(SetupError) as excinfo:
        asyncio.run(bot.start())
    assert "RB-E003" in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, NetworkError)


def test_start_with_nothing_to_listen_to_is_rb_e012():
    bot = Bot(api=FakeRootApi(communities=[]), config=BotConfig())
    with pytest.raises(SetupError) as excinfo:
        asyncio.run(bot.start())
    assert "RB-E012" in str(excinfo.value)


def test_voice_player_import_failure_is_rb_e006(monkeypatch):
    class _Api(FakeRootApi):
        def session_create(self, community_id, channel_id):
            return ("livekit", "ws://example.invalid", "jwt")

    bot = Bot(api=_Api(), config=BotConfig(community_id=CA, container_id=TA))
    # None in sys.modules makes the lazy import raise ImportError
    # whether or not livekit is installed on this machine.
    monkeypatch.setitem(sys.modules, "rootbot.voice.player", None)
    with pytest.raises(SetupError) as excinfo:
        asyncio.run(bot._voice_create_player(CA, TA))
    assert "RB-E006" in str(excinfo.value)
