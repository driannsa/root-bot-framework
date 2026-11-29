import asyncio
import contextlib
import signal
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any, cast, overload

from rootbot.cache import EntityCache
from rootbot.chat import ChatWatcher
from rootbot.client import RootApi
from rootbot.clock import Clock, as_clock
from rootbot.config import BotConfig, SecretStr
from rootbot.converters import parse_bool, parse_duration, parse_float, parse_int
from rootbot.errors import (
    AuthError,
    ConfigError,
    ConversionError,
    RootBotError,
    TooManyWaitersError,
    WaitTimeoutError,
)
from rootbot.logging import get_logger, register_secret
from rootbot.middleware import Middleware
from rootbot.models import Channel, Community, Member, Message, User
from rootbot.settings import (
    CommunitySettings,
    JsonSettingsStore,
    MemorySettingsStore,
    SettingsStore,
)
from rootbot.text import sanitize_mentions, split_message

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
        return fn

    def on(self, event_name: str) -> Callable[..., Any]:
        return self.event(name=event_name)

    def before_dispatch(self, fn: HookFn) -> HookFn:
        self._before.append(fn)
        return fn

    def after_dispatch(self, fn: HookFn) -> HookFn:
        self._after.append(fn)
        return fn

    def use(self, middleware: Middleware) -> Middleware:
        self._middleware.append(middleware)
        return middleware

    async def emit(self, name: str, *args: Any) -> None:
        for handler in self._events.get(name, []):
            try:
                await handler(*args)
            except Exception as e:
                log.info(f"serve: event error: {name}: {e!r}")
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
        waiter = _Waiter(event, check, future, user)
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

    def help_text(self, community_id: str | None = None) -> str:
        unique = {cmd.name: cmd for cmd in self.commands.values()}
        prefix = self.effective_prefix(community_id)
        lines = ["Available commands:"]
        for name in sorted(unique):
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
        """Register the built-in owner commands (``status``, ``shutdown``).

        Only when an owner is configured: without one the owner_only
        gate would refuse everyone, so the commands would be dead
        weight in help. Both run through the normal dispatch path, so
        the owner_only gate is the check, exactly like a user command
        registered with ``owner_only=True``.

        ``reload`` is deliberately absent: it reloads plugins, the
        plugin system lands in Phase 6, and a stub that pretends to
        reload would be worse than not offering the command.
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
                watcher.send(container_id, chunk)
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
            channels = self.api.list_channels(community_id)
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
        """Replace a community's settings, persisted through the store."""
        self.settings_store.save(community_id, settings)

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

        nxt = terminal
        for middleware in reversed(self._middleware):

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
            try:
                if await hook(ctx) is False:
                    return cmd is not None
            except Exception as e:
                log.info(f"serve: hook error: {e!r}")
                return cmd is not None
        if cmd is None:
            return False
        if cmd.owner_only and message.user_id != self.config.owner_id:
            log.info(
                f"serve: owner-only command {prefix}{name} refused "
                f"for {message.user_id}"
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
            try:
                await hook(ctx)
            except Exception as e:
                log.info(f"serve: hook error: {e!r}")
        return True

    def discover(self) -> tuple[dict[str, dict[str, Any]], str]:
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
        communities: dict[str, dict[str, Any]] = {}
        for cid, name in entries:
            if not cid:
                continue
            try:
                channels: list[Any] = self.api.list_channels(cid)
            except Exception as e:
                log.info(f"serve: GetExtended error: {e!r}")
                channels = []
            channels = [
                Channel.from_dict(c) if isinstance(c, dict) else c for c in channels
            ]
            communities[cid] = {"name": name, "channels": channels}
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

    def container_map(self) -> dict[str, str]:
        mapping = {}
        for cid, info in self.communities.items():
            for channel in info.get("channels", []):
                channel_id = channel["id"] if isinstance(channel, dict) else channel.id
                mapping[channel_id] = cid
        return mapping

    def rescan(self) -> None:
        watcher = self.watcher
        try:
            fresh, _source = self.discover()
        except Exception as e:
            log.info(f"serve: rescan error: {e!r}")
            return
        self.communities = fresh
        new_map = self.container_map()
        names = {}
        for info in fresh.values():
            for channel in info.get("channels", []):
                names[channel.id] = channel.name
        if watcher is not None:
            for cid in list(watcher.containers):
                if cid not in new_map:
                    watcher.remove_container(cid)
                    log.info(f"serve: unwatched container {cid}")
            for cid, comm_id in new_map.items():
                if cid not in watcher.containers:
                    primed = watcher.add_container(cid, comm_id)
                    comm_name = (fresh.get(comm_id) or {}).get("name")
                    log.info(
                        f"serve: watch container {cid} ({names.get(cid)}) "
                        f"[{comm_name}] primed {primed}"
                    )

    async def poll_presence_once(self) -> list[tuple[str, Any]]:
        events: list[tuple[str, Any]] = []
        primed = self._presence_primed
        current = {}
        for cid, info in self.communities.items():
            for channel in info.get("channels", []):
                if channel.type != 4:
                    continue
                try:
                    members = self.api.webrtc_presence(cid, channel.id)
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
                    for message in watcher.poll_all():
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
                self.rescan()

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
        self.self_id = api.self_id()
        self.communities, source = self.discover()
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
        except (ConfigError, AuthError) as e:
            print(f"rootbot: cannot start: {e}", file=sys.stderr)
            raise SystemExit(1) from e
