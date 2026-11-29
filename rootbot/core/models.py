"""Entity and event models: frozen, slotted dataclasses.

Handlers receive snapshots. An instance never changes after creation
(``frozen=True``); when the world changes, the framework builds a new
instance and delivers it with the next event. Code that needs fresher
data re-fetches through the Bot (for example ``Bot.fetch_channel``)
instead of mutating a model it was handed.
"""

from dataclasses import dataclass, field, fields
from typing import Any, Self, cast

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


class DictBridge:
    __slots__ = ()

    def __getitem__(self, key: str) -> Any:
        try:
            return getattr(self, key)
        except AttributeError:
            raise KeyError(key) from None

    def __contains__(self, key: object) -> bool:
        return key in {f.name for f in fields(cast(Any, self))}

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def keys(self) -> list[str]:
        return [f.name for f in fields(cast(Any, self))]

    def to_dict(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(cast(Any, self))}


@dataclass(frozen=True, slots=True)
class Message(DictBridge):
    id: str
    user_id: str | None = None
    user_name: str | None = None
    content: str | None = None
    container_id: str | None = None
    community_id: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass(frozen=True, slots=True)
class Channel(DictBridge):
    id: str
    name: str | None = None
    type: int | None = None
    members: list[str] = field(default_factory=list)
    community_id: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass(frozen=True, slots=True)
class Community(DictBridge):
    id: str
    name: str | None = None
    default_channel_id: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass(frozen=True, slots=True)
class User(DictBridge):
    id: str
    name: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass(frozen=True, slots=True)
class Role(DictBridge):
    id: str
    name: str | None = None
    community_id: str | None = None


@dataclass(frozen=True, slots=True)
class Member(DictBridge):
    user_id: str
    community_id: str | None = None
    name: str | None = None
    roles: list[Any] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class VoiceMember(DictBridge):
    user_id: str
    channel_id: str | None = None
    community_id: str | None = None
    is_muted: bool = False
    is_deafened: bool = False
    is_video: bool = False
    is_screen: bool = False


@dataclass(frozen=True, slots=True)
class Track(DictBridge):
    title: str
    url: str
    duration: int | None = None
    author: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


# Compatibility: this module moved from rootbot.models to
# rootbot.core.models in the restructure; rootbot.models remains as a
# re-export shim until the next minor bump. Public classes keep their
# historical __module__ so introspection (including the public API
# snapshot), reprs and pickling through the old path are unchanged.
for _name in __all__:
    _obj = globals()[_name]
    if isinstance(_obj, type) and _obj.__module__ == __name__:
        _obj.__module__ = "rootbot.models"
del _name, _obj
