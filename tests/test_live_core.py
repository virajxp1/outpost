"""The live core and its check, with both services and the container in memory."""

import json
import signal
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from threading import Event, Thread, Timer
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError
from support import Clock, core_clock
from support_chat import request
from support_live import (
    KEY,
    MODEL,
    SUBJECT,
    GitHub,
    live_folder,
    owner_check,
    rehearsal,
    script,
)
from support_worker import FIXED, replies
from test_repositories import NUMBER, OLD_GRANTS, READS, REPO
from test_runner import Fake
from typer.testing import CliRunner

from outpost import live
from outpost.adapters import github_live, openrouter_live
from outpost.adapters.compute import docker
from outpost.adapters.compute.docker import DockerError
from outpost.db.lock import CoreRunning, core_lock
from outpost.features import live_policy
from outpost.features.handoff import Assignment
from outpost.features.installation import stop_marker
from outpost.features.keep_awake import KeepAwake
from outpost.features.owner_check import FILE, OwnerCheck
from outpost.features.tasks import TaskEngine
from outpost.kernel.images import Environment
from outpost.kernel.tasks import FINAL, State, TaskRequest
from outpost.surfaces.cli import app
from outpost.worker import main as worker

CHECK = script("check_live_cli")


class Threaded(Fake):
    """Run the real worker code in a thread, with its container replaced."""

    jobs: list[worker.Job]

    def __init__(
        self,
        endpoint: Callable[[], tuple[str, int]],
        pin: str,
        *,
        live_model: str,
        real_repository: bool,
        environment: Environment | None,
    ) -> None:
        super().__init__()
        assert not real_repository and environment is None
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
            b"PASS\n0",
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
    root = live_folder(tmp_path, remote)
    # Keep the check's age relative to the fixture, with a ticking deadline.
    now = json.loads((root / FILE).read_bytes())["checked_at"]
    start = time.monotonic()
    agent = MagicMock()
    agent.exited.return_value = False
    agent.exchange.side_effect = exchange
    agent.api.return_value = replies("lib/add.sh")
    with (
        core_clock(Clock(now)),
        patch.object(live, "SERVED", {(REPO, NUMBER): live.WORKERS}),
        patch.object(
            live, "time", SimpleNamespace(time=lambda: now + (time.monotonic() - start))
        ),
        patch.object(live, "LocalCompute", Threaded),
        # Never start the real caffeinate.
        patch.object(live, "KeepAwake", partial(KeepAwake, platform="linux")),
        patch.object(live, "require_images"),
        patch.object(worker, "server") as server,
        patch.object(CHECK.signal, "signal"),
    ):
        server.return_value.__enter__.return_value = agent
        yield root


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
    # Each operation used its own tokens and left none.
    assert len(remote.minted) == remote.calls.count("DELETE /installation/token") > 9
    assert not remote.tokens
    for path in folder.rglob("*"):
        assert not path.is_file() or b"ghs_synthetic" not in path.read_bytes()
    chats = [body for _, _, body, _ in model.requests if body]
    assert len(chats) == 3
    for body in chats:
        assert body["model"] == MODEL and body["provider"]["zdr"] is True
    engine = TaskEngine(folder / live.QUEUE, create=False)
    assert engine.get(1).state == State.SUCCEEDED and engine.daily_budget() == 20


# LIVE-10
def test_core_keeps_the_mac_awake(folder: Path, remote: GitHub) -> None:
    starter = MagicMock()
    starter.return_value.poll.return_value = None
    keeper = partial(KeepAwake, starter=starter, platform="darwin")
    with rehearsal(remote), patch.object(live, "KeepAwake", keeper):
        CHECK.main([str(folder), "--live"])
    starter.assert_called_once_with()
    starter.return_value.kill.assert_called_once_with()


# LIVE-10
def test_core_checks_the_process_regularly(folder: Path, remote: GitHub) -> None:
    stop = Event()

    def check(_: KeepAwake) -> None:
        stop.set()

    with (
        rehearsal(remote),
        patch.object(live, "_RUN_SECONDS", 20),
        patch.object(KeepAwake, "check", check),
    ):
        live.run(folder, stop, lambda _: None)


# LIVE-5
def test_failed_task_is_removed(folder: Path, remote: GitHub) -> None:
    base = dict(remote.refs)
    remote.deny = f"POST /repos/{REPO}/pulls"
    with (
        rehearsal(remote),
        pytest.raises(SystemExit, match="HTTP 403|HTTP|denied"),
    ):
        CHECK.main([str(folder), "--live"])
    assert "DELETE /repos/tester/sample/git/refs/heads/outpost/1" in remote.calls
    assert remote.refs == base and not remote.pulls
    engine = TaskEngine(folder / live.QUEUE, create=False)
    assert engine.get(1).state == State.FAILED and not engine.pending_publications()
    # A refused draft held the work, which this check then gave up.
    assert not stop_marker(folder / live.QUEUE).exists()
    stop_marker(folder / live.QUEUE).touch()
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
    assert "First error: denied" in message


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


def test_rehearsal_refuses_real_connections(remote: GitHub) -> None:
    with rehearsal(remote), pytest.raises(AssertionError):
        github_live.HTTPSConnection("api.github.com", timeout=10)


def damage(folder: Path, name: str) -> None:
    path = folder / name
    match name:
        case "router-key" | "app.pem":
            path.chmod(0o640)
        case "live.json":
            path.write_text(path.read_text().replace(REPO, "virajxp1/Outpost"))
        case "repo-check.json":
            path.chmod(0o644)
        case _:
            folder.chmod(0o750)


# LIVE-2
@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("repo-check.json", "check is missing or unreadable"),
        ("router-key", "readable only by you"),
        ("app.pem", "readable only by you"),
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
def test_lock_before_services(folder: Path, remote: GitHub) -> None:
    def route(root: Path, config: live.Settings, *_: object) -> Any:
        with pytest.raises(CoreRunning), core_lock(folder / live.QUEUE):
            pass
        raise live.SetupError("stop route")

    with rehearsal(remote), patch.object(live, "_route", route):
        with pytest.raises(live.SetupError, match="stop route"):
            live.run(folder, Event(), lambda _: None)
    assert not remote.calls and not (folder / live.QUEUE).exists()


# LIVE-2
def test_uncapped_key(folder: Path, remote: GitHub) -> None:
    with (
        rehearsal(remote),
        patch.object(openrouter_live, "MAX_KEY_USD", 0.5),
        pytest.raises(SystemExit, match="credit limit"),
    ):
        CHECK.main([str(folder), "--live"])
    assert not remote.calls and not (folder / live.QUEUE).exists()


# LIVE-2
def test_accepted_key_limits(
    folder: Path, remote: GitHub, capsys: pytest.CaptureFixture[str]
) -> None:
    wide = {"limit": 50, "limit_reset": "monthly", "expires_at": None}
    warning = "credit limit 50 USD, reset monthly, expiry none"
    with rehearsal(remote, **wide) as model:
        CHECK.main([str(folder), "--live", "--accept-key-limits"])
        assert not model.replies
    printed = capsys.readouterr()
    assert warning in printed.err and "PASS live task" in printed.out
    # The settings still bound the spend.
    engine = TaskEngine(folder / live.QUEUE, create=False)
    assert engine.daily_budget() == 20
    with (
        rehearsal(remote, **wide),
        patch("signal.signal"),
        patch.object(live, "_RUN_SECONDS", 0),
    ):
        options = ["serve", str(folder), "--live"]
        refused = CliRunner().invoke(app, options)
        assert refused.exit_code == 1 and "credit limit to $1" in refused.stderr
    with (
        rehearsal(remote, **wide),
        patch("signal.signal"),
        patch.object(live, "_RUN_SECONDS", 0),
    ):
        served = CliRunner().invoke(app, [*options, "--accept-key-limits"])
    assert warning in served.stderr and "--core http" in served.stdout
    assert KEY not in served.output + printed.err + printed.out


# LIVE-4
def test_daily_limit_below_budget(folder: Path, remote: GitHub) -> None:
    path = folder / "live.json"
    settings = json.loads(path.read_text())
    settings["daily_cents"] = 5
    path.write_text(json.dumps(settings))
    with rehearsal(remote) as model, pytest.raises(SystemExit, match="daily limit"):
        CHECK.main([str(folder), "--live"])
    assert not remote.calls and not model.requests


# LIVE-4
def test_daily_limit_exhausted(folder: Path, remote: GitHub) -> None:
    path = folder / "live.json"
    settings = json.loads(path.read_text())
    settings["daily_cents"] = 10
    path.write_text(json.dumps(settings))
    TaskEngine(folder / live.QUEUE)
    with (
        rehearsal(remote) as model,
        patch.object(TaskEngine, "spent_today", return_value=1),
        pytest.raises(SystemExit, match="daily limit"),
    ):
        CHECK.main([str(folder), "--live"])
    assert not remote.calls and not model.requests


# LIVE-5
def test_cleanup_runs_when_abandon_fails(folder: Path, remote: GitHub) -> None:
    base = dict(remote.refs)
    with (
        rehearsal(remote),
        patch.object(CHECK, "_abandon", side_effect=RuntimeError("boom")),
        pytest.raises(SystemExit, match="RuntimeError"),
    ):
        CHECK.main([str(folder), "--live"])
    assert remote.refs == base and [p["state"] for p in remote.pulls] == ["closed"]


# LIVE-5
def test_signal_cleanup_completes(folder: Path, remote: GitHub) -> None:
    base = dict(remote.refs)
    handlers: dict[int, Any] = {}
    original_serve = CHECK._serve
    original_retire = CHECK.github_live.retire

    def serve(*args: Any) -> str:
        output = original_serve(*args)
        handlers[signal.SIGTERM](signal.SIGTERM, None)
        return output

    def retire(*args: Any, **kwargs: Any) -> None:
        handlers[signal.SIGINT](signal.SIGINT, None)  # A second signal is ignored.
        original_retire(*args, **kwargs)

    def install(number: int, handler: Any) -> None:
        handlers[number] = handler

    with (
        rehearsal(remote),
        patch.object(CHECK.signal, "signal", side_effect=install),
        patch.object(CHECK, "_serve", serve),
        patch.object(CHECK.github_live, "retire", retire),
        pytest.raises(SystemExit, match="FAIL Interrupted"),
    ):
        CHECK.main([str(folder), "--live"])
    assert set(handlers) == {signal.SIGINT, signal.SIGTERM}
    assert remote.refs == base and [p["state"] for p in remote.pulls] == ["closed"]


# LIVE-2
def test_folder_must_be_real_directory(folder: Path, tmp_path: Path) -> None:
    link = tmp_path / "link"
    link.symlink_to(folder)
    with pytest.raises(live.SetupError, match="chmod 700"):
        live.load(link)


# LIVE-2 LIVE-8
@pytest.mark.parametrize(
    ("hours", "message"),
    [(-24, "over 24 hours old"), (1, "dated in the future")],
)
def test_check_must_be_recent(
    folder: Path, remote: GitHub, hours: int, message: str
) -> None:
    owner_check(remote, folder, clock=lambda: time.time() + hours * 3600)
    refuse(folder, remote, message)


# LIVE-2 LIVE-9
@pytest.mark.parametrize(
    "allowed",
    [("virajxp1/outpost-sandbox", NUMBER), (REPO, NUMBER + 1), ("other/x", 1)],
)
def test_only_the_disposable_repository(
    folder: Path, remote: GitHub, allowed: tuple[str, int]
) -> None:
    """Both the name and the ID must match."""
    served = {allowed: live.WORKERS}
    with patch.object(live, "SERVED", served):
        refuse(folder, remote, "works only on")


# LIVE-9
def test_only_the_sandbox_is_served() -> None:
    sandbox = ("virajxp1/outpost-sandbox", 1507786477)
    assert live.SERVED == {sandbox: live.WORKERS}
    assert live.WORKERS == {"disposable": live.DISPOSABLE, "real": live.REAL}
    assert not live.DISPOSABLE.real_repository and live.REAL.real_repository


# LIVE-2 LIVE-9
def test_repository_id_is_required(folder: Path, remote: GitHub) -> None:
    config = json.loads((folder / "live.json").read_bytes())
    del config["repo_check"]
    (folder / "live.json").write_text(json.dumps(config))
    refuse(folder, remote, "repo_check.repository_id")


# LIVE-8
def test_clock_set_back_between_runs(folder: Path, remote: GitHub) -> None:
    """The folder remembers that an earlier core already saw a later time."""
    OwnerCheck(folder, SUBJECT, clock=lambda: time.time() + 25 * 3600).status()
    refuse(folder, remote, "over 24 hours old")


# LIVE-8
def test_owner_hears_before_and_when_the_check_ends(
    folder: Path, remote: GitHub
) -> None:
    said: list[str] = []
    stop = Event()

    def tell(text: str) -> None:
        said.append(text)
        clock.time.return_value += 22.5 * 3600 if len(said) == 1 else 1.5 * 3600
        if len(said) == 3:
            stop.set()

    with (
        rehearsal(remote),
        jumping(folder) as clock,
        patch.object(live, "check_route"),
        patch.object(live, "_RUN_SECONDS", 99 * 3600),
    ):
        live.run(folder, stop, lambda _: None, notify=tell)
    assert len(said) == 3
    assert said[0].startswith("The repository check counts until 20")
    assert "Run it again before then" in said[1]
    assert said[2].startswith("Paused. The owner's repository check is over 24 hours")


# LIVE-2
def test_router_key_symlink_is_refused(
    folder: Path, remote: GitHub, tmp_path: Path
) -> None:
    path = folder / "router-key"
    target = tmp_path / "key"
    target.touch(mode=0o600)
    target.write_text(path.read_text())
    path.unlink()
    path.symlink_to(target)
    refuse(folder, remote, "readable only by you")


# LIVE-3
def test_owner_token_recovers_empty(folder: Path) -> None:
    path = folder / live.OWNER_TOKEN
    path.touch(mode=0o600)
    path.write_text("")
    first = live._owner(folder)  # pyright: ignore[reportPrivateUsage]
    second = live._owner(folder)  # pyright: ignore[reportPrivateUsage]
    assert first.get_secret_value() == second.get_secret_value()
    assert path.stat().st_size > 0


# LIVE-3
def test_owner_token_recovers_garbage(folder: Path) -> None:
    path = folder / live.OWNER_TOKEN
    path.write_text("not a token\n")
    token = live._owner(folder)  # pyright: ignore[reportPrivateUsage]
    assert token.get_secret_value() == live._owner(folder).get_secret_value()  # pyright: ignore[reportPrivateUsage]


# LIVE-4
def test_refuses_unrecovered_task(folder: Path, remote: GitHub) -> None:
    path = folder / live.QUEUE
    engine = TaskEngine(path)
    engine.submit(
        TaskRequest(repository=REPO, prompt="x", budget_cents=5, time_limit_seconds=60)
    )
    lost = SimpleNamespace(state=State.LOST, recovered=False)
    with (
        rehearsal(remote) as model,
        patch.object(CHECK.TaskEngine, "get", return_value=lost),
        pytest.raises(SystemExit, match="Task 1 is unfinished"),
    ):
        CHECK.main([str(folder), "--live"])
    assert not remote.calls and not model.requests


# LIVE-5
def test_verify_failure_removes_branch(folder: Path, remote: GitHub) -> None:
    base = dict(remote.refs)

    def broken(*args: Any) -> str:
        raise OSError(f"verification leaked {KEY}")

    with (
        rehearsal(remote),
        patch.object(CHECK, "_verify", broken),
        pytest.raises(SystemExit) as stopped,
    ):
        CHECK.main([str(folder), "--live"])
    message = str(stopped.value)
    assert "redacted" in message and KEY not in message
    assert remote.refs == base and [p["state"] for p in remote.pulls] == ["closed"]


# LIVE-5
def test_cleanup_spares_absent_ref(
    folder: Path, remote: GitHub, capsys: pytest.CaptureFixture[str]
) -> None:
    original = TaskEngine.published

    def published(self: TaskEngine, repository: str) -> dict[str, tuple[str, ...]]:
        return original(self, repository) | {"refs/heads/outpost/99": ("c" * 40,)}

    with (
        rehearsal(remote),
        patch.object(CHECK.TaskEngine, "published", published),
    ):
        CHECK.main([str(folder), "--live"])
    assert "PASS live task" in capsys.readouterr().out
    assert list(remote.refs) == [remote.default]


# LIVE-4
def test_no_pass_without_a_verified_draft(folder: Path, remote: GitHub) -> None:
    with (
        rehearsal(remote),
        patch.object(CHECK, "_serve", return_value=None),
        pytest.raises(SystemExit, match="No draft was verified"),
    ):
        CHECK.main([str(folder), "--live"])


# LIVE-3
def test_check_holds_queue_lock(folder: Path, remote: GitHub) -> None:
    original = CHECK._serve

    def serve(*args: Any) -> str:
        with pytest.raises(CoreRunning), core_lock(folder / live.QUEUE):
            pass
        return original(*args)

    with (
        rehearsal(remote),
        patch.object(CHECK, "_serve", serve),
    ):
        CHECK.main([str(folder), "--live"])


# LIVE-3
def test_stops_before_the_certificate_expires(folder: Path, remote: GitHub) -> None:
    urls: list[str] = []
    with (
        rehearsal(remote),
        patch.object(live, "_RUN_SECONDS", 0),
        pytest.raises(live.SetupError, match="Start again"),
    ):
        live.run(folder, Event(), urls.append)
    assert len(urls) == 1 and remote.calls[-1] == "DELETE /installation/token"


# LIVE-3 RULES-7
def test_stops_during_a_slow_workflow_check(folder: Path, remote: GitHub) -> None:
    stop, release, ended = Event(), Event(), list[float]()

    def slow(**_: Any) -> tuple[()]:
        ended.append(time.monotonic())
        stop.set()
        release.wait(40)
        return ()

    TaskEngine(folder / live.QUEUE).submit(
        TaskRequest(repository=REPO, prompt="x", budget_cents=5, time_limit_seconds=60)
    )
    with rehearsal(remote), patch.object(live_policy, "check_change", slow):
        live.run(folder, stop, lambda _: None)
    assert time.monotonic() - ended[0] < 15 and not remote.tokens
    release.set()
    engine = TaskEngine(folder / live.QUEUE, create=False)
    assert engine.get(1).state == State.QUEUED


@contextmanager
def jumping(folder: Path) -> Generator[MagicMock]:
    """The live core's clock, moved by hand."""
    with patch.object(live, "time") as clock:
        clock.time.return_value = json.loads((folder / FILE).read_bytes())["checked_at"]
        yield clock


# LIVE-3
def test_sleep_counts_towards_the_limit(folder: Path, remote: GitHub) -> None:
    with (
        rehearsal(remote),
        jumping(folder) as clock,
        pytest.raises(live.SetupError, match="Start again"),
    ):

        def sleep_a_day(url: str) -> None:
            clock.time.return_value += 24 * 3600

        live.run(folder, Event(), sleep_a_day)


# LIVE-3
def test_serves_past_an_hour(folder: Path, remote: GitHub) -> None:
    """An idle core holds no token, and a later task gets its draft."""
    stop, waited, checks = Event(), list[float](), list[str]()
    original = live.check_route

    def check(key: Any, model: str, provider: str, abort: Any = None) -> None:
        checks.append(model)
        if len(checks) == 1:  # The model has no other replies than its turns.
            original(key, model, provider)

    def ready(url: str) -> None:
        assert not remote.tokens  # Nothing is held while the core waits.
        clock.time.return_value += 3 * 3600
        remote.now += 3 * 3600
        TaskEngine(folder / live.QUEUE, create=False).submit(
            TaskRequest(
                repository=REPO, prompt="x", budget_cents=10, time_limit_seconds=600
            )
        )
        Thread(target=finish).start()

    def finish() -> None:
        engine = TaskEngine(folder / live.QUEUE, create=False)
        deadline = time.monotonic() + 30
        while engine.get(1).state not in FINAL and time.monotonic() < deadline:
            time.sleep(0.05)
        waited.append(time.monotonic())
        stop.set()

    with (
        rehearsal(remote),
        patch.object(live, "check_route", check),
        jumping(folder) as clock,
    ):
        live.run(folder, stop, ready)
    task = TaskEngine(folder / live.QUEUE, create=False).get(1)
    assert waited and task.state == State.SUCCEEDED
    assert not remote.tokens and len(remote.pulls) == 1 and len(checks) == 2


# LIVE-7
@pytest.mark.parametrize(
    "fault", ["retained", "outage", "short", "cut", "split", "error"]
)
def test_route_is_checked_every_hour(folder: Path, remote: GitHub, fault: str) -> None:
    """Retry without an answer for a while. Stop if prompts may be kept."""
    stop, checks = Event(), list[float]()

    broken = {"cut": b"{", "split": b'{"data": "\xc3', "error": b'{"error": {}}'}
    watchdog = Timer(20, stop.set)  # A frozen clock must fail, not hang.

    def check(key: Any, model: str, provider: str, abort: Any = None) -> None:
        checks.append(clock.time.return_value)
        if len(checks) == 1:
            pass
        elif fault == "retained":
            raise ValueError("vendor is not listed as zero retention")
        elif fault in broken and len(checks) == 2:
            clock.time.return_value += 300
            json.loads(broken[fault])["data"]
        elif fault == "outage" or len(checks) == 2:
            clock.time.return_value += 300
            raise ConnectionError("down")
        else:
            stop.set()

    def ready(url: str) -> None:
        clock.time.return_value += 3600
        watchdog.start()

    with rehearsal(remote), jumping(folder) as clock:
        with patch.object(live, "check_route", check):
            if fault not in ("retained", "outage"):
                live.run(folder, stop, ready)
            else:
                text = "zero retention" if fault == "retained" else "could not confirm"
                with pytest.raises((live.SetupError, ValueError), match=text):
                    live.run(folder, stop, ready)
    assert len(checks) == {"retained": 2, "outage": 4}.get(fault, 3)
    watchdog.cancel()
    assert checks[-1] - checks[0] <= 3600 + 900


# LIVE-2, REPO-9
def test_app_with_the_old_permissions(folder: Path, remote: GitHub) -> None:
    """Say what to change. The same folder works once the owner has done it."""
    remote.permissions = dict(OLD_GRANTS)
    options = ["serve", str(folder), "--live"]
    with rehearsal(remote), patch("signal.signal"):
        result = CliRunner().invoke(app, options)
    assert result.exit_code == 1
    assert "Checks, Commit statuses and Deployments" in result.stderr
    assert "uninstall" not in result.stderr and len(remote.minted) == 1
    assert not stop_marker(folder / live.QUEUE).exists()
    remote.permissions |= READS
    with rehearsal(remote):
        CHECK.main([str(folder), "--live"])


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


# LIVE-3, CLI-14
def test_serve_command(folder: Path) -> None:
    def run(
        root: Path, stop: Event, ready: Callable[[str], None], **options: Any
    ) -> None:
        assert options["accept_limits"] is None
        options["notify"]("The repository check counts until 2030")
        ready("http://127.0.0.1:1")
        assert not stop.is_set()

    with patch.object(live, "run", run), patch("signal.signal"):
        result = CliRunner().invoke(app, ["serve", str(folder), "--live"])
    assert result.exit_code == 0
    token = folder.resolve() / live.OWNER_TOKEN
    assert result.stdout == f"--core http://127.0.0.1:1 --token-file {token}\n"


# FILE-5
def test_file_limits(folder: Path) -> None:
    path = folder / "live.json"
    settings = json.loads(path.read_text())
    settings["files"] = {"retention_days": 2, "total_bytes": 123}
    path.write_text(json.dumps(settings))
    assert live.load(folder).files.retention_days == 2
    assert live.load(folder).files.total_bytes == 123
    for bad in ({"retention_days": -1}, {"total_bytes": "1"}, {"days": 1}):
        path.write_text(json.dumps(settings | {"files": bad}))
        with pytest.raises(ValidationError):
            live.load(folder)


BOT_TOKEN = "synthetic-bot-token." + "x" * 40


def enable_discord(folder: Path, **change: object) -> None:
    path = folder / "live.json"
    settings = json.loads(path.read_text())
    control = {"owner": "11", "channel": "22", "budget_cents": 15}
    path.write_text(json.dumps(settings | {"discord": control | change}))
    token = folder / "discord-token"
    token.touch(mode=0o600)
    token.write_text(BOT_TOKEN + "\n")


# LIVE-6
def test_discord_setting_starts_control(folder: Path, remote: GitHub) -> None:
    enable_discord(folder)
    stop, tokens = Event(), list[str]()

    def connect(token: str) -> Any:
        tokens.append(token)

        def call(method: str, path: str, body: dict[str, object]) -> object:
            assert "15 cents" in str(body)
            stop.set()
            raise OSError("offline")

        return call

    with rehearsal(remote), patch("outpost.service.transport", connect):
        live.run(folder.resolve(), stop, lambda url: None)
    assert tokens == [BOT_TOKEN]


# LIVE-6
def test_discord_is_off_by_default(folder: Path, remote: GitHub) -> None:
    (folder / "discord-token").touch(mode=0o644)  # Not read without the setting.
    stop = Event()
    with (
        rehearsal(remote),
        patch("outpost.service.transport", side_effect=AssertionError),
    ):
        live.run(folder.resolve(), stop, lambda url: stop.set())


# LIVE-6
@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"owner": "my-name"}, "Check live.json: discord.owner"),
        ({"channel": 22}, "Check live.json: discord.channel"),
        ({"token": BOT_TOKEN}, "Check live.json: discord.token"),
        ({"time_limit_seconds": 0}, "Check live.json: discord.time_limit_seconds"),
        ({"budget_cents": 21}, "discord.budget_cents exceeds daily_cents"),
    ],
)
def test_wrong_discord_setting(
    folder: Path, remote: GitHub, change: dict[str, object], message: str
) -> None:
    enable_discord(folder, **change)
    refuse(folder, remote, message)


# LIVE-6
@pytest.mark.parametrize("damage", ["missing", "shared", "link", "malformed"])
def test_unsafe_discord_token(folder: Path, remote: GitHub, damage: str) -> None:
    enable_discord(folder)
    token = folder / "discord-token"
    match damage:
        case "missing":
            token.unlink()
        case "shared":
            token.chmod(0o640)
        case "link":
            token.rename(folder / "elsewhere")
            token.symlink_to(folder / "elsewhere")
        case _:
            token.write_text(BOT_TOKEN + " \n" + BOT_TOKEN)
    expected = "Missing discord-token" if damage == "missing" else "chmod 600"
    with rehearsal(remote) as model, patch("signal.signal"):
        result = CliRunner().invoke(app, ["serve", str(folder), "--live"])
        assert result.exit_code == 1 and expected in result.stderr
        assert BOT_TOKEN not in result.output
    assert not remote.calls and not model.requests


# LIVE-6
def test_discord_keeps_other_checks(folder: Path, remote: GitHub) -> None:
    enable_discord(folder)
    damage(folder, "repo-check.json")
    refuse(folder, remote, "check is missing or unreadable")


# LIVE-4 LIVE-6
def test_check_leaves_discord_off(folder: Path, remote: GitHub) -> None:
    """A command from the channel must not add work to the one-task check."""
    enable_discord(folder)
    with (
        rehearsal(remote),
        patch("outpost.service.transport", side_effect=AssertionError),
    ):
        CHECK.main([str(folder), "--live"])
    engine = TaskEngine(folder / live.QUEUE, create=False)
    assert engine.last_number() == 1
