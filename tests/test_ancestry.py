"""Exercise publication checks with real Git history."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest
from test_bundles import bundle, commit, git, validate

from outpost.adapters.git import BundleError
from outpost.features.ancestry import verify
from outpost.features.handoff import Assignment, Work


# PUB-2
@pytest.mark.usefixtures("validation_cli")
def test_publication_ancestry(tmp_path: Path) -> None:
    git(tmp_path, "init", "--template=", "--object-format=sha1", "-b", "result")
    previous = commit(tmp_path, "initial")
    base = commit(tmp_path, "base")
    head = commit(tmp_path, "checkpoint")
    tip = commit(tmp_path, "result")
    data = validate(bundle(tmp_path), base, 2)
    assigned = Assignment(17, "session", "tester/sample", base)
    work = Work(assigned, tip, sha256(data).hexdigest(), data)
    for current in (None, base, head, tip):
        verify(work, current)
    for invalid in (previous, head[:8], "--all", "", "f" * 40):
        with pytest.raises(BundleError):
            verify(work, invalid)
    for corrupt in (
        replace(work, digest="0" * 64),
        replace(work, tip=head),
        replace(work, assignment=replace(assigned, number=18)),
        replace(work, assignment=replace(assigned, base=tip)),
        replace(work, assignment=replace(assigned, base="e" * 40)),
    ):
        with pytest.raises(BundleError):
            verify(corrupt, None)
