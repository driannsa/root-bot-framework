"""Deprecation machinery for the public surface (Std section 28).

The framework's stability promise for 0.x is light (owner ruling
Q4, 2026-11-30): patch releases never break the public API, and
a break may land only at a minor bump, and only for API that
shipped a deprecation warning one release ahead naming the
replacement and the removal version. This module is how those
warnings are emitted: one warning category, one message shape,
and a way to route the warnings into the framework's logging so
operators actually see them (Python's default warning behaviour
shows a DeprecationWarning once per location, on stderr, and
hides the rest).
"""

import logging
import warnings
from collections.abc import Mapping
from typing import Any

from packaging.version import Version

__all__ = [
    "RootBotDeprecationWarning",
    "enable_deprecation_logging",
    "next_minor_version",
    "resolve_aliased_keys",
    "warn_deprecated",
]


class RootBotDeprecationWarning(DeprecationWarning):
    """A framework deprecation warning (Std section 28).

    Emitted by :func:`warn_deprecated` when code uses API or a
    config key that will be removed at a future minor bump. The
    message always names the replacement and the removal
    version, so seeing the warning once is enough to act on it.
    """


def warn_deprecated(
    what: str,
    *,
    replacement: str | None = None,
    removal: str,
    stacklevel: int = 2,
) -> None:
    """Warn that ``what`` is deprecated (Std section 28).

    ``removal`` is the framework version that will remove it
    (for example "0.3.0"); ``replacement`` names what to use
    instead, when there is one. ``stacklevel`` is forwarded to
    :func:`warnings.warn`; the default points the warning at
    the caller of this function.
    """
    message = f"{what} is deprecated and will be removed in rootbot {removal}."
    if replacement is not None:
        message += f" Use {replacement} instead."
    warnings.warn(message, RootBotDeprecationWarning, stacklevel=stacklevel)


def next_minor_version(version: str) -> str:
    """The next minor release line after ``version``.

    "0.2.0" -> "0.3.0", "1.9.3" -> "1.10.0". Deprecations are
    removed at minor bumps under the light promise, so this is
    the removal version a new deprecation names.
    """
    parsed = Version(version)
    return f"{parsed.major}.{parsed.minor + 1}.0"


def resolve_aliased_keys(
    data: Mapping[str, Any],
    aliases: Mapping[str, str],
    *,
    removal: str,
) -> dict[str, Any]:
    """Apply config-key aliases to a raw config mapping (Std section 28).

    Returns a NEW dict: every key named in ``aliases`` is
    renamed to its current name, emitting a
    :class:`RootBotDeprecationWarning` that names the new key
    and the ``removal`` version. When both the old and the new
    key are present, the new key wins and the old one is
    dropped (the warning is still emitted). Keys not in
    ``aliases`` pass through unchanged, and the input mapping
    is not mutated.
    """
    out = dict(data)
    for old, new in aliases.items():
        if old not in out:
            continue
        warn_deprecated(
            f"config key {old!r}",
            replacement=f"config key {new!r}",
            removal=removal,
            stacklevel=3,
        )
        if new not in out:
            out[new] = out[old]
        del out[old]
    return out


def enable_deprecation_logging() -> None:
    """Route deprecation warnings into the framework's logging.

    Python's default filters hide DeprecationWarnings outside
    ``__main__`` and show each location once, which makes
    framework deprecations effectively invisible to the person
    running a bot. This marks RootBotDeprecationWarning as
    always-shown and captures warnings into the stdlib logging
    tree under the "py.warnings" logger, which is first given
    the framework's redacting handler (see
    :func:`rootbot.logging.get_logger`), so captured warnings
    read like framework log lines. Serve startup calls this;
    library code never calls it implicitly.
    """
    warnings.simplefilter("always", RootBotDeprecationWarning)
    logging.captureWarnings(True)
    # Lazy import: rootbot.logging is stdlib-only, but keeping
    # this module import-light avoids any import-order coupling
    # with the rest of the package.
    from rootbot.logging import get_logger

    get_logger("py.warnings")
