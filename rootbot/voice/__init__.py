"""Voice support: LiveKit session handling and local playback.

The historical flat module ``rootbot.voice`` held the player; it now
lives at :mod:`rootbot.voice.player`, and this package re-exports its
public surface so ``rootbot.voice`` keeps importing exactly as
before. The re-export doubles as the compatibility shim for the old
path and is scheduled for removal at the next minor bump; new code
should import from ``rootbot.voice.player`` or
``rootbot.voice.session``.
"""

from rootbot.voice.player import Player, pipe_to_pcm_args, scale_pcm

__all__ = ["Player", "pipe_to_pcm_args", "scale_pcm"]
