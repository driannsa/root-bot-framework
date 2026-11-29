"""Compatibility shim: this module moved to :mod:`rootbot.core.cache`.

The historical path remains importable until the next minor bump and
re-exports the public surface of its new home unchanged. New code
should import from ``rootbot.core.cache``.
"""

from rootbot.core.cache import EntityCache

__all__ = ["EntityCache"]
