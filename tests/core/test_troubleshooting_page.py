"""The troubleshooting page's setup-error section is generated.

The error table in rootbot.diagnostics is the single source of
truth; this test fails when the committed page drifts from
what scripts/generate_troubleshooting.py renders (CI runs the
script's --check mode as well).
"""

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _generator():
    spec = importlib.util.spec_from_file_location(
        "generate_troubleshooting",
        REPO_ROOT / "scripts" / "generate_troubleshooting.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_troubleshooting_page_matches_error_table():
    generator = _generator()
    page = (REPO_ROOT / "docs" / "guide" / "troubleshooting.md").read_text(
        encoding="utf-8"
    )
    assert generator.regenerated(page) == page


def test_generated_block_covers_every_error_id():
    generator = _generator()
    block = generator.render_block()
    from rootbot.diagnostics import SETUP_ERRORS

    for entry in SETUP_ERRORS:
        assert entry.id in block
        assert entry.key in block
