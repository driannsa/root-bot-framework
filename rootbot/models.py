"""Compatibility shim: this module moved to :mod:`rootbot.core.models`.

The historical path remains importable until the next minor bump and
re-exports the public surface of its new home unchanged. New code
should import from ``rootbot.core.models``.
"""

from rootbot.core.models import (
    Channel,
    Community,
    Member,
    Message,
    Role,
    Track,
    User,
    VoiceMember,
)

__all__ = [
    "Channel",
    "Community",
    "Member",
    "Message",
    "Role",
    "Track",
    "User",
    "VoiceMember",
]
