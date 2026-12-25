"""Offline acceptance, recovery and publication boundaries."""

import sqlite3
import subprocess
import sys
from contextlib import closing
from hashlib import sha256
from io import BytesIO, FileIO
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError
from support import Clock, example_bundle

from outpost.adapters.git import BundleError
from outpost.features.bundles import ValidatedResult
from outpost.features.tasks import SessionDenied, TaskEngine
from outpost.kernel.tasks import Signal, State, TaskConflict, TaskRequest

pytestmark = pytest.mark.usefixtures("validation_cli")

REQUEST = TaskRequest(
    repository="team/repo", prompt="repair", budget_cents=10, time_limit_seconds=120
)
URL = "https://github.com/team/repo/pull/1"
LIMITS = {"max_bytes": 65536, "max_commits": 1}


def queue(path: Path, clock: Clock) -> TaskEngine:
    engine = TaskEngine(path, capacity=1, clock=clock)
    engine.set_daily_budget(100)
    engine.submit(REQUEST)
    return engine


# TASK-11
def test_claim_requires_fresh_admission(tmp_path: Path, clock: Clock) -> None:
    path = tmp_path / "tasks"
    engine = queue(path, clock)
    assert engine.claim() is None
    assert engine.get(1).state == State.QUEUED
    for refused in (None, "", "A" * 40, "1234"):

        def reject(request: TaskRequest, result: str | None = refused) -> str | None:
            assert request == REQUEST
            return result

        assert TaskEngine(path, capacity=1, admit=reject).claim() is None
    assert len(engine.history(1)) == 1


# TASK-11
def test_admission_cannot_transfer_to_next_task(tmp_path: Path, clock: Clock) -> None:
    path = tmp_path / "tasks"
    owner = queue(path, clock)
    owner.submit(REQUEST)

    def approve(request: TaskRequest) -> str:
        assert request == REQUEST
        owner.cancel(1)
        return "a" * 40

    assert TaskEngine(path, capacity=1, admit=approve).claim() is None
    assert owner.get(2).state == State.QUEUED
    assert owner.assignment(2) is None


@pytest.fixture(scope="module")
def proposal() -> tuple[str, str, bytes]:
    return example_bundle()


def running(path: Path, clock: Clock, base: str) -> tuple[TaskEngine, str, str]:
    queue(path, clock)
    core = TaskEngine(path, capacity=1, clock=clock, admit=lambda _: base)
    task = core.claim()
    assert task and task.session_id
    session = task.session_id
    token = core.issue_token(1, session).get_secret_value()
    core.worker_contact(1, session, token, Signal.READY)
    return core, session, token


# TASK-10, TASK-11, TASK-12
def test_reopen_after_commit(
    tmp_path: Path, clock: Clock, proposal: tuple[str, str, bytes]
) -> None:
    path = tmp_path / "tasks"
    base, tip, data = proposal
    engine, session, token = running(path, clock, base)
    assigned = TaskEngine(path).assignment(1)
    assert assigned
    assert (
        assigned.number,
        assigned.session_id,
        assigned.repository,
        assigned.base,
        assigned.root,
        assigned.ref,
    ) == (1, session, REQUEST.repository, base, 1, "refs/heads/outpost/1")
    with pytest.raises(TaskConflict):
        engine.signal(1, session, Signal.WORK_ACCEPTED)
    assert (
        engine.accept_work(1, session, token, BytesIO(data), **LIMITS).state
        == State.SHIPPING
    )
    # Simulate death after commit, before any publisher observes the result.
    reopened = TaskEngine(path, clock=clock)
    reopened.restart()
    assert [task.number for task in reopened.pending_publications()] == [1]
    work = reopened.accepted_work(1)
    assert work and work.assignment == assigned and work.tip == tip
    assert work.data.startswith(
        f"# v2 git bundle\n{tip} {assigned.ref}\n\nPACK".encode()
    )
    assert work.digest == sha256(work.data).hexdigest()
    assert work.data != data
    (file,) = tmp_path.rglob("*.bundle")
    assert file.stat().st_mode & 0o077 == file.parent.stat().st_mode & 0o077 == 0
    assert file.read_bytes() == work.data
    assert reopened.checkpoint(1) is None
    with pytest.raises(SessionDenied):
        reopened.check_worker(1, session, token)
    assert reopened.finish_publication(1, URL).state == State.SUCCEEDED


# TASK-12
def test_wrong_base(
    tmp_path: Path, clock: Clock, proposal: tuple[str, str, bytes]
) -> None:
    engine, session, token = running(tmp_path / "tasks", clock, "1" * 40)
    with pytest.raises(BundleError):
        engine.accept_work(1, session, token, BytesIO(proposal[2]), **LIMITS)
    assert engine.get(1).state == State.RUNNING
    assert engine.accepted_work(1) is None


# TASK-12
@pytest.mark.parametrize("fault", ["missing", "corrupt", "symlink", "unreadable"])
def test_quarantine(
    tmp_path: Path, clock: Clock, proposal: tuple[str, str, bytes], fault: str
) -> None:
    path = tmp_path / "tasks"
    base, _, data = proposal
    engine, session, token = running(path, clock, base)
    engine.accept_work(1, session, token, BytesIO(data), **LIMITS)
    (file,) = tmp_path.rglob("*.bundle")
    if fault == "missing":
        file.unlink()
    elif fault == "unreadable":
        file.chmod(0)
    elif fault == "corrupt":
        file.write_bytes(file.read_bytes()[:-1] + bytes([file.read_bytes()[-1] ^ 1]))
    else:
        target = file.rename(tmp_path / "other")
        file.symlink_to(target)
    reopened = TaskEngine(path)
    reopened.restart()
    assert reopened.pending_publications() == []
    assert reopened.accepted_work(1) is None
    with pytest.raises(TaskConflict):
        reopened.finish_publication(1, URL)
    assert reopened.get(1).state == State.SHIPPING


# TASK-12
@pytest.mark.parametrize("mode", [0, 0o644])
def test_recover_discards_unreferenced_bundle(
    tmp_path: Path, clock: Clock, proposal: tuple[str, str, bytes], mode: int
) -> None:
    path = tmp_path / "tasks"
    base, _, data = proposal
    engine, session, token = running(path, clock, base)
    engine.accept_work(1, session, token, BytesIO(data), **LIMITS)
    (file,) = tmp_path.rglob("*.bundle")
    extra = file.with_name("f" * 32 + ".bundle")
    extra.write_bytes(b"unused")
    extra.chmod(mode)
    reopened = TaskEngine(path)
    reopened.restart()
    assert not extra.exists() and file.exists()


# TASK-12, TASK-14
@pytest.mark.parametrize(
    ("action", "state"),
    [
        ("revoke", State.RUNNING),
        ("rotate", State.RUNNING),
        ("cancel", State.CANCELLED),
        ("limit", State.EXPIRED),
        ("silence", State.LOST),
        ("assignment", State.RUNNING),
        ("clock_rollback", State.RUNNING),
        ("before_restart", State.RUNNING),
    ],
)
@pytest.mark.parametrize("final", [False, True])
def test_commit_rechecks(
    tmp_path: Path,
    clock: Clock,
    proposal: tuple[str, str, bytes],
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    state: State,
    final: bool,
) -> None:
    from outpost.features import handoff

    path = tmp_path / "tasks"
    base, _, data = proposal
    engine, session, token = running(path, clock, base)
    other = TaskEngine(path, clock=clock)
    validate = handoff.validate_result

    def interrupt(
        data: BytesIO | FileIO,
        base: str,
        number: int,
        *,
        max_bytes: int,
        max_commits: int,
    ) -> ValidatedResult:
        # A second writer can make progress during Git validation.
        if action == "revoke":
            other.revoke_token(1, session)
        elif action == "rotate":
            other.issue_token(1, session)
        elif action == "cancel":
            other.cancel(1)
        elif action == "clock_rollback":
            clock.now = -1
        elif action == "before_restart":
            clock.now = 20
            other.restart()
            clock.now = 19
        elif action == "assignment":
            with closing(sqlite3.connect(path)) as db, db:
                # Simulate a migrator bypassing the immutability guard.
                db.execute("DROP TRIGGER immutable_assignment")
                db.execute("UPDATE task SET base = ?", ("f" * 40,))
        else:
            clock.now = 120 if action == "limit" else 60
        return validate(
            data, base, number, max_bytes=max_bytes, max_commits=max_commits
        )

    monkeypatch.setattr(handoff, "validate_result", interrupt)
    save = engine.accept_work if final else engine.save_checkpoint
    with pytest.raises(SessionDenied):
        save(1, session, token, BytesIO(data), **LIMITS)
    assert other.get(1).state == state
    assert other.checkpoint(1) is None
    assert other.accepted_work(1) is None
    assert other.pending_publications() == []
    other.restart()
    assert not list(tmp_path.rglob("*.bundle"))


# TASK-12, TASK-14
def test_abort_before_commit(
    tmp_path: Path, clock: Clock, proposal: tuple[str, str, bytes]
) -> None:
    path = tmp_path / "tasks"
    base, _, data = proposal
    engine, session, token = running(path, clock, base)
    engine.save_checkpoint(1, session, token, BytesIO(data), **LIMITS)
    saved = engine.checkpoint(1)
    assert saved and saved.data != data
    with closing(sqlite3.connect(path)) as db:
        db.execute("""CREATE TRIGGER fail_ship BEFORE INSERT ON event
           WHEN NEW.state = 'SHIPPING' BEGIN SELECT RAISE(ABORT,'stop'); END""")
    with pytest.raises(IntegrityError, match="stop"):
        engine.accept_work(1, session, token, BytesIO(data), **LIMITS)
    reopened = TaskEngine(path, clock=clock)
    reopened.restart()
    assert len(list(tmp_path.rglob("*.bundle"))) == 1
    assert reopened.get(1).state == State.RUNNING
    assert reopened.checkpoint(1) == saved
    assert reopened.accepted_work(1) is None
    reopened.check_worker(1, session, token)
    assert len(reopened.history(1)) == 3


# TASK-14
@pytest.mark.parametrize(("now", "outcome"), [(60, State.LOST), (120, State.EXPIRED)])
def test_checkpoint_only_recovery(
    tmp_path: Path,
    clock: Clock,
    proposal: tuple[str, str, bytes],
    now: int,
    outcome: State,
) -> None:
    path = tmp_path / "tasks"
    base, tip, data = proposal
    engine, session, token = running(path, clock, base)
    engine.save_checkpoint(1, session, token, BytesIO(data), **LIMITS)
    assert engine.get(1).state == State.RUNNING
    assert engine.pending_publications() == []
    clock.now = now
    assert engine.sweep()[0].state == outcome
    core = TaskEngine(path, clock=clock)
    core.restart()
    for save in (core.accept_work, core.save_checkpoint):
        with pytest.raises(SessionDenied):
            save(1, session, token, BytesIO(data), **LIMITS)
    saved = core.checkpoint(1)
    assert saved and saved.tip == tip
    assert core.accepted_work(1) is None
    assert core.pending_publications() == []
    assert core.get(1).state == outcome


# TASK-11
def test_fixture_never_enters_normal_dispatch(tmp_path: Path, clock: Clock) -> None:
    path = tmp_path / "probe"
    fixture = TaskEngine(path, capacity=1, clock=clock)
    fixture.set_daily_budget(10)
    fixture.submit_probe(REQUEST)
    ordinary = TaskEngine(path, capacity=1, admit=lambda _: "a" * 40)
    assert ordinary.claim() is None
    assert fixture.claim(probe=True)
    path = tmp_path / "queue"
    assert queue(path, clock).claim(probe=True) is None


# TASK-12
def test_restart_respects_queue_ownership(
    tmp_path: Path, clock: Clock, proposal: tuple[str, str, bytes]
) -> None:
    path = tmp_path / "tasks"
    base, _, data = proposal
    engine, session, token = running(path, clock, base)
    engine.accept_work(1, session, token, BytesIO(data), **LIMITS)
    (bundle,) = tmp_path.rglob("*.bundle")
    backup = path.rename(tmp_path / "original")
    queue(path, clock).restart()
    with pytest.raises(ValueError, match="replaced"):
        engine.restart()
    assert bundle.read_bytes()
    path.rename(tmp_path / "replacement")
    backup.rename(path)
    assert TaskEngine(path).accepted_work(1)


# TASK-14
def test_replace_checkpoint(
    tmp_path: Path, clock: Clock, proposal: tuple[str, str, bytes]
) -> None:
    base, _, data = proposal
    engine, session, token = running(tmp_path / "tasks", clock, base)
    engine.save_checkpoint(1, session, token, BytesIO(data), **LIMITS)
    (first,) = tmp_path.rglob("*.bundle")
    engine.save_checkpoint(1, session, token, BytesIO(data), **LIMITS)
    assert not first.exists()
    assert engine.checkpoint(1)
    engine.accept_work(1, session, token, BytesIO(data), **LIMITS)
    engine.restart()
    assert engine.checkpoint(1) and engine.accepted_work(1)
    assert len(list(tmp_path.rglob("*.bundle"))) == 2


# TASK-11
def test_assignment_cannot_be_rewritten(tmp_path: Path, clock: Clock) -> None:
    path = tmp_path / "tasks"
    engine, _, _ = running(path, clock, "a" * 40)
    assigned = engine.assignment(1)
    with closing(sqlite3.connect(path)) as db:
        for column in (
            "session_id",
            "base",
            "request_json",
            "parent_number",
            "root_number",
            "expected_draft",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                db.execute(f"UPDATE task SET {column} = ?", ("f" * 40,))
    assert assigned and engine.assignment(1) == assigned


# TASK-12
@pytest.mark.parametrize("committed", [False, True])
def test_process_death(
    tmp_path: Path, clock: Clock, proposal: tuple[str, str, bytes], committed: bool
) -> None:
    path = tmp_path / "tasks"
    base, _, data = proposal
    _, session, token = running(path, clock, base)
    # Kill the child at the SQLite commit boundary, bypassing all Python cleanup.
    code = """
import io, os, sys
from pathlib import Path
from sqlalchemy import event
from sqlmodel import Session
from outpost.features.bundles import ValidatedResult
from outpost.features.tasks import TaskEngine

engine = TaskEngine(Path("tasks"), clock=lambda: 0)
token, data = sys.stdin.buffer.read().split(b"\\n", 1)
def die(db):
    db.flush()
    if db.connection().exec_driver_sql("SELECT 1 FROM artifact").first():
        os._exit(42)

if sys.argv[1] == "before":
    event.listen(Session, "before_commit", die)
engine.accept_work(1,sys.argv[2],token.decode(),io.BytesIO(data),max_bytes=65536,max_commits=1)
os._exit(43)
"""
    result = subprocess.run(
        [sys.executable, "-c", code, "after" if committed else "before", session],
        cwd=tmp_path,
        input=token.encode() + b"\n" + data,
        timeout=30,
    )
    assert result.returncode == (43 if committed else 42)
    assert len(list(tmp_path.rglob("*.bundle"))) == 1
    reopened = TaskEngine(path, clock=clock)
    reopened.restart()
    assert reopened.get(1).state == (State.SHIPPING if committed else State.RUNNING)
    assert bool(reopened.accepted_work(1)) == committed
    assert bool(reopened.pending_publications()) == committed
    assert len(list(tmp_path.rglob("*.bundle"))) == int(committed)


# TASK-12
@pytest.mark.parametrize("missing", [False, True])
def test_stage_must_match_at_commit(
    tmp_path: Path,
    clock: Clock,
    proposal: tuple[str, str, bytes],
    monkeypatch: pytest.MonkeyPatch,
    missing: bool,
) -> None:
    from outpost.features import handoff

    base, _, data = proposal
    engine, session, token = running(tmp_path / "tasks", clock, base)
    stage = handoff.stage

    def damage(
        directory: Path,
        assigned: handoff.Assignment,
        data: BytesIO | FileIO,
        *,
        final: bool,
        max_bytes: int,
        max_commits: int,
    ):
        record = stage(
            directory,
            assigned,
            data,
            final=final,
            max_bytes=max_bytes,
            max_commits=max_commits,
        )
        (file,) = directory.glob("*.bundle")
        if missing:
            file.unlink()
        else:
            file.write_bytes(b"X" * record.size)
        return record

    monkeypatch.setattr(handoff, "stage", damage)
    with pytest.raises(TaskConflict):
        engine.accept_work(1, session, token, BytesIO(data), **LIMITS)
    assert engine.get(1).state == State.RUNNING
    assert engine.accepted_work(1) is None


# TASK-14
def test_read_during_replacement(
    tmp_path: Path,
    clock: Clock,
    proposal: tuple[str, str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from outpost.db.queue import Artifact
    from outpost.features import handoff

    path = tmp_path / "tasks"
    base, _, data = proposal
    engine, session, token = running(path, clock, base)
    other = TaskEngine(path, clock=clock)
    engine.save_checkpoint(1, session, token, BytesIO(data), **LIMITS)
    original = handoff.read

    def replace(directory: Path, assigned: handoff.Assignment, record: Artifact):
        monkeypatch.setattr(handoff, "read", original)
        # Replace after record selection, if another writer can enter here.
        with closing(sqlite3.connect(path, timeout=0)) as db:
            try:
                db.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                assert "locked" in str(error)
            else:
                db.rollback()
                other.save_checkpoint(1, session, token, BytesIO(data), **LIMITS)
        return original(directory, assigned, record)

    monkeypatch.setattr(handoff, "read", replace)
    assert engine.checkpoint(1) is not None


# TASK-11
def test_only_supported_roots_can_start(tmp_path: Path, clock: Clock) -> None:
    path = tmp_path / "tasks"
    owner = queue(path, clock)
    owner.cancel(1)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "INSERT INTO task(number,request_json,state) VALUES(?,?,'CANCELLED')",
            (2**31 - 3, REQUEST.model_dump_json()),
        )
    calls: list[TaskRequest] = []

    def admit(request: TaskRequest) -> str:
        calls.append(request)
        return "a" * 40

    engine = TaskEngine(path, capacity=1, clock=clock, admit=admit)
    last = engine.submit(REQUEST)
    assert last.number == 2**31 - 2
    assert engine.claim()
    engine.cancel(last.number)
    unsupported = engine.submit(REQUEST)
    assert engine.claim() is None
    assert calls == [REQUEST]
    assert engine.get(unsupported.number).session_id is None


# TASK-12, TASK-14
def test_cleanup_leaves_unexpected_directories(
    tmp_path: Path, clock: Clock, proposal: tuple[str, str, bytes]
) -> None:
    base, _, data = proposal
    engine, session, token = running(tmp_path / "tasks", clock, base)
    engine.save_checkpoint(1, session, token, BytesIO(data), **LIMITS)
    (file,) = tmp_path.rglob("*.bundle")
    file.unlink()
    file.mkdir()
    marker = file / "keep"
    marker.write_text("unrelated")
    engine.save_checkpoint(1, session, token, BytesIO(data), **LIMITS)
    engine.restart()
    assert marker.read_text() == "unrelated"
    assert engine.checkpoint(1) is not None
