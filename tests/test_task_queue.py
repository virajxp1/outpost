import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError

from outpost.features.tasks import TaskEngine, TaskNotFound
from outpost.kernel.tasks import State, TaskRequest


@pytest.fixture
def job() -> TaskRequest:
    return TaskRequest(
        repository="team/repo", prompt="test 🌊", time_limit_seconds=90, budget_cents=1
    )


# TASK-3
def test_reopen(tmp_path: Path, job: TaskRequest) -> None:
    path = tmp_path / "queue.db"
    first = TaskEngine(path).submit(job)
    reopened = TaskEngine(path)
    assert reopened.get(first.number).request == job
    assert reopened.submit(job).number == first.number + 1
    assert [e.state for e in reopened.history(first.number)] == [State.QUEUED]
    for operation in (reopened.get, reopened.cancel, reopened.history):
        with pytest.raises(TaskNotFound):
            operation(999)


# TASK-3
def test_failed_event_rolls_back_claim(tmp_path: Path, job: TaskRequest) -> None:
    path = tmp_path / "queue.db"
    engine = TaskEngine(path, capacity=1)
    task = engine.submit(job)
    with closing(sqlite3.connect(path)) as db:
        db.execute("""CREATE TRIGGER reject_event BEFORE INSERT ON event
                      BEGIN SELECT RAISE(ABORT, 'injected failure'); END""")
    with pytest.raises(IntegrityError, match="injected failure"):
        engine.claim()
    reopened = TaskEngine(path, capacity=1)
    assert reopened.get(task.number).state is State.QUEUED
    assert reopened.get(task.number).session_id is None
    assert len(reopened.history(task.number)) == 1


# TASK-4
def test_claim_order_and_capacity(tmp_path: Path, job: TaskRequest) -> None:
    path = tmp_path / "queue.db"
    for invalid in (0, -1, True):
        with pytest.raises(ValueError):
            TaskEngine(path, capacity=invalid)
    engine = TaskEngine(path, capacity=2)
    assert engine.claim() is None
    tasks = [engine.submit(job) for _ in range(3)]
    first, second = engine.claim(), engine.claim()
    assert first and second and first.session_id != second.session_id
    assert [first.number, second.number] == [t.number for t in tasks[:2]]
    assert engine.claim() is None
    with pytest.raises(ValueError):
        TaskEngine(path, capacity=3)
    with pytest.raises(ValueError):
        TaskEngine(path).claim()
    engine.cancel(first.number)
    third = engine.claim()
    assert third and third.number == tasks[2].number


# TASK-5
def test_cancel_before_claim(tmp_path: Path, job: TaskRequest) -> None:
    path = tmp_path / "queue.db"
    owner = TaskEngine(path)
    number = owner.submit(job).number
    for _ in range(2):
        assert owner.cancel(number).state is State.CANCELLED
    worker = TaskEngine(path, capacity=1)
    assert worker.claim() is None
    assert worker.get(number).session_id is None
    assert [e.state for e in worker.history(number)] == [State.QUEUED, State.CANCELLED]


# TASK-3
@pytest.mark.parametrize(
    "schema",
    [
        "CREATE TABLE existing (id INTEGER)",
        "CREATE VIEW existing AS SELECT 1",
    ],
)
def test_reject_foreign_database(tmp_path: Path, schema: str) -> None:
    path = tmp_path / "other.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute(schema)
    with pytest.raises(ValueError, match="unsupported"):
        TaskEngine(path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT name FROM sqlite_master").fetchall() == [
            ("existing",)
        ]


# TASK-1
def test_revalidate_before_enqueue(tmp_path: Path, job: TaskRequest) -> None:
    engine = TaskEngine(tmp_path / "queue.db", capacity=1)
    with pytest.raises(ValueError):
        engine.submit(job.model_copy(update={"budget_cents": -1}))
    assert engine.claim() is None


# TASK-3
def test_private_database(tmp_path: Path, job: TaskRequest) -> None:
    target = tmp_path / "queue #1 ? 🌊.db"
    link = tmp_path / "link"
    link.symlink_to(target)
    engine = TaskEngine(link)
    assert target.stat().st_mode & 0o077 == 0
    task = engine.submit(job)
    assert TaskEngine(target).get(task.number).request == job
