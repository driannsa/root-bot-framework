"""The generic runner behind ``rootbot serve`` (Std section 16).

``serve`` takes a bot target: a module path
(``examples.echobot.echobot``) or a Python file (``bot.py``).
The module must define a ``bot`` attribute holding a
:class:`~rootbot.core.bot.Bot`, or a ``create_bot()`` factory
returning one. Startup is fail-fast and friendly: the
deprecation warnings are routed into logging, the preflight
checks from the error table run in table order, and any setup
failure prints as one ``[RB-E0xx]`` line, never a traceback.

Exit codes (also in ``rootbot --help``): 0 = the bot ran and
stopped cleanly; 1 = a setup check failed (the printed message
carries its RB-E id); 2 = bad arguments or a target that does
not load as a bot module.
"""

import importlib
import importlib.util
import sys
import threading
from pathlib import Path
from types import ModuleType

from rootbot.core.bot import Bot
from rootbot.deprecation import enable_deprecation_logging
from rootbot.diagnostics import SetupError, run_preflight
from rootbot.errors import AuthError, ConfigError

__all__ = [
    "EXIT_OK",
    "EXIT_SETUP",
    "EXIT_USAGE",
    "load_bot",
    "run_serve",
]

EXIT_OK = 0
EXIT_SETUP = 1
EXIT_USAGE = 2


def _load_module(target: str) -> ModuleType:
    """Import a bot target: a module path or a ``.py`` file."""
    path = Path(target)
    if target.endswith(".py") or path.is_file():
        if not path.is_file():
            raise ImportError(f"no such file: {target}")
        spec = importlib.util.spec_from_file_location(path.stem, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load a module from {target}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[path.stem] = module
        spec.loader.exec_module(module)
        return module
    return importlib.import_module(target)


def load_bot(target: str) -> Bot:
    """The Bot a target module defines (``bot`` or ``create_bot()``).

    Raises ImportError when the target cannot be imported, and
    ValueError when it loads but defines no usable bot.
    """
    module = _load_module(target)
    bot = getattr(module, "bot", None)
    if bot is None:
        factory = getattr(module, "create_bot", None)
        if callable(factory):
            bot = factory()
    if not isinstance(bot, Bot):
        raise ValueError(
            f"{target!r} defines no bot: add a module-level "
            f"'bot = Bot(...)' or a 'create_bot()' factory"
        )
    return bot


def _heartbeat(path: Path, interval: float, stop: threading.Event) -> None:
    """Touch ``path`` every ``interval`` seconds until stopped.

    The Docker healthcheck reads the file's age: a serve process
    that is alive keeps it fresh; a dead or wedged one lets it
    go stale.
    """
    while not stop.is_set():
        path.touch()
        stop.wait(interval)


def run_serve(
    target: str,
    *,
    heartbeat_file: str | None = None,
    heartbeat_interval: float = 30.0,
) -> int:
    """Serve the bot at ``target``; returns the process exit code."""
    try:
        bot = load_bot(target)
    except (ImportError, ValueError) as e:
        print(f"rootbot: cannot load {target!r}: {e}", file=sys.stderr)
        return EXIT_USAGE
    enable_deprecation_logging()
    try:
        run_preflight(bot.config)
    except SetupError as e:
        print(f"rootbot: cannot start: {e}", file=sys.stderr)
        return EXIT_SETUP
    stop = threading.Event()
    if heartbeat_file is not None:
        thread = threading.Thread(
            target=_heartbeat,
            args=(Path(heartbeat_file), heartbeat_interval, stop),
            daemon=True,
            name="rootbot-heartbeat",
        )
        thread.start()
    try:
        bot.run()
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
    except (SetupError, ConfigError, AuthError) as e:
        print(f"rootbot: cannot start: {e}", file=sys.stderr)
        return EXIT_SETUP
    finally:
        stop.set()
    return EXIT_OK
