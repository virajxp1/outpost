"""Offline Actions policy for one complete public repository snapshot."""

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from itertools import chain, islice

from outpost.features.workflow_yaml import Invalid, Node, parse

_FOLDER = ".github/workflows"
_MAX_PROBLEMS = 1000
# Exact standard hosted labels from GitHub's runner reference. Others may be
# self-hosted or larger runners.
_RUNNERS = {
    "ubuntu-slim",
    "ubuntu-latest",
    "ubuntu-22.04",
    "ubuntu-24.04",
    "ubuntu-26.04",
    "ubuntu-22.04-arm",
    "ubuntu-24.04-arm",
    "ubuntu-26.04-arm",
    "windows-latest",
    "windows-2022",
    "windows-2025",
    "windows-2025-vs2026",
    "windows-11-arm",
    "windows-11-vs2026-arm",
    "macos-latest",
    "macos-15",
    "macos-15-intel",
    "macos-26",
    "macos-26-intel",
    "xcode-27",
}
_EXCLUDED = {"schedule", "workflow_call"}
_CHECKED = {
    "push",
    "pull_request",
    # Linking a draft PR can change an issue's status, which starts these.
    "issues",
    "workflow_dispatch",
    "repository_dispatch",
    "release",
}
# Contents write, which the App holds, is enough to start these.
_TOKEN_STARTED = {"repository_dispatch", "release"}
_OWNER_STARTED = {"workflow_dispatch"} | _TOKEN_STARTED
_ROOT = {
    "on",
    "jobs",
    "permissions",
    "env",
    "name",
    "run-name",
    "defaults",
    "concurrency",
}
_JOB = {
    "name",
    "permissions",
    "needs",
    "if",
    "runs-on",
    "environment",
    "concurrency",
    "outputs",
    "env",
    "defaults",
    "steps",
    "timeout-minutes",
    "strategy",
    "continue-on-error",
    "container",
    "services",
    "uses",
    "with",
    "secrets",
}
_FIX = {
    "yaml": "Use one simple UTF-8 YAML document under 256 KiB and 40 levels. "
    "Fix syntax errors. Remove tags, anchors, aliases, merge keys, directives, "
    "empty or duplicate keys, tabs in plain text and control or special line-break "
    "characters.",
    "path": "Keep only .yml and .yaml files directly in .github/workflows, "
    "with printable paths of at most 250 characters.",
    "shape": "Define at least one job, use literal job IDs up to 100 characters "
    "and remove empty jobs and unsupported or miscased fields.",
    "trigger": "Remove the privileged or unsupported event or correct its filters.",
    "permissions": "Set permissions to {} or give only contents read access.",
    "secret": "Remove secret references and forwarding. Use only secrets.GITHUB_TOKEN, "
    "in capitals. A job that you start by hand may use the secrets of an environment "
    "limited to the default branch.",
    "environment": "Remove the job environment. A workflow_dispatch or "
    "repository_dispatch job may name one, as literal text, that is limited to the "
    "default branch. A job that only a release can start may name any, as literal "
    "text, once you accept the file.",
    "runner": "Set runs-on to a standard hosted label such as ubuntu-latest.",
    "call": "Call a local workflow with workflow_call and remove cycles.",
    "limit": "Reduce the snapshot to 100 workflows, 2 MiB total, "
    "500 jobs per file and 1000 findings in total.",
}


@dataclass(frozen=True)
class Problem:
    file: str
    job: str | None
    line: int
    rule: str
    fix: str
    # The owner may accept this file by name. Until then it blocks.
    acceptable: bool = False
    # A stolen token could also start this job.
    remote: bool = False
    # Confirming this environment would settle or soften the problem.
    environment: str | None = None


@dataclass(frozen=True)
class Report:
    jobs: tuple[tuple[str, str], ...]
    problems: tuple[Problem, ...]


def _null_lines(config: Node) -> list[int]:
    """GitHub does not say how it reads an empty filter entry."""
    return [
        item.line
        for value in config.fields.values()
        for item in value.items
        if item.null
    ]


def _excluded_push(config: Node) -> bool:
    fields = config.fields
    if _null_lines(config):
        return False
    if fields.keys() - {"branches", "tags", "tags-ignore", "paths", "paths-ignore"}:
        return False
    filters = {
        key: [item.text or "" for item in fields[key].items]
        for key in ("branches", "tags", "tags-ignore")
        if key in fields
    }
    if not filters or not all(names and all(names) for names in filters.values()):
        return False
    if {"tags", "tags-ignore"} <= filters.keys():
        return False
    if "tags" in filters and all(tag.startswith("!") for tag in filters["tags"]):
        return False
    return all(
        re.fullmatch(r"[a-zA-Z0-9_./-]+", branch)
        and not branch.startswith("refs/")
        and "outpost/" not in branch.lower()
        for branch in filters.get("branches", [])
    )


def _events(root: Node) -> dict[str, Node]:
    on = root.fields.get("on", Node(root.line))
    if on.fields:
        return on.fields
    return {item.text or "": item for item in on.items or [on]}


def _secret_lines(node: Node) -> Iterator[int]:
    # Include implicit expressions (if), context dumps, indexes and mapping keys.
    texts = [(node.text or "", node.line)]
    texts += [(key, value.line) for key, value in node.fields.items()]
    for text, line in texts:
        if "secrets" in re.sub(r"secrets\.GITHUB_TOKEN(?![\w-])", "", text).lower():
            yield line
    for child in (*node.fields.values(), *node.items):
        yield from _secret_lines(child)


def _permission_lines(node: Node) -> Iterator[tuple[int, bool]]:
    """Each line that allows too much, and whether it names a plain grant."""
    if not node.mapping:
        yield node.line, False
    for key, value in node.fields.items():
        if key != "contents" or value.text not in ("read", "none"):
            yield value.line, value.text in ("read", "write", "none")


def _environment(job: Node) -> str | None:
    setting = job.fields.get("environment", Node(0))
    return setting.fields.get("name", setting).text


def _confirmed(job: Node, environments: frozenset[str]) -> bool:
    return (_environment(job) or "").casefold() in environments


def _literal(job: Node) -> bool:
    name = _environment(job)
    return bool(name) and "${{" not in name


def _deciding(
    rule: str,
    job: Node,
    acceptable: bool,
    events: set[str],
    environments: frozenset[str],
) -> str | None:
    """Name the job's environment if confirming it would change this problem."""
    if (
        not events <= _OWNER_STARTED
        or not _literal(job)
        or _confirmed(job, environments)
        or not (rule == "environment" or (rule == "secret" and not acceptable))
    ):
        return None
    return _environment(job)


def _rules(
    job: Node,
    inherited: list[tuple[int, bool]] | None,
    events: set[str],
    environments: frozenset[str],
) -> Iterator[tuple[str, int, bool]]:
    owner = events <= _OWNER_STARTED
    confirmed = owner and _confirmed(job, environments)
    permissions = inherited
    if own := job.fields.get("permissions"):
        permissions = list(_permission_lines(own))
    for line, named in [(job.line, False)] if permissions is None else permissions:
        yield "permissions", line, owner and named
    # The owner could start a manual job on Outpost's branch, so only the
    # environment protects its secrets. No acceptance replaces that.
    if not confirmed or events != {"workflow_dispatch"}:
        acceptable = owner and (confirmed or "workflow_dispatch" not in events)
        for line in _secret_lines(job):
            yield "secret", line, acceptable
    if "environment" in job.fields and not confirmed:
        # A release runs on its tag, so its environment cannot have that limit.
        acceptable = events == {"release"} and _literal(job)
        yield "environment", job.fields["environment"].line, acceptable
    for rule, line in _shape(job):
        yield rule, line, False


def _shape(job: Node) -> Iterator[tuple[str, int]]:
    fields = job.fields
    if not fields:
        yield "shape", job.line
    for key, value in fields.items():
        if key not in _JOB:
            yield "shape", value.line
    if "uses" not in fields or "runs-on" in fields or "steps" in fields:
        runner = fields.get("runs-on")
        if not runner or runner.text not in _RUNNERS:
            yield "runner", runner.line if runner else job.line


def _triggers(root: Node) -> Iterator[tuple[str, int]]:
    for key, value in root.fields.items():
        if key not in _ROOT:
            yield "shape", value.line
    for name, config in _events(root).items():
        if name not in _EXCLUDED | _CHECKED:
            yield "trigger", config.line
        for line in _null_lines(config):
            yield "trigger", line
    for key, value in root.fields.items():
        if key != "jobs":
            for line in _secret_lines(value):
                yield "secret", line


def _parse_files(
    files: Mapping[str, bytes], problems: list[Problem]
) -> dict[str, Node]:
    roots: dict[str, Node] = {}
    for path, data in sorted(files.items()):
        # A path is untrusted text, so never repeat an unprintable or long one.
        shown = path if path.isprintable() and len(path) <= 250 else _FOLDER
        if not re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", shown):
            problems.append(Problem(shown, None, 1, "path", _FIX["path"]))
            continue
        try:
            root = parse(data)
            jobs = root.fields.get("jobs", root)
            if jobs is root or not jobs.fields:
                problems.append(Problem(path, None, jobs.line, "shape", _FIX["shape"]))
                continue
            if len(jobs.fields) > 500:
                problems.append(Problem(path, None, 1, "limit", _FIX["limit"]))
                continue
            roots[path] = root
        except Invalid as error:
            problems.append(Problem(path, None, error.line, "yaml", _FIX["yaml"]))

    return roots


def _target(call: Node, callable_paths: set[str], active: set[str]) -> str | None:
    # GitHub resolves both prefixes at the caller's commit.
    text = call.text or ""
    target = text[2:]
    if (
        not text.startswith(("./", "$/"))
        or target not in callable_paths
        or target in active
    ):
        return None
    return target


def _reaching(
    roots: dict[str, Node], starts: frozenset[str] | None
) -> dict[str, set[str]]:
    """The events that can start each file, directly or through local calls."""
    calls = {
        path: {
            (job.fields["uses"].text or "")[2:]
            for job in root.fields["jobs"].fields.values()
            if "uses" in job.fields
        }
        for path, root in roots.items()
    }
    reaching: dict[str, set[str]] = {path: set() for path in roots}
    for path, root in roots.items():
        events = {
            name
            for name, config in _events(root).items()
            # An unclear event may be one of these.
            if (starts is None or not name or name.casefold() in starts)
            and name not in _EXCLUDED
            and not (name == "push" and _excluded_push(config))
        }
        pending, seen = [path] if events else [], set[str]()
        while pending:
            current = pending.pop()
            if current in roots and current not in seen:
                seen.add(current)
                reaching[current] |= events
                pending.extend(calls[current])
    return reaching


def check_workflows(
    files: Mapping[str, bytes],
    environments: frozenset[str] = frozenset(),
    starts: frozenset[str] | None = None,
) -> Report:
    """Supply repo-relative paths and committed bytes. Any problem blocks.

    Name only environments whose live settings admit the default branch alone.
    Pass `starts` when no other event can start a workflow at this commit.
    """
    jobs: list[tuple[str, str]] = []
    problems: list[Problem] = []
    if len(files) > 100 or sum(map(len, files.values())) > 2 * 1024 * 1024:
        return Report((), (Problem(_FOLDER, None, 1, "limit", _FIX["limit"]),))
    roots = _parse_files(files, problems)
    folded = frozenset(name.casefold() for name in environments)
    return _inspect(roots, jobs, problems, folded, _reaching(roots, starts))


def _inspect(
    roots: dict[str, Node],
    jobs: list[tuple[str, str]],
    problems: list[Problem],
    environments: frozenset[str],
    reaching: dict[str, set[str]],
) -> Report:
    visited: set[str] = set()
    active: set[str] = set()
    callable_paths = {
        p for p, root in roots.items() if "workflow_call" in _events(root)
    }

    def visit(path: str) -> None:
        if path in visited:
            return
        visited.add(path)
        active.add(path)
        root = roots[path]
        # Distinct lines only, found once, so many jobs cannot repeat the scan.
        shared = [(*found, False) for found in dict.fromkeys(_triggers(root))]
        whole = set(shared)  # No job's environment changes these.
        permissions = root.fields.get("permissions")
        inherited = (
            list(dict.fromkeys(_permission_lines(permissions))) if permissions else None
        )

        for name, job in root.fields["jobs"].fields.items():
            valid = bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,99}", name))
            label = name if valid else "<invalid>"
            jobs.append((path, label))
            reasons = [] if valid else [("shape", job.line, False)]
            if call := job.fields.get("uses"):
                target = _target(call, callable_paths, active)
                if target is None:
                    reasons.append(("call", call.line, False))
                else:
                    visit(target)
            # A full report stops the scan, not just the output.
            remote = bool(reaching[path] & _TOKEN_STARTED)
            if room := max(0, _MAX_PROBLEMS + 1 - len(problems)):
                rules = _rules(job, inherited, reaching[path], environments)
                found = dict.fromkeys(chain(shared, rules, reasons))
                problems.extend(
                    Problem(
                        path,
                        label,
                        line,
                        rule,
                        _FIX[rule],
                        acceptable,
                        acceptable and remote,
                        None
                        if (rule, line, acceptable) in whole
                        else _deciding(
                            rule, job, acceptable, reaching[path], environments
                        ),
                    )
                    for rule, line, acceptable in islice(found, room)
                )
        active.remove(path)

    for path, events in reaching.items():
        if events:
            visit(path)
    if len(problems) > _MAX_PROBLEMS:
        problems[_MAX_PROBLEMS:] = [Problem(_FOLDER, None, 1, "limit", _FIX["limit"])]
    return Report(tuple(jobs), tuple(problems))
