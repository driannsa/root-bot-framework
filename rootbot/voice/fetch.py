"""Validating fetch for plugin voice URLs (Std section 4).

The SSRF seam of the plugin voice facade. ``VoiceConnection``
never hands a URL to ffmpeg: ffmpeg follows redirects internally
and re-resolves hostnames when it connects, and it has no option
to disable either or to pin a checked address, so a URL validated
by the framework could still land on a private address inside
ffmpeg. Instead the framework fetches the URL itself, through
this module, and pipes the bytes into ffmpeg's stdin.

Three pieces:

- The **validator** (:func:`validate_url_syntax` and
  :func:`validate_url`). A playback URL must be http/https, must
  not carry userinfo, must use an allowed port, and must not name
  a playlist (HLS/DASH are rejected, not half-supported). Every
  address the host resolves to must be a public address: an
  explicit blocked-range list plus ``is_global``, with IPv4-mapped
  IPv6 unwrapped and the embedded IPv4 of 6to4 and NAT64 forms
  checked as well. IP literals in any inet_aton spelling
  (``2130706433``, ``0x7f000001``, ``0177.0.0.1``) are decoded to
  the address they denote before the same check. Hosts on
  ``BotConfig.allow_private_hosts`` skip the public-address rule
  only; they are still resolved once and pinned. One layer sits
  above that exemption and is never skipped: the hard-deny list
  (the link-local ranges and the well-known cloud metadata
  addresses), checked for literals and resolved addresses alike,
  after the same embedded-address unwrapping, so no operator
  exemption can turn the fetcher into a metadata-service client.
  Resolution itself is bounded: every hop's lookup runs under
  the policy's DNS timeout and a process-wide concurrency cap,
  so a hanging resolver stalls nothing.

- The **fetcher** (:class:`UrlFetch`), a hand-rolled HTTP/1.1
  client on stdlib asyncio (the framework has no HTTP client
  dependency to reuse). Per hop it resolves once, validates, and
  connects to the *pinned* address (TLS through the default
  context, ``server_hostname`` set to the original hostname, so
  SNI and certificate verification use the real name). Redirects
  are followed manually, at most 5 hops, re-running the full
  validation per hop; a rebinding resolver cannot swap the
  address between check and connect because the checked
  resolution is the connected one. No credentials exist to leak:
  the request carries no Authorization or Cookie header at all.
  The response parser has hard limits (header block, header
  count, line length, Location length), only identity
  Content-Encoding is accepted, and a size cap bounds bodies
  whose length is declared up front or discovered while
  streaming.

- The **pipe** (:class:`FetchPipe`), which pumps a fetch into an
  OS pipe whose read end becomes ffmpeg's stdin, and whose
  ``aclose`` is the one teardown the voice connection calls when
  a segment ends for any reason.

Only hosts are ever logged here, never full URLs: stream URL
query strings carry signed tokens.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import os
import socket
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlparse

from rootbot.errors import VoicePlaybackError, VoiceUrlRejectedError
from rootbot.logging import get_logger

if TYPE_CHECKING:
    from rootbot.config import BotConfig

__all__ = [
    "FetchPipe",
    "FetchPolicy",
    "UrlFetch",
    "blocked_reason",
    "parse_ip_literal",
    "validate_url",
    "validate_url_syntax",
]

log = get_logger("rootbot.urlfetch")

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str], Awaitable[list[IPAddress]]]
Connector = Callable[
    ...,
    Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]],
]
Sink = Callable[[bytes], Awaitable[None]]

# Parser hard limits (Std section 4): a hostile or broken server
# must not be able to grow memory or stall the parser without
# bound. The reader's own buffer limit sits above the line limit
# so the parser's checks, not the transport's, are what fire.
MAX_HEADER_BLOCK_BYTES = 16 * 1024
MAX_HEADERS = 100
MAX_HEADER_LINE_BYTES = 8 * 1024
MAX_LOCATION_BYTES = 2048
MAX_REDIRECTS = 5
_READER_LIMIT = 64 * 1024
_CHUNK = 64 * 1024

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_PLAYLIST_CONTENT_TYPES = frozenset(
    {
        "application/vnd.apple.mpegurl",
        "application/x-mpegurl",
        "application/mpegurl",
        "audio/mpegurl",
        "audio/x-mpegurl",
        "application/dash+xml",
    }
)
_PLAYLIST_SUFFIXES = (".m3u8", ".mpd")

# Explicitly blocked ranges. The check is "is_global AND not in
# this list": is_global alone is not enough, because its answer
# for some ranges (CGNAT 100.64.0.0/10 is the known case) changed
# between Python versions, and this list must mean the same thing
# on every supported Python. 169.254.0.0/16 covers the cloud
# metadata address 169.254.169.254.
_BLOCKED_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "0.0.0.0/8",  # "this host on this network" (incl. 0.0.0.0)
        "10.0.0.0/8",  # RFC1918
        "100.64.0.0/10",  # CGNAT shared address space
        "127.0.0.0/8",  # loopback
        "169.254.0.0/16",  # link-local (incl. 169.254.169.254 metadata)
        "172.16.0.0/12",  # RFC1918
        "192.0.0.0/24",  # IETF special purpose
        "192.0.2.0/24",  # TEST-NET-1 (documentation)
        "192.88.99.0/24",  # 6to4 relay anycast (deprecated)
        "192.168.0.0/16",  # RFC1918
        "198.18.0.0/15",  # benchmarking
        "198.51.100.0/24",  # TEST-NET-2 (documentation)
        "203.0.113.0/24",  # TEST-NET-3 (documentation)
        "224.0.0.0/4",  # multicast
        "240.0.0.0/4",  # reserved (incl. 255.255.255.255)
        "::/128",  # unspecified
        "::1/128",  # loopback
        "64:ff9b:1::/48",  # local-use NAT64 (embedded form differs)
        "100::/64",  # discard-only
        "2001::/32",  # Teredo (embeds an obscured IPv4; refused whole)
        "2001:db8::/32",  # documentation
        "fc00::/7",  # unique local
        "fe80::/10",  # link-local
        "ff00::/8",  # multicast
    )
)
_SIXTO4 = ipaddress.ip_network("2002::/16")
_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")

# Hard-deny layer (Std section 4): ranges and exact addresses
# that stay blocked even for hosts on allow_private_hosts. The
# exemption exists so an operator can let the fetcher reach a
# LAN address (a NAS serving media); it must never become a
# route to a cloud metadata endpoint, so this layer is consulted
# BEFORE and INDEPENDENTLY of the exemption, for IP literals and
# resolved addresses alike, after the same embedded-address
# unwrapping blocked_reason performs (a 6to4 or NAT64 form of a
# metadata address is a metadata address). Most of these are
# already covered by _BLOCKED_NETWORKS under the default policy;
# the layer's work is the non-exemptability, plus the one entry
# no range covers: 168.63.129.16, Azure's wireserver, which is a
# public (is_global) address.
_HARD_DENY_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "169.254.0.0/16",  # link-local (incl. every 169.254.x metadata service)
        "fe80::/10",  # IPv6 link-local
    )
)
_HARD_DENY_ADDRESSES: frozenset[IPAddress] = frozenset(
    ipaddress.ip_address(address)
    for address in (
        "169.254.169.254",  # EC2 / GCE-style instance metadata
        "169.254.170.2",  # ECS task metadata
        "fd00:ec2::254",  # EC2 IPv6 instance metadata
        "100.100.100.200",  # Alibaba Cloud instance metadata
        "168.63.129.16",  # Azure wireserver (public; no range covers it)
    )
)

# Resolution fan-out bound (Std section 4): a burst of fetches
# (tracks starting, redirect chains) must not fan out into
# unbounded concurrent DNS lookups. At most this many resolutions
# run at once, process-wide; see _resolution_semaphore.
_MAX_CONCURRENT_RESOLUTIONS = 4


@dataclass(frozen=True)
class FetchPolicy:
    """The SSRF rules one fetch runs under (Std section 4).

    Built from :class:`rootbot.config.BotConfig` by
    :meth:`from_config`; tests and embedders may build one
    directly. ``max_bytes`` of None means no size cap (the
    framework config always sets one).
    """

    allow_private_hosts: frozenset[str] = frozenset()
    ports: frozenset[int] = frozenset({80, 443})
    max_bytes: int | None = 512 * 1024 * 1024
    connect_timeout: float = 10.0
    idle_timeout: float = 15.0
    dns_timeout: float = 5.0
    max_redirects: int = MAX_REDIRECTS

    @classmethod
    def from_config(cls, config: BotConfig) -> FetchPolicy:
        return cls(
            allow_private_hosts=frozenset(
                host.strip().lower().rstrip(".") for host in config.allow_private_hosts
            ),
            ports=frozenset(config.voice_url_ports),
            max_bytes=config.voice_url_max_bytes,
            connect_timeout=float(config.voice_url_connect_timeout),
            idle_timeout=float(config.voice_url_idle_timeout),
            dns_timeout=float(config.voice_url_dns_timeout),
        )


def _embedded_candidates(address: IPAddress) -> list[IPAddress]:
    """The addresses a verdict about ``address`` must judge.

    For the translation forms the embedded IPv4 decides: the
    outer address of a 6to4 or NAT64 address says nothing about
    where traffic lands (and ipaddress marks all of 2002::/16
    non-global regardless of the embedded address), while an
    IPv4-mapped address simply is its IPv4.
    """
    if isinstance(address, ipaddress.IPv6Address):
        mapped = address.ipv4_mapped
        if mapped is not None:
            return [mapped]
        if address in _SIXTO4:
            return [ipaddress.IPv4Address((int(address) >> 80) & 0xFFFFFFFF)]
        if address in _NAT64_WELL_KNOWN:
            return [ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)]
    return [address]


def blocked_reason(address: IPAddress) -> str | None:
    """Why ``address`` may not be connected to, or None if public.

    Pure and table-driven. IPv4-mapped IPv6 is unwrapped first;
    for 6to4 (2002::/16) and well-known NAT64 (64:ff9b::/96) the
    embedded IPv4 carries the verdict (see below).
    """
    for candidate in _embedded_candidates(address):
        for network in _BLOCKED_NETWORKS:
            if candidate.version == network.version and candidate in network:
                return f"address {candidate} is in blocked range {network}"
        if not candidate.is_global:
            return f"address {candidate} is not a public (global) address"
    return None


def _hard_deny_reason(address: IPAddress) -> str | None:
    """Why ``address`` is hard-denied, or None if it is not.

    The layer above :func:`blocked_reason` that
    ``allow_private_hosts`` cannot exempt: link-local ranges and
    the well-known cloud metadata addresses, judged after the
    same embedded-address unwrapping (a NAT64 form of a metadata
    address is a metadata address).
    """
    for candidate in _embedded_candidates(address):
        for network in _HARD_DENY_NETWORKS:
            if candidate.version == network.version and candidate in network:
                return (
                    f"address {candidate} is in hard-denied range {network} "
                    "(never exempted by allow_private_hosts)"
                )
        if candidate in _HARD_DENY_ADDRESSES:
            return (
                f"address {candidate} is a hard-denied metadata address "
                "(never exempted by allow_private_hosts)"
            )
    return None


_resolution_semaphore_state: (
    tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None
) = None


def _resolution_semaphore() -> asyncio.Semaphore:
    """The one semaphore bounding concurrent DNS resolutions.

    Kept per event loop: tests and embedders run many loops in
    one process, and a semaphore first used on a closed loop
    must not poison a later one, so a loop change replaces it.
    """
    global _resolution_semaphore_state
    loop = asyncio.get_running_loop()
    state = _resolution_semaphore_state
    if state is None or state[0] is not loop:
        state = (loop, asyncio.Semaphore(_MAX_CONCURRENT_RESOLUTIONS))
        _resolution_semaphore_state = state
    return state[1]


def _aton_part(part: str) -> int | None:
    try:
        if part.lower().startswith("0x"):
            return int(part, 16)
        if len(part) > 1 and part.startswith("0"):
            return int(part, 8)
        if part.isdigit():
            return int(part, 10)
    except ValueError:
        return None
    return None


def parse_ip_literal(host: str) -> IPAddress | None:
    """The address a host literal denotes, or None if it is a name.

    Canonical dotted-quad and IPv6 forms go through
    :mod:`ipaddress`. On top of that, the inet_aton spellings are
    decoded to the address they denote (``2130706433``,
    ``0x7f000001``, ``0177.0.0.1``, ``127.1``): a resolver would
    happily resolve several of them to loopback, so the validator
    must see them as addresses, not names. A host that merely
    looks word-like (``deadbeef``) stays a name.
    """
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    if not host or any(c not in "0123456789abcdefABCDEFxX." for c in host):
        return None
    parts = host.split(".")
    if len(parts) > 4 or any(part == "" for part in parts):
        return None
    values: list[int] = []
    for part in parts:
        value = _aton_part(part)
        if value is None:
            return None
        values.append(value)
    for value in values[:-1]:
        if value > 255:
            return None
    last_bits = 8 * (5 - len(values))
    if values[-1] >= (1 << last_bits):
        return None
    result = 0
    for value in values[:-1]:
        result = (result << 8) | value
    result = (result << last_bits) | values[-1]
    return ipaddress.IPv4Address(result)


@dataclass(frozen=True)
class ValidatedTarget:
    """A URL after validation: where a fetch may connect.

    ``addresses`` is the pinned resolution (empty when only the
    syntax was validated); the fetcher connects to exactly these,
    never to a fresh lookup.
    """

    scheme: str
    host: str
    port: int
    addresses: tuple[IPAddress, ...] = ()
    private_allowed: bool = False


def validate_url_syntax(url: str, policy: FetchPolicy) -> ValidatedTarget:
    """Every URL check that does not need DNS (Std section 4).

    Raises :class:`VoiceUrlRejectedError` for a non-http(s)
    scheme, userinfo, a disallowed port, a playlist path, or an
    IP-literal host (in any spelling) that is hard-denied or not
    public. A
    hostname target comes back with no addresses; resolving and
    checking those is :func:`validate_url`'s step, which the
    fetcher runs itself immediately before connecting.
    """
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise VoiceUrlRejectedError(f"voice URL scheme {scheme!r} is not http or https")
    if parsed.username is not None or parsed.password is not None:
        raise VoiceUrlRejectedError("voice URL must not carry userinfo")
    host = parsed.hostname
    if not host:
        raise VoiceUrlRejectedError("voice URL has no host")
    if host.endswith("."):
        host = host[:-1]
    try:
        explicit_port = parsed.port
    except ValueError as e:
        raise VoiceUrlRejectedError(f"voice URL host {host} has a bad port") from e
    port = (
        explicit_port
        if explicit_port is not None
        else (443 if scheme == "https" else 80)
    )
    if port not in policy.ports:
        raise VoiceUrlRejectedError(
            f"voice URL host {host} uses port {port}, which is not allowed"
        )
    if parsed.path.lower().endswith(_PLAYLIST_SUFFIXES):
        raise VoiceUrlRejectedError(
            f"voice URL host {host} names a playlist (HLS/DASH are not supported)"
        )
    private_allowed = host in policy.allow_private_hosts
    literal = parse_ip_literal(host)
    if literal is not None:
        # The hard-deny layer runs before the exemption: an
        # allowlisted metadata literal is still refused.
        reason = _hard_deny_reason(literal)
        if reason is not None:
            raise VoiceUrlRejectedError(f"voice URL host {host} is rejected: {reason}")
        if not private_allowed:
            reason = blocked_reason(literal)
            if reason is not None:
                raise VoiceUrlRejectedError(
                    f"voice URL host {host} is rejected: {reason}"
                )
        return ValidatedTarget(scheme, host, port, (literal,), private_allowed)
    return ValidatedTarget(scheme, host, port, (), private_allowed)


@contextlib.asynccontextmanager
async def _timeout(seconds: float) -> AsyncIterator[None]:
    """``asyncio.timeout`` with the Python 3.11 conversion flaw fixed.

    On 3.11, ``asyncio.timeout`` converts an expired deadline to
    ``TimeoutError`` only when the escaping ``CancelledError`` is the
    exact class object ``asyncio.timeouts`` compares against. Some
    environments end up with two ``asyncio.exceptions.CancelledError``
    classes (observed under coverage on 3.11: the class a task
    cancellation raises is not the class ``asyncio.exceptions`` then
    holds), and then the conversion, and any ``except
    asyncio.CancelledError``, silently misses and the raw
    cancellation escapes. 3.12+ is unaffected. So: catch broadly,
    and when this timeout's deadline has in fact expired and the
    exception is a cancellation by name, convert it here. A
    cancellation that arrives before the deadline (the owner closing
    the fetch) propagates untouched.
    """
    tm = asyncio.timeout(seconds)
    try:
        async with tm:
            yield
    except BaseException as e:
        if tm.expired() and _is_cancellation(e):
            raise TimeoutError(f"timed out after {seconds}s") from None
        raise


def _is_cancellation(exc: BaseException) -> bool:
    """True for a task cancellation, whichever class raised it.

    Companion to :func:`_timeout`: where two
    ``asyncio.exceptions.CancelledError`` classes exist in one
    process, an ``except asyncio.CancelledError`` (or a
    ``contextlib.suppress`` of it) can silently miss a cancellation
    raised as the other class, so the check is by name.
    """
    return type(exc).__name__ == "CancelledError"


async def _default_resolver(host: str) -> list[IPAddress]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    addresses: list[IPAddress] = []
    seen: set[str] = set()
    for info in infos:
        raw = info[4][0]
        if not isinstance(raw, str):
            continue
        if raw not in seen:
            seen.add(raw)
            addresses.append(ipaddress.ip_address(raw))
    return addresses


async def validate_url(
    url: str, policy: FetchPolicy, resolver: Resolver | None = None
) -> ValidatedTarget:
    """Syntax validation plus one resolution, fully checked.

    The returned target pins the exact addresses that passed;
    the fetcher connects to those and no others, so a resolver
    that answers differently a moment later (rebinding) cannot
    change where the connection goes.
    """
    target = validate_url_syntax(url, policy)
    if target.addresses:
        return target
    resolve = resolver if resolver is not None else _default_resolver
    try:
        # Every hop resolves through here, so every hop gets the
        # DNS timeout and the concurrency slot: the timeout bounds
        # the whole resolution step (slot wait included), and a
        # hanging resolver surfaces as a fetch error, never as a
        # raw TimeoutError and never as an unbounded stall.
        async with _timeout(policy.dns_timeout), _resolution_semaphore():
            addresses = await resolve(target.host)
    except TimeoutError as e:
        raise VoicePlaybackError(
            f"voice URL host {target.host} did not resolve within "
            f"{policy.dns_timeout}s (DNS timeout)"
        ) from e
    except VoicePlaybackError:
        raise
    except Exception as e:
        raise VoicePlaybackError(
            f"voice URL host {target.host} could not be resolved: {e}"
        ) from e
    if not addresses:
        raise VoicePlaybackError(
            f"voice URL host {target.host} did not resolve to any address"
        )
    # The hard-deny layer applies to every resolved address,
    # exempted host or not; one hard-denied address refuses the
    # whole resolution, like any other blocked address.
    for address in addresses:
        reason = _hard_deny_reason(address)
        if reason is not None:
            raise VoiceUrlRejectedError(
                f"voice URL host {target.host} is rejected: {reason}"
            )
    if not target.private_allowed:
        for address in addresses:
            reason = blocked_reason(address)
            if reason is not None:
                raise VoiceUrlRejectedError(
                    f"voice URL host {target.host} is rejected: {reason}"
                )
    return replace(target, addresses=tuple(addresses))


async def _default_connector(
    address: IPAddress,
    port: int,
    *,
    tls: bool,
    server_hostname: str,
    timeout: float,  # noqa: ASYNC109 - a connect bound, applied via _timeout
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Connect to the pinned ``address`` (never the hostname).

    TLS uses the default context: certificate verification is
    CERT_REQUIRED with hostname checking, and ``server_hostname``
    is the original hostname, so SNI and the certificate are
    checked against the real name while the socket goes to the
    validated address.
    """
    kwargs: dict[str, Any] = {"limit": _READER_LIMIT}
    if tls:
        kwargs["ssl"] = ssl.create_default_context()
        kwargs["server_hostname"] = server_hostname
    async with _timeout(timeout):
        return await asyncio.open_connection(str(address), port, **kwargs)


class _ConsumerGoneError(Exception):
    """The pipe's reader (ffmpeg) went away mid-fetch."""


class UrlFetch:
    """One HTTP fetch, streamed to a sink (Std section 4).

    ``run`` never raises for a fetch failure: the outcome is
    recorded on :attr:`error` (None on a clean, complete body)
    and :attr:`opened` is set once response headers have been
    validated, or when the fetch fails before that. Cancellation
    still propagates (and closes the connection). The fetch is
    single-use.
    """

    def __init__(
        self,
        url: str,
        policy: FetchPolicy,
        *,
        resolver: Resolver | None = None,
        connector: Connector | None = None,
    ) -> None:
        self.url = url
        self.policy = policy
        self.error: BaseException | None = None
        self.opened = asyncio.Event()
        self.bytes_read = 0
        self.status: int | None = None
        self.final_url = url
        self.consumer_gone = False
        self._resolver = resolver
        self._connector = connector if connector is not None else _default_connector
        self._writer: asyncio.StreamWriter | None = None

    async def run(self, sink: Sink) -> None:
        try:
            await self._run(sink)
        except _ConsumerGoneError:
            self.consumer_gone = True
        except VoicePlaybackError as e:
            self.error = e
        except Exception as e:
            host = urlparse(self.final_url).hostname or "?"
            self.error = VoicePlaybackError(f"fetch from host {host} failed: {e!r}")
        finally:
            self.opened.set()
            self._close_writer()

    def _close_writer(self) -> None:
        writer, self._writer = self._writer, None
        if writer is not None:
            with contextlib.suppress(Exception):
                writer.close()

    async def _run(self, sink: Sink) -> None:
        url = self.url
        for hop in range(self.policy.max_redirects + 1):
            target = await validate_url(url, self.policy, self._resolver)
            self.final_url = url
            reader, writer = await self._connect(target)
            self._writer = writer
            try:
                status, headers = await self._round_trip(reader, writer, target, url)
                if status in _REDIRECT_STATUSES:
                    location = headers.get("location")
                    if location is None:
                        raise VoicePlaybackError(
                            f"host {target.host} redirected without a Location"
                        )
                    if len(location.encode("utf-8", "replace")) > MAX_LOCATION_BYTES:
                        raise VoicePlaybackError(
                            f"host {target.host} sent an over-long Location header"
                        )
                    if hop >= self.policy.max_redirects:
                        raise VoicePlaybackError(
                            f"host {target.host}: too many redirects "
                            f"(over {self.policy.max_redirects})"
                        )
                    url = urljoin(url, location)
                    continue
                if not 200 <= status < 300:
                    raise VoicePlaybackError(
                        f"host {target.host} answered HTTP {status}"
                    )
                encoding = headers.get("content-encoding", "identity").strip().lower()
                if encoding != "identity":
                    raise VoicePlaybackError(
                        f"host {target.host} answered with Content-Encoding "
                        f"{encoding!r}; only identity is accepted"
                    )
                content_type = (
                    headers.get("content-type", "").split(";")[0].strip().lower()
                )
                if content_type in _PLAYLIST_CONTENT_TYPES:
                    raise VoiceUrlRejectedError(
                        f"host {target.host} serves a playlist "
                        "(HLS/DASH are not supported)"
                    )
                length = self._content_length(headers, target)
                self.status = status
                self.opened.set()
                await self._read_body(reader, headers, length, sink)
                return
            finally:
                self._close_writer()
        raise VoicePlaybackError("redirect chain did not terminate")

    async def _connect(
        self, target: ValidatedTarget
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        last: BaseException | None = None
        for address in target.addresses:
            try:
                return await self._connector(
                    address,
                    target.port,
                    tls=target.scheme == "https",
                    server_hostname=target.host,
                    timeout=self.policy.connect_timeout,
                )
            except Exception as e:
                last = e
        raise VoicePlaybackError(
            f"could not connect to host {target.host}: {last!r}"
        ) from last

    async def _round_trip(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        target: ValidatedTarget,
        url: str,
    ) -> tuple[int, dict[str, str]]:
        parsed = urlparse(url)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        host = target.host
        host_header = f"[{host}]" if ":" in host else host
        default_port = 443 if target.scheme == "https" else 80
        if target.port != default_port:
            host_header += f":{target.port}"
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            "Connection: close\r\n"
            "Accept-Encoding: identity\r\n"
            "User-Agent: rootbot-voice\r\n"
            "\r\n"
        ).encode()
        writer.write(request)
        await writer.drain()
        return await self._read_head(reader, target)

    async def _readline(self, reader: asyncio.StreamReader, host: str) -> bytes:
        try:
            async with _timeout(self.policy.idle_timeout):
                return await reader.readline()
        except TimeoutError as e:
            raise VoicePlaybackError(
                f"host {host} did not send data within "
                f"{self.policy.idle_timeout}s (idle timeout)"
            ) from e
        except ValueError as e:
            raise VoicePlaybackError(
                f"host {host} sent a line over the parser limit"
            ) from e

    async def _read(self, reader: asyncio.StreamReader, size: int, host: str) -> bytes:
        try:
            async with _timeout(self.policy.idle_timeout):
                return await reader.read(size)
        except TimeoutError as e:
            raise VoicePlaybackError(
                f"host {host} did not send data within "
                f"{self.policy.idle_timeout}s (idle timeout)"
            ) from e

    async def _readexactly(
        self, reader: asyncio.StreamReader, size: int, host: str
    ) -> bytes:
        try:
            async with _timeout(self.policy.idle_timeout):
                return await reader.readexactly(size)
        except TimeoutError as e:
            raise VoicePlaybackError(
                f"host {host} did not send data within "
                f"{self.policy.idle_timeout}s (idle timeout)"
            ) from e
        except asyncio.IncompleteReadError as e:
            raise VoicePlaybackError(
                f"host {host} closed the connection mid-body"
            ) from e

    async def _read_head(
        self, reader: asyncio.StreamReader, target: ValidatedTarget
    ) -> tuple[int, dict[str, str]]:
        host = target.host
        status_line = await self._readline(reader, host)
        if not status_line:
            raise VoicePlaybackError(
                f"host {host} closed the connection without a response"
            )
        if len(status_line) > MAX_HEADER_LINE_BYTES:
            raise VoicePlaybackError(f"host {host} sent an over-long status line")
        total = len(status_line)
        parts = status_line.strip().split(b" ", 2)
        if len(parts) < 2 or not parts[0].startswith(b"HTTP/1."):
            raise VoicePlaybackError(f"host {host} sent a malformed status line")
        try:
            status = int(parts[1])
        except ValueError as e:
            raise VoicePlaybackError(f"host {host} sent a malformed status line") from e
        headers: dict[str, str] = {}
        count = 0
        while True:
            line = await self._readline(reader, host)
            if line in (b"\r\n", b"\n"):
                break
            if not line:
                raise VoicePlaybackError(
                    f"host {host} closed the connection mid-headers"
                )
            if len(line) > MAX_HEADER_LINE_BYTES:
                raise VoicePlaybackError(
                    f"host {host} sent a header line over {MAX_HEADER_LINE_BYTES} bytes"
                )
            total += len(line)
            if total > MAX_HEADER_BLOCK_BYTES:
                raise VoicePlaybackError(
                    f"host {host} sent a header block over "
                    f"{MAX_HEADER_BLOCK_BYTES} bytes"
                )
            count += 1
            if count > MAX_HEADERS:
                raise VoicePlaybackError(f"host {host} sent over {MAX_HEADERS} headers")
            name, sep, value = line.partition(b":")
            if not sep:
                raise VoicePlaybackError(f"host {host} sent a malformed header")
            key = name.strip().lower().decode("latin-1")
            val = value.strip().decode("latin-1")
            if key == "content-length" and key in headers and headers[key] != val:
                raise VoicePlaybackError(
                    f"host {host} sent conflicting Content-Length headers"
                )
            headers[key] = val
        return status, headers

    def _content_length(
        self, headers: dict[str, str], target: ValidatedTarget
    ) -> int | None:
        raw = headers.get("content-length")
        if raw is None:
            return None
        try:
            length = int(raw)
        except ValueError as e:
            raise VoicePlaybackError(
                f"host {target.host} sent an invalid Content-Length {raw!r}"
            ) from e
        if length < 0:
            raise VoicePlaybackError(
                f"host {target.host} sent a negative Content-Length"
            )
        if self.policy.max_bytes is not None and length > self.policy.max_bytes:
            raise VoicePlaybackError(
                f"host {target.host} declares a body of {length} bytes, "
                f"over the {self.policy.max_bytes}-byte cap"
            )
        return length

    async def _emit(self, sink: Sink, data: bytes) -> None:
        if not data:
            return
        self.bytes_read += len(data)
        if (
            self.policy.max_bytes is not None
            and self.bytes_read > self.policy.max_bytes
        ):
            raise VoicePlaybackError(
                f"voice stream exceeded the {self.policy.max_bytes}-byte cap"
            )
        await sink(data)

    async def _read_body(
        self,
        reader: asyncio.StreamReader,
        headers: dict[str, str],
        length: int | None,
        sink: Sink,
    ) -> None:
        host = urlparse(self.final_url).hostname or "?"
        transfer = headers.get("transfer-encoding", "").strip().lower()
        if transfer and transfer != "identity":
            if "chunked" not in transfer:
                raise VoicePlaybackError(
                    f"host {host} used Transfer-Encoding {transfer!r}; "
                    "only chunked is supported"
                )
            await self._read_chunked(reader, sink, host)
        elif length is not None:
            remaining = length
            while remaining > 0:
                chunk = await self._read(reader, min(_CHUNK, remaining), host)
                if not chunk:
                    raise VoicePlaybackError(
                        f"host {host} sent a truncated body "
                        f"({length - remaining} of {length} bytes)"
                    )
                remaining -= len(chunk)
                await self._emit(sink, chunk)
        else:
            while True:
                chunk = await self._read(reader, _CHUNK, host)
                if not chunk:
                    return
                await self._emit(sink, chunk)

    async def _read_chunked(
        self, reader: asyncio.StreamReader, sink: Sink, host: str
    ) -> None:
        while True:
            line = await self._readline(reader, host)
            if not line:
                raise VoicePlaybackError(f"host {host} closed the connection mid-chunk")
            size_token = line.strip().split(b";")[0]
            try:
                size = int(size_token, 16)
            except ValueError as e:
                raise VoicePlaybackError(
                    f"host {host} sent a malformed chunk size"
                ) from e
            if size == 0:
                trailers = 0
                while True:
                    trailer = await self._readline(reader, host)
                    if trailer in (b"\r\n", b"\n"):
                        return
                    if not trailer:
                        raise VoicePlaybackError(
                            f"host {host} closed the connection mid-trailers"
                        )
                    trailers += 1
                    if trailers > MAX_HEADERS:
                        raise VoicePlaybackError(
                            f"host {host} sent over {MAX_HEADERS} trailer headers"
                        )
            remaining = size
            while remaining > 0:
                chunk = await self._read(reader, min(_CHUNK, remaining), host)
                if not chunk:
                    raise VoicePlaybackError(f"host {host} sent a truncated chunk")
                remaining -= len(chunk)
                await self._emit(sink, chunk)
            ending = await self._readexactly(reader, 2, host)
            if ending != b"\r\n":
                raise VoicePlaybackError(f"host {host} sent a malformed chunk ending")


def _write_some(fd: int, data: memoryview) -> int:
    return os.write(fd, data)


class FetchPipe:
    """One :class:`UrlFetch` pumping into an OS pipe (Std section 4).

    ``start`` creates the pipe and the pump task and returns the
    read end as a binary file object: the caller hands it to
    ffmpeg as stdin and closes its own copy once the process is
    spawned (the child holds a duplicate). ``aclose`` is the one
    teardown: it cancels the pump (which closes the fetch socket
    and the pipe's write end, so ffmpeg sees EOF) and waits for
    it. Safe to call more than once, and safe after the pump
    already finished on its own.
    """

    def __init__(self, fetch: UrlFetch) -> None:
        self.fetch = fetch
        self.task: asyncio.Task[None] | None = None
        self._write_fd: int | None = None

    def start(self) -> Any:
        read_fd, write_fd = os.pipe()
        self._write_fd = write_fd
        self.task = asyncio.ensure_future(self._pump())
        self.task.add_done_callback(lambda _task: self.fetch.opened.set())
        return os.fdopen(read_fd, "rb")

    async def _pump(self) -> None:
        loop = asyncio.get_running_loop()
        write_fd = self._write_fd
        if write_fd is None:  # start() always sets it before the task runs
            return

        async def sink(data: bytes) -> None:
            view = memoryview(data)
            while view:
                try:
                    written = await loop.run_in_executor(
                        None, _write_some, write_fd, view
                    )
                except OSError as e:
                    raise _ConsumerGoneError from e
                view = view[written:]

        try:
            await self.fetch.run(sink)
        finally:
            self._close_write()

    def _close_write(self) -> None:
        if self._write_fd is not None:
            with contextlib.suppress(OSError):
                os.close(self._write_fd)
            self._write_fd = None

    async def aclose(self) -> None:
        if self.task is not None and not self.task.done():
            self.task.cancel()
            try:
                await self.task
            except BaseException as e:
                if not _is_cancellation(e):
                    raise
        self._close_write()
