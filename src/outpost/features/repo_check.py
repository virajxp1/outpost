"""Decide whether one repository is safe for Outpost. Reads only.

Rules A0 (public and owned), A1 (GitHub limits the App to outpost/*), A2
(harmless CI) and A4 (other apps). An answer that is missing, malformed or
incomplete counts as a failed rule.
"""

import asyncio
import json
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from typing import Annotated, Literal, Protocol
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from outpost.adapters.github_live import refuse_outpost
from outpost.adapters.github_reads import AppView, OwnerView, Unreadable
from outpost.features import repo_replies as gh
from outpost.features.workflows import Problem, check_workflows
from outpost.kernel.validation import HEX64

BRANCHES = "outpost-branches"
TAGS = "outpost-tags"
# Also what the App may hold once its tokens are split by operation.
AGREED = {
    "contents": "write",
    "pull_requests": "write",
    "metadata": "read",
    "checks": "read",
    "statuses": "read",
    "deployments": "read",
}
_ADMIN_ROLE = 5
_ACTIONS = "github-actions"
_THREADS = 6
_RECENT = 10


class Approvals(BaseModel):
    """What the owner confirmed in the core's settings. GitHub cannot show it."""

    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    repository_id: int = Field(gt=0)
    # A workflow path and the SHA-256 of the exact file the owner accepted.
    accepted_workflows: dict[
        str, Annotated[str, StringConstraints(pattern=f"^{HEX64}$")]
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
class Result:
    repository: str
    branch: str | None
    commit: str | None
    faults: tuple[Fault, ...]
    notes: tuple[str, ...]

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


def _shown(text: str) -> str:
    """Names on GitHub are untrusted. Keep them on one readable line."""
    return text if text.isprintable() and len(text) <= 250 else ascii(text)[:250]


def _guarded(rule: str, faults: Iterable[Fault], fix: str = _READ_FIX) -> list[Fault]:
    """Keep faults found before an unreadable answer, then add that answer."""
    found: list[Fault] = []
    try:
        found.extend(faults)
    except Unreadable as error:
        found.append(Fault(rule, _shown(str(error)), fix))
    return found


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


def ruleset(name: str) -> dict[str, object]:
    """The exact ruleset the owner creates."""
    kinds: list[dict[str, object]] = [
        {"type": "creation"},
        {"type": "update", "parameters": {"update_allows_fetch_and_merge": False}},
        {"type": "deletion"},
    ]
    exclude: list[str] = []
    if name == BRANCHES:
        kinds.append({"type": "non_fast_forward"})
        exclude.append("refs/heads/outpost/*")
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
    required = {"creation", "update", "deletion"}
    if name == BRANCHES:
        required.add("non_fast_forward")
    for missing in sorted(required - found):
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
    rows = _rows(view, path, gh.RulesetRow, "includes_parents=true")
    numbers = [row.id for row in rows if row.name == name]
    if len(numbers) > 1:
        raise Unreadable(f"Two rulesets are named {name}. Delete one")
    if not numbers:
        return None
    rule = _read(view, f"{path}/{numbers[0]}", gh.Ruleset)
    if (rule.id, rule.name) != (numbers[0], name):
        raise Unreadable(f"Cannot read {path}/{numbers[0]} (another ruleset)")
    return rule


def _app_rulesets(
    app: AppView, repository: str, repo_id: int, seen: set[str]
) -> Iterator[Fault]:
    """Only the App can say what the App is allowed to do."""
    if app_read(app, f"repos/{repository}", gh.RepositoryId).id != repo_id:
        yield Fault(
            "A1",
            "The App and your login see different repositories",
            "Check the installation ID and repository in live.json.",
        )
    for name in (BRANCHES, TAGS):
        rule = _named(app, repository, name)
        if rule is None:
            yield Fault("A1", f"Ruleset {name} is missing", _apply(repository, name))
            continue
        seen.add(name)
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
                "Remove the Outpost App from the ruleset's bypass list. If it is not "
                "there, stop: rule A1 needs a new design before Outpost can run.",
            )
    branch = "outpost/1"
    path = f"repos/{repository}/rules/branches/{quote(branch, safe='')}"
    blocking = {item.ruleset_id for item in _rows(app, path, gh.BranchRule)}
    for number in sorted(blocking):
        yield Fault(
            "A1",
            f"Ruleset {number} also covers {branch}",
            "Exclude refs/heads/outpost/* from it at "
            f"https://github.com/{repository}/rules/{number}.",
        )


def _bypass_actors(
    owner: OwnerView, repository: str, app_id: int, seen: set[str]
) -> Iterator[Fault]:
    """GitHub leaves this list out of the App's view. Missing is not empty."""
    for name in (BRANCHES, TAGS):
        rule = _named(owner, repository, name)
        if rule is None:
            if name in seen:
                raise Unreadable(f"Your login does not see ruleset {name}")
            continue  # The App's view already reports it.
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
                "a person or deploy keys.",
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
    source: AppSource, repository: str, repo_id: int, seen: set[str]
) -> Iterator[Fault]:
    with source.view(repo_id) as app:
        yield from _app_rulesets(app, repository, repo_id, seen)


# --- A2 -----------------------------------------------------------------------


@dataclass(frozen=True)
class Revision:
    """Every workflow file of one commit. Build it only from complete reads."""

    files: Mapping[str, bytes]


def _digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def _workflow_faults(
    label: str,
    files: Mapping[str, bytes],
    environments: frozenset[str],
    accepted: Mapping[str, str],
) -> Iterator[Fault]:
    asked: set[str] = set()
    for problem in check_workflows(files, environments).problems:
        if not problem.acceptable:
            yield Fault("A2", _place(label, problem), problem.fix)
            continue
        digest = _digest(files[problem.file])
        if accepted.get(problem.file) == digest:
            continue
        known = problem.file in accepted
        entry = (
            ""
            if problem.file in asked
            else (
                f" Or read the file and accept it: in live.json set "
                f"repo_check.accepted_workflows {json.dumps(problem.file)} to "
                f'"{digest}".'
            )
        )
        asked.add(problem.file)
        yield Fault(
            "A2",
            _place(label, problem)
            + (" The file changed since you accepted it." if known else ""),
            problem.fix + entry,
        )


def _place(label: str, problem: Problem) -> str:
    job = f", job {problem.job}" if problem.job else ""
    kind = "write access or secrets" if problem.acceptable else problem.rule
    return f"{problem.file} line {problem.line}{job} on {label}: unsafe {kind}."


def _revisions(
    revisions: Mapping[str, Revision | None],
    environments: frozenset[str],
    accepted: Mapping[str, str],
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
    accepted: Mapping[str, str],
) -> tuple[Fault, ...]:
    """Apply A2 to a change before it is pushed. Pass None for a failed read.

    A push runs the candidate's workflows and a pull request runs the merge
    result's, which can be unsafe when both sides are safe. Hostile files can
    take 20 seconds each, so this never blocks the event loop.
    """
    revisions = {"default": default, "candidate": candidate, "merge result": merged}
    return await asyncio.to_thread(_revisions, revisions, environments, accepted)


def _workflow_entries(owner: OwnerView, repository: str, commit: str) -> gh.Entries:
    """List the workflow folder. An absent folder is an answer, not a failure."""
    entries: gh.Entries = []
    sha = commit
    for name in (".github", "workflows", None):
        path = f"repos/{repository}/git/trees/{sha}"
        tree = owner_read(owner, path, gh.Tree)
        # GitHub answers a commit ID with the commit's own tree.
        if tree.truncated or (sha != commit and tree.sha != sha):
            raise Unreadable(f"Cannot read {path} (incomplete)")
        entries = tree.tree
        if name is None:
            break
        found = [item for item in entries if item.path == name]
        if not found:
            return []
        if len(found) > 1 or found[0].type != "tree":
            raise Unreadable(f"Cannot read {path} ({name} is not a folder)")
        sha = found[0].sha
    return entries


def read_revision(owner: OwnerView, repository: str, commit: str) -> Revision:
    entries = _workflow_entries(owner, repository, commit)
    sizes = [item.size or 0 for item in entries]
    if len(entries) > 100 or sum(sizes) > 2 * 1024 * 1024:
        raise Unreadable("The workflow folder is over 100 files or 2 MiB")
    files: dict[str, bytes] = {}
    for item in entries:
        path = f".github/workflows/{item.path}"
        if item.type != "blob" or item.mode not in ("100644", "100755"):
            raise Unreadable(f"{_shown(path)} is not a regular file. Remove it")
        blob = f"repos/{repository}/git/blobs/{item.sha}"
        files[path] = owner_read(owner, blob, gh.Blob).data(item.sha, blob)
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
                f"https://github.com/{repository}/settings/environments.",
            )


def _repository_secrets(owner: OwnerView, repository: str) -> Iterator[Fault]:
    for kind in ("actions", "dependabot", "codespaces"):
        rows = _counted(owner, f"repos/{repository}/{kind}/secrets", gh.Secrets)
        if rows:
            names = ", ".join(sorted(_shown(row.name) for row in rows))
            yield Fault(
                "A2",
                f"Repository-level {kind} secrets: {names}",
                "Delete them, or move each into an environment limited to the default "
                "branch, at "
                f"https://github.com/{repository}/settings/secrets/{kind}.",
            )


def _ci(
    owner: OwnerView, repository: str, branch: str, commit: str, accepted: Approvals
) -> Iterator[Fault]:
    limited: set[str] = set()
    yield from _guarded("A2", _limited_environments(owner, repository, branch, limited))
    revision = read_revision(owner, repository, commit)
    yield from _revisions(
        {_shown(branch): revision}, frozenset(limited), accepted.accepted_workflows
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


def _seen_on(owner: OwnerView, repository: str, commit: str) -> set[str]:
    root = f"repos/{repository}/commits/{commit}"
    seen: set[str] = set()
    for suite in _counted(owner, f"{root}/check-suites", gh.CheckSuites):
        if suite.app is None:
            raise Unreadable(f"A check on commit {commit} names no app")
        seen.add(suite.app.slug)
    for status in _rows(owner, f"{root}/statuses", gh.Status):
        seen.add(_actor(status.creator, f"A status on commit {commit}"))
    return seen


def _actor(creator: gh.Account | None, what: str) -> str:
    """Name an app by its slug and a person by @login, which no slug can match."""
    if creator is None:
        raise Unreadable(f"{what} names no creator")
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
    for found in _parallel(partial(_seen_on, owner, repository), sorted(tips)):
        seen |= found
    deployments = owner_read(owner, f"{root}/deployments?per_page=100", gh.Deployments)
    for item in deployments.root:
        # Render's deployments name the owner as creator, so prefer the app.
        app = item.performed_via_github_app
        if app is not None and app.id == app_id:
            continue
        seen.add(app.slug if app else _actor(item.creator, "A deployment"))
    for name in sorted(seen - {_ACTIONS} - approvals.confirmed_apps.keys()):
        yield Fault(
            "A4",
            f"{_shown(name)} acts on this repository and is not confirmed",
            "Turn off its builds for outpost/* branches or make sure they hold no "
            "real secret. Then in live.json set repo_check.confirmed_apps "
            f'{json.dumps(name)} to "builds-off" or "no-secrets".',
        )


def _listed(
    owner: OwnerView,
    repository: str,
    branches: list[gh.Branch],
    default: str,
) -> Iterator[str]:
    """List what only the owner can judge."""
    root = f"repos/{repository}"
    people = _rows(owner, f"{root}/collaborators", gh.Account)
    names = sorted(_shown(item.login) for item in people)
    yield (f"People with access: {', '.join(names)}")
    for hook in sorted(_rows(owner, f"{root}/hooks", gh.Hook), key=lambda h: h.id):
        # Its address can hold a secret, so link to the settings page instead.
        state = "active" if hook.active else "inactive"
        yield (
            f"Webhook ({state}): https://github.com/{repository}/settings/hooks/"
            f"{hook.id}"
        )
    tips = {item.name: item.commit.sha for item in branches}
    commits = sorted(set(tips.values()))
    listing = partial(_workflow_entries, owner, repository)
    found = dict(zip(commits, _parallel(listing, commits), strict=True))
    known = {(item.path, item.sha) for item in found[tips[default]]}
    for name, sha in sorted(tips.items()):
        for item in found[sha]:
            if (item.path, item.sha) not in known:
                yield (
                    f"Workflow on {_shown(name)} that differs from "
                    f"{_shown(default)}: {_shown(item.path)}"
                )


# --- Reads --------------------------------------------------------------------


def _read[M: BaseModel](view: OwnerView | AppView, path: str, model: type[M]) -> M:
    return gh.parse(model, view.get(path), path.split("?")[0])


def owner_read[M: BaseModel](view: OwnerView, path: str, model: type[M]) -> M:
    return _read(view, path, model)


def app_read[M: BaseModel](view: AppView, path: str, model: type[M]) -> M:
    return _read(view, path, model)


_PAGE = 100
_MAX_PAGES = 5


def _pages(view: OwnerView | AppView, path: str, query: str = "") -> Iterator[object]:
    for page in range(1, _MAX_PAGES + 1):
        extra = f"&{query}" if query else ""
        yield view.get(f"{path}?per_page={_PAGE}&page={page}{extra}")
    raise Unreadable(f"Cannot read {path} (over {_PAGE * _MAX_PAGES} entries)")


def _rows[M: BaseModel](
    view: OwnerView | AppView, path: str, model: type[M], query: str = ""
) -> list[M]:
    """Read a plain list to its end."""
    rows: list[M] = []
    for reply in _pages(view, path, query):
        found = gh.parse_rows(model, reply, path)
        rows += found
        if len(found) < _PAGE:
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
        if len(page.rows) != _PAGE or len(rows) > page.total_count:
            raise Unreadable(f"Cannot read {path} (incomplete list)")
    return rows


def _parallel[T](work: Callable[[str], T], items: list[str]) -> list[T]:
    with ThreadPoolExecutor(_THREADS) as pool:
        return list(pool.map(work, items))


# --- The check ----------------------------------------------------------------


def check_repository(
    repository: str,
    listed: str,
    approvals: Approvals | None,
    owner: OwnerView,
    source: AppSource,
) -> Result:
    """Check every rule once. `listed` is the repository in the core's settings."""

    def refused(*faults: Fault) -> Result:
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
                f'Set "repository" to "{repository}" in live.json.',
            )
        )
    root = f"repos/{repository}"
    try:
        repo = owner_read(owner, root, gh.Repository)
        branches = _rows(owner, f"{root}/branches", gh.Branch)
        tip = {item.name: item.commit.sha for item in branches}.get(repo.default_branch)
        if tip is None:
            raise Unreadable("GitHub does not list the default branch")
    except Unreadable as error:
        unchecked = Fault("A1, A2, A4", "Not checked", "Fix A0 first.")
        return refused(Fault("A0", _shown(str(error)), _READ_FIX), unchecked)
    known = approvals or Approvals(repository_id=repo.id)
    notes: list[str] = []
    branch = repo.default_branch
    faults = _guarded("A0", _identity(owner, repository, repo, approvals))
    if branch.lower().startswith("outpost/"):
        faults.append(
            Fault(
                "A1",
                "The default branch is one that Outpost may write to",
                "Rename it so that it does not start with outpost/.",
            )
        )
    app_fix = (
        "Check app_id, installation_id and app.pem, then run this check again. If "
        "GitHub refuses the App's read of the rulesets, stop: rule A1 needs a new "
        "design."
    )
    faults += _guarded("A1", _installation(source, repo.owner.id), app_fix)
    seen: set[str] = set()  # Rulesets that the App can read.
    faults += _guarded("A1", _app_side(source, repository, repo.id, seen), app_fix)
    faults += _guarded("A1", _bypass_actors(owner, repository, source.app_id, seen))
    faults += _guarded("A2", _repository_secrets(owner, repository))
    faults += _guarded("A2", _ci(owner, repository, branch, tip, known))
    faults += _guarded("A4", _runners(owner, repository))
    faults += _guarded("A4", _apps(owner, repository, source.app_id, known))
    try:
        notes.extend(_listed(owner, repository, branches, branch))
    except Unreadable as error:
        faults.append(Fault("A4", _shown(str(error)), _READ_FIX))
    return Result(repository, branch, tip, tuple(faults), tuple(notes))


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
