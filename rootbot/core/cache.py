from collections import OrderedDict
from typing import Any

from rootbot.core.models import Channel, Community, Member, User

__all__ = ["EntityCache"]


class EntityCache:
    """Bounded LRU cache of entity snapshots, filled by the framework.

    The cache is updated by discovery (communities and channels),
    by dispatch (the author of every message, as a user and as a
    member) and by explicit API fallback lookups such as
    ``Bot.fetch_channel``; on a miss, lookups fall back to the API
    where a fallback exists.

    Snapshot rule: entities are frozen dataclasses, and handlers
    receive the snapshot that was current when their event was
    dispatched. A cached entity never changes under you; to see
    changes, wait for the next event or re-fetch. There is no
    invalidation feed from the server (Root has no push channel), so
    a snapshot can be stale between polls by design.
    """

    def __init__(self, maxsize: int = 1024):
        if maxsize < 1:
            raise ValueError("maxsize must be positive")
        self.maxsize = maxsize
        self._store: OrderedDict[tuple[str, str], Any] = OrderedDict()

    def __len__(self) -> int:
        return len(self._store)

    def put(self, kind: str, entity_id: str, entity: Any) -> None:
        key = (kind, entity_id)
        self._store[key] = entity
        self._store.move_to_end(key)
        while len(self._store) > self.maxsize:
            self._store.popitem(last=False)

    def get(self, kind: str, entity_id: str) -> Any:
        key = (kind, entity_id)
        entity = self._store.get(key)
        if entity is not None:
            self._store.move_to_end(key)
        return entity

    def discard(self, kind: str, entity_id: str) -> None:
        self._store.pop((kind, entity_id), None)

    def clear(self) -> None:
        self._store.clear()

    def put_user(self, user: User) -> None:
        self.put("user", user.id, user)

    def get_user(self, user_id: str) -> User | None:
        value = self.get("user", user_id)
        return value if isinstance(value, User) else None

    def put_channel(self, channel: Channel) -> None:
        self.put("channel", channel.id, channel)

    def get_channel(self, channel_id: str) -> Channel | None:
        value = self.get("channel", channel_id)
        return value if isinstance(value, Channel) else None

    def put_community(self, community: Community) -> None:
        self.put("community", community.id, community)

    def get_community(self, community_id: str) -> Community | None:
        value = self.get("community", community_id)
        return value if isinstance(value, Community) else None

    def put_member(self, member: Member) -> None:
        self.put("member", f"{member.community_id}:{member.user_id}", member)

    def get_member(self, community_id: str, user_id: str) -> Member | None:
        value = self.get("member", f"{community_id}:{user_id}")
        return value if isinstance(value, Member) else None

    def find_users_by_name(self, name: str) -> list[User]:
        """Cached users whose name matches (case-insensitive)."""
        wanted = name.casefold()
        return [
            entity
            for (kind, _id), entity in self._store.items()
            if kind == "user"
            and isinstance(entity, User)
            and (entity.name or "").casefold() == wanted
        ]

    def find_members_by_name(self, name: str) -> list[Member]:
        """Cached members whose name matches (case-insensitive)."""
        wanted = name.casefold()
        return [
            entity
            for (kind, _id), entity in self._store.items()
            if kind == "member"
            and isinstance(entity, Member)
            and (entity.name or "").casefold() == wanted
        ]

    def find_channels_by_name(self, name: str) -> list[Channel]:
        """Cached channels whose name matches (case-insensitive)."""
        wanted = name.casefold()
        return [
            entity
            for (kind, _id), entity in self._store.items()
            if kind == "channel"
            and isinstance(entity, Channel)
            and (entity.name or "").casefold() == wanted
        ]


# Compatibility: this module moved from rootbot.cache to
# rootbot.core.cache in the restructure; rootbot.cache remains as a
# re-export shim until the next minor bump. Public classes keep their
# historical __module__ so introspection (including the public API
# snapshot), reprs and pickling through the old path are unchanged.
for _name in __all__:
    _obj = globals()[_name]
    if isinstance(_obj, type) and _obj.__module__ == __name__:
        _obj.__module__ = "rootbot.cache"
del _name, _obj
