"""Phase 7 held slice: SetupError wiring at the plugin sites.

RB-E010 (api_version mismatch) and RB-E011 (requires_framework
mismatch) are PluginVersionError AND SetupError (dual
inheritance: the load contract's type is unchanged, the
operator now also gets the stable ID and the table message).
RB-E013 (voice join refused) is VoiceJoinError AND SetupError
on the same precedent.
"""

import asyncio

import pytest

from rootbot.community_settings import CommunitySettings
from rootbot.config import BotConfig
from rootbot.core.bot import Bot
from rootbot.core.plugins import PLUGIN_API_VERSION, check_framework_specifier
from rootbot.diagnostics import SetupError
from rootbot.errors import PluginVersionError, VoiceJoinError
from rootbot.testing import FakeRootApi, fake_channel, fake_community

CA = "11111111-1111-1111-1111-111111111111"
TA = "22222222-2222-2222-2222-222222222222"
SPEC = ">=0.2,<0.3"


class _Plugin:
    name = "wired"
    version = "1.0.0"
    api_version = PLUGIN_API_VERSION
    requires_framework = SPEC
    dependencies = ()

    async def setup(self, ctx):
        pass

    async def teardown(self, ctx):
        pass


def _bot():
    api = FakeRootApi(
        self_id="bot-user",
        communities=[fake_community(CA, "Alpha")],
        channels={CA: [fake_channel(TA, "general", 1, CA)]},
    )
    return Bot(api=api, config=BotConfig(community_id=CA, container_id=TA))


def test_api_version_mismatch_is_rb_e010_and_plugin_version_error():
    class Future(_Plugin):
        api_version = 99

    async def scenario():
        bot = _bot()
        with pytest.raises(PluginVersionError) as excinfo:
            await bot.load_plugin(Future())
        assert isinstance(excinfo.value, SetupError)
        text = str(excinfo.value)
        assert "RB-E010" in text
        assert "99" in text
        assert str(PLUGIN_API_VERSION) in text

    asyncio.run(scenario())


def test_requires_framework_mismatch_is_rb_e011():
    with pytest.raises(PluginVersionError) as excinfo:
        check_framework_specifier("toonew", ">=9.9", "0.2.0")
    assert isinstance(excinfo.value, SetupError)
    assert "RB-E011" in str(excinfo.value)
    assert "toonew" in str(excinfo.value)


def test_voice_join_refused_for_disabled_plugin_is_rb_e013():
    async def scenario():
        bot = _bot()
        plugin = _Plugin()
        await bot.load_plugin(plugin)
        bot.set_settings(CA, CommunitySettings(disabled_plugins=frozenset({"wired"})))
        ctx = bot._plugins["wired"].context
        with pytest.raises(VoiceJoinError) as excinfo:
            await ctx.voice.join(CA, TA)
        assert isinstance(excinfo.value, SetupError)
        assert "RB-E013" in str(excinfo.value)

    asyncio.run(scenario())
