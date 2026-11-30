"""Phase 6 tests: the plugin system, contract v2 (Std section 4).

Written for the owner's approved-with-changes contract: async-only
setup/teardown taking a narrow PluginContext, PLUGIN_API_VERSION
with a required api_version, PEP 440 requires_framework (packaging),
PluginState/PluginInfo.error, config-only module loading, dependent
refusal, the new typed errors, and load-time validation. Plus the
six amendment items: reload names resolve only against the
configured list, failed-reload semantics, the sys.modules prefix
purge, setup/teardown timeouts, collision errors, and per-community
disable covering commands, handlers, middleware and help.
"""

import asyncio
import os
import sys
import types

import pytest

sys.modules.setdefault("livekit", types.ModuleType("livekit"))
sys.modules.setdefault("livekit.rtc", types.ModuleType("livekit.rtc"))

from rootbot import PLUGIN_API_VERSION
from rootbot.community_settings import CommunitySettings
from rootbot.config import BotConfig
from rootbot.core.bot import Bot
from rootbot.core.plugins import PluginState
from rootbot.errors import (
    ConfigError,
    PluginConflictError,
    PluginDependencyError,
    PluginError,
    PluginNotLoadedError,
    PluginSetupError,
    PluginTimeoutError,
    PluginVersionError,
)
from rootbot.testing import (
    FakeRootApi,
    fake_channel,
    fake_community,
    fake_message,
)

CA = "aaaaaaaa-1111-4111-8111-111111111111"
CB = "bbbbbbbb-2222-4222-8222-222222222222"
TA = "aaaaaaaa-5555-4555-8555-555555555555"
TB = "bbbbbbbb-6666-4666-8666-666666666666"
VA = "aaaaaaaa-3333-4333-8333-333333333333"
USER = "cccccccc-7777-4777-8777-777777777777"
OWNER = "eeeeeeee-9999-4999-8999-999999999999"
BOTID = "dddddddd-8888-4888-8888-888888888888"
SPEC = ">=0.2,<0.3"


async def _pump(times=5):
    for _ in range(times):
        await asyncio.sleep(0)


class _StubWatcher:
    def __init__(self):
        self.sent = []

    def send(self, container_id, text):
        self.sent.append((container_id, text))
        return "sent-1"


def wired_bot(clock=None, **cfg_kwargs):
    api = FakeRootApi(
        self_id=BOTID,
        communities=[fake_community(CA, "Alpha"), fake_community(CB, "Beta")],
        channels={
            CA: [fake_channel(TA, "general", 1, CA)],
            CB: [fake_channel(TB, "general", 1, CB)],
        },
    )
    cfg = BotConfig(community_id=CA, container_id=TA, **cfg_kwargs)
    bot = Bot(api=api, config=cfg, clock=clock)
    bot.communities = {
        CA: {"name": "Alpha", "channels": api.list_channels(CA)},
        CB: {"name": "Beta", "channels": api.list_channels(CB)},
    }
    bot.watcher = _StubWatcher()
    return bot, api


def msg(content, user=USER, mid="m1", container=TA, community=CA):
    return fake_message(mid, user, content, container, community)


def replies(bot):
    return [text for _container, text in bot.watcher.sent]


class SimplePlugin:
    """A configurable contract-v2 plugin for tests.

    By default setup registers one command (``<name>cmd``) that
    replies ``"<name> ok"``, one on_message handler and one
    middleware, each recording its calls on the instance.
    """

    def __init__(
        self,
        name="simple",
        *,
        deps=(),
        spec=SPEC,
        api_version=PLUGIN_API_VERSION,
        register=True,
        setup_hook=None,
        teardown_hook=None,
    ):
        self.name = name
        self.version = "1.2.3"
        self.api_version = api_version
        self.requires_framework = spec
        self.dependencies = deps
        self._register = register
        self._setup_hook = setup_hook
        self._teardown_hook = teardown_hook
        self.ctx = None
        self.events_seen = []
        self.middleware_seen = []
        self.torn_down = False

    async def setup(self, ctx):
        self.ctx = ctx
        if self._setup_hook is not None:
            await self._setup_hook(self, ctx)
        if not self._register:
            return
        plugin = self

        @ctx.command(f"{self.name}cmd")
        async def _cmd(c):
            await c.reply(f"{plugin.name} ok")

        @ctx.event
        async def on_message(message):
            plugin.events_seen.append(message.id)

        async def _middleware(c, nxt):
            plugin.middleware_seen.append(c.command)
            return await nxt()

        ctx.use(_middleware)

    async def teardown(self, ctx):
        self.torn_down = True
        if self._teardown_hook is not None:
            await self._teardown_hook(self, ctx)


# --- Contract validation (changes 2, 3, 8) ----------------------------


def test_plugin_api_version_constant():
    assert PLUGIN_API_VERSION == 1


def test_missing_api_version_rejected():
    class NoApi:
        name = "noapi"
        version = "1.0.0"
        requires_framework = SPEC
        dependencies = ()

        async def setup(self, ctx):
            pass

        async def teardown(self, ctx):
            pass

    async def scenario():
        bot, _api = wired_bot()
        with pytest.raises(PluginSetupError) as excinfo:
            await bot.load_plugin(NoApi())
        assert "api_version" in str(excinfo.value)
        info = bot.plugin_info("noapi")
        assert info is not None
        assert info.state is PluginState.FAILED
        assert info.error is not None
        assert "api_version" in info.error

    asyncio.run(scenario())


def test_api_version_mismatch_names_both_numbers():
    async def scenario():
        bot, _api = wired_bot()
        with pytest.raises(PluginVersionError) as excinfo:
            await bot.load_plugin(SimplePlugin("future", api_version=99))
        text = str(excinfo.value)
        assert "99" in text
        assert str(PLUGIN_API_VERSION) in text

    asyncio.run(scenario())


def test_missing_requires_framework_rejected():
    class NoSpec:
        name = "nospec"
        version = "1.0.0"
        api_version = PLUGIN_API_VERSION
        dependencies = ()

        async def setup(self, ctx):
            pass

        async def teardown(self, ctx):
            pass

    async def scenario():
        bot, _api = wired_bot()
        with pytest.raises(PluginSetupError):
            await bot.load_plugin(NoSpec())

    asyncio.run(scenario())


def test_empty_requires_framework_rejected():
    async def scenario():
        bot, _api = wired_bot()
        with pytest.raises(PluginVersionError):
            await bot.load_plugin(SimplePlugin("emptyspec", spec=""))

    asyncio.run(scenario())


def test_malformed_specifier_rejected():
    async def scenario():
        bot, _api = wired_bot()
        with pytest.raises(PluginVersionError):
            await bot.load_plugin(SimplePlugin("badspec", spec="banana"))

    asyncio.run(scenario())


def test_unsatisfied_specifier_rejected():
    async def scenario():
        bot, _api = wired_bot()
        with pytest.raises(PluginVersionError) as excinfo:
            await bot.load_plugin(SimplePlugin("toonew", spec=">=9.9"))
        assert "toonew" in str(excinfo.value)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "bad_name", ["Music", "my plugin", "../x", "", "a..b", "-lead", "UPPER", "a/b"]
)
def test_non_slug_names_rejected(bad_name):
    async def scenario():
        bot, _api = wired_bot()
        with pytest.raises(PluginSetupError):
            await bot.load_plugin(SimplePlugin(bad_name))

    asyncio.run(scenario())


def test_non_string_version_rejected():
    async def scenario():
        bot, _api = wired_bot()
        plugin = SimplePlugin("badversion")
        plugin.version = 123
        with pytest.raises(PluginSetupError):
            await bot.load_plugin(plugin)

    asyncio.run(scenario())


def test_malformed_dependencies_rejected():
    async def scenario():
        bot, _api = wired_bot()
        with pytest.raises(PluginSetupError):
            await bot.load_plugin(SimplePlugin("strdeps", deps="music"))
        with pytest.raises(PluginSetupError):
            await bot.load_plugin(SimplePlugin("intdeps", deps=(1, 2)))

    asyncio.run(scenario())


def test_sync_setup_rejected_as_setup_error():
    class SyncSetup:
        name = "syncsetup"
        version = "1.0.0"
        api_version = PLUGIN_API_VERSION
        requires_framework = SPEC
        dependencies = ()

        def setup(self, ctx):
            pass

        async def teardown(self, ctx):
            pass

    async def scenario():
        bot, _api = wired_bot()
        with pytest.raises(PluginSetupError) as excinfo:
            await bot.load_plugin(SyncSetup())
        assert "async" in str(excinfo.value)

    asyncio.run(scenario())


def test_missing_teardown_rejected():
    class NoTeardown:
        name = "noteardown"
        version = "1.0.0"
        api_version = PLUGIN_API_VERSION
        requires_framework = SPEC
        dependencies = ()

        async def setup(self, ctx):
            pass

    async def scenario():
        bot, _api = wired_bot()
        with pytest.raises(PluginSetupError):
            await bot.load_plugin(NoTeardown())

    asyncio.run(scenario())


def test_duplicate_name_rejected():
    async def scenario():
        bot, _api = wired_bot()
        await bot.load_plugin(SimplePlugin("dup"))
        with pytest.raises(PluginSetupError):
            await bot.load_plugin(SimplePlugin("dup"))
        assert bot.plugin_info("dup").state is PluginState.LOADED

    asyncio.run(scenario())


def test_config_plugin_timeouts_validated():
    with pytest.raises(ConfigError, match="plugin_setup_timeout"):
        BotConfig(plugin_setup_timeout=0).validate()
    with pytest.raises(ConfigError, match="plugin_teardown_timeout"):
        BotConfig(plugin_teardown_timeout=-1).validate()


# --- PluginContext surface (change 1) ---------------------------------


def test_context_is_a_narrow_facade():
    async def scenario():
        bot, _api = wired_bot()
        plugin = SimplePlugin("narrow")
        await bot.load_plugin(plugin)
        ctx = plugin.ctx
        assert ctx is not None
        assert ctx.name == "narrow"
        assert ctx.logger.name == "rootbot.plugin.narrow"
        assert ctx.clock is bot.clock
        for forbidden in (
            "bot",
            "api",
            "load_plugin",
            "unload_plugin",
            "reload_plugin",
            "stop",
            "run",
            "shutdown",
        ):
            assert not hasattr(ctx, forbidden), forbidden

    asyncio.run(scenario())


def test_context_send_and_settings():
    async def scenario():
        bot, _api = wired_bot()
        bot.set_settings(CA, CommunitySettings(prefix="?"))
        seen = {}

        async def hook(plugin, ctx):
            seen["prefix"] = ctx.settings(CA).prefix
            seen["send_result"] = await ctx.send(TB, "hello from plugin")

        await bot.load_plugin(SimplePlugin("sender", setup_hook=hook))
        assert seen["prefix"] == "?"
        assert (TB, "hello from plugin") in bot.watcher.sent
        assert seen["send_result"] == "sent-1"

    asyncio.run(scenario())


def test_storage_is_namespaced_and_dropped_on_unload():
    async def scenario():
        bot, _api = wired_bot()
        one = SimplePlugin("store-one")
        two = SimplePlugin("store-two")
        await bot.load_plugin(one)
        await bot.load_plugin(two)
        one.ctx.storage.set("mode", "one")
        two.ctx.storage.set("mode", "two")
        assert one.ctx.storage.get("mode") == "one"
        assert two.ctx.storage.get("mode") == "two"
        assert "mode" in one.ctx.storage
        assert one.ctx.storage.keys() == ["mode"]
        one.ctx.storage.delete("mode")
        assert one.ctx.storage.get("mode") is None
        await bot.unload_plugin("store-one")
        fresh = SimplePlugin("store-one")
        await bot.load_plugin(fresh)
        assert fresh.ctx.storage.get("mode") is None

    asyncio.run(scenario())


# --- Load / unload / isolation ----------------------------------------


def test_load_registers_and_unload_removes_everything():
    async def scenario():
        bot, _api = wired_bot()

        @bot.command("own")
        async def _own(c):
            await c.reply("own ok")

        plugin = SimplePlugin("full")
        await bot.load_plugin(plugin)
        info = bot.plugin_info("full")
        assert info.state is PluginState.LOADED
        assert info.state == "loaded"  # StrEnum compares as its value
        assert info.error is None
        assert await bot.dispatch(msg("!fullcmd", mid="a"))
        assert replies(bot) == ["full ok"]
        assert plugin.events_seen == ["a"]
        assert plugin.middleware_seen == ["fullcmd"]
        await bot.unload_plugin("full")
        assert plugin.torn_down
        assert bot.plugin_info("full") is None
        assert "fullcmd" not in bot.commands
        assert not await bot.dispatch(msg("!fullcmd", mid="b"))
        assert plugin.events_seen == ["a"]  # handler removed
        assert await bot.dispatch(msg("!own", mid="c"))  # bot's own stays

    asyncio.run(scenario())


def test_setup_failure_rolls_back_and_is_contained():
    async def scenario():
        bot, _api = wired_bot()

        async def bad_hook(plugin, ctx):
            @ctx.command("partial")
            async def _partial(c):
                await c.reply("never")

            raise RuntimeError("setup boom")

        bad = SimplePlugin("bad", setup_hook=bad_hook)
        with pytest.raises(PluginSetupError) as excinfo:
            await bot.load_plugin(bad)
        assert "setup boom" in str(excinfo.value)
        assert "partial" not in bot.commands
        info = bot.plugin_info("bad")
        assert info.state is PluginState.FAILED
        assert info.error is not None
        assert "setup boom" in info.error
        good = SimplePlugin("good")
        await bot.load_plugin(good)
        assert await bot.dispatch(msg("!goodcmd"))
        assert replies(bot) == ["good ok"]

    asyncio.run(scenario())


def test_teardown_error_does_not_block_unload():
    async def scenario():
        bot, _api = wired_bot()

        async def bad_teardown(plugin, ctx):
            raise RuntimeError("teardown boom")

        plugin = SimplePlugin("noisy", teardown_hook=bad_teardown)
        await bot.load_plugin(plugin)
        await bot.unload_plugin("noisy")  # logs, completes, no raise
        assert bot.plugin_info("noisy") is None
        assert "noisycmd" not in bot.commands

    asyncio.run(scenario())


def test_plugin_handler_exception_is_contained():
    async def scenario():
        bot, _api = wired_bot()

        async def hook(plugin, ctx):
            @ctx.command("explode")
            async def _explode(c):
                raise RuntimeError("handler boom")

        plugin = SimplePlugin("fragile", setup_hook=hook)
        await bot.load_plugin(plugin)
        assert await bot.dispatch(msg("!explode"))
        assert await bot.dispatch(msg("!fragilecmd"))
        assert replies(bot) == ["fragile ok"]

    asyncio.run(scenario())


def test_unload_cancels_plugin_waiters():
    async def scenario():
        bot, _api = wired_bot()

        async def hook(plugin, ctx):
            @ctx.command("waiter")
            async def _waiter(c):
                await c.bot.wait_for("on_message", timeout=3600)

        plugin = SimplePlugin("waiting", setup_hook=hook)
        await bot.load_plugin(plugin)
        dispatch_task = asyncio.ensure_future(bot.dispatch(msg("!waiter")))
        await _pump()
        assert not dispatch_task.done()
        await bot.unload_plugin("waiting")
        await _pump()
        assert dispatch_task.done()

    asyncio.run(scenario())


# --- Collisions (item C) -----------------------------------------------


def test_collision_between_plugins_names_command_and_both_plugins():
    async def scenario():
        bot, _api = wired_bot()

        async def hook_a(plugin, ctx):
            @ctx.command("shared")
            async def _a(c):
                await c.reply("a")

        async def hook_b(plugin, ctx):
            @ctx.command("earlybird")
            async def _early(c):
                await c.reply("early")

            @ctx.command("shared")
            async def _b(c):
                await c.reply("b")

        await bot.load_plugin(SimplePlugin("plug-a", setup_hook=hook_a))
        with pytest.raises(PluginConflictError) as excinfo:
            await bot.load_plugin(SimplePlugin("plug-b", setup_hook=hook_b))
        text = str(excinfo.value)
        assert "shared" in text
        assert "plug-a" in text
        assert "plug-b" in text
        # The losing plugin is not half-registered.
        assert "earlybird" not in bot.commands
        assert bot.plugin_info("plug-b").state is PluginState.FAILED
        assert await bot.dispatch(msg("!shared"))
        assert replies(bot) == ["a"]

    asyncio.run(scenario())


def test_collision_alias_against_other_plugins_command():
    async def scenario():
        bot, _api = wired_bot()

        async def hook_a(plugin, ctx):
            @ctx.command("alpha")
            async def _a(c):
                await c.reply("a")

        async def hook_b(plugin, ctx):
            @ctx.command("beta", aliases=("alpha",))
            async def _b(c):
                await c.reply("b")

        await bot.load_plugin(SimplePlugin("first", setup_hook=hook_a))
        with pytest.raises(PluginConflictError):
            await bot.load_plugin(SimplePlugin("second", setup_hook=hook_b))
        assert "beta" not in bot.commands

    asyncio.run(scenario())


def test_collision_with_bot_own_command():
    async def scenario():
        bot, _api = wired_bot()

        @bot.command("mine")
        async def _mine(c):
            await c.reply("mine")

        async def hook(plugin, ctx):
            @ctx.command("mine")
            async def _theirs(c):
                await c.reply("theirs")

        with pytest.raises(PluginConflictError) as excinfo:
            await bot.load_plugin(SimplePlugin("grabby", setup_hook=hook))
        assert "mine" in str(excinfo.value)

    asyncio.run(scenario())


@pytest.mark.parametrize("reserved", ["status", "shutdown", "reload"])
def test_collision_with_reserved_framework_names(reserved):
    async def scenario():
        bot, _api = wired_bot()  # no owner configured: still reserved

        async def hook(plugin, ctx):
            @ctx.command(reserved)
            async def _reserved(c):
                await c.reply("shadowed")

        with pytest.raises(PluginConflictError) as excinfo:
            await bot.load_plugin(SimplePlugin("shadow", setup_hook=hook))
        assert "reserved" in str(excinfo.value)

    asyncio.run(scenario())


def test_plugin_may_provide_help_when_framework_help_absent():
    async def scenario():
        bot, _api = wired_bot()

        async def hook(plugin, ctx):
            @ctx.command("help")
            async def _help(c):
                await c.reply("plugin help")

        await bot.load_plugin(SimplePlugin("helper", setup_hook=hook))
        assert bot.plugin_info("helper").state is PluginState.LOADED
        assert await bot.dispatch(msg("!help"))
        assert replies(bot) == ["plugin help"]

    asyncio.run(scenario())


# --- Dependencies (change 6) -------------------------------------------


def test_missing_dependency_rejected():
    async def scenario():
        bot, _api = wired_bot()
        with pytest.raises(PluginDependencyError):
            await bot.load_plugin(SimplePlugin("needy", deps=("ghost",)))

    asyncio.run(scenario())


def test_load_plugins_orders_by_dependency():
    async def scenario():
        bot, _api = wired_bot()
        base = SimplePlugin("base")
        top = SimplePlugin("top", deps=("base",))
        await bot.load_plugins([top, base])  # declared out of order
        assert bot.plugin_info("base").state is PluginState.LOADED
        assert bot.plugin_info("top").state is PluginState.LOADED
        assert await bot.dispatch(msg("!topcmd"))

    asyncio.run(scenario())


def test_load_plugins_cycle_rejected():
    async def scenario():
        bot, _api = wired_bot()
        a = SimplePlugin("cy-a", deps=("cy-b",))
        b = SimplePlugin("cy-b", deps=("cy-a",))
        with pytest.raises(PluginDependencyError):
            await bot.load_plugins([a, b])
        assert bot.plugin_info("cy-a") is None
        assert bot.plugin_info("cy-b") is None

    asyncio.run(scenario())


def test_unload_with_loaded_dependent_refused():
    async def scenario():
        bot, _api = wired_bot()
        await bot.load_plugin(SimplePlugin("base"))
        await bot.load_plugin(SimplePlugin("top", deps=("base",)))
        with pytest.raises(PluginDependencyError) as excinfo:
            await bot.unload_plugin("base")
        assert "top" in str(excinfo.value)
        # The refused unload changed nothing.
        assert bot.plugin_info("base").state is PluginState.LOADED
        assert await bot.dispatch(msg("!basecmd"))
        await bot.unload_plugin("top")
        await bot.unload_plugin("base")
        assert bot.plugin_info("base") is None

    asyncio.run(scenario())


# --- Timeouts (item B) ---------------------------------------------------


def test_setup_timeout_rolls_back():
    async def scenario():
        bot, _api = wired_bot(plugin_setup_timeout=0.2)

        async def hang(plugin, ctx):
            @ctx.command("hung")
            async def _hung(c):
                await c.reply("never")

            await asyncio.sleep(60)

        with pytest.raises(PluginTimeoutError):
            await bot.load_plugin(SimplePlugin("slow", setup_hook=hang))
        assert "hung" not in bot.commands
        info = bot.plugin_info("slow")
        assert info.state is PluginState.FAILED
        assert info.error is not None
        assert "setup" in info.error

    asyncio.run(scenario())


def test_teardown_timeout_unload_still_completes():
    async def scenario():
        bot, _api = wired_bot(plugin_teardown_timeout=0.2)

        async def hang_teardown(plugin, ctx):
            await asyncio.sleep(60)

        plugin = SimplePlugin("stuck", teardown_hook=hang_teardown)
        await bot.load_plugin(plugin)
        with pytest.raises(PluginTimeoutError):
            await bot.unload_plugin("stuck")
        # Despite the raise, the unload completed in full.
        assert bot.plugin_info("stuck") is None
        assert "stuckcmd" not in bot.commands
        other = SimplePlugin("after")
        await bot.load_plugin(other)
        assert await bot.dispatch(msg("!aftercmd"))
        assert replies(bot) == ["after ok"]

    asyncio.run(scenario())


# --- Reload: configured names only (item A) ------------------------------


def test_reload_rejects_names_outside_the_configured_list():
    async def scenario():
        bot, _api = wired_bot()
        for bad in ("../x", "os", "rootbot.plugins", "unknown-name"):
            with pytest.raises(PluginNotLoadedError) as excinfo:
                await bot.reload_plugin(bad)
            assert "configured" in str(excinfo.value)
        # An object-loaded plugin is not configured either.
        await bot.load_plugin(SimplePlugin("loose"))
        with pytest.raises(PluginNotLoadedError):
            await bot.reload_plugin("loose")
        assert bot.plugin_info("loose").state is PluginState.LOADED

    asyncio.run(scenario())


def test_config_object_plugin_cannot_be_reloaded():
    async def scenario():
        bot, _api = wired_bot(plugins=[SimplePlugin("cfgobj")])
        await bot.load_config_plugins()
        assert bot.plugin_info("cfgobj").state is PluginState.LOADED
        with pytest.raises(PluginError) as excinfo:
            await bot.reload_plugin("cfgobj")
        assert "loaded from an object" in str(excinfo.value)
        assert not isinstance(excinfo.value, PluginNotLoadedError)
        assert bot.plugin_info("cfgobj").state is PluginState.LOADED

    asyncio.run(scenario())


def test_unload_unknown_plugin_raises():
    async def scenario():
        bot, _api = wired_bot()
        with pytest.raises(PluginNotLoadedError):
            await bot.unload_plugin("ghost")

    asyncio.run(scenario())


# --- Config-loaded plugin packages (items A, D, E) ----------------------

_BASIC_IMPL = """
class _Plugin:
    name = "{name}"
    version = "1.0.0"
    api_version = 1
    requires_framework = ">=0.2,<0.3"
    dependencies = ()

    async def setup(self, ctx):
        @ctx.command("{name}cmd")
        async def _cmd(c):
            await c.reply("{name} ok")

    async def teardown(self, ctx):
        pass


PLUGIN = _Plugin()
"""


def _write_package(tmp_path, package, impl_text):
    pkg = tmp_path / package
    pkg.mkdir()
    (pkg / "__init__.py").write_text(
        f"from {package}.impl import PLUGIN\n", encoding="utf-8"
    )
    impl = pkg / "impl.py"
    impl.write_text(impl_text, encoding="utf-8")
    return impl


def _bump_mtime(path):
    stat = os.stat(path)
    os.utime(path, (stat.st_atime + 5, stat.st_mtime + 5))


def test_owner_reload_command_gates_and_replies(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    _write_package(tmp_path, "cmdpkg", _BASIC_IMPL.format(name="cmdplug"))

    async def scenario():
        bot, _api = wired_bot(owner_id=OWNER, plugins=["cmdpkg"])
        await bot.load_config_plugins()
        bot._ensure_owner_commands()
        # A non-owner is refused by the owner gate before any lookup.
        assert not await bot.dispatch(msg("!reload cmdplug", user=USER, mid="a"))
        assert replies(bot) == []
        # Traversal and unknown names are refused with the reason.
        assert await bot.dispatch(msg("!reload ../x", user=OWNER, mid="b"))
        text = replies(bot)[-1]
        assert text.startswith("Could not reload ../x:")
        assert "configured" in text
        # A configured plugin reloads.
        assert await bot.dispatch(msg("!reload cmdplug", user=OWNER, mid="c"))
        assert replies(bot)[-1] == "Reloaded plugin cmdplug."
        assert await bot.dispatch(msg("!cmdplugcmd", mid="d"))
        assert replies(bot)[-1] == "cmdplug ok"

    asyncio.run(scenario())


def test_reload_purges_the_plugin_package_tree_only(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    (tmp_path / "sharedmod.py").write_text("count = 0\n", encoding="utf-8")
    pkg = tmp_path / "plugpkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(
        "from plugpkg.impl import PLUGIN\n", encoding="utf-8"
    )
    (pkg / "state.py").write_text("count = 0\n", encoding="utf-8")
    (pkg / "impl.py").write_text(
        """
import plugpkg.state as state
import sharedmod


class _Plugin:
    name = "plugpkg"
    version = "1.0.0"
    api_version = 1
    requires_framework = ">=0.2,<0.3"
    dependencies = ()

    async def setup(self, ctx):
        state.count += 1
        sharedmod.count += 1

        @ctx.command("plugcount")
        async def _count(c):
            await c.reply(f"state {state.count} shared {sharedmod.count}")

    async def teardown(self, ctx):
        pass


PLUGIN = _Plugin()
""",
        encoding="utf-8",
    )

    async def scenario():
        bot, _api = wired_bot(plugins=["plugpkg"])
        await bot.load_config_plugins()
        assert await bot.dispatch(msg("!plugcount", mid="a"))
        assert replies(bot) == ["state 1 shared 1"]
        old_state = sys.modules["plugpkg.state"]
        await bot.reload_plugin("plugpkg")
        # The plugin's own package tree was purged and re-imported;
        # the shared module outside the prefix kept its state.
        assert sys.modules["plugpkg.state"] is not old_state
        assert await bot.dispatch(msg("!plugcount", mid="b"))
        assert replies(bot)[-1] == "state 1 shared 2"

    asyncio.run(scenario())


def test_reload_while_playing_stops_leaves_and_replaces(tmp_path, monkeypatch):
    """The owner's reload decision, on the reload path itself: the
    old plugin's teardown stops playback and leaves voice before
    the fresh instance takes over."""
    monkeypatch.syspath_prepend(str(tmp_path))
    pkg = tmp_path / "playpkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(
        "from playpkg.impl import PLUGIN\n", encoding="utf-8"
    )
    (pkg / "state.py").write_text("player = None\nevents = []\n", encoding="utf-8")
    (pkg / "impl.py").write_text(
        """
import playpkg.state as state


class _Player:
    def __init__(self):
        self.stopped = False
        self.left = False


class _Plugin:
    name = "playpkg"
    version = "1.0.0"
    api_version = 1
    requires_framework = ">=0.2,<0.3"
    dependencies = ()

    async def setup(self, ctx):
        state.player = _Player()
        state.events.append("setup")

        @ctx.command("playstate")
        async def _state(c):
            playing = state.player is not None and not state.player.stopped
            await c.reply("playing" if playing else "stopped")

    async def teardown(self, ctx):
        if state.player is not None:
            state.player.stopped = True
            state.player.left = True
        state.events.append("teardown")


PLUGIN = _Plugin()
""",
        encoding="utf-8",
    )

    async def scenario():
        bot, _api = wired_bot(plugins=["playpkg"])
        await bot.load_config_plugins()
        assert await bot.dispatch(msg("!playstate", mid="a"))
        assert replies(bot) == ["playing"]
        old_state = sys.modules["playpkg.state"]
        old_player = old_state.player
        await bot.reload_plugin("playpkg")
        assert old_state.events == ["setup", "teardown"]
        assert old_player.stopped
        assert old_player.left
        new_state = sys.modules["playpkg.state"]
        assert new_state is not old_state
        assert new_state.events == ["setup"]
        assert new_state.player is not old_player
        assert await bot.dispatch(msg("!playstate", mid="b"))
        assert replies(bot)[-1] == "playing"

    asyncio.run(scenario())


def test_failed_reload_setup_error_leaves_failed_record_and_retries(
    tmp_path, monkeypatch
):
    monkeypatch.syspath_prepend(str(tmp_path))
    impl = _write_package(tmp_path, "retrypkg", _BASIC_IMPL.format(name="retryplug"))

    async def scenario():
        bot, _api = wired_bot(plugins=["retrypkg"])
        await bot.load_config_plugins()
        assert await bot.dispatch(msg("!retryplugcmd", mid="a"))
        other = SimplePlugin("bystander")
        await bot.load_plugin(other)
        # Break the plugin: its new setup raises.
        impl.write_text(
            _BASIC_IMPL.format(name="retryplug")
            .replace(
                'await c.reply("retryplug ok")',
                'raise RuntimeError("boom v2")',
            )
            .replace(
                "async def setup(self, ctx):",
                "async def setup(self, ctx):\n        raise RuntimeError('boom v2')",
            ),
            encoding="utf-8",
        )
        _bump_mtime(impl)
        with pytest.raises(PluginSetupError) as excinfo:
            await bot.reload_plugin("retryplug")
        assert "boom v2" in str(excinfo.value)
        info = bot.plugin_info("retryplug")
        assert info.state is PluginState.FAILED
        assert info.error is not None
        assert "boom v2" in info.error
        # Old registrations stay removed; the bot and other plugins
        # keep running.
        assert "retryplugcmd" not in bot.commands
        assert not await bot.dispatch(msg("!retryplugcmd", mid="b"))
        assert await bot.dispatch(msg("!bystandercmd", mid="c"))
        # Fix the code; a later reload retries from the failed record.
        impl.write_text(_BASIC_IMPL.format(name="retryplug"), encoding="utf-8")
        _bump_mtime(impl)
        await bot.reload_plugin("retryplug")
        assert bot.plugin_info("retryplug").state is PluginState.LOADED
        assert await bot.dispatch(msg("!retryplugcmd", mid="d"))
        assert replies(bot)[-1] == "retryplug ok"

    asyncio.run(scenario())


def test_failed_reload_import_error_leaves_failed_record(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    _write_package(tmp_path, "importpkg", _BASIC_IMPL.format(name="importplug"))
    init = tmp_path / "importpkg" / "__init__.py"

    async def scenario():
        bot, _api = wired_bot(plugins=["importpkg"])
        await bot.load_config_plugins()
        assert bot.plugin_info("importplug").state is PluginState.LOADED
        init.write_text("def broken(:\n", encoding="utf-8")
        _bump_mtime(init)
        with pytest.raises(PluginSetupError):
            await bot.reload_plugin("importplug")
        info = bot.plugin_info("importplug")
        assert info.state is PluginState.FAILED
        assert info.error
        assert "importplugcmd" not in bot.commands

    asyncio.run(scenario())


def test_reload_with_loaded_dependent_refused(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    _write_package(tmp_path, "basepkg", _BASIC_IMPL.format(name="baseplug"))

    async def scenario():
        bot, _api = wired_bot(plugins=["basepkg"])
        await bot.load_config_plugins()
        await bot.load_plugin(SimplePlugin("top", deps=("baseplug",)))
        with pytest.raises(PluginDependencyError) as excinfo:
            await bot.reload_plugin("baseplug")
        assert "top" in str(excinfo.value)
        assert bot.plugin_info("baseplug").state is PluginState.LOADED
        assert await bot.dispatch(msg("!baseplugcmd"))

    asyncio.run(scenario())


def test_config_load_isolates_failures():
    async def scenario():
        broken = SimplePlugin("broken")

        async def bad_hook(plugin, ctx):
            raise RuntimeError("no setup today")

        broken._setup_hook = bad_hook
        bot, _api = wired_bot(
            plugins=["missing.module.xyz", broken, SimplePlugin("survivor")]
        )
        await bot.load_config_plugins()  # never raises
        assert bot.plugin_info("survivor").state is PluginState.LOADED
        info = bot.plugin_info("broken")
        assert info.state is PluginState.FAILED
        assert info.error is not None
        assert "no setup today" in info.error
        assert await bot.dispatch(msg("!survivorcmd"))

    asyncio.run(scenario())


def test_plugins_info_lists_everything_sorted():
    async def scenario():
        bot, _api = wired_bot()
        await bot.load_plugin(SimplePlugin("zeta"))
        await bot.load_plugin(SimplePlugin("alpha"))
        infos = bot.plugins_info()
        assert [info.name for info in infos] == ["alpha", "zeta"]
        assert all(info.state is PluginState.LOADED for info in infos)

    asyncio.run(scenario())


# --- Spawned tasks never orphan (item G) ---------------------------------


def test_spawned_task_cancelled_on_unload():
    async def scenario():
        bot, _api = wired_bot()

        async def hook(plugin, ctx):
            plugin.spawned = ctx.spawn(asyncio.sleep(60))

        plugin = SimplePlugin("spawner", setup_hook=hook)
        await bot.load_plugin(plugin)
        task = plugin.spawned
        assert not task.done()
        assert task in asyncio.all_tasks()
        await bot.unload_plugin("spawner")
        await _pump()
        assert task.cancelled()
        assert task not in asyncio.all_tasks()

    asyncio.run(scenario())


def test_handler_spawned_task_cancelled_on_unload():
    async def scenario():
        bot, _api = wired_bot()
        plugin = SimplePlugin("handlerspawn")

        async def hook(plug, ctx):
            @ctx.command("spawnit")
            async def _spawnit(c):
                plug.spawned = plug.ctx.spawn(asyncio.sleep(60))
                await c.reply("spawned")

        plugin._setup_hook = hook
        await bot.load_plugin(plugin)
        assert await bot.dispatch(msg("!spawnit"))
        task = plugin.spawned
        assert not task.done()
        await bot.unload_plugin("handlerspawn")
        await _pump()
        assert task.cancelled()
        assert task not in asyncio.all_tasks()

    asyncio.run(scenario())


def test_spawn_after_unload_raises():
    async def scenario():
        bot, _api = wired_bot()
        plugin = SimplePlugin("stale")
        await bot.load_plugin(plugin)
        ctx = plugin.ctx
        await bot.unload_plugin("stale")
        coro = asyncio.sleep(0)
        try:
            with pytest.raises(PluginNotLoadedError):
                ctx.spawn(coro)
        finally:
            coro.close()

    asyncio.run(scenario())


def test_reload_replaces_spawned_task(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    pkg = tmp_path / "taskpkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(
        "from taskpkg.impl import PLUGIN\n", encoding="utf-8"
    )
    (pkg / "state.py").write_text("tasks = []\n", encoding="utf-8")
    (pkg / "impl.py").write_text(
        """
import asyncio

import taskpkg.state as state


class _Plugin:
    name = "taskplug"
    version = "1.0.0"
    api_version = 1
    requires_framework = ">=0.2,<0.3"
    dependencies = ()

    async def setup(self, ctx):
        state.tasks.append(ctx.spawn(asyncio.sleep(60)))

    async def teardown(self, ctx):
        pass


PLUGIN = _Plugin()
""",
        encoding="utf-8",
    )

    async def scenario():
        bot, _api = wired_bot(plugins=["taskpkg"])
        await bot.load_config_plugins()
        old_state = sys.modules["taskpkg.state"]
        (old_task,) = old_state.tasks
        assert not old_task.done()
        await bot.reload_plugin("taskplug")
        await _pump()
        assert old_task.cancelled()
        assert old_task not in asyncio.all_tasks()
        new_state = sys.modules["taskpkg.state"]
        assert new_state is not old_state
        (new_task,) = new_state.tasks
        assert new_task is not old_task
        assert not new_task.done()
        await bot.unload_plugin("taskplug")
        await _pump()
        assert new_task.cancelled()
        assert new_task not in asyncio.all_tasks()

    asyncio.run(scenario())


# --- Per-community disable (item F) ---------------------------------------


def test_disable_covers_commands_events_middleware_and_help():
    async def scenario():
        bot, _api = wired_bot()

        @bot.command("plain")
        async def _plain(c):
            await c.reply("plain ok")

        gadget = SimplePlugin("gadget")
        await bot.load_plugin(gadget)
        bot._ensure_help()
        bot.set_settings(CA, CommunitySettings(disabled_plugins=frozenset({"gadget"})))

        # Commands: refused in CA, fine in CB.
        assert not await bot.dispatch(msg("!gadgetcmd", mid="a"))
        assert replies(bot) == ["!gadgetcmd is disabled in this community."]
        assert await bot.dispatch(
            msg("!gadgetcmd", mid="b", container=TB, community=CB)
        )
        assert replies(bot)[-1] == "gadget ok"

        # Event handlers: skipped for CA payloads, run for CB.
        gadget.events_seen.clear()
        await bot.emit("on_message", msg("hi", mid="e-ca"))
        await bot.emit("on_message", msg("hi", mid="e-cb", container=TB, community=CB))
        assert gadget.events_seen == ["e-cb"]

        # Middleware: skipped in CA, runs in CB.
        gadget.middleware_seen.clear()
        assert await bot.dispatch(msg("!plain", mid="c"))
        assert gadget.middleware_seen == []
        assert await bot.dispatch(msg("!plain", mid="d", container=TB, community=CB))
        assert gadget.middleware_seen == ["plain"]

        # Help: hidden in CA, listed in CB.
        assert "gadgetcmd" not in bot.help_text(CA)
        assert "gadgetcmd" in bot.help_text(CB)
        assert await bot.dispatch(msg("!help", mid="e"))
        assert "gadgetcmd" not in replies(bot)[-1]
        assert await bot.dispatch(msg("!help", mid="f", container=TB, community=CB))
        assert "gadgetcmd" in replies(bot)[-1]

    asyncio.run(scenario())


# --- The music bot through the new contract (item H) ----------------------

from examples.musicbot.musicbot import ServeBot
from rootbot.testing import FakePlayer, FakeVoiceBackend

MUSIC_CFG = {
    "community_id": CA,
    "container_id": VA,
    "communities": [{"id": CA, "name": "Alpha"}],
}
MUSIC_MSG = {"user_id": USER, "container_id": TA, "community_id": CA}


class _FakeServeApi:
    def __init__(self):
        self.presence = {}
        self.communities = []
        self.channels = {}
        self.session_error = None

    def webrtc_members(self, community_id, container_id):
        return list(self.presence.get((community_id, container_id), []))

    def list_communities(self):
        return list(self.communities)

    def list_channels(self, community_id):
        return list(self.channels.get(community_id, []))

    def session_create(self, community_id, container_id):
        if self.session_error is not None:
            raise self.session_error
        return 2, "wss://fake.invalid", "fake-jwt"


def _serve_track(vid):
    return {
        "title": vid,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "duration": 1000,
        "author": "X",
    }


def _make_serve_bot():
    bot = ServeBot(_FakeServeApi(), dict(MUSIC_CFG), voice_backend=FakeVoiceBackend())
    bot.communities = {
        CA: {"name": "Alpha", "channels": [{"id": VA, "name": "va", "type": 4}]},
    }
    bot.watcher = _StubWatcher()
    return bot


def test_music_bot_assembled_through_the_contract():
    bot = _make_serve_bot()
    info = bot.plugin_info("music")
    assert info is not None
    assert info.state is PluginState.LOADED
    assert info.module is None  # assembled from an object, in-repo
    for name in ("play", "skip", "stop", "queue", "help"):
        assert name in bot.commands


def test_music_unload_while_playing_stops_and_leaves():
    """The owner's reload decision, via the unload path the reload
    itself uses: stop playback, leave voice, remove all handlers
    and tasks."""

    async def scenario():
        bot = _make_serve_bot()
        player = FakePlayer()
        player.connected = True
        bot.preset_voice(player)
        bot.voice_container = VA
        bot.voice_community = CA
        bot.current = bot.make_item(_serve_track("v1"), MUSIC_MSG)
        bot.play_task = asyncio.ensure_future(asyncio.sleep(3600))
        await bot.unload_plugin("music")
        assert player.connected is False  # leave_voice disconnected it
        assert bot._conn is None
        assert bot.play_task.done()  # playback task cancelled and awaited
        assert bot.current is None
        assert "play" not in bot.commands
        assert "skip" not in bot.commands
        assert bot.plugin_info("music") is None

    asyncio.run(scenario())


def test_music_reload_refused_because_not_configured():
    async def scenario():
        bot = _make_serve_bot()
        with pytest.raises(PluginNotLoadedError) as excinfo:
            await bot.reload_plugin("music")
        assert "configured" in str(excinfo.value)
        # The refusal changed nothing: the music plugin still runs.
        assert bot.plugin_info("music").state is PluginState.LOADED
        assert "play" in bot.commands

    asyncio.run(scenario())


# --- PR review fix package -------------------------------------------------
#
# Purge scope made explicit (the plugin's root package plus a
# declared list), spawn hygiene (exceptions logged, finished tasks
# dropped, bounded cancellation with a survivor warning), specifier
# evaluation with prereleases, and the help fallback when the
# help-providing plugin is disabled in a community.

import contextlib
import logging

from examples.musicbot.musicbot import HELP_TEXT
from rootbot.core.plugins import check_framework_specifier


def _collect_plugin_log(name):
    """Attach a collecting handler to a plugin's logger.

    Framework loggers do not propagate (rootbot.logging), so caplog
    cannot see plugin records; attach to the named logger directly.
    Returns (records, detach).
    """
    records = []

    class _Handler(logging.Handler):
        def emit(self, record):
            records.append(record)

    logger = logging.getLogger(f"rootbot.plugin.{name}")
    handler = _Handler()
    logger.addHandler(handler)

    def detach():
        logger.removeHandler(handler)

    return records, detach


# --- Purge scope: root package plus declared modules (item 1) --------------

_SIBLING_IMPL = """
import __HELPER__


class _Plugin:
    name = "__NAME__"
    version = "1.0.0"
    api_version = 1
    requires_framework = ">=0.2,<0.4"
    dependencies = ()

    async def setup(self, ctx):
        __HELPER__.count += 1

        @ctx.command("__NAME__count")
        async def _count(c):
            await c.reply(f"sib {__HELPER__.count}")

    async def teardown(self, ctx):
        pass


PLUGIN = _Plugin()
"""


def _write_sibling_package(tmp_path, package, helper, name):
    (tmp_path / f"{helper}.py").write_text("count = 0\n", encoding="utf-8")
    pkg = tmp_path / package
    pkg.mkdir()
    (pkg / "__init__.py").write_text(
        f"from {package}.impl import PLUGIN\n", encoding="utf-8"
    )
    impl = _SIBLING_IMPL.replace("__HELPER__", helper).replace("__NAME__", name)
    (pkg / "impl.py").write_text(impl, encoding="utf-8")


def test_reload_purges_sibling_module_declared_in_config(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    _write_sibling_package(tmp_path, "sibpkg", "sibhelper", "sibplug")

    async def scenario():
        bot, _api = wired_bot(
            plugins=[{"module": "sibpkg", "purge_modules": ["sibhelper"]}]
        )
        await bot.load_config_plugins()
        assert await bot.dispatch(msg("!sibplugcount", mid="a"))
        assert replies(bot) == ["sib 1"]
        old_helper = sys.modules["sibhelper"]
        await bot.reload_plugin("sibplug")
        # The declared sibling was purged with the plugin: a fresh
        # module, its counter restarted, setup counted from zero.
        assert sys.modules["sibhelper"] is not old_helper
        assert await bot.dispatch(msg("!sibplugcount", mid="b"))
        assert replies(bot)[-1] == "sib 1"

    asyncio.run(scenario())


def test_reload_keeps_sibling_module_not_declared(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    _write_sibling_package(tmp_path, "sibpkg2", "sibhelper2", "sibplug2")

    async def scenario():
        bot, _api = wired_bot(plugins=["sibpkg2"])
        await bot.load_config_plugins()
        assert await bot.dispatch(msg("!sibplug2count", mid="a"))
        assert replies(bot) == ["sib 1"]
        old_helper = sys.modules["sibhelper2"]
        await bot.reload_plugin("sibplug2")
        # Not declared, not under the plugin's root package: the
        # sibling keeps its module and its state across the reload.
        assert sys.modules["sibhelper2"] is old_helper
        assert await bot.dispatch(msg("!sibplug2count", mid="b"))
        assert replies(bot)[-1] == "sib 2"

    asyncio.run(scenario())


_STATE_IMPL = """
import __PKG__.state as state


class _Plugin:
    name = "__NAME__"
    version = "1.0.0"
    api_version = 1
    requires_framework = ">=0.2,<0.4"
    dependencies = ()

    async def setup(self, ctx):
        state.count += 1

        @ctx.command("__NAME__count")
        async def _count(c):
            await c.reply(f"count {state.count}")

    async def teardown(self, ctx):
        pass


PLUGIN = _Plugin()
"""


def _write_state_package(tmp_path, package, name):
    pkg = tmp_path / package
    pkg.mkdir()
    (pkg / "__init__.py").write_text(
        f"from {package}.impl import PLUGIN\n", encoding="utf-8"
    )
    (pkg / "state.py").write_text("count = 0\n", encoding="utf-8")
    impl = _STATE_IMPL.replace("__PKG__", package).replace("__NAME__", name)
    (pkg / "impl.py").write_text(impl, encoding="utf-8")


def test_reload_purge_never_touches_lookalike_package(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    _write_state_package(tmp_path, "music", "music")
    _write_state_package(tmp_path, "musicbox", "musicbox")

    async def scenario():
        bot, _api = wired_bot(plugins=["music", "musicbox"])
        await bot.load_config_plugins()
        assert await bot.dispatch(msg("!musiccount", mid="a"))
        assert await bot.dispatch(msg("!musicboxcount", mid="b"))
        old_music_state = sys.modules["music.state"]
        old_box = sys.modules["musicbox"]
        old_box_state = sys.modules["musicbox.state"]
        await bot.reload_plugin("music")
        # The reloaded plugin's own tree was purged and re-imported.
        assert sys.modules["music.state"] is not old_music_state
        # The lookalike package was never touched: purge matching
        # is on package boundaries (exact name or name + ".").
        assert sys.modules["musicbox"] is old_box
        assert sys.modules["musicbox.state"] is old_box_state
        assert await bot.dispatch(msg("!musiccount", mid="c"))
        assert replies(bot)[-1] == "count 1"
        assert await bot.dispatch(msg("!musicboxcount", mid="d"))
        assert replies(bot)[-1] == "count 1"

    asyncio.run(scenario())


def test_config_plugin_dict_entry_validation():
    BotConfig(plugins=[{"module": "sibpkg", "purge_modules": ["sibhelper"]}]).validate()
    BotConfig(plugins=[{"module": "sibpkg"}]).validate()
    with pytest.raises(ConfigError, match="purge_modules"):
        BotConfig(
            plugins=[{"module": "sibpkg", "purge_modules": ["not a module"]}]
        ).validate()
    with pytest.raises(ConfigError, match="purge_modules"):
        BotConfig(
            plugins=[{"module": "sibpkg", "purge_modules": "sibhelper"}]
        ).validate()
    with pytest.raises(ConfigError, match="module"):
        BotConfig(plugins=[{"purge_modules": ["sibhelper"]}]).validate()
    with pytest.raises(ConfigError, match="module"):
        BotConfig(plugins=[{"module": "not a module"}]).validate()


# --- Purge scope: the configured module, not its package -------------------
# Owner fix (PR review, 2026-11-29): the purge set is the plugin's
# configured module itself plus declared purge_modules, NOT the
# shared top-level package; and a load whose purge set overlaps a
# loaded plugin's is refused with PluginConflictError.

_MYPLUGINS_DICE_IMPL = """
import myplugins.dice.state as dice_state
import myplugins.state as shared_state


class _Plugin:
    name = "dice"
    version = "1.0.0"
    api_version = 1
    requires_framework = ">=0.2,<0.4"
    dependencies = ()

    async def setup(self, ctx):
        dice_state.count += 1
        shared_state.count += 1

        @ctx.command("dicecount")
        async def _count(c):
            await c.reply(f"dice {dice_state.count} shared {shared_state.count}")

    async def teardown(self, ctx):
        pass


PLUGIN = _Plugin()
"""

_MYPLUGINS_COIN_IMPL = """
import myplugins.coin.state as coin_state


class _Plugin:
    name = "coin"
    version = "1.0.0"
    api_version = 1
    requires_framework = ">=0.2,<0.4"
    dependencies = ()

    async def setup(self, ctx):
        coin_state.count += 1

        @ctx.command("coincount")
        async def _count(c):
            await c.reply(f"coin {coin_state.count}")

    async def teardown(self, ctx):
        pass


PLUGIN = _Plugin()
"""

_MYPLUGINS_HELPERS_IMPL = """
class _Plugin:
    name = "helpersplug"
    version = "1.0.0"
    api_version = 1
    requires_framework = ">=0.2,<0.4"
    dependencies = ()

    async def setup(self, ctx):
        @ctx.command("helperscmd")
        async def _cmd(c):
            await c.reply("helpers ok")

    async def teardown(self, ctx):
        pass


PLUGIN = _Plugin()
"""


def _write_myplugins_tree(tmp_path):
    pkg = tmp_path / "myplugins"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "state.py").write_text("count = 0\n", encoding="utf-8")
    for sub, impl in (
        ("dice", _MYPLUGINS_DICE_IMPL),
        ("coin", _MYPLUGINS_COIN_IMPL),
    ):
        subpkg = pkg / sub
        subpkg.mkdir()
        (subpkg / "__init__.py").write_text(
            f"from myplugins.{sub}.impl import PLUGIN\n", encoding="utf-8"
        )
        (subpkg / "state.py").write_text("count = 0\n", encoding="utf-8")
        (subpkg / "impl.py").write_text(impl, encoding="utf-8")
    (pkg / "dice" / "helpers.py").write_text(_MYPLUGINS_HELPERS_IMPL, encoding="utf-8")


def _drop_modules(*roots):
    """Forget imported modules under the given roots, so each test
    imports its own tmp_path tree fresh (module state is per-import
    and tests share one process)."""
    for key in [
        key
        for key in sys.modules
        if any(key == root or key.startswith(root + ".") for root in roots)
    ]:
        del sys.modules[key]


def test_plugins_sharing_a_package_load_and_reload_independently(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    _write_myplugins_tree(tmp_path)
    _drop_modules("myplugins")

    async def scenario():
        bot, _api = wired_bot(plugins=["myplugins.dice", "myplugins.coin"])
        await bot.load_config_plugins()
        # Disjoint subtrees of one shared package load together fine.
        assert bot.plugin_info("dice").state is PluginState.LOADED
        assert bot.plugin_info("coin").state is PluginState.LOADED
        assert await bot.dispatch(msg("!dicecount", mid="a"))
        assert replies(bot)[-1] == "dice 1 shared 1"
        assert await bot.dispatch(msg("!coincount", mid="b"))
        assert replies(bot)[-1] == "coin 1"
        old_pkg = sys.modules["myplugins"]
        old_shared_state = sys.modules["myplugins.state"]
        old_coin_state = sys.modules["myplugins.coin.state"]
        old_dice_state = sys.modules["myplugins.dice.state"]
        await bot.reload_plugin("dice")
        # The purge set is the configured module, not its package:
        # only dice's own tree was purged and re-imported. The
        # shared package itself and the sibling plugin under it
        # kept their module objects and their state.
        assert sys.modules["myplugins.dice.state"] is not old_dice_state
        assert sys.modules["myplugins"] is old_pkg
        assert sys.modules["myplugins.state"] is old_shared_state
        assert sys.modules["myplugins.coin.state"] is old_coin_state
        assert await bot.dispatch(msg("!dicecount", mid="c"))
        assert replies(bot)[-1] == "dice 1 shared 2"
        assert await bot.dispatch(msg("!coincount", mid="d"))
        assert replies(bot)[-1] == "coin 1"

    asyncio.run(scenario())


def test_load_refused_when_declared_purge_overlaps_loaded_plugin(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    _write_myplugins_tree(tmp_path)
    _write_package(tmp_path, "otherpkg", _BASIC_IMPL.format(name="otherplug"))
    _drop_modules("myplugins", "otherpkg")

    async def scenario():
        bot, _api = wired_bot(
            plugins=[
                "myplugins.dice",
                {"module": "otherpkg", "purge_modules": ["myplugins"]},
            ]
        )
        await bot.load_config_plugins()
        # Declaring a purge of the shared package would let a
        # reload of otherplug purge dice's modules: refused.
        assert bot.plugin_info("dice").state is PluginState.LOADED
        info = bot.plugin_info("otherplug")
        assert info is not None
        assert info.state is PluginState.FAILED
        assert "dice" in info.error
        assert "myplugins" in info.error
        # The refused load registered nothing; dice still works.
        assert not await bot.dispatch(msg("!otherplugcmd", mid="a"))
        assert await bot.dispatch(msg("!dicecount", mid="b"))
        assert replies(bot)[-1] == "dice 1 shared 1"

    asyncio.run(scenario())


def test_load_refused_for_plugin_under_an_earlier_declared_purge(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    _write_myplugins_tree(tmp_path)
    _write_package(tmp_path, "otherpkg", _BASIC_IMPL.format(name="otherplug"))
    _drop_modules("myplugins", "otherpkg")

    async def scenario():
        bot, _api = wired_bot(
            plugins=[
                {"module": "otherpkg", "purge_modules": ["myplugins"]},
                "myplugins.dice",
            ]
        )
        await bot.load_config_plugins()
        # otherplug loaded first; dice's own purge root sits under
        # otherplug's declared purge root, so dice is refused.
        assert bot.plugin_info("otherplug").state is PluginState.LOADED
        info = bot.plugin_info("dice")
        assert info is not None
        assert info.state is PluginState.FAILED
        assert "otherplug" in info.error
        assert "myplugins" in info.error

    asyncio.run(scenario())


def test_load_refused_for_module_inside_loaded_plugins_purge_set(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    _write_myplugins_tree(tmp_path)
    _drop_modules("myplugins")

    async def scenario():
        bot, _api = wired_bot(plugins=["myplugins.dice", "myplugins.dice.helpers"])
        await bot.load_config_plugins()
        # helpers lives under dice's purge root: loading it would
        # put its modules inside dice's reload purge set. Refused.
        assert bot.plugin_info("dice").state is PluginState.LOADED
        info = bot.plugin_info("helpersplug")
        assert info is not None
        assert info.state is PluginState.FAILED
        assert "dice" in info.error
        assert "myplugins.dice" in info.error
        assert not await bot.dispatch(msg("!helperscmd", mid="a"))
        assert await bot.dispatch(msg("!dicecount", mid="b"))
        assert replies(bot)[-1] == "dice 1 shared 1"

    asyncio.run(scenario())


def test_prepare_plugin_refuses_overlapping_purge_roots(tmp_path, monkeypatch):
    # The refusal lives in the shared prepare path, so it applies
    # wherever a purge set is known, not only in config loading.
    monkeypatch.syspath_prepend(str(tmp_path))
    _write_myplugins_tree(tmp_path)
    _drop_modules("myplugins")

    async def scenario():
        bot, _api = wired_bot(plugins=["myplugins.dice"])
        await bot.load_config_plugins()
        assert bot.plugin_info("dice").state is PluginState.LOADED
        with pytest.raises(PluginConflictError, match="dice"):
            bot._prepare_plugin(SimplePlugin("lateplug"), "myplugins.dice.helpers")
        info = bot.plugin_info("lateplug")
        assert info is not None
        assert info.state is PluginState.FAILED

    asyncio.run(scenario())


# --- Spawn hygiene (item 2) -------------------------------------------------


def test_plugin_task_cancel_timeout_validated():
    with pytest.raises(ConfigError, match="plugin_task_cancel_timeout"):
        BotConfig(plugin_task_cancel_timeout=0).validate()
    with pytest.raises(ConfigError, match="plugin_task_cancel_timeout"):
        BotConfig(plugin_task_cancel_timeout=-1).validate()


def test_spawned_task_exception_is_logged():
    async def scenario():
        bot, _api = wired_bot()

        async def hook(plugin, ctx):
            async def boom():
                raise RuntimeError("spawn boom")

            plugin.spawned = ctx.spawn(boom())

        plugin = SimplePlugin("noisy", setup_hook=hook)
        records, detach = _collect_plugin_log("noisy")
        try:
            await bot.load_plugin(plugin)
            await _pump(10)
        finally:
            detach()
        errors = [r for r in records if r.levelno >= logging.ERROR]
        assert any("spawn boom" in r.getMessage() for r in errors)
        # The bot keeps running: the plugin's command still answers.
        assert await bot.dispatch(msg("!noisycmd"))
        assert replies(bot) == ["noisy ok"]

    asyncio.run(scenario())


def test_finished_spawned_tasks_leave_the_tracked_set():
    async def scenario():
        bot, _api = wired_bot()

        async def hook(plugin, ctx):
            plugin.spawned = [ctx.spawn(asyncio.sleep(0)) for _ in range(3)]

        plugin = SimplePlugin("shortlived", setup_hook=hook)
        await bot.load_plugin(plugin)
        await _pump(10)
        assert all(task.done() for task in plugin.spawned)
        assert bot._plugins["shortlived"].tasks == set()

    asyncio.run(scenario())


def test_unload_task_ignoring_cancellation_times_out_and_warns():
    async def scenario():
        bot, _api = wired_bot(plugin_task_cancel_timeout=0.1)

        async def stubborn():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(60)
            await asyncio.sleep(60)

        async def hook(plugin, ctx):
            plugin.spawned = ctx.spawn(stubborn())

        plugin = SimplePlugin("stubborn", setup_hook=hook)
        records, detach = _collect_plugin_log("stubborn")
        try:
            await bot.load_plugin(plugin)
            task = plugin.spawned
            # Let the task reach its sleep: a cancel delivered
            # before the first step lands before the try block and
            # no task could survive it, which is not the case under
            # test (a running task that swallows the cancel).
            await _pump()
            # The unload must not hang on the surviving task.
            await asyncio.wait_for(bot.unload_plugin("stubborn"), timeout=5)
        finally:
            detach()
        assert bot.plugin_info("stubborn") is None
        assert not task.done()  # it survived the bounded cancellation
        warnings = [r for r in records if r.levelno >= logging.WARNING]
        assert any("stubborn" in r.getMessage() for r in warnings)
        # Cleanup: a second cancel kills it for real.
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()

    asyncio.run(scenario())


# --- Specifier prereleases (item 4) -----------------------------------------


def test_prerelease_framework_version_accepted(monkeypatch):
    # Direct: a prerelease framework version inside the range is
    # not spuriously rejected; evaluation uses prereleases=True.
    check_framework_specifier("p", ">=0.2,<0.4", "0.3.0a1")
    with pytest.raises(PluginVersionError):
        check_framework_specifier("p", ">=0.4", "0.3.0a1")

    async def scenario():
        bot, _api = wired_bot()
        await bot.load_plugin(SimplePlugin("preplug", spec=">=0.2,<0.4"))
        assert bot.plugin_info("preplug").state is PluginState.LOADED

    monkeypatch.setattr("rootbot.__version__", "0.3.0a1")
    asyncio.run(scenario())


# --- Help fallback (item 7) ---------------------------------------------------


def test_help_falls_back_when_music_plugin_disabled():
    async def scenario():
        bot = _make_serve_bot()
        bot.set_settings(CA, CommunitySettings(disabled_plugins=frozenset({"music"})))

        def smsg(content, community=CA, container=TA, mid="h1"):
            return {
                "id": mid,
                "user_id": USER,
                "user_name": "User",
                "content": content,
                "container_id": container,
                "community_id": community,
            }

        # Disabled community: the framework's own help answers, not
        # silence, not a refusal, and not the music HELP_TEXT.
        assert await bot.dispatch(smsg("!help", mid="h1"))
        text = replies(bot)[-1]
        assert text.startswith("Available commands:")
        assert HELP_TEXT not in text

        # Enabled community: the music plugin's help still wins.
        assert await bot.dispatch(smsg("!help", community=CB, container=TB, mid="h2"))
        assert replies(bot)[-1] == HELP_TEXT

    asyncio.run(scenario())
