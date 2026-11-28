DEFAULT_LIMIT = 2000

__all__ = ["split_message"]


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
