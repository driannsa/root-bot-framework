import asyncio
import concurrent.futures
import contextlib
import functools
import importlib
import inspect
import signal
import sys
from collections.abc import Awaitable, Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from typing import Any, TypeVar, cast, overload

from rootbot.adapters.root.chat import ChatWatcher
from rootbot.adapters.root.client import RootApi
from rootbot.clock import Clock, as_clock
from rootbot.community_settings import (
    CommunitySettings,
    JsonSettingsStore,
    MemorySettingsStore,
    SettingsStore,
)
from rootbot.config import MODULE_NAME_RE, BotConfig, SecretStr
from rootbot.core.cache import EntityCache
from rootbot.core.converters import parse_bool, parse_duration, parse_float, parse_int
from rootbot.core.middleware import Middleware
from rootbot.core.models import Channel, Community, Member, Message, User, VoiceMember
from rootbot.core.plugins import (
    PLUGIN_API_VERSION,
    SLUG_RE,
    Plugin,
    PluginContext,
    PluginInfo,
    PluginState,
    VoiceConnection,
    _PluginRecord,
    _VersionSetupError,
    check_framework_specifier,
    plugin_from_module,
)
from rootbot.core.text import sanitize_mentions, split_message
from rootbot.diagnostics import SetupError, entry_for_id
from rootbot.errors import (
    AuthError,
    ConfigError,
    ConversionError,
    NetworkError,
    PluginConflictError,
    PluginDependencyError,
    PluginError,
    PluginNotLoadedError,
    PluginSetupError,
    PluginTimeoutError,
    RootBotError,
    TooManyWaitersError,
    WaitTimeoutError,
)
from rootbot.logging import get_logger, register_secret
from rootbot.voice.session import VoicePlayer

log = get_logger("rootbot.bot")

__all__ = ["Bot", "Command", "Context", "Health"]

EVENTS = (
    "on_ready",
    "on_message",
    "on_voice_join",
    "on_voice_leave",
    "on_tick",
    "on_shutdown",
)

HandlerFn = Callable[["Context"], Awaitable[Any]]
HookFn = Callable[["Context"], Awaitable[Any]]
T = TypeVar("T")
# A caller-permission predicate for one command (T4.1): True lets
# the call through. ``ctx.is_owner`` is the common building block.
PermissionCheck = Callable[["Context"], bool]
# A bot-side permission predicate for one command (T4.7): returns
# None when the bot itself holds what the command needs, or the
# name of the missing capability ("the manage-messages
# permission") so dispatch can reply with it verbatim.
BotPermissionCheck = Callable[["Context"], str | None]


@dataclass
class _Waiter:
    """One pending ``Bot.wait_for`` call, resolved by ``Bot.emit``.

    ``user`` attributes the wait to a person when the caller knows
    one (``Context.ask`` passes the author); it is what the
    per-user pending cap counts. Anonymous waits (``user=None``)
    are not capped: the framework cannot attribute them.
    """

    event: str
    check: Callable[..., bool] | None
    future: asyncio.Future[Any]
    user: str | None = None
    # The plugin whose setup or handler created this wait, if any
    # (Std §4): unloading that plugin cancels its pending waits.
    owner: str | None = None


@dataclass(frozen=True)
class Health:
    """A snapshot of the bot's runtime health (T3.6).

    ``last_poll_age`` is seconds (on the bot's clock) since the last
    successful poll, or None before the first one. ``healthy`` is True
    while running with a poll no older than three poll intervals.

    Two failure shapes are reported separately, because they ask for
    different responses. ``dispatch_saturated`` means every in-flight
    dispatch slot (``BotConfig.max_inflight_dispatches``) is busy and
    further messages are waiting: handlers are the bottleneck, the
    bot itself is fine. ``poll_failing`` means the poll loop is on an
    error streak — ``poll_consecutive_errors`` counts it, and
    ``last_poll_error`` / ``last_poll_error_age`` describe the most
    recent failure (kept after recovery, as history; the streak
    counters are what clear).
    """

    running: bool
    last_poll_age: float | None
    healthy: bool
    dispatch_inflight: int = 0
    dispatch_waiting: int = 0
    dispatch_saturated: bool = False
    poll_consecutive_errors: int = 0
    last_poll_error: str | None = None
    last_poll_error_age: float | None = None
    poll_failing: bool = False


COOLDOWN_SCOPES = ("user", "community", "global")

# Command names a plugin may never register (Std §4): the built-in
# owner commands. They are the operator's controls over the bot
# itself, so they are reserved whether or not this bot has an owner
# configured (and the commands therefore registered) right now.
_RESERVED_COMMANDS = frozenset({"status", "shutdown", "reload"})


@dataclass
class Command:
    """A registered command.

    ``name`` may contain one space (``"admin ban"``) to form a command
    group: dispatch tries the longest match first, so ``!admin ban x``
    reaches this command while ``!admin stats`` still falls back to a
    plain ``admin`` command if one is registered.

    ``cooldown_scope`` decides what a cooldown is keyed on: ``"user"``
    (the default, per author), ``"community"`` (shared across a
    community) or ``"global"`` (one cooldown for the whole bot).

    ``requires`` is a per-command caller-permission predicate
    (T4.1): when it returns False the handler never runs, and
    ``denied_reply`` (if set) is sent back so the refusal is visible.
    ``bot_requires`` is the bot-side counterpart (T4.7): it returns
    None when the bot itself holds what the command needs, or the
    name of the missing capability, which dispatch replies with.
    Root's API exposes no permission data for the bot account (see
    the Phase 5 follow-up compliance note), so both predicates are
    the bot author's own checks against what the framework can see:
    the context, the cache, the bot's configuration and state.
    """

    name: str
    handler: HandlerFn
    brief: str = ""
    usage: str = ""
    cooldown: float = 0.0
    aliases: tuple[str, ...] = ()
    owner_only: bool = False
    cooldown_scope: str = "user"
    requires: PermissionCheck | None = None
    bot_requires: BotPermissionCheck | None = None
    denied_reply: str | None = None


class Context:
    def __init__(self, bot: "Bot", message: Message, command: str, args: str):
        self.bot = bot
        self.message = message
        self.command = command
        self.args = args
        self.arg_list = args.split() if args else []
        self.author_id = message.user_id or ""
        self.container_id = message.container_id or ""
        self.community_id = message.community_id or ""
        # The command handler's return value, set by dispatch once the
        # pipeline finishes (None until then, and for refused commands).
        self.result: Any = None

    @property
    def channel(self) -> Channel | None:
        return self.bot.get_channel(self.container_id)

    @property
    def community(self) -> Community | None:
        return self.bot.get_community(self.community_id)

    @property
    def is_owner(self) -> bool:
        """True when the author is the configured bot owner (T4.7)."""
        owner_id = self.bot.config.owner_id
        return bool(owner_id) and self.author_id == owner_id

    async def reply(self, text: str) -> str | None:
        return await self.bot.say(self.container_id, text)

    # The timeout runs on the bot's Clock (ADR-004), not on
    # asyncio.timeout's real-time clock, so tests can advance it.
    async def ask(
        self,
        prompt: str,
        *,
        timeout: float | None = 60.0,  # noqa: ASYNC109
    ) -> Message:
        """Ask a question and wait for the author's next message here.

        Sends ``prompt`` as a reply, then waits (via
        :meth:`Bot.wait_for`) for a message from the same author in
        the same channel. Other authors' messages are ignored. Raises
        :class:`rootbot.errors.WaitTimeoutError` after ``timeout``
        seconds on the bot's clock (None waits forever).

        One pending question per author: while an earlier ``ask``
        from the same author is still waiting, a second one raises
        :class:`rootbot.errors.TooManyWaitersError` immediately,
        before the prompt is even sent (the cap is
        ``BotConfig.max_pending_asks_per_user``).
        """
        if (
            self.bot._pending_waits_for(self.author_id)
            >= self.bot.config.max_pending_asks_per_user
        ):
            raise TooManyWaitersError(
                "You already have a question pending; answer it, or "
                "wait for it to time out, before asking again."
            )
        await self.reply(prompt)

        def _from_author(message: Message) -> bool:
            return (
                message.user_id == self.author_id
                and message.container_id == self.container_id
            )

        result = await self.bot.wait_for(
            "on_message", _from_author, timeout=timeout, user=self.author_id
        )
        return cast(Message, result)

    async def send(self, container_id: str, text: str) -> str | None:
        return await self.bot.say(container_id, text)

    def _arg(self, index: int) -> str:
        if index >= len(self.arg_list):
            raise ConversionError(f"missing argument {index + 1}", kind="argument")
        return self.arg_list[index]

    def arg_int(self, index: int) -> int:
        return parse_int(self._arg(index))

    def arg_float(self, index: int) -> float:
        return parse_float(self._arg(index))

    def arg_bool(self, index: int) -> bool:
        return parse_bool(self._arg(index))

    def arg_duration(self, index: int) -> float:
        return parse_duration(self._arg(index))

    def rest_from(self, index: int) -> str:
        """The rest of the line from argument ``index`` on, as one string."""
        self._arg(index)
        return " ".join(self.arg_list[index:])

    def arg_user(self, index: int) -> User:
        """Resolve an argument to a user via the entity cache.

        Accepts a raw user id or an exact display name (case
        insensitive) matched against cached users and members. Raises
        ConversionError when nothing, or more than one user, matches.
        """
        token = self._arg(index)
        by_id = self.bot.cache.get_user(token)
        if by_id is not None:
            return by_id
        member = self.bot.cache.get_member(self.community_id, token)
        if member is not None:
            return User(id=member.user_id, name=member.name)
        found: dict[str, User] = {}
        for user in self.bot.cache.find_users_by_name(token):
            found[user.id] = user
        for known in self.bot.cache.find_members_by_name(token):
            found.setdefault(known.user_id, User(id=known.user_id, name=known.name))
        if len(found) == 1:
            return next(iter(found.values()))
        if not found:
            raise ConversionError(
                f"could not find user {token!r}", value=token, kind="user"
            )
        raise ConversionError(
            f"{token!r} matches more than one user", value=token, kind="user"
        )

    def arg_channel(self, index: int) -> Channel:
        """Resolve an argument to a channel via the cache and discovery.

        Accepts a raw channel id or a name (``#general`` or ``general``,
        case insensitive). Name matches prefer the message's own
        community. Raises ConversionError when nothing, or more than
        one channel in scope, matches.
        """
        token = self._arg(index)
        by_id = self.bot.get_channel(token)
        if by_id is not None:
            return by_id
        name = token[1:] if token.startswith("#") else token
        found: dict[str, Channel] = {}
        for channel in self.bot.cache.find_channels_by_name(name):
            if not self.community_id or channel.community_id == self.community_id:
                found[channel.id] = channel
        info = self.bot.communities.get(self.community_id) or {}
        for raw in info.get("channels", []):
            channel = Channel.from_dict(raw) if isinstance(raw, dict) else raw
            if (
                isinstance(channel, Channel)
                and (channel.name or "").casefold() == name.casefold()
            ):
                found.setdefault(channel.id, channel)
        if len(found) == 1:
            return next(iter(found.values()))
        if not found:
            raise ConversionError(
                f"could not find channel {token!r}", value=token, kind="channel"
            )
        raise ConversionError(
            f"{token!r} matches more than one channel",
            value=token,
            kind="channel",
        )


class Bot:
    def __init__(
        self,
        token: str | None = None,
        api: RootApi | None = None,
        config: BotConfig | None = None,
        clock: Clock | Callable[[], float] | None = None,
    ):
        self.config = config or BotConfig()
        self.config.validate()
        self._api = api
        self._token = token or self.config.token
        if isinstance(token, str):
            register_secret(token)
        if isinstance(self.config.token, SecretStr):
            register_secret(self.config.token.reveal())
        self.watcher: ChatWatcher | None = None
        self.self_id: str | None = None
        self.self_name: str | None = None
        self.communities: dict[str, dict[str, Any]] = {}
        self.commands: dict[str, Command] = {}
        self._middleware: list[Middleware] = []
        self._events: dict[str, list[Callable[..., Awaitable[Any]]]] = {
            name: [] for name in EVENTS
        }
        self._waiters: list[_Waiter] = []
        self._before: list[HookFn] = []
        self._after: list[HookFn] = []
        self._cooldowns: dict[tuple[str, str], float] = {}
        # ADR-004: every Bot timer reads this one clock. A bare
        # callable is still accepted and wrapped (CallableClock).
        self._clock_obj: Clock = as_clock(clock)
        self._clock: Callable[[], float] = self._clock_obj.monotonic
        self._presence: dict[tuple[str, str, str], Any] = {}
        self._presence_primed = False
        # ADR-006: per-community settings behind a store. Without a
        # configured file this is the in-memory store, which returns
        # defaults for everything, so behaviour is unchanged.
        self.settings_store: SettingsStore = (
            JsonSettingsStore(self.config.settings_file)
            if self.config.settings_file
            else MemorySettingsStore()
        )
        self.cache = EntityCache()
        self.running = False
        self._started_at: float | None = None
        self._stop_requested = False
        self._stopping: asyncio.Event | None = None
        self._signal_loop: asyncio.AbstractEventLoop | None = None
        self._last_poll_at: float | None = None
        self._poll_consecutive_errors = 0
        self._last_poll_error: str | None = None
        self._last_poll_error_at: float | None = None
        self._dispatch_inflight = 0
        self._dispatch_waiting = 0
        self._send_queue: asyncio.Queue[tuple[str, str]] | None = None
        self._send_dropped = 0
        # The dedicated pool behind _run_sync (Std §7): created
        # lazily on first use, shut down at the end of start().
        self._sync_executor: concurrent.futures.ThreadPoolExecutor | None = None
        # Plugin system (Std §4): one record per loaded or failed
        # plugin; a scope stack naming the plugin whose setup is
        # currently running, so registrations made during setup are
        # attributed to it; owner maps from a registration to the
        # plugin that owns it, for unload and per-community gating.
        self._plugins: dict[str, _PluginRecord] = {}
        self._plugin_scope: list[str] = []
        self._command_plugin: dict[str, str] = {}
        self._handler_plugin: dict[int, str] = {}
        self._plugin_lock: asyncio.Lock | None = None
        self._plugin_lock_loop: asyncio.AbstractEventLoop | None = None
        self._dispatch_plugin: str | None = None
        # Names of plugins that came from BotConfig.plugins (Std
        # §4): reload resolves names against this set only, never
        # against the filesystem or the import system.
        self._configured_plugins: set[str] = set()
        # Plugin voice (Std §4): the registry of live plugin voice
        # connections, keyed by community id. A community has ONE
        # connection across all plugins; the connection records its
        # owning plugin. Unload and per-community disable both leave
        # connections through this registry.
        self._voice_connections: dict[str, VoiceConnection] = {}
        self._voice_leave_tasks: set[asyncio.Task[None]] = set()
        # How voice players are made for plugin voice connections:
        # a callable (livekit_url, jwt) -> VoicePlayer. None means
        # the framework default (rootbot.voice.Player). Tests and
        # embedders substitute fakes or wrapped players here; the
        # session itself (api.session_create) is always the bot's.
        self.voice_player_factory: Callable[[str, str], VoicePlayer] | None = None

    @property
    def clock(self) -> Clock:
        """The bot's clock (ADR-004): subclass timers should use it too."""
        return self._clock_obj

    @property
    def api(self) -> RootApi:
        if self._api is None:
            raise ConfigError(
                "bot is not connected: no API client (pass api= or token=)"
            )
        return self._api

    @api.setter
    def api(self, value: RootApi | None) -> None:
        self._api = value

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
        if callable(name):
            fn = name
            self._register_command(fn.__name__, fn, "", "", 0.0, (), False, "user")
            return fn

        def decorator(fn: HandlerFn) -> HandlerFn:
            cmd_name = name or fn.__name__
            self._register_command(
                cmd_name,
                fn,
                brief,
                usage,
                cooldown,
                tuple(aliases),
                owner_only,
                cooldown_scope,
                requires,
                bot_requires,
                denied_reply,
            )
            return fn

        return decorator

    def _register_command(
        self,
        name: str,
        fn: HandlerFn,
        brief: str,
        usage: str,
        cooldown: float,
        aliases: tuple[str, ...],
        owner_only: bool,
        cooldown_scope: str = "user",
        requires: PermissionCheck | None = None,
        bot_requires: BotPermissionCheck | None = None,
        denied_reply: str | None = None,
    ) -> None:
        if cooldown_scope not in COOLDOWN_SCOPES:
            raise ValueError(
                f"cooldown_scope must be one of {COOLDOWN_SCOPES}, "
                f"got {cooldown_scope!r}"
            )
        owner = self._plugin_scope_name()
        if owner is not None:
            # A plugin may not take over a name that is already
            # registered to the bot or to another plugin: unload
            # removes by identity, and a silent takeover would make
            # that removal delete someone else's command. The
            # owner-command names are reserved outright (Std §4): a
            # plugin must not shadow the operator's controls even
            # when they are not registered yet on this bot. "help"
            # is deliberately NOT reserved: the framework's own help
            # defers to a user-registered one (_ensure_help), so a
            # plugin providing its own help text is a supported
            # shape (the music bot does exactly that); a plugin
            # "help" that collides with an already-registered help
            # still fails by the ordinary rule below.
            for key in (name, *aliases):
                if key in _RESERVED_COMMANDS:
                    raise PluginConflictError(
                        f"plugin {owner!r} cannot register command "
                        f"{key!r}: the name is reserved for a "
                        f"framework command"
                    )
                existing = self.commands.get(key)
                if existing is None:
                    continue
                holder = self._command_plugin.get(existing.name)
                if holder == owner:
                    continue
                if holder is not None:
                    raise PluginConflictError(
                        f"plugin {owner!r} cannot register command "
                        f"{key!r}: already registered by plugin "
                        f"{holder!r}"
                    )
                raise PluginConflictError(
                    f"plugin {owner!r} cannot register command "
                    f"{key!r}: already registered by the bot itself"
                )
        cmd = Command(
            name=name,
            handler=fn,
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
        self.commands[name] = cmd
        for alias in aliases:
            self.commands[alias] = cmd
        if owner is not None:
            record = self._plugins.get(owner)
            if record is not None:
                record.commands.append(cmd)
                self._command_plugin[cmd.name] = owner

    def event(
        self,
        fn: Callable[..., Awaitable[Any]] | None = None,
        *,
        name: str | None = None,
    ) -> Callable[..., Any]:
        if fn is None:
            return lambda f: self.event(f, name=name)
        event_name = name or fn.__name__
        if event_name not in self._events:
            raise ValueError(f"unknown event: {event_name}")
        self._events[event_name].append(fn)
        self._attribute_event(event_name, fn)
        return fn

    def on(self, event_name: str) -> Callable[..., Any]:
        return self.event(name=event_name)

    def before_dispatch(self, fn: HookFn) -> HookFn:
        self._before.append(fn)
        self._attribute_hook(fn, before=True)
        return fn

    def after_dispatch(self, fn: HookFn) -> HookFn:
        self._after.append(fn)
        self._attribute_hook(fn, before=False)
        return fn

    def use(self, middleware: Middleware) -> Middleware:
        self._middleware.append(middleware)
        owner = self._plugin_scope_name()
        if owner is not None:
            record = self._plugins.get(owner)
            if record is not None:
                record.middleware.append(middleware)
                self._handler_plugin[id(middleware)] = owner
        return middleware

    def _plugin_scope_name(self) -> str | None:
        """The plugin whose setup is running, if any (Std §4).

        Registrations made while a plugin's setup executes are
        attributed to that plugin; registrations made at any other
        time belong to the bot itself and are never removed by a
        plugin unload.
        """
        return self._plugin_scope[-1] if self._plugin_scope else None

    @contextlib.contextmanager
    def _attributing(self, name: str) -> Iterator[None]:
        """Attribute registrations made in this block to a plugin.

        The loader runs a plugin's setup inside this scope, and
        PluginContext registration methods wrap their Bot calls in
        it, so a registration a plugin makes later (from a handler
        or a callback, through its context) is attributed exactly
        like a setup-time one.
        """
        self._plugin_scope.append(name)
        try:
            yield
        finally:
            self._plugin_scope.pop()

    def _attribute_event(
        self, event_name: str, fn: Callable[..., Awaitable[Any]]
    ) -> None:
        owner = self._plugin_scope_name()
        if owner is None:
            return
        record = self._plugins.get(owner)
        if record is not None:
            record.events.append((event_name, fn))
            self._handler_plugin[id(fn)] = owner

    def _attribute_hook(self, fn: HookFn, *, before: bool) -> None:
        owner = self._plugin_scope_name()
        if owner is None:
            return
        record = self._plugins.get(owner)
        if record is not None:
            (record.before_hooks if before else record.after_hooks).append(fn)
            self._handler_plugin[id(fn)] = owner

    async def emit(self, name: str, *args: Any) -> None:
        # Per-community plugin gating (T6.5): when the event's
        # payload names a community, handlers owned by a plugin
        # disabled there do not run. Payload-free events (on_ready,
        # on_tick, on_shutdown carry the bot) are never gated.
        community_id = getattr(args[0], "community_id", None) if args else None
        disabled: frozenset[str] = frozenset()
        if community_id:
            disabled = self.settings_for(community_id).disabled_plugins
        for handler in list(self._events.get(name, [])):
            owner = self._handler_plugin.get(id(handler))
            if owner is not None and owner in disabled:
                continue
            previous = self._dispatch_plugin
            self._dispatch_plugin = owner
            try:
                await handler(*args)
            except Exception as e:
                log.info(f"serve: event error: {name}: {e!r}")
            finally:
                self._dispatch_plugin = previous
        for waiter in list(self._waiters):
            if waiter.event != name or waiter.future.done():
                continue
            try:
                matched = waiter.check is None or bool(waiter.check(*args))
            except Exception as e:
                log.info(f"serve: wait_for check error: {name}: {e!r}")
                continue
            if matched:
                result = args[0] if len(args) == 1 else (args if args else None)
                waiter.future.set_result(result)

    def _pending_waits_for(self, user: str | None) -> int:
        """How many waits are currently pending for one user."""
        if user is None:
            return 0
        return sum(1 for waiter in self._waiters if waiter.user == user)

    async def wait_for(
        self,
        event: str,
        check: Callable[..., bool] | None = None,
        timeout: float | None = None,  # noqa: ASYNC109 - Clock timeout, see ask()
        *,
        user: str | None = None,
    ) -> Any:
        """Wait for the next event matching ``check`` and return its payload.

        ``event`` is one of the framework event names (``on_message``,
        ``on_voice_join``, ...). ``check`` receives the same arguments
        the event handlers receive and returns True for a match; the
        default matches everything. The return value is the event's
        single payload argument (a tuple for multi-argument events,
        None for payload-free ones like ``on_ready``).

        ``timeout`` is in seconds on the bot's Clock (ADR-004), so
        tests advance a FakeClock instead of sleeping. A timeout
        raises :class:`rootbot.errors.WaitTimeoutError`. Cancelling
        the caller removes the waiter: no future is left behind for
        ``emit`` to trip over, on either path.

        ``user`` attributes the wait to a person. Attributed waits
        are capped per user at
        ``BotConfig.max_pending_asks_per_user``: one more pending
        wait for a user already at the cap raises
        :class:`rootbot.errors.TooManyWaitersError` immediately
        instead of queueing silently. ``Context.ask`` always
        attributes its wait to the author.
        """
        if event not in self._events:
            raise ValueError(f"unknown event: {event}")
        if (
            user is not None
            and self._pending_waits_for(user) >= self.config.max_pending_asks_per_user
        ):
            raise TooManyWaitersError(
                f"too many pending waits for one user "
                f"(limit {self.config.max_pending_asks_per_user})"
            )
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        waiter = _Waiter(
            event,
            check,
            future,
            user,
            owner=self._plugin_scope_name() or self._dispatch_plugin,
        )
        self._waiters.append(waiter)
        try:
            if timeout is None:
                return await future
            sleep_task = asyncio.ensure_future(self._clock_obj.sleep(timeout))
            try:
                done, _pending = await asyncio.wait(
                    {future, sleep_task}, return_when=asyncio.FIRST_COMPLETED
                )
                if future in done:
                    return future.result()
                raise WaitTimeoutError(
                    f"timed out after {timeout}s waiting for {event}"
                )
            finally:
                sleep_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await sleep_task
        finally:
            if waiter in self._waiters:
                self._waiters.remove(waiter)
            if not future.done():
                future.cancel()

    # --- Plugin system (Std §4) ------------------------------------

    def _plugin_lock_for_loop(self) -> asyncio.Lock:
        """Serialize plugin load, unload and reload.

        Registration attribution assumes one setup runs at a time:
        two setups interleaved at an await could register into each
        other's scope. The lock is created lazily per event loop,
        the pattern the music bot's queue lock uses: locks bind to
        the loop that first waits on them, and tests drive one bot
        from several asyncio.run() calls.
        """
        loop = asyncio.get_running_loop()
        if self._plugin_lock is None or self._plugin_lock_loop is not loop:
            self._plugin_lock = asyncio.Lock()
            self._plugin_lock_loop = loop
        return self._plugin_lock

    def plugin_info(self, name: str) -> PluginInfo | None:
        """One plugin's state, or None if the bot never saw it."""
        record = self._plugins.get(name)
        return record.info() if record is not None else None

    def plugins_info(self) -> list[PluginInfo]:
        """Every known plugin (loaded and failed), ordered by name."""
        return [self._plugins[name].info() for name in sorted(self._plugins)]

    def _prepare_plugin(
        self,
        plugin: Plugin,
        module: str | None,
        *,
        configured: bool = False,
        purge_modules: Iterable[str] = (),
    ) -> _PluginRecord:
        """Validate a plugin and open its record; no setup runs yet.

        Load-time validation (contract v2, Std §4), in order: the
        name is a string and a slug; no loaded plugin already holds
        the name; ``version`` is a non-empty string; ``api_version``
        is present, an int, and equal to PLUGIN_API_VERSION;
        ``requires_framework`` is present and a PEP 440 specifier
        this framework satisfies; ``dependencies`` is a tuple or
        list of strings, each already loaded; the plugin's purge
        set (its configured module plus declared ``purge_modules``)
        does not overlap a loaded plugin's purge set; ``setup`` and
        ``teardown`` are async functions. Once the name is known,
        every failure leaves a FAILED record behind (visible via
        plugins_info, with the error) before raising, so a rejected
        plugin is never invisible.
        """
        from rootbot import __version__

        name = getattr(plugin, "name", None)
        if not isinstance(name, str):
            raise PluginSetupError(f"a plugin's name must be a string, got {name!r}")
        if not SLUG_RE.match(name):
            raise PluginSetupError(
                f"plugin name {name!r} is not a slug: use lowercase "
                f"letters and digits in segments joined by single "
                f"hyphens or underscores (for example 'mod-tools')"
            )
        existing = self._plugins.get(name)
        if existing is not None and existing.state is PluginState.LOADED:
            raise PluginSetupError(f"plugin {name!r} is already loaded")
        version = getattr(plugin, "version", None)
        record = _PluginRecord(
            plugin=plugin,
            name=name,
            version=version if isinstance(version, str) else "",
            module=module,
            configured=configured,
            purge_modules=tuple(purge_modules),
        )
        record.context = PluginContext(self, record)
        self._plugins[name] = record
        try:
            if not isinstance(version, str) or not version:
                raise PluginSetupError(
                    f"plugin {name!r} needs a non-empty string version"
                )
            api_version = getattr(plugin, "api_version", None)
            if api_version is None:
                raise PluginSetupError(
                    f"plugin {name!r} does not declare api_version; "
                    f"the plugin contract requires it (this framework "
                    f"speaks PLUGIN_API_VERSION {PLUGIN_API_VERSION})"
                )
            if isinstance(api_version, bool) or not isinstance(api_version, int):
                raise PluginSetupError(
                    f"plugin {name!r} has a non-integer api_version: {api_version!r}"
                )
            if api_version != PLUGIN_API_VERSION:
                raise _VersionSetupError(
                    entry_for_id("RB-E010"),
                    f"plugin {name!r} declares api_version "
                    f"{api_version}, but this framework speaks "
                    f"PLUGIN_API_VERSION {PLUGIN_API_VERSION}",
                )
            spec = getattr(plugin, "requires_framework", None)
            if spec is None:
                raise PluginSetupError(
                    f"plugin {name!r} does not declare "
                    f"requires_framework; a PEP 440 specifier is "
                    f"required (for example '>=0.2,<0.3')"
                )
            if not isinstance(spec, str):
                raise PluginSetupError(
                    f"plugin {name!r} has a non-string requires_framework: {spec!r}"
                )
            check_framework_specifier(name, spec, __version__)
            raw_deps = getattr(plugin, "dependencies", None)
            if raw_deps is None:
                raw_deps = ()
            if not isinstance(raw_deps, (tuple, list)) or not all(
                isinstance(dep, str) for dep in raw_deps
            ):
                raise PluginSetupError(
                    f"plugin {name!r} has malformed dependencies: "
                    f"expected a tuple of plugin names, got {raw_deps!r}"
                )
            missing = [
                dep
                for dep in raw_deps
                if self._plugins.get(dep) is None
                or self._plugins[dep].state is not PluginState.LOADED
            ]
            if missing:
                raise PluginDependencyError(
                    f"plugin {name!r} depends on {missing}, which must be loaded first"
                )
            self._check_purge_overlap(name, module, purge_modules)
            for hook_name in ("setup", "teardown"):
                fn = getattr(plugin, hook_name, None)
                if not callable(fn) or not inspect.iscoroutinefunction(fn):
                    raise PluginSetupError(
                        f"plugin {name!r} has no async {hook_name}: "
                        f"the contract is async-only, "
                        f"'async def {hook_name}(self, ctx)'"
                    )
        except PluginError as e:
            record.state = PluginState.FAILED
            record.error = str(e)
            raise
        return record

    def _loaded_dependents(self, name: str) -> list[str]:
        """Loaded plugins that declare a dependency on ``name``."""
        dependents = []
        for other_name, other in self._plugins.items():
            if other_name == name or other.state is not PluginState.LOADED:
                continue
            deps = getattr(other.plugin, "dependencies", ()) or ()
            if name in deps:
                dependents.append(other_name)
        return sorted(dependents)

    async def _cancel_plugin_tasks(self, record: _PluginRecord) -> None:
        """Cancel a plugin's context-spawned tasks and await them.

        Spawned tasks are tracked explicitly (``ctx.spawn``), so
        this is exact: nothing the plugin started through its
        context outlives the unload, and nothing else is touched.

        The wait is bounded by BotConfig.plugin_task_cancel_timeout
        (real time, like the other plugin timeouts): a task that
        swallows CancelledError and keeps running cannot hang the
        unload. A task still running after the bound is warned
        about through the plugin's logger, naming the plugin and
        the task, and abandoned: the unload completes without it.
        """
        tasks = [task for task in record.tasks if not task.done()]
        # Pending ctx.edit flushes are plugin work too: cancel them
        # with the spawned tasks (their waiters resolve False).
        tasks += [task for task in record.edit_tasks if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            _done, pending = await asyncio.wait(
                tasks, timeout=self.config.plugin_task_cancel_timeout
            )
            if pending:
                logger = record.context.logger if record.context is not None else log
                for task in pending:
                    logger.warning(
                        f"plugin {record.name}: task {task!r} ignored "
                        f"cancellation and is still running; the "
                        f"unload continues without it"
                    )
        record.tasks.clear()
        record.edit_tasks.clear()

    def _remove_plugin_registrations(self, record: _PluginRecord) -> None:
        """Remove exactly what a plugin registered, by identity."""
        for cmd in record.commands:
            for key in (cmd.name, *cmd.aliases):
                if self.commands.get(key) is cmd:
                    del self.commands[key]
            if self._command_plugin.get(cmd.name) == record.name:
                del self._command_plugin[cmd.name]
            for cooldown_key in [k for k in self._cooldowns if k[0] == cmd.name]:
                del self._cooldowns[cooldown_key]
        record.commands.clear()
        for event_name, fn in record.events:
            handlers = self._events.get(event_name, [])
            for index, existing in enumerate(handlers):
                if existing is fn:
                    del handlers[index]
                    break
            self._handler_plugin.pop(id(fn), None)
        record.events.clear()
        groups: list[tuple[list[Any], list[Any]]] = [
            (self._middleware, record.middleware),
            (self._before, record.before_hooks),
            (self._after, record.after_hooks),
        ]
        for live, registered in groups:
            for fn in registered:
                for index, existing in enumerate(live):
                    if existing is fn:
                        del live[index]
                        break
                self._handler_plugin.pop(id(fn), None)
            registered.clear()
        for waiter in list(self._waiters):
            if waiter.owner == record.name:
                self._waiters.remove(waiter)
                if not waiter.future.done():
                    waiter.future.cancel()

    async def _rollback_plugin(self, record: _PluginRecord) -> None:
        """Undo a failed setup: remove registrations, cancel tasks."""
        self._remove_plugin_registrations(record)
        await self._cancel_plugin_tasks(record)

    async def _activate_plugin(self, record: _PluginRecord) -> None:
        """Run one plugin's setup, under its timeout (Std §4).

        A setup that raises, or does not finish within
        BotConfig.plugin_setup_timeout, is contained (T6.3):
        everything it registered is rolled back, its spawned tasks
        are cancelled, and the record stays behind marked FAILED
        with the error. The typed error propagates to the caller.
        """
        ctx = record.context
        if ctx is None:  # set by _prepare_plugin before activation
            raise PluginError(f"plugin {record.name!r} has no context")
        self._plugin_scope.append(record.name)
        try:
            async with asyncio.timeout(self.config.plugin_setup_timeout):
                await record.plugin.setup(ctx)
        except TimeoutError as e:
            await self._rollback_plugin(record)
            error: PluginError = PluginTimeoutError(
                f"plugin {record.name!r} setup did not finish within "
                f"{self.config.plugin_setup_timeout}s"
            )
            record.state = PluginState.FAILED
            record.error = str(error)
            log.info(f"serve: plugin {record.name} failed to load: {error}")
            raise error from e
        except PluginError as e:
            await self._rollback_plugin(record)
            record.state = PluginState.FAILED
            record.error = str(e)
            log.info(f"serve: plugin {record.name} failed to load: {e!r}")
            raise
        except Exception as e:
            await self._rollback_plugin(record)
            error = PluginSetupError(f"plugin {record.name!r} failed to load: {e}")
            record.state = PluginState.FAILED
            record.error = str(error)
            log.info(f"serve: plugin {record.name} failed to load: {e!r}")
            raise error from e
        finally:
            self._plugin_scope.pop()
        record.state = PluginState.LOADED
        log.info(f"serve: plugin {record.name} {record.version} loaded")

    async def load_plugin(self, plugin: Plugin) -> None:
        """Load one plugin now (T6.2).

        Module-based loading is not offered here: plugins load from
        modules only through ``BotConfig.plugins`` (see
        :meth:`load_config_plugins`), and only configured plugins
        can be reloaded. Raises the typed plugin errors when the
        plugin cannot load; a failed setup leaves the plugin marked
        FAILED with nothing registered.
        """
        async with self._plugin_lock_for_loop():
            record = self._prepare_plugin(plugin, None)
            await self._activate_plugin(record)

    def _load_plugin_sync(self, plugin: Plugin) -> None:
        """Load a registration-only plugin with no event loop.

        For subclasses that must finish loading during ``__init__``
        (the music bot assembles itself this way, and ``__init__``
        may run inside someone else's loop, where no loop of its
        own can be started). The plugin's async setup is driven
        directly: registration through the PluginContext is
        synchronous bookkeeping, so a setup that never awaits
        loop-bound work completes on the spot. A setup that
        actually suspends (sleeps, spawns through the context,
        waits on I/O) cannot be driven from here and is refused;
        use :meth:`load_plugin` for those. The setup timeout is
        not enforced on this path (there is no loop to enforce it
        with); teardown is unaffected and always runs through the
        async path. Failure semantics match :meth:`load_plugin`:
        rollback, a FAILED record, the typed error.
        """
        record = self._prepare_plugin(plugin, None)
        ctx = record.context
        if ctx is None:  # set by _prepare_plugin
            raise PluginError(f"plugin {record.name!r} has no context")
        self._plugin_scope.append(record.name)
        try:
            coro = record.plugin.setup(ctx)
            try:
                coro.send(None)
            except StopIteration:
                pass
            else:
                coro.close()
                raise PluginSetupError(
                    f"plugin {record.name!r} setup suspended during "
                    f"synchronous assembly; load it with "
                    f"await bot.load_plugin(...) instead"
                )
        except PluginError as e:
            self._remove_plugin_registrations(record)
            record.state = PluginState.FAILED
            record.error = str(e)
            raise
        except Exception as e:
            self._remove_plugin_registrations(record)
            record.state = PluginState.FAILED
            error = PluginSetupError(f"plugin {record.name!r} failed to load: {e}")
            record.error = str(error)
            log.info(f"serve: plugin {record.name} failed to load: {e!r}")
            raise error from e
        finally:
            self._plugin_scope.pop()
        record.state = PluginState.LOADED
        log.info(f"serve: plugin {record.name} {record.version} loaded")

    async def _run_plugin_teardown(self, record: _PluginRecord) -> None:
        """Run one plugin's teardown under its timeout (Std §4).

        Raises PluginTimeoutError when the teardown does not finish
        within BotConfig.plugin_teardown_timeout, and whatever the
        teardown itself raised otherwise. Callers decide what a
        teardown failure means for the unload or reload in flight.
        The timeout is real time (``asyncio.timeout``), not the bot
        Clock: it bounds hung operator code, the same reason the
        shutdown timeout is a real-time bound, and a FakeClock that
        nobody advances must not be able to defeat it.
        """
        ctx = record.context
        if ctx is None:  # set by _prepare_plugin before any teardown
            raise PluginError(f"plugin {record.name!r} has no context")
        try:
            async with asyncio.timeout(self.config.plugin_teardown_timeout):
                await record.plugin.teardown(ctx)
        except TimeoutError as e:
            raise PluginTimeoutError(
                f"plugin {record.name!r} teardown did not finish "
                f"within {self.config.plugin_teardown_timeout}s"
            ) from e

    async def _unload_plugin_locked(self, name: str) -> None:
        record = self._plugins.get(name)
        if record is None:
            raise PluginNotLoadedError(f"plugin {name!r} is not loaded")
        dependents = self._loaded_dependents(name)
        if dependents:
            raise PluginDependencyError(
                f"plugin {name!r} cannot be unloaded: loaded plugins "
                f"depend on it: {dependents}; unload them first"
            )
        timeout_error: PluginTimeoutError | None = None
        if record.state is PluginState.LOADED:
            try:
                await self._run_plugin_teardown(record)
            except PluginTimeoutError as e:
                # The unload still completes (Std §4): a hung
                # teardown must not wedge the plugin half-removed.
                # The timeout is reported to the caller afterwards.
                timeout_error = e
                log.info(f"serve: plugin {name} teardown timed out: {e}")
            except Exception as e:
                # Isolation (T6.3): a broken teardown is logged and
                # the unload still completes; the bot must never be
                # left with a half-removed plugin.
                log.info(f"serve: plugin {name} teardown error: {e!r}")
            self._remove_plugin_registrations(record)
            await self._cancel_plugin_tasks(record)
            await self._leave_plugin_voice(name)
        del self._plugins[name]
        log.info(f"serve: plugin {name} unloaded")
        if timeout_error is not None:
            raise timeout_error

    def _voice_members(self, community_id: str, channel_id: str) -> list[VoiceMember]:
        """The members in one voice channel (Std §4).

        Prefers the API's rich presence (mute/deafen/video flags);
        falls back to wrapping the plain member id list for API
        clients that only offer that.
        """
        api = self.api
        presence = getattr(api, "webrtc_presence", None)
        if callable(presence):
            return list(presence(community_id, channel_id))
        return [
            VoiceMember(
                user_id=user_id, channel_id=channel_id, community_id=community_id
            )
            for user_id in api.webrtc_members(community_id, channel_id)
        ]

    async def _voice_create_player(
        self, community_id: str, channel_id: str
    ) -> VoicePlayer:
        """A new, unconnected voice player for one channel (Std §4).

        The session is created through the bot's API client (in the
        executor: it is blocking HTTP), and the player itself comes
        from :attr:`voice_player_factory` when one is installed,
        else the framework's LiveKit player. The LiveKit import is
        lazy: bots that never join voice never need it installed.
        """
        loop = asyncio.get_running_loop()
        _backend, url, jwt = await loop.run_in_executor(
            None, self.api.session_create, community_id, channel_id
        )
        factory = self.voice_player_factory
        if factory is not None:
            return factory(url, jwt)
        try:
            from rootbot.voice.player import Player
        except ImportError as e:
            # The player module imports livekit at its top: a
            # missing voice extra is a setup failure (RB-E006),
            # not a bare ModuleNotFoundError mid-join.
            raise SetupError(entry_for_id("RB-E006"), str(e)) from e

        return Player(url, jwt)

    async def _leave_plugin_voice(self, plugin_name: str) -> None:
        """Leave every voice connection a plugin owns (Std §4).

        Part of unload (and so of reload): a plugin never keeps a
        voice connection past its own removal. Failures are logged
        by the connection's force-leave and never block the unload.
        """
        owned = [
            conn
            for conn in self._voice_connections.values()
            if conn._plugin_name == plugin_name
        ]
        for conn in owned:
            await conn._force_leave()

    def _schedule_voice_leave(self, conn: VoiceConnection) -> None:
        """Leave a connection from a synchronous context (Std §4).

        Per-community disable is a settings write (synchronous);
        the leave itself is async, so it is scheduled on the
        running loop and tracked until done. With no running loop
        there is nothing to schedule on: the join path refuses
        disabled plugins, and the stale entry is replaced or left
        at the next join or unload.
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            log.info(
                f"serve: voice leave for plugin {conn._plugin_name} "
                f"in {conn.community_id} deferred (no running loop)"
            )
            return
        task = asyncio.ensure_future(conn._force_leave())
        self._voice_leave_tasks.add(task)
        task.add_done_callback(self._voice_leave_tasks.discard)

    async def unload_plugin(self, name: str) -> None:
        """Unload a plugin: teardown, then remove everything it
        registered (commands, event handlers, middleware, hooks),
        cancel its pending waits and its context-spawned tasks.

        Refused with PluginDependencyError while loaded plugins
        depend on it. A teardown that raises is logged and the
        unload still completes; a teardown that hangs raises
        PluginTimeoutError after the unload has completed.
        """
        async with self._plugin_lock_for_loop():
            await self._unload_plugin_locked(name)

    @staticmethod
    def _purge_roots(module: str | None, purge_modules: Iterable[str]) -> set[str]:
        """The purge roots one plugin owns: its configured module
        (nothing for an object-loaded plugin) plus each module its
        config entry declared in ``purge_modules``. A root covers
        itself and every submodule under it."""
        roots = set(purge_modules)
        if module is not None:
            roots.add(module)
        return roots

    @staticmethod
    def _module_roots_overlap(first: str, second: str) -> bool:
        """True when one purge root equals, contains or sits inside
        the other (package-boundary matching, as in the purge
        itself: ``music`` overlaps ``music`` and ``music.live``,
        never ``musicbox``)."""
        return (
            first == second
            or first.startswith(second + ".")
            or second.startswith(first + ".")
        )

    def _check_purge_overlap(
        self, name: str, module: str | None, purge_modules: Iterable[str]
    ) -> None:
        """Refuse a load whose purge set overlaps a loaded plugin's.

        Reloading either plugin would purge modules out from under
        the other, so the two may not be loaded together
        (ADR-009). Checked wherever a purge set is known, which is
        every load path that goes through :meth:`_prepare_plugin`;
        earlier plugins from the same config load are already
        loaded by the time the next one is prepared, so batch loads
        are covered too. Object-loaded plugins own no purge roots
        and can never conflict here.
        """
        candidate = self._purge_roots(module, purge_modules)
        if not candidate:
            return
        for other in self._plugins.values():
            if other.name == name or other.state is not PluginState.LOADED:
                continue
            other_roots = self._purge_roots(other.module, other.purge_modules)
            for root in sorted(candidate):
                for other_root in sorted(other_roots):
                    if self._module_roots_overlap(root, other_root):
                        raise PluginConflictError(
                            f"plugin {name!r} cannot load: its reload "
                            f"purge set overlaps plugin {other.name!r} "
                            f"(purge root {root!r} overlaps "
                            f"{other_root!r}); reloading one would "
                            f"purge the other's modules"
                        )

    @staticmethod
    def _purge_plugin_modules(
        module_path: str, extra_modules: Iterable[str] = ()
    ) -> None:
        """Drop a plugin's modules from ``sys.modules`` before re-import.

        The purge set is defined exactly (ADR-009):

        - the plugin's **configured module** itself
          (``myplugins.dice`` for a plugin loaded from
          ``myplugins.dice``) and every submodule under it. The
          package the module lives in is NOT purged: the shared
          ``myplugins`` package, and sibling plugins under it such
          as ``myplugins.coin``, keep their code and state when
          ``myplugins.dice`` reloads;
        - plus every module the plugin's config entry declared in
          ``purge_modules`` (the sibling-helper case: a module the
          plugin imports but does not own), each with its own
          submodules.

        Matching is on package boundaries only: a root matches a
        sys.modules key exactly or as a ``root + "."`` prefix, so
        purging ``music`` can never remove ``musicbox``. Nothing
        else is ever purged: framework modules and shared libraries
        the entry did not declare keep their state.

        One mechanical step matters: a package that survives the
        purge (the shared ``myplugins``) still holds the purged
        submodule as an attribute, and ``import myplugins.dice.state
        as state`` binds through the parent's attributes, so the
        fresh import would be handed the OLD submodule object even
        though ``sys.modules`` holds a new one. The stale attribute
        is therefore dropped from every surviving parent as part of
        the purge.
        """
        roots = {module_path, *extra_modules}
        doomed = [
            key
            for key in sys.modules
            if any(key == root or key.startswith(root + ".") for root in roots)
        ]
        purged = {key: sys.modules[key] for key in doomed}
        for key in doomed:
            del sys.modules[key]
        for key, module_obj in purged.items():
            parent_name, _, leaf = key.rpartition(".")
            if not parent_name:
                continue
            parent = sys.modules.get(parent_name)
            if parent is not None and getattr(parent, leaf, None) is module_obj:
                delattr(parent, leaf)
        importlib.invalidate_caches()

    def _failed_reload_record(
        self, old: _PluginRecord, error: PluginError
    ) -> _PluginRecord:
        """The FAILED record a dead reload leaves behind.

        Built from the old record (same plugin object, version and
        module) when re-import failed before a new record could be
        prepared: the failure stays visible in plugins_info and a
        later reload can retry from it.
        """
        record = _PluginRecord(
            plugin=old.plugin,
            name=old.name,
            version=old.version,
            module=old.module,
            configured=True,
            purge_modules=old.purge_modules,
        )
        record.state = PluginState.FAILED
        record.error = str(error)
        record.context = PluginContext(self, record)
        return record

    async def _teardown_for_reload(self, record: _PluginRecord) -> PluginError | None:
        """The unload half of a reload.

        Teardown runs (under its timeout), registrations are
        removed and spawned tasks are cancelled, whatever teardown
        did. Returns the failure to report, or None. For a reload a
        teardown failure is a reload failure (the plugin ends
        unloaded and FAILED), unlike a plain unload, where teardown
        errors are only logged.
        """
        failure: PluginError | None = None
        try:
            await self._run_plugin_teardown(record)
        except PluginTimeoutError as e:
            failure = e
        except Exception as e:
            failure = PluginSetupError(
                f"plugin {record.name!r} teardown failed during reload: {e}"
            )
        self._remove_plugin_registrations(record)
        await self._cancel_plugin_tasks(record)
        await self._leave_plugin_voice(record.name)
        return failure

    async def reload_plugin(self, name: str) -> None:
        """Unload a configured plugin and load it again (T6.4).

        Names resolve ONLY against the configured plugin list
        (``BotConfig.plugins``): the name is never treated as a
        module path or imported, and anything that is not a
        configured plugin's name is refused before anything runs.
        A plugin loaded from an object cannot be reloaded (there is
        no module to re-import); unload it and load the new object
        instead. A plugin with loaded dependents cannot be reloaded
        either; unload the dependents first.

        Before re-importing, the plugin's purge set is dropped
        from ``sys.modules``: its configured module itself, with
        every submodule under it, plus any extra modules its
        config entry declared in ``purge_modules``, so the fresh
        import re-executes those trees from disk. The package the
        module lives in is not in the set, so sibling plugins
        sharing that package are untouched. Modules outside the
        purge set are NOT
        reloaded: framework modules and undeclared shared libraries
        keep their state, and code that imported names from the
        plugin earlier keeps the objects it already has (ADR-009
        defines the scope exactly).

        Failed-reload semantics (Std §4): if any step fails
        (teardown timeout or error, re-import error, validation or
        setup error), the plugin ends UNLOADED: its old
        registrations stay removed, no new ones remain, its record
        shows FAILED with the error, and the typed error propagates
        to the caller. The bot and every other plugin keep running,
        and a later reload retries from the failed record.
        """
        async with self._plugin_lock_for_loop():
            if name not in self._configured_plugins:
                raise PluginNotLoadedError(
                    f"plugin {name!r} is not in the configured plugin "
                    f"list; reload only accepts the names of plugins "
                    f"loaded from config"
                )
            record = self._plugins.get(name)
            if record is None:
                raise PluginNotLoadedError(f"plugin {name!r} is not loaded")
            module_path = record.module
            if module_path is None:
                raise PluginError(
                    f"plugin {name!r} was loaded from an object and "
                    f"cannot be reloaded; reload is only available "
                    f"for plugins loaded from a module in config"
                )
            dependents = self._loaded_dependents(name)
            if dependents:
                raise PluginDependencyError(
                    f"plugin {name!r} cannot be reloaded: loaded "
                    f"plugins depend on it: {dependents}; unload "
                    f"them first"
                )
            if record.state is PluginState.LOADED:
                failure = await self._teardown_for_reload(record)
                if failure is not None:
                    record.state = PluginState.FAILED
                    record.error = str(failure)
                    raise failure
            del self._plugins[name]
            try:
                self._purge_plugin_modules(module_path, record.purge_modules)
                module_obj = importlib.import_module(module_path)
                instance = plugin_from_module(module_obj, module_path)
                if getattr(instance, "name", None) != name:
                    raise PluginSetupError(
                        f"reloaded module {module_path!r} now provides "
                        f"plugin {getattr(instance, 'name', None)!r}, "
                        f"expected {name!r}"
                    )
            except PluginError as e:
                self._plugins[name] = self._failed_reload_record(record, e)
                raise
            except Exception as e:
                error = PluginSetupError(
                    f"plugin {name!r} failed to re-import from {module_path!r}: {e}"
                )
                self._plugins[name] = self._failed_reload_record(record, error)
                raise error from e
            record = self._prepare_plugin(
                instance,
                module_path,
                configured=True,
                purge_modules=record.purge_modules,
            )
            await self._activate_plugin(record)

    @staticmethod
    def _dependency_order(
        batch: list[tuple[Plugin, str | None, tuple[str, ...]]],
    ) -> tuple[list[tuple[Plugin, str | None, tuple[str, ...]]], list[str]]:
        """Topologically order a batch by declared dependencies.

        Returns the ordered batch and the names that could not be
        ordered (a dependency cycle, or a plugin depending on one).
        Dependencies outside the batch do not affect ordering; the
        per-plugin load check decides whether they are satisfied.
        """
        index_by_name: dict[str, int] = {}
        for index, (plugin, _module, _purge) in enumerate(batch):
            name = getattr(plugin, "name", None)
            if isinstance(name, str) and name and name not in index_by_name:
                index_by_name[name] = index
        deps: list[set[int]] = []
        for plugin, _module, _purge in batch:
            edges: set[int] = set()
            for dep in getattr(plugin, "dependencies", ()) or ():
                if isinstance(dep, str) and dep in index_by_name:
                    edges.add(index_by_name[dep])
            deps.append(edges)
        ordered: list[int] = []
        placed: set[int] = set()
        remaining = set(range(len(batch)))
        while remaining:
            ready = sorted(i for i in remaining if deps[i] <= placed)
            if not ready:
                stuck = sorted(str(getattr(batch[i][0], "name", i)) for i in remaining)
                return [batch[i] for i in ordered], stuck
            for i in ready:
                ordered.append(i)
                placed.add(i)
                remaining.discard(i)
        return [batch[i] for i in ordered], []

    async def load_plugins(self, plugins: Iterable[Plugin]) -> None:
        """Load several plugins in dependency order (T6.2).

        A dependency cycle in the batch raises
        PluginDependencyError before anything in the cycle loads.
        Each plugin is atomic (a failed setup rolls back), but the
        batch is not: plugins loaded before a failure stay loaded.
        """
        batch: list[tuple[Plugin, str | None, tuple[str, ...]]] = [
            (plugin, None, ()) for plugin in plugins
        ]
        ordered, stuck = self._dependency_order(batch)
        if stuck:
            raise PluginDependencyError(f"plugin dependency cycle involving {stuck}")
        async with self._plugin_lock_for_loop():
            for plugin, module, purge_modules in ordered:
                record = self._prepare_plugin(
                    plugin, module, purge_modules=purge_modules
                )
                await self._activate_plugin(record)

    async def load_config_plugins(self) -> None:
        """Load the plugins named by ``BotConfig.plugins`` (T6.2).

        Entries are dotted module paths (the module defines
        ``PLUGIN`` or ``Plugin``), plugin objects, or dicts of the
        form ``{"module": path, "purge_modules": [names]}``
        declaring extra modules a reload of that plugin purges
        (see :meth:`_purge_plugin_modules` for the exact
        purge scope). Entries load in dependency order. Every name
        seen here joins the configured plugin list, which is the
        only set of names :meth:`reload_plugin` will resolve.
        Startup isolation: a plugin that cannot be imported or
        loaded is logged and left marked FAILED; the bot still
        starts and other plugins still load. Called by
        :meth:`start`; also safe to call directly.
        """
        entries = list(self.config.plugins)
        if not entries:
            return
        batch: list[tuple[Plugin, str | None, tuple[str, ...]]] = []
        for entry in entries:
            if isinstance(entry, dict):
                module_path = entry.get("module")
                declared = entry.get("purge_modules", [])
                if (
                    not isinstance(module_path, str)
                    or not MODULE_NAME_RE.match(module_path)
                    or not isinstance(declared, list)
                    or not all(
                        isinstance(name, str) and MODULE_NAME_RE.match(name)
                        for name in declared
                    )
                ):
                    log.info(f"serve: plugin entry {entry!r} not loaded: malformed")
                    continue
                try:
                    module_obj = importlib.import_module(module_path)
                    batch.append(
                        (
                            plugin_from_module(module_obj, module_path),
                            module_path,
                            tuple(declared),
                        )
                    )
                except Exception as e:
                    log.info(f"serve: plugin module {module_path!r} not loaded: {e!r}")
            elif isinstance(entry, str):
                try:
                    module_obj = importlib.import_module(entry)
                    batch.append((plugin_from_module(module_obj, entry), entry, ()))
                except Exception as e:
                    log.info(f"serve: plugin module {entry!r} not loaded: {e!r}")
            else:
                batch.append((entry, None, ()))
        ordered, stuck = self._dependency_order(batch)
        if stuck:
            log.info(f"serve: plugin dependency cycle involving {stuck}; skipped")
        async with self._plugin_lock_for_loop():
            for plugin, module, purge_modules in ordered:
                name = getattr(plugin, "name", None)
                if isinstance(name, str):
                    self._configured_plugins.add(name)
                try:
                    record = self._prepare_plugin(
                        plugin, module, configured=True, purge_modules=purge_modules
                    )
                    await self._activate_plugin(record)
                except PluginError as e:
                    log.info(f"serve: config plugin not loaded: {e}")

    def help_text(self, community_id: str | None = None) -> str:
        unique = {cmd.name: cmd for cmd in self.commands.values()}
        # A plugin disabled in this community is hidden from its
        # help (Std §4): a command that cannot run here is not
        # advertised here. Other communities see the full list.
        disabled = self.settings_for(community_id).disabled_plugins
        prefix = self.effective_prefix(community_id)
        lines = ["Available commands:"]
        for name in sorted(unique):
            owner = self._command_plugin.get(name)
            if owner is not None and owner in disabled:
                continue
            cmd = unique[name]
            head = f"{prefix}{name}"
            if cmd.usage:
                head += f" {cmd.usage}"
            lines.append(f"{head} - {cmd.brief}" if cmd.brief else head)
        return "\n".join(lines)

    def _ensure_help(self) -> None:
        if not self.config.auto_help or "help" in self.commands:
            return

        async def _help(ctx: Context) -> None:
            await ctx.reply(self.help_text(ctx.community_id))

        self._register_command("help", _help, "Show this help", "", 0.0, (), False)

    def _status_text(self) -> str:
        from rootbot import __version__

        health = self.health()
        lines = [f"rootbot {__version__}"]
        if self._started_at is not None:
            lines.append(f"uptime: {int(self._now() - self._started_at)}s")
        else:
            lines.append("uptime: not started")
        age = health.last_poll_age
        age_text = f"{age:.0f}s ago" if age is not None else "never"
        state = "ok" if health.healthy else "degraded"
        lines.append(f"health: {state} (last poll {age_text})")
        channels = sum(
            len(info.get("channels", [])) for info in self.communities.values()
        )
        lines.append(f"communities: {len(self.communities)} ({channels} channels)")
        unique = {cmd.name for cmd in self.commands.values()}
        lines.append(f"commands: {len(unique)}")
        return "\n".join(lines)

    def _ensure_owner_commands(self) -> None:
        """Register the built-in owner commands.

        ``status``, ``shutdown`` and ``reload <plugin>`` (T6.4).
        Only when an owner is configured: without one the owner_only
        gate would refuse everyone, so the commands would be dead
        weight in help. All three run through the normal dispatch
        path, so the owner_only gate is the check, exactly like a
        user command registered with ``owner_only=True``.
        """
        if not self.config.owner_id:
            return
        if "status" not in self.commands:

            async def _status(ctx: Context) -> None:
                await ctx.reply(self._status_text())

            self._register_command(
                "status", _status, "Show bot status", "", 0.0, (), True
            )
        if "shutdown" not in self.commands:

            async def _shutdown(ctx: Context) -> None:
                await ctx.reply("Shutting down.")
                self.stop()

            self._register_command(
                "shutdown", _shutdown, "Shut the bot down", "", 0.0, (), True
            )
        if "reload" not in self.commands:

            async def _reload(ctx: Context) -> None:
                name = ctx.args.strip()
                if not name:
                    await ctx.reply("Usage: reload <plugin>")
                    return
                try:
                    await self.reload_plugin(name)
                except PluginError as e:
                    await ctx.reply(f"Could not reload {name}: {e}")
                else:
                    await ctx.reply(f"Reloaded plugin {name}.")

            self._register_command(
                "reload", _reload, "Reload a plugin", "<plugin>", 0.0, (), True
            )

    def get_self(self) -> tuple[str | None, str | None]:
        with contextlib.suppress(Exception):
            self.api.get_self()
        return self.self_id, self.self_name

    async def say(
        self,
        container_id: str,
        text: str,
        *,
        allow_mass_mentions: bool | None = None,
    ) -> str | None:
        """Send a message, splitting at the configured length limit.

        Outgoing text passes the mention guard first: mass-mention
        tokens (``@everyone`` / ``@here``) in echoed user text are
        neutralized unless explicitly allowed, per call with
        ``allow_mass_mentions=True`` or globally with
        ``BotConfig.allow_mass_mentions``.

        While the bot is running under :meth:`start`, sends go through
        a bounded queue (``BotConfig.send_queue_size``) drained by one
        consumer task, so a burst of replies cannot stampede the API.
        Full-queue policy: **drop with a warning** — the chunk is
        logged and counted (``bot._send_dropped``), and ``say`` returns
        None for queued chunks since no message id exists yet. Outside
        ``start()`` (tests, one-off dispatch) sends go directly to the
        watcher as before and return its message id.
        """
        if self.watcher is None:
            return None
        allow_mass = (
            self.config.allow_mass_mentions
            if allow_mass_mentions is None
            else allow_mass_mentions
        )
        text = sanitize_mentions(text, allow_mass=allow_mass)
        result = None
        for chunk in split_message(text, self.config.message_limit):
            if self._send_queue is not None:
                try:
                    self._send_queue.put_nowait((container_id, chunk))
                except asyncio.QueueFull:
                    self._send_dropped += 1
                    log.warning(
                        f"serve: send queue full "
                        f"({self.config.send_queue_size}); dropping "
                        f"message to {container_id}"
                    )
                result = None
            else:
                result = self.watcher.send(container_id, chunk)
        return result

    async def _send_loop(self) -> None:
        queue = self._send_queue
        if queue is None:
            return
        while True:
            container_id, chunk = await queue.get()
            watcher = self.watcher
            if watcher is None:
                continue
            try:
                # send_message is a synchronous HTTP round trip:
                # off the loop, awaited per chunk, so queued sends
                # keep their order.
                await self._run_sync(watcher.send, container_id, chunk)
            except Exception as e:
                log.info(f"serve: send error: {e!r}")

    def get_channel(self, container_id: str) -> Channel | None:
        cached = self.cache.get_channel(container_id)
        if cached is not None:
            return cached
        for info in self.communities.values():
            for raw in info.get("channels", []):
                channel = Channel.from_dict(raw) if isinstance(raw, dict) else raw
                if isinstance(channel, Channel) and channel.id == container_id:
                    return channel
        return None

    def get_community(self, community_id: str) -> Community | None:
        cached = self.cache.get_community(community_id)
        if cached is not None:
            return cached
        info = self.communities.get(community_id)
        if info is None:
            return None
        return Community(id=community_id, name=info.get("name"))

    async def fetch_channel(
        self, community_id: str, container_id: str
    ) -> Channel | None:
        if self._api is None:
            return None
        try:
            channels = await self._run_sync(self.api.list_channels, community_id)
        except Exception as e:
            log.info(f"serve: channel lookup error: {e!r}")
            return None
        for channel in channels:
            self.cache.put_channel(channel)
            if channel.id == container_id:
                return channel
        return None

    def settings_for(self, community_id: str | None) -> CommunitySettings:
        """The community's settings; all-default when nothing is stored."""
        if not community_id:
            return CommunitySettings()
        return self.settings_store.load(community_id)

    def set_settings(self, community_id: str, settings: CommunitySettings) -> None:
        """Replace a community's settings, persisted through the store.

        Voice follows gating (Std §4): a plugin that becomes
        disabled in this community while holding the community's
        voice connection leaves that connection.
        """
        before = self.settings_store.load(community_id)
        self.settings_store.save(community_id, settings)
        newly_disabled = set(settings.disabled_plugins) - set(before.disabled_plugins)
        if newly_disabled:
            conn = self._voice_connections.get(community_id)
            if conn is not None and conn._plugin_name in newly_disabled:
                self._schedule_voice_leave(conn)

    def effective_prefix(self, community_id: str | None) -> str:
        """The prefix that routes commands in a community right now."""
        return self.settings_for(community_id).prefix or self.config.prefix

    def _now(self) -> float:
        return float(self._clock_obj.monotonic())

    def health(self) -> Health:
        """Current health: running flag and age of the last good poll,
        plus the dispatch-saturation and poll-failure signals."""
        age = None
        if self._last_poll_at is not None:
            age = max(0.0, self._now() - self._last_poll_at)
        healthy = bool(
            self.running and age is not None and age <= 3.0 * self.config.poll_seconds
        )
        error_age = None
        if self._last_poll_error_at is not None:
            error_age = max(0.0, self._now() - self._last_poll_error_at)
        saturated = (
            self._dispatch_inflight >= self.config.max_inflight_dispatches
            and self._dispatch_waiting > 0
        )
        return Health(
            running=self.running,
            last_poll_age=age,
            healthy=healthy,
            dispatch_inflight=self._dispatch_inflight,
            dispatch_waiting=self._dispatch_waiting,
            dispatch_saturated=saturated,
            poll_consecutive_errors=self._poll_consecutive_errors,
            last_poll_error=self._last_poll_error,
            last_poll_error_age=error_age,
            poll_failing=self._poll_consecutive_errors > 0,
        )

    def _cooldown_blocked(self, cmd: Command, ctx: Context) -> float:
        if cmd.cooldown <= 0:
            return 0.0
        if cmd.cooldown_scope == "community":
            scope_id = ctx.community_id or ctx.container_id
        elif cmd.cooldown_scope == "global":
            scope_id = ""
        else:
            scope_id = ctx.author_id
        key = (cmd.name, scope_id)
        last = self._cooldowns.get(key)
        now = self._now()
        if last is not None and now - last < cmd.cooldown:
            return cmd.cooldown - (now - last)
        self._cooldowns[key] = now
        return 0.0

    async def _run_pipeline(self, ctx: Context, cmd: Command) -> Any:
        async def terminal() -> Any:
            return await cmd.handler(ctx)

        # Middleware owned by a plugin disabled in this community
        # is skipped for this dispatch (T6.5).
        disabled = self.settings_for(ctx.community_id).disabled_plugins
        chain = [
            middleware
            for middleware in self._middleware
            if self._handler_plugin.get(id(middleware)) not in disabled
        ]
        nxt = terminal
        for middleware in reversed(chain):

            async def step(
                middleware: Middleware = middleware, nxt: Callable[..., Any] = nxt
            ) -> Any:
                return await middleware(ctx, nxt)

            nxt = step
        return await nxt()

    async def dispatch(self, message: Message | dict[str, Any]) -> bool:
        if not isinstance(message, Message):
            message = Message.from_dict(message)
        self.cache.put_user(User(id=message.user_id or "", name=message.user_name))
        if message.community_id and message.user_id:
            self.cache.put_member(
                Member(
                    user_id=message.user_id,
                    community_id=message.community_id,
                    name=message.user_name,
                )
            )
        await self.emit("on_message", message)
        content = (message.content or "").strip()
        settings = self.settings_for(message.community_id)
        prefix = settings.prefix or self.config.prefix
        if not content.startswith(prefix):
            return False
        rest = content[len(prefix) :]
        # Command groups: a two-word name ("admin ban") wins over the
        # one-word fallback ("admin") when both are registered.
        name = ""
        args = ""
        cmd = None
        words = rest.split(None, 2)
        if len(words) >= 2:
            group_name = f"{words[0].lower()} {words[1].lower()}"
            group_cmd = self.commands.get(group_name)
            if group_cmd is not None:
                name, cmd = group_name, group_cmd
                args = words[2] if len(words) > 2 else ""
        if cmd is None:
            parts = rest.split(None, 1)
            name = parts[0].lower() if parts and parts[0] else ""
            args = parts[1] if len(parts) > 1 else ""
            cmd = self.commands.get(name)
        shown = message.user_name or message.user_id
        log.info(f"serve: command {prefix}{name} from {shown}")
        ctx = Context(self, message, name, args)
        for hook in self._before:
            hook_owner = self._handler_plugin.get(id(hook))
            if hook_owner is not None and hook_owner in settings.disabled_plugins:
                continue
            previous = self._dispatch_plugin
            self._dispatch_plugin = hook_owner
            try:
                if await hook(ctx) is False:
                    return cmd is not None
            except Exception as e:
                log.info(f"serve: hook error: {e!r}")
                return cmd is not None
            finally:
                self._dispatch_plugin = previous
        if cmd is None:
            return False
        if cmd.owner_only and message.user_id != self.config.owner_id:
            log.info(
                f"serve: owner-only command {prefix}{name} refused "
                f"for {message.user_id}"
            )
            return False
        plugin_owner = self._command_plugin.get(cmd.name)
        if plugin_owner is not None and plugin_owner in settings.disabled_plugins:
            if cmd.name == "help" and self.config.auto_help:
                # The community's help provider is the disabled
                # plugin: fall back to the framework's own help
                # (Std §4) instead of refusing. A community where
                # the plugin providing help is turned off still
                # gets a help answer, listing only what runs there.
                log.info(
                    f"serve: help plugin {plugin_owner} disabled in "
                    f"community {message.community_id}; framework "
                    f"help answers instead"
                )
                await self.say(ctx.container_id, self.help_text(ctx.community_id))
                return True
            log.info(
                f"serve: command {prefix}{name} belongs to plugin "
                f"{plugin_owner}, disabled in community "
                f"{message.community_id}"
            )
            await self.say(
                ctx.container_id,
                f"{prefix}{cmd.name} is disabled in this community.",
            )
            return False
        if cmd.name in settings.disabled_commands:
            log.info(
                f"serve: command {prefix}{name} is disabled in "
                f"community {message.community_id}"
            )
            await self.say(
                ctx.container_id,
                f"{prefix}{cmd.name} is disabled in this community.",
            )
            return False
        if cmd.requires is not None and not cmd.requires(ctx):
            log.info(
                f"serve: command {prefix}{name} refused by its "
                f"permission check for {message.user_id}"
            )
            if cmd.denied_reply:
                await self.say(ctx.container_id, cmd.denied_reply)
            return False
        if cmd.bot_requires is not None:
            missing = cmd.bot_requires(ctx)
            if missing is not None:
                log.info(
                    f"serve: command {prefix}{name} blocked: the bot "
                    f"is missing {missing}"
                )
                await self.say(
                    ctx.container_id,
                    f"I can't run {prefix}{cmd.name} here: I am missing {missing}.",
                )
                return False
        remaining = self._cooldown_blocked(cmd, ctx)
        if remaining > 0:
            log.info(
                f"serve: command {prefix}{name} on cooldown for "
                f"{message.user_id} ({remaining:.0f}s left)"
            )
            if self.config.cooldown_reply:
                text = self.config.cooldown_reply.format(seconds=int(remaining) + 1)
                await self.say(ctx.container_id, text)
            return False
        # Waits a handler opens are attributed to the plugin that
        # owns the command (Std §4), so unloading it cancels them.
        self._dispatch_plugin = plugin_owner
        try:
            ctx.result = await self._run_pipeline(ctx, cmd)
        except ConversionError as e:
            log.info(f"serve: bad argument: {prefix}{name}: {e}")
            await self.say(ctx.container_id, f"Invalid argument: {e}")
        except RootBotError as e:
            # ADR-002 audience split: a user-facing framework error
            # is written for chat, so the user sees it; an internal
            # one is log material and gets the generic treatment.
            if e.user_facing:
                log.info(f"serve: user-facing error: {prefix}{name}: {e}")
                await self.say(ctx.container_id, str(e))
            else:
                log.info(f"serve: handler error: {prefix}{name}: {e!r}")
                if self.config.error_reply:
                    await self.say(ctx.container_id, self.config.error_reply)
        except Exception as e:
            log.info(f"serve: handler error: {prefix}{name}: {e!r}")
            if self.config.error_reply:
                await self.say(ctx.container_id, self.config.error_reply)
        for hook in self._after:
            hook_owner = self._handler_plugin.get(id(hook))
            if hook_owner is not None and hook_owner in settings.disabled_plugins:
                continue
            previous = self._dispatch_plugin
            self._dispatch_plugin = hook_owner
            try:
                await hook(ctx)
            except Exception as e:
                log.info(f"serve: hook error: {e!r}")
            finally:
                self._dispatch_plugin = previous
        self._dispatch_plugin = None
        return True

    def _discover_fetch(
        self,
    ) -> tuple[list[tuple[Any, Any, list[Channel]]], str]:
        """The network half of discovery: every Root API read, and
        nothing else (worker-thread safe).

        No cache writes and no bot state: EntityCache is not
        thread-safe, so a fetched snapshot is applied on the event
        loop by :meth:`_apply_discovery`. This method only reads
        ``self.api`` (safe for concurrent use: per-call state is
        local and no instance field mutates per call) and
        ``self.config`` (immutable at runtime).
        """
        found: list[Any] = []
        try:
            found = self.api.list_communities()
        except Exception as e:
            log.info(f"serve: ListMine error: {e!r}")
        source = "api"
        entries: list[tuple[Any, Any]] = []
        if found:
            entries = [
                (comm["id"], comm.get("name"))
                if isinstance(comm, dict)
                else (comm.id, comm.name)
                for comm in found
            ]
        else:
            source = "config"
            raw = list(self.config.communities)
            if not raw and self.config.community_id:
                raw = [self.config.community_id]
            for entry in raw:
                if isinstance(entry, dict):
                    entries.append((entry.get("id"), entry.get("name")))
                else:
                    entries.append((entry, None))
        fetched: list[tuple[Any, Any, list[Channel]]] = []
        for cid, name in entries:
            if not cid:
                continue
            try:
                channels: list[Any] = self.api.list_channels(cid)
            except Exception as e:
                log.info(f"serve: GetExtended error: {e!r}")
                channels = []
            fetched.append(
                (
                    cid,
                    name,
                    [
                        Channel.from_dict(c) if isinstance(c, dict) else c
                        for c in channels
                    ],
                )
            )
        return fetched, source

    def _apply_discovery(
        self, fetched: list[tuple[Any, Any, list[Channel]]], source: str
    ) -> tuple[dict[str, dict[str, Any]], str]:
        """The loop-thread half of discovery: build the communities
        map, then write the entity cache. The map is built fully
        before the first cache write, so a failure mid-apply cannot
        leave the cache populated for a result that was never
        applied."""
        communities: dict[str, dict[str, Any]] = {}
        for cid, name, channels in fetched:
            communities[cid] = {"name": name, "channels": channels}
        for cid, name, channels in fetched:
            self.cache.put_community(Community(id=cid, name=name))
            for channel in channels:
                self.cache.put_channel(channel)
        home_id = self.config.community_id
        voice = self.config.container_id
        home = communities.get(home_id or "")
        if home is not None and voice:
            ids = [c.id for c in home["channels"]]
            if voice not in ids:
                home["channels"].append(
                    Channel(id=voice, name=None, type=4, community_id=home_id)
                )
        return communities, source

    def discover(self) -> tuple[dict[str, dict[str, Any]], str]:
        fetched, source = self._discover_fetch()
        return self._apply_discovery(fetched, source)

    def container_map(self) -> dict[str, str]:
        mapping = {}
        for cid, info in self.communities.items():
            for channel in info.get("channels", []):
                channel_id = channel["id"] if isinstance(channel, dict) else channel.id
                mapping[channel_id] = cid
        return mapping

    def rescan(self) -> None:
        try:
            fresh, _source = self.discover()
        except Exception as e:
            log.info(f"serve: rescan error: {e!r}")
            return
        self._apply_rescan(fresh)

    def _apply_rescan(self, fresh: dict[str, dict[str, Any]]) -> None:
        """Apply one discovery result on the loop thread: swap the
        communities map and diff the watcher's containers."""
        watcher = self.watcher
        self.communities = fresh
        new_map = self.container_map()
        names = {}
        for info in fresh.values():
            for channel in info.get("channels", []):
                names[channel.id] = channel.name
        if watcher is not None:
            current = watcher._containers_snapshot()
            for cid in list(current):
                if cid not in new_map:
                    watcher.remove_container(cid)
                    log.info(f"serve: unwatched container {cid}")
            for cid, comm_id in new_map.items():
                if cid not in current:
                    primed = watcher.add_container(cid, comm_id)
                    comm_name = (fresh.get(comm_id) or {}).get("name")
                    log.info(
                        f"serve: watch container {cid} ({names.get(cid)}) "
                        f"[{comm_name}] primed {primed}"
                    )

    async def _rescan_once(self) -> None:
        """One rescan with the discovery fetch off the event loop.

        The fetch runs in a worker thread; the snapshot is applied
        here, on the loop, only if the bot is still running when it
        lands. If the loop task is cancelled mid-fetch, the await
        raises and nothing is applied — the thread may finish in
        the background, but its result is discarded, never applied
        late (the poll loop's discard reasoning, for discovery).
        """
        try:
            fetched, source = await self._run_sync(self._discover_fetch)
            if not self.running or self._stop_requested:
                return
            fresh, _source = self._apply_discovery(fetched, source)
        except Exception as e:
            log.info(f"serve: rescan error: {e!r}")
            return
        self._apply_rescan(fresh)

    async def poll_presence_once(self) -> list[tuple[str, Any]]:
        events: list[tuple[str, Any]] = []
        primed = self._presence_primed
        current = {}
        for cid, info in self.communities.items():
            for channel in info.get("channels", []):
                if channel.type != 4:
                    continue
                try:
                    members = await self._run_sync(
                        self.api.webrtc_presence, cid, channel.id
                    )
                except Exception as e:
                    log.info(f"serve: presence error: {channel.id}: {e!r}")
                    continue
                for member in members:
                    if member.user_id == self.self_id:
                        continue
                    member = replace(member, channel_id=channel.id, community_id=cid)
                    current[(cid, channel.id, member.user_id)] = member
        if primed:
            for key, member in current.items():
                if key not in self._presence:
                    events.append(("on_voice_join", member))
                    await self.emit("on_voice_join", member)
            for key, member in self._presence.items():
                if key not in current:
                    events.append(("on_voice_leave", member))
                    await self.emit("on_voice_leave", member)
        self._presence = current
        self._presence_primed = True
        return events

    def _get_sync_executor(self) -> concurrent.futures.ThreadPoolExecutor:
        """The Bot's dedicated _run_sync pool, created on first use.

        Only ever called from the event-loop thread (from async
        code), so the lazy creation needs no lock.
        """
        if self._sync_executor is None:
            self._sync_executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=4, thread_name_prefix="rootbot-sync"
            )
        return self._sync_executor

    def _shutdown_sync_executor(self) -> None:
        """Shut the _run_sync pool down (idempotent).

        wait=False: in-flight sync calls are abandoned, matching
        _run_sync's cancellation semantics; their threads exit when
        the underlying call eventually returns or times out.
        """
        if self._sync_executor is not None:
            self._sync_executor.shutdown(wait=False)
            self._sync_executor = None

    async def _run_sync(self, fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
        """Run one blocking synchronous call in a worker thread.

        The single off-loop boundary for the framework's synchronous
        Root API calls (the poll loop's poll_all() offload,
        generalised): every call convicted of stalling the event
        loop in a synchronous HTTP round trip routes through here,
        so the loop thread never waits on the network. Cancellation
        abandons the await, never the thread; the caller decides
        whether a late result is still wanted.

        The work runs on the Bot's own small pool
        (ThreadPoolExecutor, max_workers=4, threads named
        "rootbot-sync"), not asyncio's shared default pool: one
        Root API call can occupy its worker for ~100 s (a 30 s
        request timeout across 3 attempts, with the retry backoff
        slept in the worker), so a run of hung calls must not be
        able to starve the default pool's other tenants (the poll
        offload, stream reads, the hosting app's own to_thread
        work). The pool is shut down when start() returns.
        """
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._get_sync_executor(), functools.partial(fn, *args, **kwargs)
        )

    async def _sleep(self, seconds: float) -> None:
        """Sleep on the bot's clock, returning early once stop() is called."""
        if seconds <= 0:
            return
        stopping = self._stopping
        if stopping is None:
            await self._clock_obj.sleep(seconds)
            return
        sleep_task = asyncio.ensure_future(self._clock_obj.sleep(seconds))
        stop_task = asyncio.ensure_future(stopping.wait())
        try:
            await asyncio.wait(
                {sleep_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            sleep_task.cancel()
            stop_task.cancel()
            await asyncio.gather(sleep_task, stop_task, return_exceptions=True)
        if sleep_task.done() and not sleep_task.cancelled():
            exc = sleep_task.exception()
            if exc is not None:
                raise exc

    async def _poll_loop(self) -> None:
        watcher = self.watcher
        if watcher is None:
            return
        pending: set[asyncio.Task[bool]] = set()
        # Bounded fan-out: at most max_inflight_dispatches handlers
        # execute at once. Further messages wait on the semaphore in
        # poll order — queued, never dropped — so a flood of slow or
        # blocked handlers cannot pile up unbounded work; the cap is
        # the only thing standing between a busy channel and an
        # unbounded task set. Shutdown still cancels everything in
        # ``pending``, semaphore waiters included.
        semaphore = asyncio.Semaphore(self.config.max_inflight_dispatches)
        self._dispatch_inflight = 0
        self._dispatch_waiting = 0

        async def _dispatch_capped(message: Message | dict[str, Any]) -> bool:
            # The counters behind health()'s saturation signal:
            # waiting from task creation until a slot frees, in
            # flight for the dispatch itself. Cancellation while
            # waiting never acquired a slot, so only the waiting
            # count is given back on that path.
            self._dispatch_waiting += 1
            acquired = False
            try:
                async with semaphore:
                    acquired = True
                    self._dispatch_waiting -= 1
                    self._dispatch_inflight += 1
                    try:
                        return await self.dispatch(message)
                    finally:
                        self._dispatch_inflight -= 1
            finally:
                if not acquired:
                    self._dispatch_waiting -= 1

        def _dispatch_done(task: asyncio.Task[bool]) -> None:
            pending.discard(task)
            if not task.cancelled():
                exc = task.exception()
                if exc is not None:
                    log.info(f"serve: dispatch error: {exc!r}")

        try:
            while self.running:
                try:
                    # Each message dispatches as its own task: a handler
                    # blocked in wait_for (a conversation, a slow API
                    # call) must not stall every later message in the
                    # batch or the poll loop itself. dispatch() keeps
                    # its per-message sequential contract for direct
                    # callers; only the loop fans out.
                    # poll_all() is synchronous HTTP: run it in a
                    # worker thread so a slow poll cannot stall the
                    # loop (dispatch, voice, timers). Cancellation
                    # abandons the await, never the thread; the
                    # result is simply discarded, and poll_all()
                    # has no dispatch side effects of its own.
                    messages = await asyncio.to_thread(watcher.poll_all)
                    for message in messages:
                        task = asyncio.ensure_future(_dispatch_capped(message))
                        pending.add(task)
                        task.add_done_callback(_dispatch_done)
                    self._last_poll_at = self._now()
                    self._poll_consecutive_errors = 0
                except Exception as e:
                    self._poll_consecutive_errors += 1
                    self._last_poll_error = repr(e)
                    self._last_poll_error_at = self._now()
                    log.info(f"serve: poll error: {e!r}")
                await self.emit("on_tick", self)
                await self._sleep(self.config.poll_seconds)
        finally:
            # Shutdown drains in-flight dispatches (T3.4 hygiene): a
            # handler still waiting on an event is cancelled, never
            # left running past the loop that owns it.
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    async def _rescan_loop(self) -> None:
        while self.running:
            await self._sleep(self.config.rescan_seconds)
            if self.running:
                await self._rescan_once()

    async def _presence_loop(self) -> None:
        while self.running:
            await self.poll_presence_once()
            await self._sleep(self.config.poll_seconds)

    async def _run_group(self, watch_voice: bool) -> None:
        """Own every background loop in one TaskGroup (T3.4).

        A failure in any loop cancels its siblings; nothing outlives
        the group. The group also releases start() by setting the
        stopping event on the way out, however it ends.
        """
        try:
            async with asyncio.TaskGroup() as tg:
                tg.create_task(self._poll_loop())
                tg.create_task(self._send_loop())
                if self.config.rescan_seconds > 0:
                    tg.create_task(self._rescan_loop())
                if watch_voice:
                    tg.create_task(self._presence_loop())
        finally:
            if self._stopping is not None:
                self._stopping.set()

    def _install_signal_handlers(self) -> None:
        self._signal_loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            # Unix-only API: on Windows (or outside the main thread)
            # add_signal_handler is unavailable; run() still turns
            # KeyboardInterrupt into a clean stop there, and SIGTERM
            # has no fallback.
            with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                self._signal_loop.add_signal_handler(sig, self.stop)

    def _remove_signal_handlers(self) -> None:
        loop = self._signal_loop
        if loop is None:
            return
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                loop.remove_signal_handler(sig)
        self._signal_loop = None

    async def start(self) -> None:
        self._ensure_help()
        self._ensure_owner_commands()
        await self.load_config_plugins()
        if self._api is None:
            token = self._token or self.config.token
            if not token:
                from rootbot.config import load_token

                token = load_token()
            if isinstance(token, SecretStr):
                token = token.reveal()
            self.api = RootApi(
                token,
                timeout=self.config.request_timeout,
                record_dir=self.config.payload_dir,
            )
        api = self.api
        # The first live API call is where a bad token (RB-E002)
        # or an unreachable Root (RB-E003) surfaces; translate
        # both into the error table so startup fails with the
        # stable ID and the fix, not the adapter's raw error.
        try:
            self.self_id = api.self_id()
        except AuthError as e:
            raise SetupError(entry_for_id("RB-E002"), str(e)) from e
        except NetworkError as e:
            raise SetupError(entry_for_id("RB-E003"), str(e)) from e
        self.communities, source = self.discover()
        if not self.communities and not self.config.container_id:
            # Nothing configured and nothing discovered: the bot
            # has no community or container to listen to (RB-E012).
            raise SetupError(entry_for_id("RB-E012"))
        self.watcher = ChatWatcher(api, self.container_map(), self.self_id)
        primed = self.watcher.prime()
        log.info(
            f"serve: self={self.self_id} discovery={source} watching "
            f"{len(self.watcher.containers)} containers in "
            f"{len(self.communities)} communities, primed {primed} messages"
        )
        for cid, info in self.communities.items():
            log.info(f"serve: community {info.get('name')} ({cid})")
            for channel in info.get("channels", []):
                log.info(
                    f"serve: watch container {channel.id} ({channel.name}) "
                    f"[{info.get('name')}]"
                )
        await self.emit("on_ready", self)
        self.running = True
        self._started_at = self._now()
        self._stop_requested = False
        self._stopping = asyncio.Event()
        self._last_poll_at = None
        self._poll_consecutive_errors = 0
        self._last_poll_error = None
        self._last_poll_error_at = None
        self._send_queue = asyncio.Queue(maxsize=self.config.send_queue_size)
        self._install_signal_handlers()
        watch_voice = bool(
            self._events["on_voice_join"] or self._events["on_voice_leave"]
        )
        group = asyncio.ensure_future(self._run_group(watch_voice))
        try:
            await self._stopping.wait()
        finally:
            self.running = False
            group.cancel()
            try:
                await asyncio.wait_for(group, timeout=self.config.shutdown_timeout)
            except TimeoutError:
                log.warning(
                    f"serve: shutdown timed out after "
                    f"{self.config.shutdown_timeout:.1f}s; "
                    f"background tasks abandoned"
                )
            except asyncio.CancelledError:
                # start() itself was cancelled, or the group was: the
                # cancellation keeps propagating after cleanup.
                pass
            except Exception as e:
                log.info(f"serve: background task error: {e!r}")
            self._remove_signal_handlers()
            if self._send_queue is not None and not self._send_queue.empty():
                log.info(
                    f"serve: shutdown dropped {self._send_queue.qsize()} "
                    f"queued message(s)"
                )
            self._send_queue = None
            if self.watcher is not None:
                close = getattr(self.watcher, "close", None)
                if callable(close):
                    close()
            await self.emit("on_shutdown", self)
            self._shutdown_sync_executor()

    def stop(self) -> None:
        self.running = False
        self._stop_requested = True
        if self._stopping is not None:
            self._stopping.set()

    def run(self) -> None:
        """Run the bot until stopped.

        A missing or invalid configuration is a startup failure: it is
        printed as one clear line and exits non-zero, not a traceback.
        KeyboardInterrupt stays a clean, silent stop.
        """
        try:
            asyncio.run(self.start())
        except KeyboardInterrupt:
            pass
        except (ConfigError, AuthError, SetupError) as e:
            print(f"rootbot: cannot start: {e}", file=sys.stderr)
            raise SystemExit(1) from e
