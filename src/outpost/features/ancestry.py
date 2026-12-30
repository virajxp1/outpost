"""Check publication against the core's rebuilt, self-contained bundle."""

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from outpost.adapters.git import (
    BundleError,
    git,
    index_pack,
    require_commit,
)
from outpost.features.handoff import Work
from outpost.kernel.validation import SHA1_ID


@contextmanager
def _unpacked(work: Work) -> Generator[Path]:
    with TemporaryDirectory() as temp:
        path = Path(temp)
        git(path, "init", "--bare", "--template=", "--object-format=sha1")
        index_pack(path, work.data, len(work.header))
        yield path


def changed(work: Work, base: str) -> dict[str, int]:
    """Count the changed lines of each file since a commit in the work's own history.

    A binary file has none.
    """
    with _unpacked(work) as path:
        for oid in (base, work.tip):
            require_commit(path, oid)
        diff = ("diff-tree", "-r", "-z", "--numstat", "--no-renames", "--no-ext-diff")
        output = git(path, *diff, base, work.tip)
    files: dict[str, int] = {}
    for row in output.decode(errors="surrogateescape").split("\0")[:-1]:
        added, removed, path = row.split("\t", 2)
        files[path] = 0 if added == "-" else int(added) + int(removed)
    return files


def verify(work: Work, head: str | None) -> None:
    """Allow creation, a fast-forward from the assigned history, or replay."""
    base = work.assignment.base
    tip = work.tip
    current = base if head is None else head
    for oid in (base, current, tip):
        if type(oid) is not str or not SHA1_ID.fullmatch(oid):
            raise BundleError("Expected full commit IDs")
    if base == tip or not work.intact():
        raise BundleError("Publication artifact mismatch")

    with _unpacked(work) as path:
        for oid in {base, current, tip}:
            require_commit(path, oid)
        if current != base:
            git(path, "merge-base", "--is-ancestor", base, current)
        if current != tip:
            git(path, "merge-base", "--is-ancestor", current, tip)
