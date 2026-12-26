"""Git commands and the self-contained program run inside the validator.

The validator image has no outpost package. Import only the standard library.
"""

import hashlib
import os
import re
import resource
import signal
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

_RESULT = re.compile(rb"# v2 git bundle\n([0-9a-f]{40}) refs/heads/result\n\n(?=PACK)")

_MAX_OBJECTS = 50_000
_MAX_EXPANDED = 64 << 20
ERRORS = {
    40: "Protected repository path",
    41: "Unrelated history",
    42: "Too much expanded data",
    43: "Too many objects",
    124: "Validation timed out",
}


class BundleError(Exception):
    """The handoff failed. Never forward Git diagnostics from worker data."""


class GitUnavailable(BundleError):
    """Git could not run to completion. Retry without trusting any output."""


def git(directory: Path, *args: str, data: bytes = b"") -> bytes:
    try:
        return subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "pack.threads=1", *args],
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
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=True,
        ).stdout
    except subprocess.TimeoutExpired:
        raise GitUnavailable("Validation timed out") from None
    except OSError:
        raise GitUnavailable("Git unavailable") from None
    except subprocess.CalledProcessError as error:
        # Only a negative predicate proves a publication conflict. A fatal
        # exit (for example ENOSPC during init) says nothing about ancestry.
        if error.returncode == 1 and args[0] in ("check-ref-format", "merge-base"):
            raise BundleError(f"Git {args[0]} failed") from None
        raise GitUnavailable(f"Git {args[0]} unavailable") from None


def protected_path(path: str) -> bool:
    """Paths the validator refuses on any published branch."""
    parts = path.lower().split("/")
    return parts[0] == ".github" or ".gitmodules" in parts


def require_commit(directory: Path, oid: str) -> None:
    # Batch mode reports a missing object on stdout with a successful exit.
    kind = git(
        directory, "cat-file", "--batch-check=%(objecttype)", data=f"{oid}\n".encode()
    )
    if kind != b"commit\n":
        raise BundleError("Expected a commit")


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
        if protected_path(path.decode("utf-8", "replace")):
            raise BundleError("Protected repository path")


def _expanded(directory: Path, base: str | None = None) -> None:
    # Include unadvertised objects on intake. For trusted exports only the
    # assigned history matters. Count resolved sizes, even for deltas.
    check = ("cat-file", "--batch-check=%(objectsize)")
    if base is None:
        sizes = git(directory, *check, "--batch-all-objects", "--unordered")
    else:
        ids = git(directory, "rev-list", "--objects", "--no-object-names", base)
        if ids.count(b"\n") > _MAX_OBJECTS:
            raise BundleError("Too many objects")
        sizes = git(directory, *check, data=ids)
    if sum(map(int, sizes.splitlines())) > _MAX_EXPANDED:
        raise BundleError("Too much expanded data")


def index_pack(directory: Path, data: bytes, start: int) -> None:
    """Index a bundle's pack and enforce intake limits in a fresh repository."""
    # Check the pack header before invoking index-pack.
    if int.from_bytes(data[start + 8 : start + 12]) > _MAX_OBJECTS:
        raise BundleError("Too many objects")
    # File mode rejects trailing bytes that Git permits on a stream.
    pack = directory / "objects/pack" / f"pack-{data[-20:].hex()}.pack"
    pack.write_bytes(data[start:])
    git(directory, "index-pack", "--strict", "--threads=1", str(pack))
    _expanded(directory)


def _validate(directory: Path, data: bytes, base: str, count: int) -> str:
    match = _RESULT.match(data)
    if not match:
        raise BundleError("Expected a single result ref in a v2 bundle")
    tip = match[1].decode("ascii")

    index_pack(directory, data, match.end())
    require_commit(directory, base)
    require_commit(directory, tip)
    git(directory, "merge-base", "--is-ancestor", base, tip)
    commits = (
        git(
            directory,
            "rev-list",
            f"--max-count={count + 1}",
            f"{base}..{tip}",
        )
        .decode("ascii")
        .splitlines()
    )
    if not 1 <= len(commits) <= count:
        raise BundleError("Invalid proposed commit count")
    if git(directory, "rev-list", "--max-parents=0", "-1", f"{base}..{tip}"):
        raise BundleError("Unrelated history")
    for commit in commits:
        _check_paths(directory, commit)
    return tip


def _build(
    directory: Path,
    base: str,
    limit: int,
    number: int,
    count: int,
    size: int,
    source: str,
) -> bytes:
    git(directory, "init", "--bare", "--template=", "--object-format=sha1")
    if source:
        (directory / "objects/info/alternates").write_text(source + "\n")
        require_commit(directory, base)
        _expanded(directory, base)
        ref, tip = "refs/heads/base", base
    else:
        data = sys.stdin.buffer.read(limit + 1)
        if len(data) != size or size > limit:
            raise BundleError("Incomplete transfer")
        tip = _validate(directory, data, base, count)
        ref = f"refs/heads/outpost/{number}"
    git(directory, "update-ref", ref, tip)
    path = directory / "output.bundle"
    resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
    git(directory, "bundle", "create", "--version=2", str(path), ref)
    return path.read_bytes()


def _main() -> None:
    # PID 1 must also stop if the Docker client disappears mid-transfer.
    signal.signal(signal.SIGALRM, lambda _signum, _frame: os._exit(124))
    signal.alarm(30)
    resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
    _, base, limit, number, count, size, source = sys.argv
    with TemporaryDirectory() as temp:
        data = _build(
            Path(temp), base, int(limit), int(number), int(count), int(size), source
        )
    # Detect truncated stdout even if the transport exits successfully.
    sys.stdout.buffer.write(hashlib.sha256(data).digest())
    sys.stdout.buffer.write(data)


if __name__ == "__main__":
    try:
        _main()
    except BundleError as error:
        sys.exit(next((code for code, text in ERRORS.items() if text == str(error)), 1))
