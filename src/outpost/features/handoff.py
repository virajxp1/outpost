"""Private, immutable bundle files. Only a committed artifact row grants use."""

import logging
import os
import stat
from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO, FileIO
from pathlib import Path
from uuid import uuid4

from sqlmodel import Session, select

from outpost.db.queue import Artifact, Task
from outpost.features.bundles import validate_result
from outpost.kernel.validation import SESSION_ID
from outpost.private import (
    OversizedFile,
    create_private_file,
    is_private_directory,
    private_directory,
    private_read,
    sync_directory,
)


@dataclass(frozen=True)
class Assignment:
    number: int
    session_id: str
    repository: str
    base: str
    root_number: int | None = None

    @property
    def root(self) -> int:
        return self.root_number or self.number

    @property
    def continued(self) -> bool:
        return self.root != self.number

    @property
    def ref(self) -> str:
        return f"refs/heads/outpost/{self.root}"


@dataclass(frozen=True)
class Work:
    assignment: Assignment
    tip: str
    digest: str
    data: bytes = field(repr=False)

    @property
    def header(self) -> bytes:
        return f"# v2 git bundle\n{self.tip} {self.assignment.ref}\n\n".encode()

    def intact(self) -> bool:
        return (
            self.data.startswith(self.header + b"PACK")
            and sha256(self.data).hexdigest() == self.digest
        )


def assignment(task: Task) -> Assignment | None:
    if not task.base or not task.session_id:
        return None
    return Assignment(
        task.number,
        task.session_id,
        task.request.repository,
        task.base,
        task.root_number,
    )


def stage(
    directory: Path,
    assigned: Assignment,
    stream: BytesIO | FileIO,
    *,
    final: bool,
    max_bytes: int,
    max_commits: int,
) -> Artifact:
    """Validate and flush a unique file before taking the SQLite writer lock."""
    clean = validate_result(
        stream,
        assigned.base,
        assigned.root,
        max_bytes=max_bytes,
        max_commits=max_commits,
    )
    record = Artifact(
        number=assigned.number,
        final=final,
        key=uuid4().hex,
        digest=sha256(clean.bundle).hexdigest(),
        size=len(clean.bundle),
        tip=clean.tip,
    )
    directory.mkdir(mode=0o700, exist_ok=True)
    if not private_directory(directory):
        raise PermissionError("Expected a private artifact directory")
    path = directory / f"{record.key}.bundle"
    if not create_private_file(path, clean.bundle):
        raise FileExistsError(path)
    sync_directory(directory)
    sync_directory(directory.parent)
    return record


def read(directory: Path, assigned: Assignment, record: Artifact) -> Work | None:
    """Return the exact verified bytes, never a path for a later reopen."""
    try:
        return load(directory, assigned, record)
    except OSError:
        return None


def load(directory: Path, assigned: Assignment, record: Artifact) -> Work | None:
    """Return None only if the file is missing or damaged. Raise if unreadable.

    A missing directory also raises, because the owner may have moved it.
    """
    if not SESSION_ID.fullmatch(record.key):
        return None
    original = directory.lstat()
    if not is_private_directory(original):
        raise PermissionError("Expected a private artifact directory")
    try:
        data = private_read(directory / f"{record.key}.bundle", record.size)
    except FileNotFoundError:
        # A moved or replaced work directory is an access failure, not a
        # definitive loss of this one artifact.
        current = directory.lstat()
        if not is_private_directory(current) or not os.path.samestat(current, original):
            raise PermissionError("Private artifact directory changed") from None
        return None
    except OversizedFile:
        return None
    if len(data) != record.size:
        return None
    work = Work(assigned, record.tip, record.digest, data)
    return work if work.intact() else None


def discard(directory: Path, key: str) -> None:
    """A committed replacement must survive cleanup failure. Retry on restart."""
    if not SESSION_ID.fullmatch(key):
        return
    path = directory / f"{key}.bundle"
    try:
        if private_directory(directory) and stat.S_ISREG(path.lstat().st_mode):
            path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        logging.getLogger(__name__).warning("Could not remove unused bundle %s", key)


def recover(db: Session, directory: Path) -> None:
    """Serialize cleanup with acceptance, which checks the staged file again."""
    if not directory.exists():
        return
    if not private_directory(directory):
        raise PermissionError("Expected a private artifact directory")
    keep = set(db.exec(select(Artifact.key)))
    for path in directory.glob("*.bundle"):
        if path.stem not in keep:
            discard(directory, path.stem)
