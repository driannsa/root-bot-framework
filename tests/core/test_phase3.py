"""Phase 3 tests: reliability and the Root adapter.

Covers hardening plan T3.1-T3.8 (Standards sections 7, 8, 21, 23).
Time is controlled with FakeClock everywhere; asyncio.sleep
calls are sleep(0) yields that let woken tasks run, plus
real-time predicate waits where a worker thread must run.
Fake tokens are built by concatenation so no credential-shaped
literal appears in the file.
"""

import asyncio
import io
import json
import logging
import os
import sys
import time
import types
import urllib.error

import pytest

sys.modules.setdefault("livekit", types.ModuleType("livekit"))
sys.modules.setdefault("livekit.rtc", types.ModuleType("livekit.rtc"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import rootbot.adapters.root.client as client_module
import rootbot.config as config_module
from rootbot.adapters.root import wire
from rootbot.adapters.root.client import RetryPolicy, RootApi
from rootbot.clock import CallableClock, SystemClock
from rootbot.config import BotConfig
from rootbot.core.bot import Bot
from rootbot.errors import AuthError, NetworkError, TokenMissingError
from rootbot.logging import RedactingFormatter, register_secret
from rootbot.testing import (
    FakeClock,
    FakeRootApi,
    fake_channel,
    fake_community,
    load_payload_fixture,
)

CA = "aaaaaaaa-1111-4111-8111-111111111111"
TA = "aaaaaaaa-5555-4555-8555-555555555555"
VA = "aaaaaaaa-3333-4333-8333-333333333333"
USER = "cccccccc-7777-4777-8777-777777777777"
BOTID = "dddddddd-8888-4888-8888-888888888888"

FAKE_TOKEN = "tok" + "-phase3-" + "fixture"


async def _pump(times=6):
    for _ in range(times):
        await asyncio.sleep(0)


async def _wait_for(predicate, budget=10.0):
    """Wait until predicate() holds, in real time.

    Poll cycles now complete in a worker thread, so a fixed
    number of sleep(0) pumps can spin past before the thread is
    scheduled on a loaded runner (CI proved a few hundred pumps
    too few). Waiting on the condition itself is the reliable
    signal; the bot's FakeClock is not advanced by this wait.
    """
    deadline = time.monotonic() + budget
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError(f"condition not met within {budget:.0f}s")
        await asyncio.sleep(0.002)


def _wired(clock, **cfg_kwargs):
    api = FakeRootApi(
        self_id=BOTID,
        communities=[fake_community(CA, "Alpha")],
        channels={CA: [fake_channel(TA, "general", 1, CA)]},
    )
    cfg = BotConfig(community_id=CA, container_id=VA, **cfg_kwargs)
    return Bot(api=api, config=cfg, clock=clock), api


# --- T3.1: the Clock and FakeClock ---


def test_fake_clock_sleep_waits_for_advance():
    async def scenario():
        clock = FakeClock()
        done = []

        async def sleeper():
            await clock.sleep(10)
            done.append(clock.monotonic())

        task = asyncio.ensure_future(sleeper())
        await _pump()
        assert done == []
        clock.advance(9)
        await _pump()
        assert done == []
        clock.advance(1)
        await _pump()
        assert done == [1010.0]
        await task

    asyncio.run(scenario())


def test_fake_clock_sleep_is_cancellable():
    async def scenario():
        clock = FakeClock()
        task = asyncio.ensure_future(clock.sleep(60))
        await _pump()
        assert len(clock._waiters) == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert clock._waiters == []

    asyncio.run(scenario())


def test_system_clock_and_callable_adapter():
    async def scenario():
        clock = SystemClock()
        before = clock.monotonic()
        await clock.sleep(0)
        assert clock.monotonic() >= before
        legacy = CallableClock(lambda: 42.5)
        assert legacy.monotonic() == 42.5
        await legacy.sleep(0)

    asyncio.run(scenario())


def test_bot_accepts_bare_callable_clock():
    bot, _api = _wired(FakeClock())
    legacy, _api2 = _wired(lambda: 1234.0)
    assert bot._now() == 1000.0
    assert legacy._now() == 1234.0
    assert isinstance(legacy.clock, CallableClock)


# --- T3.4 + T3.6: supervised loops, shutdown, health ---


def test_start_polls_on_fake_clock_and_stops_cleanly():
    async def scenario():
        clock = FakeClock()
        bot, _api = _wired(clock, poll_seconds=2.0, rescan_seconds=0)
        assert bot.health().running is False
        assert bot.health().last_poll_age is None
        assert bot.health().healthy is False
        task = asyncio.ensure_future(bot.start())
        await _wait_for(lambda: bot._last_poll_at is not None)
        assert bot.running is True
        health = bot.health()
        assert health.last_poll_age == 0.0
        assert health.healthy is True
        # Advance only once the loop is parked in its FakeClock
        # sleep: an advance that lands before the sleep registers
        # is spent without waking the loop.
        await _wait_for(lambda: len(clock._waiters) > 0)
        clock.advance(2)
        await _wait_for(lambda: bot._last_poll_at == 1002.0)
        assert bot._last_poll_at == 1002.0
        bot.stop()
        await asyncio.wait_for(task, timeout=5)
        assert bot.running is False
        assert bot.watcher is not None
        assert bot.watcher.closed is True
        leftovers = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        assert leftovers == []

    asyncio.run(scenario())


def test_cancel_mid_poll_cleans_up():
    async def scenario():
        clock = FakeClock()
        bot, _api = _wired(clock, poll_seconds=2.0, rescan_seconds=0)
        task = asyncio.ensure_future(bot.start())
        await _pump()
        assert bot.running is True
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert bot.running is False
        assert bot.watcher is not None
        assert bot.watcher.closed is True
        leftovers = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        assert leftovers == []

    asyncio.run(scenario())


def test_health_goes_stale():
    clock = FakeClock()
    bot, _api = _wired(clock, poll_seconds=2.0)
    bot.running = True
    bot._last_poll_at = clock.monotonic()
    assert bot.health().healthy is True
    clock.advance(7)
    health = bot.health()
    assert health.last_poll_age == 7.0
    assert health.healthy is False


def test_signal_handlers_install_and_remove():
    async def scenario():
        bot, _api = _wired(FakeClock())
        bot._install_signal_handlers()
        bot._remove_signal_handlers()
        assert bot._signal_loop is None

    asyncio.run(scenario())


def test_run_startup_failure_exits_nonzero(monkeypatch, capsys):
    def no_token(env_file=None):
        raise TokenMissingError("ROOT_TOKEN is not set")

    monkeypatch.setattr(config_module, "load_token", no_token)
    bot = Bot(config=BotConfig())
    with pytest.raises(SystemExit) as excinfo:
        bot.run()
    assert excinfo.value.code == 1
    assert "cannot start" in capsys.readouterr().err


# --- T3.5: bounded send queue ---


class _StubWatcher:
    def __init__(self):
        self.sent = []

    def send(self, container_id, text):
        self.sent.append((container_id, text))
        return "sent-1"


def test_say_direct_mode_returns_message_id():
    async def scenario():
        bot, _api = _wired(FakeClock())
        bot.watcher = _StubWatcher()
        assert await bot.say(TA, "hello") == "sent-1"
        assert bot.watcher.sent == [(TA, "hello")]

    asyncio.run(scenario())


def test_say_queue_full_drops_with_warning(caplog):
    async def scenario():
        bot, _api = _wired(FakeClock(), send_queue_size=1)
        stub = _StubWatcher()
        bot.watcher = stub
        bot._send_queue = asyncio.Queue(maxsize=1)
        assert await bot.say(TA, "first") is None
        with caplog.at_level(logging.WARNING, logger="rootbot.bot"):
            assert await bot.say(TA, "second") is None
        assert bot._send_dropped == 1
        assert "send queue full" in caplog.text
        consumer = asyncio.ensure_future(bot._send_loop())
        await _pump()
        consumer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await consumer
        assert stub.sent == [(TA, "first")]

    asyncio.run(scenario())


# --- T3.2/T3.3: retries, server delays, timeouts ---


def _http_error(code, headers=None):
    return urllib.error.HTTPError(
        "https://api.rootapp.com", code, "err", headers or {}, None
    )


class _FakeResponse:
    def __init__(self, body):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _with_urlopen(monkeypatch, fn):
    monkeypatch.setattr(client_module.urllib.request, "urlopen", fn)


def test_backoff_is_full_jitter():
    policy = RetryPolicy(base_delay=1.0, max_delay=60.0)
    assert policy.delay_for(1, rand=lambda: 0.5) == 0.5
    assert policy.delay_for(3, rand=lambda: 0.25) == 1.0
    assert policy.delay_for(20, rand=lambda: 0.5) == 30.0


def test_retry_after_header_is_honoured(monkeypatch):
    sleeps = []
    calls = {"n": 0}

    def limited(req, timeout=None):
        calls["n"] += 1
        if calls["n"] < 3:
            raise _http_error(429, {"Retry-After": "7"})
        return _FakeResponse(wire.grpc_frame(b"ok"))

    _with_urlopen(monkeypatch, limited)
    api = RootApi("tok", sleep=sleeps.append, rand=lambda: 0.5)
    assert api.call("Svc", "Method", b"") == b"ok"
    assert sleeps == [7.0, 7.0]


def test_429_without_header_falls_back_to_backoff(monkeypatch):
    sleeps = []

    def limited(req, timeout=None):
        raise _http_error(429)

    _with_urlopen(monkeypatch, limited)
    api = RootApi("tok", sleep=sleeps.append, rand=lambda: 0.5)
    from rootbot.errors import RateLimitError

    with pytest.raises(RateLimitError):
        api.call("Svc", "Method", b"")
    assert sleeps == [0.25, 0.5]


def test_auth_error_logs_token_rejected_and_stops(monkeypatch, caplog):
    calls = {"n": 0}

    def unauthorized(req, timeout=None):
        calls["n"] += 1
        raise _http_error(401)

    _with_urlopen(monkeypatch, unauthorized)
    api = RootApi(FAKE_TOKEN, sleep=lambda s: None)
    with (
        caplog.at_level(logging.ERROR, logger="rootbot.client"),
        pytest.raises(AuthError),
    ):
        api.call("Svc", "Method", b"")
    assert calls["n"] == 1
    # "rejected, not retrying" survives redaction; the word "token" may
    # not when a short fixture secret happens to be a substring of it.
    assert "rejected, not retrying" in caplog.text


def test_hanging_transport_surfaces_as_network_error(monkeypatch):
    sleeps = []

    def hanging(req, timeout=None):
        raise TimeoutError("read operation timed out")

    _with_urlopen(monkeypatch, hanging)
    api = RootApi("tok", sleep=sleeps.append)
    with pytest.raises(NetworkError) as excinfo:
        api.call("Svc", "Method", b"")
    assert excinfo.value.__cause__ is not None
    assert len(sleeps) == 2


def test_request_timeout_comes_from_config(monkeypatch):
    seen = {}

    def capture(req, timeout=None):
        seen["timeout"] = timeout
        return _FakeResponse(wire.grpc_frame(b""))

    _with_urlopen(monkeypatch, capture)
    api = RootApi("tok", timeout=12.5)
    api.call("Svc", "Method", b"")
    assert seen["timeout"] == 12.5
    bot, _api = _wired(FakeClock(), request_timeout=9.0)
    assert bot.config.request_timeout == 9.0


# --- T3.7: record and replay ---


def _message_response():
    pkt = (
        wire.field_bytes(5, wire.guid_message(USER))
        + wire.field_bytes(6, wire.guid_message(TA))
        + wire.field_bytes(10, b"hello")
    )
    inner = wire.field_bytes(11, pkt)
    return wire.field_bytes(5, inner)


def test_record_and_replay_round_trip(tmp_path, monkeypatch):
    body = wire.grpc_frame(_message_response())
    _with_urlopen(monkeypatch, lambda req, timeout=None: _FakeResponse(body))
    api = RootApi(FAKE_TOKEN, record_dir=str(tmp_path), sleep=lambda s: None)
    messages = api.list_messages(TA, CA)
    assert [m.content for m in messages] == ["hello"]

    files = sorted(tmp_path.glob("*.json"))
    assert len(files) == 1
    raw = files[0].read_text()
    assert FAKE_TOKEN not in raw
    fixture = load_payload_fixture(str(files[0]))
    assert fixture["service"] == "v2.MessageGrpcService"
    assert fixture["method"] == "List"
    assert fixture["error"] is None

    _with_urlopen(
        monkeypatch, lambda req, timeout=None: _FakeResponse(fixture["response"])
    )
    replayed = RootApi(FAKE_TOKEN, sleep=lambda s: None).list_messages(TA, CA)
    assert [m.content for m in replayed] == ["hello"]
    assert replayed[0].user_id == USER


def test_recording_scrubs_token_bytes_from_payloads(tmp_path, monkeypatch):
    _with_urlopen(
        monkeypatch, lambda req, timeout=None: _FakeResponse(wire.grpc_frame(b""))
    )
    api = RootApi(FAKE_TOKEN, record_dir=str(tmp_path), sleep=lambda s: None)
    payload = b"prefix-" + FAKE_TOKEN.encode() + b"-suffix"
    api.call("Svc", "Method", payload)
    files = sorted(tmp_path.glob("*.json"))
    assert len(files) == 1
    assert FAKE_TOKEN not in files[0].read_text()
    fixture = load_payload_fixture(str(files[0]))
    assert fixture["request"] == b"prefix-" + b"***" + b"-suffix"


def test_recording_is_off_by_default(tmp_path, monkeypatch):
    _with_urlopen(
        monkeypatch, lambda req, timeout=None: _FakeResponse(wire.grpc_frame(b""))
    )
    api = RootApi(FAKE_TOKEN, sleep=lambda s: None)
    api.call("Svc", "Method", b"")
    assert list(tmp_path.glob("*.json")) == []
    fixture = {"version": 2}
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(fixture))
    with pytest.raises(ValueError, match="version-1"):
        load_payload_fixture(str(bad))


# --- T3.8: token safety in final formatted logs ---


def test_redacting_formatter_covers_tracebacks():
    register_secret(FAKE_TOKEN)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(RedactingFormatter("%(message)s"))
    logger = logging.getLogger("rootbot.test.phase3")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.INFO)
    try:
        raise RuntimeError(f"upstream said no for {FAKE_TOKEN}")
    except RuntimeError:
        logger.exception("call failed for %s", FAKE_TOKEN)
    out = stream.getvalue()
    assert FAKE_TOKEN not in out
    assert "***" in out
    assert "call failed" in out


def test_bot_logs_never_contain_the_token():
    async def scenario():
        api = FakeRootApi(
            self_id=BOTID,
            communities=[fake_community(CA, "Alpha")],
            channels={CA: [fake_channel(TA, "general", 1, CA)]},
        )
        # Bot(token=...) registers the token as a log secret itself.
        bot = Bot(
            token=FAKE_TOKEN,
            api=api,
            config=BotConfig(community_id=CA, container_id=VA),
            clock=FakeClock(),
        )
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(RedactingFormatter("%(message)s"))
        bot_logger = logging.getLogger("rootbot.bot")
        bot_logger.addHandler(handler)
        try:

            @bot.command("boom")
            async def boom(ctx):
                raise RuntimeError(f"handler died with {FAKE_TOKEN}")

            from rootbot.testing import fake_message

            await bot.dispatch(fake_message("m1", USER, "!boom", TA, CA, user_name="U"))
        finally:
            bot_logger.removeHandler(handler)
        return stream.getvalue(), bot

    out, bot = asyncio.run(scenario())
    assert FAKE_TOKEN not in out
    assert "boom" in out
    assert FAKE_TOKEN not in repr(bot.config)
