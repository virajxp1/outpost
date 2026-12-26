"""INDEX-1 INDEX-2 INDEX-3 INDEX-4 PANEL-9"""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event
from support import Clock, accept
from test_continuation import Review
from test_core_api import TASK, wired
from test_repositories import REPO

from outpost.kernel.tasks import State, TaskRequest


def test_private_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    core, backend, owner = wired(tmp_path / "db", Review())
    engine = core.runner.engine
    clock = Clock(86399)
    monkeypatch.setattr(engine, "_clock", clock)
    owner.post("/tasks", json=TASK)
    core.runner.tick()
    job, secret = backend.launches[0]
    token = secret.get_secret_value()
    worker = TestClient(core.worker, headers={"Authorization": "Bearer " + token})
    for path in ("/tasks", "/spend/today", "/repositories"):
        assert TestClient(core.owner).get(path).status_code == 401
        assert owner.get(path, headers=worker.headers).status_code == 401
        assert worker.get(path).status_code == 404
    assert owner.get("/repositories").json() == {"repositories": [REPO]}
    assert engine.reserve(1, job.session_id, 5)
    assert owner.get("/spend/today").json() == dict(
        day="1970-01-01", used_cents=5, limit_cents=100
    )
    clock.now += 1
    assert owner.get("/spend/today").json() == dict(
        day="1970-01-02", used_cents=0, limit_cents=100
    )
    engine.extend(1, 30)
    assert worker.post(f"/tasks/1/{job.session_id}/log", content=b"<script>").is_success
    row = owner.get("/tasks").json()["tasks"][0]
    assert row == dict(
        number=1,
        repository=REPO,
        name="test",
        state="STARTING",
        created_at=86399,
        ended_at=None,
        elapsed_seconds=1,
        activity="[redacted]",
        spent_cents=5,
        time_limit_seconds=150,
        budget_cents=10,
        draft_url=None,
        reason=None,
        extension_seconds=1650,
        root_branch="outpost/1",
        parent_number=None,
        actions=["cancel", "extend", "upload"],
    )


def test_pages(tmp_path: Path) -> None:
    core, _, owner = wired(tmp_path / "db", Review())
    engine = core.runner.engine
    task = TaskRequest.model_validate(TASK)
    for _ in range(105):
        engine.submit(task)
    for query in ("limit=0", "limit=101", "before=0", "before=9223372036854775808"):
        assert owner.get("/tasks?" + query).status_code == 422
    statements: list[str] = []

    def record(conn: object, cursor: object, statement: str, *args: object) -> None:
        statements.append(statement)

    event.listen(Engine, "before_cursor_execute", record)
    try:
        page = owner.get("/tasks?limit=100").json()
    finally:
        event.remove(Engine, "before_cursor_execute", record)
    assert len(statements) == 1
    assert [t["number"] for t in page["tasks"]] == list(range(105, 5, -1))
    engine.submit(task)
    rest = owner.get("/tasks", params={"before": page["next_before"]}).json()
    assert [t["number"] for t in rest["tasks"]] == [5, 4, 3, 2, 1]
    assert rest["next_before"] is None


@pytest.mark.parametrize("state", list(State))
def test_actions(tmp_path: Path, state: State) -> None:
    path = tmp_path / "db"
    core, _, owner = wired(path, Review())
    owner.post("/tasks", json=TASK)
    core.runner.tick()
    draft = f"https://github.com/{REPO}/pull/1" if state == State.SUCCEEDED else None
    with sqlite3.connect(path) as db:
        db.execute(
            "update task set last_contact=claimed_at,state=?,draft_url=?",
            (state, draft),
        )
    actions = owner.get("/tasks").json()["tasks"][0]["actions"]
    assert ("open_draft" in actions) == bool(draft)
    assert ("extend" in actions) == owner.post(
        "/tasks/1/extend", json={"seconds": 1}
    ).is_success
    assert ("upload" in actions) == owner.put(
        "/tasks/1/files/x", content=b"x"
    ).is_success
    assert ("continue" in actions) == owner.post(
        "/tasks/1/continue", json=dict(TASK, context="x")
    ).is_success
    assert ("cancel" in actions) == owner.post("/tasks/1/cancel").is_success


@pytest.mark.usefixtures("validation_cli")
def test_lineage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    remote = Review()
    core, backend, owner = wired(tmp_path / "db", remote)
    clock = Clock(100)
    monkeypatch.setattr(core.runner.engine, "_clock", clock)
    owner.post("/tasks", json=TASK)
    core.runner.tick()
    engine = core.runner.engine
    clock.now += 5
    assert engine.reserve(1, backend.launches[0][0].session_id, 1)
    accept(engine, 1, *backend.ready(engine))
    clock.now += 10
    core.runner.tick()
    remote.calls.clear()
    page = owner.get("/tasks").json()
    assert page["continue_requires_live_check"] and not remote.calls
    row = page["tasks"][0]
    assert row["elapsed_seconds"] == 5 and row["ended_at"] == 115
    assert row["actions"] == ["continue", "open_draft"] and row["ended_at"]
    engine.set_daily_budget(1)
    assert owner.get("/tasks").json()["tasks"][0]["actions"] == ["open_draft"]
    assert (
        owner.post("/tasks/1/continue", json=dict(TASK, context="private")).status_code
        == 409
    )
    engine.set_daily_budget(100)
    assert owner.post(
        "/tasks/1/continue", json=dict(TASK, context="private")
    ).is_success
    response = owner.get("/tasks")
    assert "private" not in response.text
    child, parent = response.json()["tasks"]
    assert child["parent_number"] == 1 and child["root_branch"] == "outpost/1"
    assert parent["actions"] == ["open_draft"]


def test_deep_page(tmp_path: Path) -> None:
    path = tmp_path / "db"
    core, _, owner = wired(path, Review())
    task = TaskRequest.model_validate(TASK)
    for _ in range(100):
        core.runner.engine.submit(task)
    # Count SQLite VM steps instead of measuring elapsed time on a shared host.
    steps = 0

    def count() -> int:
        nonlocal steps
        steps += 1
        return 0

    def monitor(db: sqlite3.Connection, *args: object) -> None:
        db.set_progress_handler(count, 1000)

    event.listen(Engine, "checkout", monitor)
    try:

        def cost() -> int:
            nonlocal steps
            steps = 0
            assert len(owner.get("/tasks?before=101&limit=100").json()["tasks"]) == 100
            return steps

        baseline = cost()
        with sqlite3.connect(path) as db:
            for _ in range(10):
                db.execute("""INSERT INTO task(request_json,state,extra_seconds,probe,
                    managed,cleaned,recovered,delivered,startup_grace)
                    SELECT request_json,state,extra_seconds,probe,managed,cleaned,
                    recovered,delivered,startup_grace FROM task LIMIT 100""")
        # Allow 100 instructions per newer task, enough for a single scan.
        assert cost() - baseline < 100
    finally:
        event.remove(Engine, "checkout", monitor)
