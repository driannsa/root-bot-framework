import asyncio
import io
import logging as stdlib_logging
import os
import sys
import types
import urllib.error

sys.modules.setdefault("livekit", types.ModuleType("livekit"))
sys.modules.setdefault("livekit.rtc", types.ModuleType("livekit.rtc"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# One check below imports the music example, which builds its
# Lavalink client from the environment at import time and
# refuses to start with no password configured (RB-E014).
os.environ.setdefault("LAVALINK_PASSWORD", "test-only-lavalink-password")

from rootbot.config import BotConfig, load_config
from rootbot.converters import convert, parse_duration, parse_int
from rootbot.core import wire
from rootbot.core.bot import Bot
from rootbot.core.cache import EntityCache
from rootbot.core.client import RetryPolicy, RootApi
from rootbot.core.models import Member, Role, User
from rootbot.errors import (
    APIError,
    AuthError,
    ConfigError,
    ConversionError,
    NotFoundError,
    TokenMissingError,
)
from rootbot.logging import RedactionFilter, redact, register_secret
from rootbot.middleware import logging_middleware, rate_limit_middleware
from rootbot.testing import (
    FakeClock,
    FakeRootApi,
    fake_channel,
    fake_community,
    fake_message,
    fake_voice_member,
)
from rootbot.text import split_message

CA = "aaaaaaaa-1111-4111-8111-111111111111"
TA = "aaaaaaaa-5555-4555-8555-555555555555"
VA = "aaaaaaaa-3333-4333-8333-333333333333"
USER = "cccccccc-7777-4777-8777-777777777777"
OWNER = "eeeeeeee-9999-4999-8999-999999999999"
BOTID = "dddddddd-8888-4888-8888-888888888888"

passed = []


def check(name, cond):
    assert cond, name
    passed.append(name)


def make_msg(content, user=USER, mid="m1"):
    return fake_message(mid, user, content, TA, CA)


def wired_bot(clock=None, **cfg_kwargs):
    api = FakeRootApi(
        self_id=BOTID,
        communities=[fake_community(CA, "Alpha")],
        channels={CA: [fake_channel(TA, "general", 1, CA)]},
    )
    cfg = BotConfig(community_id=CA, container_id=VA, **cfg_kwargs)
    bot = Bot(api=api, config=cfg, clock=clock)
    bot.communities = {CA: {"name": "Alpha", "channels": api.list_channels(CA)}}

    class StubWatcher:
        def __init__(self):
            self.sent = []

        def send(self, container_id, text):
            self.sent.append((container_id, text))
            return "sent-1"

    bot.watcher = StubWatcher()
    return bot, api


def test_converters():
    check("duration seconds bare", parse_duration("90") == 90.0)
    check("duration minutes", parse_duration("5m") == 300.0)
    check("duration hours", parse_duration("2h") == 7200.0)
    check("duration compound", parse_duration("1h30m") == 5400.0)
    check("duration mixed", parse_duration("1m15s") == 75.0)
    check("int ok", parse_int("42") == 42 and parse_int("-3") == -3)
    for bad in ("abc", "5x", "", "1h2x"):
        try:
            parse_duration(bad)
            check(f"duration rejects {bad!r}", False)
        except ConversionError:
            check(f"duration rejects {bad!r}", True)
    try:
        parse_int("4.5")
        check("int rejects float text", False)
    except ConversionError:
        check("int rejects float text", True)
    check("convert dispatch", convert("duration", "5m") == 300.0)
    try:
        convert("nope", "x")
        check("convert unknown kind raises", False)
    except ConversionError:
        check("convert unknown kind raises", True)


def test_ctx_converters_via_dispatch():
    bot, _api = wired_bot()
    seen = {}

    @bot.command("wait")
    async def wait(ctx):
        seen["seconds"] = ctx.arg_duration(0)
        seen["count"] = ctx.arg_int(1)

    asyncio.run(bot.dispatch(make_msg("!wait 5m 3")))
    check("ctx duration arg", seen.get("seconds") == 300.0)
    check("ctx int arg", seen.get("count") == 3)
    asyncio.run(bot.dispatch(make_msg("!wait soon 3", mid="m2")))
    replies = [t for _c, t in bot.watcher.sent]
    check(
        "conversion error replies politely",
        any(t.startswith("Invalid argument:") for t in replies),
    )


def test_middleware_order_and_veto():
    bot, _api = wired_bot()
    order = []

    async def mw1(ctx, nxt):
        order.append("mw1-in")
        result = await nxt()
        order.append("mw1-out")
        return result

    async def mw2(ctx, nxt):
        order.append("mw2-in")
        result = await nxt()
        order.append("mw2-out")
        return result

    bot.use(mw1)
    bot.use(mw2)

    @bot.command("go")
    async def go(ctx):
        order.append("handler")

    asyncio.run(bot.dispatch(make_msg("!go")))
    check(
        "middleware composes in order",
        order == ["mw1-in", "mw2-in", "handler", "mw2-out", "mw1-out"],
    )

    bot2, _ = wired_bot()

    async def blocker(ctx, nxt):
        return None

    bot2.use(blocker)
    ran = []

    @bot2.command("go")
    async def go2(ctx):
        ran.append(True)

    asyncio.run(bot2.dispatch(make_msg("!go")))
    check("middleware veto blocks handler", ran == [])


def test_rate_limit_middleware():
    clock = FakeClock()
    bot, _api = wired_bot()
    bot.use(rate_limit_middleware(limit=2, per_seconds=60, clock=clock))
    ran = []

    @bot.command("go")
    async def go(ctx):
        ran.append(clock())

    asyncio.run(bot.dispatch(make_msg("!go", mid="a")))
    asyncio.run(bot.dispatch(make_msg("!go", mid="b")))
    asyncio.run(bot.dispatch(make_msg("!go", mid="c")))
    check("rate limit allows up to limit", len(ran) == 2)
    clock.advance(61)
    asyncio.run(bot.dispatch(make_msg("!go", mid="d")))
    check("rate limit recovers after window", len(ran) == 3)


def test_cooldowns_with_fake_clock():
    clock = FakeClock()
    bot, _api = wired_bot(clock=clock, cooldown_reply="Slow down, {seconds}s.")
    ran = []

    @bot.command("spin", cooldown=30)
    async def spin(ctx):
        ran.append(clock())

    asyncio.run(bot.dispatch(make_msg("!spin", mid="a")))
    asyncio.run(bot.dispatch(make_msg("!spin", mid="b")))
    check("cooldown blocks second run", len(ran) == 1)
    replies = [t for _c, t in bot.watcher.sent]
    check("cooldown reply sent", any("Slow down" in t for t in replies))
    clock.advance(31)
    asyncio.run(bot.dispatch(make_msg("!spin", mid="c")))
    check("cooldown expires via fake clock", len(ran) == 2)
    asyncio.run(bot.dispatch(make_msg("!spin", user=OWNER, mid="d")))
    check("cooldown is per user", len(ran) == 3)


def test_auto_help():
    bot, _api = wired_bot()

    @bot.command("ping", brief="Check the bot is alive")
    async def ping(ctx):
        await ctx.reply("pong")

    @bot.command("echo", brief="Repeat text back", usage="<text>")
    async def echo(ctx):
        await ctx.reply(ctx.args)

    text = bot.help_text()
    check("help lists commands", "!ping" in text and "!echo" in text)
    check("help shows briefs", "Check the bot is alive" in text)
    check("help shows usage", "!echo <text>" in text)
    bot._ensure_help()
    check("auto help registered", "help" in bot.commands)
    asyncio.run(bot.dispatch(make_msg("!help")))
    replies = [t for _c, t in bot.watcher.sent]
    check(
        "auto help replies with generated text",
        replies and "Available commands:" in replies[-1],
    )


def test_musicbot_help_consistency():
    from examples.musicbot import musicbot

    bot = musicbot.ServeBot(FakeRootApi(), {"community_id": CA, "container_id": VA})
    names = set(bot.commands)
    expected = {
        "play",
        "pause",
        "resume",
        "skip",
        "stop",
        "queue",
        "np",
        "vol",
        "loop",
        "shuffle",
        "autoplay",
        "remove",
        "clear",
        "ping",
        "help",
    }
    check("musicbot registers 16 commands", names == expected)
    missing = [n for n in expected if f"!{n}" not in musicbot.HELP_TEXT]
    check("musicbot HELP_TEXT covers every command", missing == [])


def test_aliases():
    bot, _api = wired_bot()
    ran = []

    @bot.command("play", aliases=("p",))
    async def play(ctx):
        ran.append(ctx.command)

    asyncio.run(bot.dispatch(make_msg("!p song", mid="a")))
    asyncio.run(bot.dispatch(make_msg("!play song", mid="b")))
    check("alias dispatches", ran == ["p", "play"])
    check("alias maps to same command", bot.commands["p"] is bot.commands["play"])


def test_owner_only():
    bot, _api = wired_bot(owner_id=OWNER)
    ran = []

    @bot.command("admin", owner_only=True)
    async def admin(ctx):
        ran.append(ctx.author_id)

    asyncio.run(bot.dispatch(make_msg("!admin", user=USER, mid="a")))
    check("owner-only refuses non-owner", ran == [])
    asyncio.run(bot.dispatch(make_msg("!admin", user=OWNER, mid="b")))
    check("owner-only allows owner", ran == [OWNER])
    bot2, _ = wired_bot()

    @bot2.command("admin", owner_only=True)
    async def admin2(ctx):
        ran.append("bot2")

    asyncio.run(bot2.dispatch(make_msg("!admin", user=OWNER, mid="c")))
    check("owner-only refuses all when no owner configured", "bot2" not in ran)


def test_logging_redaction():
    check(
        "redact strips bearer token",
        redact("Authorization: Bearer abcDEF123._-xyz") == "Authorization: Bearer ***",
    )
    register_secret("s3cr3t-value")
    check(
        "redact strips registered secret",
        redact("key is s3cr3t-value ok") == "key is *** ok",
    )
    record = stdlib_logging.LogRecord(
        "rootbot.client",
        stdlib_logging.INFO,
        __file__,
        1,
        "token Bearer abcDEF123._-xyz end",
        (),
        None,
    )
    stream = io.StringIO()
    handler = stdlib_logging.StreamHandler(stream)
    handler.setFormatter(stdlib_logging.Formatter("%(message)s"))
    handler.addFilter(RedactionFilter())
    handler.handle(record)
    out = stream.getvalue()
    check(
        "filter scrubs emitted record", "abcDEF123" not in out and "Bearer ***" in out
    )


def _http_error(code):
    return urllib.error.HTTPError("https://api.rootapp.com", code, "err", {}, None)


class _FakeResponse:
    def __init__(self, body):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_client_retries():
    import rootbot.core.client as client_module

    body = wire.grpc_frame(b"payload")
    attempts = {"n": 0}
    sleeps = []

    def flaky(req, timeout=None):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise urllib.error.URLError("connection reset")
        return _FakeResponse(body)

    orig = client_module.urllib.request.urlopen
    client_module.urllib.request.urlopen = flaky
    try:
        api = RootApi("tok", sleep=sleeps.append, rand=lambda: 0.5)
        out = api.call("Svc", "Method", b"")
    finally:
        client_module.urllib.request.urlopen = orig
    check("retry eventually succeeds", out == b"payload")
    check("retry took 3 attempts", attempts["n"] == 3)
    check("retry slept with backoff", len(sleeps) == 2 and sleeps[0] > 0)

    calls = {"n": 0}

    def unauthorized(req, timeout=None):
        calls["n"] += 1
        raise _http_error(401)

    client_module.urllib.request.urlopen = unauthorized
    try:
        api = RootApi("tok", sleep=lambda s: None)
        try:
            api.call("Svc", "Method", b"")
            check("401 raises AuthError", False)
        except AuthError:
            check("401 raises AuthError", True)
    finally:
        client_module.urllib.request.urlopen = orig
    check("401 not retried", calls["n"] == 1)

    calls2 = {"n": 0}

    def unavailable(req, timeout=None):
        calls2["n"] += 1
        raise _http_error(503)

    client_module.urllib.request.urlopen = unavailable
    try:
        api = RootApi("tok", retry=RetryPolicy(max_attempts=3), sleep=lambda s: None)
        try:
            api.call("Svc", "Method", b"")
            check("503 exhausts into APIError", False)
        except APIError as e:
            check("503 exhausts into APIError", e.status == 503)
    finally:
        client_module.urllib.request.urlopen = orig
    check("503 retried up to bound", calls2["n"] == 3)

    def missing(req, timeout=None):
        raise _http_error(404)

    client_module.urllib.request.urlopen = missing
    try:
        api = RootApi("tok", sleep=lambda s: None)
        try:
            api.call("Svc", "Method", b"")
            check("404 raises NotFoundError", False)
        except NotFoundError:
            check("404 raises NotFoundError", True)
    finally:
        client_module.urllib.request.urlopen = orig


def test_entity_cache():
    cache = EntityCache(maxsize=2)
    cache.put_user(User(id="u1"))
    cache.put_user(User(id="u2"))
    check("cache stores", cache.get_user("u1") is not None)
    cache.put_user(User(id="u3"))
    check("cache evicts oldest beyond bound", cache.get_user("u2") is None)
    check("cache keeps recent", cache.get_user("u3") is not None)
    check("cache length bounded", len(cache) <= 2)
    cache.put_member(Member(user_id="u1", community_id=CA, name="Ann"))
    member = cache.get_member(CA, "u1")
    check("cache member roundtrip", member is not None and member.name == "Ann")
    role = Role(id="r1", name="mod", community_id=CA)
    check("role model fields", role.name == "mod" and role["community_id"] == CA)


def test_bot_cache_and_fetch_fallback():
    bot, api = wired_bot()
    bot.discover()
    found = bot.get_channel(TA)
    check("bot get_channel from discovery", found is not None and found.id == TA)
    comm = bot.get_community(CA)
    check("bot get_community", comm is not None and comm.name == "Alpha")
    bot.cache.clear()
    bot.communities = {}
    fetched = asyncio.run(bot.fetch_channel(CA, TA))
    check("fetch_channel falls back to api", fetched is not None and fetched.id == TA)
    check("fetch_channel caches result", bot.cache.get_channel(TA) is not None)
    missing = asyncio.run(bot.fetch_channel(CA, "nope"))
    check("fetch_channel miss returns None", missing is None)


def test_unknown_fields_tolerated():
    def packet(cid, name):
        base = wire.field_bytes(3, wire.guid_message(cid)) + wire.field_bytes(
            6, name.encode()
        )
        return base + wire.field_varint(99, 7) + wire.field_bytes(120, b"future")

    resp = wire.field_bytes(10, wire.field_bytes(10, packet(CA, "Alpha")))
    resp += wire.field_varint(77, 1)
    api = RootApi("x")
    api.call = lambda service, method, payload: resp
    comms = api.list_communities()
    check(
        "unknown fields ignored in ListMine",
        len(comms) == 1 and comms[0].id == CA and comms[0].name == "Alpha",
    )
    msg_pkt = (
        wire.field_bytes(5, wire.guid_message(USER))
        + wire.field_bytes(6, wire.guid_message(TA))
        + wire.field_bytes(10, "!ping".encode())
        + wire.field_bytes(88, b"brand new field")
        + wire.field_varint(91, 3)
    )
    list_resp = wire.field_bytes(5, wire.field_bytes(11, msg_pkt))
    api.call = lambda service, method, payload: list_resp
    msgs = api.list_messages(TA, CA)
    check(
        "unknown fields ignored in MessagePacket",
        len(msgs) == 1 and msgs[0].content == "!ping",
    )


def test_split_message():
    check("split short unchanged", split_message("hello", 2000) == ["hello"])
    check("split empty", split_message("", 100) == [])
    text = "word " * 600
    chunks = split_message(text.strip(), 100)
    check("split respects limit", all(len(c) <= 100 for c in chunks))
    check("split keeps all words", " ".join(chunks).split() == text.split())
    lines = "\n".join(f"line {i} " + "x" * 40 for i in range(10))
    chunks = split_message(lines, 120)
    check("split prefers newlines", all(len(c) <= 120 for c in chunks))
    check(
        "split newline chunks are whole lines",
        all(set(c.split("\n")) <= set(lines.split("\n")) for c in chunks),
    )
    hard = split_message("x" * 250, 100)
    check("split hard-cuts long words", [len(c) for c in hard] == [100, 100, 50])


def test_say_splits_long_replies():
    bot, _api = wired_bot()
    bot.config.message_limit = 100
    long_text = "word " * 60
    asyncio.run(bot.say(TA, long_text.strip()))
    sent = [t for _c, t in bot.watcher.sent]
    check("say splits into multiple sends", len(sent) > 1)
    check("say chunks within limit", all(len(t) <= 100 for t in sent))


def test_fake_api_end_to_end():
    api = FakeRootApi(
        self_id=BOTID,
        communities=[fake_community(CA, "Alpha")],
        channels={CA: [fake_channel(TA, "general", 1, CA)]},
    )
    bot = Bot(api=api, config=BotConfig(community_id=CA, container_id=VA))

    @bot.command("ping")
    async def ping(ctx):
        await ctx.reply("pong")

    async def go():
        bot.communities, _src = bot.discover()
        from rootbot.core.chat import ChatWatcher

        bot.watcher = ChatWatcher(api, bot.container_map(), BOTID)
        bot.watcher.prime()
        api.add_message(make_msg("!ping", mid="u1"))
        fresh = bot.watcher.poll_all()
        for message in fresh:
            await bot.dispatch(message)

    asyncio.run(go())
    texts = [t for _c, _cm, t in api.sent]
    check("fake api end-to-end ping pong", texts == ["pong"])
    cached_user = bot.cache.get_user(USER)
    check("dispatch caches author", cached_user is not None)


def test_presence_events():
    api = FakeRootApi(
        self_id=BOTID,
        communities=[fake_community(CA, "Alpha")],
        channels={CA: [fake_channel(VA, "voice", 4, CA)]},
    )
    bot = Bot(api=api, config=BotConfig(community_id=CA, container_id=VA))
    bot.self_id = BOTID
    bot.communities = {CA: {"name": "Alpha", "channels": api.list_channels(CA)}}
    first = asyncio.run(bot.poll_presence_once())
    check("presence first poll only primes", first == [])
    api.set_presence(CA, VA, [fake_voice_member(USER, VA, CA)])
    events = asyncio.run(bot.poll_presence_once())
    check(
        "presence join detected",
        len(events) == 1
        and events[0][0] == "on_voice_join"
        and events[0][1].user_id == USER,
    )
    api.set_presence(CA, VA, [])
    events = asyncio.run(bot.poll_presence_once())
    check(
        "presence leave detected",
        len(events) == 1 and events[0][0] == "on_voice_leave",
    )


def test_config_validation():
    try:
        BotConfig(prefix="").validate()
        check("config rejects empty prefix", False)
    except ConfigError:
        check("config rejects empty prefix", True)
    try:
        BotConfig(poll_seconds=0).validate()
        check("config rejects zero poll", False)
    except ConfigError:
        check("config rejects zero poll", True)
    os.environ["ROOT_TOKEN"] = "tok-for-test"
    os.environ["ROOTBOT_OWNER_ID"] = OWNER
    try:
        cfg = load_config()
    finally:
        del os.environ["ROOT_TOKEN"]
        del os.environ["ROOTBOT_OWNER_ID"]
    check("load_config reads owner env", cfg.owner_id == OWNER)
    check("load_config token from env", cfg.token == "tok-for-test")
    try:
        from rootbot.config import load_token

        load_token(env_file="/nonexistent/.env")
        check("missing token raises clearly", False)
    except TokenMissingError as e:
        check("missing token raises clearly", "ROOT_TOKEN" in str(e))


def test_handler_isolation_still_works():
    bot, _api = wired_bot(error_reply="Something broke.")

    @bot.command("boom")
    async def boom(ctx):
        raise RuntimeError("kaput")

    @bot.command("fine")
    async def fine(ctx):
        await ctx.reply("ok")

    asyncio.run(bot.dispatch(make_msg("!boom", mid="a")))
    asyncio.run(bot.dispatch(make_msg("!fine", mid="b")))
    replies = [t for _c, t in bot.watcher.sent]
    check("handler error gets error reply", "Something broke." in replies)
    check("loop survives handler error", "ok" in replies)


def test_logging_middleware_runs():
    bot, _api = wired_bot()
    bot.use(logging_middleware())
    ran = []

    @bot.command("go")
    async def go(ctx):
        ran.append(True)

    asyncio.run(bot.dispatch(make_msg("!go")))
    check("logging middleware passes through", ran == [True])


def main():
    test_converters()
    test_ctx_converters_via_dispatch()
    test_middleware_order_and_veto()
    test_rate_limit_middleware()
    test_cooldowns_with_fake_clock()
    test_auto_help()
    test_musicbot_help_consistency()
    test_aliases()
    test_owner_only()
    test_logging_redaction()
    test_client_retries()
    test_entity_cache()
    test_bot_cache_and_fetch_fallback()
    test_unknown_fields_tolerated()
    test_split_message()
    test_say_splits_long_replies()
    test_fake_api_end_to_end()
    test_presence_events()
    test_config_validation()
    test_handler_isolation_still_works()
    test_logging_middleware_runs()
    print(f"ALL {len(passed)} checks passed")


if __name__ == "__main__":
    main()
