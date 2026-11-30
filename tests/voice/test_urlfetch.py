"""SSRF validator and fetcher tests (Std section 4, pre-release 1).

The validator is table-driven against a fake resolver; the
fetcher runs against a scripted in-process server on a socketpair
(the connector and resolver are injected, so no real network and
no DNS are involved). The transport records every connect target,
which is what makes the rebinding simulation checkable: the
fetcher must connect to the addresses from its own single
validated resolution, and to nothing else.
"""

import asyncio
import ipaddress
import os
import socket
import sys
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
sys.modules.setdefault("livekit", types.ModuleType("livekit"))
sys.modules.setdefault("livekit.rtc", types.ModuleType("livekit.rtc"))

from rootbot.errors import VoicePlaybackError, VoiceUrlRejectedError
from rootbot.voice.fetch import (
    FetchPipe,
    FetchPolicy,
    UrlFetch,
    parse_ip_literal,
    validate_url,
    validate_url_syntax,
)

PUBLIC = ipaddress.ip_address("93.184.216.34")
PRIVATE = ipaddress.ip_address("127.0.0.1")
POLICY = FetchPolicy()
HOST = "media.example"
URL = f"http://{HOST}/song.mp3"


def _resolver(mapping):
    calls = []

    async def resolve(host):
        calls.append(host)
        return list(mapping[host])

    resolve.calls = calls
    return resolve


# --- Validator: syntax (no DNS) --------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.com/x.mp3",
        "file:///etc/passwd",
        "data:audio/mp3;base64,AA",
        "//example.com/x.mp3",
        "example.com/x.mp3",
    ],
)
def test_scheme_rejections(url):
    with pytest.raises(VoiceUrlRejectedError, match="http or https"):
        validate_url_syntax(url, POLICY)


@pytest.mark.parametrize(
    "url",
    [
        "http://user@example.com/x.mp3",
        "http://user:pass@example.com/x.mp3",
        "https://:pass@example.com/x.mp3",
    ],
)
def test_userinfo_rejected(url):
    with pytest.raises(VoiceUrlRejectedError, match="userinfo"):
        validate_url_syntax(url, POLICY)


def test_port_rules():
    assert validate_url_syntax("http://example.com/x.mp3", POLICY).port == 80
    assert validate_url_syntax("https://example.com/x.mp3", POLICY).port == 443
    assert validate_url_syntax("https://example.com:443/x.mp3", POLICY).port == 443
    with pytest.raises(VoiceUrlRejectedError, match="port 8080"):
        validate_url_syntax("http://example.com:8080/x.mp3", POLICY)
    custom = FetchPolicy(ports=frozenset({8443}))
    assert validate_url_syntax("https://example.com:8443/x.mp3", custom).port == 8443
    with pytest.raises(VoiceUrlRejectedError, match="port"):
        validate_url_syntax("https://example.com/x.mp3", custom)


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "127.0.0.53",
        "127.1",
        "0.0.0.0",  # noqa: S104 - a blocked-literal test case, not a bind
        "10.1.2.3",
        "172.16.0.1",
        "172.31.255.255",
        "192.168.0.1",
        "169.254.169.254",
        "169.254.1.1",
        "100.64.0.1",
        "100.127.0.1",
        "224.0.0.1",
        "240.0.0.1",
        "[::1]",
        "[::]",
        "[fe80::1]",
        "[fc00::1]",
        "[fd12::34]",
        "[ff02::1]",
        "[::ffff:127.0.0.1]",
        "[::ffff:10.0.0.1]",
        "[2002:7f00:1::1]",  # 6to4 embedding 127.0.0.1
        "[2002:a9fe:a9fe::]",  # 6to4 embedding 169.254.169.254
        "[64:ff9b::a9fe:a9fe]",  # NAT64 embedding 169.254.169.254
        "[64:ff9b::c0a8:101]",  # NAT64 embedding 192.168.1.1
    ],
)
def test_literal_hosts_blocked(host):
    with pytest.raises(VoiceUrlRejectedError):
        validate_url_syntax(f"http://{host}/x.mp3", POLICY)


@pytest.mark.parametrize(
    "host",
    [
        "8.8.8.8",
        "1.1.1.1",
        "93.184.216.34",
        "[2606:4700:4700::1111]",
        "[::ffff:8.8.8.8]",  # IPv4-mapped, embedded address is public
        "[2002:0808:0808::]",  # 6to4 embedding 8.8.8.8
        "[64:ff9b::808:808]",  # NAT64 embedding 8.8.8.8
    ],
)
def test_literal_hosts_public_ok(host):
    target = validate_url_syntax(f"http://{host}/x.mp3", POLICY)
    assert len(target.addresses) == 1


@pytest.mark.parametrize(
    "spelling",
    ["2130706433", "0x7f000001", "0177.0.0.1", "0x7f.1", "127.0.1"],
)
def test_odd_ipv4_spellings_blocked(spelling):
    assert parse_ip_literal(spelling) == ipaddress.ip_address("127.0.0.1")
    with pytest.raises(VoiceUrlRejectedError):
        validate_url_syntax(f"http://{spelling}/x.mp3", POLICY)


def test_parse_ip_literal_edges():
    assert parse_ip_literal("127.1") == ipaddress.ip_address("127.0.0.1")
    assert parse_ip_literal("deadbeef") is None
    assert parse_ip_literal("example.com") is None
    assert parse_ip_literal("256.1.1.1") is None
    assert parse_ip_literal("1.2.3.4.5") is None
    assert parse_ip_literal("") is None


@pytest.mark.parametrize(
    "path", ["/x.m3u8", "/X.M3U8", "/live/index.m3u8?token=1", "/dash.mpd"]
)
def test_playlist_paths_rejected(path):
    with pytest.raises(VoiceUrlRejectedError, match="playlist"):
        validate_url_syntax(f"https://example.com{path}", POLICY)


# --- Validator: resolution --------------------------------------------


def test_hostname_resolution_checked_and_pinned():
    async def scenario():
        resolver = _resolver({HOST: [PUBLIC]})
        target = await validate_url(URL, POLICY, resolver)
        assert target.addresses == (PUBLIC,)
        assert resolver.calls == [HOST]

    asyncio.run(scenario())


def test_hostname_resolving_private_rejected():
    async def scenario():
        resolver = _resolver({HOST: [PRIVATE]})
        with pytest.raises(VoiceUrlRejectedError, match="blocked range"):
            await validate_url(URL, POLICY, resolver)

    asyncio.run(scenario())


def test_hostname_mixed_addresses_rejected():
    async def scenario():
        resolver = _resolver({HOST: [PUBLIC, PRIVATE]})
        with pytest.raises(VoiceUrlRejectedError):
            await validate_url(URL, POLICY, resolver)

    asyncio.run(scenario())


def test_hostname_resolution_failures():
    async def scenario():
        empty = _resolver({HOST: []})
        with pytest.raises(VoicePlaybackError, match="did not resolve"):
            await validate_url(URL, POLICY, empty)

        async def boom(host):
            raise OSError("nxdomain")

        with pytest.raises(VoicePlaybackError, match="could not be resolved"):
            await validate_url(URL, POLICY, boom)

    asyncio.run(scenario())


def test_allow_private_hosts_exempts_but_still_pins():
    async def scenario():
        policy = FetchPolicy(allow_private_hosts=frozenset({HOST, "127.0.0.1"}))
        resolver = _resolver({HOST: [PRIVATE]})
        target = await validate_url(URL, policy, resolver)
        assert target.addresses == (PRIVATE,)
        literal = validate_url_syntax("http://127.0.0.1/x.mp3", policy)
        assert literal.addresses == (PRIVATE,)
        # A host not on the list is still refused.
        with pytest.raises(VoiceUrlRejectedError):
            validate_url_syntax("http://192.168.1.1/x.mp3", policy)

    asyncio.run(scenario())


# --- Hard-deny layer (never exempted by allow_private_hosts) ----------

METADATA = ipaddress.ip_address("169.254.169.254")
ECS_METADATA = ipaddress.ip_address("169.254.170.2")
AZURE_WIRESERVER = ipaddress.ip_address("168.63.129.16")
ALIBABA_METADATA = ipaddress.ip_address("100.100.100.200")
EC2_METADATA_V6 = ipaddress.ip_address("fd00:ec2::254")


@pytest.mark.parametrize(
    "host",
    [
        "169.254.169.254",
        "169.254.170.2",
        "168.63.129.16",  # public Azure wireserver: no range covers it
        "100.100.100.200",
        "[fd00:ec2::254]",
        "[fe80::1]",
        "[::ffff:169.254.169.254]",  # IPv4-mapped metadata
        "[2002:a9fe:a9fe::]",  # 6to4 embedding the metadata address
        "[64:ff9b::a9fe:a9fe]",  # NAT64 embedding the metadata address
    ],
)
def test_hard_deny_literals_blocked_by_default(host):
    with pytest.raises(VoiceUrlRejectedError, match="hard-denied"):
        validate_url_syntax(f"http://{host}/x.mp3", POLICY)


@pytest.mark.parametrize(
    "host",
    [
        "169.254.169.254",
        "169.254.170.2",
        "168.63.129.16",
        "100.100.100.200",
        "[fd00:ec2::254]",
        "[fe80::1]",
        "[::ffff:169.254.169.254]",
    ],
)
def test_hard_deny_literals_blocked_even_when_allowlisted(host):
    # The allowlist names the literal host itself; the hard-deny
    # layer is consulted first and still refuses.
    bare = host.strip("[]")
    policy = FetchPolicy(allow_private_hosts=frozenset({bare}))
    with pytest.raises(VoiceUrlRejectedError, match="hard-denied"):
        validate_url_syntax(f"http://{host}/x.mp3", policy)


@pytest.mark.parametrize(
    "address",
    [
        METADATA,
        ECS_METADATA,
        AZURE_WIRESERVER,
        ALIBABA_METADATA,
        EC2_METADATA_V6,
        ipaddress.ip_address("169.254.1.1"),  # any link-local, not just .169.254
        ipaddress.ip_address("fe80::5"),
        ipaddress.ip_address("::ffff:169.254.169.254"),
        ipaddress.ip_address("2002:a9fe:a9fe::"),  # 6to4 -> metadata
        ipaddress.ip_address("64:ff9b::a9fe:a9fe"),  # NAT64 -> metadata
    ],
)
def test_hard_deny_resolution_blocked_even_when_allowlisted(address):
    async def scenario():
        policy = FetchPolicy(allow_private_hosts=frozenset({HOST}))
        resolver = _resolver({HOST: [address]})
        with pytest.raises(VoiceUrlRejectedError, match="hard-denied"):
            await validate_url(URL, policy, resolver)

    asyncio.run(scenario())


def test_hard_deny_one_bad_address_refuses_whole_resolution():
    async def scenario():
        policy = FetchPolicy(allow_private_hosts=frozenset({HOST}))
        resolver = _resolver({HOST: [PRIVATE, METADATA]})
        with pytest.raises(VoiceUrlRejectedError, match="hard-denied"):
            await validate_url(URL, policy, resolver)

    asyncio.run(scenario())


def test_allow_private_hosts_still_exempts_ordinary_private():
    # The exemption itself keeps working for addresses that are
    # merely private (the hard-deny layer is not a blanket ban).
    async def scenario():
        policy = FetchPolicy(allow_private_hosts=frozenset({HOST, "192.168.1.1"}))
        resolver = _resolver({HOST: [ipaddress.ip_address("192.168.1.1")]})
        target = await validate_url(URL, policy, resolver)
        assert target.addresses == (ipaddress.ip_address("192.168.1.1"),)
        literal = validate_url_syntax("http://192.168.1.1/x.mp3", policy)
        assert literal.addresses == (ipaddress.ip_address("192.168.1.1"),)

    asyncio.run(scenario())


# --- DNS timeout and resolution concurrency ----------------------------


def test_dns_timeout_hanging_resolver():
    async def scenario():
        async def hang(host):
            await asyncio.sleep(30)
            return [PUBLIC]

        policy = FetchPolicy(dns_timeout=0.2)
        with pytest.raises(VoicePlaybackError, match="DNS timeout") as excinfo:
            await validate_url(URL, policy, hang)
        # The fetcher's own error type, not a raw TimeoutError.
        assert not isinstance(excinfo.value, TimeoutError)

    asyncio.run(scenario())


def test_dns_timeout_slow_resolver_and_fast_enough_resolver():
    async def scenario():
        async def slow(host):
            await asyncio.sleep(1.0)
            return [PUBLIC]

        with pytest.raises(VoicePlaybackError, match="DNS timeout"):
            await validate_url(URL, FetchPolicy(dns_timeout=0.2), slow)

        async def quick(host):
            await asyncio.sleep(0.05)
            return [PUBLIC]

        target = await validate_url(URL, FetchPolicy(dns_timeout=2.0), quick)
        assert target.addresses == (PUBLIC,)

    asyncio.run(scenario())


def test_dns_timeout_on_redirect_hop():
    # The first hop resolves and redirects; the redirect target's
    # resolver hangs and must be cut off by the same DNS timeout,
    # mid-playback-setup, as a fetch error on the UrlFetch.
    async def scenario():
        async def resolver(host):
            if host == "other.example":
                await asyncio.sleep(30)
            return [PUBLIC]

        policy = FetchPolicy(dns_timeout=0.3)
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport, policy=policy, resolver=resolver)
        task = asyncio.ensure_future(fetch.run(sink))
        await transport.read_request()
        transport.respond(
            b"HTTP/1.1 302 Found\r\n"
            b"Location: http://other.example/x.mp3\r\n"
            b"Content-Length: 0\r\n\r\n"
        )
        await asyncio.wait_for(task, 5)
        assert isinstance(fetch.error, VoicePlaybackError)
        assert "DNS timeout" in str(fetch.error)
        # Only the first hop was ever connected to.
        assert len(transport.calls) == 1
        transport.close_server()

    asyncio.run(scenario())


def test_resolution_concurrency_is_capped():
    async def scenario():
        inflight = 0
        peak = 0

        async def resolver(host):
            nonlocal inflight, peak
            inflight += 1
            peak = max(peak, inflight)
            await asyncio.sleep(0.1)
            inflight -= 1
            return [PUBLIC]

        hosts = [f"h{i}.example" for i in range(10)]
        targets = await asyncio.gather(
            *(validate_url(f"http://{host}/x.mp3", POLICY, resolver) for host in hosts)
        )
        assert all(t.addresses == (PUBLIC,) for t in targets)
        assert peak <= 4

    asyncio.run(scenario())


# --- Fetcher over a scripted socketpair server -------------------------


class FakeTransport:
    """The fetcher's connector: one end of a socketpair per call.

    The test drives the other end as the server. Every call is
    recorded, so tests can assert the connect target was the
    pinned, validated address (never the hostname).
    """

    def __init__(self):
        self.calls = []
        self.server_reader = None
        self.server_writer = None
        self._queue = None

    async def connector(
        self,
        address,
        port,
        *,
        tls,
        server_hostname,
        timeout,  # noqa: ASYNC109
    ):
        self.calls.append((str(address), port, tls, server_hostname))
        client_sock, server_sock = socket.socketpair()
        client_sock.setblocking(False)
        server_sock.setblocking(False)
        client = await asyncio.open_connection(sock=client_sock, limit=1 << 20)
        server = await asyncio.open_connection(sock=server_sock, limit=1 << 20)
        if self._queue is None:
            self._queue = asyncio.Queue()
        self._queue.put_nowait(server)
        return client

    async def read_request(self):
        # Each call takes the next connection the fetcher opened
        # (one per hop) and reads its request head.
        if self._queue is None:
            self._queue = asyncio.Queue()
        self.server_reader, self.server_writer = await self._queue.get()
        return await self.server_reader.readuntil(b"\r\n\r\n")

    def respond(self, data):
        self.server_writer.write(data)

    def close_server(self):
        if self.server_writer is not None:
            self.server_writer.close()


def _fetch(transport, url=URL, policy=POLICY, resolver=None):
    if resolver is None:
        resolver = _resolver({HOST: [PUBLIC]})
    fetch = UrlFetch(url, policy, resolver=resolver, connector=transport.connector)
    chunks = []

    async def sink(data):
        chunks.append(data)

    return fetch, chunks, sink


def test_fetch_content_length():
    async def scenario():
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport)
        task = asyncio.ensure_future(fetch.run(sink))
        request = await transport.read_request()
        assert request.startswith(b"GET /song.mp3 HTTP/1.1\r\n")
        assert b"Host: media.example\r\n" in request
        assert b"Connection: close\r\n" in request
        assert b"Accept-Encoding: identity\r\n" in request
        assert b"Authorization" not in request
        assert b"Cookie" not in request
        transport.respond(
            b"HTTP/1.1 200 OK\r\nContent-Length: 11\r\n"
            b"Content-Type: audio/mpeg\r\n\r\nhello world"
        )
        transport.close_server()
        await task
        assert fetch.error is None
        assert b"".join(chunks) == b"hello world"
        assert fetch.bytes_read == 11
        assert fetch.status == 200
        # Connected to the pinned address, not the hostname.
        assert transport.calls == [("93.184.216.34", 80, False, HOST)]

    asyncio.run(scenario())


def test_fetch_https_uses_tls_with_hostname():
    async def scenario():
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport, url=f"https://{HOST}/song.mp3")
        task = asyncio.ensure_future(fetch.run(sink))
        await transport.read_request()
        transport.respond(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        transport.close_server()
        await task
        assert fetch.error is None
        assert transport.calls == [("93.184.216.34", 443, True, HOST)]

    asyncio.run(scenario())


def test_fetch_chunked_with_trailers():
    async def scenario():
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport)
        task = asyncio.ensure_future(fetch.run(sink))
        await transport.read_request()
        transport.respond(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"5;ext=1\r\nhello\r\n"
            b"6\r\n world\r\n"
            b"0\r\nX-Trailer: done\r\n\r\n"
        )
        transport.close_server()
        await task
        assert fetch.error is None
        assert b"".join(chunks) == b"hello world"

    asyncio.run(scenario())


def test_fetch_read_until_close():
    async def scenario():
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport)
        task = asyncio.ensure_future(fetch.run(sink))
        await transport.read_request()
        transport.respond(b"HTTP/1.0 200 OK\r\n\r\nstreamed-body")
        transport.close_server()
        await task
        assert fetch.error is None
        assert b"".join(chunks) == b"streamed-body"

    asyncio.run(scenario())


def test_fetch_bad_content_length_longer_body():
    # Declared 5, sent 10: the fetch takes exactly the declared
    # body (HTTP framing) and finishes; it must not hang waiting
    # for more, and must not swallow the extra bytes as body.
    async def scenario():
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport)
        task = asyncio.ensure_future(fetch.run(sink))
        await transport.read_request()
        transport.respond(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\n0123456789")
        await asyncio.wait_for(task, 5)
        assert fetch.error is None
        assert b"".join(chunks) == b"01234"
        transport.close_server()

    asyncio.run(scenario())


def test_fetch_bad_content_length_truncated():
    # Declared 100, sent 10 and closed: a hard error, not a hang
    # and not a silent short body.
    async def scenario():
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport)
        task = asyncio.ensure_future(fetch.run(sink))
        await transport.read_request()
        transport.respond(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n0123456789")
        transport.close_server()
        await asyncio.wait_for(task, 5)
        assert isinstance(fetch.error, VoicePlaybackError)
        assert "truncated" in str(fetch.error)

    asyncio.run(scenario())


def test_fetch_redirect_relative_then_ok():
    async def scenario():
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport)
        task = asyncio.ensure_future(fetch.run(sink))
        await transport.read_request()
        transport.respond(
            b"HTTP/1.1 302 Found\r\nLocation: /final.mp3\r\nContent-Length: 0\r\n\r\n"
        )
        request2 = await transport.read_request()
        assert request2.startswith(b"GET /final.mp3 HTTP/1.1\r\n")
        transport.respond(b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\nabc")
        transport.close_server()
        await task
        assert fetch.error is None
        assert b"".join(chunks) == b"abc"
        assert len(transport.calls) == 2
        assert fetch.final_url == f"http://{HOST}/final.mp3"

    asyncio.run(scenario())


def test_fetch_redirect_loop_hits_hop_cap():
    async def scenario():
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport)
        task = asyncio.ensure_future(fetch.run(sink))
        for _ in range(POLICY.max_redirects + 1):
            await transport.read_request()
            transport.respond(
                b"HTTP/1.1 302 Found\r\nLocation: /loop\r\nContent-Length: 0\r\n\r\n"
            )
        await asyncio.wait_for(task, 5)
        assert isinstance(fetch.error, VoicePlaybackError)
        assert "too many redirects" in str(fetch.error)
        assert len(transport.calls) == POLICY.max_redirects + 1

    asyncio.run(scenario())


def test_fetch_redirect_to_private_rejected_before_connect():
    async def scenario():
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport)
        task = asyncio.ensure_future(fetch.run(sink))
        await transport.read_request()
        transport.respond(
            b"HTTP/1.1 302 Found\r\n"
            b"Location: http://127.0.0.1/evil.mp3\r\n"
            b"Content-Length: 0\r\n\r\n"
        )
        await asyncio.wait_for(task, 5)
        assert isinstance(fetch.error, VoiceUrlRejectedError)
        # The private target was never connected to.
        assert len(transport.calls) == 1

    asyncio.run(scenario())


def test_fetch_never_ending_server_idle_timeout():
    async def scenario():
        policy = FetchPolicy(idle_timeout=0.3, connect_timeout=2.0)
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport, policy=policy)
        task = asyncio.ensure_future(fetch.run(sink))
        await transport.read_request()
        transport.respond(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\npartial")
        # The server now says nothing, forever.
        await asyncio.wait_for(task, 5)
        assert isinstance(fetch.error, VoicePlaybackError)
        assert "idle timeout" in str(fetch.error)
        transport.close_server()

    asyncio.run(scenario())


def test_fetch_oversize_declared_rejected_before_body():
    async def scenario():
        policy = FetchPolicy(max_bytes=1024)
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport, policy=policy)
        task = asyncio.ensure_future(fetch.run(sink))
        await transport.read_request()
        transport.respond(
            b"HTTP/1.1 200 OK\r\nContent-Length: 2048\r\n\r\n" + b"x" * 2048
        )
        await asyncio.wait_for(task, 5)
        assert isinstance(fetch.error, VoicePlaybackError)
        assert "cap" in str(fetch.error)
        assert chunks == []  # no body byte was delivered
        transport.close_server()

    asyncio.run(scenario())


def test_fetch_oversize_chunked_aborts_mid_stream():
    async def scenario():
        policy = FetchPolicy(max_bytes=1024)
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport, policy=policy)
        task = asyncio.ensure_future(fetch.run(sink))
        await transport.read_request()
        body = b""
        for piece in (b"a" * 600, b"b" * 600, b"c" * 600):
            body += b"%x\r\n%s\r\n" % (len(piece), piece)
        body += b"0\r\n\r\n"
        transport.respond(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + body
        )
        await asyncio.wait_for(task, 5)
        assert isinstance(fetch.error, VoicePlaybackError)
        assert "cap" in str(fetch.error)
        # Only the first in-cap chunk reached the sink.
        assert b"".join(chunks) == b"a" * 600
        transport.close_server()

    asyncio.run(scenario())


def test_fetch_header_block_too_big():
    async def scenario():
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport)
        task = asyncio.ensure_future(fetch.run(sink))
        await transport.read_request()
        padding = b"".join(b"X-Pad-%d: %s\r\n" % (i, b"y" * 900) for i in range(30))
        transport.respond(
            b"HTTP/1.1 200 OK\r\n" + padding + b"Content-Length: 0\r\n\r\n"
        )
        await asyncio.wait_for(task, 5)
        assert isinstance(fetch.error, VoicePlaybackError)
        assert "header block" in str(fetch.error)
        transport.close_server()

    asyncio.run(scenario())


def test_fetch_too_many_headers():
    async def scenario():
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport)
        task = asyncio.ensure_future(fetch.run(sink))
        await transport.read_request()
        many = b"".join(b"X-H-%d: v\r\n" % i for i in range(101))
        transport.respond(b"HTTP/1.1 200 OK\r\n" + many + b"Content-Length: 0\r\n\r\n")
        await asyncio.wait_for(task, 5)
        assert isinstance(fetch.error, VoicePlaybackError)
        assert "headers" in str(fetch.error)
        transport.close_server()

    asyncio.run(scenario())


def test_fetch_header_line_too_long():
    async def scenario():
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport)
        task = asyncio.ensure_future(fetch.run(sink))
        await transport.read_request()
        transport.respond(b"HTTP/1.1 200 OK\r\nX-Long: " + b"z" * 9000 + b"\r\n\r\n")
        await asyncio.wait_for(task, 5)
        assert isinstance(fetch.error, VoicePlaybackError)
        transport.close_server()

    asyncio.run(scenario())


def test_fetch_location_too_long():
    async def scenario():
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport)
        task = asyncio.ensure_future(fetch.run(sink))
        await transport.read_request()
        transport.respond(
            b"HTTP/1.1 302 Found\r\nLocation: /"
            + b"a" * 3000
            + b"\r\nContent-Length: 0\r\n\r\n"
        )
        await asyncio.wait_for(task, 5)
        assert isinstance(fetch.error, VoicePlaybackError)
        assert "Location" in str(fetch.error)
        assert len(transport.calls) == 1
        transport.close_server()

    asyncio.run(scenario())


def test_fetch_content_encoding_rejected():
    async def scenario():
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport)
        task = asyncio.ensure_future(fetch.run(sink))
        await transport.read_request()
        transport.respond(
            b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nContent-Length: 3\r\n\r\nabc"
        )
        await asyncio.wait_for(task, 5)
        assert isinstance(fetch.error, VoicePlaybackError)
        assert "Content-Encoding" in str(fetch.error)
        assert chunks == []
        transport.close_server()

    asyncio.run(scenario())


def test_fetch_playlist_content_type_rejected():
    async def scenario():
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport)
        task = asyncio.ensure_future(fetch.run(sink))
        await transport.read_request()
        transport.respond(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: application/vnd.apple.mpegurl\r\n"
            b"Content-Length: 10\r\n\r\n#EXTM3U..."
        )
        await asyncio.wait_for(task, 5)
        assert isinstance(fetch.error, VoiceUrlRejectedError)
        assert chunks == []
        transport.close_server()

    asyncio.run(scenario())


def test_fetch_http_error_status():
    async def scenario():
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport)
        task = asyncio.ensure_future(fetch.run(sink))
        await transport.read_request()
        transport.respond(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
        await asyncio.wait_for(task, 5)
        assert isinstance(fetch.error, VoicePlaybackError)
        assert "404" in str(fetch.error)
        assert chunks == []
        transport.close_server()

    asyncio.run(scenario())


def test_fetch_rebinding_resolver_cannot_swap_address():
    # The resolver answers public on the first call and private on
    # every later call. The fetcher resolves once per hop and
    # connects to that resolution, so the swap never lands.
    async def scenario():
        answers = [[PUBLIC], [PRIVATE]]
        calls = []

        async def flip_resolver(host):
            calls.append(host)
            return answers[min(len(calls) - 1, 1)]

        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport, resolver=flip_resolver)
        task = asyncio.ensure_future(fetch.run(sink))
        await transport.read_request()
        transport.respond(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        transport.close_server()
        await task
        assert fetch.error is None
        assert calls == [HOST]  # exactly one resolution
        assert transport.calls == [("93.184.216.34", 80, False, HOST)]

    asyncio.run(scenario())


def test_fetch_pipe_lifecycle_no_leaks():
    # The pipe delivers bytes, and aclose leaves no task behind;
    # the server observes its side of the connection close when
    # the fetch ends.
    async def scenario():
        transport = FakeTransport()
        resolver = _resolver({HOST: [PUBLIC]})
        fetch = UrlFetch(URL, POLICY, resolver=resolver, connector=transport.connector)
        pipe = FetchPipe(fetch)
        reader = pipe.start()
        baseline = len(asyncio.all_tasks())
        await transport.read_request()
        transport.respond(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nabcde")
        loop = asyncio.get_running_loop()
        data = await loop.run_in_executor(None, reader.read)
        assert data == b"abcde"
        reader.close()
        # The fetcher closed its socket after the body: the
        # server's pending read sees EOF.
        rest = await asyncio.wait_for(transport.server_reader.read(), 5)
        assert rest == b""
        await pipe.aclose()
        await pipe.aclose()  # idempotent
        assert len(asyncio.all_tasks()) == baseline - 1  # pump gone
        assert pipe.task is not None
        assert pipe.task.done()
        transport.close_server()

    asyncio.run(scenario())


def test_fetch_pipe_aclose_cancels_mid_stream():
    # A fetch blocked on a silent server is cancelled by aclose;
    # the server observes the disconnect.
    async def scenario():
        policy = FetchPolicy(idle_timeout=60.0, connect_timeout=2.0)
        transport = FakeTransport()
        resolver = _resolver({HOST: [PUBLIC]})
        fetch = UrlFetch(URL, policy, resolver=resolver, connector=transport.connector)
        pipe = FetchPipe(fetch)
        reader = pipe.start()
        await transport.read_request()
        transport.respond(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\npartial")
        await asyncio.sleep(0.2)  # let the pump settle into the read
        await pipe.aclose()
        assert pipe.task is not None
        assert pipe.task.done()
        rest = await asyncio.wait_for(transport.server_reader.read(), 5)
        assert rest == b""  # server saw the client go away
        reader.close()
        transport.close_server()

    asyncio.run(scenario())


# --- Pinned-address fallback -------------------------------------------

PUBLIC2 = ipaddress.ip_address("93.184.216.35")


def test_fetch_falls_back_to_second_pinned_address():
    # One resolution pins two addresses; the first refuses the
    # connect and the second serves. The resolver is consulted
    # exactly once: the fallback walks the pinned set, it never
    # re-resolves.
    async def scenario():
        transport = FakeTransport()
        attempts = []
        real_connector = transport.connector

        async def flaky(
            address,
            port,
            *,
            tls,
            server_hostname,
            timeout,  # noqa: ASYNC109
        ):
            attempts.append(str(address))
            if len(attempts) == 1:
                raise OSError("connection refused")
            return await real_connector(
                address,
                port,
                tls=tls,
                server_hostname=server_hostname,
                timeout=timeout,
            )

        resolver = _resolver({HOST: [PUBLIC, PUBLIC2]})
        fetch = UrlFetch(URL, POLICY, resolver=resolver, connector=flaky)
        chunks = []

        async def sink(data):
            chunks.append(data)

        task = asyncio.ensure_future(fetch.run(sink))
        await transport.read_request()
        transport.respond(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        transport.close_server()
        await task
        assert fetch.error is None
        assert b"".join(chunks) == b"ok"
        assert attempts == ["93.184.216.34", "93.184.216.35"]
        assert resolver.calls == [HOST]

    asyncio.run(scenario())


def test_fetch_all_pinned_addresses_fail():
    async def scenario():
        async def refused(
            address,
            port,
            *,
            tls,
            server_hostname,
            timeout,  # noqa: ASYNC109
        ):
            raise OSError("connection refused")

        resolver = _resolver({HOST: [PUBLIC, PUBLIC2]})
        fetch = UrlFetch(URL, POLICY, resolver=resolver, connector=refused)
        chunks = []

        async def sink(data):
            chunks.append(data)

        await fetch.run(sink)
        assert isinstance(fetch.error, VoicePlaybackError)
        assert "could not connect" in str(fetch.error)
        assert chunks == []

    asyncio.run(scenario())


# --- Parser and transport edge branches ---------------------------------


def _serve_one(response, url=URL, policy=POLICY):
    """Run one fetch against a one-shot scripted response."""

    async def scenario():
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport, url=url, policy=policy)
        task = asyncio.ensure_future(fetch.run(sink))
        request = await transport.read_request()
        if response is not None:
            transport.respond(response)
        transport.close_server()
        await asyncio.wait_for(task, 5)
        return fetch, chunks, request

    return asyncio.run(scenario())


def test_fetch_malformed_status_line():
    fetch, chunks, _ = _serve_one(b"GARBAGE IN HERE\r\n\r\n")
    assert isinstance(fetch.error, VoicePlaybackError)
    assert "malformed status line" in str(fetch.error)


def test_fetch_non_numeric_status():
    fetch, chunks, _ = _serve_one(b"HTTP/1.1 ABC Weird\r\n\r\n")
    assert isinstance(fetch.error, VoicePlaybackError)
    assert "malformed status line" in str(fetch.error)


def test_fetch_close_without_response():
    fetch, chunks, _ = _serve_one(None)
    assert isinstance(fetch.error, VoicePlaybackError)
    assert "without a response" in str(fetch.error)


def test_fetch_close_mid_headers():
    fetch, chunks, _ = _serve_one(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n")
    assert isinstance(fetch.error, VoicePlaybackError)
    assert "mid-headers" in str(fetch.error)


def test_fetch_malformed_header_line():
    fetch, chunks, _ = _serve_one(b"HTTP/1.1 200 OK\r\nNoColonHere\r\n\r\n")
    assert isinstance(fetch.error, VoicePlaybackError)
    assert "malformed header" in str(fetch.error)


def test_fetch_conflicting_content_length():
    fetch, chunks, _ = _serve_one(
        b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nContent-Length: 6\r\n\r\nhello!"
    )
    assert isinstance(fetch.error, VoicePlaybackError)
    assert "conflicting Content-Length" in str(fetch.error)


def test_fetch_repeated_same_content_length_ok():
    fetch, chunks, _ = _serve_one(
        b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nContent-Length: 5\r\n\r\nhello"
    )
    assert fetch.error is None
    assert b"".join(chunks) == b"hello"


def test_fetch_invalid_content_length():
    fetch, chunks, _ = _serve_one(
        b"HTTP/1.1 200 OK\r\nContent-Length: abc\r\n\r\nhello"
    )
    assert isinstance(fetch.error, VoicePlaybackError)
    assert "invalid Content-Length" in str(fetch.error)


def test_fetch_negative_content_length():
    fetch, chunks, _ = _serve_one(b"HTTP/1.1 200 OK\r\nContent-Length: -5\r\n\r\nhello")
    assert isinstance(fetch.error, VoicePlaybackError)
    assert "negative Content-Length" in str(fetch.error)


def test_fetch_overlong_status_line():
    fetch, chunks, _ = _serve_one(b"HTTP/1.1 200 " + b"x" * 9000 + b"\r\n\r\n")
    assert isinstance(fetch.error, VoicePlaybackError)
    assert "over-long status line" in str(fetch.error)


def test_fetch_line_over_reader_limit():
    # A header line past the transport's own buffer limit (the
    # fake transport's is 1 MiB) makes readline raise ValueError;
    # the parser reports it in its own words, not the transport's.
    fetch, chunks, _ = _serve_one(
        b"HTTP/1.1 200 OK\r\nX-Huge: " + b"z" * 1_100_000 + b"\r\n\r\n"
    )
    assert isinstance(fetch.error, VoicePlaybackError)
    assert "parser limit" in str(fetch.error)


def test_fetch_redirect_without_location():
    fetch, chunks, _ = _serve_one(b"HTTP/1.1 302 Found\r\nContent-Length: 0\r\n\r\n")
    assert isinstance(fetch.error, VoicePlaybackError)
    assert "without a Location" in str(fetch.error)


def test_fetch_unsupported_transfer_encoding():
    fetch, chunks, _ = _serve_one(
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: gzip\r\n\r\nabc"
    )
    assert isinstance(fetch.error, VoicePlaybackError)
    assert "only chunked is supported" in str(fetch.error)


def test_fetch_chunked_malformed_size():
    fetch, chunks, _ = _serve_one(
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\nabc\r\n"
    )
    assert isinstance(fetch.error, VoicePlaybackError)
    assert "malformed chunk size" in str(fetch.error)


def test_fetch_chunked_truncated_chunk():
    fetch, chunks, _ = _serve_one(
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nab"
    )
    assert isinstance(fetch.error, VoicePlaybackError)
    assert "truncated chunk" in str(fetch.error)


def test_fetch_chunked_bad_ending():
    fetch, chunks, _ = _serve_one(
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nabXX0\r\n\r\n"
    )
    assert isinstance(fetch.error, VoicePlaybackError)
    assert "malformed chunk ending" in str(fetch.error)


def test_fetch_chunked_close_mid_chunk_size():
    fetch, chunks, _ = _serve_one(
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
    )
    assert isinstance(fetch.error, VoicePlaybackError)
    assert "mid-chunk" in str(fetch.error)


def test_fetch_chunked_too_many_trailers():
    trailers = b"".join(b"X-T-%d: v\r\n" % i for i in range(101))
    fetch, chunks, _ = _serve_one(
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n"
        + trailers
        + b"\r\n"
    )
    assert isinstance(fetch.error, VoicePlaybackError)
    assert "trailer" in str(fetch.error)


def test_fetch_chunked_close_mid_trailers():
    fetch, chunks, _ = _serve_one(
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n0\r\nX-T: v\r\n"
    )
    assert isinstance(fetch.error, VoicePlaybackError)
    assert "mid-trailers" in str(fetch.error)


def test_fetch_query_and_nondefault_port_in_request():
    async def scenario():
        policy = FetchPolicy(ports=frozenset({8080}))
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(
            transport, url=f"http://{HOST}:8080/song.mp3?token=1", policy=policy
        )
        task = asyncio.ensure_future(fetch.run(sink))
        request = await transport.read_request()
        assert request.startswith(b"GET /song.mp3?token=1 HTTP/1.1\r\n")
        assert b"Host: media.example:8080\r\n" in request
        transport.respond(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        transport.close_server()
        await task
        assert fetch.error is None

    asyncio.run(scenario())


def test_fetch_sink_failure_is_wrapped_with_host_only():
    async def scenario():
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport)

        async def bad_sink(data):
            raise RuntimeError("consumer exploded")

        task = asyncio.ensure_future(fetch.run(bad_sink))
        await transport.read_request()
        transport.respond(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello")
        await asyncio.wait_for(task, 5)
        assert isinstance(fetch.error, VoicePlaybackError)
        assert "media.example" in str(fetch.error)
        transport.close_server()

    asyncio.run(scenario())


def test_validate_url_resolver_playback_error_passthrough():
    async def scenario():
        async def picky(host):
            raise VoiceUrlRejectedError("resolver says no")

        with pytest.raises(VoiceUrlRejectedError, match="resolver says no"):
            await validate_url(URL, POLICY, picky)

    asyncio.run(scenario())


def test_fetch_policy_from_config():
    from rootbot.config import BotConfig

    policy = FetchPolicy.from_config(
        BotConfig(
            allow_private_hosts=["NAS.lan.", "nas.lan"],
            voice_url_ports=[443],
            voice_url_max_bytes=1234,
            voice_url_connect_timeout=3.0,
            voice_url_idle_timeout=4.0,
            voice_url_dns_timeout=2.5,
        )
    )
    assert policy.allow_private_hosts == frozenset({"nas.lan"})
    assert policy.ports == frozenset({443})
    assert policy.max_bytes == 1234
    assert policy.connect_timeout == 3.0
    assert policy.idle_timeout == 4.0
    assert policy.dns_timeout == 2.5


def test_default_resolver_dedupes_and_skips_non_text():
    # The default resolver goes through the running loop's
    # getaddrinfo; patch that one method on the loop instance to
    # script its answers (no real DNS in tests).
    async def scenario():
        from rootbot.voice.fetch import _default_resolver

        loop = asyncio.get_running_loop()
        infos = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (b"10.0.0.1", 0)),
            (
                socket.AF_INET6,
                socket.SOCK_STREAM,
                6,
                "",
                ("2606:4700:4700::1111", 0, 0, 0),
            ),
        ]

        async def fake_getaddrinfo(host, port, **kwargs):
            assert host == "media.example"
            return infos

        loop.getaddrinfo = fake_getaddrinfo  # type: ignore[method-assign]
        try:
            addresses = await _default_resolver("media.example")
        finally:
            del loop.getaddrinfo
        assert addresses == [
            ipaddress.ip_address("93.184.216.34"),
            ipaddress.ip_address("2606:4700:4700::1111"),
        ]

    asyncio.run(scenario())


def test_default_connector_passes_connect_kwargs(monkeypatch):
    # The default connector is exercised with asyncio.open_connection
    # patched out: what is asserted is the wiring (pinned address,
    # timeout bound, TLS context + server_hostname for https).
    async def scenario():
        from rootbot.voice import fetch as fetch_module

        seen = {}

        async def fake_open_connection(host, port, **kwargs):
            seen.update(host=host, port=port, kwargs=kwargs)
            return ("reader", "writer")

        monkeypatch.setattr(asyncio, "open_connection", fake_open_connection)
        reader, writer = await fetch_module._default_connector(
            PUBLIC, 443, tls=True, server_hostname=HOST, timeout=3.0
        )
        assert (reader, writer) == ("reader", "writer")
        assert seen["host"] == "93.184.216.34"
        assert seen["port"] == 443
        assert seen["kwargs"]["server_hostname"] == HOST
        assert "ssl" in seen["kwargs"]

        seen.clear()
        await fetch_module._default_connector(
            PUBLIC, 80, tls=False, server_hostname=HOST, timeout=3.0
        )
        assert "ssl" not in seen["kwargs"]
        assert "server_hostname" not in seen["kwargs"]

    asyncio.run(scenario())


def test_fetch_pipe_consumer_gone_marks_fetch():
    # ffmpeg's side of the pipe goes away before the body arrives:
    # the pump's write fails, the fetch is marked consumer-gone,
    # and that is not recorded as a fetch error.
    async def scenario():
        transport = FakeTransport()
        resolver = _resolver({HOST: [PUBLIC]})
        fetch = UrlFetch(URL, POLICY, resolver=resolver, connector=transport.connector)
        pipe = FetchPipe(fetch)
        reader = pipe.start()
        await transport.read_request()
        reader.close()  # the consumer is gone before any byte flows
        transport.respond(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nabcde")
        assert pipe.task is not None
        await asyncio.wait_for(pipe.task, 5)
        assert fetch.consumer_gone is True
        assert fetch.error is None
        await pipe.aclose()
        transport.close_server()

    asyncio.run(scenario())


def test_fetch_pipe_aclose_without_start():
    async def scenario():
        fetch = UrlFetch(URL, POLICY, resolver=_resolver({HOST: [PUBLIC]}))
        pipe = FetchPipe(fetch)
        await pipe.aclose()  # never started: a no-op, not an error
        await pipe._pump()  # no write end was ever installed

    asyncio.run(scenario())


# --- Validator leftovers -------------------------------------------------


def test_blocked_reason_not_global_fallback():
    # 2001:2::/48 (benchmarking) is non-global in the ipaddress
    # tables but in no explicit blocked range: the is_global half
    # of the rule is what refuses it.
    with pytest.raises(VoiceUrlRejectedError, match="not a public"):
        validate_url_syntax("http://[2001:2::1]/x.mp3", POLICY)


def test_parse_ip_literal_rejects_bad_spellings():
    assert parse_ip_literal("0x") is None  # hex prefix, no digits
    assert parse_ip_literal("08") is None  # invalid octal
    assert parse_ip_literal("1.2.3.9999") is None  # last part too wide
    assert parse_ip_literal("300.1.1.1") is None  # leading part > 255


def test_url_without_host_rejected():
    with pytest.raises(VoiceUrlRejectedError, match="no host"):
        validate_url_syntax("http:///x.mp3", POLICY)


def test_url_bad_port_rejected():
    with pytest.raises(VoiceUrlRejectedError, match="bad port"):
        validate_url_syntax("http://example.com:99999/x.mp3", POLICY)


def test_trailing_dot_host_normalised():
    target = validate_url_syntax("http://example.com./x.mp3", POLICY)
    assert target.host == "example.com"


def test_validate_url_literal_never_resolves():
    async def scenario():
        resolver = _resolver({})
        target = await validate_url("http://8.8.8.8/x.mp3", POLICY, resolver)
        assert target.addresses == (ipaddress.ip_address("8.8.8.8"),)
        assert resolver.calls == []

    asyncio.run(scenario())


def test_fetch_silent_server_readline_idle_timeout():
    # The server accepts and says nothing at all: the bound that
    # fires is the readline (status line) idle timeout.
    async def scenario():
        policy = FetchPolicy(idle_timeout=0.3, connect_timeout=2.0)
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport, policy=policy)
        task = asyncio.ensure_future(fetch.run(sink))
        await transport.read_request()
        await asyncio.wait_for(task, 5)
        assert isinstance(fetch.error, VoicePlaybackError)
        assert "idle timeout" in str(fetch.error)
        transport.close_server()

    asyncio.run(scenario())


def test_fetch_chunked_ending_cut_short():
    # One byte of the two-byte chunk ending, then EOF: the
    # readexactly reports the connection closed mid-body.
    fetch, chunks, _ = _serve_one(
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nab\r"
    )
    assert isinstance(fetch.error, VoicePlaybackError)
    assert "mid-body" in str(fetch.error)


def test_fetch_chunked_ending_stalls():
    # The chunk data arrives and the ending never does: the
    # readexactly idle timeout fires.
    async def scenario():
        policy = FetchPolicy(idle_timeout=0.3, connect_timeout=2.0)
        transport = FakeTransport()
        fetch, chunks, sink = _fetch(transport, policy=policy)
        task = asyncio.ensure_future(fetch.run(sink))
        await transport.read_request()
        transport.respond(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nab"
        )
        await asyncio.wait_for(task, 5)
        assert isinstance(fetch.error, VoicePlaybackError)
        assert "idle timeout" in str(fetch.error)
        transport.close_server()

    asyncio.run(scenario())
