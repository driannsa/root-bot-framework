from rootbot.models import Channel, Community, Message, VoiceMember

__all__ = [
    "FakeClock",
    "FakeRootApi",
    "fake_channel",
    "fake_community",
    "fake_message",
    "fake_voice_member",
]


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.moment = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.moment

    def advance(self, seconds: float) -> None:
        self.moment += seconds

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.moment += seconds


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
