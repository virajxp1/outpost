"""Private, immutable bundle files. Only a committed artifact row grants use."""

import logging
import os
import re
import stat
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from sqlmodel import Session, select

from outpost.db.queue import Artifact, Task
from outpost.features.bundles import BundleError, validate_result

_KEY = re.compile("[0-9a-f]{32}")


@dataclass(frozen=True)
class Assignment:
    number: int
    session_id: str
    repository: str
    base: str

    @property
    def root(self) -> int:
        # Every admitted task starts its own branch. No continuation yet.
        return self.number

    @property
    def ref(self) -> str:
        return f"refs/heads/outpost/{self.root}"


@dataclass(frozen=True)
class Work:
    assignment: Assignment
    tip: str
    digest: str
    data: bytes = field(repr=False)


def assignment(task: Task) -> Assignment | None:
    if not task.base or not task.session_id:
        return None
    return Assignment(task.number, task.session_id, task.request.repository, task.base)


def _tip(data: bytes, assigned: Assignment) -> str:
    header = re.match(rb"# v2 git bundle\n([0-9a-f]{40}) (\S+)\n\nPACK", data)
    if not header or header[2] != assigned.ref.encode():
        raise BundleError("Invalid rebuilt bundle")
    return header[1].decode("ascii")


def _private(directory: Path) -> bool:
    info = directory.lstat()
    return (
        stat.S_ISDIR(info.st_mode)
        and not info.st_mode & 0o077
        and info.st_uid == os.getuid()
    )


def _sync(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def stage(
    directory: Path,
    assigned: Assignment,
    data: bytes,
    *,
    final: bool,
    max_bytes: int,
    max_commits: int,
) -> Artifact:
    """Validate and flush a unique file before taking the SQLite writer lock."""
    clean = validate_result(
        data, assigned.base, assigned.root, max_bytes=max_bytes, max_commits=max_commits
    )
    record = Artifact(
        number=assigned.number,
        final=final,
        key=uuid4().hex,
        digest=sha256(clean).hexdigest(),
        size=len(clean),
        tip=_tip(clean, assigned),
    )
    directory.mkdir(mode=0o700, exist_ok=True)
    if not _private(directory):
        raise PermissionError("Expected a private artifact directory")
    path = directory / f"{record.key}.bundle"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as file:
        file.write(clean)
        file.flush()
        os.fsync(file.fileno())
    _sync(directory)
    _sync(directory.parent)
    return record


def read(directory: Path, assigned: Assignment, record: Artifact) -> Work | None:
    """Return the exact verified bytes, never a path for a later reopen."""
    if not _KEY.fullmatch(record.key):
        return None
    path = directory / f"{record.key}.bundle"
    try:
        if not _private(directory):
            return None
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or not info.st_mode & stat.S_IRUSR
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_size != record.size
        ):
            return None
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as file:
            data = file.read(record.size + 1)
        if (
            sha256(data).hexdigest() != record.digest
            or _tip(data, assigned) != record.tip
        ):
            return None
    except (OSError, BundleError):
        return None
    return Work(assigned, record.tip, record.digest, data)


def discard(directory: Path, key: str) -> None:
    """A committed replacement must survive cleanup failure. Retry on restart."""
    if not _KEY.fullmatch(key):
        return
    path = directory / f"{key}.bundle"
    try:
        if _private(directory) and stat.S_ISREG(path.lstat().st_mode):
            path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        logging.getLogger(__name__).warning("Could not remove unused bundle %s", key)


def recover(db: Session, directory: Path) -> None:
    """Serialize cleanup with acceptance, which checks the staged file again."""
    if not directory.exists():
        return
    if not _private(directory):
        raise PermissionError("Expected a private artifact directory")
    keep = set(db.exec(select(Artifact.key)))
    for path in directory.glob("*.bundle"):
        if path.stem not in keep:
            discard(directory, path.stem)
