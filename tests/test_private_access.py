"""Private owner exposure and jump-host session access, with fakes only."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from http.client import HTTPConnection
from pathlib import Path
from threading import Event, Lock
from typing import cast

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from support import core as support_core
from support import proposal
from test_listeners import identity
from test_repositories import BRANCH, POLICY, REPO, Fixture
from test_runner import Fake

from outpost.adapters.git import git
from outpost.app import Core
from outpost.db.lock import CoreRunning, core_lock
from outpost.features.access import (
    MAX_ACTIVE_FORWARDS,
    SERVE_HEADERS_INFO,
    AccessCleanupError,
    AccessDenied,
    AccessKind,
    AccessRequest,
    JumpHost,
    JumpTarget,
    OwnerBoundary,
    PrivateAccess,
    ServeSpec,
    TailscaleServe,
)
from outpost.features.runner import Runner
from outpost.kernel.tasks import Signal, State, TaskRequest
from outpost.service import run_core
from outpost.surfaces.cli.client import Client, ServiceError

OWNER = "owner@example.com"
OWNER_SECRET = "synthetic-owner-secret-0123456789"
PEER = "127.0.0.1"
SESSION = "a" * 32
TAILSCALE = {
    "Tailscale-Headers-Info": SERVE_HEADERS_INFO,
    "Tailscale-User-Login": OWNER,
}
TASK = dict(
    repository=REPO,
    prompt="private access test",
    budget_cents=10,
    time_limit_seconds=120,
)


class ServeFake:
    def __init__(self) -> None:
        self.enabled: list[ServeSpec] = []
        self.disable_attempts = 0
        self.disabled = 0
        self.fail_disable = False
        self.fail_enable = False

    def enable(self, spec: ServeSpec) -> None:
        self.enabled.append(spec)
        if self.fail_enable:
            raise OSError("serve enable failed")

    def disable(self) -> None:
        self.disable_attempts += 1
        if self.fail_disable:
            raise OSError("serve disable failed")
        self.disabled += 1


class JumpFake:
    def __init__(self) -> None:
        self.opened: list[JumpTarget] = []
        self.close_attempts: list[str] = []
        self.closed: list[str] = []
        self.fail = False
        self.fail_close = False
        self.reuse = False
        self.bad_id: str | None = None
        self.reclaimed = 0
        self.before_return: Callable[[], object] | None = None

    def open(self, target: JumpTarget) -> str:
        if self.fail:
            raise OSError("jump host unavailable")
        self.opened.append(target)
        if self.before_return is not None:
            self.before_return()
        if self.bad_id is not None:
            return self.bad_id
        if self.reuse:
            return "forward-reused"
        return f"forward-{len(self.opened)}"

    def close(self, connection: str) -> None:
        self.close_attempts.append(connection)
        if self.fail_close:
            raise OSError("jump close failed")
        self.closed.append(connection)

    def reclaim(self) -> None:
        self.reclaimed += 1


def private_access(
    engine: object | None = None,
    *,
    address: str = "10.42.1.5",
    transport: JumpFake | None = None,
) -> tuple[PrivateAccess, JumpFake]:
    jump_transport = transport or JumpFake()
    access = PrivateAccess(
        OWNER,
        JumpHost(lambda _: address, jump_transport),
        engine=engine,  # type: ignore[arg-type]
    )
    return access, jump_transport


def live_core(
    tmp_path: Path, *, address: str = "10.42.1.5"
) -> tuple[Core, TestClient, Fake, JumpFake, PrivateAccess, str, bytes]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    source = tmp_path / "repo"
    source.mkdir()
    base, _, bundle = proposal(source)
    git(source, "branch", BRANCH, base)
    remote = Fixture(base)
    remote.bundle = git(
        source, "bundle", "create", "--version=2", "-", f"refs/heads/{BRANCH}"
    )
    backend = Fake()
    access, jump_transport = private_access(address=address)
    core = Core(
        tmp_path / "queue",
        SecretStr(OWNER_SECRET),
        POLICY,
        remote.app(),
        backend,
        {},
        access=access,
    )
    core.runner.engine.set_daily_budget(100)
    owner = TestClient(core.owner, client=(PEER, 50000))
    owner.headers.update(TAILSCALE)
    owner.headers["Authorization"] = "Bearer " + OWNER_SECRET
    assert owner.post("/tasks", json=TASK).status_code == 201
    core.runner.tick()
    job, secret = backend.launches[0]
    engine = core.runner.engine
    engine.worker_contact(1, job.session_id, secret.get_secret_value(), Signal.READY)
    assert engine.get(1).state == State.RUNNING
    return core, owner, backend, jump_transport, access, job.session_id, bundle


# ACCESS-1
def test_tailscale_serve_exposes_loopback_owner_only() -> None:
    serve = TailscaleServe(OWNER)
    spec = serve.spec(18500)
    assert spec.target_host == "127.0.0.1"
    assert spec.owner_port == 18500
    assert spec.funnel is False
    assert spec.arguments == (
        "tailscale",
        "serve",
        "--bg",
        "--https=443",
        "http://127.0.0.1:18500",
    )
    assert "--funnel" not in spec.arguments
    transport = ServeFake()
    assert serve.enable(18500, transport) == spec
    serve.disable(transport)
    assert transport.enabled == [spec] and transport.disabled == 1


# ACCESS-1
@pytest.mark.parametrize(
    "options",
    [
        {"funnel": True},
        {"target_host": "0.0.0.0"},
        {"target_host": "10.42.0.2"},
        {"target_host": "example.com"},
        {"owner_port": 0},
        {"owner_port": 65536},
        {"owner_port": True},
        {"https_port": 0},
    ],
)
def test_tailscale_serve_refuses_public_or_invalid_route(
    options: dict[str, object],
) -> None:
    with pytest.raises(AccessDenied):
        replace(ServeSpec(owner_port=18500), **options)


# ACCESS-1
def test_tailscale_serve_refuses_invalid_owner_and_listener() -> None:
    for login in ("", "owner example.com", "owner\n@example.com", "owner@example.com "):
        with pytest.raises(AccessDenied):
            TailscaleServe(login)
    for port in (0, 65536, True, "18500"):
        with pytest.raises(AccessDenied):
            TailscaleServe(OWNER).spec(port)  # type: ignore[arg-type]


# ACCESS-2
def test_owner_boundary_accepts_only_configured_owner() -> None:
    boundary = OwnerBoundary(OWNER)
    assert boundary.verify(TAILSCALE, peer=PEER, surface="owner") == OWNER
    assert boundary.verify(TAILSCALE, peer="::1", surface="owner") == OWNER
    headers = {
        "tailscale-user-login": OWNER,
        "tailscale-headers-info": SERVE_HEADERS_INFO,
    }
    assert boundary.verify(headers, peer=PEER, surface="owner") == OWNER


# ACCESS-2
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Tailscale-User-Login": OWNER},
        {"Tailscale-Headers-Info": SERVE_HEADERS_INFO},
        {
            "Tailscale-User-Login": "someone@example.com",
            "Tailscale-Headers-Info": SERVE_HEADERS_INFO,
        },
        {
            "Tailscale-User-Login": [OWNER, "someone@example.com"],
            "Tailscale-Headers-Info": SERVE_HEADERS_INFO,
        },
        {
            "Tailscale-User-Login": f"{OWNER}, someone@example.com",
            "Tailscale-Headers-Info": SERVE_HEADERS_INFO,
        },
        {
            "Tailscale-User-Login": OWNER,
            "Tailscale-Headers-Info": "https://example.com/headers",
        },
        {
            "Tailscale-User-Login": OWNER,
            "Tailscale-Headers-Info": "https://tailscale.com/s/serve-h\u00e9aders",
        },
        {
            "Tailscale-User-Login": OWNER,
            "Tailscale-Headers-Info": [SERVE_HEADERS_INFO, SERVE_HEADERS_INFO],
        },
    ],
)
def test_owner_boundary_rejects_missing_or_wrong_identity(
    headers: dict[str, object],
) -> None:
    with pytest.raises(AccessDenied):
        OwnerBoundary(OWNER).verify(headers, peer=PEER, surface="owner")


# ACCESS-3
@pytest.mark.parametrize(
    "headers",
    [
        dict(TAILSCALE, **{"Tailscale-Funnel-Request": "?1"}),
        dict(TAILSCALE, **{"X-Forwarded-User": OWNER}),
        dict(TAILSCALE, **{"X-Remote-User": OWNER}),
        dict(TAILSCALE, **{"X-Forwarded-Email": OWNER}),
        dict(TAILSCALE, **{"Tailscale_User_Login": "someone@example.com"}),
        {
            "Tailscale-Headers-Info": SERVE_HEADERS_INFO,
            "tailscale_user_login": OWNER,
        },
    ],
)
def test_owner_boundary_rejects_untrusted_identity_headers(
    headers: dict[str, object],
) -> None:
    with pytest.raises(AccessDenied):
        OwnerBoundary(OWNER).verify(headers, peer=PEER, surface="owner")


# ACCESS-3
@pytest.mark.parametrize("peer", ["10.42.0.2", "203.0.113.5", "testclient", ""])
def test_owner_boundary_rejects_non_loopback_peer_and_worker_surface(peer: str) -> None:
    boundary = OwnerBoundary(OWNER)
    with pytest.raises(AccessDenied):
        boundary.verify(TAILSCALE, peer=peer, surface="owner")
    with pytest.raises(AccessDenied):
        boundary.verify(TAILSCALE, peer=PEER, surface="worker")


# ACCESS-4 ACCESS-5
@pytest.mark.usefixtures("validation_cli")
def test_owner_accesses_live_session_through_jump_host(tmp_path: Path) -> None:
    core, owner, _, transport, _, session, _ = live_core(tmp_path)
    path = f"/tasks/1/sessions/{session}/access"
    grants: list[dict[str, object]] = []
    for body in ({"kind": "agent"}, {"kind": "shell"}, {"kind": "port", "port": 4096}):
        reply = owner.post(path, json=body)
        assert reply.status_code == 201
        grant = cast(dict[str, object], reply.json())
        assert grant["kind"] == body["kind"]
        assert grant["port"] == body.get("port")
        grants.append(grant)
    assert [target.kind for target in transport.opened] == [
        AccessKind.AGENT,
        AccessKind.SHELL,
        AccessKind.PORT,
    ]
    assert [target.port for target in transport.opened] == [None, None, 4096]
    assert all(target.address == "10.42.1.5" for target in transport.opened)
    assert all(
        target.number == 1 and target.session == session for target in transport.opened
    )
    assert OWNER_SECRET not in repr(transport.opened)
    assert "owner" not in repr(transport.opened).lower()
    assert transport.reclaimed == 1
    for grant in grants:
        check = owner.get(f"{path}/{grant['connection']}")
        assert check.status_code == 200 and check.json() == {"connected": True}
    assert core.runner.engine.get(1).state == State.RUNNING


# ACCESS-4
@pytest.mark.usefixtures("validation_cli")
def test_owner_access_rejects_wrong_or_inactive_session(tmp_path: Path) -> None:
    core, owner, _, transport, _, session, _ = live_core(tmp_path)
    path = f"/tasks/1/sessions/{session}/access"
    for number, other in ((1, "b" * 32), (2, session), (1, "bad")):
        reply = owner.post(
            f"/tasks/{number}/sessions/{other}/access", json={"kind": "shell"}
        )
        assert reply.status_code == 403
    assert transport.opened == []
    core.runner.engine.cancel(1)
    assert owner.post(path, json={"kind": "shell"}).status_code == 403
    assert transport.opened == []
    assert owner.post(path, json={"kind": "port"}).status_code == 422
    assert owner.post(path, json={"kind": "port", "port": 0}).status_code == 422
    assert owner.post(path, json={"kind": "port", "port": 65536}).status_code == 422
    assert owner.post(path, json={"kind": "shell", "port": 4096}).status_code == 422
    assert owner.post(path, json={"kind": "shell", "extra": 1}).status_code == 422


# ACCESS-4
@pytest.mark.usefixtures("validation_cli")
def test_jump_access_refuses_public_target_and_cleans_up_transport_error(
    tmp_path: Path,
) -> None:
    _, owner, _, transport, _, session, _ = live_core(tmp_path, address="203.0.113.9")
    path = f"/tasks/1/sessions/{session}/access"
    assert owner.post(path, json={"kind": "agent"}).status_code == 403
    assert transport.opened == []

    _, owner, _, transport, access, session, _ = live_core(tmp_path / "second")
    transport.fail = True
    path = f"/tasks/1/sessions/{session}/access"
    assert owner.post(path, json={"kind": "agent"}).status_code == 503
    transport.fail = False
    assert transport.opened == []
    assert access.active_connections() == ()


# ACCESS-5
@pytest.mark.usefixtures("validation_cli")
def test_http_boundary_rejects_identity_and_public_route_problems(
    tmp_path: Path,
) -> None:
    core, owner, _, transport, _, session, _ = live_core(tmp_path)
    path = f"/tasks/1/sessions/{session}/access"
    cases: list[tuple[Mapping[str, str], tuple[str, int]]] = [
        ({}, (PEER, 50000)),
        ({"Tailscale-User-Login": OWNER}, (PEER, 50000)),
        (
            {
                "Tailscale-User-Login": "someone@example.com",
                "Tailscale-Headers-Info": SERVE_HEADERS_INFO,
            },
            (PEER, 50000),
        ),
        (TAILSCALE | {"Tailscale-Funnel-Request": "?1"}, (PEER, 50000)),
        (TAILSCALE | {"X-Forwarded-User": OWNER}, (PEER, 50000)),
        (TAILSCALE, ("10.42.0.2", 50000)),
        (TAILSCALE, ("testclient", 50000)),
    ]
    for override, client in cases:
        bad = TestClient(core.owner, client=client)
        headers = {"Authorization": "Bearer " + OWNER_SECRET}
        headers.update(override)
        assert (
            bad.post(path, json={"kind": "shell"}, headers=headers).status_code == 403
        )
    assert transport.opened == []
    assert owner.get("/tasks/1").status_code == 200


# ACCESS-5
@pytest.mark.usefixtures("validation_cli")
def test_cancel_closes_all_active_forwards_and_denies_reconnections(
    tmp_path: Path,
) -> None:
    _, owner, _, transport, access, session, _ = live_core(tmp_path)
    path = f"/tasks/1/sessions/{session}/access"
    connections: list[str] = []
    for body in ({"kind": "agent"}, {"kind": "shell"}, {"kind": "port", "port": 4096}):
        reply = owner.post(path, json=body)
        connections.append(cast(str, reply.json()["connection"]))
    assert access.active_connections() == tuple(connections)
    assert owner.post("/tasks/1/cancel").status_code == 200
    assert sorted(transport.closed) == sorted(connections)
    assert access.active_connections() == ()
    for connection in connections:
        assert owner.get(f"{path}/{connection}").status_code == 403
    assert owner.post(path, json={"kind": "agent"}).status_code == 403
    assert transport.opened != [] and len(transport.opened) == 3


# ACCESS-5
@pytest.mark.usefixtures("validation_cli")
def test_session_closure_on_worker_result_or_cancel_closes_forwards(
    tmp_path: Path,
) -> None:
    core, owner, backend, transport, access, session, bundle = live_core(
        tmp_path / "result"
    )
    path = f"/tasks/1/sessions/{session}/access"
    connection = cast(
        str, owner.post(path, json={"kind": "agent"}).json()["connection"]
    )
    worker = TestClient(core.worker)
    worker.headers["Authorization"] = (
        "Bearer " + backend.launches[0][1].get_secret_value()
    )
    result = worker.post(f"/tasks/1/{session}/result", content=bundle)
    assert result.status_code == 200
    assert result.json() == {"state": "SHIPPING"}
    assert transport.closed == [connection]
    assert access.active_connections() == ()
    assert owner.get(f"{path}/{connection}").status_code == 403

    core2, owner2, _, transport2, access2, session2, _ = live_core(tmp_path / "cancel")
    path2 = f"/tasks/1/sessions/{session2}/access"
    connection2 = cast(
        str, owner2.post(path2, json={"kind": "shell"}).json()["connection"]
    )
    core2.runner.engine.cancel(1)
    core2.runner.tick()
    assert transport2.closed == [connection2]
    assert access2.active_connections() == ()


# ACCESS-5 ACCESS-6
@pytest.mark.usefixtures("validation_cli")
def test_owner_can_disconnect_one_forward_and_worker_privileges_stay_separate(
    tmp_path: Path,
) -> None:
    core, owner, backend, transport, _, session, _ = live_core(tmp_path)
    path = f"/tasks/1/sessions/{session}/access"
    first = cast(str, owner.post(path, json={"kind": "agent"}).json()["connection"])
    second = cast(str, owner.post(path, json={"kind": "shell"}).json()["connection"])
    assert owner.delete(f"{path}/{first}").status_code == 204
    assert owner.delete(f"{path}/{first}").status_code == 204
    assert transport.closed == [first]
    assert owner.get(f"{path}/{first}").status_code == 403
    assert owner.get(f"{path}/{second}").status_code == 200

    worker = TestClient(core.worker)
    worker_headers = {
        "Authorization": "Bearer " + backend.launches[0][1].get_secret_value()
    }
    heartbeat = f"/tasks/1/{session}/heartbeat"
    assert worker.post(path, json={"kind": "agent"}).status_code == 404
    assert (
        worker.post(
            heartbeat, headers=TAILSCALE | {"Authorization": "Bearer " + OWNER_SECRET}
        ).status_code
        == 403
    )
    assert worker.post(heartbeat, headers=TAILSCALE | worker_headers).status_code == 403
    assert worker.post(heartbeat, headers=worker_headers).json() == {"state": "RUNNING"}
    assert (
        owner.post(
            path,
            json={"kind": "shell"},
            headers={"Authorization": "Bearer " + worker_headers["Authorization"][7:]},
        ).status_code
        == 401
    )
    assert len(transport.opened) == 2


# ACCESS-4 ACCESS-6
@pytest.mark.usefixtures("validation_cli")
def test_owner_discovers_active_session_and_runner_reaps_starting_failure(
    tmp_path: Path,
) -> None:
    core, owner, _, transport, access, session, _ = live_core(tmp_path / "discover")
    assert owner.get("/tasks/1/access/session").json() == {"session": session}
    local = TestClient(core.owner, client=(PEER, 50000))
    local.headers["Authorization"] = "Bearer " + OWNER_SECRET
    assert local.get("/tasks/1/access/session").status_code == 403
    core.runner.engine.cancel(1)
    assert owner.get("/tasks/1/access/session").status_code == 409

    engine = support_core(tmp_path / "starting", 1)
    engine.submit(
        TaskRequest(
            repository=REPO,
            prompt="starting failure",
            budget_cents=10,
            time_limit_seconds=120,
        )
    )
    backend = Fake()
    access2, transport2 = private_access(engine)
    runner = Runner(engine, backend, after_sweep=access2.reap)
    runner.tick()
    job, _ = backend.launches[0]
    grant = access2.open(
        TAILSCALE,
        peer=PEER,
        number=1,
        session=job.session_id,
        request=AccessRequest(kind=AccessKind.AGENT),
    )
    assert len(access2.active_connections()) == 1
    backend.gone.add(job.session_id)
    runner.tick()
    assert engine.get(1).state == State.FAILED
    assert access2.active_connections() == ()
    assert transport2.closed == [grant.connection]
    assert transport.closed == [] and access.active_connections() == ()
    assert len(transport.opened) == 0


# ACCESS-4
def test_access_request_validates_kind_and_scoped_port() -> None:
    assert AccessRequest.model_validate({"kind": "agent"}).port is None
    assert AccessRequest.model_validate({"kind": "port", "port": 4096}).port == 4096
    for value in (
        {"kind": "port"},
        {"kind": "port", "port": 0},
        {"kind": "port", "port": 65536},
        {"kind": "port", "port": True},
        {"kind": "shell", "port": 4096},
        {"kind": "other"},
        {"kind": "shell", "extra": "value"},
    ):
        with pytest.raises(ValidationError):
            AccessRequest.model_validate(value)


# ACCESS-4 ACCESS-5
@pytest.mark.usefixtures("validation_cli")
def test_pending_closures_count_toward_forward_limit(tmp_path: Path) -> None:
    _, owner, _, transport, access, session, _ = live_core(tmp_path)
    path = f"/tasks/1/sessions/{session}/access"
    transport.fail_close = True
    for _ in range(MAX_ACTIVE_FORWARDS):
        connection = cast(
            str, owner.post(path, json={"kind": "agent"}).json()["connection"]
        )
        assert owner.delete(f"{path}/{connection}").status_code == 204
    assert len(access.pending_closures()) == MAX_ACTIVE_FORWARDS
    assert access.active_connections() == ()
    assert owner.post(path, json={"kind": "shell"}).status_code == 403
    assert len(transport.opened) == MAX_ACTIVE_FORWARDS


# ACCESS-4
@pytest.mark.usefixtures("validation_cli")
def test_loopback_target_and_forward_limit_are_refused(tmp_path: Path) -> None:
    _, owner, _, transport, _, session, _ = live_core(
        tmp_path / "loopback", address="127.0.0.1"
    )
    path = f"/tasks/1/sessions/{session}/access"
    assert owner.post(path, json={"kind": "agent"}).status_code == 403
    assert transport.opened == []

    _, owner, _, transport, access, session, _ = live_core(tmp_path / "limit")
    path = f"/tasks/1/sessions/{session}/access"
    for index in range(MAX_ACTIVE_FORWARDS):
        reply = owner.post(path, json={"kind": "agent"})
        assert reply.status_code == 201, index
    assert len(access.active_connections()) == MAX_ACTIVE_FORWARDS
    assert owner.post(path, json={"kind": "agent"}).status_code == 403
    assert len(access.active_connections()) == MAX_ACTIVE_FORWARDS
    assert len(transport.opened) == MAX_ACTIVE_FORWARDS


# ACCESS-5
@pytest.mark.usefixtures("validation_cli")
def test_open_closes_grant_if_session_closes_during_jump_connect(
    tmp_path: Path,
) -> None:
    core, owner, _, transport, access, session, _ = live_core(tmp_path)
    path = f"/tasks/1/sessions/{session}/access"
    transport.before_return = lambda: core.runner.engine.cancel(1)
    assert owner.post(path, json={"kind": "agent"}).status_code == 403
    assert access.active_connections() == ()
    assert transport.closed == ["forward-1"]
    assert transport.close_attempts == ["forward-1"]


# ACCESS-5
@pytest.mark.usefixtures("validation_cli")
def test_duplicate_jump_connection_fails_closed(tmp_path: Path) -> None:
    _, owner, _, transport, access, session, _ = live_core(tmp_path)
    path = f"/tasks/1/sessions/{session}/access"
    transport.reuse = True
    first = cast(str, owner.post(path, json={"kind": "agent"}).json()["connection"])
    assert first == "forward-reused"
    assert owner.get(f"{path}/{first}").status_code == 200
    assert owner.post(path, json={"kind": "shell"}).status_code == 403
    assert access.active_connections() == ()
    assert transport.closed == ["forward-reused"]
    assert owner.get(f"{path}/{first}").status_code == 403


# ACCESS-5
@pytest.mark.usefixtures("validation_cli")
def test_cleanup_failure_is_retried_and_close_disables_serve(tmp_path: Path) -> None:
    _, owner, _, transport, access, session, _ = live_core(tmp_path)
    path = f"/tasks/1/sessions/{session}/access"
    connection = cast(
        str, owner.post(path, json={"kind": "agent"}).json()["connection"]
    )
    transport.fail_close = True
    assert owner.post("/tasks/1/cancel").status_code == 200
    assert access.active_connections() == ()
    assert access.pending_closures() == (connection,)
    assert transport.closed == []
    assert transport.close_attempts == [connection]
    assert owner.get(f"{path}/{connection}").status_code == 403
    transport.fail_close = False
    access.reap()
    assert transport.closed == [connection]
    assert access.pending_closures() == ()

    _, owner2, _, transport2, access2, session2, _ = live_core(tmp_path / "close")
    path2 = f"/tasks/1/sessions/{session2}/access"
    live = cast(str, owner2.post(path2, json={"kind": "shell"}).json()["connection"])
    serve_transport = ServeFake()
    assert access2.enable_serve(18500, serve_transport).owner_port == 18500
    assert serve_transport.enabled[0].arguments[-1] == "http://127.0.0.1:18500"
    access2.close()
    access2.close()
    assert transport2.closed == [live]
    assert access2.active_connections() == ()
    assert serve_transport.disabled == 1


# ACCESS-4
def test_forward_limit_reserves_slots_during_connect(tmp_path: Path) -> None:
    engine = support_core(tmp_path / "queue", 1)
    engine.submit(
        TaskRequest(
            repository=REPO,
            prompt="limited access",
            budget_cents=10,
            time_limit_seconds=120,
        )
    )
    claimed = engine.claim(managed=True)
    assert claimed is not None and claimed.session_id is not None
    session = claimed.session_id
    gate = Event()
    full = Event()
    opened: list[str] = []
    guard = Lock()

    class BlockingJump:
        def open(self, target: JumpTarget) -> str:
            with guard:
                opened.append(target.session)
                index = len(opened)
                if index == MAX_ACTIVE_FORWARDS:
                    full.set()
            assert gate.wait(5)
            return f"blocked-{index}"

        def close(self, connection: str) -> None:
            return None

        def reclaim(self) -> None:
            return None

    access = PrivateAccess(
        OWNER,
        JumpHost(lambda _: "10.42.1.5", BlockingJump()),
        engine=engine,
    )
    request = AccessRequest(kind=AccessKind.AGENT)
    with ThreadPoolExecutor(max_workers=MAX_ACTIVE_FORWARDS) as pool:
        futures = [
            pool.submit(
                access.open,
                TAILSCALE,
                peer=PEER,
                number=1,
                session=session,
                request=request,
            )
            for _ in range(MAX_ACTIVE_FORWARDS)
        ]
        try:
            assert full.wait(5)
            with pytest.raises(AccessDenied):
                access.open(
                    TAILSCALE,
                    peer=PEER,
                    number=1,
                    session=session,
                    request=request,
                )
            assert len(opened) == MAX_ACTIVE_FORWARDS
        finally:
            gate.set()
        for future in futures:
            assert future.result(timeout=5).kind is AccessKind.AGENT
    assert len(access.active_connections()) == MAX_ACTIVE_FORWARDS
    access.close()
    assert access.active_connections() == ()


# ACCESS-5
@pytest.mark.usefixtures("validation_cli")
def test_open_racing_close_and_invalid_connection_are_cleaned_up(
    tmp_path: Path,
) -> None:
    _, owner, _, transport, access, session, _ = live_core(tmp_path / "close-race")
    path = f"/tasks/1/sessions/{session}/access"
    entered, release = Event(), Event()

    def hold() -> None:
        entered.set()
        assert release.wait(5)

    transport.before_return = hold
    with ThreadPoolExecutor(max_workers=2) as pool:
        request = pool.submit(owner.post, path, json={"kind": "agent"})
        assert entered.wait(5)
        closing = pool.submit(access.close)
        release.set()
        assert request.result(timeout=5).status_code == 403
        closing.result(timeout=5)
    assert access.active_connections() == ()
    assert transport.closed == ["forward-1"]
    assert access.pending_closures() == ()
    with pytest.raises(AccessDenied):
        access.enable_serve(18500, ServeFake())

    _, owner2, _, transport2, access2, session2, _ = live_core(tmp_path / "bad-id")
    path2 = f"/tasks/1/sessions/{session2}/access"
    for bad in ("", ".", "..", "x" * 257, "bad/id", "abc?x=1"):
        transport2.bad_id = bad
        assert owner2.post(path2, json={"kind": "shell"}).status_code == 403
        assert transport2.closed[-1] == bad
    assert access2.active_connections() == ()
    assert access2.pending_closures() == ()


# ACCESS-1 ACCESS-5
@pytest.mark.usefixtures("validation_cli")
def test_close_retries_pending_cleanup_and_serve_disable(tmp_path: Path) -> None:
    _, owner, _, transport, access, session, _ = live_core(tmp_path)
    path = f"/tasks/1/sessions/{session}/access"
    connection = cast(
        str, owner.post(path, json={"kind": "agent"}).json()["connection"]
    )
    serve_transport = ServeFake()
    assert access.enable_serve(18500, serve_transport).owner_port == 18500
    transport.fail_close = True
    serve_transport.fail_disable = True
    with pytest.raises(AccessCleanupError):
        access.close()
    assert access.active_connections() == ()
    assert access.pending_closures() == (connection,)
    assert serve_transport.disabled == 0
    assert serve_transport.disable_attempts >= 1
    assert owner.post(path, json={"kind": "agent"}).status_code == 403
    with pytest.raises(AccessDenied):
        access.enable_serve(18501, ServeFake())
    transport.fail_close = False
    serve_transport.fail_disable = False
    access.close()
    assert transport.closed == [connection]
    assert access.pending_closures() == ()
    assert serve_transport.disabled == 1

    _, _owner3, _, _, access3, _, _ = live_core(tmp_path / "enable-failure")
    partial = ServeFake()
    partial.fail_enable = True
    with pytest.raises(OSError):
        access3.enable_serve(18500, partial)
    assert partial.disabled == 1
    partial.fail_enable = False
    assert access3.enable_serve(18500, partial).owner_port == 18500
    access3.close()
    assert partial.disabled == 2

    _, _owner4, _, _, access4, _, _ = live_core(tmp_path / "invalid-port")
    retry = ServeFake()
    with pytest.raises(AccessDenied):
        access4.enable_serve(0, retry)
    assert retry.enabled == [] and retry.disabled == 0
    assert access4.enable_serve(18500, retry).owner_port == 18500
    access4.close()
    assert retry.disabled == 1


# ACCESS-5
@pytest.mark.usefixtures("validation_cli")
def test_close_wait_for_inflight_open_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, owner, _, transport, access, session, _ = live_core(tmp_path)
    path = f"/tasks/1/sessions/{session}/access"
    active = cast(str, owner.post(path, json={"kind": "shell"}).json()["connection"])
    entered, release = Event(), Event()

    def hold() -> None:
        entered.set()
        assert release.wait(5)

    transport.before_return = hold
    monkeypatch.setattr("outpost.features.access.CLOSE_WAIT_SECONDS", 0.05)
    with ThreadPoolExecutor(max_workers=2) as pool:
        request = pool.submit(owner.post, path, json={"kind": "agent"})
        try:
            assert entered.wait(5)
            with pytest.raises(AccessCleanupError):
                access.close()
            assert active in transport.closed
        finally:
            release.set()
        assert request.result(timeout=5).status_code == 403
    assert access.active_connections() == ()
    assert access.pending_closures() == ()
    assert transport.closed == [active, "forward-2"]


# ACCESS-1 ACCESS-5
@pytest.mark.usefixtures("validation_cli")
def test_run_core_closes_access_when_queue_lock_is_held(tmp_path: Path) -> None:
    serve_transport = ServeFake()
    access, _ = private_access()
    assert access.enable_serve(18500, serve_transport).owner_port == 18500
    with core_lock(tmp_path / "queue"), pytest.raises(CoreRunning):
        run_core(
            tmp_path / "queue",
            SecretStr(OWNER_SECRET),
            POLICY,
            Fixture().app(),
            Fake(),
            {},
            address=PEER,
            cert=tmp_path / "cert",
            key=tmp_path / "key",
            stop=Event(),
            owner_port=0,
            worker_port=0,
            access=access,
        )
    assert serve_transport.disabled == 1

    failing_serve = ServeFake()
    failing_serve.fail_disable = True
    failing_access, _ = private_access()
    assert failing_access.enable_serve(18500, failing_serve).owner_port == 18500
    with core_lock(tmp_path / "queue2"), pytest.raises(CoreRunning) as raised:
        run_core(
            tmp_path / "queue2",
            SecretStr(OWNER_SECRET),
            POLICY,
            Fixture().app(),
            Fake(),
            {},
            address=PEER,
            cert=tmp_path / "cert",
            key=tmp_path / "key",
            stop=Event(),
            owner_port=0,
            worker_port=0,
            access=failing_access,
        )
    assert any(
        "Access cleanup incomplete" in note
        for note in getattr(raised.value, "__notes__", [])
    )


# ACCESS-1 ACCESS-5
@pytest.mark.usefixtures("validation_cli")
def test_run_core_uses_private_access_and_closes_on_stop(tmp_path: Path) -> None:
    serve_transport = ServeFake()
    access, _ = private_access()
    assert access.enable_serve(18500, serve_transport).owner_port == 18500
    support_core(tmp_path / "queue", 1)
    cert, key, _ = identity(tmp_path)
    stop = Event()
    started = Future[tuple[int, int]]()
    with ThreadPoolExecutor() as pool:
        job = pool.submit(
            run_core,
            tmp_path / "queue",
            SecretStr(OWNER_SECRET),
            POLICY,
            Fixture().app(),
            Fake(),
            {},
            address=PEER,
            cert=cert,
            key=key,
            stop=stop,
            owner_port=0,
            worker_port=0,
            started=started,
            access=access,
        )
        try:
            owner_port, _ = started.result(timeout=5)
            cli = Client(f"http://{PEER}:{owner_port}", SecretStr(OWNER_SECRET))
            with pytest.raises(ServiceError, match="Task not found"):
                cli.status(1)
            client = HTTPConnection(PEER, owner_port, timeout=3)
            headers = {"Authorization": "Bearer " + OWNER_SECRET}
            client.request(
                "GET",
                f"/tasks/1/sessions/{'a' * 32}/access/connection",
                headers=headers,
            )
            reply = client.getresponse()
            assert reply.status == 403
            reply.read()
            bad = {
                "Authorization": "Bearer " + OWNER_SECRET,
                "Tailscale-User-Login": "someone@example.com",
                "Tailscale-Headers-Info": SERVE_HEADERS_INFO,
            }
            client.request("GET", "/tasks/1", headers=bad)
            reply = client.getresponse()
            assert reply.status == 403
            reply.read()
            headers.update(TAILSCALE)
            client.request("GET", "/tasks/1", headers=headers)
            reply = client.getresponse()
            assert reply.status == 404
            reply.read()
            client.close()
        finally:
            stop.set()
            job.result(timeout=10)
    assert serve_transport.disabled == 1


# ACCESS-5
def test_direct_access_checks_revocation_and_single_engine_binding(
    tmp_path: Path,
) -> None:
    engine = support_core(tmp_path / "queue", 1)
    engine.submit(
        TaskRequest(
            repository=REPO,
            prompt="direct access",
            budget_cents=10,
            time_limit_seconds=120,
        )
    )
    claimed = engine.claim(managed=True)
    assert claimed is not None and claimed.session_id is not None
    session = claimed.session_id
    access, transport = private_access(engine)
    access.bind(engine)
    with pytest.raises(AccessDenied):
        access.check(
            TAILSCALE,
            peer=PEER,
            number=1,
            session=session,
            connection="missing",
        )
    grant = access.open(
        TAILSCALE,
        peer=PEER,
        number=1,
        session=session,
        request=AccessRequest(kind=AccessKind.AGENT),
    )
    assert grant.connection == "forward-1"
    access.revoke_task(1)
    assert transport.closed == ["forward-1"]
    with pytest.raises(AccessDenied):
        access.check(
            TAILSCALE,
            peer=PEER,
            number=1,
            session=session,
            connection=grant.connection,
        )
    other = support_core(tmp_path / "other", 1)
    with pytest.raises(ValueError):
        access.bind(other)

    empty, empty_transport = private_access()
    with pytest.raises(AccessDenied):
        empty.open(
            TAILSCALE,
            peer=PEER,
            number=1,
            session=SESSION,
            request=AccessRequest(kind=AccessKind.AGENT),
        )
    assert empty_transport.opened == []
    assert empty.serve.spec(9000).target_host == "127.0.0.1"


# ACCESS-5 FILE-3
@pytest.mark.parametrize("method", ["GET", "PUT"])
def test_file_denial_closes_forward(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    core, owner, backend, transport, access, session, _ = live_core(tmp_path)
    path = f"/tasks/1/sessions/{session}/access"
    assert owner.post(path, json={"kind": "agent"}).is_success
    engine = core.runner.engine
    contact = engine.get(1).last_contact
    assert contact is not None
    monkeypatch.setattr(engine, "_clock", lambda: contact + 61)
    worker = TestClient(core.worker)
    worker.headers["Authorization"] = (
        "Bearer " + backend.launches[0][1].get_secret_value()
    )
    result = worker.request(method, f"/tasks/1/{session}/files/x")
    assert result.status_code == 401
    assert engine.get(1).state == State.LOST
    assert access.active_connections() == ()
    assert transport.closed == ["forward-1"]
