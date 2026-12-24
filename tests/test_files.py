from pathlib import Path

from fastapi.testclient import TestClient
from test_core_api import TASK, wired
from test_publication import Remote

ROOT = "/tasks/1/files"


def clients(path: Path) -> tuple[TestClient, TestClient, str]:
    core, backend, owner = wired(path, Remote())
    for _ in range(2):
        assert owner.post("/tasks", json=TASK).is_success
    core.runner.tick()
    job, secret = backend.launches[0]
    worker = TestClient(core.worker)
    worker.headers["Authorization"] = "Bearer " + secret.get_secret_value()
    return owner, worker, f"/tasks/1/{job.session_id}/files"


# FILE-1 FILE-2
def test_exchange(tmp_path: Path) -> None:
    path = tmp_path / "db"
    owner, worker, route = clients(path)
    data = bytes(range(256))
    assert owner.put(ROOT + "/input", content=data).status_code == 201
    assert worker.get(route).json() == [{"name": "input", "size": 256}]
    assert worker.get(route + "/input").content == data
    assert worker.put(route + "/output", content=data).status_code == 201
    _, _, owner = wired(path, Remote())
    assert owner.get(ROOT).json() == [{"name": "output", "size": 256}]
    assert owner.get(ROOT + "/output").content == data
    assert owner.get("/tasks/2/files/output").status_code == 404
    for fixture in (Path(__file__).parent / "fixtures/outbox").glob("*.txt"):
        body = fixture.read_bytes()
        name = "/" + fixture.name
        assert worker.put(route + name, content=body).is_success
        for suffix, mime in [("", "application/octet-stream"), ("/text", "text/plain")]:
            response = owner.get(ROOT + name + suffix)
            assert response.content == body
            headers = response.headers
            assert headers["content-type"].split(";")[0] == mime
            assert headers["x-content-type-options"] == "nosniff"
            assert "default-src 'none'" in headers["content-security-policy"]
            if not suffix:
                assert headers["content-disposition"].startswith("attachment")


# FILE-3
def test_scope(tmp_path: Path) -> None:
    owner, worker, route = clients(tmp_path / "db")
    assert owner.get(ROOT, headers={"Authorization": "Bearer wrong"}).status_code == 401
    target = tmp_path / "outside"
    target.write_bytes(b"private")
    (tmp_path / "link").symlink_to(target)
    for bad in ["..%2Foutside", "%2Fetc%2Fpasswd", "a%5Cb", ".hidden", "foo%00"]:
        assert not worker.put(route + "/" + bad, content=b"x").is_success
        assert not worker.get(route + "/" + bad).is_success
    assert owner.put(ROOT + "/link", content=b"safe").is_success
    assert worker.get(route + "/link").content == b"safe"
    assert target.read_bytes() == b"private"
    other = route.replace("/1/", "/2/")
    assert worker.get(other + "/link").status_code == 401
    assert worker.put(other + "/x", content=b"x").status_code == 401
    assert owner.post("/tasks/1/cancel").is_success
    assert worker.get(route + "/link").status_code == 401
    assert worker.put(route + "/x", content=b"x").status_code == 401


# FILE-4
def test_atomic(tmp_path: Path) -> None:
    owner, worker, route = clients(tmp_path / "db")
    for client, root in [(owner, ROOT), (worker, route)]:
        assert client.put(root + "/x", content=b"x" * (1048576 + 1)).status_code == 413
        assert (
            client.put(
                root + "/x", content=b"x", headers={"Content-Length": "5"}
            ).status_code
            == 400
        )
        assert client.put(root + "/x", content=b"ok").status_code == 201
        assert client.put(root + "/x", content=b"bad").status_code == 409
    assert owner.get(ROOT + "/x").content == worker.get(route + "/x").content == b"ok"


# FILE-5
def test_retention(tmp_path: Path) -> None:
    from pydantic import SecretStr
    from test_repositories import POLICY
    from test_runner import Fake

    from outpost.app import Core
    from outpost.features.files import FileLimits

    path = tmp_path / "db"
    owner, worker, route = clients(path)
    assert worker.put(route + "/x", content=b"abc").is_success
    assert owner.post("/tasks/1/cancel").is_success
    assert owner.get(ROOT + "/x").content == b"abc"

    def reopen(days: int) -> TestClient:
        core = Core(
            path,
            SecretStr("a" * 32),
            POLICY,
            Remote().app(),
            Fake(),
            {},
            file_limits=FileLimits(retention_days=days, total_bytes=3),
        )
        return TestClient(core.owner, headers=dict(owner.headers))

    client = reopen(7)
    assert client.put("/tasks/2/files/x", content=b"x").status_code == 413
    client = reopen(0)
    assert client.get(ROOT + "/x").status_code == 404
    assert client.put("/tasks/2/files/x", content=b"abc").is_success


# FILE-5
def test_default_week(tmp_path: Path) -> None:
    import sqlite3
    from contextlib import closing
    from time import time

    path = tmp_path / "db"
    owner, worker, route = clients(path)
    assert worker.put(route + "/x", content=b"data").is_success
    assert owner.post("/tasks/1/cancel").is_success
    with closing(sqlite3.connect(path)) as db:
        for days, status in [(6, 200), (7, 404)]:
            db.execute(
                "UPDATE event SET at=? WHERE number=1 AND state='CANCELLED'",
                (time() - days * 86400,),
            )
            db.commit()
            assert owner.get(ROOT + "/x").status_code == status
        assert db.execute("SELECT count(*) FROM transfer").fetchone() == (0,)
