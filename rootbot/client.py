"""Compatibility shim: this module moved to :mod:`rootbot.core.client`.

The historical path remains importable until the next minor bump and
re-exports the public surface of its new home unchanged. New code
should import from ``rootbot.core.client``.
"""

from rootbot.core.client import RetryPolicy, RootApi

__all__ = ["RetryPolicy", "RootApi"]
