import time
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from support import Clock, accept, core_clock, example_bundle, proposal
from test_publication import Remote
from test_repositories import BRANCH, POLICY, REPO, Fixture
from test_runner import Fake

from outpost.adapters.git import git
from outpost.adapters.github import (
    Base,
    CheckNeeded,
    InstallationStop,
    RepositoryPaused,
)
from outpost.app import Core
from outpost.features.files import DEFAULT_LIMITS, FileLimits
from outpost.features.gateway import Route
from outpost.features.owner_check import Status
from outpost.kernel.tasks import State

STOP = InstallationStop("GATE-2: unexpected installation scope")


@pytest.mark.usefixtures("validation_cli")
# API-1 API-2 API-3
def test_scoped_exchange(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    # A computer that sleeps during this test would end the session as LOST.
    monkeypatch.setattr(core.runner.engine, "_clock", Clock(86400))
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
    remote.fault = STOP
    core.runner.engine.set_daily_budget(100)
    core.runner.tick()
    assert core.runner.engine.get(1).state == State.QUEUED
    remote.fault = None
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


# API-5
def test_owner_view(tmp_path: Path) -> None:
    core, _, owner = wired(tmp_path / "db", Remote())
    assert owner.post("/tasks", json=dict(TASK, prompt="secret")).status_code == 201
    core.runner.tick()
    view = dict(
        number=1, state="STARTING", repository=REPO, draft_url=None, reason=None
    )
    assert owner.get("/tasks/1").json() == view
    for path in ("/tasks/1", "/tasks/1/cancel"):
        method = "POST" if path.endswith("cancel") else "GET"
        for headers in ({"Authorization": "Bearer " + "b" * 32}, {"Authorization": ""}):
            assert owner.request(method, path, headers=headers).status_code == 401
        missing = path.replace("1", "9" * 30)
        assert owner.request(method, missing).status_code == 404
        assert TestClient(core.worker).request(method, path).status_code in (401, 404)
    assert core.runner.engine.get(1).state == State.STARTING
    for _ in range(2):
        cancelled = owner.post("/tasks/1/cancel")
        assert cancelled.json() == view | {"state": "CANCELLED"}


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


def wired(
    path: Path,
    remote: Remote,
    *,
    clock: Clock | None = None,
    file_limits: FileLimits = DEFAULT_LIMITS,
    before_task: Callable[[], None] = lambda: None,
) -> tuple[Core, Fake, TestClient]:
    backend = Fake()
    with core_clock(clock or Clock(10 * 86400)):
        core = Core(
            path,
            SecretStr("a" * 32),
            POLICY,
            remote.app(),
            backend,
            {},
            file_limits=file_limits,
            before_task=before_task,
        )
    core.runner.engine.set_daily_budget(100)
    owner = TestClient(core.owner)
    owner.headers["Authorization"] = "Bearer " + "a" * 32
    return core, backend, owner


TASK = dict(repository=REPO, prompt="test", budget_cents=10, time_limit_seconds=120)


def shipping(path: Path, remote: Remote) -> tuple[Core, TestClient]:
    core, backend, owner = wired(path, remote)
    assert owner.post("/tasks", json=TASK).status_code == 201
    core.runner.tick()
    accept(core.runner.engine, 1, *backend.ready(core.runner.engine))
    return core, owner


# API-4 PUB-4
@pytest.mark.usefixtures("validation_cli")
def test_admit_after_publication(tmp_path: Path) -> None:
    remote = Remote()
    core, owner = shipping(tmp_path / "db", remote)
    assert owner.post("/tasks", json=TASK).status_code == 201
    core.runner.tick()
    engine = core.runner.engine
    assert engine.get(1).state == State.SUCCEEDED
    assert engine.get(2).state == State.STARTING
    assert owner.post("/tasks", json=TASK).status_code == 201


# API-4
@pytest.mark.usefixtures("validation_cli")
def test_publisher_stop_blocks_core(tmp_path: Path) -> None:
    remote = Remote()
    core, owner = shipping(tmp_path / "db", remote)
    remote.fault = STOP
    core.runner.tick()
    assert core.runner.engine.get(1).state == State.FAILED
    remote.fault = None
    calls = remote.calls.copy()
    assert owner.post("/tasks", json=TASK).status_code == 403
    _, _, owner = wired(tmp_path / "db", remote)
    assert owner.post("/tasks", json=TASK).status_code == 403
    assert remote.calls == calls


# API-4
@pytest.mark.usefixtures("validation_cli")
def test_core_stop_blocks_publisher(tmp_path: Path) -> None:
    remote = Remote()
    core, owner = shipping(tmp_path / "db", remote)
    remote.fault = STOP
    assert owner.post("/tasks", json=TASK).status_code == 403
    remote.fault = None
    calls = remote.calls.copy()
    core.runner.tick()
    reopened, _, _ = wired(tmp_path / "db", remote)
    reopened.runner.tick()
    # Accepted work waits for the operator instead of failing.
    assert reopened.runner.engine.get(1).state == State.SHIPPING
    assert remote.calls == calls and not remote.writes
    (tmp_path / "db.installation-stop").unlink()
    restarted, _, _ = wired(tmp_path / "db", remote)
    restarted.runner.tick()
    assert restarted.runner.engine.get(1).state == State.SUCCEEDED


# API-4
def test_outage_is_not_a_stop(tmp_path: Path) -> None:
    remote = Remote()
    _, _, owner = wired(tmp_path / "db", remote)
    remote.fail_at = "inspect"
    assert owner.post("/tasks", json=TASK).status_code == 403
    assert not (tmp_path / "db.installation-stop").exists()
    remote.fail_at = ""
    assert owner.post("/tasks", json=TASK).status_code == 201


# API-4 TASK-15
def test_admission_outage_backs_off(tmp_path: Path, clock: Clock) -> None:
    remote = Remote()
    core, backend, owner = wired(tmp_path / "db", remote, clock=clock)
    assert owner.post("/tasks", json=TASK).status_code == 201
    remote.fail_at = "inspect"
    times: list[float] = []
    for _ in range(60):
        before = len(remote.calls)
        core.runner.tick()
        if len(remote.calls) > before:
            times.append(clock.now)
        clock.now += 1
    assert times == [0, 1, 3, 7, 15, 31]
    assert core.runner.engine.get(1).state == State.QUEUED
    remote.fail_at = ""
    clock.now += 300
    core.runner.tick()
    assert len(backend.launches) == 1


# API-4
@pytest.mark.usefixtures("validation_cli")
@pytest.mark.parametrize("temporary", [True, False])
def test_base_transfer_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, temporary: bool
) -> None:
    remote = Remote()
    core, _ = shipping(tmp_path / "db", remote)
    engine = core.runner.engine
    engine.submit(engine.get(1).request)
    engine.mark_cleaned(1)
    task = engine.claim(managed=True)
    assert task is not None and task.session_id is not None
    token = engine.issue_token(2, task.session_id).get_secret_value()
    worker = TestClient(core.worker)
    worker.headers["Authorization"] = "Bearer " + token
    path = f"/tasks/2/{task.session_id}/base"

    def fail(repository: str, base: Base) -> bytes:
        raise ConnectionResetError if temporary else STOP

    monkeypatch.setattr(remote, "fetch", fail)
    assert worker.get(path).status_code == 403
    assert (tmp_path / "db.installation-stop").exists() is not temporary
    core.runner.tick()
    # Only a real stop may hold back the other task's accepted work.
    expected = State.SUCCEEDED if temporary else State.SHIPPING
    assert engine.get(1).state == expected


# PUB-4
@pytest.mark.usefixtures("validation_cli")
def test_base_after_publication(tmp_path: Path) -> None:
    remote = Remote()
    base, _, data = example_bundle()
    packed = tmp_path / "source.bundle"
    packed.write_bytes(data)
    git(tmp_path, "clone", "--template=", "-b", "result", str(packed), "source")
    source = tmp_path / "source"
    git(source, "branch", BRANCH, base)
    remote.bundle = git(
        source, "bundle", "create", "--version=2", "-", f"refs/heads/{BRANCH}"
    )
    core, backend, owner = wired(tmp_path / "db", remote)
    for _ in range(2):
        assert owner.post("/tasks", json=TASK).status_code == 201
    engine = core.runner.engine
    core.runner.tick()
    accept(engine, 1, *backend.ready(engine))
    core.runner.tick()
    assert engine.get(1).state == State.SUCCEEDED
    job, secret = backend.launches[1]
    worker = TestClient(core.worker)
    worker.headers["Authorization"] = "Bearer " + secret.get_secret_value()
    reply = worker.get(f"/tasks/{job.number}/{job.session_id}/base")
    assert reply.status_code == 200 and base.encode() in reply.content
    assert not (tmp_path / "db.installation-stop").exists()


# API-7
def test_repository_status(tmp_path: Path) -> None:
    """The owner sees a pause, its end and the time until the next one."""
    remote = Remote()
    now = Status(until=1_800_000_000.0, problem=None)
    core = Core(
        tmp_path / "db",
        SecretStr("s" * 32),
        POLICY,
        remote.app(),
        Fake(),
        {},
        owner_check=lambda: now,
    )
    owner = TestClient(core.owner)
    path = "/repositories/status"
    assert owner.get(path).status_code == 401
    assert TestClient(core.worker).get(path).status_code == 404
    owner.headers["Authorization"] = "Bearer " + "s" * 32
    good = dict(
        repository=REPO,
        stopped=False,
        paused=None,
        checked_until="2027-01-15 08:00 UTC",
    )
    assert owner.get(path).json() == good

    now = Status(None, "The check is over 24 hours old")
    old = {"paused": now.problem, "checked_until": None}
    assert owner.get(path).json() == good | old
    now = Status(until=1_800_000_000.0, problem=None)

    remote.paused = "Rule A1: a ruleset is missing"
    refused = owner.post("/tasks", json=TASK)
    assert (refused.status_code, refused.json()) == (
        409,
        {"detail": f"Repository paused. {remote.paused}"},
    )
    assert owner.get(path).json() == good | {"paused": remote.paused}
    # A model call proves less, so it does not end the pause.
    remote.paused, reason = "", remote.paused
    with core.publisher.installation.access(whole=False) as app:
        app.public(REPO)
    assert owner.get(path).json() == good | {"paused": reason}
    core.runner.engine.set_daily_budget(100)
    assert owner.post("/tasks", json=TASK).status_code == 201
    assert owner.get(path).json() == good

    remote.fault = STOP
    assert owner.post("/tasks", json=TASK).status_code == 403
    assert owner.get(path).json() == good | {"stopped": True}


# API-7
def test_a_fresh_check_ends_the_shown_pause(tmp_path: Path) -> None:
    """Nobody should be told to run the check that just passed."""
    remote, now = Remote(), Status(None, "The check is over 24 hours old")
    core = Core(
        tmp_path / "db",
        SecretStr("s" * 32),
        POLICY,
        remote.app(),
        Fake(),
        {},
        owner_check=lambda: now,
    )
    owner = TestClient(core.owner, headers={"Authorization": "Bearer " + "s" * 32})

    def shown() -> object:
        return owner.get("/repositories/status").json()["paused"]

    remote.fault = CheckNeeded(now.problem or "")
    assert owner.post("/tasks", json=TASK).status_code == 409
    assert shown() == now.problem
    now = Status(time.time() + 86400, None, time.time() - 60)
    assert shown() is None

    remote.fault = RepositoryPaused("Rule A1: a ruleset is missing")
    assert owner.post("/tasks", json=TASK).status_code == 409
    assert shown() == "Rule A1: a ruleset is missing"
    now = Status(time.time() + 86400, None, time.time() + 1)
    assert shown() is None
