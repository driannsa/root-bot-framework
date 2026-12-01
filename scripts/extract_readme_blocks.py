"""Extract the README's CI-executable install blocks.

The readme-smoke CI job runs the README's install sequence
verbatim, so a README edit that breaks the sequence fails CI
instead of reaching a new user. A fenced block is part of the
sequence when the line immediately before it is the marker:

    <!-- readme-smoke -->

Marked blocks are fragments of ONE shell session, in document
order: the sequence changes directory and activates a venv, and
later blocks rely on that state. The job therefore dot-sources
the extracted files in order inside a single shell. Blocks that
need a token are never marked.

Usage:
    python scripts/extract_readme_blocks.py --language powershell \
        --out-dir DIR
    python scripts/extract_readme_blocks.py --language bash --list

--out-dir writes block-01.ps1, block-02.ps1, ... (or .sh) in
document order; --list prints the blocks instead of writing
them. Exits non-zero when no marked block matches, so a lost
marker fails loudly instead of silently smoking nothing.
"""

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
README = REPO_ROOT / "README.md"
MARKER = "<!-- readme-smoke -->"
EXTENSIONS = {"powershell": ".ps1", "bash": ".sh"}


def extract(readme: Path, language: str) -> list[str]:
    """The marked blocks for one language, in document order."""
    lines = readme.read_text(encoding="utf-8").splitlines()
    blocks: list[str] = []
    i = 0
    while i < len(lines):
        if lines[i].strip() != MARKER:
            i += 1
            continue
        # The marker belongs immediately before its fence;
        # blank lines between the marker and the fence are
        # skipped, anything else is an error.
        j = i + 1
        while j < len(lines) and not lines[j].strip():
            j += 1
        if j >= len(lines) or not lines[j].startswith("```"):
            raise SystemExit(f"marker at line {i + 1} is not followed by a fence")
        fence_language = lines[j][3:].strip()
        body: list[str] = []
        k = j + 1
        while k < len(lines) and lines[k].strip() != "```":
            body.append(lines[k])
            k += 1
        if k >= len(lines):
            raise SystemExit(f"unterminated fence after marker at line {i + 1}")
        if fence_language == language:
            blocks.append("\n".join(body) + "\n")
        i = k + 1
    return blocks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--language", choices=sorted(EXTENSIONS), required=True)
    parser.add_argument("--out-dir", type=Path, default=None)
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args(argv)

    blocks = extract(README, args.language)
    if not blocks:
        print(f"no marked {args.language} blocks found in {README}", file=sys.stderr)
        return 1
    if args.list or args.out_dir is None:
        for n, block in enumerate(blocks, start=1):
            print(f"--- block {n:02d} ({args.language}) ---")
            print(block, end="")
        return 0
    args.out_dir.mkdir(parents=True, exist_ok=True)
    ext = EXTENSIONS[args.language]
    for n, block in enumerate(blocks, start=1):
        (args.out_dir / f"block-{n:02d}{ext}").write_text(block, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
