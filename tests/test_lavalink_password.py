"""Lavalink password configuration: no default password file.

The Lavalink client used to default its password file to a
baked-in path on one deployment and to resolve silently to an
empty password when nothing was found. There is no default
path any more: a password comes from an explicit constructor
value, the LAVALINK_PASSWORD environment variable, or an
explicitly configured password file (constructor argument or
LAVALINK_PASSWORD_FILE), and resolving with none of those
raises the RB-E014 setup error instead of proceeding with an
empty password. The password value itself must never appear
in a log record or an error message.
"""

import inspect
import logging

import pytest

from rootbot.diagnostics import SetupError
from rootbot.music import Lavalink

CANARY = "canary-lavalink-password-7f3a9"


@pytest.fixture(autouse=True)
def _no_lavalink_env(monkeypatch):
    """Isolate this module from the suite-wide throwaway password."""
    monkeypatch.delenv("LAVALINK_PASSWORD", raising=False)
    monkeypatch.delenv("LAVALINK_PASSWORD_FILE", raising=False)


def test_password_file_default_is_none():
    assert Lavalink().password_file is None
    default = inspect.signature(Lavalink.__init__).parameters["password_file"].default
    assert default is None


def test_resolution_order_explicit_then_env_then_file(tmp_path, monkeypatch):
    pw_file = tmp_path / "lavalink-password"
    pw_file.write_text("from-file\n")
    monkeypatch.setenv("LAVALINK_PASSWORD", "from-env")
    explicit = Lavalink(password="explicit", password_file=str(pw_file))
    assert explicit.password() == "explicit"
    env = Lavalink(password_file=str(pw_file))
    assert env.password() == "from-env"
    monkeypatch.delenv("LAVALINK_PASSWORD")
    from_file = Lavalink(password_file=str(pw_file))
    assert from_file.password() == "from-file"
    assert from_file.available() is True


def test_unconfigured_password_raises_rb_e014(tmp_path):
    for client in (
        Lavalink(),
        Lavalink(password_file=str(tmp_path / "missing")),
    ):
        with pytest.raises(SetupError) as excinfo:
            client.password()
        assert excinfo.value.error_id == "RB-E014"
        assert "[RB-E014]" in str(excinfo.value)
        # available() is a probe: it reports False, it does not raise.
        assert client.available() is False
    empty_file = tmp_path / "empty"
    empty_file.write_text("\n")
    with pytest.raises(SetupError) as excinfo:
        Lavalink(password_file=str(empty_file)).password()
    assert excinfo.value.error_id == "RB-E014"


def test_from_env_raises_without_any_source():
    with pytest.raises(SetupError) as excinfo:
        Lavalink.from_env()
    assert excinfo.value.error_id == "RB-E014"


def test_from_env_uses_env_password(monkeypatch):
    monkeypatch.setenv("LAVALINK_PASSWORD", "from-env")
    client = Lavalink.from_env()
    assert client.password() == "from-env"
    assert client.password_file is None


def test_from_env_uses_env_password_file(tmp_path, monkeypatch):
    pw_file = tmp_path / "lavalink-password"
    pw_file.write_text("from-file\n")
    monkeypatch.setenv("LAVALINK_PASSWORD_FILE", str(pw_file))
    client = Lavalink.from_env()
    assert client.password() == "from-file"
    assert client.password_file == str(pw_file)


def test_password_value_is_never_logged_or_in_messages(tmp_path, monkeypatch, caplog):
    pw_file = tmp_path / "lavalink-password"
    pw_file.write_text(CANARY + "\n")
    monkeypatch.setenv("LAVALINK_PASSWORD", CANARY)
    with caplog.at_level(logging.DEBUG):
        client = Lavalink.from_env()
        assert client.password() == CANARY
        assert client.available() is True
        file_client = Lavalink(password_file=str(pw_file))
        monkeypatch.delenv("LAVALINK_PASSWORD")
        assert file_client.password() == CANARY
        # The unconfigured failure, driven in the same process:
        with pytest.raises(SetupError) as excinfo:
            Lavalink().password()
    assert CANARY not in caplog.text
    assert CANARY not in str(excinfo.value)
    for record in caplog.records:
        assert CANARY not in record.getMessage()
