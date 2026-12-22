"""The live core and its check, with both services and the container in memory."""

import json
import os
import time
from collections.abc import Callable, Generator
from pathlib import Path
from threading import Event, Thread
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from support_chat import request
from support_live import KEY, MODEL, GitHub, live_folder, rehearsal, script
from support_worker import FIXED, replies
from test_repositories import REPO
from test_runner import Fake
from typer.testing import CliRunner

from outpost import live
from outpost.adapters import openrouter_live
from outpost.adapters.compute import docker
from outpost.adapters.compute.docker import DockerError
from outpost.db.lock import core_lock
from outpost.features.handoff import Assignment
from outpost.features.installation import stop_marker
from outpost.features.tasks import TaskEngine
from outpost.kernel.tasks import State, TaskRequest
from outpost.surfaces.cli import app
from outpost.worker import main as worker

CHECK = script("check_live_cli")


class Threaded(Fake):
    """Run the real worker code in a thread, with its container replaced."""

    jobs: list[worker.Job]

    def __init__(
        self, endpoint: Callable[[], tuple[str, int]], pin: str, *, live_model: str
    ) -> None:
        super().__init__()
        self.endpoint, self.pin, self.model = endpoint, pin, live_model
        self.threads: list[Thread] = []

    def launch(self, assignment: Assignment, request: TaskRequest, token: Any) -> None:
        address, port = self.endpoint()
        job = worker.Job(
            address=address,
            port=port,
            pin=self.pin,
            number=assignment.number,
            session_id=assignment.session_id,
            token=token,
            base=assignment.base,
            prompt=request.prompt,
            live_model=self.model,
        )
        assert KEY.encode() not in job.encode()
        self.threads.append(Thread(target=self.work, args=[job]))
        self.threads[-1].start()

    def work(self, job: worker.Job) -> None:
        launch = MagicMock()
        launch.return_value.__enter__.return_value.run.side_effect = [
            b"RED",
            FIXED,
            b"PASS",
        ]
        worker.run(
            job.request,
            job.base,
            job.prompt,
            launch=launch,
            live_model=job.live_model,
            activity=lambda: None,
        )

    def close(self) -> None:
        for thread in self.threads:
            thread.join()


def exchange(text: str, turns: int, model: Callable[[bytes], bytes]) -> str:
    for index in range(turns):
        assert model(json.dumps(request(index)).encode())
    return "session/1"


@pytest.fixture
def remote() -> GitHub:
    return GitHub()


@pytest.fixture
def folder(
    tmp_path: Path, remote: GitHub, fake_validation_cli: Path
) -> Generator[Path]:
    agent = MagicMock()
    agent.exited.return_value = False
    agent.exchange.side_effect = exchange
    agent.api.return_value = replies("lib/add.sh")
    with (
        patch.object(live, "LocalCompute", Threaded),
        patch.object(live, "require_images"),
        patch.object(worker, "server") as server,
        patch.object(CHECK.signal, "signal"),
    ):
        server.return_value.__enter__.return_value = agent
        yield live_folder(tmp_path, remote)


# LIVE-1
def test_needs_approval(
    folder: Path, remote: GitHub, capsys: pytest.CaptureFixture[str]
) -> None:
    result = CliRunner().invoke(app, ["serve", str(folder)])
    # A colored terminal splits the option name.
    assert result.exit_code == 2 and "Real calls need" in result.output
    with pytest.raises(SystemExit) as stopped:
        CHECK.main([str(folder)])
    assert stopped.value.code == 2 and "--live" in capsys.readouterr().err
    assert not remote.calls


# LIVE-3 LIVE-4 LIVE-5
def test_one_draft_then_nothing(
    folder: Path, remote: GitHub, capsys: pytest.CaptureFixture[str]
) -> None:
    base = dict(remote.refs)
    with rehearsal(remote) as model:
        CHECK.main([str(folder), "--live"])
        assert not model.replies
    printed = capsys.readouterr().out
    url = f"https://github.com/{REPO}/pull/1"
    assert f"PASS live task: {url}" in printed and "3 model calls" in printed
    assert remote.refs == base and [p["state"] for p in remote.pulls] == ["closed"]
    assert remote.calls[-1] == "DELETE /installation/token"
    minted = [call for call in remote.calls if call.endswith("/access_tokens")]
    assert len(minted) == remote.calls.count("DELETE /installation/token") == 2
    for _, _, body, _ in model.requests[2:]:
        assert body["model"] == MODEL and body["provider"]["zdr"] is True
    engine = TaskEngine(folder / live.QUEUE, create=False)
    assert engine.get(1).state == State.SUCCEEDED and engine.daily_budget() == 20


# LIVE-5
def test_failed_task_is_removed(folder: Path, remote: GitHub) -> None:
    base = dict(remote.refs)
    remote.deny = f"POST /repos/{REPO}/pulls"
    with (
        rehearsal(remote),
        pytest.raises(SystemExit, match="stopped GitHub|without a draft"),
    ):
        CHECK.main([str(folder), "--live"])
    assert "DELETE /repos/tester/sample/git/refs/heads/outpost/1" in remote.calls
    assert remote.refs == base and not remote.pulls
    engine = TaskEngine(folder / live.QUEUE, create=False)
    assert engine.get(1).state == State.FAILED and not engine.pending_publications()
    # The stop outlives this run, before any further connection.
    assert stop_marker(folder / live.QUEUE).exists()
    remote.calls.clear()
    with rehearsal(remote), pytest.raises(SystemExit, match="earlier run stopped"):
        CHECK.main([str(folder), "--live"])
    assert not remote.calls


# LIVE-5
def test_failed_removal_names_branch(folder: Path, remote: GitHub) -> None:
    remote.deny = "DELETE /repos/"
    with rehearsal(remote), pytest.raises(SystemExit) as failed:
        CHECK.main([str(folder), "--live"])
    assert f"delete outpost/1 on {REPO} yourself" in str(failed.value.code)


# LIVE-5
def test_unreachable_cleanup_names_branch_and_cause(
    folder: Path, remote: GitHub
) -> None:
    """The draft is refused, then GitHub is down for the cleanup."""

    def finish(*args: Any) -> None:
        remote.down = "POST /app/installations"
        original(*args)

    original = CHECK._finish
    remote.deny = f"POST /repos/{REPO}/pulls"
    with (
        rehearsal(remote),
        patch.object(CHECK, "_finish", finish),
        pytest.raises(SystemExit) as failed,
    ):
        CHECK.main([str(folder), "--live"])
    message = str(failed.value.code)
    assert f"delete outpost/1 on {REPO} yourself" in message and "503" in message
    assert "First error: The" in message


# LIVE-4
def test_refuses_unfinished_task(folder: Path, remote: GitHub) -> None:
    task = TaskRequest(
        repository=REPO, prompt="x", budget_cents=5, time_limit_seconds=60
    )
    engine = TaskEngine(folder / live.QUEUE)
    engine.submit(task)
    with rehearsal(remote) as model:
        with pytest.raises(SystemExit, match="Task 1 is unfinished"):
            CHECK.main([str(folder), "--live"])
        assert not remote.calls and not model.requests
        engine.cancel(1)
        CHECK.main([str(folder), "--live"])
    assert engine.get(2).state == State.SUCCEEDED


def damage(folder: Path, name: str) -> None:
    path = folder / name
    match name:
        case "handoff.json":
            old = time.time() - 3601
            os.utime(path, (old, old))
        case "router-key":
            path.chmod(0o640)
        case "before_install.json":
            path.write_text(path.read_text().replace('"disposable": true', '"x": 1'))
        case "live.json":
            path.write_text(path.read_text().replace(REPO, "virajxp1/Outpost"))
        case _:
            folder.chmod(0o750)


# LIVE-2
@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("handoff.json", "over an hour old"),
        ("router-key", "readable only by you"),
        ("before_install.json", "GATE-1 through GATE-6"),
        ("live.json", "Check live.json"),
        ("folder", "chmod 700"),
    ],
)
def test_unsafe_setup(folder: Path, remote: GitHub, name: str, message: str) -> None:
    damage(folder, name)
    refuse(folder, remote, message)


# LIVE-2
@pytest.mark.parametrize(
    "name",
    [
        "live.json",
        "app.pem",
        "router-key",
        "recorded.json",
        "before_install.json",
        "handoff.json",
    ],
)
def test_missing_file(folder: Path, remote: GitHub, name: str) -> None:
    (folder / name).unlink()
    refuse(folder, remote, f"Missing {name}")


def refuse(folder: Path, remote: GitHub, message: str) -> None:
    """The command and the check stop before contacting either service."""
    with rehearsal(remote) as model, patch("signal.signal"):
        result = CliRunner().invoke(app, ["serve", str(folder), "--live"])
        assert result.exit_code == 1 and message in result.stderr
        assert KEY not in result.output
        with pytest.raises(SystemExit, match=message):
            CHECK.main([str(folder), "--live"])
    assert not remote.calls and not model.requests


# LIVE-2
def test_missing_images(folder: Path, remote: GitHub) -> None:
    with patch.object(live, "require_images", side_effect=DockerError("pull x")):
        refuse(folder, remote, "pull x")


# LIVE-2
def test_one_core(folder: Path, remote: GitHub) -> None:
    with core_lock(folder / live.QUEUE):
        refuse(folder, remote, "in use")


# LIVE-2
def test_uncapped_key(folder: Path, remote: GitHub) -> None:
    with (
        rehearsal(remote),
        patch.object(openrouter_live, "MAX_KEY_USD", 0.5),
        pytest.raises(SystemExit, match="credit limit"),
    ):
        CHECK.main([str(folder), "--live"])
    assert not remote.calls


# LIVE-3
def test_stops_before_access_expires(folder: Path, remote: GitHub) -> None:
    urls: list[str] = []
    with (
        rehearsal(remote),
        patch.object(live, "_RUN_SECONDS", 0),
        pytest.raises(live.SetupError, match="Start again"),
    ):
        live.run(folder, Event(), urls.append)
    assert len(urls) == 1 and remote.calls[-1] == "DELETE /installation/token"


# LIVE-3
def test_sleep_counts_towards_the_limit(folder: Path, remote: GitHub) -> None:
    now = time.time()

    def sleep_an_hour(url: str) -> None:
        clock.time.return_value = now + 3600

    with (
        rehearsal(remote),
        patch.object(live, "time") as clock,
        pytest.raises(live.SetupError, match="Start again"),
    ):
        clock.time.return_value = now
        live.run(folder, Event(), sleep_an_hour)


# LIVE-2
def test_images_need_arm64_and_a_pull() -> None:
    def call(*args: str) -> str:
        if args[2] == "image" and args[-1] == docker.CODE_IMAGE:
            raise DockerError("no such image")
        return arch

    with (
        patch.object(docker, "local_host", return_value="unix:///fake"),
        patch.object(docker, "_call", call),
    ):
        arch = "arm64"
        with pytest.raises(DockerError, match=f"pull {docker.CODE_IMAGE}"):
            docker.require_images()
        arch = "amd64"
        with pytest.raises(DockerError, match="arm64"):
            docker.require_images()


# LIVE-3
def test_serve_command(folder: Path) -> None:
    def run(root: Path, stop: Event, ready: Callable[[str], None]) -> None:
        ready("http://127.0.0.1:1")
        assert not stop.is_set()

    with patch.object(live, "run", run), patch("signal.signal"):
        result = CliRunner().invoke(app, ["serve", str(folder), "--live"])
    assert result.exit_code == 0
    token = folder.resolve() / live.OWNER_TOKEN
    assert result.stdout == f"--core http://127.0.0.1:1 --token-file {token}\n"
