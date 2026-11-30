"""SSRF follow-up package tests (Std section 4).

Three guarantees, each pinned where it lives:

- The music example's ServePlayer routes by URL kind: provider
  locators keep the Lavalink/yt-dlp routes, and a direct
  (non-provider) URL goes to the framework fetcher ONLY, with
  yt-dlp and Lavalink as spies that must never be called.
- The yt-dlp invocation is hardened (--no-playlist,
  --ignore-config) at its single construction site.
- There is exactly ONE ffmpeg argv construction site in the
  framework and the examples, so no second path can hand ffmpeg
  a network URL or drop the pipe whitelist.
"""

import asyncio
import os
import re
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(
    0, os.path.join(os.path.dirname(__file__), "..", "..", "examples", "musicbot")
)
sys.modules.setdefault("livekit", types.ModuleType("livekit"))
sys.modules.setdefault("livekit.rtc", types.ModuleType("livekit.rtc"))

import musicbot

import rootbot.voice.player as player_module
from rootbot.errors import VoiceUrlRejectedError
from rootbot.voice.fetch import FetchPolicy

REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")


def _bare_serve_player():
    # ServePlayer without __init__ (which would open a LiveKit
    # room): the routing methods under test touch no instance
    # state once the route endpoints are patched.
    return musicbot.ServePlayer.__new__(musicbot.ServePlayer)


def test_serve_player_provider_url_keeps_resolver_route(monkeypatch):
    player = _bare_serve_player()
    opened = []

    def fake_open_stream(p, url, seek=0):
        opened.append((url, seek))
        return "provider-proc"

    monkeypatch.setattr(musicbot, "open_stream", fake_open_stream)

    async def forbidden_fetcher(self, url, seek=0, policy=None):
        raise AssertionError("fetcher path taken for a provider locator")

    monkeypatch.setattr(musicbot._BasePlayer, "open_url_stream", forbidden_fetcher)
    proc, fetch = asyncio.run(
        player.open_url_stream("https://www.youtube.com/watch?v=abc123", seek=3)
    )
    assert proc == "provider-proc"
    assert fetch is None
    assert opened == [("https://www.youtube.com/watch?v=abc123", 3)]


def test_serve_player_direct_url_uses_fetcher_only(monkeypatch):
    player = _bare_serve_player()
    resolver_route = []
    ytdlp_calls = []
    lavalink_calls = []

    def forbidden_open_stream(p, url, seek=0):
        resolver_route.append(url)
        raise AssertionError("direct URL reached the resolver route")

    monkeypatch.setattr(musicbot, "open_stream", forbidden_open_stream)
    monkeypatch.setattr(
        musicbot.ServePlayer,
        "stream_ytdlp",
        lambda self, url, seek=0: ytdlp_calls.append(url),
    )
    monkeypatch.setattr(
        musicbot.Lavalink,
        "open_stream",
        lambda self, video_id: lavalink_calls.append(video_id),
    )
    seen = {}

    async def fake_fetcher(self, url, seek=0, policy=None):
        seen.update(url=url, seek=seek, policy=policy)
        return "fetch-proc", "fetch-pipe"

    monkeypatch.setattr(musicbot._BasePlayer, "open_url_stream", fake_fetcher)
    policy = FetchPolicy()
    proc, fetch = asyncio.run(
        player.open_url_stream("https://example.com/song.mp3", seek=2, policy=policy)
    )
    assert (proc, fetch) == ("fetch-proc", "fetch-pipe")
    assert seen == {
        "url": "https://example.com/song.mp3",
        "seek": 2,
        "policy": policy,
    }
    # Neither resolver route was touched.
    assert resolver_route == []
    assert ytdlp_calls == []
    assert lavalink_calls == []


def test_serve_player_private_direct_url_rejected_by_fetcher(monkeypatch):
    # The REAL framework fetcher path (only the ffmpeg spawn is
    # stubbed): a private-address direct URL is refused by the
    # fetcher's validation and surfaces as VoiceUrlRejectedError
    # on the fetch; nothing reaches a resolver and nothing plays.
    player = _bare_serve_player()
    opened = []
    monkeypatch.setattr(
        musicbot,
        "open_stream",
        lambda p, url, seek=0: opened.append(url),
    )
    monkeypatch.setattr(player_module, "require_ffmpeg", lambda: None)
    monkeypatch.setattr(
        musicbot._BasePlayer, "to_pcm", lambda self, src, seek=0: object()
    )

    async def scenario():
        proc, pipe = await player.open_url_stream(
            "http://127.0.0.1/evil.mp3", policy=FetchPolicy()
        )
        assert pipe.task is not None
        await asyncio.wait_for(pipe.task, 5)
        await pipe.aclose()
        return pipe

    pipe = asyncio.run(scenario())
    assert isinstance(pipe.fetch.error, VoiceUrlRejectedError)
    assert opened == []


def test_stream_ytdlp_invocation_is_hardened(monkeypatch):
    spawned = {}

    class _Proc:
        stdout = None

    def fake_spawn(args, name="", **kwargs):
        spawned[name] = args
        return _Proc()

    monkeypatch.setattr(player_module, "spawn_process", fake_spawn)
    monkeypatch.setattr(player_module, "require_ffmpeg", lambda: None)
    player = player_module.Player.__new__(player_module.Player)
    player.stream_ytdlp("https://www.youtube.com/watch?v=abc123")
    args = spawned["yt-dlp"]
    assert "--no-playlist" in args
    assert "--ignore-config" in args
    assert args[-1] == "https://www.youtube.com/watch?v=abc123"
    # The conversion still goes through the one whitelist builder.
    assert spawned["ffmpeg"][1:3] == ["-protocol_whitelist", "pipe"]


# The argv-construction pattern: a list literal whose first
# element is the ffmpeg binary name. Prose, comments, docstrings
# and shutil.which("ffmpeg") presence checks do not produce it;
# a spawnable command line does.
_FFMPEG_ARGV = re.compile(r'\[\s*"ffmpeg"')


def test_single_ffmpeg_construction_site():
    sites = []
    for root in ("src/rootbot", "examples"):
        for dirpath, _dirs, files in os.walk(os.path.join(REPO_ROOT, root)):
            for name in files:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(dirpath, name)
                with open(path, encoding="utf-8") as handle:
                    text = handle.read()
                for match in _FFMPEG_ARGV.finditer(text):
                    sites.append(
                        os.path.relpath(path, REPO_ROOT)
                        + ":"
                        + str(text.count("\n", 0, match.start()) + 1)
                    )
    assert sites == ["src/rootbot/voice/player.py:47"], (
        "ffmpeg argv must be constructed exactly once, in "
        "pipe_to_pcm_args; found: " + ", ".join(sites)
    )
