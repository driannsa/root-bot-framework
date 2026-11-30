__all__ = [
    "convert",
    "parse_bool",
    "parse_duration",
    "parse_float",
    "parse_int",
    "parse_rest",
    "parse_str",
]


import re

from rootbot.errors import ConversionError

_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)([smhd])")
_DURATION_UNITS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
_INT_RE = re.compile(r"^[+-]?\d+$")


def parse_int(text: str) -> int:
    cleaned = text.strip()
    if not _INT_RE.match(cleaned):
        raise ConversionError(f"{text!r} is not an integer", value=text, kind="int")
    return int(cleaned)


def parse_float(text: str) -> float:
    try:
        return float(text.strip())
    except ValueError:
        raise ConversionError(
            f"{text!r} is not a number", value=text, kind="float"
        ) from None


def parse_bool(text: str) -> bool:
    cleaned = text.strip().lower()
    if cleaned in ("true", "yes", "on", "1"):
        return True
    if cleaned in ("false", "no", "off", "0"):
        return False
    raise ConversionError(f"{text!r} is not a boolean", value=text, kind="bool")


def parse_duration(text: str) -> float:
    cleaned = text.strip().lower()
    if not cleaned:
        raise ConversionError("empty duration", value=text, kind="duration")
    if _INT_RE.match(cleaned) or _is_float(cleaned):
        return float(cleaned)
    total = 0.0
    pos = 0
    for match in _DURATION_PART.finditer(cleaned):
        if match.start() != pos:
            raise ConversionError(
                f"{text!r} is not a duration (try 90, 5m, 1h30m)",
                value=text,
                kind="duration",
            )
        total += float(match.group(1)) * _DURATION_UNITS[match.group(2)]
        pos = match.end()
    if pos == 0 or pos != len(cleaned):
        raise ConversionError(
            f"{text!r} is not a duration (try 90, 5m, 1h30m)",
            value=text,
            kind="duration",
        )
    return total


def _is_float(text: str) -> bool:
    try:
        float(text)
        return True
    except ValueError:
        return False


def parse_str(text: str) -> str:
    return text


def parse_rest(text: str) -> str:
    """Rest-of-line converter: the remaining argument text, unchanged.

    Registered as ``rest`` so a handler spec can say "everything from
    here on is one argument" instead of re-joining tokens by hand.
    """
    return text


CONVERTERS = {
    "int": parse_int,
    "float": parse_float,
    "bool": parse_bool,
    "duration": parse_duration,
    "str": parse_str,
    "rest": parse_rest,
}


def convert(kind: str, text: str) -> object:
    fn = CONVERTERS.get(kind)
    if fn is None:
        raise ConversionError(f"unknown converter {kind!r}", value=text, kind=kind)
    return fn(text)
