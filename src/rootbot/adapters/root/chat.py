import threading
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
        # Guards ``containers``/``seen``/``closed``: poll_all() now
        # runs in a worker thread (Bot._poll_loop offloads it) while
        # rescan and priming still run on the event-loop thread.
        # The lock is never held across HTTP: fetch outside, apply
        # under the lock.
        self._lock = threading.RLock()

    def close(self) -> None:
        """Mark the watcher closed (Bot calls this on shutdown, T3.4)."""
        with self._lock:
            self.closed = True

    def _community_id(self, container_id: str) -> str:
        with self._lock:
            return self.containers[container_id]

    def _fetch_for(
        self, container_id: str, community_id: str, limit: int = 20
    ) -> list[Message]:
        raw = self.api.list_messages(container_id, community_id, limit=limit)
        return [_as_message(m, container_id, community_id) for m in raw]

    def _fetch(self, container_id: str, limit: int = 20) -> list[Message]:
        community_id = self._community_id(container_id)
        return self._fetch_for(container_id, community_id, limit)

    def fetch(self, container_id: str, limit: int = 20) -> list[Message]:
        return self._fetch(container_id, limit)

    def prime(self) -> int:
        with self._lock:
            container_ids = list(self.containers)
        count = 0
        for cid in container_ids:
            count += self.prime_container(cid)
        return count

    def prime_container(self, container_id: str) -> int:
        fetched = self._fetch(container_id)
        count = 0
        with self._lock:
            for msg in fetched:
                self.seen.add(msg.id)
                count += 1
        return count

    def add_container(self, container_id: str, community_id: str) -> int:
        # Fetch BEFORE the container becomes visible: a threaded
        # poll_all() must never observe a container whose existing
        # messages are not yet primed into ``seen``, or it would
        # dispatch that history as fresh. The insert and the seen
        # adds land in one lock hold, so visibility and priming are
        # atomic from poll_all()'s perspective.
        fetched = self._fetch_for(container_id, community_id)
        with self._lock:
            self.containers[container_id] = community_id
            for msg in fetched:
                self.seen.add(msg.id)
        return len(fetched)

    def _containers_snapshot(self) -> dict[str, str]:
        """A locked copy of the container map, so Bot.rescan can diff
        against it without reading ``containers`` unsynchronized
        while a threaded poll_all() is running."""
        with self._lock:
            return dict(self.containers)

    def remove_container(self, container_id: str) -> None:
        with self._lock:
            self.containers.pop(container_id, None)

    def poll_all(self) -> list[Message]:
        with self._lock:
            items = list(self.containers.items())
            self_id = self.self_id
        fresh: list[Message] = []
        for cid, community_id in items:
            fetched = self._fetch_for(cid, community_id)
            with self._lock:
                for msg in fetched:
                    if msg.id in self.seen:
                        continue
                    self.seen.add(msg.id)
                    if msg.user_id == self_id:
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
        return self.api.send_message(
            container_id, self._community_id(container_id), text
        )

    def edit(self, container_id: str, message_id: str, text: str) -> str | None:
        return self.api.edit_message(
            container_id, self._community_id(container_id), message_id, text
        )

    def pin(self, container_id: str, message_id: str) -> bool:
        return self.api.pin_message(
            container_id, self._community_id(container_id), message_id
        )

    def pins(self, container_id: str) -> list[Message]:
        return self.api.list_pins(container_id, self._community_id(container_id))
