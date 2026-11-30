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
import os
import subprocess
import sys
from pathlib import Path

import pytest

from examples.musicbot.music import Lavalink
from rootbot.diagnostics import SetupError

CANARY = "canary-lavalink-password-7f3a9"
REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _no_lavalink_env(monkeypatch):
    """Isolate this module from any ambient Lavalink environment."""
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


def test_error_detail_names_each_source_tried(tmp_path):
    # Nothing configured at all: every source is accounted for.
    with pytest.raises(SetupError) as excinfo:
        Lavalink().password()
    message = str(excinfo.value)
    assert "explicit password argument: not given" in message
    assert "LAVALINK_PASSWORD: unset" in message
    assert "password file: not configured" in message

    # A configured file that does not exist: named, with outcome.
    missing = tmp_path / "missing"
    with pytest.raises(SetupError) as excinfo:
        Lavalink(password_file=str(missing)).password()
    assert f"password file {missing}: missing" in str(excinfo.value)

    # A configured file with no password in it.
    empty = tmp_path / "empty"
    empty.write_text("\n")
    with pytest.raises(SetupError) as excinfo:
        Lavalink(password_file=str(empty)).password()
    assert f"password file {empty}: empty" in str(excinfo.value)

    # A path that cannot be read as a file: the OS error class
    # is named, never the OS error text or any file content.
    with pytest.raises(SetupError) as excinfo:
        Lavalink(password_file=str(tmp_path)).password()
    assert f"password file {tmp_path}: unreadable (IsADirectoryError)" in str(
        excinfo.value
    )


def _scrubbed_env():
    env = dict(os.environ)
    for name in ("LAVALINK_PASSWORD", "LAVALINK_PASSWORD_FILE", "LAVALINK_BASE"):
        env.pop(name, None)
    env["PYTHONPATH"] = str(REPO_ROOT)
    return env


# The stub pattern the other suites use: livekit is an optional
# extra, and the example's import chain reaches it.
_STUB_LIVEKIT = (
    "import sys, types\n"
    "for _name in ('livekit', 'livekit.rtc'):\n"
    "    sys.modules.setdefault(_name, types.ModuleType(_name))\n"
)


def test_example_imports_with_no_lavalink_environment():
    # Importing the example (and examples.musicbot.music) must
    # succeed
    # with no Lavalink environment at all: the client is built
    # at startup, not at import.
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            _STUB_LIVEKIT
            + "import examples.musicbot.music\n"
            + "import examples.musicbot.musicbot as m\n"
            + "assert m.lavalink is None\n",
        ],
        cwd=REPO_ROOT,
        env=_scrubbed_env(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


def test_example_startup_raises_rb_e014_with_no_lavalink_environment():
    # The startup path (init_lavalink, called by main()'s serve
    # branch) is where the eager RB-E014 raise now lives.
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            _STUB_LIVEKIT
            + "from examples.musicbot import musicbot\n"
            + "musicbot.init_lavalink()\n",
        ],
        cwd=REPO_ROOT,
        env=_scrubbed_env(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode != 0
    assert "RB-E014" in result.stderr
    assert "LAVALINK_PASSWORD: unset" in result.stderr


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
    # The raised message carries the new tried-sources detail,
    # and the detail names sources and outcomes only: the
    # canary value appears in no log record and not in the
    # message, detail included.
    assert "password file: not configured" in str(excinfo.value)
    assert CANARY not in caplog.text
    assert CANARY not in str(excinfo.value)
    for record in caplog.records:
        assert CANARY not in record.getMessage()
