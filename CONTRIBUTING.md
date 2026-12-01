# Contributing

Thanks for helping. This is a small project with a strict
engineering standard, and the rules below exist so the
codebase stays readable and the public surface stays
trustworthy.

## Proposing a change

- For anything that touches the public API, config keys, CLI
  flags, or the plugin contract, open an issue first and let
  the design settle before writing code. Additions are cheap;
  changes to what exists are governed by the stability
  promise (below) and need agreement up front.
- Bug fixes and documentation can go straight to a pull
  request. Say what was wrong and how the change fixes it.
- Keep pull requests small and single-purpose. The project
  history is built from small commits, and reviews (and
  rebases) stay easy because of it.

## Commit format

One line, in this shape:

```
<area>: <what changed> (Std §<section>)
```

For example: `voice: bound the join timeout (Std §4)`. The
area is the part of the project the change belongs to
(`bot`, `voice`, `plugins`, `config`, `docs`, `tests`,
`ci`, ...). The section is the engineering standard section
the change answers to. No body is needed for small changes;
use one when the reason is not obvious from the diff.

## Code style

- Readable and straightforward beats clever. This codebase
  is also a teaching example; a new reader should be able to
  follow any module top to bottom.
- Type annotations everywhere in the package; the type
  checker runs in strict mode and must stay clean.
- Errors are part of the design. Framework failures use the
  `RootBotError` hierarchy; setup failures use the error
  table in `rootbot/diagnostics.py`, whose IDs (RB-E001...)
  are stable and are never reused or renumbered. If you add
  a setup failure mode, add a table entry with the next ID
  and a message that says what is wrong and how to fix it.
- No secrets in code, tests, or fixtures that look real. The
  repository is scanned for secrets in CI.
- Log lines never contain full playback URLs or tokens;
  hosts and IDs only.

## The stability promise (light, for 0.x)

Patch releases never break the public API. A break may land
only at a minor bump, and only for API that shipped a
deprecation warning one release ahead. Concretely:

- The public API is exactly the top-level `__all__` plus the
  documented submodules. The snapshot test
  (`tests/api_surface.json`) pins it: if your change alters
  the surface on purpose, regenerate the snapshot and call
  the change out in the pull request.
- To deprecate something, use
  `rootbot.deprecation.warn_deprecated` (it emits
  `RootBotDeprecationWarning` naming the replacement and the
  removal version). Renamed config keys go through
  `CONFIG_KEY_ALIASES` so the old key keeps working, with a
  warning, for one release.
- Every user-visible change gets a CHANGELOG entry under
  Unreleased, in the same commit or pull request.

## Testing

Every behaviour change comes with tests, and the whole gate
suite must be green before a pull request is reviewed:
formatting, lint, strict type checking, the test suite with
its coverage floor, the two standalone suites, and the
secret scan. Tests must not use the network, and waits must
be event-based (never a fixed budget of sleeps or yields;
this project has been bitten by that flake family more than
once).

## The gate commands

Run the whole suite from the repository root before pushing;
CI runs the same commands (plus the per-version matrix, the
Windows voice-pipe job, and the dependency audit):

```bash
ruff format --check src/rootbot examples tests
ruff check src/rootbot examples tests
mypy src/rootbot/
lint-imports
pytest --cov=rootbot
python tests/contracts/test_framework.py   # must end: ALL 82 checks passed
python tests/contracts/test_serve.py       # must end: ALL 150 checks passed
python scripts/generate_troubleshooting.py --check
gitleaks detect
```

The coverage floor (84%) lives in `pyproject.toml` and only
ever moves up. The standalone suites print their check counts
because the counts themselves are the contract: a change that
silently drops a check is a failing change.

README install blocks preceded by `<!-- readme-smoke -->` are
executed verbatim by the CI readme-smoke job on Windows; keep
the marked sequence token-free and working as one session, in
document order.

## A note on scope

This framework drives a normal user account, so changes are
also reviewed for the risk story in the README: the throwaway
account rule, token handling, and the documented limits are
part of the product, not fine print.
