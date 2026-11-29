import logging
import re
import sys

__all__ = [
    "RedactingFormatter",
    "RedactionFilter",
    "configure_logging",
    "get_logger",
    "redact",
    "register_secret",
]

_BEARER_RE = re.compile(r"Bearer\s+[A-Za-z0-9._\-+/=]+")
_SECRETS: list[str] = []
_configured = False


def register_secret(value: str) -> None:
    if value and value not in _SECRETS:
        _SECRETS.append(value)


def redact(text: str) -> str:
    out = _BEARER_RE.sub("Bearer ***", text)
    for secret in _SECRETS:
        if secret:
            out = out.replace(secret, "***")
    return out


class RedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            return True
        cleaned = redact(rendered)
        if cleaned != rendered:
            record.msg = cleaned
            record.args = ()
        if isinstance(record.exc_text, str):
            record.exc_text = redact(record.exc_text)
        return True


class RedactingFormatter(logging.Formatter):
    """Redacts secrets from the FINAL formatted log text (T3.8).

    A filter runs before formatting, when ``record.exc_text`` is
    usually still None — so a traceback rendered later by the
    formatter would bypass filter-only redaction. Formatting first
    and redacting the finished string covers the message, the
    interpolated args, and the traceback (including chained
    exceptions) in one pass. Used together with RedactionFilter as
    defence in depth.
    """

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def _plain_handler() -> logging.Handler:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(RedactingFormatter("%(message)s"))
    handler.addFilter(RedactionFilter())
    return handler


def configure_logging(level: int = logging.INFO, fmt: str | None = None) -> None:
    global _configured
    for name in ("rootbot.bot", "rootbot.client"):
        logger = logging.getLogger(name)
        logger.setLevel(level)
        if fmt is not None:
            for handler in logger.handlers:
                handler.setFormatter(RedactingFormatter(fmt))
    _configured = True


def get_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        logger.addHandler(_plain_handler())
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger
