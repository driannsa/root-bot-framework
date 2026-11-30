"""Test doubles for framework consumers (PROVISIONAL, Std section 4).

Everything in this module is provisional: it is excluded from
the framework's stability promise, and its surface may change
in any release. The doubles mirror the framework's own test
needs (a controllable clock, an in-memory Root API, a fake
voice player and voice backend, a fake track provider) so
plugin authors can test against the same seams the framework
tests use.
"""

import asyncio
from collections.abc import Callable
from typing import Any, cast

from rootbot.core.models import Channel, Community, Message, Track, VoiceMember
from rootbot.core.plugins import VoiceConnection

__all__ = [
    "FakeClock",
    "FakePlayer",
    "FakeRootApi",
    "FakeTrackProvider",
    "FakeVoiceBackend",
    "fake_channel",
    "fake_community",
    "fake_message",
    "fake_voice_member",
    "load_payload_fixture",
    "wait_until",
]


class FakeClock:
    """A Clock whose time only moves when the test calls advance().

    Implements the ``rootbot.clock.Clock`` protocol with the waiter
    design from the hardening plan: ``sleep()`` registers a future that
    ``advance()`` resolves once its deadline passes, so code under test
    must be driven with ``advance()`` plus ``await asyncio.sleep(0)``
    to let woken tasks run. The clock object is also callable
    (``clock()`` == ``clock.monotonic()``) for call sites written
    against the pre-Phase-3 callable style.
    """

    def __init__(self, start: float = 1000.0):
        self.moment = start
        self.sleeps: list[float] = []
        self._waiters: list[tuple[float, asyncio.Future[None]]] = []

    def __call__(self) -> float:
        return self.monotonic()

    def monotonic(self) -> float:
        return self.moment

    def advance(self, seconds: float) -> None:
        self.moment += seconds
        for item in list(self._waiters):
            wake_at, future = item
            if wake_at <= self.moment:
                self._waiters.remove(item)
                if not future.done():
                    future.set_result(None)

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        if seconds <= 0:
            return
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        entry = (self.moment + seconds, future)
        self._waiters.append(entry)
        try:
            await future
        finally:
            if entry in self._waiters:
                self._waiters.remove(entry)


def load_payload_fixture(path: str) -> dict[str, Any]:
    """Load and validate a recorded payload fixture (ADR-008).

    Returns the fixture as a dict with ``bytes`` values for ``request``
    and ``response``. Raises ValueError for anything that is not a
    version-1 fixture.
    """
    import base64
    import json

    with open(path) as fh:
        data = json.load(fh)
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError(f"not a version-1 payload fixture: {path}")
    for key in ("service", "method", "request", "response", "error"):
        if key not in data:
            raise ValueError(f"payload fixture {path} is missing {key!r}")
    out = dict(data)
    out["request"] = base64.b64decode(data["request"])
    response = data["response"]
    out["response"] = base64.b64decode(response) if response is not None else None
    return out


class FakeRootApi:
    def __init__(
        self,
        self_id: str = "bot-user",
        communities: list[Community] | None = None,
        channels: dict[str, list[Channel]] | None = None,
        messages: dict[str | None, list[Message]] | None = None,
        presence: dict[tuple[str, str], list[VoiceMember]] | None = None,
    ):
        self._self_id = self_id
        self._communities = list(communities or [])
        self._channels = dict(channels or {})
        self._messages = {cid: list(msgs) for cid, msgs in (messages or {}).items()}
        self._presence = dict(presence or {})
        self.sent: list[tuple[str, str, str]] = []
        self.edited: list[tuple[str, str, str]] = []
        self.pinned: list[tuple[str, str]] = []
        self.deleted: list[tuple[str, str, str]] = []
        self._counter = 0

    def _next_id(self) -> str:
        self._counter += 1
        return f"fake-msg-{self._counter}"

    def self_id(self) -> str:
        return self._self_id

    def get_self(self) -> bytes:
        return b""

    def list_communities(self) -> list[Community]:
        return list(self._communities)

    def list_channels(self, community_id: str) -> list[Channel]:
        return list(self._channels.get(community_id, []))

    def list_messages(
        self, container_id: str, community_id: str, limit: int = 20
    ) -> list[Message]:
        return list(self._messages.get(container_id, []))[:limit]

    def add_message(self, message: Message) -> None:
        self._messages.setdefault(message.container_id, []).insert(0, message)

    def send_message(self, container_id: str, community_id: str, text: str) -> str:
        mid = self._next_id()
        self.sent.append((container_id, community_id, text))
        self.add_message(
            Message(
                id=mid,
                user_id=self._self_id,
                content=text,
                container_id=container_id,
                community_id=community_id,
            )
        )
        return mid

    def edit_message(
        self, container_id: str, community_id: str, message_id: str, text: str
    ) -> str:
        self.edited.append((container_id, message_id, text))
        return message_id

    def delete_message(
        self, container_id: str, community_id: str, message_id: str
    ) -> bool:
        self.deleted.append((container_id, community_id, message_id))
        return True

    def pin_message(
        self, container_id: str, community_id: str, message_id: str
    ) -> bool:
        self.pinned.append((container_id, message_id))
        return True

    def list_pins(self, container_id: str, community_id: str) -> list[Message]:
        return []

    def webrtc_presence(
        self, community_id: str, container_id: str
    ) -> list[VoiceMember]:
        return list(self._presence.get((community_id, container_id), []))

    def webrtc_members(self, community_id: str, container_id: str) -> list[str]:
        return [m.user_id for m in self.webrtc_presence(community_id, container_id)]

    def set_presence(
        self, community_id: str, container_id: str, members: list[VoiceMember]
    ) -> None:
        self._presence[(community_id, container_id)] = list(members)

    def session_create(
        self, community_id: str, container_id: str
    ) -> tuple[int | None, str, str]:
        return 2, "wss://fake.invalid", "fake-jwt"


class FakePlayer:
    """In-memory ``VoicePlayer`` for bot-logic tests (ADR-005).

    Records what it was asked to play instead of touching LiveKit.
    The stream methods pass their input through as the "process",
    so assertions can see exactly what the code under test produced;
    ``play_process`` appends it to :attr:`played`. Set
    :attr:`fail_connect` to script a join failure. Processes handed
    to the fake that know how to ``stop()`` (owned processes) are
    stopped by ``stop_current``/``disconnect``, like the real thing.
    """

    def __init__(self, fail_connect: bool = False):
        self.connected = False
        self.dropped = False
        self.on_disconnect: Any = None
        self.gain = 1.0
        self.paused = False
        self.last_elapsed = 0.0
        self.played: list[Any] = []
        self.streamed: list[tuple[str, float]] = []
        self.proc: Any = None
        self.feed: Any = None
        self.fail_connect = fail_connect

    async def connect(self) -> None:
        if self.fail_connect:
            raise RuntimeError("fake voice join failure")
        self.connected = True
        self.dropped = False

    async def disconnect(self) -> None:
        self.stop_current()
        self.connected = False
        self.dropped = False

    def simulate_drop(self, elapsed: float | None = None) -> None:
        """Pretend the transport dropped mid-session.

        The session reports not-connected and dropped, and the
        ``on_disconnect`` callback fires, mirroring the real
        player's room event. ``elapsed`` sets how much of the
        current track had played when the drop hit. A playback in
        flight is the caller's to interrupt (raise from
        ``play_process``), the way a dead room interrupts it.
        """
        if elapsed is not None:
            self.last_elapsed = elapsed
        self.connected = False
        self.dropped = True
        if self.on_disconnect is not None:
            self.on_disconnect()

    async def play_process(self, proc: Any) -> None:
        self.proc = proc
        self.played.append(proc)

    def stream_url(self, url: str, seek: float = 0) -> Any:
        self.streamed.append((url, seek))
        return url

    async def open_url_stream(
        self, url: str, seek: float = 0, policy: Any = None
    ) -> Any:
        """The fake fetches nothing: the URL is its own stream.

        Delegates to :meth:`stream_url`, so subclasses that script
        it (an expired URL raising, say) keep working unchanged;
        the fetch slot of the returned pair is None.
        """
        return self.stream_url(url, seek=seek), None

    def stream_feed(self, feed_proc: Any, seek: float = 0) -> Any:
        self.feed = feed_proc
        return feed_proc

    def stream_ytdlp(self, url: str, seek: float = 0) -> Any:
        return url

    def stop_current(self) -> None:
        for owned in (self.proc, self.feed):
            stop = getattr(owned, "stop", None)
            if callable(stop):
                stop()
        self.proc = None
        self.feed = None

    def set_paused(self, value: bool) -> None:
        self.paused = value

    def played_seconds(self) -> float:
        return self.last_elapsed


class FakeVoiceBackend:
    """PROVISIONAL injectable voice backend for tests (Std section 4).

    The framework-supported replacement for reaching into a
    plugin's context to hand-build a voice connection around a
    fake player. A test constructs one, hands it to the code
    under test through its public injection point (the music
    example: the ``voice_backend`` argument of ``ServeBot`` and
    ``MusicPlugin``), scripts the player the next connection
    should wrap with :meth:`script`, and the plugin's
    ``preset_voice()`` hook (or :meth:`connect` directly) builds
    a REAL framework ``VoiceConnection`` around that player.
    Everything the engine then does (state, position, drop
    handling, leave) is the framework's own connection
    behaviour; only the transport is faked.

    The backend must be bound to a Bot before :meth:`connect`
    is used: the composition root that owns the Bot does it (a
    ``ServeBot`` handed a backend binds it), or the test calls
    :meth:`bind` itself.
    """

    def __init__(self, player: Any = None):
        self.player: Any = player if player is not None else FakePlayer()
        self.connections: list[VoiceConnection] = []
        self._bot: Any = None

    def bind(self, bot: Any) -> "FakeVoiceBackend":
        """Attach the backend to a Bot; returns self for chaining."""
        self._bot = bot
        return self

    def script(self, player: Any) -> Any:
        """Set the player the next connection wraps; returns it."""
        self.player = player
        return player

    def connect(
        self, plugin_name: str, community_id: str, channel_id: str
    ) -> VoiceConnection:
        """A real VoiceConnection around the scripted player."""
        if self._bot is None:
            raise RuntimeError(
                "FakeVoiceBackend.connect called before bind(bot): "
                "hand the backend to the composition root or call bind()"
            )
        conn = VoiceConnection(
            self._bot, plugin_name, community_id, channel_id, self.player
        )
        self.connections.append(conn)
        return conn


async def wait_until(
    condition: asyncio.Event | Callable[[], bool],
    *,
    clock: FakeClock | None = None,
    budget: int = 200,
    state: str | Callable[[], str] | None = None,
) -> None:
    """Pump the event loop until ``condition`` holds (Std section 31).

    The one test-wait helper: ``condition`` is an event with an
    ``is_set()`` method (an ``asyncio.Event``, or a
    ``threading.Event`` for executor-thread gates) or a zero-arg
    callable returning a bool. Each round yields to
    the loop a few times so tasks in flight make progress; when
    ``clock`` (a FakeClock) is given it is advanced a step each
    round, so code sleeping on the clock progresses too (the
    pump-until-done pattern the reconnect tests established).
    After ``budget`` rounds without the condition holding, raises
    AssertionError, with ``state`` (a string, or a zero-arg
    callable returning one) in the message, instead of hanging or
    silently returning a falsy answer a caller might ignore.
    """
    is_set = getattr(condition, "is_set", None)
    check: Callable[[], bool] = (
        is_set if callable(is_set) else cast(Callable[[], bool], condition)
    )
    for _ in range(budget):
        for _ in range(5):
            await asyncio.sleep(0)
        if check():
            return
        if clock is not None:
            clock.advance(1.0)
    detail = state() if callable(state) else state
    message = f"wait_until: condition not met after {budget} rounds"
    if detail:
        message += f"; state: {detail}"
    raise AssertionError(message)


class FakeTrackProvider:
    """In-memory ``TrackProvider`` for bot-logic tests (ADR-005).

    ``tracks`` maps a query string to the tracks it resolves to;
    unknown queries resolve to nothing. Set :attr:`fail_with` to an
    exception instance to script a provider failure (for example a
    ``NetworkError`` for a dead sidecar). Every query is recorded
    in :attr:`queries`.
    """

    def __init__(self, tracks: dict[str, list[Track]] | None = None):
        self._tracks = dict(tracks or {})
        self.fail_with: Exception | None = None
        self.queries: list[str] = []

    def _check(self, query: str) -> None:
        self.queries.append(query)
        if self.fail_with is not None:
            raise self.fail_with

    def resolve(self, query: str) -> tuple[str | None, list[Track]]:
        self._check(query)
        found = self._tracks.get(query, [])
        return ("track", list(found)) if found else (None, [])

    def search(self, query: str, limit: int = 5) -> list[Track]:
        self._check(query)
        return list(self._tracks.get(query, []))[:limit]

    def load(self, query: str) -> Track | None:
        self._check(query)
        found = self._tracks.get(query, [])
        return found[0] if found else None


def fake_community(community_id: str, name: str = "Community") -> Community:
    return Community(id=community_id, name=name)


def fake_channel(
    channel_id: str,
    name: str = "general",
    type: int = 1,
    community_id: str | None = None,
) -> Channel:
    return Channel(id=channel_id, name=name, type=type, community_id=community_id)


def fake_message(
    message_id: str,
    user_id: str,
    content: str,
    container_id: str,
    community_id: str,
    user_name: str | None = None,
) -> Message:
    return Message(
        id=message_id,
        user_id=user_id,
        user_name=user_name,
        content=content,
        container_id=container_id,
        community_id=community_id,
    )


def fake_voice_member(user_id: str, channel_id: str, community_id: str) -> VoiceMember:
    return VoiceMember(
        user_id=user_id, channel_id=channel_id, community_id=community_id
    )
