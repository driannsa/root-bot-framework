"""Restructure parity: the historical flat module paths keep
importing with exactly the surface of their new homes.

The implementation moved under rootbot.core/ and rootbot.voice/;
rootbot.bot, rootbot.client, rootbot.cache, rootbot.models and
rootbot.voiceio remain as re-export shims, and the rootbot.voice
package re-exports its former module surface. The shims are
scheduled for removal at the next minor bump; this test is what
keeps them honest until then. Modules that moved without a shim
(rootbot.wire, rootbot.chat, rootbot.urlfetch) must stay gone at
their old paths.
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

REPO_ROOT = Path(__file__).resolve().parent.parent

SHIMMED = [
    ("rootbot.bot", "rootbot.core.bot"),
    ("rootbot.cache", "rootbot.core.cache"),
    ("rootbot.client", "rootbot.core.client"),
    ("rootbot.models", "rootbot.core.models"),
    ("rootbot.voiceio", "rootbot.voice.session"),
]

# Classes whose rendered signatures appear in the public API
# snapshot: the snapshot renders annotations module-qualified, so
# these must keep their historical __module__ until the shims go.
HISTORICAL_MODULES = [
    ("rootbot.core.bot", "Bot", "rootbot.bot"),
    ("rootbot.core.client", "RootApi", "rootbot.client"),
    ("rootbot.core.client", "RetryPolicy", "rootbot.client"),
    ("rootbot.core.models", "Channel", "rootbot.models"),
    ("rootbot.core.models", "Community", "rootbot.models"),
    ("rootbot.core.models", "Message", "rootbot.models"),
    ("rootbot.core.models", "Track", "rootbot.models"),
    ("rootbot.core.models", "VoiceMember", "rootbot.models"),
    ("rootbot.voice.session", "OwnedProcess", "rootbot.voiceio"),
    ("rootbot.voice.session", "VoicePlayer", "rootbot.voiceio"),
    ("rootbot.voice.player", "Player", "rootbot.voice"),
]


@pytest.mark.parametrize(("old_path", "new_path"), SHIMMED)
def test_shim_surface_matches_new_home(old_path, new_path):
    old = importlib.import_module(old_path)
    new = importlib.import_module(new_path)
    assert list(old.__all__) == list(new.__all__)
    for name in new.__all__:
        assert getattr(old, name) is getattr(new, name), name


def test_voice_package_surface_matches_player():
    package = importlib.import_module("rootbot.voice")
    player = importlib.import_module("rootbot.voice.player")
    assert list(package.__all__) == list(player.__all__)
    for name in player.__all__:
        assert getattr(package, name) is getattr(player, name), name


def test_voice_package_also_reexports_session_names():
    package = importlib.import_module("rootbot.voice")
    session = importlib.import_module("rootbot.voice.session")
    for name in session.__all__:
        assert getattr(package, name) is getattr(session, name), name


@pytest.mark.parametrize(("module_path", "name", "historical"), HISTORICAL_MODULES)
def test_public_classes_keep_historical_module(module_path, name, historical):
    module = importlib.import_module(module_path)
    assert getattr(module, name).__module__ == historical


@pytest.mark.parametrize(
    "old_path", ["rootbot.wire", "rootbot.chat", "rootbot.urlfetch"]
)
def test_unshimmed_old_paths_are_gone(old_path):
    assert importlib.util.find_spec(old_path) is None


def test_voice_package_import_does_not_require_livekit():
    # In the flat layout, rootbot.urlfetch and rootbot.voiceio
    # imported without the voice extra's livekit dependency; the
    # package re-exports are lazy so that property survives, even
    # though the player submodule itself needs livekit. The blocker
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
        import rootbot.plugins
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
