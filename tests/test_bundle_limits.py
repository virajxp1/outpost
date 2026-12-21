"""Resource boundaries for the offline handoff."""

import fcntl
import io
import os
import resource
import tempfile
import time
from pathlib import Path

import pytest
from test_bundles import bundle, commit, git, receive
from test_bundles import repo as repo

from outpost.features.bundles import BundleError, export_base, validate_result


# BUNDLE-5, BUNDLE-4
@pytest.mark.usefixtures("validation_cli")
def test_exact_limits(repo: Path) -> None:
    base = commit(repo, "start")
    size = len(export_base(repo, base, max_bytes=100_000))
    assert len(export_base(repo, base, max_bytes=size)) == size
    with pytest.raises(BundleError):
        export_base(repo, base, max_bytes=size - 1)
    tip = commit(repo, "end")
    data = bundle(repo)
    # The assigned ref is longer than the worker ref. Add an unreachable
    # commit so that the intake (not the output) exactly fills the budget.
    extra = commit(repo, "extra")
    padded = bundle(repo).replace(extra.encode(), tip.encode(), 1)
    result = validate_result(
        io.BytesIO(padded), base, 17, max_bytes=len(padded), max_commits=1
    )
    assert result.tip == tip
    final = receive(repo, "-exact", result.bundle, "outpost/17")
    assert git(final, "show-ref") == f"{tip} refs/heads/outpost/17\n".encode()
    size = len(result.bundle)
    assert len(data) <= size
    assert (
        validate_result(io.BytesIO(data), base, 17, max_bytes=size, max_commits=1)
        == result
    )
    with pytest.raises(BundleError):
        validate_result(io.BytesIO(data), base, 17, max_bytes=size - 1, max_commits=1)


# BUNDLE-5
def test_stream_stops_at_first_excess_byte() -> None:
    stream = io.BytesIO(b"x" * 300_000)
    with pytest.raises(BundleError):
        validate_result(stream, "a" * 40, 1, max_bytes=70_000, max_commits=1)
    assert stream.tell() == 70_001


# BUNDLE-6
@pytest.mark.usefixtures("validation_cli")
def test_expansion(repo: Path) -> None:
    base = commit(repo, "start")
    commit(repo, "big", "a" * (33 << 20))
    tip = commit(repo, "more", "b" * (33 << 20))
    data = bundle(repo)
    assert len(data) < 100_000
    with pytest.raises(BundleError, match="expanded"):
        validate_result(io.BytesIO(data), base, 1, max_bytes=100_000, max_commits=2)
    with pytest.raises(BundleError, match="expanded"):
        export_base(repo, tip, max_bytes=100_000)


# BUNDLE-7
def test_stalled_input(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("outpost.adapters.validation.WALL_SECONDS", 0.1)
    reader, writer = os.pipe()
    with io.FileIO(reader) as stream, io.FileIO(writer, "w") as sender:
        sender.write(b"prefix")
        start = time.monotonic()
        with pytest.raises(BundleError, match="timed out"):
            validate_result(stream, "a" * 40, 1, max_bytes=1000, max_commits=1)
        assert time.monotonic() - start < 2


# BUNDLE-5
@pytest.mark.parametrize("size,count", [(16 * 1024**2 + 1, 1), (1, 65)])
def test_hard_limits(size: int, count: int) -> None:
    stream = io.BytesIO(b"input")
    with pytest.raises(BundleError):
        validate_result(stream, "a" * 40, 1, max_bytes=size, max_commits=count)
    assert stream.tell() == 0


# BUNDLE-7
@pytest.mark.parametrize(
    "fault", ["partial", "truncated", "oversize", "timeout", "cleanup"]
)
def test_no_artifact_on_failure(
    repo: Path, fake_validation_cli: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    base = commit(repo, "start")
    commit(repo, "end")
    if fault == "cleanup":
        monkeypatch.setenv("OUTPOST_FAKE_PS", "fail")
    else:
        monkeypatch.setenv("OUTPOST_FAKE_RUN", fault)
    if fault == "timeout":
        monkeypatch.setattr("outpost.adapters.validation.WALL_SECONDS", 1)
    data = io.BytesIO(bundle(repo))
    scratch = repo / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    start = time.monotonic()
    with pytest.raises(BundleError) as error:
        validate_result(data, base, 1, max_bytes=100_000, max_commits=1)
    assert time.monotonic() - start < 5
    assert "private" not in str(error.value)
    if fault == "oversize":
        assert "too large" in str(error.value)
    if fault == "truncated":
        assert "Incomplete" in str(error.value)
    calls = fake_validation_cli.read_text()
    assert '"run"' in calls
    assert '"ps"' in calls
    assert "--mount" not in calls
    assert not list(scratch.iterdir())
    assert not list(repo.glob("*.bundle"))


# BUNDLE-6
def test_container_limits(repo: Path, fake_validation_cli: Path) -> None:
    import json

    base = commit(repo, "start")
    export_base(repo, base, max_bytes=100_000)
    commit(repo, "end")
    reader, writer = os.pipe()
    with io.FileIO(reader) as stream:
        with io.FileIO(writer, "w") as sender:
            sender.write(bundle(repo))
        validate_result(stream, base, 1, max_bytes=100_000, max_commits=1)
    export, _, proposal, _ = [
        json.loads(line) for line in fake_validation_cli.read_text().splitlines()
    ]
    for command in (export, proposal):
        assert {
            "--memory=256m",
            "--memory-swap=256m",
            "--cpus=1",
            "--pids-limit=16",
            "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=96m,mode=1777",
            "--ipc=none",
            "--network=none",
            "--read-only",
            "--pull=never",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user=65534:65534",
            "--rm",
            "--log-driver=none",
        } <= set(command)
    objects = (repo / ".git/objects").resolve()
    assert f"--mount=type=bind,src={objects},dst=/source-objects,readonly" in export
    assert not any(arg.startswith(("--mount", "-v")) for arg in proposal)


# BUNDLE-6
@pytest.mark.usefixtures("validation_cli")
def test_pack_count(repo: Path) -> None:
    base = commit(repo, "start")
    commit(repo, "end")
    data = bytearray(bundle(repo))
    offset = data.index(b"\n\nPACK") + 10
    data[offset : offset + 4] = (50_001).to_bytes(4)
    with pytest.raises(BundleError, match="Too many objects"):
        validate_result(io.BytesIO(data), base, 1, max_bytes=100_000, max_commits=1)


# BUNDLE-7
def test_cleanup_after_timeout(
    fake_validation_cli: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OUTPOST_FAKE_RUN", "timeout")
    monkeypatch.setenv("OUTPOST_FAKE_PS", "late")
    monkeypatch.setattr("outpost.adapters.validation.WALL_SECONDS", 1)
    with pytest.raises(BundleError, match="timed out"):
        validate_result(io.BytesIO(b"bad"), "a" * 40, 1, max_bytes=100, max_commits=1)
    calls = fake_validation_cli.read_text()
    assert '"rm", "--force"' in calls
    assert calls.count('"ps"') >= 3


# BUNDLE-5
@pytest.mark.usefixtures("validation_cli")
def test_upload_descriptor(repo: Path) -> None:
    base = commit(repo, "start")
    tip = commit(repo, "end")
    with tempfile.TemporaryFile() as upload:
        upload.write(bundle(repo))
        upload.seek(0)
        soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
        minimum = 1024 if soft > 1024 or soft == resource.RLIM_INFINITY else 0
        with io.FileIO(fcntl.fcntl(upload, fcntl.F_DUPFD, minimum)) as stream:
            result = validate_result(stream, base, 1, max_bytes=100_000, max_commits=1)
            assert result.tip == tip
