import struct


def varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def tag(field: int, wire_type: int) -> bytes:
    return varint((field << 3) | wire_type)


def field_varint(field: int, value: int) -> bytes:
    return tag(field, 0) + varint(value)


def field_bytes(field: int, data: bytes) -> bytes:
    return tag(field, 2) + varint(len(data)) + data


def field_fixed64(field: int, value: int) -> bytes:
    return tag(field, 1) + struct.pack("<Q", value)


def guid_message(guid: str) -> bytes:
    raw = bytes.fromhex(guid.replace("-", ""))
    hi = int.from_bytes(raw[:8], "big")
    lo = int.from_bytes(raw[8:], "big")
    return field_fixed64(1, hi) + field_fixed64(2, lo)


def parse(buf: bytes) -> list[tuple[int, int | bytes]]:
    out: list[tuple[int, int | bytes]] = []
    i = 0
    while i < len(buf):
        t = 0
        shift = 0
        while True:
            b = buf[i]
            i += 1
            t |= (b & 0x7F) << shift
            shift += 7
            if not (b & 0x80):
                break
        num, wt = t >> 3, t & 7
        if wt == 0:
            v = 0
            shift = 0
            while True:
                b = buf[i]
                i += 1
                v |= (b & 0x7F) << shift
                shift += 7
                if not (b & 0x80):
                    break
            out.append((num, v))
        elif wt == 2:
            ln = 0
            shift = 0
            while True:
                b = buf[i]
                i += 1
                ln |= (b & 0x7F) << shift
                shift += 7
                if not (b & 0x80):
                    break
            out.append((num, buf[i : i + ln]))
            i += ln
        elif wt == 5:
            out.append((num, buf[i : i + 4]))
            i += 4
        elif wt == 1:
            out.append((num, buf[i : i + 8]))
            i += 8
        else:
            break
    return out


def try_parse(buf: bytes) -> list[tuple[int, int | bytes]] | None:
    try:
        out = parse(buf)
    except Exception:
        return None
    return out


def find_field(buf: bytes, target: int) -> bytes | None:
    fields = try_parse(buf)
    if fields is None:
        return None
    for num, v in fields:
        if isinstance(v, bytes):
            if num == target:
                return v
            r = find_field(v, target)
            if r is not None:
                return r
    return None


def find_varint(buf: bytes, target: int) -> int | None:
    fields = try_parse(buf)
    if fields is None:
        return None
    for num, v in fields:
        if isinstance(v, int) and num == target:
            return v
        if isinstance(v, bytes):
            r = find_varint(v, target)
            if r is not None:
                return r
    return None


def parse_guid(b: bytes) -> str | None:
    f = try_parse(b)
    if not f or len(f) != 2:
        return None
    vals = {}
    for num, v in f:
        if not isinstance(v, bytes) or len(v) != 8:
            return None
        vals[num] = int.from_bytes(v, "little")
    if 1 not in vals or 2 not in vals:
        return None
    raw = vals[1].to_bytes(8, "big") + vals[2].to_bytes(8, "big")
    h = raw.hex()
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def grpc_frame(payload: bytes) -> bytes:
    return b"\x00" + len(payload).to_bytes(4, "big") + payload


def grpc_deframe(data: bytes) -> bytes | None:
    payload = None
    i = 0
    while i + 5 <= len(data):
        flag = data[i]
        ln = int.from_bytes(data[i + 1 : i + 5], "big")
        if flag == 0:
            payload = data[i + 5 : i + 5 + ln]
        i += 5 + ln
    return payload
