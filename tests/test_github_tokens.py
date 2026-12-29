"""One short, narrow GitHub token per operation. The remote is in memory."""

import logging
import traceback
from collections.abc import Callable, Generator
from contextlib import suppress
from pathlib import Path
from threading import Event, Thread
from typing import Any, cast
from unittest.mock import patch

import pytest
from support import proposal
from support_live import GitHub, installed
from test_repositories import GRANTS, OLD_GRANTS, OWNER, POLICY, READS, REPO

from outpost.adapters import github_live
from outpost.adapters.git import git
from outpost.adapters.github import (
    Base,
    GitHubApp,
    InspectionUnavailable,
    InstallationStop,
    RepositoryDenied,
    RepositoryPaused,
    Target,
)
from outpost.features.installation import Installation, stop_marker

REF = "refs/heads/outpost/1"
MINT = "POST /app/installations/17/access_tokens"
REVOKE = "DELETE /installation/token"
METADATA = {"metadata": "read"}
READ = METADATA | {"contents": "read"}
LIST = READ | {"pull_requests": "read"}
PUSH = METADATA | {"contents": "write"}
DRAFT = READ | {"pull_requests": "write"}

type Remote = tuple[GitHub, str, bytes]
type Operation = Callable[[GitHubApp, Remote], object]


@pytest.fixture
def remote(tmp_path: Path) -> Remote:
    github = GitHub()
    github.source = tmp_path / "source"
    github.source.mkdir()
    base, tip, data = proposal(github.source)
    git(github.source, "branch", github.default, base)
    github.refs = {github.default: base}
    return github, tip, data.replace(b"refs/heads/result", REF.encode(), 1)


@pytest.fixture
def app(remote: Remote, tmp_path: Path) -> Generator[GitHubApp]:
    github = remote[0]
    with installed(github, tmp_path) as app:
        assert not github.tokens  # Nothing is held between operations.
        github.minted.clear()
        github.calls.clear()
        yield app


def inspect(app: GitHubApp, remote: Remote) -> object:
    return app.inspect(REPO)


def fetch(app: GitHubApp, remote: Remote) -> object:
    commit = remote[0].refs[remote[0].default]
    return app.fetch(REPO, Base(f"refs/heads/{remote[0].default}", commit, commit))


def snapshot(app: GitHubApp, remote: Remote) -> object:
    return app.snapshot(REPO, REF)


def goal(remote: Remote, head: str | None) -> Target:
    github, tip, _ = remote
    return Target(REPO, github.default, github.refs[github.default], REF, head, tip)


def push(app: GitHubApp, remote: Remote) -> None:
    app.apply(goal(remote, None), remote[2])


def draft(app: GitHubApp, remote: Remote) -> None:
    app.apply(goal(remote, remote[1]), None)


def ready(app: GitHubApp, remote: Remote, operation: Operation) -> None:
    """Bring the remote to where this write is due, then forget the setup."""
    github = remote[0]
    if operation in (push, draft):
        app.snapshot(REPO, REF)
    if operation is draft:
        push(app, remote)
        app.snapshot(REPO, REF)
    github.minted.clear()
    github.calls.clear()


OPERATIONS = pytest.mark.parametrize(
    ("operation", "access"),
    [
        (inspect, [READ]),
        (fetch, [READ]),
        (snapshot, [LIST]),
        (push, [LIST, PUSH]),
        (draft, [LIST, DRAFT]),
    ],
)


# REPO-8
@OPERATIONS
def test_least_access(
    app: GitHubApp, remote: Remote, operation: Operation, access: list[dict[str, str]]
) -> None:
    """The first token only lists the installation, which no scoped one can."""
    github = remote[0]
    ready(app, remote, operation)
    operation(app, remote)
    issued = [token for _, token in github.minted]
    assert [token.permissions for token in issued] == [METADATA, *access]
    assert all(token.repositories == [REPO] for token in issued)
    assert not github.tokens and github.calls.count(REVOKE) == len(issued)


# REPO-8
def test_each_request_is_scoped(app: GitHubApp, remote: Remote) -> None:
    """Ask for less in the request. Only the listing token names no repository."""
    github = remote[0]
    bodies: list[Any] = []
    mint = github.mint

    def recorded(body: Any) -> dict[str, Any]:
        bodies.append(body)
        return mint(body)

    with patch.object(github, "mint", recorded):
        app.inspect(REPO)
    scope = [github.number(REPO)]
    assert bodies == [
        {"permissions": METADATA},
        {"permissions": READ, "repository_ids": scope},
    ]


# REPO-8
def test_runs_past_an_hour(app: GitHubApp, remote: Remote, tmp_path: Path) -> None:
    github = remote[0]
    for operation in (snapshot, push, snapshot, draft, snapshot):
        github.now += 3601  # Longer than any token lives.
        operation(app, remote)
        assert not github.tokens
    assert POLICY.publication_head(app, REPO, REF)[0].head
    assert len(github.pulls) == 1


# REPO-8
@OPERATIONS
def test_sleep_during_an_operation(
    app: GitHubApp,
    remote: Remote,
    operation: Operation,
    access: list[dict[str, str]],
    tmp_path: Path,
) -> None:
    """Every token ends while the computer sleeps. That is no failed safeguard."""
    github = remote[0]
    ready(app, remote, operation)
    answer, network = github.answer, github.network
    slept: list[bool] = []

    def sleep() -> None:
        if len(github.minted) > len(access) and not slept:
            slept.append(True)
            github.now += 3601

    def asleep(method: str, path: str, body: Any) -> Any:
        result = answer(method, path, body)
        sleep()
        return result

    def cut(*args: Any) -> None:
        sleep()
        if args[1].get_secret_value() and slept and operation in (fetch, push):
            raise OSError("Git transfer unavailable")
        network(*args)

    installation = Installation(tmp_path / "db", app)
    with (
        patch.object(github, "answer", asleep),
        patch.object(github_live, "_network", cut),
        pytest.raises((OSError, InspectionUnavailable)),
        installation.access() as guarded,
    ):
        operation(guarded, remote)
    assert slept and not stop_marker(tmp_path / "db").exists()
    with installation.access() as guarded:
        operation(guarded, remote)


# REPO-8
@OPERATIONS
def test_token_not_known_yet(
    app: GitHubApp, remote: Remote, operation: Operation, access: object
) -> None:
    """GitHub can refuse a new token for a few seconds."""
    github = remote[0]
    ready(app, remote, operation)
    github.unknown = 2
    operation(app, remote)
    assert not github.tokens


# REPO-8
def test_base_transfer_waits_for_git(app: GitHubApp, remote: Remote) -> None:
    """A worker asks once, so a new token must not fail its task."""
    github = remote[0]
    github.git_unknown = 1
    assert cast(bytes, fetch(app, remote)).startswith(b"# v2 git bundle")
    github.git_unknown = 99
    with pytest.raises(InspectionUnavailable):
        fetch(app, remote)
    assert github.transfers == 4 and not github.tokens


# REPO-8
@OPERATIONS
def test_sleep_before_an_app_request(
    app: GitHubApp, remote: Remote, operation: Operation, access: object
) -> None:
    """The App's signature lasts minutes. Sign again once, then pause."""
    github = remote[0]
    ready(app, remote, operation)
    github.unsigned = 1
    operation(app, remote)
    github.unsigned = 2
    with pytest.raises(RepositoryPaused, match="401"):
        app.inspect(REPO)


# REPO-8
def test_early_refusal_is_no_revocation(
    app: GitHubApp, remote: Remote, caplog: pytest.LogCaptureFixture
) -> None:
    """A new, too wide token answers 401 at first. It must still end."""
    github = remote[0]
    mint = github.mint

    def wide(body: Any) -> dict[str, Any]:
        github.unknown = 3
        return mint(body) | {"permissions": GRANTS}

    with (
        patch.object(github, "mint", wide),
        pytest.raises(InstallationStop, match="other access"),
    ):
        app.inspect(REPO)
    assert not github.tokens and "not revoked" not in caplog.text


# REPO-8
@OPERATIONS
def test_lost_creation(
    app: GitHubApp,
    remote: Remote,
    operation: Operation,
    access: object,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Retry later. The token nobody received ends by itself."""
    github = remote[0]
    ready(app, remote, operation)
    github.fail = MINT
    with pytest.raises((OSError, InspectionUnavailable)):
        operation(app, remote)
    assert "Uninstall the App or wait one hour" in caplog.text
    assert len(github.tokens) == 1  # GitHub made it. Nobody else holds it.
    assert not github.pulls
    github.now += 3601
    operation(app, remote)
    assert len(github.tokens) == 1


# REPO-8
@OPERATIONS
def test_lost_revocation(
    app: GitHubApp, remote: Remote, operation: Operation, access: object
) -> None:
    """The first request worked, so GitHub answers 401 to the second."""
    github = remote[0]
    ready(app, remote, operation)
    github.fail = REVOKE
    operation(app, remote)
    assert not github.fail and not github.tokens


# REPO-8
@OPERATIONS
@pytest.mark.parametrize("fault", ["down", "deny"])
def test_failed_revocation(
    app: GitHubApp,
    remote: Remote,
    operation: Operation,
    access: object,
    fault: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Report it and retry the work. It says nothing about the safeguards."""
    github = remote[0]
    ready(app, remote, operation)
    setattr(github, fault, REVOKE)
    with (
        pytest.raises((OSError, InspectionUnavailable)),
        Installation(tmp_path / "db", app).access() as guarded,
    ):
        operation(guarded, remote)
    assert "not revoked" in caplog.text
    assert not stop_marker(tmp_path / "db").exists()


# REPO-8
@OPERATIONS
@pytest.mark.parametrize("error", [KeyboardInterrupt, SystemExit])
def test_interrupted_operation_revokes(
    app: GitHubApp,
    remote: Remote,
    operation: Operation,
    access: list[dict[str, str]],
    error: type[BaseException],
) -> None:
    """Stop between creating the last token and using it."""
    github = remote[0]
    ready(app, remote, operation)
    answer = github.answer
    work = len(access) + 1

    def interrupted(method: str, path: str, body: Any) -> Any:
        if len(github.minted) == work and method != "DELETE":
            raise error
        return answer(method, path, body)

    def cut(*args: object) -> None:
        raise error

    with (
        patch.object(github, "answer", interrupted),
        patch.object(github_live, "_network", cut),
        pytest.raises(error),
    ):
        operation(app, remote)
    assert not github.tokens


# REPO-8
@OPERATIONS
def test_crash_before_revoking(
    app: GitHubApp,
    remote: Remote,
    operation: Operation,
    access: object,
    tmp_path: Path,
) -> None:
    """A killed core revokes nothing. The next one must not need or find a token."""
    github = remote[0]
    ready(app, remote, operation)
    call = GitHub.__call__

    def killed(auth: Any, path: str, method: str = "GET", body: Any = None) -> Any:
        if method == "DELETE":
            raise SystemExit  # No request leaves a dead process.
        return call(github, auth, path, method, body)

    with patch.object(github_live, "request", killed), suppress(SystemExit):
        operation(app, remote)
    left = dict(github.tokens)
    assert left and all(token.repositories == [REPO] for token in left.values())
    with installed(github, tmp_path) as fresh:
        snapshot(fresh, remote)
    assert github.tokens == left
    assert all(token.expires <= github.now + 3600 for token in left.values())
    for value in left:
        assert not [
            path
            for path in tmp_path.rglob("*")
            if path.is_file() and value.encode() in path.read_bytes()
        ]


OTHER_PERMISSIONS: list[dict[str, Any]] = [
    {"permissions": GRANTS},
    {"permissions": METADATA | {"administration": "read"}},
    {"permissions": {}},
    {"permissions": None},
]
OTHER_REPOSITORIES: list[dict[str, Any]] = [
    {"repositories": []},
    {"repositories": [{"id": 5}]},
    {"repositories": [{"id": GitHub.number(REPO)}, {"id": 5}]},
]


# REPO-7, REPO-8
@pytest.mark.parametrize(
    ("operation", "index", "change"),
    [
        (operation, index, change)
        for operation in (inspect, fetch, snapshot, push, draft)
        for index in range(3 if operation in (push, draft) else 2)
        # The first token names no repository.
        for change in OTHER_PERMISSIONS + (OTHER_REPOSITORIES if index else [])
    ],
)
def test_token_with_other_access(
    app: GitHubApp,
    remote: Remote,
    tmp_path: Path,
    operation: Operation,
    index: int,
    change: dict[str, Any],
) -> None:
    """A token that differs from the request is revoked unused and stops the App."""
    github = remote[0]
    ready(app, remote, operation)
    mint = github.mint

    def other(body: Any) -> dict[str, Any]:
        found = len(github.minted) == index
        return mint(body) | (change if found else {})

    with (
        patch.object(github, "mint", other),
        pytest.raises(InstallationStop, match="GATE-2.*other access") as caught,
        Installation(tmp_path / "db", app).access() as guarded,
    ):
        operation(guarded, remote)
    assert not isinstance(caught.value, InspectionUnavailable)
    assert stop_marker(tmp_path / "db").exists()
    assert not github.tokens and not github.pulls
    assert github.calls[-1 - index :] == [REVOKE] * (index + 1)


def widen(github: GitHub, change: str) -> None:
    match change:
        case "repository":
            github.repositories.append("tester/other")
        case "extra":
            github.permissions["actions"] = "read"
        case "write":
            github.permissions["checks"] = "write"
        case "malformed":
            github.permissions["checks"] = cast(Any, ["read"])
        case "extra-old":
            github.permissions = OLD_GRANTS | {"administration": "read"}
        case "write-old":
            github.permissions = OLD_GRANTS | {"checks": "write"}
        case "repository-old":
            github.permissions = dict(OLD_GRANTS)
            github.repositories.append("tester/other")
        case _:
            raise AssertionError(change)


# REPO-7
@OPERATIONS
@pytest.mark.parametrize(
    "change",
    [
        "repository",
        "extra",
        "write",
        "malformed",
        "extra-old",
        "write-old",
        "repository-old",
    ],
)
def test_other_installation_stops(
    app: GitHubApp,
    remote: Remote,
    tmp_path: Path,
    operation: Operation,
    access: object,
    change: str,
) -> None:
    """Wider access is a stop that outlives the run."""
    github = remote[0]
    ready(app, remote, operation)
    pulls = len(github.pulls)
    widen(github, change)
    with (
        pytest.raises(InstallationStop, match="GATE-2") as caught,
        Installation(tmp_path / "db", app).access() as guarded,
    ):
        operation(guarded, remote)
    assert not isinstance(caught.value, InspectionUnavailable)
    assert stop_marker(tmp_path / "db").exists()
    assert not github.tokens and len(github.pulls) == pulls
    # Only the listing token may exist before the scope is confirmed.
    assert [token.permissions for _, token in github.minted] in ([], [METADATA])


# REPO-7
@OPERATIONS
@pytest.mark.parametrize("change", ["suspended", "narrow", "missing-write"])
def test_less_access_pauses(
    app: GitHubApp,
    remote: Remote,
    tmp_path: Path,
    operation: Operation,
    access: object,
    change: str,
) -> None:
    """Less access than agreed is no danger, so nothing latches."""
    github = remote[0]
    ready(app, remote, operation)
    pulls, transfers = len(github.pulls), github.transfers
    if change == "suspended":
        github.suspended = "2026-01-01T00:00:00Z"
    elif change == "narrow":
        github.permissions["contents"] = "read"
    else:
        del github.permissions["pull_requests"]
    installation = Installation(tmp_path / "db", app)
    fix = "Unsuspend it" if change == "suspended" else "less access than agreed"
    with (
        pytest.raises(RepositoryPaused, match=fix),
        installation.access() as guarded,
    ):
        operation(guarded, remote)
    assert not stop_marker(tmp_path / "db").exists() and installation.paused
    assert not github.tokens and len(github.pulls) == pulls
    assert github.transfers == transfers
    github.suspended, github.permissions = None, dict(GRANTS)
    with installation.access() as guarded:
        operation(guarded, remote)
    assert installation.paused is None


# REPO-9
@OPERATIONS
@pytest.mark.parametrize("missing", [list(READS), ["checks"], ["deployments"]])
def test_missing_read_waits(
    app: GitHubApp,
    remote: Remote,
    tmp_path: Path,
    operation: Operation,
    access: object,
    missing: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Name the fix, change nothing and continue once the owner has made it."""
    github = remote[0]
    ready(app, remote, operation)
    for name in missing:
        del github.permissions[name]
    installation = Installation(tmp_path / "db", app)
    with pytest.raises(RepositoryPaused) as caught, installation.access() as guarded:
        operation(guarded, remote)
    message = str(caught.value)
    assert "Checks, Commit statuses and Deployments" in message
    assert "github.com/settings/installations" in message
    assert "uninstall" not in message and message in caplog.text
    assert [token.permissions for _, token in github.minted] == [METADATA]
    assert not github.tokens and not stop_marker(tmp_path / "db").exists()
    github.permissions = dict(GRANTS)
    with installation.access() as guarded:
        operation(guarded, remote)


# REPO-9
def test_start_with_the_old_permissions(remote: Remote, tmp_path: Path) -> None:
    github = remote[0]
    github.permissions = dict(OLD_GRANTS)
    with (
        pytest.raises(RepositoryPaused, match="read-only"),
        installed(github, tmp_path),
    ):
        pytest.fail("connected")
    assert not github.tokens and len(github.minted) == 1


# REPO-8
@OPERATIONS
@pytest.mark.parametrize("fault", ["", "down", "deny"])
def test_tokens_stay_private(
    app: GitHubApp,
    remote: Remote,
    tmp_path: Path,
    operation: Operation,
    access: object,
    fault: str,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    caplog.set_level(logging.DEBUG)
    github = remote[0]
    ready(app, remote, operation)
    if fault:
        setattr(github, fault, f"/repos/{REPO}/branches/main")
    shown = ""
    try:
        with patch.object(github_live, "_network", github.network):
            result = operation(app, remote)
        shown = repr(result)
    except (OSError, RepositoryDenied) as error:
        shown = "".join(traceback.format_exception(error))
    shown += repr(app) + caplog.text + repr(capfd.readouterr())
    assert github.minted
    for value, _ in github.minted:
        assert value not in shown
        for path in tmp_path.rglob("*"):
            assert not path.is_file() or value.encode() not in path.read_bytes()


# REPO-8
def test_write_token_before_the_last_check(app: GitHubApp, remote: Remote) -> None:
    """Creating a token takes time, so it must not follow the check."""
    github = remote[0]
    ready(app, remote, push)
    seen: list[str] = []
    github.on_push = lambda: seen.extend(github.calls)
    push(app, remote)
    assert seen[-1] == f"GET /repos/{REPO}/git/ref/heads/outpost/1"
    assert MINT not in seen[seen.index(f"GET /repos/{REPO}") :]


# REPO-8
def test_end_waits_for_the_operation(remote: Remote, tmp_path: Path) -> None:
    """The core's thread can outlive a slow stop. Its token must not."""
    github = remote[0]
    inside, leave = Event(), Event()
    answer = github.answer

    def slow(method: str, path: str, body: Any) -> Any:
        if path.endswith("/pulls") or "/pulls?" in path:
            inside.set()
            assert leave.wait(10)
        return answer(method, path, body)

    with patch.object(github, "answer", slow):
        with installed(github, tmp_path) as app:
            worker = Thread(target=app.snapshot, args=[REPO, REF])
            worker.start()
            assert inside.wait(10) and github.tokens
            Thread(target=lambda: (Event().wait(0.1), leave.set())).start()
        assert not github.tokens
        worker.join()
        minted = len(github.minted)
        with pytest.raises(InspectionUnavailable):
            app.inspect(REPO)
        assert len(github.minted) == minted


# REPO-7
def test_policy_accepts_the_shared_permissions(
    app: GitHubApp, remote: Remote, tmp_path: Path
) -> None:
    from outpost.features.repo_check import AGREED

    assert remote[0].permissions == AGREED == github_live.GRANTS == GRANTS
    commit = remote[0].refs["main"]
    assert POLICY.prepare(app, OWNER, REPO, tmp_path, commit).base.commit == commit


def wider_access(github: GitHub) -> None:
    github.permissions["actions"] = "write"


def suspended(github: GitHub) -> None:
    github.suspended = "2026-01-01T00:00:00Z"


def unprotected(github: GitHub) -> None:
    del github.rulesets[1]


def renamed_default(github: GitHub) -> None:
    github.refs["other"] = github.refs[github.default]
    github.default = "other"


def foreign_pull(github: GitHub) -> None:
    head = {"ref": "outpost/1", "sha": "e" * 40, "repo": {"full_name": REPO}}
    base = {"ref": github.default, "repo": {"full_name": REPO}}
    github.pulls.append(
        dict(
            number=1, head=head, base=base, draft=False, state="closed", auto_merge=None
        )
    )


# REPO-8 RULES-4
@pytest.mark.parametrize("operation", [push, draft])
@pytest.mark.parametrize(
    "change",
    [wider_access, suspended, unprotected, renamed_default, foreign_pull],
)
def test_change_after_the_write_token(
    app: GitHubApp,
    remote: Remote,
    operation: Operation,
    change: Callable[[GitHub], None],
) -> None:
    """Only the last read can still see this. Without it the write goes out."""
    github = remote[0]
    ready(app, remote, operation)
    mint = github.mint

    def then_change(body: Any) -> dict[str, Any]:
        reply = mint(body)
        if "write" in body["permissions"].values():
            change(github)
        return reply

    # The transport first fetches the commits that it judges.
    transfers = github.transfers + 1
    with (
        patch.object(github, "mint", then_change),
        pytest.raises((OSError, InstallationStop, RepositoryPaused)),
    ):
        operation(app, remote)
    pulls = 1 if change is foreign_pull else 0
    assert github.transfers == transfers and len(github.pulls) == pulls
    assert not github.tokens
