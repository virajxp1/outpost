"""Decide whether one repository is safe for Outpost. Reads only.

Rules A0 (public and owned), A1 (GitHub limits the App to outpost/*), A2
(harmless CI) and A4 (other apps). An answer that is missing, malformed or
incomplete counts as a failed rule.
"""

import asyncio
import json
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from threading import Lock
from typing import Annotated, Literal, Protocol
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from outpost.adapters.github_live import GRANTS as AGREED
from outpost.adapters.github_live import refuse_outpost
from outpost.adapters.github_reads import AppView, OwnerView, Unreadable
from outpost.features import repo_replies as gh
from outpost.features.workflows import Problem, check_workflows
from outpost.kernel.validation import HEX64

BRANCHES = "outpost-branches"
TAGS = "outpost-tags"
_ADMIN_ROLE = 5
_ACTIONS = "github-actions"
_THREADS = 6
_RECENT = 10


class Approvals(BaseModel):
    """What the owner confirmed in the core's settings. GitHub cannot show it."""

    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    repository_id: int = Field(gt=0)
    # A workflow path and the SHA-256 of each exact version the owner accepted.
    accepted_workflows: dict[
        str, list[Annotated[str, StringConstraints(pattern=f"^{HEX64}$")]]
    ] = Field(default_factory=dict)
    # For outpost/* branches, the app builds nothing or holds no real secret.
    confirmed_apps: dict[str, Literal["builds-off", "no-secrets"]] = Field(
        default_factory=dict
    )


@dataclass(frozen=True)
class Fault:
    rule: str
    what: str
    fix: str


@dataclass(frozen=True)
class Facts:
    """What the core needs later but cannot read, or must notice changing."""

    branch: str
    environments: frozenset[str]  # Those that admit the default branch alone.
    rulesets: Mapping[str, str]  # Each name and the digest of the App's view.


@dataclass(frozen=True)
class Result:
    repository: str
    branch: str | None
    commit: str | None
    faults: tuple[Fault, ...]
    notes: tuple[str, ...]
    facts: Facts | None = None

    @property
    def ready(self) -> bool:
        return not self.faults


class AppSource(Protocol):
    """The App's side. Its token opens only for the rulesets."""

    @property
    def app_id(self) -> int: ...

    def installation(self) -> object: ...

    def view(self, repository_id: int) -> AbstractContextManager[AppView]: ...


_READ_FIX = (
    "Check your GitHub login (gh auth status), then run this check again. "
    "It refuses anything it cannot read."
)


_RECENT_FIX = (
    "Open the commit on GitHub to see what set it. The check stops reading it once "
    "it is no longer among the last ten commits or updated pull requests."
)
_ACCEPTABLE = {
    "permissions": "extra permissions",
    "secret": "secrets",
    "environment": "environment",
}
_APP_FIX = (
    "Check app_id, installation_id and app.pem, then run this check again. If "
    "GitHub refuses the App's read of the rulesets, stop: rule A1 needs a new "
    "design."
)
_SEPARATE = (
    " If outpost serve uses this folder, make a separate App and folder for this "
    "check instead, because serve would stop working."
)


def _shown(text: str) -> str:
    """Names on GitHub are untrusted. Keep them on one readable line."""
    return text if text.isprintable() and len(text) <= 250 else ascii(text)[:250]


def _guarded(rule: str, faults: Iterable[Fault], fix: str = _READ_FIX) -> list[Fault]:
    """Keep faults found before an unreadable answer, then add that answer."""
    found: list[Fault] = []
    try:
        found.extend(faults)
    except Unreadable as error:
        found.append(_unreadable(rule, error, fix))
    return found


def _unreadable(rule: str, error: Unreadable, fix: str = _READ_FIX) -> Fault:
    return Fault(rule, _shown(str(error)), error.fix or fix)


# --- A0 -----------------------------------------------------------------------


def _identity(
    owner: OwnerView, repository: str, repo: gh.Repository, approvals: Approvals | None
) -> Iterator[Fault]:
    fault = partial(Fault, "A0")
    settings = f"https://github.com/{repository}/settings"
    if repo.full_name != repository:
        yield fault(
            "GitHub gave this repository another name",
            "Use its exact current OWNER/REPO in live.json.",
        )
    if approvals is None or approvals.repository_id != repo.id:
        yield fault(
            f"live.json does not confirm this repository's numeric ID, {repo.id}",
            "If this is the repository you mean, set repo_check.repository_id to "
            f"{repo.id} in live.json.",
        )
    if repo.private or repo.visibility != "public":
        yield fault(
            "The repository is not public",
            f"Make it public at {settings} or choose another repository.",
        )
    if repo.archived or repo.disabled:
        yield fault(
            "The repository is archived or disabled",
            f"Unarchive it at {settings} or choose another repository.",
        )
    if repo.fork:
        yield fault("The repository is a fork", "Choose a repository of your own.")
    if repo.owner.type != "User":
        yield fault(
            "The repository does not belong to a personal account",
            "Choose a repository of your personal account.",
        )
    if owner_read(owner, "user", gh.Account).id != repo.owner.id:
        yield fault(
            "Your GitHub CLI login does not own the repository",
            "Sign in as its owner with gh auth login.",
        )


# --- A1 -----------------------------------------------------------------------


def default_branch(branch: str) -> Iterator[Fault]:
    if branch.lower().startswith("outpost/"):
        yield Fault(
            "A1",
            "The default branch is one that Outpost may write to",
            "Rename it so that it does not start with outpost/.",
        )


def _kinds(name: str) -> list[str]:
    kinds = ["creation", "update", "deletion"]
    return [*kinds, "non_fast_forward"] if name == BRANCHES else kinds


def ruleset(name: str) -> dict[str, object]:
    """The exact ruleset the owner creates."""
    off = {"parameters": {"update_allows_fetch_and_merge": False}}
    kinds = [{"type": k} | (off if k == "update" else {}) for k in _kinds(name)]
    exclude = ["refs/heads/outpost/*"] if name == BRANCHES else []
    admin = {
        "actor_type": "RepositoryRole",
        "actor_id": _ADMIN_ROLE,
        "bypass_mode": "exempt",
    }
    return {
        "name": name,
        "target": "branch" if name == BRANCHES else "tag",
        "enforcement": "active",
        "bypass_actors": [admin],
        "conditions": {"ref_name": {"include": ["~ALL"], "exclude": exclude}},
        "rules": kinds,
    }


def _apply(repository: str, name: str, number: int | None = None) -> str:
    path = f"repos/{repository}/rulesets"
    method = "POST"
    if number is not None:
        method, path = "PUT", f"{path}/{number}"
    return (
        "Run the command below. Add any bot you rely on to push to bypass_actors "
        "first.\n"
        f"gh api --method {method} {path} --input - <<'JSON'\n"
        f"{json.dumps(ruleset(name), indent=2)}\nJSON"
    )


def bypass_fault(rule: gh.Ruleset) -> str | None:
    """Read the App's own state from the App's view. Never guess a missing one."""
    if rule.current_user_can_bypass is None:
        return "GitHub does not say whether the App can bypass it"
    if rule.current_user_can_bypass != "never":
        return "The App can bypass it"
    return None


def _ruleset_wrongs(rule: gh.Ruleset, name: str) -> Iterator[str]:
    wanted = ruleset(name)
    if rule.enforcement != "active":
        yield "It is not active"
    if rule.target != wanted["target"]:
        yield f"It does not target {wanted['target']} names"
    if rule.conditions != wanted["conditions"]:
        yield "It covers other names than it should"
    found = {item.type for item in rule.rules}
    for missing in sorted(set(_kinds(name)) - found):
        yield f"It lacks the {missing} rule"
    for item in rule.rules:
        # GitHub publishes the parameters as optional, but this one as required
        # within them. Anything but a plain false could allow a merge.
        if item.type == "update" and item.parameters is not None:
            if item.parameters.get("update_allows_fetch_and_merge") is not False:
                yield "Its update rule may allow fetch and merge"


def _named[V: (OwnerView, AppView)](
    view: V, repository: str, name: str
) -> gh.Ruleset | None:
    """Read one ruleset in full. The listing leaves out its rules."""
    path = f"repos/{repository}/rulesets"
    rows = _rows(view, path, gh.RulesetRow)
    numbers = [row.id for row in rows if row.name == name]
    if len(numbers) > 1:
        raise Unreadable(
            f"Two rulesets are named {name}",
            f"Delete one at https://github.com/{repository}/rules.",
        )
    if not numbers:
        return None
    rule = _read(view, f"{path}/{numbers[0]}", gh.Ruleset)
    if (rule.id, rule.name) != (numbers[0], name):
        raise Unreadable(f"Cannot read {path}/{numbers[0]} (another ruleset)")
    return rule


def app_rulesets(
    app: AppView,
    repository: str,
    repo_id: int,
    seen: dict[str, str],
    branch: str = "outpost/1",
) -> Iterator[Fault]:
    """Only the App can say what the App is allowed to do."""
    if app_read(app, f"repos/{repository}", gh.RepositoryId).id != repo_id:
        yield Fault(
            "A1",
            "The App and your login see different repositories",
            "Check the installation ID and repository in live.json.",
        )
    # One unreadable answer must not hide what the others show.
    for name in (BRANCHES, TAGS):
        yield from _guarded("A1", _app_ruleset(app, repository, name, seen), _APP_FIX)
    yield from _guarded("A1", _covering(app, repository, branch), _APP_FIX)


def _app_ruleset(
    app: AppView, repository: str, name: str, seen: dict[str, str]
) -> Iterator[Fault]:
    rule = _named(app, repository, name)
    if rule is None:
        yield Fault("A1", f"Ruleset {name} is missing", _apply(repository, name))
        return
    seen[name] = _digest(rule.model_dump_json().encode())
    if wrongs := list(_ruleset_wrongs(rule, name)):
        yield Fault(
            "A1",
            f"Ruleset {name} is wrong. {'. '.join(wrongs)}",
            _apply(repository, name, rule.id),
        )
    if bypass := bypass_fault(rule):
        yield Fault(
            "A1",
            f"Ruleset {name}: {bypass}",
            "Remove the Outpost App from the bypass list at "
            f"https://github.com/{repository}/rules/{rule.id}. If it is not "
            "there, stop: rule A1 needs a new design before Outpost can run.",
        )


def _covering(app: AppView, repository: str, branch: str) -> Iterator[Fault]:
    path = f"repos/{repository}/rules/branches/{quote(branch, safe='')}"
    blocking = {item.ruleset_id for item in _rows(app, path, gh.BranchRule)}
    for number in sorted(blocking):
        yield Fault(
            "A1",
            f"Ruleset {number} also covers {branch}",
            "Exclude refs/heads/outpost/* from it at "
            f"https://github.com/{repository}/rules/{number}.",
        )


def _owner_side(
    owner: OwnerView,
    repository: str,
    app_id: int,
    seen: Mapping[str, str],
    notes: list[str],
) -> Iterator[Fault]:
    for name in (BRANCHES, TAGS):
        actors = _bypass_actors(owner, repository, app_id, name, seen, notes)
        yield from _guarded("A1", actors)


def _bypass_actors(
    owner: OwnerView,
    repository: str,
    app_id: int,
    name: str,
    seen: Mapping[str, str],
    notes: list[str],
) -> Iterator[Fault]:
    """GitHub leaves this list out of the App's view. Missing is not empty."""
    rule = _named(owner, repository, name)
    if rule is None:
        if name in seen:
            raise Unreadable(f"Your login does not see ruleset {name}")
        return  # The App's view already reports it.
    if rule.bypass_actors is None:
        raise Unreadable(f"GitHub hides the bypass list of ruleset {name}")
    actors = [
        (item.actor_type, item.actor_id, item.bypass_mode)
        for item in rule.bypass_actors
    ]
    admin = ("RepositoryRole", _ADMIN_ROLE, "exempt")
    others = [item for item in actors if item != admin]
    if admin not in actors or not all(
        kind == "Integration"
        and number is not None
        and number != app_id
        and mode == "exempt"
        for kind, number, mode in others
    ):
        yield Fault(
            "A1",
            f"Ruleset {name} exempts the wrong actors",
            "Exempt the Repository admin role and, if you need them, other "
            "apps. Set each to exempt. Never list the Outpost App, another role, "
            "a person or deploy keys. Change the list at "
            f"https://github.com/{repository}/rules/{rule.id}.",
        )
    elif others:
        notes.append(
            f"Apps exempt from ruleset {name}: {len(others)}. "
            f"See https://github.com/{repository}/rules/{rule.id}"
        )


def _installation(source: AppSource, account: int) -> Iterator[Fault]:
    fault = partial(Fault, "A1")
    found = gh.parse(gh.Installation, source.installation(), "the App's installation")
    if found.app_id != source.app_id or found.account.id != account:
        yield fault(
            "The installation belongs to another App or account",
            "Correct app_id and installation_id in live.json.",
        )
    if found.suspended_at is not None:
        yield fault(
            "The App's installation is suspended",
            "Unsuspend it at https://github.com/settings/installations.",
        )
    if found.repository_selection != "selected":
        yield fault(
            "The App can reach all of your repositories",
            "Choose Only select repositories at "
            "https://github.com/settings/installations.",
        )
    if found.permissions != AGREED:
        excess = sorted(
            name
            for name, level in found.permissions.items()
            if AGREED.get(name) not in (level, "write")
        )
        missing = sorted(
            name
            for name, level in AGREED.items()
            if found.permissions.get(name) not in (level, "write")
        )
        detail = [f"too much: {', '.join(excess)}"] if excess else []
        detail += [f"missing: {', '.join(missing)}"] if missing else []
        yield fault(
            f"The App has other permissions than agreed ({'; '.join(detail)})",
            "In the App's settings allow Contents and Pull requests read and write, "
            "Metadata, Checks, Commit statuses and Deployments read-only and "
            "nothing else. Then accept the change on the installation.",
        )


def _app_side(
    source: AppSource, repository: str, repo_id: int, seen: dict[str, str]
) -> Iterator[Fault]:
    with source.view(repo_id) as app:
        yield from app_rulesets(app, repository, repo_id, seen)


# --- A2 -----------------------------------------------------------------------


@dataclass(frozen=True)
class Revision:
    """Every workflow file of one commit. Build it only from complete reads."""

    files: Mapping[str, bytes]


Accepted = Mapping[str, Sequence[str]]
type View = OwnerView | AppView


def _digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def _workflow_faults(
    label: str,
    files: Mapping[str, bytes],
    environments: frozenset[str] | None,
    accepted: Accepted,
    starts: frozenset[str] | None = None,
    remedy: Callable[[Problem], str] = lambda problem: problem.fix,
) -> Iterator[Fault]:
    """Judge one commit. Pass None for environments that could not be read."""
    at_tag = starts is not None
    asked: set[str] = set()
    problems = check_workflows(files, environments or frozenset(), starts).problems
    # Correcting these edits the file, which would make an accepted hash stale.
    to_edit = {
        problem.file
        for problem in problems
        if not (at_tag or problem.acceptable or problem.environment)
    }
    for problem in problems:
        if problem.environment and environments is None:
            continue  # The failed read already refuses. This may be no fault.
        what, fix = _place(label, problem), remedy(problem)
        if problem.environment and not problem.acceptable:
            fix = (
                f'Limit the environment "{_shown(problem.environment)}" to the '
                "default branch: in the repository settings under Environments, "
                f"create it if it is missing. Or do this: {fix}"
            )
        # Nobody can correct a file at a tag, so its exact bytes may be accepted.
        if problem.acceptable or (at_tag and problem.file in files):
            digest = _digest(files[problem.file])
            if digest in accepted.get(problem.file, ()):
                continue
            if problem.file in accepted:
                what += " You accepted another version of this file."
            if problem.remote or (at_tag and problem.job):
                fix += " A stolen Outpost token could also start this job."
            if problem.file not in asked:
                asked.add(problem.file)
                fix += _offer(problem.file, digest, final=problem.file not in to_edit)
        yield Fault("A2", what, fix)


def _offer(path: str, digest: str, *, final: bool) -> str:
    if not final:
        return " To accept it instead, correct this file's other problems first."
    return (
        f' Or read the file and accept it: in live.json add "{digest}" to '
        f"the list repo_check.accepted_workflows {json.dumps(path)}."
    )


def _place(label: str, problem: Problem) -> str:
    job = f", job {problem.job}" if problem.job else ""
    kind = _ACCEPTABLE[problem.rule] if problem.acceptable else problem.rule
    return f"{problem.file} line {problem.line}{job} on {label}: unsafe {kind}."


def _revisions(
    revisions: Mapping[str, Revision | None],
    environments: frozenset[str],
    accepted: Accepted,
) -> tuple[Fault, ...]:
    faults: list[Fault] = []
    checked: list[Mapping[str, bytes]] = []
    for label, revision in revisions.items():
        if revision is None:
            faults.append(
                Fault("A2", f"Cannot read every workflow on {label}.", _READ_FIX)
            )
        elif revision.files not in checked:
            # Most tasks change no workflow, so do not repeat a slow check.
            checked.append(revision.files)
            faults += _workflow_faults(label, revision.files, environments, accepted)
    return tuple(faults)


async def check_change(
    *,
    default: Revision | None,
    candidate: Revision | None,
    merged: Revision | None,
    environments: frozenset[str],
    accepted: Accepted,
) -> tuple[Fault, ...]:
    """Apply A2 to a change before it is pushed. Pass None for a failed read.

    A push runs the candidate's workflows and a pull request runs the merge
    result's, which can be unsafe when both sides are safe. Hostile files can
    take 20 seconds each, so this never blocks the event loop.
    """
    revisions = {"default": default, "candidate": candidate, "merge result": merged}
    return await asyncio.to_thread(_revisions, revisions, environments, accepted)


def _workflow_entries(view: View, repository: str, commit: str) -> gh.Entries:
    """List the workflow folder. An absent folder is an answer, not a failure."""
    entries: gh.Entries = []
    sha = commit
    for name in (".github", "workflows", None):
        path = f"repos/{repository}/git/trees/{sha}"
        tree = _read(view, path, gh.Tree)
        # GitHub answers a commit ID with the commit's own tree.
        if tree.truncated:
            raise Unreadable(
                f"{path} is too large for GitHub to list whole",
                "Move files out of that folder.",
            )
        if sha != commit and tree.sha != sha:
            raise Unreadable(f"Cannot read {path} (incomplete)")
        entries = tree.tree
        if name is None:
            break
        found = [item for item in entries if item.path == name]
        if not found:
            return []
        if len(found) > 1 or found[0].type != "tree":
            raise Unreadable(
                f"Cannot read {path} ({name} is not a folder)",
                f"Make {name} a normal folder or remove it.",
            )
        sha = found[0].sha
    return entries


def read_revision(
    view: View, repository: str, commit: str, *, at_tag: bool = False
) -> Revision:
    entries = _workflow_entries(view, repository, commit)
    if at_tag:  # GitHub ignores everything else, and nobody can remove it there.
        entries = [e for e in entries if e.path.endswith((".yml", ".yaml"))]
    sizes = [item.size or 0 for item in entries]
    if len(entries) > 100 or sum(sizes) > 2 * 1024 * 1024:
        raise Unreadable(
            "The workflow folder is over 100 files or 2 MiB",
            "Remove files from .github/workflows until it is within both limits.",
        )
    files: dict[str, bytes] = {}
    for item in entries:
        path = f".github/workflows/{item.path}"
        if item.type != "blob" or item.mode not in ("100644", "100755"):
            raise Unreadable(
                f"{_shown(path)} is not a regular file",
                "Replace it with a regular file or remove it.",
            )
        blob = f"repos/{repository}/git/blobs/{item.sha}"
        files[path] = _read(view, blob, gh.Blob).data(item.sha, blob)
    return Revision(files)


def _limited_environments(
    owner: OwnerView, repository: str, branch: str, limited: set[str]
) -> Iterator[Fault]:
    """Collect environments open to the default branch alone."""
    root = f"repos/{repository}/environments"
    for item in _counted(owner, root, gh.Environments):
        path = f"{root}/{quote(item.name, safe='')}"
        policy = item.deployment_branch_policy
        if policy is not None and policy.custom_branch_policies:
            rows = _counted(owner, f"{path}/deployment-branch-policies", gh.Policies)
            if [(row.type, row.name) for row in rows] == [("branch", branch)]:
                limited.add(item.name)
        if item.name in limited:
            continue
        if _counted(owner, f"{path}/secrets", gh.Secrets):
            yield Fault(
                "A2",
                f"Environment {_shown(item.name)} holds secrets and is open to "
                "other branches",
                "Under Deployment branches and tags choose Selected branches and "
                f"tags and allow only the branch {_shown(branch)}, at "
                f"https://github.com/{repository}/settings/environments. That limit "
                "stops jobs that run on a release or tag. Start those by hand from "
                "the default branch instead.",
            )


def _repository_secrets(owner: OwnerView, repository: str) -> Iterator[Fault]:
    for kind in ("actions", "dependabot", "codespaces"):
        rows = _counted(owner, f"repos/{repository}/{kind}/secrets", gh.Secrets)
        if rows:
            names = ", ".join(sorted(_shown(row.name) for row in rows))
            # Only Actions can read a secret from an environment.
            move = (
                " or move each into an environment limited to the default branch"
                if kind == "actions"
                else ""
            )
            yield Fault(
                "A2",
                f"Repository-level {kind} secrets: {names}",
                f"Delete them{move}, at "
                f"https://github.com/{repository}/settings/secrets/{kind}.",
            )


def _all_revisions(
    owner: OwnerView, repository: str, tips: Mapping[str, str], *, at_tag: bool = False
) -> dict[str, Revision | Unreadable]:
    """Read the workflows at every tip. One bad tip must not hide the others."""

    def read(commit: str) -> Revision | Unreadable:
        try:
            return read_revision(owner, repository, commit, at_tag=at_tag)
        except Unreadable as error:
            return error

    commits = sorted(set(tips.values()))
    found = dict(zip(commits, _parallel(read, commits), strict=True))
    return {name: found[tips[name]] for name in sorted(tips)}


def _ci(
    owner: OwnerView,
    repository: str,
    branch: str,
    branches: Mapping[str, Revision | Unreadable],
    tags: Mapping[str, Revision | Unreadable],
    accepted: Accepted,
    limited: set[str],
) -> Iterator[Fault]:
    try:
        yield from _limited_environments(owner, repository, branch, limited)
        environments = frozenset(limited)
    except Unreadable as error:
        environments = None
        yield _unreadable("A2", error)
    default = branches[branch]
    known = None
    if isinstance(default, Unreadable):
        yield _unreadable("A2", default)
    else:
        known = default.files
        found = [*_workflow_faults(_shown(branch), known, environments, accepted)]
        yield from found
        if found:
            known = None  # Name every other place that holds the same files.
    # A stolen token could start these by pointing an outpost/ branch at them.
    others = {name: found for name, found in branches.items() if name != branch}
    yield from _elsewhere("branch", others, known, environments, accepted)
    # It could also publish a release at any tag, which runs that tag's files.
    yield from _elsewhere("tag", tags, known, environments, accepted)


def _broken_fix(kind: Literal["branch", "tag"], error: Unreadable) -> str:
    """Advise deletion only when reading again cannot help."""
    if error.fix is None:
        return _READ_FIX
    if kind == "tag":
        return "Nobody can correct the files at a tag, so delete the tag."
    return f"{error.fix} Or delete the branch."


def _elsewhere(
    kind: Literal["branch", "tag"],
    revisions: Mapping[str, Revision | Unreadable],
    known: Mapping[str, bytes] | None,
    environments: frozenset[str] | None,
    accepted: Accepted,
) -> Iterator[Fault]:
    """Check other branches or tags, once for all that hold the same files.

    `known` holds files that need no second check.
    """
    groups: list[tuple[Mapping[str, bytes], list[str]]] = []
    for name, revision in revisions.items():
        if isinstance(revision, Unreadable):
            what = f"{kind.capitalize()} {_shown(name)}: {_shown(str(revision))}"
            yield Fault("A2", what, _broken_fix(kind, revision))
            continue
        if revision.files == known:
            continue
        for files, names in groups:
            if files == revision.files:
                names.append(_shown(name))
                break
        else:
            groups.append((revision.files, [_shown(name)]))

    def remedy(problem: Problem) -> str:
        if kind == "tag":
            return "Delete each named tag. The files at a tag cannot be corrected."
        return f"Delete each named branch or correct the file there. {problem.fix}"

    plural = "es" if kind == "branch" else "s"
    starts = frozenset({"release"}) if kind == "tag" else None
    for files, names in groups:
        label = f"{kind}{plural if len(names) > 1 else ''} {', '.join(names)}"
        yield from _workflow_faults(
            label, files, environments, accepted, starts, remedy
        )


# --- A4 -----------------------------------------------------------------------


def _runners(owner: OwnerView, repository: str) -> Iterator[Fault]:
    # A runner can carry any label, even ubuntu-latest, so files cannot show it.
    if _counted(owner, f"repos/{repository}/actions/runners", gh.Runners):
        yield Fault(
            "A4",
            "The repository has a self-hosted runner",
            f"Remove it at https://github.com/{repository}/settings/actions/runners.",
        )


def _seen_on(
    owner: OwnerView, repository: str, app_id: int, commit: str
) -> tuple[set[str], list[Fault]]:
    """Name who acts on one commit. A read that fails must not hide the others."""
    root = f"repos/{repository}/commits/{commit}"
    seen: set[str] = set()

    def suites() -> Iterator[Fault]:
        for suite in _counted(owner, f"{root}/check-suites", gh.CheckSuites):
            if suite.app is None:
                yield Fault(
                    "A4", f"A check on commit {commit} names no app", _RECENT_FIX
                )
            elif suite.app.id != app_id:
                seen.add(suite.app.slug)

    def statuses() -> Iterator[Fault]:
        for status in _rows(owner, f"{root}/statuses", gh.Status):
            if status.creator is None:
                what = f"A status on commit {commit} names no creator"
                yield Fault("A4", what, _RECENT_FIX)
            else:
                seen.add(_actor(status.creator))

    # Many nameless entries on one commit are one thing to fix.
    faults = _guarded("A4", suites()) + _guarded("A4", statuses())
    return seen, list(dict.fromkeys(faults))


def _actor(creator: gh.Account) -> str:
    """Name an app by its slug and a person by @login, which no slug can match."""
    if creator.type == "Bot":
        return creator.login.removesuffix("[bot]")
    return f"@{creator.login}"


def _apps(
    owner: OwnerView, repository: str, app_id: int, approvals: Approvals
) -> Iterator[Fault]:
    root = f"repos/{repository}"
    recent = f"per_page={_RECENT}"
    commits = owner_read(owner, f"{root}/commits?{recent}", gh.Commits).root
    query = f"state=all&sort=updated&direction=desc&{recent}"
    pulls = owner_read(owner, f"{root}/pulls?{query}", gh.Pulls).root
    tips = {item.sha for item in commits} | {item.head.sha for item in pulls}
    seen: set[str] = set()
    read = partial(_seen_on, owner, repository, app_id)
    for found, faults in _parallel(read, sorted(tips)):
        seen |= found
        yield from faults
    deployments = owner_read(owner, f"{root}/deployments?per_page=100", gh.Deployments)
    for item in deployments.root:
        # Render's deployments name the owner as creator, so prefer the app.
        app = item.performed_via_github_app
        if app is not None and app.id == app_id:
            continue
        if app is not None:
            seen.add(app.slug)
        elif item.creator is not None:
            seen.add(_actor(item.creator))
        else:
            yield Fault(
                "A4",
                f"Deployment {item.id} names no creator",
                "Mark this deployment inactive, then delete it with gh api --method "
                f"DELETE {root}/deployments/{item.id}",
            )
    for name in sorted(seen - {_ACTIONS} - approvals.confirmed_apps.keys()):
        yield Fault(
            "A4",
            f"{_shown(name)} acts on this repository and is not confirmed",
            "Turn off its builds for outpost/* branches or make sure they hold no "
            "real secret. Then in live.json set repo_check.confirmed_apps "
            f'{json.dumps(name)} to "builds-off" or "no-secrets".',
        )


def _listed(owner: OwnerView, repository: str) -> Iterator[str]:
    """List what only the owner can judge."""
    root = f"repos/{repository}"
    people = _rows(owner, f"{root}/collaborators", gh.Account)
    names = sorted(_shown(item.login) for item in people)
    yield f"People with access: {', '.join(names)}"
    settings = f"https://github.com/{repository}/settings"
    for item in _rows(owner, f"{root}/invitations", gh.Invitation):
        if not item.expired:
            name = _shown(item.invitee.login) if item.invitee else "an unnamed person"
            level = _shown(item.permissions)
            yield f"Open invitation ({level}) for {name}: {settings}/access"
    for key in _rows(owner, f"{root}/keys", gh.DeployKey):
        if not key.read_only:
            yield (
                f"Deploy key with write access: {_shown(key.title)}. "
                f"See {settings}/keys"
            )
    for hook in sorted(_rows(owner, f"{root}/hooks", gh.Hook), key=lambda h: h.id):
        # Its address can hold a secret, so link to the settings page instead.
        state = "active" if hook.active else "inactive"
        yield (
            f"Webhook ({state}): https://github.com/{repository}/settings/hooks/"
            f"{hook.id}"
        )


def _differing(
    revisions: Mapping[str, Revision | Unreadable], branch: str
) -> Iterator[str]:
    default = revisions[branch]
    if isinstance(default, Unreadable):
        return
    for name, revision in revisions.items():
        if isinstance(revision, Revision):
            for path, data in sorted(revision.files.items()):
                if default.files.get(path) != data:
                    yield (
                        f"Workflow on {_shown(name)} that differs from "
                        f"{_shown(branch)}: {_shown(path)}"
                    )


# --- Reads --------------------------------------------------------------------


def _read[M: BaseModel](view: OwnerView | AppView, path: str, model: type[M]) -> M:
    return gh.parse(model, view.get(path), path.split("?")[0])


def owner_read[M: BaseModel](view: OwnerView, path: str, model: type[M]) -> M:
    return _read(view, path, model)


def app_read[M: BaseModel](view: AppView, path: str, model: type[M]) -> M:
    return _read(view, path, model)


def _remembering(owner: OwnerView) -> OwnerView:
    """Read each Git object once. Its ID fixes its content."""
    objects: dict[str, object] = {}
    locks: dict[str, Lock] = {}

    def get(path: str) -> object:
        if "/git/" not in path:
            return owner.get(path)
        # Threads that want the same object wait for the first one to read it.
        with locks.setdefault(path, Lock()):
            if path not in objects:
                objects[path] = owner.get(path)
            return objects[path]

    return OwnerView(get)


_PAGE = 100
_MAX_PAGES = 5


def _pages(view: OwnerView | AppView, path: str) -> Iterator[object]:
    for page in range(1, _MAX_PAGES + 1):
        yield view.get(f"{path}?per_page={_PAGE}&page={page}")
    limit = _PAGE * _MAX_PAGES
    raise Unreadable(
        f"Cannot read {path} ({limit} entries or more)",
        _RECENT_FIX
        if "/commits/" in path
        else f"Delete those you no longer need until fewer than {limit} remain.",
    )


def _rows[M: BaseModel](
    view: OwnerView | AppView, path: str, model: type[M]
) -> list[M]:
    """Read a plain list to its end."""
    rows: list[M] = []
    for reply in _pages(view, path):
        found = gh.parse_rows(model, reply, path)
        rows += found
        # The App's transport refuses a list with a second page.
        if len(found) < _PAGE or isinstance(view, AppView):
            break
    return rows


def _counted[M: BaseModel](
    view: OwnerView, path: str, model: type[gh.Counted[M]]
) -> list[M]:
    """Read a list that states its own length, and require that length."""
    rows: list[M] = []
    for reply in _pages(view, path):
        page = gh.parse(model, reply, path)
        rows += page.rows
        if len(rows) == page.total_count:
            break
        if len(page.rows) != _PAGE:
            raise Unreadable(f"Cannot read {path} (incomplete list)")
    return rows


def _parallel[T](work: Callable[[str], T], items: list[str]) -> list[T]:
    with ThreadPoolExecutor(_THREADS) as pool:
        return list(pool.map(work, items))


# --- The check ----------------------------------------------------------------


class _Faults(list[Fault]):
    """Collects faults. Reports each before it reads on, in case that crashes."""

    def __init__(self, on_fault: Callable[[], None]) -> None:
        super().__init__()
        self._on_fault = on_fault

    def add(self, rule: str, items: Iterable[Fault], fix: str = _READ_FIX) -> None:
        def reported() -> Iterator[Fault]:
            for item in items:
                self._on_fault()
                yield item

        if faults := _guarded(rule, reported(), fix):
            self._on_fault()  # They may end with an unreadable answer.
            self += faults


def _tags(
    view: OwnerView, repository: str, faults: _Faults
) -> dict[str, Revision | Unreadable]:
    try:
        rows = _rows(view, f"repos/{repository}/tags", gh.Branch)
        commits = {item.name: item.commit.sha for item in rows}
        return _all_revisions(view, repository, commits, at_tag=True)
    except Unreadable as error:
        faults.add("A2", [_unreadable("A2", error)])
        return {}


def check_repository(
    repository: str,
    listed: str,
    approvals: Approvals | None,
    owner: OwnerView,
    source: AppSource,
    on_fault: Callable[[], None] = lambda: None,
) -> Result:
    """Check every rule once. `listed` is the repository in the core's settings.

    Call on_fault as soon as a rule fails, so a crash later cannot hide it.
    """

    def refused(*faults: Fault) -> Result:
        on_fault()
        return Result(repository, None, None, faults, ())

    try:
        refuse_outpost(repository)
    except ValueError as error:
        return refused(Fault("A0", str(error), "Choose another repository."))
    if repository != listed:
        return refused(
            Fault(
                "A0",
                "The core's settings do not list this repository",
                f'Set "repository" to "{repository}" in live.json.' + _SEPARATE,
            )
        )
    root = f"repos/{repository}"
    try:
        repo = owner_read(owner, root, gh.Repository)
        branches = _rows(owner, f"{root}/branches", gh.Branch)
        tips = {item.name: item.commit.sha for item in branches}
        tip = tips.get(repo.default_branch)
        if not branches:
            raise Unreadable(
                "The repository has no branches",
                "Push a first commit to its default branch.",
            )
        if tip is None:
            raise Unreadable("GitHub does not list the default branch")
    except Unreadable as error:
        unchecked = Fault("A1, A2, A4", "Not checked", "Fix A0 first.")
        fix = error.fix or _READ_FIX
        return refused(Fault("A0", _shown(str(error)), fix), unchecked)
    known = approvals or Approvals(repository_id=repo.id)
    notes: list[str] = []
    branch = repo.default_branch
    faults = _Faults(on_fault)
    faults.add("A0", _identity(owner, repository, repo, approvals))
    faults.add("A1", default_branch(branch))
    faults.add("A1", _installation(source, repo.owner.id), _APP_FIX)
    seen: dict[str, str] = {}  # Rulesets that the App can read.
    faults.add("A1", _app_side(source, repository, repo.id, seen), _APP_FIX)
    faults.add("A1", _owner_side(owner, repository, source.app_id, seen, notes))
    faults.add("A2", _repository_secrets(owner, repository))
    objects = _remembering(owner)
    revisions = _all_revisions(objects, repository, tips)
    tags = _tags(objects, repository, faults)
    accepted = known.accepted_workflows
    limited: set[str] = set()
    ci = _ci(owner, repository, branch, revisions, tags, accepted, limited)
    faults.add("A2", ci)
    faults.add("A4", _runners(owner, repository))
    faults.add("A4", _apps(owner, repository, source.app_id, known))
    try:
        notes.extend(_listed(owner, repository))
    except Unreadable as error:
        faults.add("A4", [_unreadable("A4", error)])
    notes.extend(_differing(revisions, branch))
    # Both views can show the same fault.
    unique = tuple(dict.fromkeys(faults))
    facts = Facts(branch, frozenset(limited), seen)
    return Result(repository, branch, tip, unique, tuple(notes), facts)


def report(result: Result) -> Generator[str]:
    """Lines for the owner. Holds names and links, never a secret value."""
    where = ""
    if result.branch is not None and result.commit is not None:
        where = f" at {_shown(result.branch)} {result.commit}"
    count = len(result.faults)
    verdict = "READY" if result.ready else f"REFUSED ({count} to fix)"
    yield f"{verdict} {result.repository}{where}"
    for number, fault in enumerate(result.faults, 1):
        yield f"\n{number}. [{fault.rule}] {fault.what}"
        first, *rest = fault.fix.split("\n")
        yield f"   Fix: {first}"
        yield from rest
    if result.notes:
        yield "\nFor you to judge:"
        yield from (f"- {note}" for note in result.notes)
