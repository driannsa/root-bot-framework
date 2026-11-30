"""Generate the setup-error section of the troubleshooting guide.

The error table in rootbot.diagnostics (SETUP_ERRORS) is the
single source of truth for setup failures. This script renders
its entries into docs/guide/troubleshooting.md, between the
GENERATED markers; everything outside the markers is
hand-written and left alone.

Usage:
    python scripts/generate_troubleshooting.py          # rewrite the page
    python scripts/generate_troubleshooting.py --check  # fail if stale

CI runs --check, so a table edit that forgets to regenerate
the page fails the build.
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PAGE = REPO_ROOT / "docs" / "guide" / "troubleshooting.md"
BEGIN = "<!-- BEGIN GENERATED: setup errors (scripts/generate_troubleshooting.py) -->"
END = "<!-- END GENERATED: setup errors -->"

sys.path.insert(0, str(REPO_ROOT / "src"))

from rootbot.diagnostics import SETUP_ERRORS  # noqa: E402


def render_block() -> str:
    """The generated section: one entry per setup error."""
    lines = [
        BEGIN,
        "",
        "## Setup errors (the RB-E table)",
        "",
        "Setup failures carry a stable ID from the framework's error",
        "table. `rootbot doctor` and `rootbot serve` print the first",
        "failing check in this shape; the IDs never change or get",
        "reused. This section is generated from the table in",
        "`rootbot.diagnostics`; do not edit it by hand.",
        "",
    ]
    for entry in SETUP_ERRORS:
        lines += [
            f"### {entry.id}: {entry.key}",
            "",
            f"**When:** {entry.condition}",
            "",
            f"**Message:** {entry.message}",
            "",
        ]
    lines.append(END)
    return "\n".join(lines)


def regenerated(page_text: str) -> str:
    """The page text with the generated block refreshed."""
    block = render_block()
    if BEGIN in page_text:
        start = page_text.index(BEGIN)
        end = page_text.index(END) + len(END)
        return page_text[:start] + block + page_text[end:]
    return page_text.rstrip("\n") + "\n\n" + block + "\n"


def main() -> int:
    text = PAGE.read_text(encoding="utf-8")
    new_text = regenerated(text)
    if "--check" in sys.argv:
        if new_text != text:
            print(
                "docs/guide/troubleshooting.md is stale: run "
                "scripts/generate_troubleshooting.py and commit the result"
            )
            return 1
        print("troubleshooting page is up to date")
        return 0
    if new_text != text:
        PAGE.write_text(new_text, encoding="utf-8")
        print(f"updated {PAGE.relative_to(REPO_ROOT)}")
    else:
        print("troubleshooting page already up to date")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
