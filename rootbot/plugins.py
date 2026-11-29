"""The plugin contract and its bookkeeping (Std section 4, ADR-009).

A plugin is a plain object with ``name``, ``version``,
``requires_framework``, ``dependencies``, ``setup(bot)`` and
``teardown(bot)``. The contract is a Protocol, not a base class:
the framework's other extension points (``SettingsStore``, the
voice protocols, ``Clock``) are Protocols too, and a plugin author
should not have to inherit from the framework to extend it.
``setup`` and ``teardown`` may be plain functions or coroutines;
the loader awaits whatever needs awaiting.

Plugins are **trusted operator code** (ADR-009): they are enabled
explicitly by the operator, they run unsandboxed in the bot's
process, and the framework never downloads or executes remote
code. A plugin module is named by a dotted path the operator put
in config; the loader imports exactly that, nothing else.

Registration attribution lives here as data: while a plugin's
``setup`` runs, the Bot records everything it registers (commands,
event handlers, middleware, hooks) against the plugin's record, so
unload removes exactly those registrations and nothing else.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from types import ModuleType
from typing import TYPE_CHECKING, Any, Protocol, cast, runtime_checkable

from rootbot.errors import PluginError, PluginVersionError

if TYPE_CHECKING:
    from rootbot.bot import Bot, Command
    from rootbot.middleware import Middleware

__all__ = ["Plugin", "PluginInfo"]

_VERSION_RE = re.compile(r"^\d+(?:\.\d+)*$")
_CLAUSE_RE = re.compile(r"^(>=|<=|==|!=|>|<)\s*(\d+(?:\.\d+)*)$")


@runtime_checkable
class Plugin(Protocol):
    """The plugin contract (T6.1).

    ``name`` is the plugin's identity: unique per bot, used by the
    owner ``reload`` command, by dependency declarations and by
    per-community ``disabled_plugins`` settings. ``version`` is the
    plugin's own version, shown in diagnostics. ``requires_framework``
    is a version range over ``rootbot.__version__`` (see
    :func:`version_satisfies`); an empty string means any version.
    ``dependencies`` names other plugins that must be loaded first.

    ``setup`` registers everything through the bot's public API
    (``bot.command``, ``bot.event``, ``bot.use``, the dispatch
    hooks); registrations made while it runs are attributed to this
    plugin. ``teardown`` releases whatever registrations cannot:
    background tasks, voice sessions, open files. It runs before
    the framework removes the plugin's registrations on unload.
    """

    name: str
    version: str
    requires_framework: str
    dependencies: tuple[str, ...]

    def setup(self, bot: Bot) -> Awaitable[None] | None: ...

    def teardown(self, bot: Bot) -> Awaitable[None] | None: ...


@dataclass(frozen=True)
class PluginInfo:
    """A read-only view of one plugin's state, for diagnostics.

    ``state`` is ``"loaded"`` or ``"failed"`` (a plugin whose setup
    raised keeps a failed record so the failure stays visible, and
    so a later reload can retry it). ``module`` is the dotted path
    the plugin was loaded from, or None for an in-repo object.
    """

    name: str
    version: str
    state: str
    module: str | None = None


def parse_version(text: str) -> tuple[int, ...]:
    """Parse ``"1.2.3"`` into ``(1, 2, 3)``; PluginVersionError if not."""
    cleaned = text.strip()
    if not _VERSION_RE.match(cleaned):
        raise PluginVersionError(f"malformed version: {text!r}")
    return tuple(int(part) for part in cleaned.split("."))


def _compare(left: tuple[int, ...], right: tuple[int, ...]) -> int:
    width = max(len(left), len(right))
    padded_left = left + (0,) * (width - len(left))
    padded_right = right + (0,) * (width - len(right))
    if padded_left < padded_right:
        return -1
    if padded_left > padded_right:
        return 1
    return 0


def version_satisfies(version: str, spec: str) -> bool:
    """True when ``version`` falls inside the range ``spec``.

    The range syntax is deliberately minimal: a comma-separated
    list of clauses, each an operator (``>=``, ``<=``, ``>``, ``<``,
    ``==``, ``!=``) followed by a version, and every clause must
    hold. ``">=0.2,<0.4"`` is the typical shape. An empty spec
    matches everything. A malformed clause raises
    PluginVersionError: a range the framework cannot parse must
    fail loudly at load time, never silently pass.
    """
    cleaned = spec.strip()
    if not cleaned:
        return True
    current = parse_version(version)
    for raw_clause in cleaned.split(","):
        clause = raw_clause.strip()
        if not clause:
            continue
        match = _CLAUSE_RE.match(clause)
        if match is None:
            raise PluginVersionError(
                f"malformed version clause {clause!r} in range {spec!r}"
            )
        op, target_text = match.group(1), match.group(2)
        outcome = _compare(current, parse_version(target_text))
        holds = {
            ">=": outcome >= 0,
            "<=": outcome <= 0,
            ">": outcome > 0,
            "<": outcome < 0,
            "==": outcome == 0,
            "!=": outcome != 0,
        }[op]
        if not holds:
            return False
    return True


def check_framework_range(plugin_name: str, spec: str, framework_version: str) -> None:
    """Raise PluginVersionError when a plugin's range excludes us."""
    if not version_satisfies(framework_version, spec):
        raise PluginVersionError(
            f"plugin {plugin_name!r} requires framework {spec!r}, "
            f"but this is rootbot {framework_version}"
        )


def plugin_from_module(module: ModuleType, path: str) -> Plugin:
    """The plugin object a plugin module provides.

    Convention: the module defines ``PLUGIN`` (a ready instance) or
    ``Plugin`` (a class the loader instantiates with no arguments).
    Anything else is a PluginError naming the module.
    """
    candidate = getattr(module, "PLUGIN", None)
    if candidate is not None:
        return cast(Plugin, candidate)
    cls = getattr(module, "Plugin", None)
    if isinstance(cls, type):
        return cast(Plugin, cls())
    raise PluginError(
        f"plugin module {path!r} defines neither PLUGIN (an instance) "
        f"nor Plugin (a class)"
    )


@dataclass
class _PluginRecord:
    """Everything one loaded (or failed) plugin owns on a Bot.

    The registration lists are the unload contract: the Bot removes
    exactly these objects, by identity, so a plugin can never take
    another plugin's (or the bot's own) registrations down with it.
    ``tasks`` holds tasks the plugin spawned while its setup ran;
    longer-lived work started later is the plugin's own to stop in
    ``teardown``.
    """

    plugin: Plugin
    name: str
    version: str
    module: str | None = None
    state: str = "loading"
    commands: list[Command] = field(default_factory=list)
    events: list[tuple[str, Callable[..., Any]]] = field(default_factory=list)
    middleware: list[Middleware] = field(default_factory=list)
    before_hooks: list[Callable[..., Any]] = field(default_factory=list)
    after_hooks: list[Callable[..., Any]] = field(default_factory=list)
    tasks: set[asyncio.Task[Any]] = field(default_factory=set)

    def info(self) -> PluginInfo:
        return PluginInfo(
            name=self.name, version=self.version, state=self.state, module=self.module
        )
