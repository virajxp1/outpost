"""The section of a draft's text that the core writes. No worker text enters it."""

import re
from collections.abc import Iterable, Sequence

START = "<!-- outpost checks: start -->"
END = "<!-- outpost checks: end -->"
WARNING = (
    "**Warning:** this change edits tests, `package.json` or settings that the checks "
    "may depend on. It can weaken its own check, so review those files first."
)
# The panel shows plain text.
PANEL_WARNING = WARNING.replace("**", "").replace("`", "")
UNPLACED = (
    "the draft's text still describes an earlier change, because someone edited or "
    "removed Outpost's marked section. The checks passed on the new change"
)

_FOLDER = (
    r"tests?|__\w+__|specs?|e2e|cypress|playwright|fixtures|mocks|snapshots|testing|"
    r"scripts|tools"
)
_TOOL = (
    r"eslint|prettier|stylelint|biome|oxlint|tslint|jest|vitest|mocha|karma|"
    r"playwright|cypress|babel|tsconfig|jsconfig"
)
_MATTERS = re.compile(
    rf"""
    (?:^|/)(?:{_FOLDER})/                          # A folder of tests or tools.
    | (?:^|/)[^/]*(?:{_TOOL})[^/]*(?:/|$)          # Named after a tool.
    | (?:^|[/._-])(?:tests?|specs?|cy|e2e|lint|setup)[._-][^/]*$  # a.test.ts, test_a.py
    | (?:^|/)setuptests?\.[^/]*$
    | \.(?:config|conf|workspace)\.[^/]+$           # next.config.js
    | \.d\.[cm]?ts$ | \.snap$                       # Types and expected results.
    | (?:^|/)(?:package|turbo|nx|lerna|deno)\.jsonc?$
    | (?:^|/)(?:gnu)?makefile$
    | (?:^|/)\.(?!env\.example$)[^/]+$              # The dotfiles an agent may edit.
    """,
    re.VERBOSE,
)


def weakens(paths: Iterable[str]) -> bool:
    """Say whether a change touches files that a check may depend on.

    This goes by name, so it can miss a file and can warn without need.
    """
    return any(_MATTERS.search(path.casefold()) for path in paths)


def section(checks: Sequence[str], tip: str, changed: Iterable[str]) -> str:
    """Describe the whole branch at this commit. Use only the owner's own commands."""
    parts = [
        START,
        f"Outpost ran these commands on commit {tip}, each in a fresh container "
        "without a network. Every one exited with 0:",
        "\n".join(f"    {line}" for line in checks),
        "This does not prove that the change is right.",
        *([WARNING] if weakens(changed) else []),
        END,
    ]
    return "\n\n".join(parts)


def place(body: str | None, text: str) -> str | None:
    """Replace only the marked section. Return None if it is not there exactly once."""
    if body is None or body.count(START) != 1 or body.count(END) != 1:
        return None
    before, _, rest = body.partition(START)
    _, found, after = rest.partition(END)
    return before + text + after if found else None
