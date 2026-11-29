"""Injectable clock for all async time-dependent framework code (ADR-004).

Everything in the Bot that waits or compares times — the poll interval,
the community rescan, command cooldowns, health ageing — reads a
:class:`Clock`, so tests can substitute ``rootbot.testing.FakeClock``
and control time instead of sleeping for real.

The synchronous ``RootApi`` client deliberately does not use this
clock: it is a blocking urllib client whose retry delays come from an
injectable sync ``sleep`` callable fed by the same ``RetryPolicy``
math. See ADR-004 for the split.
"""

import asyncio
import time
from collections.abc import Callable
from typing import Protocol, runtime_checkable

__all__ = ["CallableClock", "Clock", "SystemClock"]


@runtime_checkable
class Clock(Protocol):
    """The framework's time source: a monotonic reading plus async sleep."""

    def monotonic(self) -> float: ...

    async def sleep(self, seconds: float) -> None: ...


class SystemClock:
    """The production clock: ``time.monotonic`` and ``asyncio.sleep``."""

    def monotonic(self) -> float:
        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class CallableClock:
    """Adapter for the pre-Phase-3 ``clock=`` argument: a bare callable.

    ``monotonic()`` delegates to the callable; ``sleep()`` falls back to
    real ``asyncio.sleep``, since a bare callable cannot be woken early.
    Kept so existing ``Bot(clock=some_callable)`` code keeps working.
    """

    def __init__(self, fn: Callable[[], float]) -> None:
        self._fn = fn

    def monotonic(self) -> float:
        return float(self._fn())

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


def as_clock(clock: Clock | Callable[[], float] | None) -> Clock:
    """Normalise a ``clock=`` argument to a :class:`Clock`."""
    if clock is None:
        return SystemClock()
    if isinstance(clock, Clock):
        return clock
    return CallableClock(clock)


def monotonic_of(clock: Clock | Callable[[], float] | None) -> Callable[[], float]:
    """Return a plain ``() -> float`` reading for sync-style call sites."""
    if clock is None:
        return time.monotonic
    if isinstance(clock, Clock):
        return clock.monotonic
    return clock
