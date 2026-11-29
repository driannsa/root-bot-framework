import re

DEFAULT_LIMIT = 2000

__all__ = ["paginate", "sanitize_mentions", "split_message"]


def split_message(text: str, limit: int = DEFAULT_LIMIT) -> list[str]:
    if limit < 1:
        raise ValueError("limit must be positive")
    if not text:
        return []
    chunks = []
    rest = text
    while len(rest) > limit:
        cut = rest.rfind("\n", 0, limit + 1)
        if cut < limit // 2:
            cut = rest.rfind(" ", 0, limit + 1)
        if cut < limit // 2:
            chunks.append(rest[:limit])
            rest = rest[limit:]
        else:
            chunks.append(rest[:cut])
            rest = rest[cut + 1 :]
    if rest:
        chunks.append(rest)
    return chunks


_MASS_MENTION = re.compile(r"@(everyone|here)\b", re.IGNORECASE)


def sanitize_mentions(text: str, *, allow_mass: bool = False) -> str:
    """Neutralize mass-mention tokens in outgoing text.

    Root user accounts send plain text only: the wire carries no text
    mention markup (mentions are structured reference data on the way
    in, never markup a sender can type). This guard is defence in
    depth for echoed user text: the conventional ``@everyone`` /
    ``@here`` tokens get a zero-width space after the ``@`` so no
    client-side renderer, now or later, can treat bot output as a
    mass ping, while the text stays readable. ``allow_mass=True`` is
    the explicit opt-in for a deliberate announcement.
    """
    if allow_mass:
        return text
    return _MASS_MENTION.sub(lambda m: "@\u200b" + m.group(1), text)


def paginate(text: str, limit: int = DEFAULT_LIMIT) -> list[str]:
    """Split long output into numbered pages of at most ``limit`` chars.

    Each page of a multi-page result ends with a ``(i/n)`` marker;
    a single page is returned unchanged. Built on
    :func:`split_message`, so breaks prefer newlines, then spaces.
    """
    if limit < 20:
        raise ValueError("limit too small to paginate (minimum 20)")
    chunks = split_message(text, limit - 12)
    if len(chunks) <= 1:
        return split_message(text, limit)
    total = len(chunks)
    return [f"{chunk}\n({i}/{total})" for i, chunk in enumerate(chunks, 1)]
