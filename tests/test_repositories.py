"""Core repository policy against a synthetic installation and real local Git."""

import logging
import traceback
from copy import deepcopy
from pathlib import Path
from typing import cast

import pytest
from pydantic import SecretStr

from outpost.adapters.git import git
from outpost.adapters.github import GitHubApp
from outpost.features import repositories
from outpost.features.bundles import export_base
from outpost.features.repositories import Base, RepositoryDenied, RepositoryPolicy

OWNER = "tester"
REPO = "tester/sample"
BRANCH = "stable/v1"
TOKEN = "synthetic-installation-sentinel"
POLICY = RepositoryPolicy(OWNER, REPO)
GRANTS = {"contents": "write", "pull_requests": "write", "metadata": "read"}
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
        self.evidence: dict[str, object] = {
            "repository": REPO,
            "default_branch": BRANCH,
            "tip": sha,
            "reviewed_revision": sha,
            "complete": True,
            "disposable": True,
            "synthetic_history": True,
            "access": [OWNER],
            "requested": deepcopy(SCOPE),
            "installed": deepcopy(SCOPE),
            "installation_id": 17,
            "credential_type": "installation",
            "protection": {
                "branch": BRANCH,
                "active": True,
                "require_pull_request": True,
                "force_pushes": False,
                "deletions": False,
                "bypass_actors": [],
            },
            "default_permissions": "read",
            "fork_write_tokens": False,
            "fork_secrets": False,
            "workflows": [
                {
                    "events": ["push", "pull_request"],
                    "permissions": "read",
                    "jobs": ["read", "none"],
                }
            ],
            "repository_secrets": 0,
            "organization_secrets": 0,
            "environments": [
                {"secrets": 0, "selection": None},
                {"secrets": 1, "selection": {"branches": [BRANCH], "tags": []}},
            ],
        }

    def app(self) -> GitHubApp:
        return GitHubApp(17, SecretStr(TOKEN), self)

    def authenticate(self, token: SecretStr, repository: str, operation: str) -> None:
        self.calls.append(operation)
        if token.get_secret_value() != TOKEN or repository != REPO:
            raise PermissionError("bad installation")
        if self.fail_at == operation:
            raise OSError(f"authorization failed for {TOKEN}")

    def inspect(self, token: SecretStr, repository: str) -> object:
        self.authenticate(token, repository, "inspect")
        return self.evidence

    def fetch(self, token: SecretStr, repository: str, branch: str) -> bytes:
        self.authenticate(token, repository, "fetch")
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
        ("requested.permissions", {**GRANTS, "workflows": "write"}),
        ("installed.permissions.metadata", "write"),
        ("installed.permissions.contents", "read"),
        ("installation_id", 18),
        ("credential_type", "pat"),
        ("protection", None),
        ("protection.branch", "other"),
        ("protection.active", False),
        ("protection.require_pull_request", False),
        ("protection.force_pushes", True),
        ("protection.deletions", True),
        ("protection.bypass_actors", ["app"]),
        ("default_permissions", "write"),
        ("fork_write_tokens", True),
        ("fork_secrets", True),
        ("workflows.0.permissions", "write"),
        ("workflows.0.jobs", ["read", "write"]),
        ("workflows.0.jobs", []),
        ("workflows.0.jobs", ["unknown"]),
        ("repository_secrets", 1),
        ("organization_secrets", 1),
        ("repository_secrets", False),
        ("environments.1.selection", None),
        ("environments.1.selection.tags", ["*"]),
        ("environments.1.selection.branches", [BRANCH, "other"]),
        ("workflows.0.events", []),
        ("workflows.0.events", ["push", "workflow_run"]),
        ("workflows.0.events", ["pull_request_target"]),
        ("workflows.0.events", ["issue_comment"]),
    ],
)
def test_refuse_before_fetch(tmp_path: Path, path: str, value: object) -> None:
    remote = Fixture()
    _put(remote.evidence, path.split("."), value)
    with pytest.raises(RepositoryDenied):
        POLICY.prepare(remote.app(), OWNER, REPO, tmp_path)
    assert remote.calls == ["inspect"] and not list(tmp_path.iterdir())


# REPO-2
def test_missing_evidence(tmp_path: Path) -> None:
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
        with pytest.raises(RepositoryDenied):
            POLICY.prepare(remote.app(), OWNER, REPO, root)
        assert not list(root.iterdir())
    remote.bundle = original
    remote.evidence.update(tip="b" * 40, reviewed_revision="b" * 40)
    with pytest.raises(RepositoryDenied):
        POLICY.prepare(remote.app(), OWNER, REPO, root)
    assert not list(root.iterdir())


# REPO-2
@pytest.mark.parametrize(
    "name", ["", "HEAD", "-f", "a:b", "../other", "a.lock", "a\0b"]
)
def test_invalid_branch(tmp_path: Path, name: str) -> None:
    remote = Fixture()
    remote.evidence.update(default_branch=name, environments=[])
    cast(dict[str, object], remote.evidence["protection"])["branch"] = name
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
