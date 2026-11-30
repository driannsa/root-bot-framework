"""``rootbot doctor``: the preflight checks, without the bot.

Runs the locally checkable entries of the setup error table
(missing token, invalid config, no ffmpeg, Python too old) in
table order and reports the first failure with its stable
``[RB-E0xx]`` message. The checks that need a live service
(Root, Lavalink) or a plugin load cannot run here; they fire
at their call sites during ``rootbot serve`` startup instead.

Exit codes: 0 = every local check passed; 1 = a check failed.
"""

import sys

from rootbot.config import BotConfig, load_config
from rootbot.diagnostics import SetupError, entry_for_id, run_preflight
from rootbot.errors import ConfigError

__all__ = ["run_doctor"]


def run_doctor(config_file: str | None = None) -> int:
    """Run the preflight; returns the process exit code."""
    config: BotConfig | None = None
    if config_file is not None:
        try:
            config = load_config(json_file=config_file)
        except ConfigError as e:
            error = SetupError(entry_for_id("RB-E004"), str(e))
            print(f"rootbot doctor: {error}", file=sys.stderr)
            return 1
    try:
        run_preflight(config)
    except SetupError as e:
        print(f"rootbot doctor: {e}", file=sys.stderr)
        return 1
    print(
        "rootbot doctor: all locally checkable setup checks passed. "
        "Checks that need Root, Lavalink or a plugin load run at "
        "serve startup."
    )
    return 0
