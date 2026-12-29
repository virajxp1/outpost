"""Core repository policy against a synthetic installation and real local Git."""

import logging
import traceback
from pathlib import Path
from typing import Any, cast

import pytest

from outpost.adapters.git import git
from outpost.adapters.github import (
    GitHubApp,
    InspectionUnavailable,
    Live,
    RepositoryPaused,
    TaskDenied,
)
from outpost.features import repositories
from outpost.features.bundles import export_base
from outpost.features.installation import Installation
from outpost.features.repositories import Base, RepositoryDenied, RepositoryPolicy

OWNER = "tester"
REPO = "tester/sample"
BRANCH = "stable/v1"
TOKEN = "synthetic-installation-sentinel"
NUMBER = 4242
POLICY = RepositoryPolicy(OWNER, REPO, NUMBER)
OLD_GRANTS = {"contents": "write", "pull_requests": "write", "metadata": "read"}
READS = {"checks": "read", "statuses": "read", "deployments": "read"}
GRANTS = OLD_GRANTS | READS


class Fixture:
    """An installation whose rules pass until `paused` names a failed one."""

    def __init__(self, sha: str = "a" * 40) -> None:
        self.calls: list[str] = []
        self.bundle = b""
        self.fail_at = ""
        self.paused = ""
        self.fault: Exception | None = None
        self.name = REPO
        self.number = NUMBER
        self.default = BRANCH
        self._refs: dict[str, dict[str, object]] = {
            f"refs/heads/{BRANCH}": {"sha": sha}
        }

    def app(self) -> GitHubApp:
        return GitHubApp(17, self)

    def refs(self) -> dict[str, dict[str, object]]:
        return self._refs

    def authenticate(self, repository: str, operation: str) -> None:
        self.calls.append(operation)
        if repository != REPO:
            raise PermissionError("bad installation")
        if self.fail_at == operation:
            raise OSError(f"authorization failed for {TOKEN}")
        if self.fault is not None:
            raise self.fault
        if self.paused:
            raise RepositoryPaused(self.paused)

    def live(self, ref: str | None) -> Live:
        def sha(name: str) -> str | None:
            return cast(str | None, self._refs.get(name, {}).get("sha"))

        tip = sha(f"refs/heads/{self.default}")
        assert tip
        head = None if ref is None else sha(ref)
        return Live(self.name, self.number, self.default, tip, head)

    def inspect(self, repository: str, ref: str | None) -> Live:
        self.authenticate(repository, "inspect")
        return self.live(ref)

    def public(self, repository: str) -> None:
        self.authenticate(repository, "public")

    def fetch(self, repository: str, base: Base) -> bytes:
        self.authenticate(repository, "fetch")
        return self.bundle


# REPO-1
@pytest.mark.parametrize(
    ("owner", "repo"),
    [("other", REPO), (OWNER, "tester/other"), (OWNER, "other/sample"), ("", REPO)],
)
def test_allowlist(tmp_path: Path, owner: str, repo: str) -> None:
    remote = Fixture()
    with pytest.raises(RepositoryDenied):
        POLICY.prepare(remote.app(), owner, repo, tmp_path, "a" * 40)
    assert not remote.calls and not list(tmp_path.iterdir())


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
    """A damaged transfer refuses the task. It says nothing about the App."""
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
        # Git cannot always tell a cut transfer from its own failure.
        with pytest.raises((TaskDenied, InspectionUnavailable)):
            POLICY.prepare(remote.app(), OWNER, REPO, root, sha)
        assert not list(root.iterdir())
    remote.bundle = original
    with pytest.raises(TaskDenied):
        POLICY.prepare(remote.app(), OWNER, REPO, root, "d" * 40)
    assert not list(root.iterdir())


# REPO-3
def test_pinned_base_after_the_default_moved(
    tmp_path: Path, branch: tuple[Fixture, str]
) -> None:
    """Someone pushes between claim and transfer. The task keeps its commit."""
    remote, sha = branch
    remote.refs()[f"refs/heads/{BRANCH}"]["sha"] = "d" * 40
    base = POLICY.prepare(remote.app(), OWNER, REPO, tmp_path, sha).base
    assert base == Base(f"refs/heads/{BRANCH}", sha, sha)


# REPO-2
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", "tester/other"),
        ("number", NUMBER + 1),
        ("tip", "a" * 8),
        ("tip", "0" * 40),
    ],
)
def test_reply_about_another_repository(tmp_path: Path, field: str, value: Any) -> None:
    """The transport applied the rules to something else, so nothing passed."""
    remote = Fixture()
    if field == "tip":
        remote.refs()[f"refs/heads/{BRANCH}"]["sha"] = value
    else:
        setattr(remote, field, value)
        remote.refs().setdefault(f"refs/heads/{remote.default}", {"sha": "a" * 40})
    with pytest.raises(RepositoryPaused):
        POLICY.prepare(remote.app(), OWNER, REPO, tmp_path, "a" * 40)
    assert "fetch" not in remote.calls and not list(tmp_path.iterdir())


# REPO-2
def test_failed_rule_transfers_nothing(tmp_path: Path) -> None:
    remote = Fixture()
    remote.paused = "Rule A1: Ruleset outpost-branches is missing"
    with pytest.raises(RepositoryPaused, match="Rule A1"):
        POLICY.prepare(remote.app(), OWNER, REPO, tmp_path, "a" * 40)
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
    mirror = POLICY.prepare(app, OWNER, REPO, tmp_path, sha)
    assert remote.calls == ["inspect", "fetch"]
    assert mirror.base == Base(f"refs/heads/{BRANCH}", sha, sha)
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
            POLICY.prepare(remote.app(), OWNER, REPO, tmp_path, "a" * 40)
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
        POLICY.prepare(remote.app(), OWNER, REPO, tmp_path, "a" * 40)
    assert isinstance(exc.value, InspectionUnavailable)  # Retry later.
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
        RepositoryPolicy(owner, repo, NUMBER)


# REPO-3
def test_incomplete_history(tmp_path: Path, branch: tuple[Fixture, str]) -> None:
    remote, sha = branch
    source = tmp_path / "source"
    header = f"# v2 git bundle\n{sha} refs/heads/{BRANCH}\n\n".encode()
    remote.bundle = header + git(source, "pack-objects", "--stdout", data=sha.encode())
    root = tmp_path / "mirrors"
    root.mkdir()
    with pytest.raises(RepositoryDenied):
        POLICY.prepare(remote.app(), OWNER, REPO, root, sha)
    assert not list(root.iterdir())


# REPO-3
@pytest.mark.parametrize("limit", ["MAX_BASE_BYTES", "_MAX_OBJECTS", "_MAX_EXPANDED"])
def test_a_large_repository_refuses_only_the_task(
    tmp_path: Path,
    branch: tuple[Fixture, str],
    monkeypatch: pytest.MonkeyPatch,
    limit: str,
) -> None:
    remote, sha = branch
    root = tmp_path / "mirrors"
    root.mkdir()
    installation = Installation(tmp_path / "queue", remote.app())
    module = "features.repositories" if limit[0] != "_" else "adapters.git"
    with monkeypatch.context() as small:
        small.setattr(f"outpost.{module}.{limit}", 1)
        with (
            pytest.raises(TaskDenied, match="too large to transfer"),
            installation.access() as app,
        ):
            POLICY.prepare(app, OWNER, REPO, root, sha)
    assert not list(root.iterdir()) and not list(tmp_path.glob("*stop*"))
    with installation.access() as app:
        assert POLICY.prepare(app, OWNER, REPO, root, sha).base.commit == sha


# REPO-3
def test_transfer_limit(
    tmp_path: Path, branch: tuple[Fixture, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    remote, sha = branch
    root = tmp_path / "mirrors"
    root.mkdir()
    monkeypatch.setattr(repositories, "MAX_BASE_BYTES", len(remote.bundle) - 1)
    with pytest.raises(RepositoryDenied):
        POLICY.prepare(remote.app(), OWNER, REPO, root, sha)
    assert remote.calls == ["inspect", "fetch"] and not list(root.iterdir())
    monkeypatch.setattr(repositories, "MAX_BASE_BYTES", len(remote.bundle))
    assert POLICY.prepare(remote.app(), OWNER, REPO, root, sha).base.commit == sha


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
        POLICY.prepare(remote.app(), OWNER, REPO, root, sha)
    assert not list(root.iterdir())


# REPO-3
@pytest.mark.parametrize("limit", ["_MAX_OBJECTS", "_MAX_EXPANDED"])
def test_pack_limits(
    tmp_path: Path,
    branch: tuple[Fixture, str],
    monkeypatch: pytest.MonkeyPatch,
    limit: str,
) -> None:
    remote, sha = branch
    monkeypatch.setattr(f"outpost.adapters.git.{limit}", 1)
    root = tmp_path / "mirrors"
    root.mkdir()
    with pytest.raises(RepositoryDenied):
        POLICY.prepare(remote.app(), OWNER, REPO, root, sha)
    assert not list(root.iterdir())
