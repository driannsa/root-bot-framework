import logging
from collections import deque
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from rootbot.clock import Clock, monotonic_of
from rootbot.logging import get_logger

if TYPE_CHECKING:
    from rootbot.core.bot import Context

__all__ = ["logging_middleware", "permission_middleware", "rate_limit_middleware"]

NextFn = Callable[[], Awaitable[object]]
Middleware = Callable[["Context", NextFn], Awaitable[object]]


def logging_middleware(logger: logging.Logger | None = None) -> Middleware:
    log = logger or get_logger("rootbot.bot")

    async def middleware(ctx: "Context", nxt: NextFn) -> object:
        log.info(
            f"serve: middleware: {ctx.command} from "
            f"{ctx.message.user_name or ctx.author_id} args={ctx.args!r}"
        )
        try:
            result = await nxt()
        except Exception as e:
            log.info(f"serve: middleware: {ctx.command} raised {e!r}")
            raise
        log.info(f"serve: middleware: {ctx.command} done")
        return result

    return middleware


def permission_middleware(
    check: Callable[["Context"], bool],
    reply: str | None = None,
) -> Middleware:
    """Gate every command behind a predicate on the context.

    When ``check(ctx)`` is false the handler never runs; ``reply`` (if
    given) is sent back so the refusal is visible instead of silent.
    For a single command, prefer the per-command ``owner_only`` flag;
    this built-in is for rules that span commands (owner-only bots,
    allow-listed communities, maintenance mode).
    """

    async def middleware(ctx: "Context", nxt: NextFn) -> object:
        if not check(ctx):
            if reply:
                await ctx.reply(reply)
            return None
        return await nxt()

    return middleware


def rate_limit_middleware(
    limit: int = 5,
    per_seconds: float = 60.0,
    clock: Clock | Callable[[], float] | None = None,
    reply: str | None = None,
) -> Middleware:
    now = monotonic_of(clock)
    buckets: dict[tuple[str, str], deque[float]] = {}

    async def middleware(ctx: "Context", nxt: NextFn) -> object:
        key = (ctx.command, ctx.author_id)
        moment = now()
        bucket = buckets.setdefault(key, deque())
        while bucket and moment - bucket[0] >= per_seconds:
            bucket.popleft()
        if len(bucket) >= limit:
            if reply:
                await ctx.reply(reply)
            return None
        bucket.append(moment)
        return await nxt()

    return middleware
