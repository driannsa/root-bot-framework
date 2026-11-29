__all__ = [
    "APIError",
    "AuthError",
    "ConfigError",
    "ConversionError",
    "NetworkError",
    "NotFoundError",
    "PluginDependencyError",
    "PluginError",
    "PluginNotLoadedError",
    "PluginVersionError",
    "ProtocolError",
    "RateLimitError",
    "RootBotError",
    "TokenMissingError",
    "TooManyWaitersError",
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
    """A plugin's declared dependencies are missing or cyclic."""


class PluginVersionError(PluginError):
    """A plugin's framework version range excludes this framework,
    or a version string or range is malformed."""


class PluginNotLoadedError(PluginError):
    """An unload or reload named a plugin that is not loaded."""


class ConfigError(RootBotError):
    pass


class TokenMissingError(ConfigError):
    pass
