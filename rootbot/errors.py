__all__ = [
    "APIError",
    "AuthError",
    "ConfigError",
    "ConversionError",
    "NetworkError",
    "NotFoundError",
    "ProtocolError",
    "RateLimitError",
    "RootBotError",
    "TokenMissingError",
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


class ConfigError(RootBotError):
    pass


class TokenMissingError(ConfigError):
    pass
