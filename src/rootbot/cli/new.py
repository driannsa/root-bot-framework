"""``rootbot new <name>``: a starter project skeleton (Std section 16).

Writes the smallest project that runs: a pyproject pinning the
framework to the current minor line (``>=0.2,<0.3`` for the
0.2 line), one bot module with a ``!ping`` command, a config
example, a ``.env`` example and a README stub. The generated
project passes ruff and strict mypy out of the box; CI proves
it by generating one and checking it.
"""

import re
from pathlib import Path

import rootbot

__all__ = ["write_skeleton"]

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")

_PYPROJECT = """\
[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"

[project]
name = "{name}"
version = "0.1.0"
description = "A Root bot built on rootbot-framework."
requires-python = ">=3.11"
dependencies = ["rootbot-framework>={pin_lo},<{pin_hi}"]

[tool.mypy]
strict = true

[tool.ruff]
line-length = 88
"""

_BOT = '''\
"""{name}: a Root bot. Run it with: rootbot serve bot.py"""

from rootbot import Bot, Context

bot = Bot()


@bot.command("ping")
async def ping(ctx: Context) -> None:
    await ctx.reply("pong")


if __name__ == "__main__":
    bot.run()
'''

_CONFIG_EXAMPLE = """\
{
  "community_id": "00000000-0000-0000-0000-000000000000",
  "container_id": "00000000-0000-0000-0000-000000000000"
}
"""

_ENV_EXAMPLE = """\
# The Bearer token of the bot's THROWAWAY Root account.
# Never use your main account's token. See the framework's
# token capture guide for how to get one.
ROOT_TOKEN=
"""

_README = """\
# {name}

A Root bot built on
[rootbot-framework](https://github.com/driannsa/root-bot-framework).

## Setup

```bash
py -m venv .venv
.venv/bin/pip install -e .
cp .env.example .env   # then put the bot account's token in .env
.venv/bin/rootbot doctor
.venv/bin/rootbot serve bot.py
```

On Windows PowerShell, use `.venv\\Scripts\\` in place of
`.venv/bin/`.

Use a throwaway Root account for the bot, never your main
account: the bot is the account it runs as.
"""


def _pin() -> tuple[str, str]:
    """The >=current-minor, <next-minor pin for the skeleton."""
    parts = rootbot.__version__.split(".")
    major, minor = int(parts[0]), int(parts[1])
    return f"{major}.{minor}", f"{major}.{minor + 1}"


def write_skeleton(name: str, directory: Path) -> Path:
    """Create the skeleton project ``directory/name``; returns its path.

    Raises ValueError for a name that is not a lowercase
    identifier, and FileExistsError when the target exists.
    """
    if not _NAME_RE.match(name):
        raise ValueError(
            f"invalid project name {name!r}: use lowercase letters, "
            f"digits and underscores, starting with a letter"
        )
    root = directory / name
    if root.exists():
        raise FileExistsError(f"{root} already exists")
    pin_lo, pin_hi = _pin()
    root.mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        _PYPROJECT.format(name=name, pin_lo=pin_lo, pin_hi=pin_hi),
        encoding="utf-8",
    )
    (root / "bot.py").write_text(_BOT.format(name=name), encoding="utf-8")
    (root / "config.example.json").write_text(_CONFIG_EXAMPLE, encoding="utf-8")
    (root / ".env.example").write_text(_ENV_EXAMPLE, encoding="utf-8")
    (root / "README.md").write_text(_README.format(name=name), encoding="utf-8")
    return root
