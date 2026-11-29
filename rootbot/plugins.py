"""The plugin contract and its bookkeeping (Std section 4, ADR-009).

A plugin is a plain object with ``name``, ``version``,
``api_version``, ``requires_framework``, ``dependencies`` and two
async lifecycle methods, ``setup(ctx)`` and ``teardown(ctx)``. The
contract is a Protocol, not a base class: the framework's other
extension points (``SettingsStore``, the voice protocols, ``Clock``)
are Protocols too, and a plugin author should not have to inherit
from the framework to extend it.

``setup`` and ``teardown`` are **async-only** and receive a
:class:`PluginContext`, a narrow facade over the Bot's public API:
a plugin registers commands, event handlers, middleware and hooks
through it, sends messages through it, and spawns background tasks
through it. It never sees the Bot itself, the Root adapter, other
plugins, or the load/unload/shutdown machinery. Everything
registered or spawned through the context is attributed to the
plugin and is removed or cancelled when the plugin unloads.

``PLUGIN_API_VERSION`` versions this contract (the Protocol shape,
the PluginContext surface, the attribution semantics), separately
from the framework's release version. A plugin declares the API
version it was written against as ``api_version``; the loader
refuses a mismatch. ADR-009 defines what bumps the number.
``requires_framework`` is a PEP 440 specifier over the framework's
release version, evaluated with the ``packaging`` library.

Plugins are **trusted operator code** (ADR-009): they are enabled
explicitly by the operator, they run unsandboxed in the bot's
process, and the framework never downloads or executes remote
code. A plugin module is named by a dotted path the operator put
in config; the loader imports exactly that, nothing else.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from enum import StrEnum
from types import ModuleType
from typing import (
    TYPE_CHECKING,
    Any,
    Protocol,
    TypeVar,
    cast,
    overload,
    runtime_checkable,
)

from packaging.specifiers import InvalidSpecifier, SpecifierSet

from rootbot.errors import PluginError, PluginNotLoadedError, PluginVersionError
from rootbot.logging import get_logger

if TYPE_CHECKING:
    import logging

    from rootbot.bot import (
        Bot,
        BotPermissionCheck,
        Command,
        HandlerFn,
        HookFn,
        PermissionCheck,
    )
    from rootbot.clock import Clock
    from rootbot.middleware import Middleware
    from rootbot.settings import CommunitySettings

__all__ = [
    "PLUGIN_API_VERSION",
    "Plugin",
    "PluginContext",
    "PluginInfo",
    "PluginState",
    "PluginStorage",
]

# The plugin contract's own version (ADR-009). Bump it when the
# contract changes in a way existing plugins cannot absorb: a
# PluginContext member removed or renamed, the setup/teardown
# signatures changed, attribution semantics changed. Additive,
# optional members and new error types do not bump it.
PLUGIN_API_VERSION = 1

# A plugin name is a slug: lowercase letters and digits in segments
# joined by single hyphens or underscores ("music", "mod-tools",
# "dice_roller"). It keys owner commands, dependency declarations
# and per-community settings, so it must stay safe to type and to
# store: no path separators, no dots, no uppercase.
SLUG_RE = re.compile(r"^[a-z0-9]+(?:[-_][a-z0-9]+)*$")


class PluginState(StrEnum):
    """Where a plugin record sits in its lifecycle.

    ``LOADING`` is transient (setup is running). ``LOADED`` plugins
    dispatch normally. ``FAILED`` plugins registered nothing: the
    record stays so the failure (and its ``error``) stays visible,
    and so a later reload can retry. An unloaded plugin has no
    record at all, so there is no ``UNLOADED`` state.
    """

    LOADING = "loading"
    LOADED = "loaded"
    FAILED = "failed"


@runtime_checkable
class Plugin(Protocol):
    """The plugin contract (T6.1, contract v2).

    ``name`` is the plugin's identity: a slug (see ``SLUG_RE``),
    unique per bot, used by the owner ``reload`` command, by
    dependency declarations and by per-community
    ``disabled_plugins`` settings. ``version`` is the plugin's own
    version, shown in diagnostics. ``api_version`` is required and
    must equal ``PLUGIN_API_VERSION``. ``requires_framework`` is
    required and is a PEP 440 specifier over ``rootbot.__version__``
    (``">=0.2,<0.3"`` is the typical shape); an empty string is
    rejected. ``dependencies`` names other plugins that must be
    loaded first.

    ``setup`` registers everything through the PluginContext it is
    handed. ``teardown`` releases whatever registrations cannot:
    voice sessions, open files, playback machinery. It runs before
    the framework removes the plugin's registrations and cancels
    its context-spawned tasks on unload.
    """

    name: str
    version: str
    api_version: int
    requires_framework: str
    dependencies: tuple[str, ...]

    async def setup(self, ctx: PluginContext) -> None: ...

    async def teardown(self, ctx: PluginContext) -> None: ...


@dataclass(frozen=True)
class PluginInfo:
    """A read-only view of one plugin's state, for diagnostics.

    ``error`` carries the failure message when ``state`` is
    ``PluginState.FAILED`` (the setup, teardown or validation error
    that left it unloaded); it is None otherwise. ``module`` is the
    dotted path the plugin was loaded from, or None for a plugin
    loaded from an in-repo object.
    """

    name: str
    version: str
    state: PluginState
    module: str | None = None
    error: str | None = None


class PluginStorage:
    """One plugin's private key-value namespace.

    The thinnest honest storage the framework can offer a plugin:
    an in-memory dict the plugin reaches as ``ctx.storage``. Keys
    are private to the plugin (two plugins storing ``"mode"`` never
    see each other's value).

    Storage is **non-persistent**: it lives in memory only, it is
    dropped when the plugin unloads (a reload starts from an empty
    namespace), and it does not survive a bot restart. A plugin
    that needs persistence must use its own storage through its
    own code (its own file or database); the framework offers no
    durable plugin storage in v1.
    """

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def get(self, key: str, default: Any = None) -> Any:
        """The value stored under ``key``, or ``default``."""
        return self._data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        """Store ``value`` under ``key``, replacing any old value."""
        self._data[key] = value

    def delete(self, key: str) -> None:
        """Drop ``key`` if present; deleting twice is not an error."""
        self._data.pop(key, None)

    def keys(self) -> list[str]:
        """The keys currently stored, sorted."""
        return sorted(self._data)

    def __contains__(self, key: str) -> bool:
        return key in self._data


T = TypeVar("T")


class PluginContext:
    """The narrow facade a plugin is handed (contract v2).

    A PluginContext exposes exactly what a plugin needs and nothing
    it must not have:

    - registration: :meth:`command`, :meth:`event`, :meth:`on`,
      :meth:`before_dispatch`, :meth:`after_dispatch`, :meth:`use`
      (mirroring the Bot's own registration methods);
    - :meth:`send` for outbound messages;
    - :meth:`settings` for per-community settings (read-only);
    - :attr:`storage`, the plugin's private key-value namespace;
    - :attr:`clock`, the bot's clock (ADR-004);
    - :attr:`logger`, a logger named for the plugin;
    - :meth:`spawn` for background tasks the framework tracks.

    There is deliberately no access to the Bot, the Root adapter or
    client, other plugins, plugin loading/unloading, or shutdown.
    Everything registered or spawned through the context is
    attributed to this plugin: unload removes the registrations and
    cancels the tasks, including registrations and tasks created
    later by the plugin's own handlers (a handler that kept its
    setup context can keep using it for exactly this reason).

    This facade is not a security boundary (ADR-009): it exists
    for attribution and cleanup. A plugin's handlers receive the
    framework's regular command Context, which exposes the Bot, and
    plugin code runs unsandboxed in the bot's process regardless.
    """

    def __init__(self, bot: Any, record: _PluginRecord) -> None:
        # ``bot`` is the Bot that owns the record; it is annotated
        # loosely here because rootbot.bot imports this module (the
        # precise type lives on the attribute, checked internally).
        # Plugins never construct a PluginContext: the framework
        # builds one per plugin and hands it to setup/teardown.
        self._bot: Bot = bot
        self._record = record
        self.name: str = record.name
        self.logger: logging.Logger = get_logger(f"rootbot.plugin.{record.name}")
        self.storage: PluginStorage = PluginStorage(record.storage_data)

    @property
    def clock(self) -> Clock:
        """The bot's clock: plugin timers should read it (ADR-004)."""
        return self._bot.clock

    @overload
    def command(self, name: HandlerFn) -> HandlerFn: ...

    @overload
    def command(
        self,
        name: str | None = None,
        *,
        brief: str = "",
        usage: str = "",
        cooldown: float = 0.0,
        aliases: tuple[str, ...] = (),
        owner_only: bool = False,
        cooldown_scope: str = "user",
        requires: PermissionCheck | None = None,
        bot_requires: BotPermissionCheck | None = None,
        denied_reply: str | None = None,
    ) -> Callable[[HandlerFn], HandlerFn]: ...

    def command(
        self,
        name: str | HandlerFn | None = None,
        *,
        brief: str = "",
        usage: str = "",
        cooldown: float = 0.0,
        aliases: tuple[str, ...] = (),
        owner_only: bool = False,
        cooldown_scope: str = "user",
        requires: PermissionCheck | None = None,
        bot_requires: BotPermissionCheck | None = None,
        denied_reply: str | None = None,
    ) -> Any:
        """Register a command, attributed to this plugin.

        Mirrors :meth:`rootbot.bot.Bot.command` exactly; the only
        difference is attribution, which is what lets unload remove
        the command and per-community settings disable it.
        """
        if callable(name):
            with self._bot._attributing(self.name):
                return self._bot.command(name)
        decorator = self._bot.command(
            name,
            brief=brief,
            usage=usage,
            cooldown=cooldown,
            aliases=aliases,
            owner_only=owner_only,
            cooldown_scope=cooldown_scope,
            requires=requires,
            bot_requires=bot_requires,
            denied_reply=denied_reply,
        )

        def attributed(fn: HandlerFn) -> HandlerFn:
            with self._bot._attributing(self.name):
                return decorator(fn)

        return attributed

    def event(
        self,
        fn: Callable[..., Awaitable[Any]] | None = None,
        *,
        name: str | None = None,
    ) -> Callable[..., Any]:
        """Register an event handler, attributed to this plugin."""
        if fn is None:
            return lambda f: self.event(f, name=name)
        with self._bot._attributing(self.name):
            return self._bot.event(fn, name=name)

    def on(self, event_name: str) -> Callable[..., Any]:
        """Decorator form of :meth:`event` with an explicit name."""
        return self.event(name=event_name)

    def before_dispatch(self, fn: HookFn) -> HookFn:
        """Register a before-dispatch hook, attributed to this plugin."""
        with self._bot._attributing(self.name):
            return self._bot.before_dispatch(fn)

    def after_dispatch(self, fn: HookFn) -> HookFn:
        """Register an after-dispatch hook, attributed to this plugin."""
        with self._bot._attributing(self.name):
            return self._bot.after_dispatch(fn)

    def use(self, middleware: Middleware) -> Middleware:
        """Register middleware, attributed to this plugin."""
        with self._bot._attributing(self.name):
            return self._bot.use(middleware)

    async def send(self, container_id: str, text: str) -> str | None:
        """Send a message to a channel or container.

        Goes through the bot's normal send path (mention guard,
        length splitting, the bounded send queue while running), so
        a plugin's output is treated exactly like the bot's own.
        Returns the message id when one is known, else None.
        """
        return await self._bot.say(container_id, text)

    def settings(self, community_id: str | None) -> CommunitySettings:
        """A community's settings (prefix, disabled sets, overrides).

        Read-only by design: settings belong to the operator, and a
        plugin reads them to adapt (the music bot reads its
        per-community autoplay override this way), never to rewrite
        them.
        """
        return self._bot.settings_for(community_id)

    def spawn(self, coro: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
        """Start a background task owned by this plugin.

        The task is tracked explicitly: unload and reload cancel it
        and await its cancellation, so a plugin never leaves work
        running behind it. This replaces the old setup-time
        heuristic (diffing ``asyncio.all_tasks()`` around setup),
        which could not see tasks spawned later by handlers at all.
        A task that raises has the exception logged through the
        plugin's logger (``ctx.logger``) when it finishes; finished
        tasks leave the tracked set immediately.

        Raises PluginNotLoadedError when the plugin is not currently
        loaded (a stale context kept past unload cannot start new
        work).
        """
        record = self._record
        if self._bot._plugins.get(self.name) is not record or record.state not in (
            PluginState.LOADING,
            PluginState.LOADED,
        ):
            raise PluginNotLoadedError(
                f"plugin {self.name!r} is not loaded; it cannot spawn tasks"
            )
        task: asyncio.Task[T] = asyncio.ensure_future(coro)
        record.tasks.add(task)
        task.add_done_callback(self._on_spawn_done)
        return task

    def _on_spawn_done(self, task: asyncio.Task[Any]) -> None:
        """Bookkeeping for one finished spawned task.

        The task leaves the tracked set (finished tasks never pile
        up), and a task that failed has its exception logged
        through the plugin's logger: nobody else holds the task, so
        without this the failure would surface only as an
        event-loop "exception was never retrieved" complaint, or
        not at all. A cancelled task is not a failure.
        """
        self._record.tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self.logger.error(
                f"plugin {self.name}: background task failed: {exc!r}",
                exc_info=(type(exc), exc, exc.__traceback__),
            )


def check_framework_specifier(
    plugin_name: str, spec: str, framework_version: str
) -> None:
    """Validate a plugin's ``requires_framework`` (contract v2).

    The specifier is required and must be a non-empty PEP 440
    specifier that the running framework version satisfies.
    Violations raise PluginVersionError: an empty specifier, a
    malformed one, and one that excludes this framework are all
    version problems, and all fail the load loudly.

    Evaluation allows prereleases (``SpecifierSet(...,
    prereleases=True)``): a framework running a prerelease version
    (say 0.3.0a1) must not be spuriously rejected by a specifier
    that its final release would satisfy. On older packaging
    versions the default evaluation rejects prereleases, so the
    flag is set explicitly rather than inherited.
    """
    cleaned = spec.strip()
    if not cleaned:
        raise PluginVersionError(
            f"plugin {plugin_name!r} has an empty requires_framework; "
            f"a PEP 440 specifier is required (for example '>=0.2,<0.3')"
        )
    try:
        specifier = SpecifierSet(cleaned, prereleases=True)
    except InvalidSpecifier as e:
        raise PluginVersionError(
            f"plugin {plugin_name!r} has a malformed requires_framework "
            f"specifier {spec!r}: {e}"
        ) from e
    if not specifier.contains(framework_version):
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
    ``tasks`` holds exactly the tasks spawned through the plugin's
    PluginContext (``ctx.spawn``); unload cancels and awaits them.
    ``storage_data`` backs the plugin's ``ctx.storage`` namespace.
    ``configured`` is True when the plugin came from
    ``BotConfig.plugins``; only configured plugins can be reloaded.
    """

    plugin: Plugin
    name: str
    version: str
    module: str | None = None
    configured: bool = False
    # Extra modules a reload of this plugin purges from
    # sys.modules, declared by its config entry ("purge_modules");
    # each is a purge root covering itself and its submodules.
    # Empty for object-loaded plugins and plain string entries.
    purge_modules: tuple[str, ...] = ()
    state: PluginState = PluginState.LOADING
    error: str | None = None
    commands: list[Command] = field(default_factory=list)
    events: list[tuple[str, Callable[..., Any]]] = field(default_factory=list)
    middleware: list[Middleware] = field(default_factory=list)
    before_hooks: list[Callable[..., Any]] = field(default_factory=list)
    after_hooks: list[Callable[..., Any]] = field(default_factory=list)
    tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    storage_data: dict[str, Any] = field(default_factory=dict)
    context: PluginContext | None = None

    def info(self) -> PluginInfo:
        return PluginInfo(
            name=self.name,
            version=self.version,
            state=self.state,
            module=self.module,
            error=self.error,
        )
