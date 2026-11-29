__all__ = [
    "APIError",
    "AuthError",
    "ConfigError",
    "ConversionError",
    "NetworkError",
    "NotFoundError",
    "PluginConflictError",
    "PluginDependencyError",
    "PluginError",
    "PluginNotLoadedError",
    "PluginSetupError",
    "PluginTimeoutError",
    "PluginVersionError",
    "ProtocolError",
    "RateLimitError",
    "RootBotError",
    "TokenMissingError",
    "TooManyWaitersError",
    "VoiceBusyError",
    "VoiceJoinError",
    "VoicePlaybackError",
    "VoiceUrlRejectedError",
    "WaitTimeoutError",
]


class RootBotError(Exception):
    """Base for all framework errors.

    ``user_facing`` is the audience split (ADR-002): when True, the
    exception message is written for end users and may be shown in chat.
    When False (the default), the message is internal: log it, and show
    the user at most a generic or configured reply.
    """

    user_facing: bool = False


class AuthError(RootBotError):
    """The token was rejected (HTTP 401/403). Never retried."""


class APIError(RootBotError):
    def __init__(
        self,
        message: str,
        status: int | None = None,
        service: str | None = None,
        method: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.service = service
        self.method = method


class NotFoundError(APIError):
    pass


class RateLimitError(APIError):
    """HTTP 429 persisted until the retry bound was exhausted."""


class NetworkError(APIError):
    """A transport failure persisted until the retry bound was exhausted."""


class ProtocolError(RootBotError):
    """A response could not be deframed or decoded at all."""


class ConversionError(RootBotError):
    user_facing = True

    def __init__(
        self, message: str, value: str | None = None, kind: str | None = None
    ) -> None:
        super().__init__(message)
        self.value = value
        self.kind = kind


class WaitTimeoutError(RootBotError, TimeoutError):
    """``Bot.wait_for`` saw no matching event before its timeout.

    Dual-parented on the builtin ``TimeoutError`` so existing
    ``except TimeoutError`` code (and ``asyncio.timeout`` users)
    catches it, while framework code can catch ``RootBotError``.
    Internal audience: the message names the event and the timeout,
    which is log material, not chat copy.
    """


class TooManyWaitersError(RootBotError):
    """One more pending wait for a user would exceed the cap.

    Raised by ``Bot.wait_for`` (and so by ``Context.ask``) when the
    user already has ``BotConfig.max_pending_asks_per_user`` waits
    pending. Failing fast beats queueing silently: the caller learns
    immediately instead of hanging until a timeout that may never
    be the real problem. ``user_facing``: the message is written
    for the person who hit the cap and may be shown in chat.
    """

    user_facing = True


class PluginError(RootBotError):
    """A plugin could not be loaded, unloaded or reloaded (Std §4).

    Internal audience: the message names the plugin and the cause,
    which is operator material (the owner-only ``reload`` command
    shows it to the owner), not end-user chat copy.
    """


class PluginDependencyError(PluginError):
    """A plugin's declared dependencies are missing or cyclic, or an
    unload/reload was refused because loaded plugins depend on it."""


class PluginVersionError(PluginError):
    """A plugin's framework version range excludes this framework,
    a version specifier is malformed, or the plugin's declared
    ``api_version`` does not match ``PLUGIN_API_VERSION``."""


class PluginNotLoadedError(PluginError):
    """An unload or reload named a plugin that is not loaded, or a
    reload named a plugin that is not in the configured plugin list."""


class PluginSetupError(PluginError):
    """A plugin's ``setup`` or ``teardown`` raised, has the wrong
    shape (not an async function taking the plugin context), or the
    plugin failed load-time validation: bad attribute types, a name
    that is not a slug, or a name that is already taken."""


class PluginConflictError(PluginError):
    """A plugin tried to register a command name or alias that is
    already taken by the bot, by another plugin, or reserved for a
    framework command (``status``, ``shutdown``, ``reload``)."""


class PluginTimeoutError(PluginError):
    """A plugin's ``setup`` or ``teardown`` did not finish within
    the configured timeout (``BotConfig.plugin_setup_timeout`` /
    ``BotConfig.plugin_teardown_timeout``)."""


class VoiceJoinError(PluginError):
    """A plugin's voice join failed (Std §4, plugin voice facade).

    Raised by ``VoiceFacade.join`` when the session cannot be
    created or the player cannot connect, and when the joining
    plugin is disabled in the target community. The underlying
    transport error is chained as the cause; no bare RuntimeError
    escapes a join.
    """


class VoiceBusyError(VoiceJoinError):
    """The community's one voice connection is already taken.

    A community has exactly one voice connection across ALL
    plugins (Std §4): a join by another plugin, or by the owning
    plugin naming a different channel, is refused with this error
    so "busy" is distinguishable from an ordinary join failure.
    """


class VoicePlaybackError(PluginError):
    """Playback through a plugin voice connection failed.

    Raised when starting or seeking playback fails (the transport
    error is chained as the cause), and by ``seek`` when nothing
    is playing. A failure of a track already playing is reported
    through ``wait_finished`` as ``FinishReason.FAILED`` instead.
    """


class VoiceUrlRejectedError(VoicePlaybackError):
    """A playback URL was rejected by the SSRF policy (Std §4).

    Raised by ``VoiceConnection.play_url`` before any connection
    is made, and recorded as the playback failure when a redirect
    hop is rejected mid-fetch: the URL's scheme is not http/https,
    it carries userinfo, its port is not allowed, it names a
    playlist (HLS/DASH), or its host resolves to an address that
    is not public (loopback, RFC1918, link-local including the
    cloud metadata address, CGNAT, or an unwrapped embedded
    address of an IPv4-mapped / 6to4 / NAT64 form) and is not on
    ``BotConfig.allow_private_hosts``. The message names the host
    and the reason, never the full URL: query strings carry
    signed tokens and must not reach logs.
    """


class ConfigError(RootBotError):
    pass


class TokenMissingError(ConfigError):
    pass
