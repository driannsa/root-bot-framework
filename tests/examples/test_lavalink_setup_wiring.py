"""Phase 7 held slice: Lavalink failures are setup errors.

RB-E007 (Lavalink unreachable) and RB-E008 (Lavalink refused
the password, HTTP 401/403) are raised by the music example's
Lavalink.fetch as the error table's SetupError. Other HTTP
failures keep their APIError type.
"""

import io
import urllib.error

import pytest

from examples.musicbot.music import Lavalink
from rootbot.diagnostics import SetupError
from rootbot.errors import APIError, NetworkError


def _client(monkeypatch, error):
    def fake_urlopen(req, timeout=None):
        raise error

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    return Lavalink(password="test-password")


def test_lavalink_unreachable_is_rb_e007(monkeypatch):
    client = _client(monkeypatch, urllib.error.URLError("connection refused"))
    with pytest.raises(SetupError) as excinfo:
        client.fetch("ytsearch:never")
    assert "RB-E007" in str(excinfo.value)
    # The type this call has always raised is kept (dual inheritance).
    assert isinstance(excinfo.value, NetworkError)


def test_lavalink_wrong_password_is_rb_e008(monkeypatch):
    error = urllib.error.HTTPError(
        "http://127.0.0.1:2333", 401, "Unauthorized", {}, io.BytesIO()
    )
    client = _client(monkeypatch, error)
    with pytest.raises(SetupError) as excinfo:
        client.fetch("ytsearch:never")
    assert "RB-E008" in str(excinfo.value)


def test_lavalink_other_http_error_stays_api_error(monkeypatch):
    error = urllib.error.HTTPError(
        "http://127.0.0.1:2333", 500, "Server Error", {}, io.BytesIO()
    )
    client = _client(monkeypatch, error)
    with pytest.raises(APIError) as excinfo:
        client.fetch("ytsearch:never")
    assert not isinstance(excinfo.value, SetupError)
