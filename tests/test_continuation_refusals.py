"""CONT-2 CONT-4 PUB-8 TASK-20. Refusals end one task, outages and stops do not."""

import os
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import closing
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from threading import Event
from time import sleep

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event
from sqlmodel import Session, SQLModel, create_engine, select
from support import Clock, example_bundle
from test_bundles import bundle, commit
from test_cli_flow import SECRET, Service, invoke, serving, view
from test_continuation import (
    CONTINUE,
    FOLLOW,
    Review,
    finished,
    follow_up,
    request,
    ship,
)
from test_core_api import TASK, wired
from test_publication import FAILED_RULE, REF, REPO
from test_repositories import BRANCH
from test_runner import Fake, save_checkpoint
from typer.testing import CliRunner

from outpost.adapters.github import InstallationStop
from outpost.app import Core
from outpost.db.queue import Task
from outpost.features.handoff import Work
from outpost.features.index import holds_branch, task_holds_branch
from outpost.features.publication import Publisher
from outpost.kernel.tasks import Signal, State, TaskRefused
from outpost.private import private_read
from outpost.surfaces.cli import app

pytestmark = pytest.mark.usefixtures("validation_cli")
Ready = tuple[Core, Fake, TestClient, Review]


@pytest.fixture
def ready(tmp_path: Path, clock: Clock) -> Ready:
    """Task 1 is published and its continuation, task 2, is next in the queue."""
    setup = finished(tmp_path, clock)
    assert setup[2].post(CONTINUE, json=FOLLOW).json() == {"number": 2}
    return setup


def drive(
    core: Core, clock: Clock, number: int, seconds: int = 60, step: int = 1
) -> State:
    """Tick every step until the task leaves the queue."""
    for _ in range(0, seconds, step):
        core.runner.tick()
        if (state := core.runner.engine.get(number).state) != State.QUEUED:
            return state
        clock.now += step
    return State.QUEUED


def restarted(
    path: Path, remote: Review, clock: Clock | None = None
) -> tuple[Core, Fake, TestClient]:
    return wired(path / "db", remote, clock=clock)


# CONT-4 INDEX-3
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("missing", "Branch does not exist. Submit a new task."),
        ("diverged", "Branch is not at the saved result of task 1"),
        ("closed", "Draft of task 1 was closed, merged or changed"),
        ("undrafted", "Draft of task 1 was closed, merged or changed"),
    ],
)
def test_refusal_frees_queue(
    ready: Ready, tmp_path: Path, clock: Clock, change: str, reason: str
) -> None:
    core, backend, owner, remote = ready
    engine = core.runner.engine
    assert owner.post("/tasks", json=TASK).json() == {"number": 3}
    if change == "missing":
        del remote.refs()[REF]
    elif change == "diverged":
        remote.move("e" * 40)
    elif change == "closed":
        remote.pulls[0] = replace(remote.pulls[0], open=False)
    else:
        remote.pulls[0] = replace(remote.pulls[0], draft=False)
    assert drive(core, clock, 2) == State.FAILED
    assert 10 <= clock.now < 20
    assert owner.get("/tasks/2").json() == dict(
        number=2, state="FAILED", repository=REPO, draft_url=None, reason=reason
    )
    row = next(t for t in owner.get("/tasks").json()["tasks"] if t["number"] == 2)
    assert row["reason"] == row["activity"] == reason
    events = owner.get("/tasks/2/events").json()
    assert (events["events"][-1]["state"], events["events"][-1]["log"]) == (
        "FAILED",
        reason,
    )
    # It never started, so it holds no session, slot, charge or branch.
    task = engine.get(2)
    assert events["spent_cents"] == 0 and engine.reservations(2) == (0, 0)
    assert not (task.session_id or task.base or task.managed)
    assert [e.state for e in engine.history(2)] == [State.QUEUED, State.FAILED]
    assert owner.post("/tasks/2/cancel").status_code == 409
    launches = len(backend.launches)
    # Someone else's push ends this draft's continuation and nothing more.
    assert not (tmp_path / "db.installation-stop").exists()
    assert drive(core, clock, 3, seconds=1) == State.STARTING
    assert len(backend.launches) == launches + 1


# CONT-4
def test_status_reads_state_and_reason_in_one_snapshot(ready: Ready) -> None:
    _, _, owner, _ = ready
    statements: list[str] = []

    def record(conn: object, cursor: object, statement: str, *args: object) -> None:
        if statement.startswith("SELECT"):
            statements.append(statement)

    event.listen(Engine, "before_cursor_execute", record)
    try:
        reply = owner.get("/tasks/2")
    finally:
        event.remove(Engine, "before_cursor_execute", record)
    assert reply.json()["state"] == "QUEUED" and reply.json()["reason"] is None
    assert len(statements) == 1


# CONT-4
def test_refused_attempt_leaves_parent_continuable(ready: Ready, clock: Clock) -> None:
    core, _, owner, remote = ready
    remote.pulls[0] = replace(remote.pulls[0], draft=False)
    assert drive(core, clock, 2) == State.FAILED
    remote.pulls[0] = replace(remote.pulls[0], draft=True)
    reply = owner.post("/tasks/2/continue", json=FOLLOW)
    assert reply.json() == {
        "detail": "Nothing published. Continue task 1 instead or submit a new task."
    }
    assert owner.post(CONTINUE, json=FOLLOW).json() == {"number": 3}
    assert drive(core, clock, 3, seconds=1) == State.STARTING


# CONT-4
def test_merged_draft_refuses_its_continuation(ready: Ready, clock: Clock) -> None:
    """The merge moves the default branch too, which is no fault."""
    core, _, owner, remote = ready
    remote.pulls[0] = replace(remote.pulls[0], open=False)
    remote.advance()
    assert drive(core, clock, 2) == State.FAILED
    reason = owner.get("/tasks/2").json()["reason"]
    assert reason == "Draft of task 1 was closed, merged or changed"
    assert owner.post("/tasks", json=TASK).status_code == 201


# CONT-4 TASK-20
def test_pause_ends_queued_tasks(ready: Ready, clock: Clock) -> None:
    core, _, owner, remote = ready
    assert owner.post("/tasks", json=TASK).json() == {"number": 3}
    remote.paused = FAILED_RULE
    for number in (2, 3):
        assert drive(core, clock, number) == State.FAILED
        reason = owner.get(f"/tasks/{number}").json()["reason"]
        assert reason == f"Repository paused. {FAILED_RULE}"
    for path, body in (("/tasks", TASK), (CONTINUE, FOLLOW)):
        reply = owner.post(path, json=body)
        assert reply.status_code == 409 and FAILED_RULE in reply.json()["detail"]
    assert core.runner.engine.last_number() == 3
    # Nothing latches. The next check decides.
    remote.paused = ""
    assert owner.post("/tasks", json=TASK).json() == {"number": 4}
    assert drive(core, clock, 4, seconds=1) == State.STARTING


# CONT-4 TASK-20
def test_refusal_after_long_outage_is_quick(ready: Ready, clock: Clock) -> None:
    core, _, _, remote = ready
    remote.fail_at = "list"
    assert drive(core, clock, 2, seconds=3600, step=300) == State.QUEUED
    remote.fail_at = ""
    del remote.refs()[REF]
    assert drive(core, clock, 2, seconds=20) == State.FAILED


# CONT-4 TASK-20
def test_outage_between_refusals_adds_no_delay(ready: Ready, clock: Clock) -> None:
    core, _, _, remote = ready
    del remote.refs()[REF]
    core.runner.tick()
    remote.fail_at = "list"
    assert drive(core, clock, 2, seconds=3600, step=300) == State.QUEUED
    remote.fail_at = ""
    assert drive(core, clock, 2, seconds=20) == State.FAILED


# CONT-4
def test_late_listing_is_not_a_refusal(ready: Ready, clock: Clock) -> None:
    core, _, _, remote = ready
    listed = remote.refs().pop(REF)
    for _ in range(8):
        core.runner.tick()
        clock.now += 1
    assert core.runner.engine.get(2).state == State.QUEUED
    remote.refs()[REF] = listed
    assert drive(core, clock, 2) == State.STARTING


# CONT-4 TASK-15
@pytest.mark.parametrize("cause", ["github", "stop"])
def test_outage_or_stop_keeps_task(ready: Ready, clock: Clock, cause: str) -> None:
    core, _, owner, remote = ready
    if cause == "github":
        remote.fail_at = "list"
    else:
        remote.fault = InstallationStop("GATE-2: unexpected installation scope")
    assert drive(core, clock, 2, seconds=3600, step=300) == State.QUEUED
    assert owner.get("/tasks/2").json()["reason"] is None
    clock.now += 300
    remote.fail_at, remote.fault = "", None
    # Only the owner can lift a stop.
    expected = State.QUEUED if cause == "stop" else State.STARTING
    assert drive(core, clock, 2, seconds=5) == expected


# TASK-20
def test_foreign_repository_frees_queue(tmp_path: Path, clock: Clock) -> None:
    remote = Review()
    core, _, owner = restarted(tmp_path, remote, clock)
    engine = core.runner.engine
    # A local command cannot check the repository that the core serves.
    engine.submit(request(1).model_copy(update={"repository": "tester/other"}))
    engine.submit(request(2))
    assert drive(core, clock, 1) == State.FAILED
    reason = owner.get("/tasks/1").json()["reason"]
    assert reason == "Repository is not the one this core serves"
    assert drive(core, clock, 2, seconds=1) == State.STARTING


# TASK-20
def test_stop_keeps_foreign_repository_queued(tmp_path: Path) -> None:
    (tmp_path / "db.installation-stop").touch()
    core, _, _ = restarted(tmp_path, Review())
    engine = core.runner.engine
    engine.submit(request(1).model_copy(update={"repository": "tester/other"}))
    for _ in range(20):
        core.runner.tick()
        engine.retries.clear(1)
    assert engine.get(1).state == State.QUEUED


# CONT-4 CLI-3
def test_cli_shows_reason(ready: Ready, tmp_path: Path, clock: Clock) -> None:
    core, _, _, remote = ready
    del remote.refs()[REF]
    assert drive(core, clock, 2) == State.FAILED
    shown = CliRunner().invoke(app, ["status", "2", "--db", str(tmp_path / "db")])
    assert shown.exit_code == 0
    assert shown.stdout == f"2 FAILED {REPO}\n"
    assert shown.stderr == "Reason: Branch does not exist. Submit a new task.\n"


# CLI-3 CLI-12
@pytest.mark.parametrize(
    ("state", "reason", "error"),
    [
        ("FAILED", "Branch does not exist", "Reason: Branch does not exist\n"),
        ("FAILED", "\x1b[2J", "Unexpected reply from the core.\n"),
        ("QUEUED", "early", "Unexpected reply from the core.\n"),
    ],
)
def test_core_reply_reason(tmp_path: Path, state: str, reason: str, error: str) -> None:
    token = tmp_path / "owner-token"
    token.write_text(SECRET + "\n")
    token.chmod(0o600)
    with serving(Service((200, view(state, reason=reason)))) as core:
        _, _, shown = invoke(core, token, "status", "1")
    assert shown == error


# CONT-2
@pytest.mark.parametrize("fault", [None, RuntimeError("private diagnostics")])
def test_outage_during_request(tmp_path: Path, fault: Exception | None) -> None:
    core, _, owner, remote = finished(tmp_path)
    if fault is None:
        remote.fail_at = "list"
    remote.fault = fault
    reply = owner.post(CONTINUE, json=FOLLOW)
    assert reply.status_code == 503
    assert reply.json() == {
        "detail": "Cannot check the branch or the model key now. "
        "No task was created. Try again later."
    }
    assert core.runner.engine.last_number() == 1
    remote.fail_at, remote.fault = "", None
    assert owner.post(CONTINUE, json=FOLLOW).json() == {"number": 2}


class KeyCheck:
    """The check that the live core repeats before each task."""

    problem: Exception | None = None

    def __call__(self) -> None:
        if self.problem:
            raise self.problem


# CONT-2 LIVE-12
@pytest.mark.parametrize(
    ("problem", "status"), [(TaskRefused("Wrong key"), 409), (OSError("private"), 503)]
)
def test_continuing_needs_a_valid_key(
    tmp_path: Path, problem: Exception, status: int
) -> None:
    key = KeyCheck()
    core, _, owner, _ = finished(tmp_path, before_task=key)
    key.problem = problem
    reply = owner.post(CONTINUE, json=FOLLOW)
    assert reply.status_code == status and "private" not in reply.text
    if status == 409:
        assert reply.json() == {"detail": "Wrong key"}
    assert core.runner.engine.last_number() == 1
    key.problem = None
    assert owner.post(CONTINUE, json=FOLLOW).json() == {"number": 2}


# CONT-4 LIVE-12
def test_queued_continuation_checks_the_key_again(tmp_path: Path, clock: Clock) -> None:
    key = KeyCheck()
    core, backend, owner, _ = finished(tmp_path, clock, key)
    for number in (2, 3):
        assert owner.post(CONTINUE, json=FOLLOW).json() == {"number": number}
        key.problem = TaskRefused("Wrong key") if number == 2 else OSError("private")
        launched = len(backend.launches)
        state = drive(core, clock, number)
        assert len(backend.launches) == launched  # No worker, so no model call.
        if number == 2:
            assert state == State.FAILED
            assert core.runner.engine.view(2).reason == "Wrong key"
            key.problem = None
    assert state == State.QUEUED
    key.problem = None
    assert drive(core, clock, 3) == State.STARTING
    assert len(backend.launches) == launched + 1


def _corrupt(file: Path) -> None:
    data = bytearray(file.read_bytes())
    data[-1] ^= 1
    file.write_bytes(data)


def _grow(file: Path) -> None:
    file.write_bytes(file.read_bytes() + b"x")


DAMAGE: list[Callable[[Path], None]] = [Path.unlink, _corrupt, _grow]


def bundle_file(path: Path, number: int) -> Path:
    with closing(sqlite3.connect(path / "db")) as db:
        ((key,),) = db.execute("SELECT key FROM artifact WHERE number=?", (number,))
    (file,) = path.glob(f"db.work-*/{key}.bundle")
    return file


# CONT-2
@pytest.mark.parametrize("damage", DAMAGE)
def test_damaged_result(tmp_path: Path, damage: Callable[[Path], None]) -> None:
    core, _, owner, _ = finished(tmp_path)
    damage(bundle_file(tmp_path, 1))
    reply = owner.post(CONTINUE, json=FOLLOW)
    assert reply.status_code == 409 and reply.json() == {
        "detail": "Saved result for task 1 is missing or damaged. Submit a new task."
    }
    assert core.runner.engine.last_number() == 1


# CONT-2 CONT-4
@pytest.mark.parametrize("moved", [True, False])
def test_unreadable_result(
    ready: Ready, tmp_path: Path, clock: Clock, moved: bool
) -> None:
    core, _, owner, _ = ready
    file = bundle_file(tmp_path, 1)
    target = file.parent if moved else file
    hidden = target.with_name("hidden")
    if moved:
        target.rename(hidden)
    else:
        target.chmod(0)
    assert owner.post(CONTINUE, json=FOLLOW).json() == {
        "detail": "Saved result for task 1 cannot be read. "
        "Check the core's private files."
    }
    # The owner can still repair access, so the queued continuation waits.
    assert drive(core, clock, 2, seconds=3600, step=300) == State.QUEUED
    if moved:
        hidden.rename(target)
    else:
        target.chmod(0o600)
    clock.now += 300
    assert drive(core, clock, 2, seconds=1) == State.STARTING


# CONT-2 CONT-4
def test_directory_moved_during_artifact_read(
    ready: Ready, tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    core, _, owner, _ = ready
    folder = bundle_file(tmp_path, 1).parent
    hidden = folder.with_name("hidden")

    def move_during_read(path: Path, limit: int) -> bytes:
        folder.rename(hidden)
        return private_read(path, limit)

    with monkeypatch.context() as patch:
        patch.setattr("outpost.features.handoff.private_read", move_during_read)
        reply = owner.post(CONTINUE, json=FOLLOW)
    assert reply.status_code == 409
    assert "cannot be read" in reply.json()["detail"]
    assert drive(core, clock, 2, seconds=3600, step=300) == State.QUEUED
    hidden.rename(folder)
    clock.now += 300
    assert drive(core, clock, 2, seconds=1) == State.STARTING


# CONT-2
def test_damaged_shipping_result(tmp_path: Path) -> None:
    core, backend, owner, _ = finished(tmp_path)
    assert owner.post(CONTINUE, json=FOLLOW).status_code == 201
    ship(core, backend, follow_up(tmp_path))
    bundle_file(tmp_path, 2).unlink()
    core.runner.tick()
    assert core.runner.engine.get(2).state == State.SHIPPING
    detail = owner.post("/tasks/2/continue", json=FOLLOW).json()["detail"]
    assert detail == "Saved result for task 2 is missing or damaged. Submit a new task."


# CONT-2
def test_damaged_failed_result(ready: Ready, tmp_path: Path) -> None:
    core, backend, owner, remote = ready
    ship(core, backend, follow_up(tmp_path))
    remote.pulls[0] = replace(remote.pulls[0], draft=False)
    core.runner.tick()
    assert core.runner.engine.get(2).state == State.FAILED
    remote.pulls[0] = replace(remote.pulls[0], draft=True)
    bundle_file(tmp_path, 2).unlink()
    assert owner.post("/tasks/2/continue", json=FOLLOW).json() == {
        "detail": "Saved result for task 2 is missing or damaged. "
        "Continue task 1 instead or submit a new task."
    }
    assert owner.post(CONTINUE, json=FOLLOW).json() == {"number": 3}


def lose(ready: Ready, path: Path, clock: Clock) -> str:
    """Task 2 saves a checkpoint, then falls silent. Return its tip."""
    core, backend, _, _ = ready
    engine = core.runner.engine
    core.runner.tick()
    job, secret = backend.launches[-1]
    args = (2, job.session_id, secret.get_secret_value())
    engine.worker_contact(*args, Signal.READY)
    engine.save_checkpoint(
        *args, BytesIO(follow_up(path)), max_bytes=65536, max_commits=1
    )
    work = engine.checkpoint(2)
    assert work
    clock.now += 60
    engine.sweep()
    assert engine.get(2).state == State.LOST
    return work.tip


# CONT-5 INDEX-4
@pytest.mark.parametrize("damage", DAMAGE)
def test_damaged_checkpoint_releases_branch(
    ready: Ready, tmp_path: Path, clock: Clock, damage: Callable[[Path], None]
) -> None:
    core, backend, owner, remote = ready
    engine = core.runner.engine
    lose(ready, tmp_path, clock)
    remote.fail_at = "list"
    core.runner.tick()
    assert engine.get(2).recovery_digest and not engine.get(2).recovered
    remote.fail_at = ""
    damage(bundle_file(tmp_path, 2))
    clock.now += 300
    core.runner.tick()
    assert not engine.get(2).recovered
    assert owner.post("/tasks/2/continue", json=FOLLOW).json() == {
        "detail": "Saved checkpoint for task 2 is missing or damaged. "
        "Continue task 1 instead or submit a new task."
    }
    parent = next(
        task for task in owner.get("/tasks").json()["tasks"] if task["number"] == 1
    )
    assert "continue" in parent["actions"]
    # A refused request must not give up the delivery either.
    remote.pulls[0] = replace(remote.pulls[0], draft=False)
    assert owner.post(CONTINUE, json=FOLLOW).status_code == 409
    remote.pulls[0] = replace(remote.pulls[0], draft=True)
    assert not engine.get(2).recovered
    assert owner.post(CONTINUE, json=FOLLOW).json() == {"number": 3}
    assert engine.get(2).recovered and engine.get(2).state == State.LOST
    core.runner.tick()
    assert backend.launches[-1][0].base == example_bundle()[1]
    assert remote.writes == ["push", "draft"]


# CONT-5
def test_recovery_and_parent_retry_are_serialized(
    ready: Ready, tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    core, _, owner, remote = ready
    tip = lose(ready, tmp_path, clock)
    delivering = Event()
    resume = Event()
    attempt = Publisher._attempt  # pyright: ignore[reportPrivateUsage]

    def pause(publisher: Publisher, work: Work, *, final: bool) -> str | None:
        assert not final
        delivering.set()
        assert resume.wait(10)
        return attempt(publisher, work, final=final)

    monkeypatch.setattr(Publisher, "_attempt", pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        delivery = pool.submit(core.runner.tick)
        try:
            assert delivering.wait(10)
            bundle_file(tmp_path, 2).unlink()
            retry = pool.submit(owner.post, CONTINUE, json=FOLLOW)
            try:
                reply = retry.result(timeout=1)
            except TimeoutError:
                pass
            else:
                assert reply.status_code == 409, reply.text
        finally:
            resume.set()
        delivery.result(timeout=10)
        assert retry.result(timeout=10).status_code == 409
    assert remote.refs()[REF]["sha"] == tip


# CONT-5 PUB-4 INDEX-4
def test_rewind_past_a_later_attempt_is_refused(
    ready: Ready, tmp_path: Path, clock: Clock
) -> None:
    core, backend, owner, remote = ready
    engine = core.runner.engine
    first = example_bundle()[1]
    tip = lose(ready, tmp_path, clock)
    core.runner.tick()
    assert owner.post("/tasks/2/continue", json=FOLLOW).json() == {"number": 3}
    # Task 3 continues the checkpoint, but its push is refused.
    source = tmp_path / "next"
    commit(source, "third")
    core.runner.tick()
    job, secret = backend.launches[-1]
    args = (3, job.session_id, secret.get_secret_value())
    engine.worker_contact(*args, Signal.READY)
    data = BytesIO(bundle(source))
    engine.accept_work(*args, data, max_bytes=65536, max_commits=2)
    draft = remote.pulls[0]
    remote.pulls[0] = replace(draft, draft=False)
    core.runner.tick()
    assert engine.get(3).state == State.FAILED and remote.refs()[REF]["sha"] == tip
    # The branch goes back to task 1, which the ledger no longer lists.
    bundle_file(tmp_path, 2).unlink()
    remote.move(first)
    remote.pulls[0] = replace(draft, tip=first)
    assert hints(owner)[1] is False
    reply = owner.post(CONTINUE, json=FOLLOW)
    assert reply.status_code == 409 and reply.json() == {
        "detail": "Branch moved past task 1. Submit a new task."
    }
    assert engine.last_number() == 3


def hints(owner: TestClient) -> dict[int, bool]:
    rows = owner.get("/tasks").json()["tasks"]
    return {row["number"]: "continue" in row["actions"] for row in rows}


# CONT-5 INDEX-4
def test_intact_checkpoint_keeps_branch(
    ready: Ready, tmp_path: Path, clock: Clock
) -> None:
    core, _, owner, remote = ready
    lose(ready, tmp_path, clock)
    assert hints(owner) == {1: False, 2: False}
    remote.fail_at = "list"
    core.runner.tick()
    remote.fail_at = ""
    # Pinned, but its delivery is still pending.
    assert hints(owner) == {1: False, 2: False}
    assert owner.post(CONTINUE, json=FOLLOW).status_code == 409
    clock.now += 300
    core.runner.tick()
    assert core.runner.engine.get(2).recovered
    assert hints(owner) == {1: False, 2: True}
    assert owner.post(CONTINUE, json=FOLLOW).status_code == 409
    # The owner reset the branch. The intact attempt still holds it.
    remote.move(example_bundle()[1])
    remote.pulls[0] = replace(remote.pulls[0], tip=example_bundle()[1])
    assert owner.post("/tasks/2/continue", json=FOLLOW).json() == {
        "detail": "Nothing published. Submit a new task."
    }
    assert "task 2" in owner.post(CONTINUE, json=FOLLOW).json()["detail"]
    assert hints(owner)[1] is False
    bundle_file(tmp_path, 2).unlink()
    assert hints(owner)[1] is True
    assert owner.post(CONTINUE, json=FOLLOW).json() == {"number": 3}
    assert hints(owner)[1] is False


# INDEX-4
def test_polling_reads_a_checkpoint_once(
    ready: Ready, tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    core, _, owner, remote = ready
    lose(ready, tmp_path, clock)
    remote.fail_at = "list"
    core.runner.tick()
    remote.fail_at = ""
    reads: list[Path] = []

    def counted(path: Path, limit: int) -> bytes:
        reads.append(path)
        return private_read(path, limit)

    monkeypatch.setattr("outpost.features.handoff.private_read", counted)
    for _ in range(3):
        assert hints(owner)[1] is False
    assert len(reads) == 1
    # The write never trusts what a poll saw.
    assert owner.post(CONTINUE, json=FOLLOW).status_code == 409
    assert len(reads) > 1
    # A file that cannot be read now is not remembered as damaged or intact.
    file = bundle_file(tmp_path, 2)
    file.chmod(0)
    assert hints(owner)[1] is False
    file.chmod(0o600)
    before = file.stat()
    _corrupt(file)
    os.utime(file, ns=(before.st_atime_ns, before.st_mtime_ns))
    reads.clear()
    for _ in range(3):
        assert hints(owner)[1] is True
    assert len(reads) == 1


# TASK-18
def test_waiting_for_a_retry_keeps_the_core_alive(
    ready: Ready, tmp_path: Path, clock: Clock
) -> None:
    core, _, _, _ = ready
    engine = core.runner.engine
    lose(ready, tmp_path, clock)
    with ThreadPoolExecutor(1) as pool:
        with engine.continuation_lock:
            delivery = pool.submit(core.runner.tick)
            alive = False
            for _ in range(100):
                sleep(0.05)
                if alive := engine.blocking_active():
                    break
        delivery.result(timeout=10)
    assert alive and engine.get(2).recovered


# CONT-5
def test_unreadable_checkpoint_keeps_branch(
    ready: Ready, tmp_path: Path, clock: Clock
) -> None:
    core, _, owner, remote = ready
    tip = lose(ready, tmp_path, clock)
    remote.fail_at = "list"
    core.runner.tick()
    remote.fail_at = ""
    file = bundle_file(tmp_path, 2)
    file.chmod(0)
    reply = owner.post(CONTINUE, json=FOLLOW)
    assert reply.json() == {"detail": "Branch already continued by task 2"}
    file.chmod(0o600)
    clock.now += 300
    core.runner.tick()
    assert core.runner.engine.get(2).recovered and remote.refs()[REF]["sha"] == tip


# CONT-5
def test_damage_before_selection_releases_branch(
    ready: Ready, tmp_path: Path, clock: Clock
) -> None:
    core, _, owner, _ = ready
    lose(ready, tmp_path, clock)
    bundle_file(tmp_path, 2).unlink()
    core.runner.tick()
    assert owner.post(CONTINUE, json=FOLLOW).status_code == 409
    # The attempt holds the branch until recovery ends.
    assert owner.post("/tasks/2/continue", json=FOLLOW).json() == {
        "detail": "Saved checkpoint for task 2 is missing or damaged. "
        "Continue task 1 after recovery ends or submit a new task."
    }
    clock.now += 60
    core.runner.tick()
    assert owner.post("/tasks/2/continue", json=FOLLOW).json() == {
        "detail": "Saved checkpoint for task 2 is missing or damaged. "
        "Continue task 1 instead or submit a new task."
    }
    assert owner.post(CONTINUE, json=FOLLOW).json() == {"number": 3}


# CONT-2
@pytest.mark.parametrize("damaged", [True, False])
def test_unselected_root_checkpoint(
    tmp_path: Path, clock: Clock, damaged: bool
) -> None:
    core, backend, owner = restarted(tmp_path, Review(), clock)
    engine = core.runner.engine
    assert owner.post("/tasks", json=dict(TASK, time_limit_seconds=60)).json()
    core.runner.tick()
    save_checkpoint(engine, 1, *backend.ready(engine))
    clock.now = 60
    engine.sweep()
    if damaged:
        bundle_file(tmp_path, 1).unlink()
    # The core was down for the whole recovery window.
    clock.now = 120
    core.runner.tick()
    assert engine.get(1).recovered and engine.get(1).recovery_digest is None
    assert owner.post(CONTINUE, json=FOLLOW).json()["detail"] == (
        "Saved checkpoint for task 1 is missing or damaged. Submit a new task."
        if damaged
        else "No published branch. Submit a new task."
    )


# CONT-5
def test_pushed_but_damaged_checkpoint_is_not_trusted(
    ready: Ready, tmp_path: Path, clock: Clock
) -> None:
    core, _, owner, remote = ready
    tip = lose(ready, tmp_path, clock)
    core.runner.tick()
    assert core.runner.engine.get(2).recovered and remote.refs()[REF]["sha"] == tip
    bundle_file(tmp_path, 2).unlink()
    assert "missing or damaged" in owner.post("/tasks/2/continue", json=FOLLOW).text
    assert "Branch is not at" in owner.post(CONTINUE, json=FOLLOW).text
    # The owner put the branch back at the last result with a verified file.
    remote.move(example_bundle()[1])
    remote.pulls[0] = replace(remote.pulls[0], tip=example_bundle()[1])
    assert owner.post(CONTINUE, json=FOLLOW).json() == {"number": 3}


# CONT-2 PUB-2 PUB-8
@pytest.mark.parametrize("when", ["before request", "before claim", "before push"])
def test_continue_after_default_moved(tmp_path: Path, when: str) -> None:
    core, backend, owner, remote = finished(tmp_path)

    def moved(step: str) -> None:
        if step == when:
            remote.advance()

    moved("before request")
    assert owner.post(CONTINUE, json=FOLLOW).json() == {"number": 2}
    moved("before claim")
    data = follow_up(tmp_path)
    core.runner.tick()
    job, secret = backend.launches[-1]
    tip = example_bundle()[1]
    assert (job.number, job.base, job.ref) == (2, tip, REF)
    base = TestClient(core.worker).get(
        f"/tasks/2/{job.session_id}/base",
        headers={"Authorization": "Bearer " + secret.get_secret_value()},
    )
    assert base.content.startswith(f"# v2 git bundle\n{tip} refs/heads/base".encode())
    ship(core, backend, data)
    moved("before push")
    core.runner.tick()
    engine = core.runner.engine
    assert engine.get(2).draft_url == engine.get(1).draft_url
    # Only the original branch moved.
    assert remote.writes == ["push", "draft", "push"]
    assert remote.refs()[f"refs/heads/{BRANCH}"]["sha"] == "d" * 40


# CONT-5
def test_branch_rules_agree() -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        for state in State:
            for recovered in (False, True):
                for digest in (None, "digest"):
                    db.add(
                        Task(
                            request_json="{}",
                            state=state,
                            recovered=recovered,
                            recovery_digest=digest,
                        )
                    )
        db.commit()
        held = set(db.exec(select(Task.number).where(holds_branch())))
        tasks = db.exec(select(Task)).all()
        assert held == {task.number for task in tasks if task_holds_branch(task)}
        assert 0 < len(held) < len(tasks)
