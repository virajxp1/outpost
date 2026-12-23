"""Check publication against the core's rebuilt, self-contained bundle."""

import re
from pathlib import Path
from tempfile import TemporaryDirectory

from outpost.adapters.git import (
    BundleError,
    git,
    index_pack,
    require_commit,
)
from outpost.features.handoff import Work
from outpost.kernel.validation import SHA1_PATTERN


def verify(work: Work, head: str | None) -> None:
    """Allow creation, a fast-forward from the assigned history, or replay."""
    base = work.assignment.base
    tip = work.tip
    current = base if head is None else head
    for oid in (base, current, tip):
        if type(oid) is not str or not re.fullmatch(SHA1_PATTERN, oid):
            raise BundleError("Expected full commit IDs")
    if base == tip or not work.intact():
        raise BundleError("Publication artifact mismatch")

    with TemporaryDirectory() as temp:
        path = Path(temp)
        git(path, "init", "--bare", "--template=", "--object-format=sha1")
        index_pack(path, work.data, len(work.header))
        for oid in {base, current, tip}:
            require_commit(path, oid)
        if current != base:
            git(path, "merge-base", "--is-ancestor", base, current)
        if current != tip:
            git(path, "merge-base", "--is-ancestor", current, tip)
