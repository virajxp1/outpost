"""Offline handoff canary. All repositories are disposable."""

import io
import os
import subprocess
from pathlib import Path

import pytest

from outpost.adapters.git import AUTHOR_FLAGS, MESSAGE
from outpost.features.bundles import BundleError, export_base, validate_result

pytestmark = pytest.mark.usefixtures("validation_cli")

LIMIT = 100_000


def git(repo: Path, *args: str, data: bytes = b"") -> bytes:
    return subprocess.run(
        ["git", *AUTHOR_FLAGS, *args],
        cwd=repo,
        env={
            "PATH": os.environ["PATH"],
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "HOME": str(repo),
            "GIT_ALLOW_PROTOCOL": "file",
        },
        input=data,
        stdout=subprocess.PIPE,
        check=True,
    ).stdout


def commit(repo: Path, path: str, content: str = "new") -> str:
    file = repo / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(content)
    git(repo, "add", "--all")
    git(repo, "commit", "-m", MESSAGE)
    return git(repo, "rev-parse", "HEAD").decode().strip()


def bundle(repo: Path, *refs: str) -> bytes:
    return git(
        repo, "bundle", "create", "--version=2", "-", *(refs or ("refs/heads/result",))
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "--template=", "--object-format=sha1", "-b", "result")
    return tmp_path


def receive(repo: Path, name: str, data: bytes, ref: str) -> Path:
    target = repo.parent / (repo.name + name)
    target.mkdir()
    source = target / "transfer.bundle"
    source.write_bytes(data)
    git(target, "clone", "--bare", "--template=", "-b", ref, str(source), "mirror")
    return target / "mirror"


def validate(data: bytes, base: str, count: int = 1) -> bytes:
    return validate_result(
        io.BytesIO(data), base, 17, max_bytes=LIMIT, max_commits=count
    ).bundle


# BUNDLE-1, BUNDLE-4
def test_round_trip(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = commit(repo, "file")
    git(repo, "tag", "private")
    hidden = commit(repo, "private")
    (repo / "file").write_text("dirty")
    refs = git(repo, "show-ref")
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    exported = export_base(repo, base, max_bytes=LIMIT)
    worker = receive(repo, "-worker", exported, "base")
    assert git(worker, "show-ref") == f"{base} refs/heads/base\n".encode()
    with pytest.raises(subprocess.CalledProcessError):
        git(worker, "cat-file", "-t", hidden)
    work = worker.parent / "work"
    git(worker, "clone", "--template=", str(worker), str(work))
    git(work, "switch", "-c", "result")
    tip = commit(work, "answer")
    result = validate(bundle(work), base)
    final = receive(repo, "-final", result, "outpost/17")
    assert git(final, "show-ref") == f"{tip} refs/heads/outpost/17\n".encode()
    assert git(final, "show", "HEAD:answer") == b"new"
    assert git(repo, "show-ref") == refs
    assert (repo / "file").read_text() == "dirty"


# BUNDLE-1
def test_bad_export(repo: Path) -> None:
    base = commit(repo, "file")
    for invalid in ("HEAD", base[:8], "0" * 40, "--all", "f" * 40):
        with pytest.raises(BundleError):
            export_base(repo, invalid, max_bytes=LIMIT)
    with pytest.raises(BundleError):
        export_base(repo, base, max_bytes=1)


# BUNDLE-2
def test_refusals(repo: Path) -> None:
    base = commit(repo, "file")
    git(repo, "branch", "other")
    unchanged = bundle(repo)
    tip = commit(repo, "answer")
    good = bundle(repo)
    git(repo, "tag", "-a", "tag", "-m", "tag")
    tag = bundle(repo, "refs/tags/tag").replace(b"refs/tags/tag", b"refs/heads/result")
    for bad in (
        b"",
        b"bad",
        unchanged,
        good[:-1],
        good + b"junk",
        good + good,
        tag,
        good.replace(b"# v2", b"# v3"),
        bundle(repo, "--branches"),
        bundle(repo, "refs/heads/other"),
        bundle(repo, "refs/heads/result", "^" + base),
        good.replace(tip.encode(), b"f" * 40),
    ):
        with pytest.raises(BundleError):
            validate(bad, base)
    git(repo, "switch", "--orphan", "foreign")
    other = commit(repo, "unrelated")
    with pytest.raises(BundleError):
        validate(good, other)
    git(repo, "switch", "result")
    git(repo, "merge", "--allow-unrelated-histories", "--no-edit", "foreign")
    with pytest.raises(BundleError, match="Unrelated"):
        validate(bundle(repo), base, 3)


# BUNDLE-2
def test_limits(repo: Path) -> None:
    base = commit(repo, "file")
    commit(repo, "second")
    commit(repo, "third")
    data = bundle(repo)
    assert validate(data, base, 2)
    for count in (True, 0, -1, 1):
        with pytest.raises(BundleError):
            validate(data, base, count)
    for number, size in ((0, LIMIT), (True, LIMIT), (17, len(data) - 1), (17, 0)):
        with pytest.raises(BundleError):
            validate_result(
                io.BytesIO(data), base, number, max_bytes=size, max_commits=2
            )


# BUNDLE-3
@pytest.mark.parametrize(
    "path", [".github/workflows/test", ".GitHub", "dir/.gitmodules"]
)
def test_reverted_change(repo: Path, path: str) -> None:
    base = commit(repo, "file")
    commit(repo, path)
    git(repo, "revert", "--no-edit", "HEAD")
    with pytest.raises(BundleError, match="agents may not change"):
        validate(bundle(repo), base, 2)


# BUNDLE-3
@pytest.mark.parametrize("rename", [True, False])
def test_removed_path(repo: Path, rename: bool) -> None:
    base = commit(repo, ".github/file")
    if rename:
        git(repo, "mv", ".github/file", "safe")
    else:
        git(repo, "rm", ".github/file")
    git(repo, "commit", "-m", "remove")
    with pytest.raises(BundleError, match="agents may not change"):
        validate(bundle(repo), base)


# BUNDLE-3
def test_merge(repo: Path) -> None:
    base = commit(repo, "file")
    git(repo, "switch", "-c", "side")
    commit(repo, ".github/hidden")
    git(repo, "switch", "result")
    commit(repo, "ordinary")
    git(repo, "merge", "-s", "ours", "side", "-m", "merge")
    with pytest.raises(BundleError, match="agents may not change"):
        validate(bundle(repo), base, 3)


# BUNDLE-3
def test_empty_protected_tree(repo: Path) -> None:
    base = commit(repo, "file")
    empty = git(repo, "mktree").strip()
    tree = git(repo, "mktree", data=b"040000 tree " + empty + b"\t.github\n")
    tip = git(repo, "commit-tree", tree.decode().strip(), "-p", base, "-m", "empty")
    git(repo, "update-ref", "refs/heads/result", tip.decode().strip())
    with pytest.raises(BundleError, match="agents may not change"):
        validate(bundle(repo), base)


# BUNDLE-4
def test_discard_extra_objects(repo: Path) -> None:
    base = commit(repo, "file")
    tip = commit(repo, "ordinary")
    hidden = commit(repo, "hidden")
    # Advertise only the earlier tip. The pack still contains the hidden commit.
    data = bundle(repo).replace(hidden.encode(), tip.encode(), 1)
    clean = receive(repo, "-clean", validate(data, base), "outpost/17")
    with pytest.raises(subprocess.CalledProcessError):
        git(clean, "cat-file", "-t", hidden)
