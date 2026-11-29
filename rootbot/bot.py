"""Compatibility shim: this module moved to :mod:`rootbot.core.bot`.

The historical path remains importable until the next minor bump and
re-exports the public surface of its new home unchanged. New code
should import from ``rootbot.core.bot``.
"""

from rootbot.core.bot import Bot, Command, Context, Health

__all__ = ["Bot", "Command", "Context", "Health"]
