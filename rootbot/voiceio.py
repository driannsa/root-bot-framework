"""Compatibility shim: this module moved to :mod:`rootbot.voice.session`.

The historical path remains importable until the next minor bump and
re-exports the public surface of its new home unchanged. New code
should import from ``rootbot.voice.session``.
"""

from rootbot.voice.session import (
    AudioSource,
    ChunkedStreamSource,
    FinishReason,
    OwnedProcess,
    PlaybackState,
    TrackProvider,
    VoiceEvent,
    VoicePlayer,
    VoiceSession,
    live_processes,
    require_ffmpeg,
    spawn_process,
)

__all__ = [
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
]
