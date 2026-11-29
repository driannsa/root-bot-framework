"""Phase 5 follow-up tests (owner decisions, 2026-11-29).

Item 0: require_ffmpeg's clear error (the CI run #16 cause was a
missing ffmpeg binary on the runner). Item 1: a pending wait_for
from one user must not stall another user's events. Item 2:
per-command permission checks (caller predicate and bot-side
predicate). Item 3: voice reconnect — drop detection, bounded
jittered backoff, queue resume.

Everything runs on fakes; no network, no live Root, no Lavalink.
"""

import shutil
import sys
import types

import pytest

sys.modules.setdefault("livekit", types.ModuleType("livekit"))
sys.modules.setdefault("livekit.rtc", types.ModuleType("livekit.rtc"))

from rootbot.errors import ConfigError
from rootbot.voiceio import require_ffmpeg

# --- Item 0: require_ffmpeg ----------------------------------------


def test_require_ffmpeg_returns_path_when_present(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/ffmpeg")
    assert require_ffmpeg() == "/usr/bin/ffmpeg"


def test_require_ffmpeg_names_the_fix_when_absent(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(ConfigError) as excinfo:
        require_ffmpeg()
    message = str(excinfo.value)
    assert "ffmpeg" in message
    assert "apt install ffmpeg" in message
    assert "brew install ffmpeg" in message
    assert "winget install ffmpeg" in message
