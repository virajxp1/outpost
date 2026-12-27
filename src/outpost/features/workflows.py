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
    "in capitals.",
    "environment": "Remove the job environment.",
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


@dataclass(frozen=True)
class Report:
    jobs: tuple[tuple[str, str], ...]
    problems: tuple[Problem, ...]


def _excluded_push(config: Node) -> bool:
    fields = config.fields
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


def _permission_lines(node: Node) -> Iterator[int]:
    if not node.mapping:
        yield node.line
    for key, value in node.fields.items():
        if key != "contents" or value.text not in ("read", "none"):
            yield value.line


def _rules(job: Node, inherited: list[int] | None) -> Iterator[tuple[str, int]]:
    fields = job.fields
    if not fields:
        yield "shape", job.line
    for key, value in fields.items():
        if key not in _JOB:
            yield "shape", value.line
    if own := fields.get("permissions"):
        inherited = list(_permission_lines(own))
    for line in [job.line] if inherited is None else inherited:
        yield "permissions", line
    for line in _secret_lines(job):
        yield "secret", line
    if "environment" in fields:
        yield "environment", fields["environment"].line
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


def check_workflows(files: Mapping[str, bytes]) -> Report:
    """Supply repo-relative paths and committed bytes. Any problem blocks."""
    jobs: list[tuple[str, str]] = []
    problems: list[Problem] = []
    if len(files) > 100 or sum(map(len, files.values())) > 2 * 1024 * 1024:
        return Report((), (Problem(_FOLDER, None, 1, "limit", _FIX["limit"]),))
    roots = _parse_files(files, problems)
    return _inspect(roots, jobs, problems)


def _inspect(
    roots: dict[str, Node], jobs: list[tuple[str, str]], problems: list[Problem]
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
        shared = list(dict.fromkeys(_triggers(root)))
        permissions = root.fields.get("permissions")
        inherited = (
            list(dict.fromkeys(_permission_lines(permissions))) if permissions else None
        )

        for name, job in root.fields["jobs"].fields.items():
            valid = bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,99}", name))
            label = name if valid else "<invalid>"
            jobs.append((path, label))
            reasons = [] if valid else [("shape", job.line)]
            if call := job.fields.get("uses"):
                target = _target(call, callable_paths, active)
                if target is None:
                    reasons.append(("call", call.line))
                else:
                    visit(target)
            # A full report stops the scan, not just the output.
            if room := max(0, _MAX_PROBLEMS + 1 - len(problems)):
                found = dict.fromkeys(chain(shared, _rules(job, inherited), reasons))
                problems.extend(
                    Problem(path, label, line, rule, _FIX[rule])
                    for rule, line in islice(found, room)
                )
        active.remove(path)

    for path, root in roots.items():
        if any(
            name not in _EXCLUDED and not (name == "push" and _excluded_push(config))
            for name, config in _events(root).items()
        ):
            visit(path)
    if len(problems) > _MAX_PROBLEMS:
        problems[_MAX_PROBLEMS:] = [Problem(_FOLDER, None, 1, "limit", _FIX["limit"])]
    return Report(tuple(jobs), tuple(problems))
