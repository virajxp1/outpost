from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_core_api import TASK, shipping, wired
from test_publication import Remote

from outpost.features.tasks import TaskEngine


# OWNER-1 OWNER-2
def test_replay(tmp_path: Path) -> None:
    path = tmp_path / "db"
    core, backend, owner = wired(path, Remote())
    events = "/tasks/1/events"
    worker = TestClient(core.worker)
    assert TestClient(core.owner).get(events).status_code == 401
    assert worker.get(events).status_code == 404
    assert owner.post("/tasks", json=dict(TASK, origin="local")).status_code == 422
    assert owner.post("/tasks", json=TASK).status_code == 201
    core.runner.tick()
    job, secret = backend.launches[0]
    worker.headers["Authorization"] = "Bearer " + secret.get_secret_value()
    prefix = f"/tasks/1/{job.session_id}/"
    first = owner.get(events).json()["events"]
    assert [e["state"] for e in first] == ["QUEUED", "STARTING"]
    assert worker.post(prefix + "log", content=b"x" * 1025).status_code == 413
    assert worker.post(prefix + "log", content=b"secret\norigin=local").is_success
    assert worker.post(prefix + "ready").is_success
    engine = core.runner.engine
    reservation = engine.reserve(1, job.session_id, 5)
    assert reservation
    assert owner.get(events).json()["spent_cents"] == 5
    engine.settle(reservation, 2)
    notice = "file transfer incomplete"
    assert worker.post(prefix + "log", content=notice).is_success
    for _ in range(32):
        assert worker.post(prefix + "log", content=b"testing").is_success
    reopened, _, client = wired(path, Remote())
    page = client.get(events, params={"after": first[-1]["sequence"]}).json()
    assert page["spent_cents"] == reopened.runner.engine.spent(1) == 2
    rest = page["events"]
    assert rest[0]["log"] == "[redacted]"
    assert rest[1]["state"] == "RUNNING"
    assert rest[2]["log"] == notice
    assert rest[-1]["log"] == "testing"
    assert len(rest) == 33
    assert first + rest == client.get(events).json()["events"]
    assert len(engine.history(1)) == 3
    assert engine.get(1).origin == "owner"
    assert b"secret" not in path.read_bytes()


# OWNER-3
@pytest.mark.usefixtures("validation_cli")
def test_delivery_restart(tmp_path: Path) -> None:
    path = tmp_path / "db"
    core, client = shipping(path, Remote())
    route = "/tasks/1/delivery"
    assert client.get(route).status_code == 404
    core.runner.tick()
    assert TestClient(core.owner).get(route).status_code == 401
    result = client.get(route).json()
    assert result["draft_url"] == core.runner.engine.get(1).draft_url
    engine = TaskEngine(path, create=False)
    assert engine.inbox.pending(1, "local") is None
    assert not engine.inbox.ack(1, "local", result["id"])
    _, _, client = wired(path, Remote())
    assert client.get(route).json() == result
    assert client.post(route + "/" + result["id"]).is_success
    _, _, client = wired(path, Remote())
    assert client.get(route).status_code == 404
