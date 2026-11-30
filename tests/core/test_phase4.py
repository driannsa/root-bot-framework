"""Phase 4 tests: core framework gaps (plan section 6, Std sections 6,
9, 22, 31). Written against the audit in the Phase 4 report: T4.1-T4.4
were largely built already, so these tests pin the genuinely missing
pieces (command groups, per-community cooldown scope, mention
converters, execution results, permission middleware, outbound mention
guard, pagination) and the new builds (wait_for/conversations,
per-community settings, owner commands).
"""

import asyncio
import sys
import types

import pytest

sys.modules.setdefault("livekit", types.ModuleType("livekit"))
sys.modules.setdefault("livekit.rtc", types.ModuleType("livekit.rtc"))

from rootbot.config import BotConfig
from rootbot.core.bot import Bot
from rootbot.core.converters import convert
from rootbot.errors import ConversionError
from rootbot.testing import (
    FakeClock,
    FakeRootApi,
    fake_channel,
    fake_community,
    fake_message,
)

CA = "aaaaaaaa-1111-4111-8111-111111111111"
CB = "bbbbbbbb-2222-4222-8222-222222222222"
TA = "aaaaaaaa-5555-4555-8555-555555555555"
TB = "bbbbbbbb-6666-4666-8666-666666666666"
USER = "cccccccc-7777-4777-8777-777777777777"
USER2 = "cccccccc-1111-4111-8111-111111111111"
OWNER = "eeeeeeee-9999-4999-8999-999999999999"
BOTID = "dddddddd-8888-4888-8888-888888888888"


def _pump(times=5):
    async def _run():
        for _ in range(times):
            await asyncio.sleep(0)

    return _run()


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


def msg(content, user=USER, mid="m1", container=TA, community=CA, name=None):
    return fake_message(mid, user, content, container, community, user_name=name)


def replies(bot):
    return [text for _cid, text in bot.watcher.sent]


# --- T4.1: command groups (space names, longest match wins) ---


def test_group_command_dispatches_with_rest_args():
    async def scenario():
        bot, _api = wired_bot()
        seen = []

        @bot.command("admin ban")
        async def ban(ctx):
            seen.append((ctx.command, ctx.args))

        assert await bot.dispatch(msg("!admin ban spammer now"))
        assert seen == [("admin ban", "spammer now")]

    asyncio.run(scenario())


def test_group_longest_match_and_fallback():
    async def scenario():
        bot, _api = wired_bot()
        seen = []

        @bot.command("admin")
        async def admin(ctx):
            seen.append(("admin", ctx.args))

        @bot.command("admin kick")
        async def kick(ctx):
            seen.append(("admin kick", ctx.args))

        await bot.dispatch(msg("!admin kick bob", mid="a"))
        await bot.dispatch(msg("!admin stats", mid="b"))
        assert seen == [("admin kick", "bob"), ("admin", "stats")]

    asyncio.run(scenario())


def test_group_alias_and_help_listing():
    async def scenario():
        bot, _api = wired_bot()
        seen = []

        @bot.command("mod mute", aliases=("mm",), brief="Mute a user")
        async def mute(ctx):
            seen.append(ctx.command)

        await bot.dispatch(msg("!mm bob"))
        assert seen == ["mm"]  # ctx.command is the invoked name (alias)
        assert "!mod mute - Mute a user" in bot.help_text()

    asyncio.run(scenario())


# --- T4.1: cooldown scopes ---


def test_cooldown_community_scope_blocks_other_users_same_community():
    async def scenario():
        clock = FakeClock()
        bot, _api = wired_bot(clock=clock)
        ran = []

        @bot.command("spin", cooldown=30, cooldown_scope="community")
        async def spin(ctx):
            ran.append(ctx.author_id)

        await bot.dispatch(msg("!spin", user=USER, mid="a"))
        await bot.dispatch(msg("!spin", user=USER2, mid="b"))
        assert ran == [USER]  # second user, same community: blocked
        await bot.dispatch(
            msg("!spin", user=USER2, mid="c", container=TB, community=CB)
        )
        assert ran == [USER, USER2]  # other community: not blocked

    asyncio.run(scenario())


def test_cooldown_global_scope_blocks_everyone():
    async def scenario():
        clock = FakeClock()
        bot, _api = wired_bot(clock=clock)
        ran = []

        @bot.command("spin", cooldown=30, cooldown_scope="global")
        async def spin(ctx):
            ran.append(ctx.author_id)

        await bot.dispatch(msg("!spin", user=USER, mid="a"))
        await bot.dispatch(
            msg("!spin", user=USER2, mid="b", container=TB, community=CB)
        )
        assert ran == [USER]

    asyncio.run(scenario())


def test_cooldown_bad_scope_rejected_at_registration():
    bot, _api = wired_bot()
    with pytest.raises(ValueError, match="cooldown_scope"):

        @bot.command("spin", cooldown=30, cooldown_scope="channel")
        async def spin(ctx):
            pass


# --- T4.1: execution results land on the context ---


def test_dispatch_stores_handler_result_on_context():
    async def scenario():
        bot, _api = wired_bot()
        seen = []

        @bot.command("calc")
        async def calc(ctx):
            seen.append(ctx)
            return 42

        await bot.dispatch(msg("!calc"))
        assert seen[0].result == 42

    asyncio.run(scenario())


# --- T4.1: mention converters resolve via cache ---


def test_arg_user_by_id_name_and_unknown():
    async def scenario():
        bot, _api = wired_bot()
        seen = []

        @bot.command("who")
        async def who(ctx):
            seen.append(ctx.arg_user(0))

        # Prime the member cache the way dispatch does for every message.
        await bot.dispatch(msg("hello", user=USER2, mid="p", name="Zed"))
        await bot.dispatch(msg(f"!who {USER2}", mid="a"))
        assert seen[-1].id == USER2
        await bot.dispatch(msg("!who Zed", mid="b"))
        assert seen[-1].id == USER2
        assert seen[-1].name == "Zed"
        await bot.dispatch(msg("!who nobody", mid="c"))
        assert any("Invalid argument" in t for t in replies(bot))

    asyncio.run(scenario())


def test_arg_channel_by_id_hash_name_and_unknown():
    async def scenario():
        bot, _api = wired_bot()
        seen = []

        @bot.command("where")
        async def where(ctx):
            seen.append(ctx.arg_channel(0))

        await bot.dispatch(msg(f"!where {TA}", mid="a"))
        assert seen[-1].id == TA
        await bot.dispatch(msg("!where #general", mid="b"))
        assert seen[-1].id == TA  # the message's own community wins
        await bot.dispatch(msg("!where #nowhere", mid="c"))
        assert any("Invalid argument" in t for t in replies(bot))

    asyncio.run(scenario())


def test_rest_from_and_rest_converter():
    async def scenario():
        bot, _api = wired_bot()
        seen = []

        @bot.command("note")
        async def note(ctx):
            seen.append(ctx.rest_from(1))

        await bot.dispatch(msg("!note tag hello wide world"))
        assert seen == ["hello wide world"]
        assert convert("rest", "some text") == "some text"
        with pytest.raises(ConversionError):
            convert("bogus", "x")

    asyncio.run(scenario())


# --- T4.2: middleware pipeline semantics + permission built-in ---


def test_middleware_ordering_wraps_handler():
    async def scenario():
        bot, _api = wired_bot()
        order = []

        async def first(ctx, nxt):
            order.append("first-in")
            result = await nxt()
            order.append("first-out")
            return result

        async def second(ctx, nxt):
            order.append("second-in")
            result = await nxt()
            order.append("second-out")
            return result

        bot.use(first)
        bot.use(second)

        @bot.command("ping")
        async def ping(ctx):
            order.append("handler")
            return "pong"

        assert await bot.dispatch(msg("!ping"))
        assert order == [
            "first-in",
            "second-in",
            "handler",
            "second-out",
            "first-out",
        ]

    asyncio.run(scenario())


def test_middleware_short_circuit_skips_handler():
    async def scenario():
        bot, _api = wired_bot()
        ran = []

        async def blocker(ctx, nxt):
            return None  # never calls nxt: the pipeline stops here

        bot.use(blocker)

        @bot.command("ping")
        async def ping(ctx):
            ran.append(True)

        assert await bot.dispatch(msg("!ping"))  # dispatch still counts it
        assert ran == []

    asyncio.run(scenario())


def test_middleware_error_is_contained_by_dispatch():
    async def scenario():
        bot, _api = wired_bot(error_reply="Something went wrong.")
        ran = []

        async def flaky(ctx, nxt):
            if ctx.command == "boom":
                raise RuntimeError("middleware exploded internally")
            return await nxt()

        bot.use(flaky)

        @bot.command("boom")
        async def boom(ctx):
            ran.append("boom")

        @bot.command("ping")
        async def ping(ctx):
            ran.append("ping")

        await bot.dispatch(msg("!boom", mid="a"))
        assert ran == []  # handler never ran
        assert replies(bot) == ["Something went wrong."]  # no internals leak
        await bot.dispatch(msg("!ping", mid="b"))
        assert ran == ["ping"]  # the bot is unharmed

    asyncio.run(scenario())


def test_permission_middleware_allows_and_denies():
    async def scenario():
        from rootbot.core.middleware import permission_middleware

        bot, _api = wired_bot()
        ran = []
        bot.use(
            permission_middleware(
                lambda ctx: ctx.author_id == OWNER, reply="Owners only."
            )
        )

        @bot.command("ping")
        async def ping(ctx):
            ran.append(ctx.author_id)

        await bot.dispatch(msg("!ping", user=USER, mid="a"))
        assert ran == []
        assert replies(bot) == ["Owners only."]
        await bot.dispatch(msg("!ping", user=OWNER, mid="b"))
        assert ran == [OWNER]

    asyncio.run(scenario())


# --- T4.3: cache is updated by dispatch, API fallback on a miss ---


def test_dispatch_updates_cache_and_fetch_channel_falls_back():
    async def scenario():
        bot, _api = wired_bot()
        assert bot.cache.get_user(USER2) is None
        await bot.dispatch(msg("hello", user=USER2, mid="a", name="Zed"))
        user = bot.cache.get_user(USER2)
        assert user is not None
        assert user.name == "Zed"
        member = bot.cache.get_member(CA, USER2)
        assert member is not None
        assert member.name == "Zed"
        # Cache miss -> API fallback fills the cache.
        assert bot.cache.get_channel(TB) is None
        channel = await bot.fetch_channel(CB, TB)
        assert channel is not None
        assert channel.id == TB
        assert bot.cache.get_channel(TB) is not None

    asyncio.run(scenario())


# --- T4.4: outbound mention guard + pagination ---


def test_sanitize_mentions_neutralizes_mass_tokens_only():
    from rootbot.core.text import sanitize_mentions

    assert sanitize_mentions("hey @everyone look") == "hey @\u200beveryone look"
    assert sanitize_mentions("@HERE") == "@\u200bHERE"
    assert sanitize_mentions("@everyoneelse") == "@everyoneelse"
    assert sanitize_mentions("no mentions") == "no mentions"
    assert sanitize_mentions("@everyone", allow_mass=True) == "@everyone"


def test_paginate_pages_are_bounded_and_numbered():
    from rootbot.core.text import paginate

    text = "\n".join(f"line {i}" for i in range(60))
    pages = paginate(text, limit=100)
    assert len(pages) > 1
    assert all(len(page) <= 100 for page in pages)
    assert pages[0].endswith(f"(1/{len(pages)})")
    assert pages[-1].endswith(f"({len(pages)}/{len(pages)})")
    assert paginate("short", limit=100) == ["short"]
    assert paginate("", limit=100) == []
    with pytest.raises(ValueError, match="limit"):
        paginate("x", limit=10)


def test_hostile_echo_cannot_mass_mention_by_default():
    async def scenario():
        bot, _api = wired_bot()

        @bot.command("echo")
        async def echo(ctx):
            await ctx.reply(ctx.args)

        await bot.dispatch(msg("!echo @everyone free stuff"))
        sent = replies(bot)
        assert sent
        assert "@everyone" not in sent[0]
        assert "@\u200beveryone" in sent[0]

    asyncio.run(scenario())


def test_mass_mention_opt_in_via_config_and_per_call():
    async def scenario():
        bot, _api = wired_bot(allow_mass_mentions=True)
        await bot.say(TA, "@everyone planned announcement")
        assert replies(bot) == ["@everyone planned announcement"]

        bot2, _api2 = wired_bot()
        await bot2.say(TA, "@everyone one-off", allow_mass_mentions=True)
        assert replies(bot2) == ["@everyone one-off"]
        await bot2.say(TA, "@everyone guarded")
        assert "@everyone" not in replies(bot2)[-1]

    asyncio.run(scenario())


# --- T4.5: wait_for and conversation flows ---


def test_wait_for_match_and_non_match():
    async def scenario():
        bot, _api = wired_bot(clock=FakeClock())
        task = asyncio.ensure_future(
            bot.wait_for("on_message", lambda m: m.user_id == USER2)
        )
        await _pump()
        await bot.dispatch(msg("hi", user=USER, mid="a"))
        await _pump()
        assert not task.done()  # non-match ignored
        await bot.dispatch(msg("hello", user=USER2, mid="b"))
        result = await task
        assert result.content == "hello"
        assert bot._waiters == []

    asyncio.run(scenario())


def test_wait_for_timeout_uses_the_clock():
    async def scenario():
        from rootbot.errors import WaitTimeoutError

        clock = FakeClock()
        bot, _api = wired_bot(clock=clock)
        task = asyncio.ensure_future(bot.wait_for("on_message", timeout=30))
        await _pump()
        clock.advance(29)
        await _pump()
        assert not task.done()
        clock.advance(2)
        with pytest.raises(WaitTimeoutError):
            await task
        assert isinstance(task.exception(), TimeoutError)  # dual catch
        assert bot._waiters == []  # no leaked waiter

    asyncio.run(scenario())


def test_wait_for_cancellation_cleans_up():
    async def scenario():
        bot, _api = wired_bot(clock=FakeClock())
        task = asyncio.ensure_future(bot.wait_for("on_voice_join"))
        await _pump()
        assert len(bot._waiters) == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert bot._waiters == []

    asyncio.run(scenario())


def test_wait_for_unknown_event_rejected():
    async def scenario():
        bot, _api = wired_bot()
        with pytest.raises(ValueError, match="unknown event"):
            await bot.wait_for("on_explosion")

    asyncio.run(scenario())


def test_ask_conversation_flow():
    async def scenario():
        bot, _api = wired_bot(clock=FakeClock())

        @bot.command("survey")
        async def survey(ctx):
            answer = await ctx.ask("Your name?")
            await ctx.reply(f"Hello {answer.content}")

        task = asyncio.ensure_future(bot.dispatch(msg("!survey", mid="a")))
        await _pump()
        assert replies(bot) == ["Your name?"]
        # A different author's message does not answer the question.
        await bot.dispatch(msg("Mallory", user=USER2, mid="b"))
        await _pump()
        assert replies(bot) == ["Your name?"]
        await bot.dispatch(msg("Ada", user=USER, mid="c"))
        await task
        assert replies(bot)[-1] == "Hello Ada"

    asyncio.run(scenario())


def test_ask_timeout_raises_wait_timeout():
    async def scenario():
        from rootbot.errors import WaitTimeoutError

        clock = FakeClock()
        bot, _api = wired_bot(clock=clock)
        ctx_holder = []

        @bot.command("survey")
        async def survey(ctx):
            ctx_holder.append(ctx)

        await bot.dispatch(msg("!survey"))
        ctx = ctx_holder[0]
        task = asyncio.ensure_future(ctx.ask("Your name?", timeout=10))
        await _pump()
        clock.advance(11)
        with pytest.raises(WaitTimeoutError):
            await task

    asyncio.run(scenario())


# --- T4.6: per-community settings + storage backends ---


def test_settings_defaults_are_byte_identical():
    async def scenario():
        bot, _api = wired_bot()
        from rootbot.community_settings import CommunitySettings

        assert bot.settings_for(CA) == CommunitySettings()
        assert bot.effective_prefix(CA) == "!"
        ran = []

        @bot.command("ping")
        async def ping(ctx):
            ran.append(True)

        assert await bot.dispatch(msg("!ping"))
        assert ran == [True]

    asyncio.run(scenario())


def test_settings_prefix_override_routes():
    async def scenario():
        bot, _api = wired_bot()
        from rootbot.community_settings import CommunitySettings

        bot.set_settings(CA, CommunitySettings(prefix="?"))
        ran = []

        @bot.command("ping")
        async def ping(ctx):
            ran.append(ctx.command)

        assert not await bot.dispatch(msg("!ping", mid="a"))  # global no longer routes
        assert await bot.dispatch(msg("?ping", mid="b"))
        assert ran == ["ping"]
        # The other community still uses the global prefix.
        assert await bot.dispatch(msg("!ping", mid="c", container=TB, community=CB))
        assert ran == ["ping", "ping"]

    asyncio.run(scenario())


def test_settings_disabled_command_refused_with_reply():
    async def scenario():
        bot, _api = wired_bot()
        from rootbot.community_settings import CommunitySettings

        bot.set_settings(CA, CommunitySettings(disabled_commands=frozenset({"ping"})))
        ran = []

        @bot.command("ping")
        async def ping(ctx):
            ran.append("ping")

        @bot.command("pong")
        async def pong(ctx):
            ran.append("pong")

        assert not await bot.dispatch(msg("!ping", mid="a"))
        assert ran == []
        assert replies(bot) == ["!ping is disabled in this community."]
        assert await bot.dispatch(msg("!pong", mid="b"))
        assert await bot.dispatch(msg("!ping", mid="c", container=TB, community=CB))
        assert ran == ["pong", "ping"]  # disabled only in CA

    asyncio.run(scenario())


def test_json_store_round_trip_and_corrupt_file(tmp_path, caplog):
    import logging

    from rootbot.community_settings import CommunitySettings, JsonSettingsStore

    path = tmp_path / "settings.json"
    store = JsonSettingsStore(str(path))
    wanted = CommunitySettings(
        prefix="?",
        disabled_commands=frozenset({"ping"}),
        disabled_plugins=frozenset({"music"}),
    )
    store.save(CA, wanted)
    fresh = JsonSettingsStore(str(path))
    assert fresh.load(CA) == wanted
    assert fresh.load(CB) == CommunitySettings()  # unknown community: defaults
    fresh.delete(CA)
    assert JsonSettingsStore(str(path)).load(CA) == CommunitySettings()

    path.write_text("{ this is not json", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="rootbot.settings"):
        broken = JsonSettingsStore(str(path))
        assert broken.load(CA) == CommunitySettings()  # defaults, no crash
    assert "corrupt" in caplog.text


def test_bot_with_settings_file_persists_across_instances(tmp_path):
    async def scenario():
        path = str(tmp_path / "settings.json")
        bot, _api = wired_bot(settings_file=path)
        from rootbot.community_settings import CommunitySettings

        bot.set_settings(CA, CommunitySettings(prefix="?"))
        bot2, _api2 = wired_bot(settings_file=path)
        assert bot2.effective_prefix(CA) == "?"

    asyncio.run(scenario())


# --- T4.7: built-in owner commands ---


def test_owner_commands_registered_only_with_owner():
    bot, _api = wired_bot(owner_id=OWNER)
    bot._ensure_owner_commands()
    assert "status" in bot.commands
    assert "shutdown" in bot.commands
    assert bot.commands["status"].owner_only
    # Phase 6 (T6.4): reload joins status/shutdown now that the
    # plugin system exists; Phase 4 pinned its absence until then.
    assert "reload" in bot.commands
    assert bot.commands["reload"].owner_only

    bot2, _api2 = wired_bot()
    bot2._ensure_owner_commands()
    assert "status" not in bot2.commands
    assert "shutdown" not in bot2.commands
    assert "reload" not in bot2.commands


def test_owner_status_refused_for_non_owner_and_replies_for_owner():
    async def scenario():
        bot, _api = wired_bot(owner_id=OWNER)
        bot._ensure_owner_commands()
        assert not await bot.dispatch(msg("!status", user=USER, mid="a"))
        assert replies(bot) == []  # owner gate refuses silently
        assert await bot.dispatch(msg("!status", user=OWNER, mid="b"))
        text = replies(bot)[-1]
        assert "rootbot 0.2.0" in text
        assert "uptime: not started" in text
        assert "communities: 2" in text
        assert "commands:" in text

    asyncio.run(scenario())


def test_owner_status_uptime_uses_clock():
    async def scenario():
        clock = FakeClock()
        bot, _api = wired_bot(clock=clock, owner_id=OWNER)
        bot._ensure_owner_commands()
        bot._started_at = clock.monotonic()
        clock.advance(125)
        await bot.dispatch(msg("!status", user=OWNER))
        assert "uptime: 125s" in replies(bot)[-1]

    asyncio.run(scenario())


def test_owner_shutdown_triggers_stop_path():
    async def scenario():
        bot, _api = wired_bot(owner_id=OWNER)
        bot._ensure_owner_commands()
        assert not await bot.dispatch(msg("!shutdown", user=USER, mid="a"))
        assert not bot._stop_requested
        assert await bot.dispatch(msg("!shutdown", user=OWNER, mid="b"))
        assert replies(bot) == ["Shutting down."]
        assert bot._stop_requested
        assert not bot.running

    asyncio.run(scenario())


def test_owner_commands_do_not_override_user_commands():
    bot, _api = wired_bot(owner_id=OWNER)

    @bot.command("status", brief="Mine")
    async def my_status(ctx):
        pass

    bot._ensure_owner_commands()
    assert bot.commands["status"].brief == "Mine"
