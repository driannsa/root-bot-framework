"""Task B: the terms-notice guard (Std section 16).

Two checks keep the Root terms wording honest:

1. The README's TERMS-NOTICE block must match the canonical block
   in TERMS_NOTICE.md (whitespace-normalised), so the shipped
   wording cannot drift from the one verified source.
2. A banned-phrasing scan over README.md and docs/**/*.md: the
   old "Terms of Use ban automated use" family and the paid-Cores
   claim (checked against the live Terms of Use on 2026-11-30 and
   not supported by it) fail CI wherever they appear, EXCEPT the
   instances listed in KNOWN_INSTANCES. Those are the pre-Task-B
   occurrences the held Phase 7 slice sweep will remove; the
   sweep deletes the matching allowlist entry as it goes, and a
   stale entry (an instance that no longer matches) fails here
   too, so the list cannot silently rot.
"""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

BEGIN = "<!-- TERMS-NOTICE:BEGIN -->"
END = "<!-- TERMS-NOTICE:END -->"

PATTERNS = {
    "ban_automated_use": re.compile(r"ban(?:s|ned)?\s+automated\s+use", re.I),
    "terms_ban": re.compile(r"(?:terms\s+of\s+use|terms|tou|tos)\s+ban\b", re.I),
    "automated_use_is_banned": re.compile(r"automated\s+use\s+is\s+banned", re.I),
    "terms_prohibit": re.compile(r"terms\s+of\s+use\s+prohibit", re.I),
    "sells_bot": re.compile(r"sells?\s+bot\b", re.I),
    "paid_cores": re.compile(r"paid\s+\"?cores\b", re.I),
    "bot_slots": re.compile(r"bot(?:/app)?\s+slots", re.I),
    "cores_mention": re.compile(r"\bcores\b", re.I),
}

# (file, pattern) -> why it is still there. Every entry is removed
# by the held Phase 7 slice docs sweep, together with its entry.
KNOWN_INSTANCES = {
    ("README.md", "terms_ban"): "Honest limits bullet",
    ("docs/README.md", "terms_ban"): "docs footer line",
    ("docs/README.md", "ban_automated_use"): "docs footer line",
    ("docs/README.md", "sells_bot"): "hero feature card, paid-Cores claim",
    ("docs/README.md", "paid_cores"): "hero feature card, paid-Cores claim",
    ("docs/README.md", "bot_slots"): "hero feature card, paid-Cores claim",
    ("docs/README.md", "cores_mention"): "hero feature card, paid-Cores claim",
    ("docs/guide/README.md", "terms_ban"): "prerequisites table",
    ("docs/guide/README.md", "ban_automated_use"): "prerequisites table",
    ("docs/guide/limits.md", "terms_ban"): "section heading",
    ("docs/guide/limits.md", "terms_prohibit"): "limits page body",
    ("docs/guide/limits.md", "cores_mention"): "limits page bullet",
    ("docs/guide/write-your-own-bot.md", "terms_ban"): "token section",
    ("docs/guide/write-your-own-bot.md", "ban_automated_use"): "token section",
    ("docs/reference/standards.md", "terms_ban"): "terms of service bullet",
}

SKIP_PARTS = {"node_modules", ".temp", ".cache", "dist"}


def _normalise(text: str) -> str:
    return " ".join(text.split())


def _extract_block(text: str, where: str) -> str:
    assert BEGIN in text, f"TERMS-NOTICE begin marker missing in {where}"
    assert END in text, f"TERMS-NOTICE end marker missing in {where}"
    return text.split(BEGIN, 1)[1].split(END, 1)[0]


def _scanned_files() -> list[Path]:
    files = [REPO_ROOT / "README.md"]
    for path in sorted((REPO_ROOT / "docs").rglob("*.md")):
        if SKIP_PARTS.intersection(path.parts):
            continue
        files.append(path)
    return files


def _matches(path: Path) -> set[tuple[str, str]]:
    rel = path.relative_to(REPO_ROOT).as_posix()
    text = _normalise(path.read_text(encoding="utf-8"))
    return {(rel, name) for name, rx in PATTERNS.items() if rx.search(text)}


def test_readme_terms_block_matches_canonical() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    canonical = (REPO_ROOT / "TERMS_NOTICE.md").read_text(encoding="utf-8")
    assert _normalise(_extract_block(readme, "README.md")) == _normalise(
        _extract_block(canonical, "TERMS_NOTICE.md")
    ), "README terms block has drifted from TERMS_NOTICE.md; update both together"


def test_no_banned_phrasing_outside_known_instances() -> None:
    found: set[tuple[str, str]] = set()
    for path in _scanned_files():
        found |= _matches(path)
    unexpected = found - set(KNOWN_INSTANCES)
    assert not unexpected, (
        "banned terms phrasing in new or moved text "
        f"(file, pattern): {sorted(unexpected)}; use the verified "
        "wording from TERMS_NOTICE.md instead"
    )


def test_known_instances_still_present() -> None:
    found: set[tuple[str, str]] = set()
    for path in _scanned_files():
        found |= _matches(path)
    stale = set(KNOWN_INSTANCES) - found
    assert not stale, (
        f"KNOWN_INSTANCES entries no longer match anything: {sorted(stale)}; "
        "the sweep removed the text, so remove the entries too"
    )
