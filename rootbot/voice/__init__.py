"""Voice support: LiveKit session handling and local playback.

The historical flat module ``rootbot.voice`` held the player; it now
lives at :mod:`rootbot.voice.player`, and this package re-exports its
public surface so ``rootbot.voice`` keeps importing exactly as
before. The re-export doubles as the compatibility shim for the old
path and is scheduled for removal at the next minor bump; new code
should import from ``rootbot.voice.player`` or
``rootbot.voice.session``.

The session layer (formerly ``rootbot.voiceio``) is re-exported here
as well for convenience; its canonical public path remains
``rootbot.voiceio`` until the same minor bump, so those names are
deliberately not added to ``__all__``.

The re-exports are lazy (PEP 562): importing this package, or the
``fetch`` and ``session`` submodules, must not require the voice
extra's livekit dependency, mirroring the flat layout where
``rootbot.urlfetch`` and ``rootbot.voiceio`` imported without it.
Only touching the player names pulls in the player.
"""

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from rootbot.voice.player import Player, pipe_to_pcm_args, scale_pcm
    from rootbot.voice.session import AudioSource as AudioSource
    from rootbot.voice.session import ChunkedStreamSource as ChunkedStreamSource
    from rootbot.voice.session import FinishReason as FinishReason
    from rootbot.voice.session import OwnedProcess as OwnedProcess
    from rootbot.voice.session import PlaybackState as PlaybackState
    from rootbot.voice.session import TrackProvider as TrackProvider
    from rootbot.voice.session import VoiceEvent as VoiceEvent
    from rootbot.voice.session import VoicePlayer as VoicePlayer
    from rootbot.voice.session import VoiceSession as VoiceSession
    from rootbot.voice.session import live_processes as live_processes
    from rootbot.voice.session import require_ffmpeg as require_ffmpeg
    from rootbot.voice.session import spawn_process as spawn_process

__all__ = ["Player", "pipe_to_pcm_args", "scale_pcm"]

_PLAYER_NAMES = frozenset(__all__)
_SESSION_NAMES = frozenset(
    {
        "AudioSource",
        "ChunkedStreamSource",
        "FinishReason",
        "OwnedProcess",
        "PlaybackState",
        "TrackProvider",
        "VoiceEvent",
        "VoicePlayer",
        "VoiceSession",
        "live_processes",
        "require_ffmpeg",
        "spawn_process",
    }
)


def __getattr__(name: str) -> Any:
    if name in _PLAYER_NAMES:
        return getattr(importlib.import_module("rootbot.voice.player"), name)
    if name in _SESSION_NAMES:
        return getattr(importlib.import_module("rootbot.voice.session"), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__, *_SESSION_NAMES})
