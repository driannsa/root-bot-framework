import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from rootbot.core.models import Track
from rootbot.diagnostics import SetupError, entry_for_id
from rootbot.errors import APIError, NetworkError, ProtocolError, RateLimitError
from rootbot.voice.session import OwnedProcess, spawn_process

__all__ = ["Lavalink", "clean_query", "info_track", "youtube_id"]


class _LavalinkUnreachableError(SetupError, NetworkError):
    """RB-E007: Lavalink unreachable.

    Dual inheritance, on the WaitTimeoutError precedent: the
    error table's SetupError, and the NetworkError this client
    has always raised for a dead Lavalink, so existing callers
    catching NetworkError keep working.
    """

    def __init__(self, detail: str) -> None:
        SetupError.__init__(self, entry_for_id("RB-E007"), detail)
        self.status = None
        self.service = "lavalink"
        self.method = "loadtracks"


URL_RE = re.compile(r"https?://[^\s\]\)>\"']+")
MD_LINK_RE = re.compile(r"^\[([^\]]*)\]\([^)]*\)\s*$")


def clean_query(text: str | None) -> str | None:
    if not text:
        return text
    text = text.strip()
    match = URL_RE.search(text)
    if match:
        return match.group(0)
    md = MD_LINK_RE.match(text)
    if md:
        return md.group(1).strip()
    return text


def youtube_id(url: str) -> str | None:
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower()
    if "youtu.be" in host:
        return parsed.path.lstrip("/") or None
    if "youtube.com" in host:
        values = urllib.parse.parse_qs(parsed.query).get("v")
        if values:
            return values[0]
        match = re.search(r"/(?:shorts|embed|live)/([\w-]{6,})", parsed.path)
        if match:
            return match.group(1)
    return None


def info_track(track: dict[str, Any] | None) -> Track | None:
    info = (track or {}).get("info") or {}
    if not info.get("uri"):
        return None
    return Track(
        title=info.get("title") or info["uri"],
        url=info["uri"],
        duration=info.get("length"),
        author=info.get("author"),
    )


class Lavalink:
    def __init__(
        self,
        base_url: str = "http://127.0.0.1:2333",
        password: str | None = None,
        password_file: str | None = None,
        timeout: float = 30.0,
    ):
        self.base_url = base_url.rstrip("/")
        self._password = password
        self.password_file = password_file
        self.timeout = timeout

    @classmethod
    def from_env(cls) -> "Lavalink":
        client = cls(
            base_url=os.environ.get("LAVALINK_BASE", "http://127.0.0.1:2333"),
            password_file=os.environ.get("LAVALINK_PASSWORD_FILE") or None,
        )
        # Fail fast: from_env validates eagerly, so a consumer
        # that builds its client this way (the music example
        # does, at startup in main(), never at import) must not
        # proceed with no password from any source. There is no
        # default password file, so an unconfigured environment
        # is a setup error (RB-E014), not a silent empty password.
        client.password()
        return client

    def _resolve_with_detail(self) -> tuple[str | None, str]:
        """Resolve the password, reporting what was tried.

        Returns (password, detail): the resolved password (None
        when no source yields one) and, for the RB-E014 error,
        a per-source account of the attempt. The detail names
        the sources and their outcomes only (not given, unset,
        missing, empty, unreadable with the OS error class);
        the password value itself never appears in it.
        """
        if self._password:
            return self._password, ""
        tried = ["explicit password argument: not given"]
        env = os.environ.get("LAVALINK_PASSWORD", "").strip()
        if env:
            return env, ""
        tried.append("LAVALINK_PASSWORD: unset")
        if self.password_file:
            try:
                with open(self.password_file) as f:
                    value = f.read().strip()
            except FileNotFoundError:
                tried.append(f"password file {self.password_file}: missing")
            except OSError as e:
                tried.append(
                    f"password file {self.password_file}: "
                    f"unreadable ({type(e).__name__})"
                )
            else:
                if value:
                    return value, ""
                tried.append(f"password file {self.password_file}: empty")
        else:
            tried.append("password file: not configured")
        return None, "; ".join(tried)

    def _resolve_password(self) -> str | None:
        """The configured password, or None when none is configured.

        Resolution order: the explicit constructor value, then
        the LAVALINK_PASSWORD environment variable, then the
        explicitly configured password file. The password value
        itself is never logged or put in an error message.
        """
        resolved, _detail = self._resolve_with_detail()
        return resolved

    def password(self) -> str:
        """The configured password.

        Raises SetupError (RB-E014) when no password is
        configured from any source; the error's detail names
        each source tried and why it failed, never the password
        value. Never returns an empty string for an
        unconfigured client.
        """
        resolved, detail = self._resolve_with_detail()
        if resolved is None:
            raise SetupError(entry_for_id("RB-E014"), detail)
        return resolved

    def available(self) -> bool:
        return self._resolve_password() is not None

    def fetch(self, identifier: str) -> dict[str, Any]:
        url = (
            self.base_url
            + "/v4/loadtracks?identifier="
            + urllib.parse.quote(identifier, safe="")
        )
        req = urllib.request.Request(url, headers={"Authorization": self.password()})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                data = json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                raise RateLimitError(
                    "Lavalink rate limit (HTTP 429)",
                    status=429,
                    service="lavalink",
                    method="loadtracks",
                ) from e
            if e.code in (401, 403):
                # Lavalink refusing the password is a setup
                # failure (RB-E008), not a generic API error.
                raise SetupError(
                    entry_for_id("RB-E008"),
                    f"Lavalink answered HTTP {e.code} for the configured password",
                ) from e
            raise APIError(
                f"Lavalink request failed (HTTP {e.code})",
                status=e.code,
                service="lavalink",
                method="loadtracks",
            ) from e
        except urllib.error.URLError as e:
            # An unreachable Lavalink is a setup failure
            # (RB-E007): the operator's fix is to start Lavalink
            # or correct the address, not to retry the track.
            raise _LavalinkUnreachableError(
                f"Lavalink unreachable at {self.base_url}: {e.reason}"
            ) from e
        except ValueError as e:
            raise ProtocolError(f"Lavalink returned an unreadable response: {e}") from e
        return data if isinstance(data, dict) else {}

    def resolve(self, query: str) -> tuple[str | None, list[Track]]:
        query = clean_query(query) or ""
        if youtube_id(query) or query.startswith("http"):
            identifier = query
        else:
            identifier = "ytsearch:" + query
        data = self.fetch(identifier)
        load_type = data.get("loadType")
        payload = data.get("data") or {}
        if load_type == "track":
            track = info_track(payload)
            return "track", [track] if track else []
        if load_type == "search":
            tracks = [t for t in (info_track(x) for x in payload) if t]
            return "search", tracks
        if load_type == "playlist":
            tracks = [
                t for t in (info_track(x) for x in payload.get("tracks") or []) if t
            ]
            return "playlist", tracks
        return None, []

    def search(self, query: str, limit: int = 5) -> list[Track]:
        _kind, tracks = self.resolve(query)
        return tracks[:limit]

    def load(self, query: str) -> Track | None:
        _kind, tracks = self.resolve(query)
        return tracks[0] if tracks else None

    def open_stream(self, video_id: str) -> OwnedProcess:
        return spawn_process(
            [
                "curl",
                "-s",
                "-H",
                "Authorization: " + self.password(),
                self.base_url + "/youtube/stream/" + video_id,
            ],
            name="curl",
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
