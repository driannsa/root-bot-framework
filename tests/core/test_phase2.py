"""Phase 2 tests: payload models, validated config, error model, frozen models.

Covers hardening plan T2.1-T2.4 (Standards section 1). These are native
pytest tests; the standalone suites keep their own check counts.
"""

import dataclasses
import json
import logging
import os
import sys
import types
import urllib.error

import pytest

sys.modules.setdefault("livekit", types.ModuleType("livekit"))
sys.modules.setdefault("livekit.rtc", types.ModuleType("livekit.rtc"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import rootbot.adapters.root.client as client_module
from rootbot.adapters.root import wire
from rootbot.adapters.root.client import RootApi, _parse_message
from rootbot.config import BotConfig, SecretStr, load_config, load_token
from rootbot.core.models import Channel, Message
from rootbot.errors import (
    APIError,
    ConfigError,
    ConversionError,
    NetworkError,
    ProtocolError,
    RateLimitError,
    RootBotError,
)

CA = "aaaaaaaa-1111-4111-8111-111111111111"
TA = "aaaaaaaa-5555-4555-8555-555555555555"
USER = "cccccccc-7777-4777-8777-777777777777"


def _msg_packet(content=b"hello", extra=b""):
    pkt = wire.field_bytes(5, wire.guid_message(USER)) + wire.field_bytes(
        6, wire.guid_message(TA)
    )
    if content is not None:
        pkt += wire.field_bytes(10, content)
    return pkt + extra


# --- T2.1: typed payload models at the adapter boundary ---


def test_payload_extra_fields_ignored():
    pkt = _msg_packet(extra=wire.field_varint(99, 7) + wire.field_bytes(120, b"x"))
    msg = _parse_message(pkt, TA)
    assert msg is not None
    assert msg.content == "hello"
    assert msg.user_id == USER
    assert msg.container_id == TA


def test_payload_missing_optional_field():
    msg = _parse_message(_msg_packet(content=None), TA)
    assert msg is not None
    assert msg.content is None


def test_unknown_payload_skipped_and_logged_once(caplog):
    unknown = wire.field_varint(77, 1) + wire.field_bytes(78, b"future-event")
    resp = wire.field_bytes(5, wire.field_bytes(11, unknown))
    api = RootApi("tok")
    api.call = lambda service, method, payload: resp  # type: ignore[method-assign]
    client_module._skipped_payload_kinds.clear()
    with caplog.at_level(logging.DEBUG, logger="rootbot.client"):
        assert api.list_messages(TA, CA) == []
        assert api.list_messages(TA, CA) == []
    skipped = [r for r in caplog.records if "skipping unrecognised" in r.message]
    assert len(skipped) == 1


def test_core_modules_do_not_import_wire():
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent.parent
    for rel in ("src/rootbot/core/bot.py", "examples/echobot/echobot.py"):
        tree = ast.parse((root / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.ImportFrom) and node.module:
                names.append(node.module)
            elif isinstance(node, ast.Import):
                names.extend(a.name for a in node.names)
            wire_names = (
                "rootbot.wire",
                "rootbot.core.wire",
                "rootbot.adapters.root.wire",
                "wire",
            )
            assert not any(n in wire_names for n in names), rel


# --- T2.2: typed, validated configuration ---


def test_secret_str_masked():
    secret = SecretStr("hunter2-token")
    assert secret.reveal() == "hunter2-token"
    assert "hunter2" not in repr(secret)
    assert "hunter2" not in str(secret)
    assert secret == "hunter2-token"
    assert secret == SecretStr("hunter2-token")
    assert secret != "other"


def test_botconfig_token_wrapped_and_masked():
    cfg = BotConfig(token="tok-abc-123")
    assert isinstance(cfg.token, SecretStr)
    assert cfg.token.reveal() == "tok-abc-123"
    assert "tok-abc-123" not in repr(cfg)
    assert "tok-abc-123" not in str(cfg)


def test_config_wrong_types_named():
    with pytest.raises(ConfigError, match="token"):
        BotConfig(token=123).validate()  # type: ignore[arg-type]
    with pytest.raises(ConfigError, match="poll_seconds"):
        BotConfig(poll_seconds="fast").validate()  # type: ignore[arg-type]
    with pytest.raises(ConfigError, match="message_limit"):
        BotConfig(message_limit="big").validate()  # type: ignore[arg-type]
    with pytest.raises(ConfigError, match="auto_help"):
        BotConfig(auto_help="yes").validate()  # type: ignore[arg-type]


def test_load_config_unknown_key_goes_to_extra(tmp_path, monkeypatch):
    monkeypatch.setenv("ROOT_TOKEN", "tok-for-phase2")
    path = tmp_path / "cfg.json"
    path.write_text(json.dumps({"prefix": "?", "future_option": 42}))
    cfg = load_config(json_file=str(path))
    assert cfg.prefix == "?"
    assert cfg.extra == {"future_option": 42}


def test_load_config_wrong_type_in_file_named(tmp_path, monkeypatch):
    monkeypatch.setenv("ROOT_TOKEN", "tok-for-phase2")
    path = tmp_path / "cfg.json"
    path.write_text(json.dumps({"poll_seconds": "fast"}))
    with pytest.raises(ConfigError, match="poll_seconds"):
        load_config(json_file=str(path))


def test_load_config_repr_hides_token(monkeypatch):
    monkeypatch.setenv("ROOT_TOKEN", "tok-super-secret")
    cfg = load_config()
    assert "tok-super-secret" not in repr(cfg)
    assert "tok-super-secret" not in str(cfg)


def test_load_token_still_returns_str(monkeypatch):
    monkeypatch.setenv("ROOT_TOKEN", "plain-token")
    token = load_token()
    assert type(token) is str
    assert token == "plain-token"


# --- T2.3: error model ---


def test_error_audience_split():
    assert RootBotError.user_facing is False
    assert ConversionError.user_facing is True
    for cls in (APIError, RateLimitError, NetworkError, ProtocolError):
        assert cls.user_facing is False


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


def _with_urlopen(monkeypatch, fn):
    monkeypatch.setattr(client_module.urllib.request, "urlopen", fn)


def test_429_exhausts_into_rate_limit_error(monkeypatch):
    calls = {"n": 0}

    def limited(req, timeout=None):
        calls["n"] += 1
        raise _http_error(429)

    _with_urlopen(monkeypatch, limited)
    api = RootApi("tok", sleep=lambda s: None)
    with pytest.raises(RateLimitError) as excinfo:
        api.call("Svc", "Method", b"")
    assert isinstance(excinfo.value, APIError)
    assert excinfo.value.status == 429
    assert excinfo.value.__cause__ is not None
    assert calls["n"] == 3


def test_transport_failure_exhausts_into_network_error(monkeypatch):
    def down(req, timeout=None):
        raise urllib.error.URLError("connection reset")

    _with_urlopen(monkeypatch, down)
    api = RootApi("tok", sleep=lambda s: None)
    with pytest.raises(NetworkError) as excinfo:
        api.call("Svc", "Method", b"")
    assert isinstance(excinfo.value, APIError)
    assert excinfo.value.__cause__ is not None


def test_undecodable_response_is_protocol_error(monkeypatch):
    _with_urlopen(monkeypatch, lambda req, timeout=None: _FakeResponse(b"\xff" * 9))
    api = RootApi("tok", sleep=lambda s: None)
    with pytest.raises(ProtocolError) as excinfo:
        api.call("Svc", "Method", b"")
    assert isinstance(excinfo.value, RootBotError)


# --- T2.4: immutability ---


def test_models_are_frozen():
    msg = Message(id="m1", content="hi")
    with pytest.raises(dataclasses.FrozenInstanceError):
        msg.content = "changed"  # type: ignore[misc]
    channel = Channel(id="c1")
    with pytest.raises(dataclasses.FrozenInstanceError):
        channel.name = "changed"  # type: ignore[misc]


def test_frozen_models_keep_dict_bridge():
    msg = Message(id="m1", content="hi")
    assert msg["content"] == "hi"
    assert msg.get("missing", "dflt") == "dflt"
    assert msg.to_dict()["id"] == "m1"
    parsed = Message.from_dict({"id": "m2", "content": "yo", "future": 1})
    assert parsed.content == "yo"
