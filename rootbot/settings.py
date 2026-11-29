"""Per-community settings with a pluggable storage backend (ADR-006).

A community can override the bot's command prefix and disable
individual commands (and, from Phase 6, plugins), and can carry
bot-specific settings: the music bot reads the ``autoplay`` and
``idle_leave_seconds`` overrides from here (Phase 5, T5.6).
Settings live behind the :class:`SettingsStore` protocol; the
default backend is one JSON file, and a Bot without a settings
file uses an in-memory store that always returns defaults, so
behaviour is unchanged until someone actually configures a
community.
"""

import json
import os
from dataclasses import dataclass, field
from typing import Any, Protocol

from rootbot.logging import get_logger

log = get_logger("rootbot.settings")

__all__ = [
    "CommunitySettings",
    "JsonSettingsStore",
    "MemorySettingsStore",
    "SettingsStore",
]


@dataclass(frozen=True)
class CommunitySettings:
    """One community's overrides. An all-default instance means
    "no overrides": the global BotConfig applies in full.

    ``autoplay`` and ``idle_leave_seconds`` are the music settings
    (T5.6): ``None`` means "no override", and the music bot falls
    back to its runtime toggle / built-in default, which is exactly
    the pre-Phase-5 behaviour.
    """

    prefix: str | None = None
    disabled_commands: frozenset[str] = field(default_factory=frozenset)
    disabled_plugins: frozenset[str] = field(default_factory=frozenset)
    autoplay: bool | None = None
    idle_leave_seconds: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "prefix": self.prefix,
            "disabled_commands": sorted(self.disabled_commands),
            "disabled_plugins": sorted(self.disabled_plugins),
            "autoplay": self.autoplay,
            "idle_leave_seconds": self.idle_leave_seconds,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CommunitySettings":
        """Tolerant parse: wrong-typed fields fall back to defaults."""
        prefix = data.get("prefix")
        if not isinstance(prefix, str) or not prefix:
            prefix = None
        autoplay = data.get("autoplay")
        if not isinstance(autoplay, bool):
            autoplay = None
        idle = data.get("idle_leave_seconds")
        if not isinstance(idle, int) or isinstance(idle, bool) or idle <= 0:
            idle = None
        return cls(
            prefix=prefix,
            disabled_commands=_str_set(data.get("disabled_commands")),
            disabled_plugins=_str_set(data.get("disabled_plugins")),
            autoplay=autoplay,
            idle_leave_seconds=idle,
        )


def _str_set(value: object) -> frozenset[str]:
    if isinstance(value, list):
        return frozenset(item for item in value if isinstance(item, str))
    return frozenset()


class SettingsStore(Protocol):
    """Where per-community settings live (ADR-006).

    ``load`` returns an all-default :class:`CommunitySettings` for a
    community with nothing stored; it never raises for missing or
    corrupt data. ``save`` replaces the community's whole record.
    """

    def load(self, community_id: str) -> CommunitySettings: ...

    def save(self, community_id: str, settings: CommunitySettings) -> None: ...

    def delete(self, community_id: str) -> None: ...


class MemorySettingsStore:
    """In-memory store: the default when no settings file is set."""

    def __init__(self) -> None:
        self._data: dict[str, CommunitySettings] = {}

    def load(self, community_id: str) -> CommunitySettings:
        return self._data.get(community_id, CommunitySettings())

    def save(self, community_id: str, settings: CommunitySettings) -> None:
        self._data[community_id] = settings

    def delete(self, community_id: str) -> None:
        self._data.pop(community_id, None)


class JsonSettingsStore:
    """Settings in one JSON file: ``{community_id: {record}}``.

    The file is read once and cached; saves update the cache and
    rewrite the file atomically (tmp file + ``os.replace``). A
    corrupt or unreadable file degrades to "no settings anywhere"
    with a warning, never a crash (ADR-006).
    """

    def __init__(self, path: str) -> None:
        self._path = path
        self._data: dict[str, CommunitySettings] | None = None

    def _load_all(self) -> dict[str, CommunitySettings]:
        if self._data is not None:
            return self._data
        data: dict[str, CommunitySettings] = {}
        try:
            with open(self._path, encoding="utf-8") as fh:
                raw = json.load(fh)
        except FileNotFoundError:
            raw = {}
        except (OSError, ValueError) as e:
            log.warning(
                f"settings: {self._path} is corrupt or unreadable "
                f"({e!r}); using defaults everywhere"
            )
            raw = {}
        if isinstance(raw, dict):
            for community_id, record in raw.items():
                if isinstance(record, dict):
                    data[community_id] = CommunitySettings.from_dict(record)
        elif raw:
            log.warning(
                f"settings: {self._path} does not hold a JSON object; "
                f"using defaults everywhere"
            )
        self._data = data
        return data

    def _flush(self) -> None:
        data = self._load_all()
        payload = {cid: record.to_dict() for cid, record in data.items()}
        directory = os.path.dirname(os.path.abspath(self._path))
        os.makedirs(directory, exist_ok=True)
        tmp = self._path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, sort_keys=True)
            os.replace(tmp, self._path)
        except OSError as e:
            log.warning(
                f"settings: could not write {self._path} ({e!r}); "
                f"settings kept in memory only"
            )

    def load(self, community_id: str) -> CommunitySettings:
        return self._load_all().get(community_id, CommunitySettings())

    def save(self, community_id: str, settings: CommunitySettings) -> None:
        self._load_all()[community_id] = settings
        self._flush()

    def delete(self, community_id: str) -> None:
        data = self._load_all()
        if community_id in data:
            del data[community_id]
            self._flush()
