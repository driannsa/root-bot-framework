"""Phase 7 held slice: require_ffmpeg raises RB-E005.

The error is the error table's SetupError AND the ConfigError
this call has always raised (dual inheritance), so existing
callers catching ConfigError keep working while operators get
the stable ID.
"""

import shutil

import pytest

from rootbot.diagnostics import SetupError
from rootbot.errors import ConfigError
from rootbot.voice.session import require_ffmpeg


def test_missing_ffmpeg_is_rb_e005_setup_error(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(ConfigError) as excinfo:
        require_ffmpeg()
    assert isinstance(excinfo.value, SetupError)
    assert "RB-E005" in str(excinfo.value)
