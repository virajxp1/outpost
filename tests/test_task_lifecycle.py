from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from sqlmodel import Session

from outpost.features.tasks import TaskEngine
from outpost.kernel.tasks import Signal, State, TaskConflict, TaskRequest


@dataclass
class Clock:
    now: float = 0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def engine(tmp_path: Path, clock: Clock) -> TaskEngine:
    return TaskEngine(tmp_path / "local.db", capacity=1, clock=clock)


def claim(engine: TaskEngine, seconds: int = 3600) -> str:
    engine.submit(
        TaskRequest(
            repository="org/repo",
            prompt="test",
            budget_cents=1,
            time_limit_seconds=seconds,
        )
    )
    task = engine.claim()
    assert task and task.session_id
    return task.session_id


# TASK-7
@pytest.mark.parametrize(("contact", "deadline"), [(False, 360), (True, 1800)])
def test_startup(
    engine: TaskEngine, clock: Clock, contact: bool, deadline: int
) -> None:
    session = claim(engine)
    if contact:
        clock.now = 359
        assert engine.signal(1, session, Signal.HEARTBEAT).state == State.STARTING
    clock.now = deadline - 1
    assert engine.sweep() == []
    clock.now = deadline
    assert engine.signal(1, session, Signal.READY).state == State.LOST
    assert engine.sweep() == []
    with pytest.raises(TaskConflict):
        engine.signal(1, session, Signal.HEARTBEAT)


# TASK-7, TASK-8
def test_silence(engine: TaskEngine, clock: Clock, tmp_path: Path) -> None:
    session = claim(engine)
    clock.now = 350
    assert engine.signal(1, session, Signal.READY).state == State.RUNNING
    clock.now += 59
    engine.signal(1, session, Signal.HEARTBEAT)
    clock.now += 59
    with pytest.raises(TaskConflict):
        engine.signal(1, "other", Signal.HEARTBEAT)
    assert engine.sweep() == []
    clock.now += 1
    reopened = TaskEngine(tmp_path / "local.db", clock=clock)
    assert [t.state for t in reopened.sweep()] == [State.LOST]
    assert engine.get(1).state == State.LOST
    assert len(engine.history(1)) == 4


# TASK-8
def test_restart_grace(engine: TaskEngine, clock: Clock, tmp_path: Path) -> None:
    session = claim(engine)
    engine.signal(1, session, Signal.READY)
    clock.now = 120
    reopened = TaskEngine(tmp_path / "local.db", capacity=1, clock=clock)
    reopened.restart()
    clock.now += 59
    assert engine.sweep() == []
    clock.now += 1
    assert reopened.sweep()[0].state == State.LOST


# TASK-9
@pytest.mark.parametrize("running", [True, False])
def test_time_limit(engine: TaskEngine, clock: Clock, running: bool) -> None:
    clock.now = 100
    session = claim(engine, 30)
    if running:
        engine.signal(1, session, Signal.READY)
    clock.now = 129
    assert engine.sweep() == []
    clock.now = 130
    engine.restart()
    assert engine.signal(1, session, Signal.HEARTBEAT).state == State.EXPIRED


# TASK-9
@pytest.mark.parametrize("running", [True, False])
@pytest.mark.parametrize(
    ("signal", "state"),
    [(Signal.BUDGET_REFUSED, State.EXPIRED), (Signal.FAILURE, State.FAILED)],
)
def test_exit(engine: TaskEngine, running: bool, signal: Signal, state: State) -> None:
    session = claim(engine)
    if running:
        engine.signal(1, session, Signal.READY)
    assert engine.signal(1, session, signal).state == state
    with pytest.raises(TaskConflict):
        engine.cancel(1)
    with pytest.raises(TaskConflict):
        engine.signal(1, session, Signal.READY)
    assert claim(engine) != session


# TASK-5, TASK-7
def test_session_guard(engine: TaskEngine) -> None:
    session = claim(engine)
    with pytest.raises(TaskConflict):
        engine.signal(1, session, Signal.WORK_ACCEPTED)
    engine.signal(1, session, Signal.READY)
    engine.cancel(1)
    for signal in Signal:
        with pytest.raises(TaskConflict):
            engine.signal(1, session, signal)
    assert engine.get(1).state == State.CANCELLED


# TASK-10
def test_recover_publication(engine: TaskEngine, tmp_path: Path, clock: Clock) -> None:
    session = claim(engine)
    engine.signal(1, session, Signal.READY)
    assert engine.signal(1, session, Signal.WORK_ACCEPTED).state == State.SHIPPING
    with pytest.raises(TaskConflict):
        engine.cancel(1)
    with pytest.raises(TaskConflict):
        engine.signal(1, session, Signal.FAILURE)
    assert claim(engine) != session
    for bad in ("", "https://github.com/org/other/pull/1", "javascript:bad"):
        with pytest.raises(ValueError):
            engine.finish_publication(1, bad)

    drafts: dict[int, str] = {}

    def publish(core: TaskEngine) -> str:
        (task,) = core.pending_publications()
        return drafts.setdefault(
            task.number, f"https://github.com/org/repo/pull/{len(drafts) + 1}"
        )

    url = publish(engine)
    # Crash after the fake publisher stores the result, before acknowledgement.
    clock.now += 4000
    reopened = TaskEngine(tmp_path / "local.db", capacity=1, clock=clock)
    reopened.restart()
    assert [t.number for t in reopened.sweep()] == [2]
    assert publish(reopened) == url
    assert len(drafts) == 1
    assert reopened.finish_publication(1, url).state == State.SUCCEEDED
    assert engine.finish_publication(1, url).draft_url == url
    assert engine.pending_publications() == []
    with pytest.raises(TaskConflict):
        engine.finish_publication(1, url + "2")
    assert [e.state for e in engine.history(1)] == [
        State.QUEUED,
        State.STARTING,
        State.RUNNING,
        State.SHIPPING,
        State.SUCCEEDED,
    ]


# TASK-10
def test_publication_failure(engine: TaskEngine) -> None:
    session = claim(engine)
    with pytest.raises(TaskConflict):
        engine.finish_publication(1, None)
    engine.signal(1, session, Signal.READY)
    engine.signal(1, session, Signal.WORK_ACCEPTED)
    assert engine.finish_publication(1, None).state == State.FAILED
    assert engine.get(1).draft_url is None
    assert engine.pending_publications() == []


# TASK-8
def test_delayed_contact(engine: TaskEngine, clock: Clock) -> None:
    session = claim(engine)
    clock.now = 50
    engine.restart()
    with pytest.raises(TaskConflict):
        engine.signal(1, session, Signal.READY, observed_at=49)
    engine.signal(1, session, Signal.READY)
    clock.now = 170
    engine.restart()
    clock.now = 220
    for stamp in (49, 169, 221, float("nan")):
        with pytest.raises(TaskConflict):
            engine.signal(1, session, Signal.HEARTBEAT, observed_at=stamp)
    clock.now = 230
    assert engine.sweep()[0].state == State.LOST


# TASK-8
def test_report_waiting_for_lock(
    engine: TaskEngine, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = claim(engine)
    clock.now = 100
    queue = engine._queue  # pyright: ignore[reportPrivateUsage]
    enter = queue.write

    @contextmanager
    def contended() -> Generator[Session, None, None]:
        # Another writer commits a later heartbeat while this report waits.
        monkeypatch.setattr(queue, "write", enter)
        clock.now = 101
        engine.signal(1, session, Signal.HEARTBEAT)
        with enter() as db:
            yield db

    monkeypatch.setattr(queue, "write", contended)
    assert engine.signal(1, session, Signal.READY).state == State.RUNNING


# TASK-8, TASK-9
def test_buffered_exit_after_later_contact(engine: TaskEngine, clock: Clock) -> None:
    session = claim(engine)
    clock.now = 10
    engine.signal(1, session, Signal.READY)
    clock.now = 30
    engine.signal(1, session, Signal.HEARTBEAT)
    assert (
        engine.signal(1, session, Signal.FAILURE, observed_at=20).state == State.FAILED
    )


# TASK-10
def test_draft_url_ignores_repository_case(engine: TaskEngine) -> None:
    engine.submit(
        TaskRequest(
            repository="team/kit", prompt="test", budget_cents=1, time_limit_seconds=60
        )
    )
    task = engine.claim()
    assert task and task.session_id
    engine.signal(1, task.session_id, Signal.READY)
    engine.signal(1, task.session_id, Signal.WORK_ACCEPTED)
    with pytest.raises(ValueError):
        engine.finish_publication(1, "https://github.com/team/k\u0131t/pull/3")
    assert engine.get(1).state == State.SHIPPING
    url = "https://github.com/Team/Kit/pull/3"
    assert engine.finish_publication(1, url).draft_url == url


# TASK-7
def test_repeated_ready(engine: TaskEngine, clock: Clock) -> None:
    session = claim(engine)
    clock.now = 10
    engine.signal(1, session, Signal.READY)
    clock.now = 50
    task = engine.signal(1, session, Signal.READY)
    assert (task.state, task.last_contact) == (State.RUNNING, 50)
    assert len(engine.history(1)) == 3


# TASK-10
def test_repeated_publication_failure(engine: TaskEngine) -> None:
    session = claim(engine)
    engine.signal(1, session, Signal.FAILURE)
    with pytest.raises(TaskConflict):
        engine.finish_publication(1, None)
    engine.submit(
        TaskRequest(
            repository="org/repo", prompt="t", budget_cents=1, time_limit_seconds=9
        )
    )
    session = engine.claim()
    assert session and session.session_id
    engine.signal(2, session.session_id, Signal.READY)
    engine.signal(2, session.session_id, Signal.WORK_ACCEPTED)
    assert engine.finish_publication(2, None).state == State.FAILED
    assert engine.finish_publication(2, None).state == State.FAILED
    assert len(engine.history(2)) == 5
    with pytest.raises(TaskConflict):
        engine.finish_publication(2, "https://github.com/org/repo/pull/1")
