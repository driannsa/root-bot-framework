"""Phase 7 held slice: the rootbot CLI (Std section 16).

serve is a generic runner (module path or file, ``bot`` or
``create_bot()``), doctor is the preflight without the bot, and
``new`` writes the starter skeleton. Exit codes are part of the
contract: 0 ok, 1 setup failure (RB-E id in the message), 2 bad
arguments or an unloadable target. Console output is ASCII.
"""

import ast
import logging
import shutil
import subprocess
import sys
import warnings
from pathlib import Path

import pytest

import rootbot.cli
from rootbot.cli import main
from rootbot.cli.doctor import run_doctor
from rootbot.cli.new import write_skeleton
from rootbot.cli.serve import load_bot, run_serve
from rootbot.core.bot import Bot
from rootbot.diagnostics import SETUP_ERRORS

CLI_DIR = Path(rootbot.cli.__file__).parent


@pytest.fixture(autouse=True)
def _restore_warning_state():
    """serve installs the warnings-to-logging route globally
    (that is its job): it captures warnings into logging and
    makes rootbot.logging configure the py.warnings logger
    (a redacting handler, propagate off). Undo all of it after
    each test so none of that state leaks into other suites'
    tests (the phase 7 deprecation test configures the same
    logger itself and must see it as it left it)."""
    logger = logging.getLogger("py.warnings")
    handlers = list(logger.handlers)
    level, propagate = logger.level, logger.propagate
    yield
    logging.captureWarnings(False)
    warnings.resetwarnings()
    logger.handlers[:] = handlers
    logger.setLevel(level)
    logger.propagate = propagate


BOT_MODULE = "from rootbot import Bot\n\nbot = Bot()\n"
FACTORY_MODULE = "from rootbot import Bot\n\n\ndef create_bot():\n    return Bot()\n"
NO_BOT_MODULE = "VALUE = 1\n"


def _write(tmp_path, text, name="mybot.py"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _no_token(monkeypatch, tmp_path):
    monkeypatch.delenv("ROOT_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)


# --- serve: loading -------------------------------------------------


def test_load_bot_from_file_bot_attribute(tmp_path):
    path = _write(tmp_path, BOT_MODULE)
    assert isinstance(load_bot(str(path)), Bot)


def test_load_bot_from_file_factory(tmp_path):
    path = _write(tmp_path, FACTORY_MODULE)
    assert isinstance(load_bot(str(path)), Bot)


def test_serve_missing_module_is_usage_error(capsys):
    assert run_serve("no.such.module.exists") == 2
    assert "cannot load" in capsys.readouterr().err


def test_serve_module_without_bot_is_usage_error(tmp_path, capsys):
    path = _write(tmp_path, NO_BOT_MODULE)
    assert run_serve(str(path)) == 2
    assert "defines no bot" in capsys.readouterr().err


# --- serve: preflight and exit codes --------------------------------


def test_serve_fails_fast_with_rb_id_when_token_missing(tmp_path, monkeypatch, capsys):
    _no_token(monkeypatch, tmp_path)
    path = _write(tmp_path, BOT_MODULE)
    assert run_serve(str(path)) == 1
    err = capsys.readouterr().err
    assert "RB-E001" in err
    assert "Traceback" not in err


def test_serve_runs_the_bot_and_returns_zero(tmp_path, monkeypatch):
    monkeypatch.setenv("ROOT_TOKEN", "test-token")
    ran = []
    monkeypatch.setattr(Bot, "run", lambda self: ran.append(True))
    path = _write(tmp_path, BOT_MODULE)
    assert run_serve(str(path)) == 0
    assert ran == [True]


DEPRECATING_MODULE = """
from rootbot import Bot
from rootbot.deprecation import warn_deprecated


class _B(Bot):
    def run(self):
        warn_deprecated(
            "the old thing", replacement="the new thing", removal="0.3.0"
        )


bot = _B()
"""


def test_serve_surfaces_deprecation_warnings_in_log_output(tmp_path):
    """T7.4: serve installs the warnings-to-logging route, so a
    RootBotDeprecationWarning lands in LOG OUTPUT, not stderr's
    once-only warning display. Run in a subprocess: pytest's own
    warnings capture would intercept the warning in-process and
    hide the operator-visible behaviour this test exists to pin.
    """
    path = _write(tmp_path, DEPRECATING_MODULE)
    runner = (
        "import sys; from rootbot.cli.serve import run_serve; "
        f"raise SystemExit(run_serve({str(path)!r}))"
    )
    result = subprocess.run(
        [sys.executable, "-c", runner],
        capture_output=True,
        text=True,
        timeout=60,
        env={"ROOT_TOKEN": "test-token", "PATH": "/usr/bin:/bin"},
    )
    assert result.returncode == 0, result.stderr
    log_output = result.stdout + result.stderr
    assert "the old thing is deprecated" in log_output
    assert "0.3.0" in log_output


def test_serve_heartbeat_file_is_touched_while_running(tmp_path, monkeypatch):
    monkeypatch.setenv("ROOT_TOKEN", "test-token")
    import time

    monkeypatch.setattr(Bot, "run", lambda self: time.sleep(0.25))
    heartbeat = tmp_path / "heartbeat"
    path = _write(tmp_path, BOT_MODULE)
    assert (
        run_serve(str(path), heartbeat_file=str(heartbeat), heartbeat_interval=0.05)
        == 0
    )
    assert heartbeat.exists()


# --- doctor ----------------------------------------------------------


def test_doctor_reports_missing_token_with_rb_id(tmp_path, monkeypatch, capsys):
    _no_token(monkeypatch, tmp_path)
    assert run_doctor() == 1
    assert "RB-E001" in capsys.readouterr().err


def test_doctor_passes_with_token_and_ffmpeg(monkeypatch, capsys):
    monkeypatch.setenv("ROOT_TOKEN", "test-token")
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not on PATH in this environment")
    assert run_doctor() == 0
    assert "passed" in capsys.readouterr().out


def test_doctor_bad_config_file_is_rb_e004(tmp_path, capsys):
    bad = _write(tmp_path, "[1, 2]", name="bad.json")
    assert run_doctor(str(bad)) == 1
    assert "RB-E004" in capsys.readouterr().err


def test_main_doctor_dispatch(tmp_path, monkeypatch):
    _no_token(monkeypatch, tmp_path)
    assert main(["doctor"]) == 1


# --- new -------------------------------------------------------------


def test_new_skeleton_contents(tmp_path):
    root = write_skeleton("mybot", tmp_path)
    assert (root / "bot.py").exists()
    assert (root / "config.example.json").exists()
    assert (root / ".env.example").exists()
    assert (root / "README.md").exists()
    pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
    assert "rootbot-framework>=0.2,<0.3" in pyproject
    bot_py = (root / "bot.py").read_text(encoding="utf-8")
    assert "bot = Bot()" in bot_py


def test_new_rejects_bad_name_and_existing_dir(tmp_path):
    with pytest.raises(ValueError, match="invalid project name"):
        write_skeleton("Bad Name", tmp_path)
    write_skeleton("mybot", tmp_path)
    with pytest.raises(FileExistsError):
        write_skeleton("mybot", tmp_path)


def test_generated_skeleton_passes_ruff_and_mypy(tmp_path):
    """T7.2: the generated project lints and type-checks as shipped."""
    ruff = shutil.which("ruff")
    mypy = shutil.which("mypy")
    if ruff is None or mypy is None:
        pytest.skip("ruff/mypy not on PATH in this environment")
    root = write_skeleton("mybot", tmp_path)
    for cmd in (
        [ruff, "check", "bot.py"],
        [ruff, "format", "--check", "bot.py"],
        [mypy, "bot.py"],
    ):
        result = subprocess.run(
            cmd, cwd=root, capture_output=True, text=True, timeout=120
        )
        assert result.returncode == 0, (cmd, result.stdout, result.stderr)


def test_main_new_dispatch(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["new", "mybot"]) == 0
    assert (tmp_path / "mybot" / "bot.py").exists()
    assert main(["new", "mybot"]) == 2  # already exists


# --- console output is ASCII -----------------------------------------


def test_error_table_messages_are_ascii():
    for entry in SETUP_ERRORS:
        assert entry.message.isascii(), entry.id
        assert entry.condition.isascii(), entry.id


def test_cli_source_strings_are_ascii():
    for path in sorted(CLI_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert node.value.isascii(), (path.name, node.value[:40])


def test_help_output_is_ascii_and_documents_exit_codes(capsys):
    with pytest.raises(SystemExit) as excinfo:
        main(["--help"])
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert out.isascii()
    assert "Exit codes" in out


def test_python_m_entry_point_help(capsys):
    with pytest.raises(SystemExit):
        main(["serve", "--help"])
    assert "heartbeat" in capsys.readouterr().out


def test_cli_module_runs_as_main():
    result = subprocess.run(
        [sys.executable, "-m", "rootbot.cli", "--help"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0
    assert "serve" in result.stdout
