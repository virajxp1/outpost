"""Offline Git handoff for a trusted local source and disposable test workers."""

import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

_RESULT = re.compile(rb"# v2 git bundle\n([0-9a-f]{40}) refs/heads/result\n\n(?=PACK)")


class BundleError(Exception):
    """The handoff failed. Never forward Git diagnostics from worker data."""


def _git(directory: Path, *args: str) -> bytes:
    try:
        return subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=directory,
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(directory),
                "LC_ALL": "C",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_NO_REPLACE_OBJECTS": "1",
                "GIT_ALLOW_PROTOCOL": "file",
                "GIT_TERMINAL_PROMPT": "0",
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise BundleError(f"Git {args[0]} failed") from None


def _positive(value: int) -> None:
    if type(value) is not int or not 0 < value < 2**31 - 1:
        raise BundleError("Invalid handoff limit or task number")


def _init(directory: Path, base: str) -> None:
    if type(base) is not str or not re.fullmatch("[0-9a-f]{40}", base):
        raise BundleError("Expected a full lowercase SHA-1 base")
    _git(directory, "init", "--bare", "--template=", "--object-format=sha1")


def _commit(directory: Path, oid: str) -> None:
    if _git(directory, "cat-file", "-t", oid) != b"commit\n":
        raise BundleError("Expected a commit")


def _bundle(directory: Path, ref: str, max_bytes: int) -> bytes:
    path = directory / "output.bundle"
    _git(directory, "bundle", "create", "--version=2", str(path), ref)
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
        _git(
            directory,
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
            str(repository.resolve()),
            f"{base}:{ref}",
        )
        if _git(directory, "rev-parse", ref).strip() != base.encode():
            raise BundleError("Fetched a different base")
        _commit(directory, base)
        return _bundle(directory, ref, max_bytes)


def _check_paths(directory: Path, commit: str) -> None:
    paths = _git(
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
        _git(directory, "index-pack", "--strict", str(pack))
        _commit(directory, base)
        _commit(directory, tip)
        _git(directory, "merge-base", "--is-ancestor", base, tip)
        commits = (
            _git(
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
        if _git(directory, "rev-list", "--max-parents=0", "-1", f"{base}..{tip}"):
            raise BundleError("Unrelated history")
        for commit in commits:
            _check_paths(directory, commit)
        ref = f"refs/heads/outpost/{number}"
        _git(directory, "update-ref", ref, tip)
        return _bundle(directory, ref, max_bytes)
