"""Launch and remove local worker processes without Docker."""

import io
import json
import sys
from collections.abc import Callable
from http.client import BadStatusLine
from pathlib import Path
from subprocess import TimeoutExpired
from time import monotonic, sleep
from unittest.mock import MagicMock, patch

import pytest
from pydantic import SecretStr

from outpost.adapters.compute import docker
from outpost.adapters.compute.docker import Docker, DockerError
from outpost.features import local
from outpost.features.handoff import Assignment
from outpost.features.local import LocalCompute
from outpost.kernel.images import Environment
from outpost.kernel.tasks import TaskRequest
from outpost.worker import main

SID = "5" * 32
PIN = "b" * 64
JOB = Assignment(1, SID, "team/repo", "a" * 40)
REQUEST = TaskRequest(
    repository="team/repo", prompt="private é", time_limit_seconds=9, budget_cents=9
)
_RECORD = """
import json, os, sys, time
from pathlib import Path
path = Path(sys.argv[1])
record = [json.load(sys.stdin), sys.argv, dict(os.environ)]
path.with_suffix(".part").write_text(json.dumps(record))
path.with_suffix(".part").rename(path)
time.sleep(float(sys.argv[2]))
sys.exit(int(sys.argv[3]))
"""


def launch(path: Path, *, seconds: str, code: str = "0") -> LocalCompute:
    command = (sys.executable, "-c", _RECORD, str(path), seconds, code)
    compute = LocalCompute(lambda: ("127.0.0.1", 7), PIN, command=command)
    compute.launch(JOB, REQUEST, SecretStr("session-token"))
    until(path.exists)
    return compute


def until(ready: Callable[[], bool]) -> None:
    deadline = monotonic() + 10
    while not ready():
        assert monotonic() < deadline
        sleep(0.02)


@pytest.fixture(autouse=True)
def temporary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "temporary"
    path.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(path))
    return path


# WORKER-6
def test_private_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "core-credential")
    compute = launch(tmp_path / "job", seconds="0")
    job, args, environment = json.loads((tmp_path / "job").read_text())
    assert job == dict(
        address="127.0.0.1",
        port=7,
        pin=PIN,
        number=1,
        session_id=SID,
        token="session-token",
        base="a" * 40,
        prompt="private é",
        continued=False,
        real_repository=False,
    )
    assert "GITHUB_TOKEN" not in environment and "PATH" in environment
    assert "session-token" not in str(args) + str(environment)
    assert "session-token" not in repr(main.Job.model_validate_json(json.dumps(job)))
    assert compute.stop_calls(SID) == {}


# WORKER-8
def test_live_model_launch(tmp_path: Path) -> None:
    command = (sys.executable, "-c", _RECORD, str(tmp_path / "job"), "0", "0")
    compute = LocalCompute(
        lambda: ("127.0.0.1", 7),
        PIN,
        command=command,
        live_model="vendor/model",
    )
    compute.launch(JOB, REQUEST, SecretStr("session-token"))
    until((tmp_path / "job").exists)
    job, _, _ = json.loads((tmp_path / "job").read_text())
    assert job["live_model"] == "vendor/model"


# INSTALL-8
def test_real_launch_passes_the_environment(tmp_path: Path) -> None:
    command = (sys.executable, "-c", _RECORD, str(tmp_path / "job"), "0", "0")
    where = (lambda: ("127.0.0.1", 7), PIN)
    with pytest.raises(ValueError, match="environment"):
        LocalCompute(*where, live_model="vendor/model", real_repository=True)
    environment = Environment(
        image="node-22-alpine", folders=("web",), checks=("npm test",)
    )
    # The draft would name checks that never ran.
    with pytest.raises(ValueError, match="environment"):
        LocalCompute(*where, live_model="vendor/model", environment=environment)
    compute = LocalCompute(
        *where,
        command=command,
        live_model="vendor/model",
        real_repository=True,
        environment=environment,
    )
    assert compute.checks == ("npm test",) and LocalCompute(*where).checks == ()
    assert compute.deadline_seconds == 3600
    assert LocalCompute(*where).deadline_seconds == 1800
    compute.launch(JOB, REQUEST, SecretStr("session-token"))
    until((tmp_path / "job").exists)
    job, _, _ = json.loads((tmp_path / "job").read_text())
    assert job["environment"] == {
        "image": "node-22-alpine",
        "folders": ["web"],
        "checks": ["npm test"],
        "check_seconds": 300,
    }
    assert main.Job.model_validate_json(json.dumps(job)).environment


# WORKER-4
def test_continuation_launch(tmp_path: Path) -> None:
    command = (sys.executable, "-c", _RECORD, str(tmp_path / "job"), "0", "0")
    compute = LocalCompute(lambda: ("127.0.0.1", 7), PIN, command=command)
    compute.launch(
        Assignment(2, SID, "team/repo", "a" * 40, root_number=1),
        REQUEST,
        SecretStr("session-token"),
    )
    until((tmp_path / "job").exists)
    job, _, _ = json.loads((tmp_path / "job").read_text())
    assert (
        job["continued"] is True
        and main.Job.model_validate_json(json.dumps(job)).continued
    )


# WORKER-7
@pytest.mark.parametrize(
    ("seconds", "code", "uncertain"),
    [("0", "0", False), ("0", "1", True), ("60", "0", True)],
)
def test_delete(
    tmp_path: Path, temporary: Path, seconds: str, code: str, uncertain: bool
) -> None:
    compute = launch(tmp_path / "job", seconds=seconds, code=code)
    environment = json.loads((tmp_path / "job").read_text())[2]
    scratch = Path(environment["TMPDIR"])
    assert scratch.parent == temporary and scratch.stat().st_mode & 0o077 == 0
    (scratch / "objects.git").mkdir()  # A killed worker leaves these behind.
    worker = compute._workers[SID]  # pyright: ignore[reportPrivateUsage]
    if seconds == "0":
        until(lambda: compute.exited(SID))
    else:
        assert not compute.exited(SID)
    assert not compute.exited("6" * 32)
    with patch.object(local, "Docker") as fake:
        remove = fake.return_value.remove_devcontainer
        remove.side_effect = DockerError
        with pytest.raises(OSError, match="unconfirmed"):
            compute.delete(SID)
        assert worker.poll() is not None
        remove.side_effect = None
        compute.close()
        compute.close()  # Nothing is left to remove.
        assert remove.call_count == 2 and not list(temporary.iterdir())
        scratch.mkdir()
        assert remove.call_args_list[0].args == (SID,)
        assert remove.call_args_list[0].kwargs == {"uncertain": uncertain}
        # A restarted core has no process handle and must assume the worst.
        LocalCompute(lambda: ("", 0), "").delete(SID)
        assert remove.call_args.kwargs == {"uncertain": True}
        assert not scratch.exists()


# WORKER-7
# CANARY-3
def test_close_retries_only_failed_sessions() -> None:
    compute = LocalCompute(lambda: ("127.0.0.1", 7), PIN)
    other = "6" * 32
    with patch.object(local.subprocess, "Popen"), patch.object(local, "Docker") as fake:
        compute.launch(JOB, REQUEST, SecretStr("first"))
        compute.launch(
            Assignment(2, other, JOB.repository, JOB.base), REQUEST, SecretStr("second")
        )
        remove = fake.return_value.remove_devcontainer
        remove.side_effect = [DockerError, None, None]
        with pytest.raises(OSError, match="unconfirmed"):
            compute.close()
        assert [call.args for call in remove.call_args_list] == [(SID,), (other,)]
        compute.close()
        assert [call.args for call in remove.call_args_list] == [
            (SID,),
            (other,),
            (SID,),
        ]


# WORKER-7
def test_stuck_worker_is_retried() -> None:
    compute = LocalCompute(lambda: ("", 0), "")
    worker = MagicMock(pid=1)
    worker.poll.return_value = None
    worker.wait.side_effect = TimeoutExpired("worker", 10)
    compute._workers[SID] = worker  # pyright: ignore[reportPrivateUsage]
    with patch.object(local.os, "killpg"), pytest.raises(OSError, match="stop"):
        compute.delete(SID)


# WORKER-7
def test_remove_only_this_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCKER_HOST", "unix:///fake")
    calls: list[tuple[str, ...]] = []
    present = ["c" * 64]

    def call(*args: str, **_: object) -> str:
        calls.append(args)
        if "rm" in args:
            present.clear()
        return "\n".join(present) if "ps" in args else ""

    monkeypatch.setattr(docker, "_call", call)
    Docker().remove_devcontainer(SID, uncertain=False)
    assert {
        "--filter=label=outpost.devcontainer",
        f"--filter=label=outpost.session={SID}",
    } <= set(calls[0])
    assert [c[-1] for c in calls if "rm" in c] == ["c" * 64]
    with pytest.raises(DockerError):
        Docker().remove_devcontainer("*", uncertain=False)


# WORKER-6
def test_worker_requests() -> None:
    job = main.Job(
        address="127.0.0.1",
        port=7,
        pin=PIN,
        number=1,
        session_id=SID,
        token=SecretStr("session-token"),
        base="a" * 40,
        prompt="private",
    )
    with patch.object(main, "pinned_request", return_value=(200, b"ok")) as send:
        for action, method in (("base", "GET"), ("model", "POST")):
            assert job.request(action, b"x") == b"ok"
            path = f"/tasks/1/{SID}/{action}"
            assert send.call_args.args == (
                "127.0.0.1",
                7,
                PIN,
                method,
                path,
                "session-token",
                b"x",
            )
        send.return_value = (401, b"")
        with pytest.raises(PermissionError):
            job.request("heartbeat", b"")
        send.return_value = (503, b"")
        with pytest.raises(OSError) as unavailable:
            job.request("heartbeat", b"")
        assert not isinstance(unavailable.value, PermissionError)
        send.side_effect = BadStatusLine("private")
        with pytest.raises(OSError, match="invalid core reply"):
            job.request("heartbeat", b"")


# WORKER-6
def test_worker_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    def start(data: bytes) -> str:
        monkeypatch.setattr("sys.stdin", MagicMock(buffer=io.BytesIO(data)))
        with pytest.raises(SystemExit) as stop:
            main.main()
        return str(stop.value.code)

    assert start(b'{"prompt": "private"}') == "Worker stopped: ValidationError"
    job = dict(
        address="127.0.0.1",
        port=7,
        pin=PIN,
        number=1,
        session_id=SID,
        token="session-token",
        base="a" * 40,
        prompt="private",
    )
    with patch.object(main, "run", side_effect=OSError("private")) as run:
        assert start(json.dumps(job).encode()) == "Worker stopped: OSError"
    assert run.call_args.args[1:] == ("a" * 40, "private")
    assert run.call_args.kwargs["launch"].keywords == dict(
        opencode=True, session_id=SID
    )
