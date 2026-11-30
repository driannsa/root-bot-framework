from dataclasses import replace
from typing import Any

from rootbot.adapters.root.client import RootApi
from rootbot.core.models import Message


def _as_message(
    raw: Message | dict[str, Any], container_id: str, community_id: str
) -> Message:
    msg = raw if isinstance(raw, Message) else Message.from_dict(raw)
    return replace(msg, container_id=container_id, community_id=community_id)


class ChatWatcher:
    def __init__(self, api: RootApi, containers: dict[str, str], self_id: str | None):
        self.api = api
        self.containers = dict(containers)
        self.self_id = self_id
        self.seen: set[str] = set()
        self.closed = False

    def close(self) -> None:
        """Mark the watcher closed (Bot calls this on shutdown, T3.4)."""
        self.closed = True

    def _fetch(self, container_id: str, limit: int = 20) -> list[Message]:
        community_id = self.containers[container_id]
        raw = self.api.list_messages(container_id, community_id, limit=limit)
        return [_as_message(m, container_id, community_id) for m in raw]

    def fetch(self, container_id: str, limit: int = 20) -> list[Message]:
        return self._fetch(container_id, limit)

    def prime(self) -> int:
        count = 0
        for cid in list(self.containers):
            count += self.prime_container(cid)
        return count

    def prime_container(self, container_id: str) -> int:
        count = 0
        for msg in self._fetch(container_id):
            self.seen.add(msg.id)
            count += 1
        return count

    def add_container(self, container_id: str, community_id: str) -> int:
        self.containers[container_id] = community_id
        return self.prime_container(container_id)

    def remove_container(self, container_id: str) -> None:
        self.containers.pop(container_id, None)

    def poll_all(self) -> list[Message]:
        fresh = []
        for cid in list(self.containers):
            for msg in self._fetch(cid):
                if msg.id in self.seen:
                    continue
                self.seen.add(msg.id)
                if msg.user_id == self.self_id:
                    continue
                if not msg.content:
                    continue
                fresh.append(msg)
        fresh.reverse()
        return fresh

    def poll(self) -> list[Message]:
        fresh = []
        for msg in self.poll_all():
            text = msg.content.strip() if msg.content else ""
            if not text.startswith("!") and not (len(text) == 1 and text.isdigit()):
                continue
            fresh.append(msg)
        return fresh

    def send(self, container_id: str, text: str) -> str | None:
        return self.api.send_message(container_id, self.containers[container_id], text)

    def edit(self, container_id: str, message_id: str, text: str) -> str | None:
        return self.api.edit_message(
            container_id, self.containers[container_id], message_id, text
        )

    def pin(self, container_id: str, message_id: str) -> bool:
        return self.api.pin_message(
            container_id, self.containers[container_id], message_id
        )

    def pins(self, container_id: str) -> list[Message]:
        return self.api.list_pins(container_id, self.containers[container_id])
