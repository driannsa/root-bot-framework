import time
import urllib.request

from rootbot import wire

API = "https://api.rootapp.com"


class RootApi:
    def __init__(self, token):
        self.token = token

    def call(self, service, method, payload):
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
        with urllib.request.urlopen(req, timeout=30) as r:
            return wire.grpc_deframe(r.read())

    def get_self(self):
        return self.call("UserGrpcService", "GetSelf", b"")

    def self_id(self):
        resp = self.get_self()
        for num, v in wire.try_parse(resp) or []:
            if num == 10 and isinstance(v, bytes):
                return wire.parse_guid(v)
        return None

    def list_communities(self):
        resp = self.call("CommunityGrpcService", "ListMine", b"")
        communities = []
        for num, v in wire.try_parse(resp) or []:
            if num != 10 or not isinstance(v, bytes):
                continue
            for mnum, mv in wire.try_parse(v) or []:
                if mnum != 10 or not isinstance(mv, bytes):
                    continue
                comm = {"id": None, "name": None}
                for fnum, fv in wire.try_parse(mv) or []:
                    if fnum == 3 and isinstance(fv, bytes):
                        comm["id"] = wire.parse_guid(fv)
                    elif fnum == 6 and isinstance(fv, bytes):
                        comm["name"] = fv.decode("utf-8", "replace")
                if comm["id"]:
                    communities.append(comm)
        return communities

    def list_channels(self, community_id):
        payload = wire.field_bytes(10, wire.guid_message(community_id))
        resp = self.call("CommunityGrpcService", "GetExtended", payload)
        channels = []
        for num, v in wire.try_parse(resp) or []:
            if num != 19 or not isinstance(v, bytes):
                continue
            for gnum, gv in wire.try_parse(v) or []:
                if gnum != 15 or not isinstance(gv, bytes):
                    continue
                ch = {"id": None, "name": None, "type": None, "members": []}
                for cnum, cv in wire.try_parse(gv) or []:
                    if cnum == 12 and isinstance(cv, bytes):
                        ch["id"] = wire.parse_guid(cv)
                    elif cnum == 13 and isinstance(cv, bytes):
                        ch["name"] = cv.decode("utf-8", "replace")
                    elif cnum == 16 and isinstance(cv, int):
                        ch["type"] = cv
                    elif cnum == 23 and isinstance(cv, bytes):
                        for mnum, mv in wire.try_parse(cv) or []:
                            if mnum == 5 and isinstance(mv, bytes):
                                uid = wire.parse_guid(mv)
                                if uid:
                                    ch["members"].append(uid)
                if ch["id"]:
                    channels.append(ch)
        return channels

    def webrtc_members(self, community_id, container_id):
        payload = (
            wire.field_bytes(10, wire.guid_message(community_id))
            + wire.field_bytes(11, wire.guid_message(container_id))
        )
        resp = self.call("WebRtcGrpcService", "List", payload)
        members = []
        for num, v in wire.try_parse(resp) or []:
            if num != 11 or not isinstance(v, bytes):
                continue
            for mnum, mv in wire.try_parse(v) or []:
                if mnum == 4 and isinstance(mv, bytes):
                    uid = wire.parse_guid(mv)
                    if uid:
                        members.append(uid)
        return members

    def list_messages(self, container_id, community_id, limit=20):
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
        for num, v in wire.try_parse(resp) or []:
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
                msg = {"id": None, "user_id": None, "content": None,
                       "container_id": container_id}
                for mnum, mv in wire.try_parse(pkt) or []:
                    if mnum == 6 and isinstance(mv, bytes):
                        msg["id"] = wire.parse_guid(mv)
                    elif mnum == 5 and isinstance(mv, bytes):
                        msg["user_id"] = wire.parse_guid(mv)
                    elif mnum == 10 and isinstance(mv, bytes):
                        msg["content"] = mv.decode("utf-8", "replace")
                if msg["id"]:
                    msg["user_name"] = names.get(msg["user_id"])
                    messages.append(msg)
        return messages

    def send_message(self, container_id, community_id, text):
        content = wire.field_bytes(1, text.encode())
        payload = (
            wire.field_bytes(10, wire.guid_message(container_id))
            + wire.field_bytes(11, wire.guid_message(community_id))
            + wire.field_bytes(12, content)
        )
        resp = self.call("v2.MessageGrpcService", "Create", payload)
        for num, v in wire.try_parse(resp) or []:
            if num == 10 and isinstance(v, bytes):
                return wire.parse_guid(v)
        return None

    def edit_message(self, container_id, community_id, message_id, text):
        payload = (
            wire.field_bytes(10, wire.guid_message(container_id))
            + wire.field_bytes(11, wire.guid_message(community_id))
            + wire.field_bytes(12, wire.guid_message(message_id))
            + wire.field_bytes(13, text.encode())
        )
        resp = self.call("v2.MessageGrpcService", "Edit", payload)
        for num, v in wire.try_parse(resp) or []:
            if num == 10 and isinstance(v, bytes):
                for mnum, mv in wire.try_parse(v) or []:
                    if mnum == 6 and isinstance(mv, bytes):
                        return wire.parse_guid(mv)
        return None

    def pin_message(self, container_id, community_id, message_id):
        payload = (
            wire.field_bytes(10, wire.guid_message(container_id))
            + wire.field_bytes(11, wire.guid_message(community_id))
            + wire.field_bytes(12, wire.guid_message(message_id))
        )
        self.call("v2.MessageGrpcService", "PinCreate", payload)
        return True

    def list_pins(self, container_id, community_id):
        payload = (
            wire.field_bytes(10, wire.guid_message(container_id))
            + wire.field_bytes(11, wire.guid_message(community_id))
        )
        resp = self.call("v2.MessageGrpcService", "PinList", payload)
        pins = []
        for num, v in wire.try_parse(resp) or []:
            if num != 5 or not isinstance(v, bytes):
                continue
            for cnum, cv in wire.try_parse(v) or []:
                if cnum != 11 or not isinstance(cv, bytes):
                    continue
                msg = {"id": None, "user_id": None, "content": None,
                       "container_id": container_id}
                for mnum, mv in wire.try_parse(cv) or []:
                    if mnum == 6 and isinstance(mv, bytes):
                        msg["id"] = wire.parse_guid(mv)
                    elif mnum == 5 and isinstance(mv, bytes):
                        msg["user_id"] = wire.parse_guid(mv)
                    elif mnum == 10 and isinstance(mv, bytes):
                        msg["content"] = mv.decode("utf-8", "replace")
                if msg["id"]:
                    pins.append(msg)
        return pins

    def session_create(self, community_id, container_id):
        payload = (
            wire.field_bytes(10, wire.guid_message(community_id))
            + wire.field_bytes(11, wire.guid_message(container_id))
            + wire.field_varint(13, 1)
        )
        resp = self.call("WebRtcGrpcService", "SessionCreate", payload)
        backend = wire.find_varint(resp, 17)
        url = wire.find_field(resp, 18).decode()
        jwt = wire.find_field(resp, 19).decode()
        return backend, url, jwt
