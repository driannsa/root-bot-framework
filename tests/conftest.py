"""Shared pytest fixtures and hooks.

The ``needs_ffmpeg`` marker (registered in pyproject.toml) flags the
few tests that spawn a real ``ffmpeg`` binary. When ffmpeg is not on
PATH they skip instead of failing — that absence is exactly what
broke CI run #16 on all three Python legs, where the runner image
had no ffmpeg and the failure was invisible without log access.
Every other voice/subprocess test uses fake processes and must pass
with ffmpeg absent.
"""

import os
import shutil

import pytest

# Several suites import the music example, which builds its
# Lavalink client from the environment at import time. Since
# the default password file was removed, that client refuses
# to be built with no password configured (SetupError
# RB-E014), so the suite provides a throwaway password.
# Tests that exercise the unconfigured path clear it with
# monkeypatch.
os.environ.setdefault("LAVALINK_PASSWORD", "test-only-lavalink-password")


def pytest_collection_modifyitems(items):
    if shutil.which("ffmpeg") is not None:
        return
    skip = pytest.mark.skip(reason="needs a real ffmpeg binary on PATH")
    for item in items:
        if "needs_ffmpeg" in item.keywords:
            item.add_marker(skip)
