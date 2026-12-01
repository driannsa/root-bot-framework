"""Threading regressions for ChatWatcher.

Since Bot._poll_loop offloads poll_all() to a worker thread, watcher
state is shared between that thread and the event-loop thread
(rescan/priming). These tests pin the two properties that threading
must not break: a newly added container's history is primed before
the container is visible to poll_all(), and rescan's view of the
container map comes from a locked snapshot.
"""

import threading

from rootbot.adapters.root.chat import ChatWatcher

TA = "ta"
CA = "ca"
TB = "tb"
CB = "cb"
BOT = "bot"
USER = "user"


def _msg(mid, user, content):
    return {"id": mid, "user_id": user, "content": content, "container_id": None}


class _GatedApi:
    """list_messages for TB blocks on its FIRST call until released,
    so the test can poll while an add_container prime is in flight."""

    def __init__(self):
        self.store = {TA: [], TB: [_msg("old1", USER, "history")]}
        self.prime_started = threading.Event()
        self.release_prime = threading.Event()
        self._tb_calls = 0
        self._lock = threading.Lock()

    def list_messages(self, container_id, community_id, limit=20):
        if container_id == TB:
            with self._lock:
                self._tb_calls += 1
                first = self._tb_calls == 1
            if first:
                self.prime_started.set()
                assert self.release_prime.wait(timeout=10)
        return [dict(m) for m in self.store.get(container_id, [])]


def test_add_container_never_exposes_unprimed_history_to_poll():
    api = _GatedApi()
    watcher = ChatWatcher(api, {TA: CA}, BOT)
    result = {}

    def _add():
        result["primed"] = watcher.add_container(TB, CB)

    thread = threading.Thread(target=_add)
    thread.start()
    assert api.prime_started.wait(timeout=10)
    # The prime fetch is in flight. A poll now (as the threaded
    # _poll_loop runs it) must not observe TB at all: with the old
    # insert-then-prime order it would fetch TB's history here and
    # dispatch it as fresh.
    assert watcher.poll_all() == []
    assert TB not in watcher._containers_snapshot()
    api.release_prime.set()
    thread.join(timeout=10)
    assert result["primed"] == 1
    # The history landed in seen, not in a dispatch: still nothing.
    assert watcher.poll_all() == []


def test_containers_snapshot_is_a_locked_copy():
    api = _GatedApi()
    watcher = ChatWatcher(api, {TA: CA}, BOT)
    snapshot = watcher._containers_snapshot()
    assert snapshot == {TA: CA}
    snapshot[TB] = CB
    assert TB not in watcher._containers_snapshot()
