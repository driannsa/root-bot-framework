"""The ``rootbot`` command line (Std section 16).

Three subcommands, minimal flags:

- ``rootbot serve <target>``: run a bot. The target is a
  module path or a ``.py`` file defining ``bot`` or
  ``create_bot()``.
- ``rootbot doctor``: run the setup preflight checks without
  starting the bot.
- ``rootbot new <name>``: write a starter project skeleton.

Exit codes: 0 = success; 1 = a setup check failed (the
message carries its stable RB-E id from the error table in
:mod:`rootbot.diagnostics`); 2 = bad arguments, or a serve
target that does not load as a bot module.

Console output is plain ASCII, so it renders in any console,
including a default Windows codepage.
"""

import argparse
from collections.abc import Sequence
from pathlib import Path

from rootbot.cli.doctor import run_doctor
from rootbot.cli.new import write_skeleton
from rootbot.cli.serve import EXIT_OK, EXIT_USAGE, run_serve

__all__ = ["main"]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rootbot",
        description="Run and scaffold bots built on rootbot-framework.",
        epilog=(
            "Exit codes: 0 = success; 1 = a setup check failed "
            "(message carries its RB-E id); 2 = bad arguments or "
            "an unloadable serve target."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="run a bot module or file")
    serve.add_argument("target", help="module path or .py file defining the bot")
    serve.add_argument(
        "--heartbeat",
        metavar="FILE",
        default=None,
        help="touch FILE while serving (the Docker healthcheck reads its age)",
    )
    serve.add_argument(
        "--heartbeat-interval",
        metavar="SECONDS",
        type=float,
        default=30.0,
        help="heartbeat interval in seconds (default 30)",
    )

    doctor = sub.add_parser("doctor", help="run the setup checks, then stop")
    doctor.add_argument(
        "--config",
        metavar="FILE",
        default=None,
        help="also validate this JSON config file",
    )

    new = sub.add_parser("new", help="write a starter project skeleton")
    new.add_argument("name", help="project name (lowercase identifier)")
    new.add_argument(
        "--directory",
        metavar="DIR",
        default=".",
        help="where to create the project (default: current directory)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """The ``rootbot`` entry point; returns the process exit code."""
    args = _parser().parse_args(argv)
    if args.command == "serve":
        return run_serve(
            args.target,
            heartbeat_file=args.heartbeat,
            heartbeat_interval=args.heartbeat_interval,
        )
    if args.command == "doctor":
        return run_doctor(args.config)
    if args.command == "new":
        try:
            root = write_skeleton(args.name, Path(args.directory))
        except (ValueError, FileExistsError) as e:
            print(f"rootbot: cannot create project: {e}")
            return EXIT_USAGE
        print(f"created {root} (bot.py, pyproject.toml, config.example.json,")
        print(".env.example, README.md). Next: rootbot doctor, then")
        print(f"rootbot serve {root / 'bot.py'}")
        return EXIT_OK
    return EXIT_USAGE  # pragma: no cover - argparse enforces the choices
