"""Offline Git handoff for a trusted local source and disposable test workers."""

import re
from pathlib import Path
from tempfile import TemporaryDirectory

from outpost.adapters.git import BundleError as BundleError
from outpost.adapters.git import git

_RESULT = re.compile(rb"# v2 git bundle\n([0-9a-f]{40}) refs/heads/result\n\n(?=PACK)")


def _positive(value: int) -> None:
    if type(value) is not int or not 0 < value < 2**31 - 1:
        raise BundleError("Invalid handoff limit or task number")


def _init(directory: Path, base: str) -> None:
    if type(base) is not str or not re.fullmatch("[0-9a-f]{40}", base):
        raise BundleError("Expected a full lowercase SHA-1 base")
    git(directory, "init", "--bare", "--template=", "--object-format=sha1")


def _commit(directory: Path, oid: str) -> None:
    if git(directory, "cat-file", "-t", oid) != b"commit\n":
        raise BundleError("Expected a commit")


def _bundle(directory: Path, ref: str, max_bytes: int) -> bytes:
    path = directory / "output.bundle"
    git(directory, "bundle", "create", "--version=2", str(path), ref)
    if path.stat().st_size > max_bytes:
        raise BundleError("Output bundle too large")
    return path.read_bytes()


def export_base(repository: Path, base: str, *, max_bytes: int) -> bytes:
    """Export only the assigned history from a trusted local Git repository."""
    _positive(max_bytes)
    with TemporaryDirectory() as temp:
        directory = Path(temp)
        _init(directory, base)
        if not repository.is_dir():
            raise BundleError("Missing local repository")
        ref = "refs/heads/base"
        git(
            directory,
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
            str(repository.resolve()),
            f"{base}:{ref}",
        )
        if git(directory, "rev-parse", ref).strip() != base.encode():
            raise BundleError("Fetched a different base")
        _commit(directory, base)
        return _bundle(directory, ref, max_bytes)


def _check_paths(directory: Path, commit: str) -> None:
    paths = git(
        directory,
        "diff-tree",
        "--no-renames",
        "--no-commit-id",
        "--root",
        "-m",
        "--name-only",
        "-r",
        "-t",
        "-z",
        commit,
    )
    for path in paths.split(b"\0"):
        parts = path.lower().split(b"/")
        if parts[0] == b".github" or b".gitmodules" in parts:
            raise BundleError("Protected repository path")


def validate_result(
    data: bytes, base: str, number: int, *, max_bytes: int, max_commits: int
) -> bytes:
    """Check a complete worker bundle and re-export the approved task ref."""
    _positive(number)
    _positive(max_commits)
    _positive(max_bytes)
    if type(data) is not bytes or len(data) > max_bytes:
        raise BundleError("Invalid bundle size")
    match = _RESULT.match(data)
    if not match:
        raise BundleError("Expected a single result ref in a v2 bundle")
    tip = match[1].decode("ascii")
    with TemporaryDirectory() as temp:
        directory = Path(temp)
        _init(directory, base)
        # File mode rejects trailing bytes that Git permits on a stream.
        pack = directory / "objects/pack" / f"pack-{data[-20:].hex()}.pack"
        pack.write_bytes(data[match.end() :])
        git(directory, "index-pack", "--strict", str(pack))
        _commit(directory, base)
        _commit(directory, tip)
        git(directory, "merge-base", "--is-ancestor", base, tip)
        commits = (
            git(
                directory,
                "rev-list",
                f"--max-count={max_commits + 1}",
                f"{base}..{tip}",
            )
            .decode("ascii")
            .splitlines()
        )
        if not 1 <= len(commits) <= max_commits:
            raise BundleError("Invalid proposed commit count")
        if git(directory, "rev-list", "--max-parents=0", "-1", f"{base}..{tip}"):
            raise BundleError("Unrelated history")
        for commit in commits:
            _check_paths(directory, commit)
        ref = f"refs/heads/outpost/{number}"
        git(directory, "update-ref", ref, tip)
        return _bundle(directory, ref, max_bytes)
