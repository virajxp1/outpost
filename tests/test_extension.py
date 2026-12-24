"""TASK-19. Time-only owner extensions."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from support import Clock, core
from test_core_api import TASK, wired
from test_publication import Remote
from test_task_races import request

from outpost.features.tasks import TaskEngine
from outpost.kernel.tasks import Signal, State, TaskConflict


def test_extend(tmp_path: Path, clock: Clock) -> None:
    path = tmp_path / "q"
    engine = core(path, 1, clock=clock)
    engine.submit(request())
    task = engine.claim(managed=True, deadline_seconds=150)
    assert task and task.session_id
    engine.extend(1, 10)
    clock.now = 110
    engine.signal(1, task.session_id, Signal.READY)
    assert engine.reserve(1, task.session_id, 5)
    before = engine.daily_usage()
    engine.extend(1, 20)
    engine = TaskEngine(path, clock=clock)
    with pytest.raises(TaskConflict):
        engine.extend(1, 1)
    events, spent = engine.updates(1, 0)
    assert spent == 5 and engine.daily_usage() == before
    assert engine.get(1).request == request()
    assert [e.added_seconds for e in events] == [None, None, 10, None, 20]
    assert len(engine.history(1)) == 3
    clock.now = 149
    engine.sweep()
    assert engine.get(1).state == State.RUNNING
    clock.now = 150
    with pytest.raises(TaskConflict):
        engine.extend(1, 1)
    assert engine.get(1).state == State.EXPIRED


def test_api(tmp_path: Path) -> None:
    app, backend, owner = wired(tmp_path / "db", Remote())
    route = "/tasks/1/extend"
    data = {"seconds": 1}
    assert TestClient(app.owner).post(route, json=data).status_code == 401
    assert TestClient(app.worker).post(route, json=data).status_code == 404
    assert owner.post(route, json=data).status_code == 404
    owner.post("/tasks", json=TASK)
    assert owner.post(route, json=data).status_code == 409
    app.runner.tick()
    for value in [0, -1, True, 1.1, "1", None, 2**32]:
        assert owner.post(route, json={"seconds": value}).status_code == 422
    assert owner.post(route, json=dict(data, budget_cents=2)).status_code == 422
    assert (
        owner.post(route, json={"seconds": backend.deadline_seconds - 119}).status_code
        == 409
    )
    assert owner.post(route, json=data).json()["state"] == "STARTING"
    assert owner.get("/tasks/1/events").json()["events"][-1]["added_seconds"] == 1


@pytest.mark.parametrize("expire", [True, False])
def test_race(tmp_path: Path, clock: Clock, expire: bool) -> None:
    path = tmp_path / "db"
    engine = core(path, 1, clock=clock)
    engine.submit(request())
    engine.claim(managed=True, deadline_seconds=300)
    owner = TaskEngine(path, clock=clock)
    clock.now = 120 if expire else 1
    gate = Barrier(2, timeout=10)

    def extend() -> bool:
        gate.wait()
        try:
            owner.extend(1, 1)
        except TaskConflict:
            return False
        return True

    with ThreadPoolExecutor() as pool:
        result = pool.submit(extend)
        gate.wait()
        if expire:
            engine.sweep()
        else:
            engine.cancel(1)
    assert engine.get(1).state == (State.EXPIRED if expire else State.CANCELLED)
    with pytest.raises(TaskConflict):
        owner.extend(1, 1)
    events, _ = engine.updates(1, 0)
    assert events[-1].state == engine.get(1).state
    assert sum(e.added_seconds or 0 for e in events) == int(result.result())
    assert not expire or not result.result()


def test_atomic(tmp_path: Path, clock: Clock) -> None:
    path = tmp_path / "db"
    engine = core(path, 1, clock=clock)
    engine.submit(request())
    engine.claim(managed=True, deadline_seconds=300)
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TRIGGER fail BEFORE INSERT ON event "
            "WHEN NEW.added_seconds IS NOT NULL BEGIN SELECT RAISE(ABORT,'audit'); END"
        )
    with pytest.raises(IntegrityError, match="audit"):
        engine.extend(1, 5)
    clock.now = 120
    engine.sweep()
    assert engine.get(1).state == State.EXPIRED


def test_provider_bound(tmp_path: Path, clock: Clock) -> None:
    from test_compute_contract import FakeGceCloud, make_policy
    from test_reconciliation import Harness

    cloud = Harness(tmp_path / "q", clock, FakeGceCloud())
    cloud.submit(limit=make_policy().deadline_seconds - 1)
    cloud.launch()
    engine = cloud.reboot().engine
    engine.extend(1, 1)
    with pytest.raises(TaskConflict):
        engine.extend(1, 1)


def test_budget_expiry(tmp_path: Path, clock: Clock) -> None:
    engine = core(tmp_path / "db", 1, clock=clock)
    engine.submit(request())
    task = engine.claim(managed=True, deadline_seconds=300)
    assert task and task.session_id
    engine.extend(1, 10)
    assert engine.reserve(1, task.session_id, 100)
    assert engine.reserve(1, task.session_id, 1) is None
    with pytest.raises(TaskConflict):
        engine.extend(1, 10)
    assert engine.get(1).state == State.EXPIRED
    assert engine.spent(1) == 100
