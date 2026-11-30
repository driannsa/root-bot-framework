"""Pre-release 1 leftovers: the music plugin's direct-URL gate
and the BotConfig fetch-policy validation (Std section 4).

The facade/fetch behaviour itself lives in test_urlfetch.py and
test_phase6_voice.py. Here: a user-typed URL reaches a resolver
only when it is on a provider host or the operator enabled
allow_direct_urls, and the refusal happens before any resolver
call.
"""

import asyncio
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(
    0, os.path.join(os.path.dirname(__file__), "..", "..", "examples", "musicbot")
)
sys.modules.setdefault("livekit", types.ModuleType("livekit"))
sys.modules.setdefault("livekit.rtc", types.ModuleType("livekit.rtc"))

import musicbot

from rootbot.config import BotConfig
from rootbot.errors import ConfigError


@pytest.mark.parametrize(
    "url",
    [
        "https://youtube.com/watch?v=abc",
        "https://www.youtube.com/watch?v=abc",
        "https://music.youtube.com/watch?v=abc",
        "https://m.youtube.com/watch?v=abc",
        "https://youtu.be/abc",
        "http://YOUTU.BE/abc",
    ],
)
def test_provider_urls(url):
    assert musicbot.is_provider_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/song.mp3",
        "https://notyoutube.com/watch?v=abc",
        "https://evil-youtube.com/watch?v=abc",
        "https://youtube.com.evil.example/watch?v=abc",
        "https://youtu.be.evil.example/abc",
        "https://sub.youtu.be.evil.example/abc",
        # Userinfo trick: the hostname is evil.example, not
        # youtube.com, whatever the userinfo pretends.
        "https://youtube.com@evil.example/watch?v=abc",
    ],
)
def test_non_provider_urls(url):
    assert not musicbot.is_provider_url(url)


class _Ctx:
    def __init__(self):
        self.sent = []

    async def send(self, container_id, text):
        self.sent.append((container_id, text))
        return "m1"


def _plugin(cfg):
    plugin = musicbot.MusicPlugin(cfg)
    plugin._ctx = _Ctx()
    return plugin


_MSG = {"user_id": "u1", "container_id": "chan", "community_id": "comm"}


def _run_play(monkeypatch, cfg, arg):
    plugin = _plugin(cfg)
    seen = []

    def fake_resolve(query):
        seen.append(query)
        return "track", []

    monkeypatch.setattr(musicbot, "lavalink_resolve", fake_resolve)
    asyncio.run(plugin.cmd_play(_MSG, arg))
    return plugin, seen


def test_direct_url_refused_before_resolver(monkeypatch):
    plugin, seen = _run_play(monkeypatch, {}, "https://example.com/song.mp3")
    assert seen == []  # the resolver never saw it
    assert plugin._ctx.sent == [("chan", musicbot.DIRECT_URL_REPLY)]


def test_userinfo_lookalike_refused_before_resolver(monkeypatch):
    # https://youtube.com@evil.example/... is an evil.example
    # URL wearing a youtube.com costume (the costume is the
    # userinfo). The allowlist reads the real hostname, so the
    # play is refused as a direct URL before any resolver runs.
    plugin, seen = _run_play(
        monkeypatch, {}, "https://youtube.com@evil.example/watch?v=abc"
    )
    assert seen == []
    assert plugin._ctx.sent == [("chan", musicbot.DIRECT_URL_REPLY)]


def test_direct_url_allowed_when_operator_enables(monkeypatch):
    plugin, seen = _run_play(
        monkeypatch,
        {"allow_direct_urls": True},
        "https://example.com/song.mp3",
    )
    assert seen == ["https://example.com/song.mp3"]


def test_provider_url_reaches_resolver_by_default(monkeypatch):
    plugin, seen = _run_play(monkeypatch, {}, "https://www.youtube.com/watch?v=abc123")
    assert seen == ["https://www.youtube.com/watch?v=abc123"]


def test_config_fetch_knobs_validate():
    BotConfig().validate()
    with pytest.raises(ConfigError, match="allow_private_hosts"):
        BotConfig(allow_private_hosts="example.com").validate()
    with pytest.raises(ConfigError, match="voice_url_ports"):
        BotConfig(voice_url_ports=[]).validate()
    with pytest.raises(ConfigError, match="voice_url_ports"):
        BotConfig(voice_url_ports=[70000]).validate()
    with pytest.raises(ConfigError, match="voice_url_max_bytes"):
        BotConfig(voice_url_max_bytes=0).validate()
    with pytest.raises(ConfigError, match="voice_url_connect_timeout"):
        BotConfig(voice_url_connect_timeout=0).validate()
    with pytest.raises(ConfigError, match="voice_url_idle_timeout"):
        BotConfig(voice_url_idle_timeout=-1).validate()
    with pytest.raises(ConfigError, match="voice_url_dns_timeout"):
        BotConfig(voice_url_dns_timeout=0).validate()
    custom = BotConfig(
        allow_private_hosts=["nas.lan"],
        voice_url_ports=[80, 443, 8443],
        voice_url_max_bytes=1024,
    )
    custom.validate()
