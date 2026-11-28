__all__ = [
    "APIError",
    "AuthError",
    "ConfigError",
    "ConversionError",
    "NotFoundError",
    "RootBotError",
    "TokenMissingError",
]


class RootBotError(Exception):
    pass


class AuthError(RootBotError):
    pass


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


class ConversionError(RootBotError):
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
