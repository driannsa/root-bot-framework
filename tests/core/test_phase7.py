"""Phase 7 (safe slice): the setup error table, the preflight,
and the deprecation machinery (Std sections 16 and 28).

The error table is the source of truth the troubleshooting
page will be generated from, so its IDs, order and message
contents are pinned here. The deprecation tests pin the Q4
light-promise mechanics: the warning text, its visibility
through logging, and config-key aliases end to end.
"""

import io
import json
import logging
import warnings

import pytest

import rootbot
import rootbot.config as rb_config
import rootbot.diagnostics as diagnostics
from rootbot.config import BotConfig, load_config
from rootbot.deprecation import (
    RootBotDeprecationWarning,
    enable_deprecation_logging,
    next_minor_version,
    resolve_aliased_keys,
    warn_deprecated,
)
from rootbot.diagnostics import SETUP_ERRORS, SetupError, entry_for_id, run_preflight
from rootbot.errors import RootBotError, TokenMissingError

EXPECTED_KEYS = [
    "missing_token",
    "bad_token",
    "root_unreachable",
    "invalid_config",
    "no_ffmpeg",
    "voice_extra_missing",
    "lavalink_unreachable",
    "lavalink_wrong_password",
    "python_too_old",
    "plugin_api_version_mismatch",
    "plugin_requires_framework_mismatch",
    "community_container_unset",
    "voice_join_refused",
    "lavalink_password_unconfigured",
]

MESSAGE_CONTENT = {
    "RB-E001": "ROOT_TOKEN",
    "RB-E002": "401",
    "RB-E003": "could not be reached",
    "RB-E004": "invalid",
    "RB-E005": "ffmpeg",
    "RB-E006": "livekit",
    "RB-E007": "Lavalink",
    "RB-E008": "password",
    "RB-E009": "3.11",
    "RB-E010": "api_version",
    "RB-E011": "requires_framework",
    "RB-E012": "community_id",
    "RB-E013": "refused",
    "RB-E014": "LAVALINK_PASSWORD",
}


def test_error_table_ids_are_sequential_and_stable():
    assert [entry.id for entry in SETUP_ERRORS] == [
        f"RB-E{number:03d}" for number in range(1, 15)
    ]
    assert [entry.key for entry in SETUP_ERRORS] == EXPECTED_KEYS


def test_error_table_entries_are_complete_and_ascii():
    for entry in SETUP_ERRORS:
        assert entry.condition, entry.id
        assert entry.message, entry.id
        # Console messages must render in any codepage.
        assert entry.condition.isascii(), entry.id
        assert entry.message.isascii(), entry.id


@pytest.mark.parametrize("entry", SETUP_ERRORS, ids=lambda entry: entry.id)
def test_error_table_message_names_the_fix(entry):
    assert MESSAGE_CONTENT[entry.id] in entry.message


def test_entry_for_id_round_trips_and_rejects_unknown():
    for entry in SETUP_ERRORS:
        assert entry_for_id(entry.id) is entry
    with pytest.raises(KeyError):
        entry_for_id("RB-E999")


def test_setup_error_renders_id_and_detail_slot():
    err = SetupError(entry_for_id("RB-E004"), detail="prefix must be a string")
    assert err.error_id == "RB-E004"
    assert err.entry is entry_for_id("RB-E004")
    assert str(err).startswith("[RB-E004] ")
    assert "prefix must be a string" in str(err)
    assert "{detail}" not in str(err)
    assert isinstance(err, RootBotError)
    assert SetupError.user_facing is True


def test_setup_error_appends_detail_without_slot():
    err = SetupError(entry_for_id("RB-E001"), detail="checked .env")
    assert "Detail: checked .env" in str(err)


def _no_token(monkeypatch):
    def raise_missing():
        raise TokenMissingError("no token anywhere")

    monkeypatch.setattr(diagnostics, "load_token", raise_missing)


def test_preflight_passes_when_setup_is_healthy(monkeypatch):
    monkeypatch.setattr(diagnostics, "_ffmpeg_on_path", lambda: True)
    assert run_preflight(BotConfig(token="abc")) is None


def test_preflight_token_may_come_from_the_environment(monkeypatch):
    monkeypatch.setattr(diagnostics, "load_token", lambda: "tok")
    monkeypatch.setattr(diagnostics, "_ffmpeg_on_path", lambda: True)
    assert run_preflight(None) is None


def test_preflight_missing_token_is_e001(monkeypatch):
    _no_token(monkeypatch)
    with pytest.raises(SetupError) as excinfo:
        run_preflight(BotConfig())
    assert excinfo.value.error_id == "RB-E001"


def test_preflight_invalid_config_is_e004_with_detail(monkeypatch):
    with pytest.raises(SetupError) as excinfo:
        run_preflight(BotConfig(token="abc", prefix=""))
    assert excinfo.value.error_id == "RB-E004"
    assert "prefix" in str(excinfo.value)


def test_preflight_no_ffmpeg_is_e005(monkeypatch):
    monkeypatch.setattr(diagnostics, "_ffmpeg_on_path", lambda: False)
    with pytest.raises(SetupError) as excinfo:
        run_preflight(BotConfig(token="abc"))
    assert excinfo.value.error_id == "RB-E005"


def test_preflight_old_python_is_e009(monkeypatch):
    monkeypatch.setattr(diagnostics, "_ffmpeg_on_path", lambda: True)
    monkeypatch.setattr(diagnostics, "_current_python", lambda: (3, 10))
    with pytest.raises(SetupError) as excinfo:
        run_preflight(BotConfig(token="abc"))
    assert excinfo.value.error_id == "RB-E009"


def test_preflight_fails_in_table_order(monkeypatch):
    # Both the token (RB-E001) and ffmpeg (RB-E005) are missing;
    # the table order decides which is reported.
    _no_token(monkeypatch)
    monkeypatch.setattr(diagnostics, "_ffmpeg_on_path", lambda: False)
    with pytest.raises(SetupError) as excinfo:
        run_preflight(BotConfig())
    assert excinfo.value.error_id == "RB-E001"


def test_deprecation_warning_category():
    assert issubclass(RootBotDeprecationWarning, DeprecationWarning)


def test_warn_deprecated_message_names_replacement_and_removal():
    with pytest.warns(RootBotDeprecationWarning) as caught:
        warn_deprecated(
            "Bot.old_method()", replacement="Bot.new_method()", removal="0.3.0"
        )
    message = str(caught[0].message)
    assert "Bot.old_method()" in message
    assert "Bot.new_method()" in message
    assert "0.3.0" in message
    assert "deprecated" in message


def test_warn_deprecated_without_replacement():
    with pytest.warns(RootBotDeprecationWarning) as caught:
        warn_deprecated("the legacy mode", removal="1.0.0")
    assert "instead" not in str(caught[0].message)


def test_deprecation_warning_reaches_log_output():
    logger = logging.getLogger("py.warnings")
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    old_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.WARNING)
    try:
        enable_deprecation_logging()
        warn_deprecated(
            "config key 'prefx'",
            replacement="config key 'prefix'",
            removal="0.3.0",
        )
    finally:
        logging.captureWarnings(False)
        logger.removeHandler(handler)
        logger.setLevel(old_level)
    out = stream.getvalue()
    assert "config key 'prefx' is deprecated" in out
    assert "config key 'prefix'" in out
    assert "0.3.0" in out


@pytest.mark.parametrize(
    ("version", "expected"),
    [("0.2.0", "0.3.0"), ("0.2.7", "0.3.0"), ("1.9.3", "1.10.0")],
)
def test_next_minor_version(version, expected):
    assert next_minor_version(version) == expected


def test_resolve_aliased_keys_renames_and_warns():
    data = {"prefx": "?", "other": 1}
    with pytest.warns(RootBotDeprecationWarning, match="prefx"):
        out = resolve_aliased_keys(data, {"prefx": "prefix"}, removal="0.3.0")
    assert out == {"prefix": "?", "other": 1}
    assert data == {"prefx": "?", "other": 1}  # input not mutated


def test_resolve_aliased_keys_new_key_wins():
    with pytest.warns(RootBotDeprecationWarning):
        out = resolve_aliased_keys(
            {"prefx": "old", "prefix": "new"},
            {"prefx": "prefix"},
            removal="0.3.0",
        )
    assert out == {"prefix": "new"}


def test_resolve_aliased_keys_without_aliases_is_quiet():
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        out = resolve_aliased_keys(
            {"prefix": "!"}, {"prefx": "prefix"}, removal="0.3.0"
        )
    assert out == {"prefix": "!"}
    assert not [w for w in caught if issubclass(w.category, RootBotDeprecationWarning)]


def test_load_config_applies_alias_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv("ROOT_TOKEN", "test-token")
    monkeypatch.setattr(rb_config, "CONFIG_KEY_ALIASES", {"prefx": "prefix"})
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"prefx": "?"}), encoding="utf-8")
    with pytest.warns(RootBotDeprecationWarning, match="'prefx'"):
        cfg = load_config(json_file=str(path))
    assert cfg.prefix == "?"


def test_load_config_without_aliases_stays_quiet(tmp_path, monkeypatch):
    monkeypatch.setenv("ROOT_TOKEN", "test-token")
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"prefix": "?"}), encoding="utf-8")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        cfg = load_config(json_file=str(path))
    assert cfg.prefix == "?"
    assert not [w for w in caught if issubclass(w.category, RootBotDeprecationWarning)]


def test_new_names_are_exported_at_top_level():
    assert rootbot.SetupError is SetupError
    assert rootbot.run_preflight is run_preflight
    assert rootbot.RootBotDeprecationWarning is RootBotDeprecationWarning
    assert rootbot.warn_deprecated is warn_deprecated
