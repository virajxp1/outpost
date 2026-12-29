"""Core repository policy against a synthetic installation and real local Git."""

import logging
import traceback
from copy import deepcopy
from pathlib import Path
from typing import cast

import pytest

from outpost.adapters.git import git
from outpost.adapters.github import GitHubApp
from outpost.features import repositories
from outpost.features.bundles import export_base
from outpost.features.installation import Installation
from outpost.features.repositories import Base, RepositoryDenied, RepositoryPolicy

OWNER = "tester"
REPO = "tester/sample"
BRANCH = "stable/v1"
TOKEN = "synthetic-installation-sentinel"
POLICY = RepositoryPolicy(OWNER, REPO)
OLD_GRANTS = {"contents": "write", "pull_requests": "write", "metadata": "read"}
READS = {"checks": "read", "statuses": "read", "deployments": "read"}
GRANTS = OLD_GRANTS | READS
SCOPE = {
    "account": OWNER,
    "selection": "selected",
    "repositories": [REPO],
    "permissions": GRANTS,
}


class Fixture:
    def __init__(self, sha: str = "a" * 40) -> None:
        self.calls: list[str] = []
        self.bundle = b""
        self.fail_at = ""
        snapshot: dict[str, object] = {
            "repository": REPO,
            "default_branch": BRANCH,
            "tip": sha,
            "reviewed_revision": sha,
            "complete": True,
            "disposable": True,
            "synthetic_history": True,
            "access": [OWNER],
            "requested": deepcopy(SCOPE),
            "protection": {
                "branch": BRANCH,
                "active": True,
                "require_pull_request": True,
                "required_approvals": 1,
                "dismiss_stale_approvals": True,
                "force_pushes": False,
                "deletions": False,
                "bypass_actors": [],
            },
            "default_permissions": "read",
            "fork_write_tokens": False,
            "fork_secrets": False,
            "refs": {
                "refs/heads/other": {"sha": "b" * 40, "workflows": []},
                "refs/tags/other": {"sha": "c" * 40, "workflows": []},
                f"refs/heads/{BRANCH}": {
                    "sha": sha,
                    "workflows": [
                        {
                            "events": ["push", "pull_request"],
                            "permissions": "read",
                            "jobs": ["read", "none"],
                        }
                    ],
                },
            },
            "repository_secrets": 0,
            "organization_secrets": 0,
            "environments": [
                {"secrets": 0, "selection": None},
                {"secrets": 1, "selection": {"branches": [BRANCH], "tags": []}},
            ],
        }

        self.evidence: dict[str, object] = {
            "recorded": deepcopy(snapshot),
            "before_install": deepcopy(snapshot),
            "handoff": snapshot,
            "installed": deepcopy(SCOPE),
            "installation_id": 17,
            "credential_type": "installation",
        }

    def snapshots(self) -> list[dict[str, object]]:
        return [
            cast(dict[str, object], self.evidence[key])
            for key in ("recorded", "before_install", "handoff")
        ]

    def app(self) -> GitHubApp:
        return GitHubApp(17, self)

    def authenticate(self, repository: str, operation: str) -> None:
        self.calls.append(operation)
        if repository != REPO:
            raise PermissionError("bad installation")
        if self.fail_at == operation:
            raise OSError(f"authorization failed for {TOKEN}")

    def inspect(self, repository: str) -> object:
        self.authenticate(repository, "inspect")
        return self.evidence

    def fetch(self, repository: str, branch: str) -> bytes:
        self.authenticate(repository, "fetch")
        if branch != BRANCH:
            raise ValueError("wrong branch")
        return self.bundle


# REPO-1
@pytest.mark.parametrize(
    ("owner", "repo"),
    [("other", REPO), (OWNER, "tester/other"), (OWNER, "other/sample"), ("", REPO)],
)
def test_allowlist(tmp_path: Path, owner: str, repo: str) -> None:
    remote = Fixture()
    with pytest.raises(RepositoryDenied):
        POLICY.prepare(remote.app(), owner, repo, tmp_path)
    assert not remote.calls and not list(tmp_path.iterdir())


def _put(row: object, parts: list[str], value: object) -> None:
    for part in parts[:-1]:
        if part.isdigit():
            row = cast(list[object], row)[int(part)]
        else:
            row = cast(dict[str, object], row)[part]
    cast(dict[str, object], row)[parts[-1]] = value


# REPO-2
@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("repository", "tester/other"),
        ("tip", "a" * 8),
        ("tip", "0" * 40),
        ("reviewed_revision", "b" * 40),
        ("complete", False),
        ("disposable", False),
        ("synthetic_history", False),
        ("access", [OWNER, "other"]),
        ("installed.account", "other"),
        ("requested.selection", "all"),
        ("installed.selection", "all"),
        ("installed.repositories", [REPO, "tester/another"]),
        ("requested.repositories", ["other/sample"]),
        ("installed.permissions", {**GRANTS, "administration": "read"}),
        ("installed.permissions.checks", "write"),
        ("installed.permissions", OLD_GRANTS),
        ("requested.permissions", {**GRANTS, "workflows": "write"}),
        ("installed.permissions.metadata", "write"),
        ("installed.permissions.contents", "read"),
        ("installation_id", 18),
        ("credential_type", "pat"),
        ("protection", None),
        ("protection.branch", "other"),
        ("protection.active", False),
        ("protection.require_pull_request", False),
        ("protection.required_approvals", 0),
        ("protection.required_approvals", True),
        ("protection.dismiss_stale_approvals", False),
        ("protection.force_pushes", True),
        ("protection.deletions", True),
        ("protection.bypass_actors", ["app"]),
        ("default_permissions", "write"),
        ("fork_write_tokens", True),
        ("fork_secrets", True),
        (f"refs.refs/heads/{BRANCH}.workflows.0.permissions", "write"),
        (f"refs.refs/heads/{BRANCH}.workflows.0.jobs", ["read", "write"]),
        (f"refs.refs/heads/{BRANCH}.workflows.0.jobs", []),
        (f"refs.refs/heads/{BRANCH}.workflows.0.jobs", ["unknown"]),
        ("repository_secrets", 1),
        ("organization_secrets", 1),
        ("repository_secrets", False),
        ("environments.1.selection", None),
        ("environments.1.selection.tags", ["*"]),
        ("environments.1.selection.branches", [BRANCH, "other"]),
        (f"refs.refs/heads/{BRANCH}.workflows.0.events", []),
        (f"refs.refs/heads/{BRANCH}.workflows.0.events", ["push", "workflow_run"]),
        (f"refs.refs/heads/{BRANCH}.workflows.0.events", ["pull_request_target"]),
        (f"refs.refs/heads/{BRANCH}.workflows.0.events", ["issue_comment"]),
    ],
)
def test_refuse_before_fetch(tmp_path: Path, path: str, value: object) -> None:
    remote = Fixture()
    if path.split(".")[0] in remote.evidence:
        _put(remote.evidence, path.split("."), value)
    else:
        for snapshot in remote.snapshots():
            _put(snapshot, path.split("."), value)
    with pytest.raises(RepositoryDenied):
        POLICY.prepare(remote.app(), OWNER, REPO, tmp_path)
    assert remote.calls == ["inspect"] and not list(tmp_path.iterdir())


# REPO-2
def test_missing_evidence(tmp_path: Path) -> None:
    for field in Fixture().snapshots()[0]:
        remote = Fixture()
        del remote.snapshots()[-1][field]
        with pytest.raises(RepositoryDenied):
            POLICY.prepare(remote.app(), OWNER, REPO, tmp_path)
        assert remote.calls == ["inspect"]
    for field in Fixture().evidence:
        remote = Fixture()
        del remote.evidence[field]
        with pytest.raises(RepositoryDenied):
            POLICY.prepare(remote.app(), OWNER, REPO, tmp_path)
        assert remote.calls == ["inspect"]
    assert not list(tmp_path.iterdir())


@pytest.fixture
def branch(tmp_path: Path) -> tuple[Fixture, str]:
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "--template=", "--object-format=sha1", "-b", BRANCH)
    (source / "README").write_text("synthetic\n")
    git(source, "add", "README")
    git(
        source,
        "-c",
        "user.name=Tester",
        "-c",
        "user.email=test@example.org",
        "commit",
        "-m",
        "synthetic",
    )
    sha = git(source, "rev-parse", "HEAD").decode().strip()
    remote = Fixture(sha)
    remote.bundle = git(
        source, "bundle", "create", "--version=2", "-", f"refs/heads/{BRANCH}"
    )
    return remote, sha


# REPO-3
def test_wrong_base(tmp_path: Path, branch: tuple[Fixture, str]) -> None:
    remote, sha = branch
    root = tmp_path / "mirrors"
    root.mkdir()
    original = remote.bundle
    for bad in (
        original.replace(BRANCH.encode(), b"other"),
        original.replace(sha.encode(), b"b" * 40),
        original[:-1],
        original + b"junk",
    ):
        remote.bundle = bad
        with pytest.raises(RepositoryDenied, match="withhold credentials"):
            POLICY.prepare(remote.app(), OWNER, REPO, root)
        assert not list(root.iterdir())
    remote.bundle = original
    for snapshot in remote.snapshots():
        snapshot.update(tip="d" * 40, reviewed_revision="d" * 40)
        _put(snapshot, ["refs", f"refs/heads/{BRANCH}", "sha"], "d" * 40)
    with pytest.raises(RepositoryDenied, match="withhold credentials"):
        POLICY.prepare(remote.app(), OWNER, REPO, root)
    assert not list(root.iterdir())


# REPO-2
@pytest.mark.parametrize(
    "name", ["", "HEAD", "-f", "a:b", "../other", "a.lock", "a\0b"]
)
def test_invalid_branch(tmp_path: Path, name: str) -> None:
    remote = Fixture()
    for snapshot in remote.snapshots():
        snapshot.update(default_branch=name, environments=[])
        _put(snapshot, ["protection", "branch"], name)
        refs = cast(dict[str, object], snapshot["refs"])
        refs[f"refs/heads/{name}"] = refs.pop(f"refs/heads/{BRANCH}")
    with pytest.raises(RepositoryDenied):
        POLICY.prepare(remote.app(), OWNER, REPO, tmp_path)
    assert remote.calls == ["inspect"] and not list(tmp_path.iterdir())


# REPO-3, REPO-4
@pytest.mark.usefixtures("validation_cli")
def test_private_base(
    tmp_path: Path,
    branch: tuple[Fixture, str],
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    caplog.set_level(logging.DEBUG)
    remote, sha = branch
    app = remote.app()
    mirror = POLICY.prepare(app, OWNER, REPO, tmp_path)
    assert remote.calls == ["inspect", "fetch"]
    assert mirror.base == Base(REPO, BRANCH, sha)
    assert mirror.path.stat().st_mode & 0o777 == 0o700
    assert git(mirror.path, "rev-parse", "--is-bare-repository") == b"true\n"
    assert git(mirror.path, "show-ref") == f"{sha} refs/heads/{BRANCH}\n".encode()
    assert git(mirror.path, "rev-parse", "HEAD") == f"{sha}\n".encode()
    assert not git(mirror.path, "remote")
    payload = export_base(mirror.path, sha, max_bytes=100_000)
    assert payload.startswith(
        f"# v2 git bundle\n{sha} refs/heads/base\n\nPACK".encode()
    )
    assert TOKEN.encode() not in payload
    assert TOKEN not in repr((app, mirror, capfd.readouterr(), caplog.text))
    for file in mirror.path.rglob("*"):
        if file.is_file():
            assert TOKEN.encode() not in file.read_bytes()


# REPO-3
def test_bad_transfer(tmp_path: Path) -> None:
    remote = Fixture()
    for bundle in (
        b"",
        b"garbage",
        b"# v2 git bundle\n" + b"a" * 40 + f" refs/heads/{BRANCH}\n\nPACK".encode(),
    ):
        remote.bundle = bundle
        with pytest.raises(RepositoryDenied):
            POLICY.prepare(remote.app(), OWNER, REPO, tmp_path)
        assert not list(tmp_path.iterdir())
    assert remote.calls == ["inspect", "fetch"] * 3


# REPO-4
@pytest.mark.parametrize("operation", ["inspect", "fetch"])
def test_private_failure(
    tmp_path: Path, operation: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    remote = Fixture()
    remote.fail_at = operation
    with pytest.raises(RepositoryDenied) as exc:
        POLICY.prepare(remote.app(), OWNER, REPO, tmp_path)
    assert "withhold credentials and suspend or uninstall" in str(exc.value)
    assert remote.calls[-1] == operation
    assert exc.value.__context__ is None
    assert TOKEN not in "".join(traceback.format_exception(exc.value)) + caplog.text
    assert not list(tmp_path.iterdir())


# REPO-1
@pytest.mark.parametrize(
    ("owner", "repo"),
    [("", REPO), ("tester", "other/sample"), ("tester", "tester"), ("a/b", "a/b/c")],
)
def test_invalid_policy(owner: str, repo: str) -> None:
    with pytest.raises(RepositoryDenied):
        RepositoryPolicy(owner, repo)


# REPO-3
def test_incomplete_history(tmp_path: Path, branch: tuple[Fixture, str]) -> None:
    remote, sha = branch
    source = tmp_path / "source"
    header = f"# v2 git bundle\n{sha} refs/heads/{BRANCH}\n\n".encode()
    remote.bundle = header + git(source, "pack-objects", "--stdout", data=sha.encode())
    root = tmp_path / "mirrors"
    root.mkdir()
    with pytest.raises(RepositoryDenied):
        POLICY.prepare(remote.app(), OWNER, REPO, root)
    assert not list(root.iterdir())


# REPO-3
@pytest.mark.parametrize("limit", ["MAX_BASE_BYTES", "_MAX_OBJECTS", "_MAX_EXPANDED"])
def test_a_large_repository_refuses_only_the_task(
    tmp_path: Path,
    branch: tuple[Fixture, str],
    monkeypatch: pytest.MonkeyPatch,
    limit: str,
) -> None:
    remote, _ = branch
    root = tmp_path / "mirrors"
    root.mkdir()
    installation = Installation(tmp_path / "queue", remote.app())
    module = "features.repositories" if limit[0] != "_" else "adapters.git"
    with monkeypatch.context() as small:
        small.setattr(f"outpost.{module}.{limit}", 1)
        with (
            pytest.raises(RepositoryDenied, match="too large to transfer"),
            installation.access() as app,
        ):
            POLICY.prepare(app, OWNER, REPO, root)
    assert not list(root.iterdir()) and not list(tmp_path.glob("*stop*"))
    with installation.access() as app:
        assert POLICY.prepare(app, OWNER, REPO, root).base.branch == BRANCH


# REPO-3
def test_transfer_limit(
    tmp_path: Path, branch: tuple[Fixture, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    remote, _ = branch
    root = tmp_path / "mirrors"
    root.mkdir()
    monkeypatch.setattr(repositories, "MAX_BASE_BYTES", len(remote.bundle) - 1)
    with pytest.raises(RepositoryDenied):
        POLICY.prepare(remote.app(), OWNER, REPO, root)
    assert remote.calls == ["inspect", "fetch"] and not list(root.iterdir())
    monkeypatch.setattr(repositories, "MAX_BASE_BYTES", len(remote.bundle))
    assert POLICY.prepare(remote.app(), OWNER, REPO, root).base.branch == BRANCH


# REPO-3
def test_unreachable_object(tmp_path: Path, branch: tuple[Fixture, str]) -> None:
    remote, sha = branch
    source = tmp_path / "source"
    blob = git(source, "hash-object", "-w", "--stdin", data=b"unrelated")
    header = remote.bundle.split(b"\n\n", 1)[0] + b"\n\n"
    remote.bundle = header + git(
        source, "pack-objects", "--stdout", "--revs", data=sha.encode() + b"\n" + blob
    )
    root = tmp_path / "mirrors"
    root.mkdir()
    with pytest.raises(RepositoryDenied):
        POLICY.prepare(remote.app(), OWNER, REPO, root)
    assert not list(root.iterdir())


# REPO-4
def test_private_evidence(tmp_path: Path) -> None:
    remote = Fixture()
    remote.evidence["token"] = TOKEN
    with pytest.raises(RepositoryDenied) as exc:
        POLICY.prepare(remote.app(), OWNER, REPO, tmp_path)
    assert exc.value.__context__ is None
    assert remote.calls == ["inspect"]


# REPO-3
@pytest.mark.parametrize("limit", ["_MAX_OBJECTS", "_MAX_EXPANDED"])
def test_pack_limits(
    tmp_path: Path,
    branch: tuple[Fixture, str],
    monkeypatch: pytest.MonkeyPatch,
    limit: str,
) -> None:
    remote, _ = branch
    monkeypatch.setattr(f"outpost.adapters.git.{limit}", 1)
    root = tmp_path / "mirrors"
    root.mkdir()
    with pytest.raises(RepositoryDenied):
        POLICY.prepare(remote.app(), OWNER, REPO, root)
    assert not list(root.iterdir())


# REPO-5
@pytest.mark.parametrize("phase", ["before_install", "handoff"])
@pytest.mark.parametrize("kind", ["heads", "tags"])
@pytest.mark.parametrize("change", ["add", "delete", "move"])
def test_inventory_drift(tmp_path: Path, phase: str, kind: str, change: str) -> None:
    remote = Fixture()
    snapshot = cast(dict[str, object], remote.evidence[phase])
    refs = cast(dict[str, object], snapshot["refs"])
    ref = f"refs/{kind}/other"
    if change == "add":
        refs[ref + "-new"] = refs[ref]
    elif change == "delete":
        del refs[ref]
    else:
        _put(refs, [ref, "sha"], "e" * 40)
    if phase == "before_install":
        with pytest.raises(RepositoryDenied, match="uninstalled"):
            POLICY.preflight(remote.evidence["recorded"], snapshot)
        assert not remote.calls
    with pytest.raises(
        RepositoryDenied, match="withhold credentials and suspend or uninstall"
    ):
        POLICY.prepare(remote.app(), OWNER, REPO, tmp_path)
    assert remote.calls == ["inspect"] and not list(tmp_path.iterdir())


# REPO-5
@pytest.mark.parametrize(
    "path,value",
    [
        ("protection.active", False),
        ("access", [OWNER, "other"]),
        ("complete", False),
        ("requested.selection", "all"),
        ("refs.refs/heads/other.workflows", None),
        (
            "refs.refs/tags/other.workflows",
            [{"events": ["workflow_run"], "permissions": "read", "jobs": ["read"]}],
        ),
        (
            "refs.refs/heads/other.workflows",
            [{"events": ["push"], "permissions": "read", "jobs": ["write"]}],
        ),
        ("refs.refs/tags/other.sha", "0" * 40),
        ("refs.refs/tags/other.sha", "invalid"),
    ],
)
def test_preflight(path: str, value: object) -> None:
    remote = Fixture()
    for phase in ("recorded", "before_install", "handoff"):
        _put(remote.evidence[phase], path.split("."), value)
    with pytest.raises(RepositoryDenied, match="uninstalled"):
        POLICY.preflight(remote.evidence["recorded"], remote.evidence["before_install"])
    assert not remote.calls
    with pytest.raises(RepositoryDenied, match="withhold credentials"):
        POLICY.check(remote.app(), OWNER, REPO)


# REPO-5
def test_settings_drift() -> None:
    remote = Fixture()
    POLICY.preflight(remote.evidence["recorded"], remote.evidence["before_install"])
    _put(remote.evidence["handoff"], ["environments"], [])
    with pytest.raises(RepositoryDenied, match="withhold credentials"):
        POLICY.check(remote.app(), OWNER, REPO)


# PUB-4
@pytest.mark.parametrize("pending", [False, True])
def test_published_ref_keeps_its_review(pending: bool) -> None:
    remote = Fixture()
    ref, tip = "refs/heads/outpost/1", "d" * 40
    tips = (tip, "e" * 40) if pending else (tip,)
    for snapshot in remote.snapshots():
        cast(dict[str, object], snapshot["refs"])[ref] = {"sha": tip, "workflows": []}
    assert POLICY.check(remote.app(), OWNER, REPO, {ref: tips}).branch == BRANCH
    workflow = {"events": ["push"], "permissions": "read", "jobs": ["read"]}
    _put(remote.snapshots()[-1], ["refs", ref, "workflows"], [workflow])
    with pytest.raises(RepositoryDenied, match="handoff drift"):
        POLICY.check(remote.app(), OWNER, REPO, {ref: tips})
