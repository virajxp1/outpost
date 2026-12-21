import io
import json
from pathlib import Path

import pytest

from outpost.adapters.compute.docker import ALPINE
from outpost.adapters.git import BundleError, git
from outpost.features.bundles import MAX_BASE_BYTES, validate_result
from outpost.worker.repository import checkout, proposal


def fixture(path: Path, *, unsafe: str = "") -> tuple[str, bytes]:
    path.mkdir()
    git(path, "init", "--template=", "--object-format=sha1", "-b", "base")
    (path / "answer.txt").write_text("wrong\n")
    (path / "test.sh").write_text("grep -qx right answer.txt && printf PASS\n")
    (path / ".devcontainer.json").write_text(json.dumps({"image": ALPINE}))
    if unsafe == "hook":
        (path / ".devcontainer.json").write_text(
            json.dumps({"image": ALPINE, "postCreateCommand": "touch x"})
        )
    elif unsafe == "script":
        (path / "test.sh").write_text("exit 0")
    elif unsafe == "config":
        (path / "opencode.json").write_text("{}")
    elif unsafe == "symlink":
        (path / "answer.txt").unlink()
        (path / "answer.txt").symlink_to("wrong\n")
    git(path, "add", ".")
    git(
        path,
        "-c",
        "user.name=x",
        "-c",
        "user.email=x@example.org",
        "commit",
        "-m",
        "base",
    )
    return (
        git(path, "rev-parse", "HEAD").decode().strip(),
        git(path, "bundle", "create", "--version=2", "-", "refs/heads/base"),
    )


@pytest.mark.usefixtures("validation_cli")
# WORKER-3
def test_assigned_checkout(tmp_path: Path) -> None:
    source = tmp_path / "source"
    base, data = fixture(source)
    work = tmp_path / "work"
    snapshot = checkout(work, data, base)
    assert (
        snapshot.get(".devcontainer.json")
        == (source / ".devcontainer.json").read_bytes()
    )
    assert sorted(p.name for p in work.iterdir()) == ["answer.txt", "test.sh"]
    assert (work / "answer.txt").read_bytes() == b"wrong\n"
    with pytest.raises(BundleError):
        proposal(work, base)
    answer = work / "answer.txt"
    answer.write_bytes(b"x" * 4097)
    with pytest.raises(BundleError):
        proposal(work, base)
    answer.unlink()
    answer.symlink_to(work / "test.sh")
    with pytest.raises(BundleError):
        proposal(work, base)
    answer.unlink()
    answer.write_text("right\n")
    result, tested = proposal(work, base)
    assert tested == b"right\n"
    accepted = validate_result(
        io.BytesIO(result), base, 1, max_bytes=MAX_BASE_BYTES, max_commits=1
    )
    git(source, "bundle", "unbundle", "-", data=result)
    assert git(source, "rev-parse", accepted.tip + "^").decode().strip() == base
    assert git(source, "diff", "--name-only", base, accepted.tip) == b"answer.txt\n"
    assert git(source, "show", accepted.tip + ":answer.txt") == b"right\n"


# WORKER-3
@pytest.mark.parametrize("unsafe", ["script", "config", "symlink", "hook"])
def test_unsafe_tree(tmp_path: Path, unsafe: str) -> None:
    base, data = fixture(tmp_path / "source", unsafe=unsafe)
    with pytest.raises(BundleError):
        checkout(tmp_path / "work", data, base)


# WORKER-3
def test_wrong_base(tmp_path: Path) -> None:
    _, data = fixture(tmp_path / "source")
    with pytest.raises(BundleError):
        checkout(tmp_path / "work", data, "0" * 40)
