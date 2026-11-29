import ast
import enum
import importlib
import inspect
import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

sys.modules.setdefault("livekit", types.ModuleType("livekit"))
sys.modules.setdefault("livekit.rtc", types.ModuleType("livekit.rtc"))

REPO_ROOT = Path(__file__).resolve().parent.parent

PUBLIC_MODULES = [
    "rootbot",
    "rootbot.bot",
    "rootbot.cache",
    "rootbot.client",
    "rootbot.clock",
    "rootbot.config",
    "rootbot.converters",
    "rootbot.deprecation",
    "rootbot.diagnostics",
    "rootbot.errors",
    "rootbot.logging",
    "rootbot.middleware",
    "rootbot.models",
    "rootbot.music",
    "rootbot.plugins",
    "rootbot.settings",
    "rootbot.testing",
    "rootbot.text",
    "rootbot.voice",
    "rootbot.voiceio",
]
PRIVATE_MODULES = {
    "rootbot.wire",
    "rootbot.chat",
    "rootbot.core.wire",
    "rootbot.core.chat",
    "rootbot.voice.fetch",
}

# The restructure grouped the implementation under rootbot.core/ and
# rootbot.voice/; the historical flat paths remain as compatibility
# shims exposing the same __all__. Examples may use either spelling of
# a public module, so the scan canonicalises the new spellings to the
# public entries above.
MODULE_ALIASES = {
    "rootbot.core.bot": "rootbot.bot",
    "rootbot.core.cache": "rootbot.cache",
    "rootbot.core.client": "rootbot.client",
    "rootbot.core.models": "rootbot.models",
    "rootbot.voice.player": "rootbot.voice",
    "rootbot.voice.session": "rootbot.voiceio",
}


def _public_all(module_name):
    module = importlib.import_module(module_name)
    return list(getattr(module, "__all__", []))


def test_examples_use_only_public_api():
    problems = []
    public = {name: set(_public_all(name)) for name in PUBLIC_MODULES}
    for path in sorted((REPO_ROOT / "examples").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("rootbot"):
                        if alias.name in PRIVATE_MODULES:
                            problems.append(
                                f"{path}:{node.lineno} imports private {alias.name}"
                            )
                            continue
                        module_name = MODULE_ALIASES.get(
                            alias.name, ".".join(alias.name.split(".")[:2])
                        )
                        if module_name not in public:
                            problems.append(
                                f"{path}:{node.lineno} imports non-public {alias.name}"
                            )
            elif isinstance(node, ast.ImportFrom) and node.module:
                if not node.module.startswith("rootbot"):
                    continue
                if node.module in PRIVATE_MODULES:
                    problems.append(
                        f"{path}:{node.lineno} imports private {node.module}"
                    )
                else:
                    canonical = MODULE_ALIASES.get(node.module, node.module)
                    if canonical not in public:
                        problems.append(
                            f"{path}:{node.lineno} imports non-public {node.module}"
                        )
                    else:
                        for alias in node.names:
                            if alias.name not in public[canonical]:
                                problems.append(
                                    f"{path}:{node.lineno} imports {alias.name} "
                                    f"which is not in {node.module}.__all__"
                                )
    assert not problems, "\n".join(problems)


def test_bot_core_does_not_import_wire():
    tree = ast.parse((REPO_ROOT / "rootbot" / "bot.py").read_text(encoding="utf-8"))
    offenders = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            offenders.extend(
                alias.name for alias in node.names if "wire" in alias.name.split(".")
            )
        elif (
            isinstance(node, ast.ImportFrom)
            and node.module
            and "wire" in node.module.split(".")
        ):
            offenders.append(node.module)
    assert not offenders, f"rootbot/bot.py imports wire directly: {offenders}"


def current_surface():
    surface = {}
    for module_name in PUBLIC_MODULES:
        module = importlib.import_module(module_name)
        entries = {}
        for name in sorted(getattr(module, "__all__", [])):
            obj = getattr(module, name)
            if isinstance(obj, type) and issubclass(obj, enum.Enum):
                # An Enum class's call signature is the enum functional
                # API, whose rendering differs between Python 3.11 and
                # 3.12+ (that difference failed CI run #16's 3.11 leg).
                # Snapshot the member names instead: stable across
                # versions, and still catches member changes.
                members = ",".join(obj.__members__)
                entries[name] = f"{name}(enum: {members})"
                continue
            try:
                # eval_str resolves string annotations to real objects,
                # whose reprs render identically on every supported
                # Python (a bare Popen[bytes] annotation did not).
                entries[name] = f"{name}{inspect.signature(obj, eval_str=True)}"
            except (TypeError, ValueError):
                entries[name] = name
        surface[module_name] = entries
    return surface


def test_public_api_snapshot():
    expected = json.loads(
        (REPO_ROOT / "tests" / "api_surface.json").read_text(encoding="utf-8")
    )
    actual = current_surface()
    assert actual == expected, (
        "Public API changed: if deliberate, regenerate tests/api_surface.json "
        "and note the change in the phase report"
    )


@pytest.mark.integration
@pytest.mark.parametrize(
    ("script", "expected_line"),
    [
        ("test_framework.py", "ALL 82 checks passed"),
        ("test_serve.py", "ALL 150 checks passed"),
    ],
)
def test_standalone_suite_check_counts(script, expected_line):
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "tests" / script)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert expected_line in result.stdout
