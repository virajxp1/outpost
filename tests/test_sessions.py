import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError
from support import Clock, core

from outpost.features.tasks import SessionDenied, TaskEngine
from outpost.kernel.tasks import Signal, State, TaskConflict, TaskRequest


@pytest.fixture
def engine(tmp_path: Path, clock: Clock) -> TaskEngine:
    return core(tmp_path / "tasks.db", capacity=2, clock=clock)


def start(engine: TaskEngine, seconds: int = 600) -> str:
    engine.submit(
        TaskRequest(
            repository="team/repo",
            prompt="test",
            budget_cents=10,
            time_limit_seconds=seconds,
        )
    )
    task = engine.claim()
    assert task and task.session_id
    return task.session_id


# SESSION-1
def test_issue_rotate_and_reopen(
    engine: TaskEngine, tmp_path: Path, clock: Clock
) -> None:
    session = start(engine)
    with pytest.raises(TaskConflict):
        engine.issue_token(1, "other")
    secret = engine.issue_token(1, session)
    token = secret.get_secret_value()
    path = tmp_path / "tasks.db"
    assert token and token not in repr(secret)
    assert token.encode() not in path.read_bytes()
    assert token not in repr(engine.get(1).model_dump())
    assert token not in repr(engine.history(1))

    reopened = TaskEngine(path, clock=clock)
    assert (
        reopened.worker_contact(1, session, token, Signal.HEARTBEAT) == State.STARTING
    )
    replacement = reopened.issue_token(1, session).get_secret_value()
    with pytest.raises(SessionDenied):
        engine.worker_contact(1, session, token, Signal.READY)
    assert engine.worker_contact(1, session, replacement, Signal.READY) == State.RUNNING
    clock.now = 10
    assert engine.worker_contact(1, session, replacement, Signal.READY) == State.RUNNING
    assert engine.get(1).last_contact == 10
    assert len(engine.history(1)) == 3


# SESSION-2
def test_worker_scope(engine: TaskEngine) -> None:
    first, second = start(engine), start(engine)
    token = engine.issue_token(1, first).get_secret_value()
    other = engine.issue_token(2, second).get_secret_value()
    for number, session, supplied, signal in [
        (1, first, "", Signal.READY),
        (1, first, "☃" * len(token), Signal.READY),
        (1, first, first, Signal.READY),
        (1, first, other, Signal.READY),
        (1, second, token, Signal.HEARTBEAT),
        (2, second, token, Signal.HEARTBEAT),
        (999, first, token, Signal.HEARTBEAT),
        (1, first, token, Signal.FAILURE),
        (1, first, token, Signal.WORK_ACCEPTED),
    ]:
        with pytest.raises(SessionDenied, match="^session access denied$"):
            engine.worker_contact(number, session, supplied, signal)
    for number in (1, 2):
        assert engine.get(number).state == State.STARTING
        assert engine.get(number).last_contact is None
        assert len(engine.history(number)) == 2
        assert engine.spent(number) == 0
    engine.revoke_token(1, first)
    engine.revoke_token(1, first)
    with pytest.raises(SessionDenied):
        engine.worker_contact(1, first, token, Signal.READY)
    assert engine.worker_contact(2, second, other, Signal.READY) == State.RUNNING


# SESSION-3
@pytest.mark.parametrize(
    ("seconds", "due", "state"), [(10, 10, State.EXPIRED), (600, 360, State.LOST)]
)
def test_late_contact(
    engine: TaskEngine, clock: Clock, seconds: int, due: int, state: State
) -> None:
    session = start(engine, seconds)
    token = engine.issue_token(1, session).get_secret_value()
    clock.now = due
    with pytest.raises(SessionDenied):
        engine.worker_contact(1, session, "invalid", Signal.READY)
    assert engine.get(1).state == State.STARTING
    with pytest.raises(SessionDenied):
        engine.worker_contact(1, session, token, Signal.READY)
    assert engine.get(1).state == state
    assert engine.get(1).last_contact is None
    assert len(engine.history(1)) == 3
    with pytest.raises(TaskConflict):
        engine.issue_token(1, session)


# SESSION-3
def test_cannot_issue_after_deadline(engine: TaskEngine, clock: Clock) -> None:
    session = start(engine, 10)
    clock.now = 10
    with pytest.raises(TaskConflict):
        engine.issue_token(1, session)
    assert engine.get(1).state == State.EXPIRED


# SESSION-4
@pytest.mark.parametrize(
    "exit_state",
    [State.CANCELLED, State.LOST, State.EXPIRED, State.FAILED, State.SHIPPING],
)
def test_exit_clears_credential(
    engine: TaskEngine, clock: Clock, tmp_path: Path, exit_state: State
) -> None:
    session = start(engine)
    token = engine.issue_token(1, session).get_secret_value()
    engine.worker_contact(1, session, token, Signal.READY)
    reservation = engine.reserve(1, session, 5)
    assert reservation
    match exit_state:
        case State.CANCELLED:
            engine.cancel(1)
        case State.LOST:
            clock.now = 60
            engine.sweep()
        case State.EXPIRED:
            assert engine.reserve(1, session, 6) is None
        case State.FAILED:
            engine.signal(1, session, Signal.FAILURE)
        case State.SHIPPING:
            engine.signal(1, session, Signal.WORK_ACCEPTED)
        case _:
            pytest.fail("missing exit")
    assert engine.get(1).state == exit_state
    with pytest.raises(SessionDenied):
        engine.worker_contact(1, session, token, Signal.HEARTBEAT)
    engine.settle(reservation, 3)
    assert engine.spent(1) == 3
    with closing(sqlite3.connect(tmp_path / "tasks.db")) as db:
        assert db.execute("SELECT count(*) FROM credential").fetchone() == (0,)


# SESSION-1
def test_failed_rotation(engine: TaskEngine, tmp_path: Path) -> None:
    session = start(engine)
    token = engine.issue_token(1, session).get_secret_value()
    with closing(sqlite3.connect(tmp_path / "tasks.db")) as db:
        db.execute("""CREATE TRIGGER reject_rotation BEFORE UPDATE ON credential
                      BEGIN SELECT RAISE(ABORT, 'injected failure'); END""")
    with pytest.raises(IntegrityError, match="injected failure"):
        engine.issue_token(1, session)
    assert engine.worker_contact(1, session, token, Signal.READY) == State.RUNNING


# SESSION-1
def test_upgrade_without_grant(
    engine: TaskEngine, tmp_path: Path, clock: Clock
) -> None:
    session = start(engine)
    assert engine.reserve(1, session, 3)
    path = tmp_path / "tasks.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("DROP TABLE credential")
        db.execute("PRAGMA user_version = 3")
    migrated = TaskEngine(path, clock=clock, create=False)
    with pytest.raises(SessionDenied):
        migrated.worker_contact(1, session, "0" * 64, Signal.READY)
    assert migrated.spent(1) == 3
    assert migrated.get(1).state == State.STARTING
    token = migrated.issue_token(1, session).get_secret_value()
    assert migrated.worker_contact(1, session, token, Signal.READY) == State.RUNNING
