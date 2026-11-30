"""Restructure v2 parity: the canonical module paths are the
only paths, and they carry the full public surface.

Restructure v1 grouped the implementation under rootbot.core/
and rootbot.voice/ behind compatibility shims at the historical
flat paths (rootbot.bot, rootbot.client, ...). V2 removes the
shims: the canonical paths are the public paths, public classes
report their canonical __module__, and the old flat paths (plus
rootbot.music, now the music example's own module) are gone.
This file replaces tests/test_restructure_shims.py, whose
subject no longer exists.
"""

import importlib
import importlib.util
import subprocess
import sys
import textwrap
import types
from pathlib import Path

import pytest

sys.modules.setdefault("livekit", types.ModuleType("livekit"))
sys.modules.setdefault("livekit.rtc", types.ModuleType("livekit.rtc"))

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

# The canonical homes of the five surfaces the v1 shims carried.
CANONICAL = [
    "rootbot.core.bot",
    "rootbot.core.cache",
    "rootbot.adapters.root.client",
    "rootbot.core.models",
    "rootbot.voice.session",
]

# Classes whose rendered signatures appear in the public API
# snapshot: the snapshot renders annotations module-qualified, so
# these must report their canonical __module__ now that the
# pinning blocks are gone.
CANONICAL_MODULES = [
    ("rootbot.core.bot", "Bot", "rootbot.core.bot"),
    ("rootbot.adapters.root.client", "RootApi", "rootbot.adapters.root.client"),
    ("rootbot.adapters.root.client", "RetryPolicy", "rootbot.adapters.root.client"),
    ("rootbot.core.models", "Channel", "rootbot.core.models"),
    ("rootbot.core.models", "Community", "rootbot.core.models"),
    ("rootbot.core.models", "Message", "rootbot.core.models"),
    ("rootbot.core.models", "Track", "rootbot.core.models"),
    ("rootbot.core.models", "VoiceMember", "rootbot.core.models"),
    ("rootbot.voice.session", "OwnedProcess", "rootbot.voice.session"),
    ("rootbot.voice.session", "VoicePlayer", "rootbot.voice.session"),
    ("rootbot.voice.player", "Player", "rootbot.voice.player"),
]

# Old paths that must stay gone (checked inside the parametrized
# test below, beyond its three headline cases): the v1 shims, the
# pre-v1 flat paths, and the grouped paths v2 superseded.
ALSO_GONE = [
    "rootbot.cache",
    "rootbot.models",
    "rootbot.settings",
    "rootbot.plugins",
    "rootbot.converters",
    "rootbot.middleware",
    "rootbot.text",
    "rootbot.core.client",
    "rootbot.core.chat",
    "rootbot.core.wire",
]


@pytest.mark.parametrize("module_path", CANONICAL)
def test_canonical_module_surface(module_path):
    import rootbot

    module = importlib.import_module(module_path)
    assert module.__all__, module_path
    for name in module.__all__:
        assert hasattr(module, name), f"{module_path}.{name}"
        if name in rootbot.__all__:
            assert getattr(rootbot, name) is getattr(module, name), name


def test_voice_player_surface():
    player = importlib.import_module("rootbot.voice.player")
    assert list(player.__all__) == ["Player", "pipe_to_pcm_args", "scale_pcm"]


def test_voice_package_reexports_nothing():
    package = importlib.import_module("rootbot.voice")
    assert not getattr(package, "__all__", [])
    assert not hasattr(package, "Player")
    assert not hasattr(package, "VoiceSession")


@pytest.mark.parametrize(("module_path", "name", "canonical"), CANONICAL_MODULES)
def test_public_classes_have_canonical_module(module_path, name, canonical):
    module = importlib.import_module(module_path)
    assert getattr(module, name).__module__ == canonical


@pytest.mark.parametrize(
    "old_path", ["rootbot.bot", "rootbot.voiceio", "rootbot.music"]
)
def test_old_paths_are_gone(old_path):
    assert importlib.util.find_spec(old_path) is None
    for extra in ALSO_GONE:
        assert importlib.util.find_spec(extra) is None, extra


def test_voice_package_import_does_not_require_livekit():
    # The voice package and the fetch/session submodules must
    # import without the voice extra's livekit dependency; only
    # touching the player submodule pulls it in. The blocker
    # keeps the test honest in environments where livekit is
    # installed.
    code = textwrap.dedent(
        """
        import importlib.abc
        import sys


        class _Blocker(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname == "livekit" or fullname.startswith("livekit."):
                    raise ImportError("livekit blocked by the test")
                return None


        sys.meta_path.insert(0, _Blocker())
        import rootbot
        import rootbot.core.plugins
        import rootbot.voice
        import rootbot.voice.fetch
        import rootbot.voice.session

        print("ok")
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ok" in result.stdout
