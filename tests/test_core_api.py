from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from support import proposal
from test_repositories import BRANCH, POLICY, REPO, Fixture
from test_runner import Fake

from outpost.adapters.git import git
from outpost.app import Core
from outpost.features.gateway import Route
from outpost.kernel.tasks import State


@pytest.mark.usefixtures("validation_cli")
# API-1 API-2 API-3
def test_scoped_exchange(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    source = tmp_path / "repo"
    source.mkdir()
    base, tip, bundle = proposal(source)
    git(source, "branch", BRANCH, base)
    remote = Fixture(base)
    remote.bundle = git(
        source, "bundle", "create", "--version=2", "-", f"refs/heads/{BRANCH}"
    )
    backend = Fake()
    key = "synthetic-owner-secret-0123456789"
    route = Route(True, 10, 1, 1, len, lambda _: {"text": "reply", "cost_cents": 1})
    core = Core(
        tmp_path / "queue",
        SecretStr(key),
        POLICY,
        remote.app(),
        backend,
        {"local": route},
    )
    core.runner.engine.set_daily_budget(100)
    owner = TestClient(core.owner)
    worker = TestClient(core.worker)
    task = dict(
        repository=REPO, prompt="secret-prompt", budget_cents=10, time_limit_seconds=120
    )
    assert owner.post("/tasks", json=task).status_code == 401
    owner.headers["Authorization"] = "Bearer " + key
    assert worker.post("/tasks", headers=owner.headers, json=task).status_code == 404
    assert owner.post("/tasks", json=dict(task, base=base)).status_code == 422
    assert (
        owner.post("/tasks", json=dict(task, repository="other/repo")).status_code
        == 403
    )
    assert owner.post("/tasks", json=task).json() == {"number": 1}
    core.runner.tick()
    job, secret = backend.launches[0]
    token = secret.get_secret_value()
    path = f"/tasks/1/{job.session_id}/"
    worker.headers["Authorization"] = "Bearer wrong"
    assert worker.post(path + "ready").status_code == 401
    worker.headers["Authorization"] = "Bearer " + token
    assert worker.post(path.replace("/1/", "/2/") + "ready").status_code == 401
    assert worker.post(path + "accept").status_code == 404
    engine = core.runner.engine
    assert engine.get(1).state == State.STARTING
    assert worker.get(path + "base").content.startswith(
        f"# v2 git bundle\n{base} refs/heads/base".encode()
    )
    for signal in ("ready", "heartbeat"):
        assert worker.post(path + signal).json() == {"state": "RUNNING"}
    assert worker.post(path + "model", content=b"x" * 65537).status_code == 413
    payload = dict(model="local", prompt="secret-prompt", max_output_tokens=5)
    assert (
        worker.post(path + "model", json=dict(payload, model="other")).status_code
        == 403
    )
    assert engine.spent(1) == 0
    assert worker.post(path + "model", json=payload).json() == {"text": "reply"}
    assert engine.spent(1) == 1
    assert worker.post(path + "result", content=b"bad").status_code == 422
    assert worker.post(path + "checkpoint", content=bundle).status_code == 200
    checkpoint = engine.checkpoint(1)
    assert checkpoint and checkpoint.tip == tip and engine.get(1).state == State.RUNNING
    assert worker.post(path + "result", content=bundle).json() == {"state": "SHIPPING"}
    work = engine.accepted_work(1)
    assert work and work.tip == tip and not backend.published
    assert worker.post(path + "model", json=payload).status_code == 401
    assert engine.spent(1) == 1
    for value in (key, token, "secret-prompt"):
        assert value not in caplog.text


# API-2
def test_private_failure(tmp_path: Path) -> None:
    remote = Fixture()
    key = "a" * 32
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path / "db")
    core = Core(alias, SecretStr(key), POLICY, remote.app(), Fake(), {})
    owner = TestClient(core.owner)
    task = dict(
        repository=REPO, prompt="secret", budget_cents=10, time_limit_seconds=120
    )
    owner.headers["Authorization"] = "Bearer " + "b" * 32
    assert owner.post("/tasks", json=task).status_code == 401
    assert remote.calls == []
    owner.headers["Authorization"] = "Bearer " + key
    assert owner.post("/tasks", content=b"x" * 65537).status_code == 413
    assert remote.calls == []
    assert owner.post("/tasks", json=task).status_code == 201
    saved = remote.evidence.copy()
    remote.evidence.clear()
    core.runner.engine.set_daily_budget(100)
    core.runner.tick()
    assert core.runner.engine.get(1).state == State.QUEUED
    remote.evidence.update(saved)
    calls = remote.calls.copy()
    core.runner.tick()
    reopened = Core(tmp_path / "db", SecretStr(key), POLICY, remote.app(), Fake(), {})
    reopened.runner.tick()
    assert owner.post("/tasks", json=task).status_code == 403
    assert remote.calls == calls


# API-1
def test_queue_listeners(tmp_path: Path) -> None:
    import json
    from concurrent.futures import Future, ThreadPoolExecutor
    from http.client import HTTPConnection
    from threading import Event
    from time import sleep

    from test_listeners import LOCAL, identity

    from outpost.listeners import pinned_request, serve

    backend = Fake()
    secret = "c" * 32
    core = Core(
        tmp_path / "db", SecretStr(secret), POLICY, Fixture().app(), backend, {}
    )
    core.runner.engine.set_daily_budget(100)
    cert, key, pin = identity(tmp_path)
    started = Future[tuple[int, int]]()
    stop = Event()
    with ThreadPoolExecutor() as pool:
        job = pool.submit(
            serve,
            core.owner,
            core.worker,
            core.runner,
            LOCAL,
            cert,
            key,
            stop,
            0,
            0,
            started,
        )
        try:
            op, wp = started.result(timeout=5)
            owner = HTTPConnection(LOCAL, op, timeout=5)
            task = dict(
                repository=REPO, prompt="test", budget_cents=10, time_limit_seconds=120
            )
            owner.request(
                "POST",
                "/tasks",
                json.dumps(task),
                {"Authorization": "Bearer " + secret},
            )
            assert owner.getresponse().status == 201
            owner.close()
            for _ in range(100):
                if backend.launches:
                    break
                sleep(0.05)
            assigned, token = backend.launches[0]
            path = f"/tasks/1/{assigned.session_id}/ready"
            assert (
                pinned_request(LOCAL, wp, pin, "POST", path, token.get_secret_value())[
                    0
                ]
                == 200
            )
            assert core.runner.engine.get(1).state == State.RUNNING
        finally:
            stop.set()
            job.result(timeout=10)


# API-3
def test_provider_failure(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    from outpost.features.gateway import ModelRequest
    from outpost.kernel.tasks import TaskRequest

    def fail(request: ModelRequest) -> object:
        raise RuntimeError(request.prompt)

    backend = Fake()
    route = Route(True, 10, 1, 1, len, fail)
    core = Core(
        tmp_path / "db",
        SecretStr("a" * 32),
        POLICY,
        Fixture().app(),
        backend,
        {"local": route},
    )
    engine = core.runner.engine
    engine.set_daily_budget(100)
    engine.submit(
        TaskRequest(
            repository=REPO, prompt="test", budget_cents=10, time_limit_seconds=120
        )
    )
    core.runner.tick()
    sid, token = backend.ready(engine)
    worker = TestClient(core.worker, raise_server_exceptions=False)
    worker.headers["Authorization"] = "Bearer " + token
    path = f"/tasks/1/{sid}/"
    assert (
        worker.post(path + "result", content=b"x" * ((16 << 20) + 1)).status_code == 413
    )
    payload = dict(model="local", prompt="private-prompt", max_output_tokens=5)
    reply = worker.post(path + "model", json=payload)
    assert reply.status_code == 503
    assert "private-prompt" not in reply.text + caplog.text
    engine.revoke_token(1, sid)
    assert worker.post(path + "checkpoint", content=b"bad").status_code == 401
    assert engine.checkpoint(1) is None


# API-3
@pytest.mark.parametrize("disconnect", [True, False])
def test_interrupted_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disconnect: bool
) -> None:
    import asyncio

    from starlette.types import Message, Scope

    from outpost.kernel.tasks import TaskRequest

    backend = Fake()
    core = Core(
        tmp_path / "db", SecretStr("a" * 32), POLICY, Fixture().app(), backend, {}
    )
    engine = core.runner.engine
    engine.set_daily_budget(100)
    engine.submit(
        TaskRequest(
            repository=REPO, prompt="test", budget_cents=10, time_limit_seconds=120
        )
    )
    core.runner.tick()
    sid, token = backend.ready(engine)
    monkeypatch.setattr("outpost.app.RECEIVE_SECONDS", 0.05)
    path = f"/tasks/1/{sid}/checkpoint"
    scope: Scope = dict(
        type="http",
        method="POST",
        path=path,
        query_string=b"",
        headers=[(b"authorization", f"Bearer {token}".encode())],
    )
    sent: list[Message] = []
    first = True

    async def receive() -> Message:
        nonlocal first
        if first:
            first = False
            return dict(type="http.request", body=b"partial", more_body=True)
        if not disconnect:
            await asyncio.sleep(0.3)
        return dict(type="http.disconnect")

    async def send(message: Message) -> None:
        sent.append(message)

    asyncio.run(core.worker(scope, receive, send))
    assert sent[0]["status"] == (400 if disconnect else 408)
    assert engine.get(1).state == State.RUNNING and engine.checkpoint(1) is None
