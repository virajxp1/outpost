"""The section of a draft's text that the core writes. No worker text enters it."""

import re
from collections.abc import Iterable, Mapping, Sequence

START = "<!-- outpost checks: start -->"
END = "<!-- outpost checks: end -->"
WARNING = (
    "**Warning:** this change edits tests, `package.json`, scripts or settings that "
    "the checks may depend on. It can weaken its own check, so review those files "
    "first."
)
# The panel shows plain text.
PANEL_WARNING = WARNING.replace("**", "").replace("`", "")
UNPLACED = (
    "the draft's text still describes an earlier change, because Outpost's "
    "marked section was edited or removed, or the text would be too long. The checks "
    "passed on the new change"
)

_TESTS = (
    r"tests?|__\w+__|specs?|e2e|cypress|playwright|fixtures|mocks|snapshots|testing"
)
_TOOL = (
    r"eslint|prettier|stylelint|biome|oxlint|tslint|jest|vitest|mocha|karma|"
    r"playwright|cypress|babel|tsconfig|jsconfig|cspell|dprint|knip"
)
_MATTERS = re.compile(
    rf"""
    (?:^|/)(?:{_TESTS}|scripts|tools)/             # A folder of tests or tools.
    | (?:^|/)[^/]*(?:{_TOOL})[^/]*(?:/|$)          # Named after a tool.
    | (?:^|[/._-])(?:tests?|specs?|cy|e2e|lint|setup)[._-][^/]*$  # a.test.ts, test_a.py
    | (?:^|/)(?:setuptests?|test[_-]?(?:utils?|helpers?|setup))\.[^/]*$
    | \.(?:config|conf|workspace)\.[^/]+$           # next.config.js
    | \.d\.[cm]?ts$ | \.snap$                       # Types and expected results.
    | (?:^|/)(?:package|turbo|nx|lerna|deno)\.jsonc?$
    | (?:^|/)(?:gnu)?makefile$
    | (?:^|/)\.(?!env\.example$)[^/]+$              # The dotfiles an agent may edit.
    """,
    re.VERBOSE,
)


def weakens(paths: Iterable[str], checks: Sequence[str] = ()) -> bool:
    """Say whether a change touches files that a check may depend on.

    This goes by name, so it can miss a file and can warn without need.
    """
    named = {
        word.rpartition("/")[2]
        for line in checks
        for word in re.split(r"[^\w./@+-]+", line.casefold())
    }
    return any(
        _MATTERS.search(path) or path.rpartition("/")[2] in named
        for path in map(str.casefold, paths)
    )


# The first kind that matches a name counts. Any other file is code.
_KINDS = {
    "generated files": r"""
        (?:^|/)(?:package-lock\.json|npm-shrinkwrap\.json|pnpm-lock\.yaml|bun\.lockb?)$
        | \.(?:lock|snap|map)$ | [.-](?:min|generated)\.[^/]+$
        | (?:^|/)(?:dist|build|vendor|generated|__generated__|__snapshots__)/
    """,
    "tests": rf"""
        (?:^|/)(?:{_TESTS})/
        | [._-](?:test|spec|cy)\.[^/]+$ | (?:^|/)test[._-][^/]*$
    """,
    "docs": r"\.(?:mdx?|rst|adoc|txt)$ | (?:^|/)docs?/ | (?:^|/)licen[cs]e$",
    "configuration": r"""
        \.(?:jsonc?|ya?ml|toml|ini|cfg)$ | \.(?:config|conf)\.[^/]+$
        | (?:^|/)(?:\.[^/]+|makefile|dockerfile)$
    """,
}
_SORTED = {kind: re.compile(rule, re.VERBOSE) for kind, rule in _KINDS.items()}


def kind(path: str) -> str:
    """Sort a file by its name, for information only. No rule may depend on this."""
    name = path.casefold()
    return next((kind for kind, rule in _SORTED.items() if rule.search(name)), "code")


def _size(changed: Mapping[str, int]) -> str:
    lines = {"code": 0, "tests": 0, **dict.fromkeys(_KINDS, 0)}
    for path, count in changed.items():
        lines[kind(path)] += count
    found = ", ".join(f"{count} {kind}" for kind, count in lines.items() if count)
    return f"Lines added and removed: {found or 'none'}."


def section(checks: Sequence[str], tip: str, changed: Mapping[str, int]) -> str:
    """Describe the whole branch at this commit, which changed these lines per file.

    Use only the owner's own commands, and never a file name.
    """
    parts = [
        START,
        f"Outpost ran these commands on commit {tip}, each in a fresh container "
        "without a network. Every one exited with 0:",
        "\n".join(f"    {line}" for line in checks),
        "This does not prove that the change is right.",
        _size(changed),
        *([WARNING] if weakens(changed, checks) else []),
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
