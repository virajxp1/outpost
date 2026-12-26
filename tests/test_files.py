import asyncio
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.types import Message, Scope
from test_core_api import TASK, shipping, wired
from test_publication import Remote

from outpost.features import files

ROOT = "/tasks/1/files"
MIB = 1 << 20


def stored(path: Path) -> int:
    with closing(sqlite3.connect(path)) as db:
        return int(db.execute("SELECT count(*) FROM transfer").fetchone()[0])


def clients(path: Path) -> tuple[TestClient, TestClient, str]:
    core, backend, owner = wired(path, Remote())
    for _ in range(2):
        assert owner.post("/tasks", json=TASK).is_success
    core.runner.tick()
    job, secret = backend.launches[0]
    worker = TestClient(core.worker)
    worker.headers["Authorization"] = "Bearer " + secret.get_secret_value()
    return owner, worker, f"/tasks/1/{job.session_id}/files"


def inert(headers: Mapping[str, str]) -> None:
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["cache-control"] == "no-store"
    assert headers["content-security-policy"] == (
        "default-src 'none'; sandbox; frame-ancestors 'none'"
    )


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
        for suffix, mime in [
            ("", "application/octet-stream"),
            ("/text", "text/plain; charset=utf-8"),
        ]:
            response = owner.get(ROOT + name + suffix)
            assert response.content == body
            headers = response.headers
            assert headers["content-type"] == mime
            assert headers["content-disposition"] == (
                "inline" if suffix else 'attachment; filename="download.bin"'
            )
            inert(headers)
    inert(owner.get(ROOT).headers)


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


# FILE-3 FILE-4
@pytest.mark.parametrize(
    ("event", "status"), [("disconnect", 400), ("stall", 408), ("revoke", 401)]
)
def test_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: str, status: int
) -> None:
    owner, worker, route = clients(tmp_path / "db")
    monkeypatch.setattr("outpost.app.RECEIVE_SECONDS", 0.05 if event == "stall" else 30)
    scope: Scope = dict(
        type="http",
        method="PUT",
        path=route + "/x",
        query_string=b"",
        headers=[
            (b"authorization", worker.headers["Authorization"].encode()),
            (b"content-length", b"8"),
        ],
    )
    sent: list[Message] = []
    first = True

    async def receive() -> Message:
        nonlocal first
        if first:
            first = False
            return dict(type="http.request", body=b"part", more_body=True)
        if event == "revoke":
            cancelled = await asyncio.to_thread(owner.post, "/tasks/1/cancel")
            assert cancelled.is_success
            return dict(type="http.request", body=b"done", more_body=False)
        if event == "stall":
            await asyncio.sleep(5)
        return dict(type="http.disconnect")

    async def send(message: Message) -> None:
        sent.append(message)

    async def upload() -> None:
        await worker.app(scope, receive, send)

    asyncio.run(upload())
    assert sent[0]["status"] == status
    assert owner.get(ROOT).json() == [] and stored(tmp_path / "db") == 0


# FILE-6
def test_task_share(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner, worker, route = clients(tmp_path / "db")
    for index in range(16):
        assert worker.put(f"{route}/{index}", content=b"x" * MIB).is_success
    assert worker.put(route + "/more", content=b"x").status_code == 507
    # A worker that fills its share blocks neither its owner nor another task.
    monkeypatch.setattr(files, "MAX_TASK_FILES", 1)
    for root in (ROOT, "/tasks/2/files"):
        assert owner.put(root + "/x", content=b"").is_success
        assert owner.put(root + "/y", content=b"").status_code == 507
    monkeypatch.setattr(files, "MAX_FILES", 18)
    monkeypatch.setattr(files, "MAX_TASK_FILES", 2)
    assert owner.put(ROOT + "/y", content=b"").status_code == 507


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
    assert client.put("/tasks/2/files/x", content=b"x").status_code == 507
    client = reopen(0)
    assert client.get(ROOT + "/x").status_code == 404
    assert client.put("/tasks/2/files/x", content=b"abc").is_success


# FILE-5
@pytest.mark.parametrize("sweep", [True, False])
def test_default_week(tmp_path: Path, sweep: bool) -> None:
    from time import time

    path = tmp_path / "db"
    owner, worker, route = clients(path)
    core, _, _ = wired(path, Remote())
    assert worker.put(route + "/x", content=b"data").is_success
    assert owner.post("/tasks/1/cancel").is_success
    with closing(sqlite3.connect(path)) as db:
        for days, status in [(6, 200), (7, 404)]:
            db.execute(
                "UPDATE event SET at=? WHERE number=1 AND state='CANCELLED'",
                (time() - days * 86400,),
            )
            db.commit()
            if sweep:
                core.runner.tick()
                assert stored(path) == (status == 200)
            else:
                assert owner.get(ROOT + "/x").status_code == status
    assert stored(path) == 0


# FILE-5
@pytest.mark.usefixtures("validation_cli")
def test_shipping_rejects_upload(tmp_path: Path) -> None:
    path = tmp_path / "db"
    _, owner = shipping(path, Remote())
    assert owner.put(ROOT + "/late", content=b"x").status_code == 409
    assert stored(path) == 0


# FILE-1 FILE-3 FILE-4 FILE-6 FILE-8
def test_worker_transport(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    import test_cli_flow as cli

    from outpost.listeners import pinned_request
    from outpost.worker.main import Job

    token = tmp_path / "owner"
    token.write_text(cli.SECRET)
    token.chmod(0o600)
    running = cli.Running(tmp_path, token)
    source = tmp_path.resolve() / "input.bin"
    target = source.with_name("download")
    source.write_bytes(bytes(range(256)) * 4096)
    with running.serve() as core:
        assert cli.invoke(core, token, *cli.SUBMIT, prompt=cli.PROMPT)[0] == 0
        running.work("ready")
        assignment, secret = running.compute.launches[0]
        job = Job(
            address="127.0.0.1",
            port=running.worker,
            pin=running.pin,
            number=assignment.number,
            session_id=assignment.session_id,
            token=secret,
            base=assignment.base,
            prompt=cli.PROMPT,
        )
        for invalid in ("files/..", "put/a/b", "files/x/text"):
            with pytest.raises(OSError, match="invalid file transfer"):
                job.request(invalid, b"")
        with pytest.raises(OSError, match="invalid file transfer"):
            job.request("put/large", b"x" * (MIB + 1))
        assert json.loads(job.request("files", b"")) == []
        assert cli.invoke(core, token, "send", "1", str(source))[0] == 0
        assert json.loads(job.request("files", b"")) == [
            {"name": source.name, "size": MIB}
        ]
        with pytest.raises(OSError, match="too large"):
            pinned_request(
                job.address,
                job.port,
                job.pin,
                "GET",
                f"/tasks/1/{job.session_id}/files/input.bin",
                secret.get_secret_value(),
                limit=MIB - 1,
            )
        data = job.request("files/input.bin", b"")
        assert data == source.read_bytes()
        assert job.request("put/output.bin", data) == b""
        # A retry after a lost acknowledgement cannot replace the upload.
        with pytest.raises(OSError) as conflict:
            job.request("put/output.bin", b"replacement")
        assert not isinstance(conflict.value, PermissionError)
        monkeypatch.setattr(files, "MAX_TASK_FILES", 1)
        with pytest.raises(OSError) as quota:
            job.request("put/extra", b"x")
        assert not isinstance(quota.value, PermissionError)
        assert cli.invoke(core, token, "files", "1")[:2] == (0, f"output.bin {MIB}\n")
        assert cli.invoke(core, token, "fetch", "1", "output.bin", str(target))[0] == 0
        assert target.read_bytes() == data
        other = job.model_copy(update={"number": 2})
        with pytest.raises(PermissionError):
            other.request("files/input.bin", b"")
        assert cli.invoke(core, token, "cancel", "1")[0] == 0
        for action in ("files", "files/input.bin", "put/late"):
            with pytest.raises(PermissionError):
                job.request(action, b"")
