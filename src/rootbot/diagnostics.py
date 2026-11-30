"""Setup diagnostics: the error table and the preflight (Std section 16).

One table, :data:`SETUP_ERRORS`, is the single source of truth
for the setup failures a new operator can hit. Each entry
carries a stable ID (RB-E001...), the condition that produces
it, and the message the operator sees: what is wrong and how
to fix it. The guide's troubleshooting page is generated from
this table (scripts/generate_troubleshooting.py), and serve
startup / the ``rootbot doctor`` command run
:func:`run_preflight`, which
evaluates the entries that can be checked locally, in table
order, and fails fast with the table's own error.

IDs are stable: once published, an ID is never reused or
renumbered, and the set freezes at the first release. Messages
are plain ASCII so they render in any console, including a
default Windows codepage.
"""

import shutil
import sys
from collections.abc import Callable
from dataclasses import dataclass

from rootbot.config import BotConfig, load_token
from rootbot.errors import ConfigError, RootBotError, TokenMissingError

__all__ = [
    "SETUP_ERRORS",
    "SetupError",
    "SetupErrorEntry",
    "entry_for_id",
    "run_preflight",
]

# The oldest Python the framework runs on (pyproject declares
# requires-python >= 3.11). Checked by the preflight because a
# too-old interpreter otherwise fails later with confusing
# import errors instead of one clear message.
MIN_PYTHON = (3, 11)


@dataclass(frozen=True)
class SetupErrorEntry:
    """One row of the setup error table (Std section 16).

    ``id`` is the stable public identifier, ``key`` the
    code-side name, ``condition`` when the failure happens,
    and ``message`` what the operator is told. A message may
    contain a ``{detail}`` slot that SetupError fills with the
    check's specifics.
    """

    id: str
    key: str
    condition: str
    message: str


SETUP_ERRORS: tuple[SetupErrorEntry, ...] = (
    SetupErrorEntry(
        id="RB-E001",
        key="missing_token",
        condition=(
            "No token in the environment, in a .env file, or in the configuration."
        ),
        message=(
            "No Root token was found. Set the ROOT_TOKEN environment "
            "variable, or put ROOT_TOKEN in a .env file (see "
            ".env.example), then try again. Use the token of the bot's "
            "throwaway Root account, never your main account."
        ),
    ),
    SetupErrorEntry(
        id="RB-E002",
        key="bad_token",
        condition="Root's API answers HTTP 401 or 403 for the configured token.",
        message=(
            "Root rejected the token (HTTP 401/403): it is invalid, "
            "expired, or belongs to a different account. Capture a "
            "fresh token for the bot account, update ROOT_TOKEN, "
            "and try again."
        ),
    ),
    SetupErrorEntry(
        id="RB-E003",
        key="root_unreachable",
        condition=(
            "Connecting to Root's API fails (DNS, connection or TLS) "
            "until the retry bound is exhausted."
        ),
        message=(
            "Root's API could not be reached. Check this machine's "
            "internet connection and any proxy settings, then try "
            "again. If Root itself is down, wait and retry later."
        ),
    ),
    SetupErrorEntry(
        id="RB-E004",
        key="invalid_config",
        condition=(
            "Configuration validation rejects the configuration, or "
            "the config file does not contain a JSON object."
        ),
        message=(
            "The configuration is invalid: {detail}. Fix the named "
            "value and try again; config.example.json shows every "
            "key with a valid value."
        ),
    ),
    SetupErrorEntry(
        id="RB-E005",
        key="no_ffmpeg",
        condition="No ffmpeg binary is found on PATH.",
        message=(
            "ffmpeg was not found on PATH; voice playback cannot "
            "work without it. Install ffmpeg (Windows: winget "
            "install ffmpeg; Debian/Ubuntu: apt install ffmpeg; "
            "macOS: brew install ffmpeg) and try again."
        ),
    ),
    SetupErrorEntry(
        id="RB-E006",
        key="voice_extra_missing",
        condition="Voice is used but the livekit package is not installed.",
        message=(
            "Voice support needs the livekit package, which is not "
            "installed. Install the voice extra with: pip install "
            '"rootbot-framework[voice]" and try again.'
        ),
    ),
    SetupErrorEntry(
        id="RB-E007",
        key="lavalink_unreachable",
        condition="Connecting to the configured Lavalink server fails.",
        message=(
            "The Lavalink server could not be reached. Check that "
            "Lavalink is running and that the host and port in the "
            "music configuration point at it, then try again."
        ),
    ),
    SetupErrorEntry(
        id="RB-E008",
        key="lavalink_wrong_password",
        condition="Lavalink answers HTTP 401 for the configured password.",
        message=(
            "Lavalink rejected the configured password (HTTP 401). "
            "Make the password in the bot's music configuration "
            "match the one in Lavalink's application.yml, then "
            "try again."
        ),
    ),
    SetupErrorEntry(
        id="RB-E009",
        key="python_too_old",
        condition="The running interpreter is older than Python 3.11.",
        message=(
            "This Python is too old: the framework needs Python "
            "3.11 or newer. Install a newer Python, recreate the "
            "virtual environment with it, and try again."
        ),
    ),
    SetupErrorEntry(
        id="RB-E010",
        key="plugin_api_version_mismatch",
        condition=(
            "A plugin's declared api_version does not equal the "
            "framework's PLUGIN_API_VERSION."
        ),
        message=(
            "A plugin declares an api_version that does not match "
            "this framework's plugin API version. Update the plugin "
            "to the current plugin API, or install a framework "
            "release the plugin was written for."
        ),
    ),
    SetupErrorEntry(
        id="RB-E011",
        key="plugin_requires_framework_mismatch",
        condition=(
            "A plugin's requires_framework range does not include "
            "the framework's version."
        ),
        message=(
            "A plugin's requires_framework range does not include "
            "this framework's version. Update the plugin (or its "
            "range, if you maintain it), or install a framework "
            "version inside the range."
        ),
    ),
    SetupErrorEntry(
        id="RB-E012",
        key="community_container_unset",
        condition=(
            "The bot starts with no community_id and no container_id configured."
        ),
        message=(
            "No community or container is configured, so the bot "
            "does not know where to listen. Set community_id and "
            "container_id in the configuration, then try again."
        ),
    ),
    SetupErrorEntry(
        id="RB-E013",
        key="voice_join_refused",
        condition=(
            "A voice join is refused: the account is not a member "
            "of the community, the plugin is disabled there, or "
            "the community's one voice connection is already held."
        ),
        message=(
            "The voice join was refused for this community. Check "
            "that the bot account is a member of the community, "
            "that the plugin is not disabled there, and that no "
            "other plugin is already connected, then try again."
        ),
    ),
    SetupErrorEntry(
        id="RB-E014",
        key="lavalink_password_unconfigured",
        condition=(
            "A Lavalink password is resolved with no password from "
            "any source: no explicit value, no LAVALINK_PASSWORD "
            "environment variable, and no password file from an "
            "explicitly configured path."
        ),
        message=(
            "No Lavalink password is configured. Set the "
            "LAVALINK_PASSWORD environment variable, or set "
            "LAVALINK_PASSWORD_FILE to the path of a file "
            "containing the password (or pass a password or "
            "password_file to the Lavalink client directly), "
            "then try again. There is no default password file."
        ),
    ),
)

_BY_ID = {entry.id: entry for entry in SETUP_ERRORS}


def entry_for_id(error_id: str) -> SetupErrorEntry:
    """The table entry with this stable ID (KeyError if unknown)."""
    return _BY_ID[error_id]


class SetupError(RootBotError):
    """A setup failure from the error table (Std section 16).

    Carries the table entry it came from. The rendered message
    is "[RB-E0xx] <the table's message>", with the check's
    detail filled into the message's ``{detail}`` slot when it
    has one, or appended otherwise. The messages are written
    for the operator running the bot, so the class is
    user_facing in the ADR-002 sense.
    """

    user_facing = True

    def __init__(self, entry: SetupErrorEntry, detail: str | None = None) -> None:
        self.entry = entry
        text = entry.message
        if detail:
            if "{detail}" in text:
                text = text.replace("{detail}", detail)
            else:
                text = f"{text} Detail: {detail}"
        super().__init__(f"[{entry.id}] {text}")

    @property
    def error_id(self) -> str:
        """The stable ID of the table entry this error came from."""
        return self.entry.id


def _current_python() -> tuple[int, int]:
    return sys.version_info[:2]


def _ffmpeg_on_path() -> bool:
    return shutil.which("ffmpeg") is not None


def _check_missing_token(config: BotConfig | None) -> str | None:
    if config is not None and config.token is not None:
        return None
    try:
        load_token()
    except TokenMissingError:
        return ""
    return None


def _check_invalid_config(config: BotConfig | None) -> str | None:
    if config is None:
        return None
    try:
        config.validate()
    except ConfigError as exc:
        return str(exc)
    return None


def _check_no_ffmpeg(config: BotConfig | None) -> str | None:
    return None if _ffmpeg_on_path() else ""


def _check_python_too_old(config: BotConfig | None) -> str | None:
    return None if _current_python() >= MIN_PYTHON else ""


# The entries the preflight can evaluate locally, keyed by the
# entry's key. The remaining entries need a live service (Root,
# Lavalink) or a plugin load; they are documented in the table
# and raised at their own call sites, not here.
# lavalink_password_unconfigured (RB-E014) is one of those: the
# Lavalink password lives in the environment / the music
# example's configuration surface, not in BotConfig, so a
# BotConfig preflight cannot evaluate it (and must not fail
# non-music bots for it). It is raised by
# examples.musicbot.music.Lavalink
# at resolution time; the music example builds its client at
# startup (in main(), not at import), so startup is where an
# operator hits it.
_CHECKS: dict[str, Callable[[BotConfig | None], str | None]] = {
    "missing_token": _check_missing_token,
    "invalid_config": _check_invalid_config,
    "no_ffmpeg": _check_no_ffmpeg,
    "python_too_old": _check_python_too_old,
}


def run_preflight(config: BotConfig | None = None) -> None:
    """Run the locally checkable setup checks, in table order.

    Raises :class:`SetupError` for the FIRST failing check and
    returns None when every checkable entry passes. This is
    the function serve startup and the ``rootbot doctor``
    command call before doing any network work, so a
    broken setup fails with one clear, ID-carrying message
    instead of a traceback deep inside startup.
    """
    for entry in SETUP_ERRORS:
        check = _CHECKS.get(entry.key)
        if check is None:
            continue
        detail = check(config)
        if detail is not None:
            raise SetupError(entry, detail or None)
