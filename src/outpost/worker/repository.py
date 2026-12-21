"""Admit only the recorded fixture and commit the agent's answer to it."""

import re
from pathlib import Path

from outpost.adapters.compute.devcontainer import Snapshot, parse
from outpost.adapters.git import BundleError, git, index_pack, require_commit
from outpost.features.bundles import MAX_BASE_BYTES

_FIXTURE = {
    "answer.txt": b"wrong\n",
    "test.sh": b"grep -qx right answer.txt && printf PASS\n",
}
MAX_ANSWER = 4096
_CONFIG = ".devcontainer.json"


def checkout(repo: Path, data: bytes, base: str) -> Snapshot:
    """Import a trusted core export inside a fresh private temporary directory."""
    header = f"# v2 git bundle\n{base} refs/heads/base\n\n".encode()
    if (
        len(data) > MAX_BASE_BYTES
        or not re.fullmatch("[0-9a-f]{40}", base)
        or not data.startswith(header + b"PACK")
    ):
        raise BundleError("Expected only the assigned base")
    repo.mkdir()
    git(repo, "init", "--bare", "--template=", "--object-format=sha1")
    index_pack(repo, data, len(header))
    require_commit(repo, base)
    entries = git(repo, "ls-tree", "-z", "--format=%(objectmode) %(path)", base)
    expected = sorted([*_FIXTURE, _CONFIG])
    if entries != b"".join(f"100644 {name}\0".encode() for name in expected):
        raise BundleError("Expected regular fixture files only")
    files = {name: git(repo, "cat-file", "blob", f"{base}:{name}") for name in expected}
    if any(files[name] != contents for name, contents in _FIXTURE.items()):
        raise BundleError("Unexpected fixture contents")
    snapshot = Snapshot.of(files)
    if parse(snapshot).commands:
        raise BundleError("Fixture setup must not modify the test")
    return snapshot


def proposal(repo: Path, base: str, answer: bytes) -> bytes:
    """Commit only the agent's answer, preserving the rest of the base tree."""
    if len(answer) > MAX_ANSWER or answer == _FIXTURE["answer.txt"]:
        raise BundleError("Expected a bounded change")
    git(repo, "read-tree", base)
    blob = git(repo, "hash-object", "-w", "--stdin", data=answer).decode().strip()
    git(repo, "update-index", "--cacheinfo", f"100644,{blob},answer.txt")
    tree = git(repo, "write-tree").decode().strip()
    tip = git(
        repo,
        "-c",
        "user.name=Outpost",
        "-c",
        "user.email=worker@example.invalid",
        "commit-tree",
        tree,
        "-p",
        base,
        "-m",
        "Fix fixture answer",
    )
    ref = "refs/heads/result"
    git(repo, "update-ref", ref, tip.decode().strip())
    data = git(repo, "bundle", "create", "--version=2", "-", ref)
    if len(data) > MAX_BASE_BYTES:
        raise BundleError("Proposal too large")
    return data
