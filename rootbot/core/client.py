import base64
import json
import os
import random
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, replace

from rootbot.core import wire
from rootbot.errors import (
    APIError,
    AuthError,
    NetworkError,
    NotFoundError,
    ProtocolError,
    RateLimitError,
)

__all__ = ["RetryPolicy", "RootApi"]
from rootbot.core.models import Channel, Community, Message, VoiceMember
from rootbot.logging import get_logger, register_secret

API = "https://api.rootapp.com"
REQUEST_TIMEOUT = 30
TRANSIENT_STATUS = (429, 500, 502, 503, 504)

log = get_logger("rootbot.client")


@dataclass
class RetryPolicy:
    """Bounded retries with exponential backoff and full jitter (T3.2).

    The delay before retrying attempt ``attempt`` (1-based) is
    ``rand() * min(max_delay, base_delay * 2 ** (attempt - 1))`` —
    the plan's full-jitter formula, with the random source injectable
    so tests are deterministic.
    """

    max_attempts: int = 3
    base_delay: float = 0.5
    max_delay: float = 8.0

    def delay_for(self, attempt: int, rand: Callable[[], float]) -> float:
        capped = min(self.max_delay, self.base_delay * (2.0 ** (attempt - 1)))
        return capped * rand()


def _payload_logging() -> bool:
    return os.environ.get("ROOTBOT_LOG_PAYLOADS", "") not in ("", "0")


def _retry_after(error: urllib.error.HTTPError) -> float | None:
    """The server-provided retry delay from a 429 response, if any.

    Reads the HTTP ``Retry-After`` header (delta-seconds form). The
    grpc-web transport exposes no other retry hint: there is no
    grpc-status-details-bin parsing in this adapter, so the header is
    the only server delay available. Returns None when absent or
    unparseable, in which case the caller falls back to backoff.
    """
    headers = getattr(error, "headers", None) or getattr(error, "hdrs", None)
    if headers is None:
        return None
    try:
        raw = headers.get("Retry-After")
    except Exception:
        return None
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


_skipped_payload_kinds: set[str] = set()


def _note_skipped(kind: str) -> None:
    """Log an unrecognised payload once per kind, at debug level (T2.1)."""
    if kind not in _skipped_payload_kinds:
        _skipped_payload_kinds.add(kind)
        log.debug(f"skipping unrecognised payload in {kind}")


def _parse_message(pkt: bytes, container_id: str) -> Message | None:
    msg_id = ""
    user_id: str | None = None
    content: str | None = None
    for mnum, mv in wire.try_parse(pkt) or []:
        if mnum == 6 and isinstance(mv, bytes):
            msg_id = wire.parse_guid(mv) or ""
        elif mnum == 5 and isinstance(mv, bytes):
            user_id = wire.parse_guid(mv)
        elif mnum == 10 and isinstance(mv, bytes):
            content = mv.decode("utf-8", "replace")
    if not msg_id:
        return None
    return Message(
        id=msg_id, user_id=user_id, content=content, container_id=container_id
    )


class RootApi:
    def __init__(
        self,
        token: str,
        retry: RetryPolicy | None = None,
        sleep: Callable[[float], None] | None = None,
        rand: Callable[[], float] | None = None,
        timeout: float = REQUEST_TIMEOUT,
        record_dir: str | None = None,
    ):
        self.token = token
        self.retry = retry or RetryPolicy()
        self._sleep = sleep or time.sleep
        self._rand = rand or random.random
        self.timeout = timeout
        self._record_dir = record_dir
        self._record_seq = 0
        register_secret(token)

    def _record(
        self,
        service: str,
        method: str,
        payload: bytes,
        body: bytes | None,
        error: dict[str, object] | None,
    ) -> None:
        """Write one payload fixture per ADR-008, when recording is on.

        Only final outcomes are recorded (a return or a terminal
        raise), not individual retried attempts. Headers are never
        recorded, and the token bytes are scrubbed from both payloads
        before encoding, so a fixture can never contain the credential.
        """
        if self._record_dir is None:
            return
        token_bytes = self.token.encode() if self.token else b""

        def encode(data: bytes | None) -> str | None:
            if data is None:
                return None
            if token_bytes:
                data = data.replace(token_bytes, b"***")
            return base64.b64encode(data).decode()

        self._record_seq += 1
        fixture = {
            "version": 1,
            "service": service,
            "method": method,
            "request": encode(payload),
            "response": encode(body),
            "error": error,
            "redactions": ["authorization-header", "token-bytes"],
        }
        name = f"{self._record_seq:04d}-{service}-{method}.json"
        try:
            os.makedirs(self._record_dir, exist_ok=True)
            with open(os.path.join(self._record_dir, name), "w") as fh:
                json.dump(fixture, fh, indent=2)
        except OSError as exc:
            log.warning(f"api record: could not write fixture {name}: {exc}")

    def call(self, service: str, method: str, payload: bytes) -> bytes | None:
        attempt = 0
        while True:
            attempt += 1
            req = urllib.request.Request(
                f"{API}/root.{service}/{method}",
                data=wire.grpc_frame(payload),
                method="POST",
                headers={
                    "Authorization": "Bearer " + self.token,
                    "Content-Type": "application/grpc-web",
                    "User-Agent": "grpc-dotnet/2.85.0",
                },
            )
            server_delay: float | None = None
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    body = r.read()
                if _payload_logging():
                    log.debug(
                        f"api payload: {service}/{method} "
                        f"{len(body)} bytes {body[:96].hex()}"
                    )
                deframed = wire.grpc_deframe(body)
                if body and deframed is None:
                    self._record(
                        service, method, payload, body, {"type": "ProtocolError"}
                    )
                    raise ProtocolError(
                        f"{service}/{method} failed: undecodable response"
                    )
                self._record(service, method, payload, body, None)
                return deframed
            except urllib.error.HTTPError as e:
                message = f"{service}/{method} failed: HTTP {e.code}"
                if e.code in (401, 403):
                    log.error(f"api: {message}: token rejected, not retrying")
                    self._record(
                        service,
                        method,
                        payload,
                        None,
                        {"type": "HTTPError", "status": e.code},
                    )
                    raise AuthError(message) from e
                if e.code == 404:
                    self._record(
                        service,
                        method,
                        payload,
                        None,
                        {"type": "HTTPError", "status": e.code},
                    )
                    raise NotFoundError(
                        message, status=e.code, service=service, method=method
                    ) from e
                if e.code not in TRANSIENT_STATUS or attempt >= self.retry.max_attempts:
                    self._record(
                        service,
                        method,
                        payload,
                        None,
                        {"type": "HTTPError", "status": e.code},
                    )
                    if e.code == 429:
                        raise RateLimitError(
                            message, status=e.code, service=service, method=method
                        ) from e
                    raise APIError(
                        message, status=e.code, service=service, method=method
                    ) from e
                if e.code == 429:
                    server_delay = _retry_after(e)
                reason = f"HTTP {e.code}"
            except urllib.error.URLError as e:
                if attempt >= self.retry.max_attempts:
                    self._record(service, method, payload, None, {"type": "URLError"})
                    raise NetworkError(
                        f"{service}/{method} failed: {e.reason}",
                        service=service,
                        method=method,
                    ) from e
                reason = str(e.reason)
            except OSError as e:
                # A read timeout (TimeoutError / socket.timeout) or a
                # connection reset that urllib did not wrap in URLError:
                # the configured request timeout firing lands here, and
                # is a network failure, not a hang.
                if attempt >= self.retry.max_attempts:
                    self._record(
                        service,
                        method,
                        payload,
                        None,
                        {"type": type(e).__name__},
                    )
                    raise NetworkError(
                        f"{service}/{method} failed: {e}",
                        service=service,
                        method=method,
                    ) from e
                reason = str(e) or type(e).__name__
            if server_delay is not None:
                delay = server_delay
                reason += "; server asked for the delay (Retry-After)"
            else:
                delay = self.retry.delay_for(attempt, self._rand)
            log.warning(
                f"api retry: {service}/{method} attempt {attempt} "
                f"failed ({reason}); retrying in {delay:.2f}s"
            )
            self._sleep(delay)

    def get_self(self) -> bytes | None:
        return self.call("UserGrpcService", "GetSelf", b"")

    def self_id(self) -> str | None:
        resp = self.get_self()
        for num, v in wire.try_parse(resp or b"") or []:
            if num == 10 and isinstance(v, bytes):
                return wire.parse_guid(v)
        return None

    def list_communities(self) -> list[Community]:
        resp = self.call("CommunityGrpcService", "ListMine", b"")
        communities = []
        for num, v in wire.try_parse(resp or b"") or []:
            if num != 10 or not isinstance(v, bytes):
                continue
            for mnum, mv in wire.try_parse(v) or []:
                if mnum != 10 or not isinstance(mv, bytes):
                    continue
                comm_id = ""
                default_channel_id: str | None = None
                name: str | None = None
                for fnum, fv in wire.try_parse(mv) or []:
                    if fnum == 3 and isinstance(fv, bytes):
                        comm_id = wire.parse_guid(fv) or ""
                    elif fnum == 5 and isinstance(fv, bytes):
                        default_channel_id = wire.parse_guid(fv)
                    elif fnum == 6 and isinstance(fv, bytes):
                        name = fv.decode("utf-8", "replace")
                if comm_id:
                    communities.append(
                        Community(
                            id=comm_id,
                            name=name,
                            default_channel_id=default_channel_id,
                        )
                    )
        return communities

    def list_channels(self, community_id: str) -> list[Channel]:
        payload = wire.field_bytes(10, wire.guid_message(community_id))
        resp = self.call("CommunityGrpcService", "GetExtended", payload)
        channels = []
        for num, v in wire.try_parse(resp or b"") or []:
            if num != 19 or not isinstance(v, bytes):
                continue
            for gnum, gv in wire.try_parse(v) or []:
                if gnum != 15 or not isinstance(gv, bytes):
                    continue
                ch_id = ""
                ch_name: str | None = None
                ch_type: int | None = None
                members: list[str] = []
                for cnum, cv in wire.try_parse(gv) or []:
                    if cnum == 12 and isinstance(cv, bytes):
                        ch_id = wire.parse_guid(cv) or ""
                    elif cnum == 13 and isinstance(cv, bytes):
                        ch_name = cv.decode("utf-8", "replace")
                    elif cnum == 16 and isinstance(cv, int):
                        ch_type = cv
                    elif cnum == 23 and isinstance(cv, bytes):
                        for mnum, mv in wire.try_parse(cv) or []:
                            if mnum == 5 and isinstance(mv, bytes):
                                uid = wire.parse_guid(mv)
                                if uid:
                                    members.append(uid)
                if ch_id:
                    channels.append(
                        Channel(
                            id=ch_id,
                            name=ch_name,
                            type=ch_type,
                            members=members,
                            community_id=community_id,
                        )
                    )
        return channels

    def webrtc_members(self, community_id: str, container_id: str) -> list[str]:
        return [m.user_id for m in self.webrtc_presence(community_id, container_id)]

    def webrtc_presence(
        self, community_id: str, container_id: str
    ) -> list[VoiceMember]:
        payload = wire.field_bytes(
            10, wire.guid_message(community_id)
        ) + wire.field_bytes(11, wire.guid_message(container_id))
        resp = self.call("WebRtcGrpcService", "List", payload)
        members = []
        for num, v in wire.try_parse(resp or b"") or []:
            if num != 11 or not isinstance(v, bytes):
                continue
            user_id = ""
            is_muted = False
            is_deafened = False
            is_screen = False
            is_video = False
            for mnum, mv in wire.try_parse(v) or []:
                if mnum == 4 and isinstance(mv, bytes):
                    user_id = wire.parse_guid(mv) or ""
                elif mnum == 6 and isinstance(mv, int):
                    is_muted = bool(mv)
                elif mnum == 8 and isinstance(mv, int):
                    is_deafened = bool(mv)
                elif mnum == 11 and isinstance(mv, int):
                    is_screen = bool(mv)
                elif mnum == 12 and isinstance(mv, int):
                    is_video = bool(mv)
            if user_id:
                members.append(
                    VoiceMember(
                        user_id=user_id,
                        channel_id=container_id,
                        community_id=community_id,
                        is_muted=is_muted,
                        is_deafened=is_deafened,
                        is_video=is_video,
                        is_screen=is_screen,
                    )
                )
        return members

    def list_messages(
        self, container_id: str, community_id: str, limit: int = 20
    ) -> list[Message]:
        limit = max(10, min(50, limit))
        ts = wire.field_varint(1, int(time.time()) + 3600)
        payload = (
            wire.field_bytes(10, wire.guid_message(container_id))
            + wire.field_bytes(11, wire.guid_message(community_id))
            + wire.field_varint(12, 2)
            + wire.field_bytes(13, ts)
            + wire.field_bytes(15, wire.field_varint(1, limit))
        )
        resp = self.call("v2.MessageGrpcService", "List", payload)
        messages = []
        names = {}
        for num, v in wire.try_parse(resp or b"") or []:
            if num != 5 or not isinstance(v, bytes):
                continue
            raw = []
            refmaps = None
            for cnum, cv in wire.try_parse(v) or []:
                if cnum == 11 and isinstance(cv, bytes):
                    raw.append(cv)
                elif cnum == 14 and isinstance(cv, bytes):
                    refmaps = cv
            if refmaps:
                for rnum, rv in wire.try_parse(refmaps) or []:
                    if rnum == 10 and isinstance(rv, bytes):
                        uid = None
                        name = None
                        for unum, uv in wire.try_parse(rv) or []:
                            if unum == 10 and isinstance(uv, bytes):
                                uid = wire.parse_guid(uv)
                            elif unum == 11 and isinstance(uv, bytes):
                                name = uv.decode("utf-8", "replace")
                        if uid and name:
                            names[uid] = name
            for pkt in raw:
                msg = _parse_message(pkt, container_id)
                if msg is None:
                    _note_skipped("list_messages")
                    continue
                messages.append(
                    replace(
                        msg,
                        community_id=community_id,
                        user_name=names.get(msg.user_id or ""),
                    )
                )
        return messages

    def send_message(
        self, container_id: str, community_id: str, text: str
    ) -> str | None:
        content = wire.field_bytes(1, text.encode())
        payload = (
            wire.field_bytes(10, wire.guid_message(container_id))
            + wire.field_bytes(11, wire.guid_message(community_id))
            + wire.field_bytes(12, content)
        )
        resp = self.call("v2.MessageGrpcService", "Create", payload)
        for num, v in wire.try_parse(resp or b"") or []:
            if num == 10 and isinstance(v, bytes):
                return wire.parse_guid(v)
        return None

    def edit_message(
        self, container_id: str, community_id: str, message_id: str, text: str
    ) -> str | None:
        payload = (
            wire.field_bytes(10, wire.guid_message(container_id))
            + wire.field_bytes(11, wire.guid_message(community_id))
            + wire.field_bytes(12, wire.guid_message(message_id))
            + wire.field_bytes(13, text.encode())
        )
        resp = self.call("v2.MessageGrpcService", "Edit", payload)
        for num, v in wire.try_parse(resp or b"") or []:
            if num == 10 and isinstance(v, bytes):
                for mnum, mv in wire.try_parse(v) or []:
                    if mnum == 6 and isinstance(mv, bytes):
                        return wire.parse_guid(mv)
        return None

    def delete_message(
        self, container_id: str, community_id: str, message_id: str
    ) -> bool:
        payload = (
            wire.field_bytes(10, wire.guid_message(container_id))
            + wire.field_bytes(11, wire.guid_message(community_id))
            + wire.field_bytes(12, wire.guid_message(message_id))
        )
        self.call("v2.MessageGrpcService", "Delete", payload)
        return True

    def pin_message(
        self, container_id: str, community_id: str, message_id: str
    ) -> bool:
        payload = (
            wire.field_bytes(10, wire.guid_message(container_id))
            + wire.field_bytes(11, wire.guid_message(community_id))
            + wire.field_bytes(12, wire.guid_message(message_id))
        )
        self.call("v2.MessageGrpcService", "PinCreate", payload)
        return True

    def list_pins(self, container_id: str, community_id: str) -> list[Message]:
        payload = wire.field_bytes(
            10, wire.guid_message(container_id)
        ) + wire.field_bytes(11, wire.guid_message(community_id))
        resp = self.call("v2.MessageGrpcService", "PinList", payload)
        pins = []
        for num, v in wire.try_parse(resp or b"") or []:
            if num != 5 or not isinstance(v, bytes):
                continue
            for cnum, cv in wire.try_parse(v) or []:
                if cnum != 11 or not isinstance(cv, bytes):
                    continue
                msg = _parse_message(cv, container_id)
                if msg is None:
                    _note_skipped("list_pins")
                    continue
                pins.append(replace(msg, community_id=community_id))
        return pins

    def session_create(
        self, community_id: str, container_id: str
    ) -> tuple[int | None, str, str]:
        payload = (
            wire.field_bytes(10, wire.guid_message(community_id))
            + wire.field_bytes(11, wire.guid_message(container_id))
            + wire.field_varint(13, 1)
        )
        resp = self.call("WebRtcGrpcService", "SessionCreate", payload) or b""
        backend = wire.find_varint(resp, 17)
        url_field = wire.find_field(resp, 18)
        jwt_field = wire.find_field(resp, 19)
        url = url_field.decode() if url_field else ""
        jwt = jwt_field.decode() if jwt_field else ""
        return backend, url, jwt


# Compatibility: this module moved from rootbot.client to
# rootbot.core.client in the restructure; rootbot.client remains as a
# re-export shim until the next minor bump. Public classes keep their
# historical __module__ so introspection (including the public API
# snapshot), reprs and pickling through the old path are unchanged.
for _name in __all__:
    _obj = globals()[_name]
    if isinstance(_obj, type) and _obj.__module__ == __name__:
        _obj.__module__ = "rootbot.client"
del _name, _obj
