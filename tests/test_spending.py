import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from math import nextafter
from pathlib import Path
from threading import Barrier

import pytest
from support import Clock

from outpost.features.tasks import ReservationConflict, ReservationNotFound, TaskEngine
from outpost.kernel.tasks import Signal, State, TaskConflict, TaskRequest


def open_engine(
    path: Path, clock: Clock, capacity: int = 1, daily: int | None = 100
) -> TaskEngine:
    engine = TaskEngine(path, capacity=capacity, clock=clock)
    if daily is not None:
        engine.set_daily_budget(daily)
    return engine


@pytest.fixture
def engine(tmp_path: Path, clock: Clock) -> TaskEngine:
    return open_engine(tmp_path / "local.db", clock)


def request(budget: int = 10, seconds: int = 10**6) -> TaskRequest:
    return TaskRequest(
        repository="org/repo",
        prompt="test",
        budget_cents=budget,
        time_limit_seconds=seconds,
    )


def start(engine: TaskEngine, budget: int = 10) -> tuple[int, str]:
    task = engine.submit(request(budget))
    claimed = engine.claim()
    assert claimed and claimed.session_id
    assert claimed.number == task.number
    return task.number, claimed.session_id


# SPEND-1
def test_task_limit_exact_fit_and_over_by_one(engine: TaskEngine) -> None:
    number, session = start(engine, budget=10)
    assert engine.reserve(number, session, 4)
    assert engine.reserve(number, session, 6)
    assert engine.spent(number) == 10
    assert engine.get(number).state == State.STARTING
    assert engine.reserve(number, session, 1) is None
    assert engine.get(number).state == State.EXPIRED


# SPEND-1
def test_daily_limit_spans_tasks(tmp_path: Path, clock: Clock) -> None:
    engine = open_engine(tmp_path / "local.db", clock, capacity=2, daily=10)
    first, first_session = start(engine, budget=50)
    second, second_session = start(engine, budget=50)
    assert engine.reserve(first, first_session, 6)
    assert engine.reserve(second, second_session, 4)
    assert engine.spent_today() == 10
    assert engine.reserve(second, second_session, 1) is None
    assert engine.get(second).state == State.EXPIRED
    assert engine.get(first).state == State.STARTING


# SPEND-1
def test_reserve_rejects_bad_input(engine: TaskEngine, tmp_path: Path) -> None:
    number, session = start(engine)
    for cents in (0, -1, 2**31, True, 1.5):
        with pytest.raises(ValueError, match="invalid cents"):
            engine.reserve(number, session, cents)  # type: ignore[arg-type]
    with pytest.raises(TaskConflict):
        engine.reserve(number, "other", 1)
    unconfigured = open_engine(tmp_path / "other.db", Clock(), daily=None)
    unconfigured.submit(request())
    with pytest.raises(ValueError, match="claim requires a daily budget"):
        unconfigured.claim()
    assert unconfigured.get(1).state == State.QUEUED
    for budget in (0, 2**31, True):
        with pytest.raises(ValueError, match="invalid daily budget"):
            engine.set_daily_budget(budget)  # type: ignore[arg-type]
    assert engine.daily_budget() == 100
    assert engine.get(number).state == State.STARTING


# SPEND-1
def test_inactive_task_conflicts(engine: TaskEngine) -> None:
    number, session = start(engine)
    engine.cancel(number)
    with pytest.raises(TaskConflict):
        engine.reserve(number, session, 1)


# SPEND-1
def test_due_timeout_expires_without_reserving(
    engine: TaskEngine, clock: Clock
) -> None:
    engine.submit(request(seconds=5))
    task = engine.claim()
    assert task and task.session_id
    clock.now = 5
    assert engine.reserve(task.number, task.session_id, 1) is None
    assert engine.get(task.number).state == State.EXPIRED
    assert engine.spent(task.number) == 0


# SPEND-1
def test_silent_session_is_lost_without_reserving(
    engine: TaskEngine, clock: Clock
) -> None:
    number, session = start(engine)
    engine.signal(number, session, Signal.READY)
    clock.now = 60
    assert engine.reserve(number, session, 1) is None
    assert engine.get(number).state == State.LOST
    assert engine.spent(number) == 0


# SPEND-2
def test_refusal_expires_and_frees_slot(engine: TaskEngine, clock: Clock) -> None:
    number, session = start(engine, budget=5)
    engine.submit(request(budget=5))
    assert engine.claim() is None
    clock.now = 7
    assert engine.reserve(number, session, 6) is None
    assert [e.state for e in engine.history(number)][-1] == State.EXPIRED
    assert engine.history(number)[-1].at == 7
    assert engine.spent(number) == 0
    claimed = engine.claim()
    assert claimed and claimed.number == 2


# SPEND-3
def test_settle_lower_releases_headroom(engine: TaskEngine) -> None:
    number, session = start(engine, budget=10)
    reservation = engine.reserve(number, session, 10)
    assert reservation
    engine.settle(reservation, 3)
    assert engine.spent(number) == 3
    assert engine.reserve(number, session, 7)
    assert engine.spent(number) == 10


# SPEND-3
def test_settle_records_higher_cost_and_survives_close(engine: TaskEngine) -> None:
    number, session = start(engine, budget=10)
    reservation = engine.reserve(number, session, 5)
    assert reservation
    engine.settle(reservation, 12)
    assert engine.get(number).state == State.STARTING
    assert engine.spent(number) == 12
    engine.cancel(number)
    engine.settle(reservation, 12)
    assert engine.spent_today() == 12


# SPEND-3
def test_settle_repeat_and_conflict(engine: TaskEngine) -> None:
    number, session = start(engine)
    reservation = engine.reserve(number, session, 5)
    assert reservation
    engine.settle(reservation, 0)
    engine.settle(reservation, 0)
    with pytest.raises(ReservationConflict):
        engine.settle(reservation, 2)
    assert engine.spent(number) == 0
    for unknown in (999, 0, 2**63, True):
        with pytest.raises(ReservationNotFound):
            engine.settle(unknown, 1)
    for cents in (-1, 2**31, True):
        with pytest.raises(ValueError):
            engine.settle(reservation, cents)  # type: ignore[arg-type]


# SPEND-3
def test_unsettled_reservation_keeps_counting(engine: TaskEngine) -> None:
    number, session = start(engine)
    assert engine.reserve(number, session, 7)
    assert engine.spent(number) == 7
    assert engine.spent_today() == 7


# SPEND-4
@pytest.mark.parametrize("before", [86399.0, nextafter(86400.0, 0.0)])
def test_day_rolls_over_at_utc_midnight(
    tmp_path: Path, clock: Clock, before: float
) -> None:
    engine = open_engine(tmp_path / "local.db", clock, capacity=1, daily=10)
    clock.now = before
    number, session = start(engine, budget=50)
    yesterday = engine.reserve(number, session, 10)
    assert yesterday
    assert engine.spent_today() == 10
    clock.now = 86400
    assert engine.spent_today() == 0
    assert engine.spent(number) == 10
    assert engine.reserve(number, session, 10)
    assert engine.spent_today() == 10
    assert engine.spent(number) == 20
    engine.settle(yesterday, 4)
    assert engine.spent_today() == 10
    assert engine.spent(number) == 14
    clock.now = before
    assert engine.spent_today() == 4


# SPEND-4
def test_ledger_persists_and_v2_database_migrates(tmp_path: Path, clock: Clock) -> None:
    path = tmp_path / "local.db"
    engine = open_engine(path, clock)
    number, session = start(engine)
    assert engine.reserve(number, session, 4)
    reopened = TaskEngine(path, clock=clock)
    assert reopened.spent(number) == 4
    assert reopened.spent_today() == 4
    assert reopened.reserve(number, session, 1)
    with closing(sqlite3.connect(path)) as db:
        db.execute("DROP TABLE credential")
        db.execute("DROP TABLE reservation")
        db.execute("DROP TABLE budget")
        db.execute("PRAGMA user_version = 2")
    migrated = TaskEngine(path, clock=clock)
    assert migrated.daily_budget() is None
    with pytest.raises(ValueError, match="reserve requires a daily budget"):
        migrated.reserve(number, session, 2)
    migrated.set_daily_budget(100)
    assert migrated.get(number).state == State.STARTING
    assert migrated.spent(number) == 0
    assert migrated.reserve(number, session, 2)
    assert migrated.spent_today() == 2


# SPEND-2
def test_claim_waits_while_daily_budget_is_spent(tmp_path: Path, clock: Clock) -> None:
    engine = open_engine(tmp_path / "local.db", clock, capacity=2, daily=10)
    number, session = start(engine, budget=50)
    reservation = engine.reserve(number, session, 10)
    assert reservation
    engine.submit(request(budget=5))
    assert engine.claim() is None
    engine.settle(reservation, 9)
    claimed = engine.claim()
    assert claimed and claimed.number == 2


# SPEND-2
def test_competing_reservations_never_exceed_daily_budget(
    tmp_path: Path, clock: Clock
) -> None:
    path = tmp_path / "local.db"
    setup = open_engine(path, clock, capacity=8, daily=50)
    sessions = [start(setup, budget=100) for _ in range(8)]
    gate = Barrier(len(sessions), timeout=10)

    def reserve(pair: tuple[int, str]) -> int | None:
        number, session = pair
        engine = TaskEngine(path, clock=clock)
        gate.wait()
        return engine.reserve(number, session, 10)

    with ThreadPoolExecutor(max_workers=len(sessions)) as pool:
        results = list(pool.map(reserve, sessions))

    assert sum(r is not None for r in results) == 5
    assert setup.spent_today() == 50
    expired = [
        setup.get(n).state
        for (n, _), r in zip(sessions, results, strict=True)
        if r is None
    ]
    assert expired == [State.EXPIRED] * 3


# SPEND-5
def test_owner_changes_daily_budget_for_every_process(
    tmp_path: Path, clock: Clock
) -> None:
    path = tmp_path / "local.db"
    core = open_engine(path, clock, capacity=2, daily=None)
    owner = TaskEngine(path, clock=clock)
    owner.set_daily_budget(10)
    number, session = start(core, budget=50)
    assert core.reserve(number, session, 10)
    core.submit(request())
    assert core.claim() is None
    owner.set_daily_budget(20)
    assert core.daily_budget() == 20
    claimed = core.claim()
    assert claimed and claimed.session_id
    owner.set_daily_budget(5)
    assert core.reserve(claimed.number, claimed.session_id, 1) is None
    assert core.get(claimed.number).state == State.EXPIRED
