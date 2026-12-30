"""No model call without a fresh look at whether the repository is public."""

from collections.abc import Callable
from pathlib import Path
from threading import Event

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from support import Clock
from test_core_api import STOP, TASK
from test_publication import Remote
from test_repositories import POLICY
from test_runner import Fake

from outpost.adapters.github import NotShown, RepositoryPaused
from outpost.app import Core
from outpost.features.gateway import ModelRequest, Route
from outpost.features.installation import stop_marker
from outpost.kernel.tasks import State

KEY = "synthetic-owner-secret-0123456789"
CALL = {"model": "local", "prompt": "code", "max_output_tokens": 5}


class Waits(Event):
    """The core's stop signal, which records each wait instead of sleeping."""

    def __init__(self) -> None:
        super().__init__()
        self.waits: list[float | None] = []
        self.during: Callable[[], None] = lambda: None

    def wait(self, timeout: float | None = None) -> bool:
        self.waits.append(timeout)
        assert len(self.waits) < 500
        self.during()
        return self.is_set()


class Site:
    def __init__(self, path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.remote, self.backend, self.stop = Remote(), Fake(), Waits()
        self.sent: list[str] = []
        self.refusals: list[Exception] = []
        self.marker = stop_marker(path / "db")

        def send(request: ModelRequest) -> object:
            assert self.remote.calls[-1] == "public"
            self.sent.append(request.prompt)
            if self.refusals:
                raise self.refusals.pop(0)
            return {"text": "reply", "cost_cents": 1}

        route = Route(True, 10, 1, 1, len, send)
        self.core = Core(
            path / "db",
            SecretStr(KEY),
            POLICY,
            self.remote.app(),
            self.backend,
            {"local": route},
            stop=self.stop,
        )
        self.engine = self.core.runner.engine
        self.installation = self.core.publisher.installation
        self.clock = Clock(86400)
        monkeypatch.setattr(self.engine, "_clock", self.clock)
        self.engine.set_daily_budget(100)
        owner = TestClient(self.core.owner, headers={"Authorization": f"Bearer {KEY}"})
        assert owner.post("/tasks", json=TASK).status_code == 201
        self.core.runner.tick()
        job, secret = self.backend.launches[0]
        self.worker = TestClient(self.core.worker)
        token = secret.get_secret_value()
        self.worker.headers["Authorization"] = f"Bearer {token}"
        self.path = f"/tasks/1/{job.session_id}/"
        assert self.worker.post(self.path + "ready").status_code == 200

    def call(self) -> int:
        return self.worker.post(self.path + "model", json=CALL).status_code


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Site:
    return Site(tmp_path, monkeypatch)


# GATE-8
def test_each_call_looks_first(site: Site) -> None:
    before = site.remote.calls.count("public")
    assert [site.call(), site.call()] == [200, 200]
    assert site.remote.calls.count("public") == before + 2 and len(site.sent) == 2
    assert not site.stop.waits


# GATE-9
def test_private_repository_ends_the_task(site: Site) -> None:
    assert site.call() == 200
    site.remote.paused = "Rule A0: It is not public"
    assert site.call() == 403
    view = site.engine.view(1)
    assert view.state == State.FAILED
    assert view.reason == "Repository paused. Rule A0: It is not public"
    # The refused call cost nothing and left no reservation.
    assert site.engine.spent(1) == 1 and len(site.sent) == 1
    assert not site.marker.exists() and not site.stop.waits  # GitHub was clear.


# GATE-11
def test_one_odd_refusal_is_confirmed(site: Site) -> None:
    site.remote.fault = NotShown("GitHub answered HTTP 404 to GET")

    def later() -> None:
        # Nothing was sent, and the owner sees no pause that did not happen.
        assert not site.sent and site.engine.reservations(1) == (0, 0)
        assert site.core.runner.engine.get(1).state == State.RUNNING
        site.remote.fault = None

    site.stop.during = later
    before = site.remote.calls.count("public")
    assert site.call() == 200 and site.sent == ["code"]
    assert site.remote.calls.count("public") == before + 2
    assert site.stop.waits == [2] and site.installation.paused is None


# GATE-11
@pytest.mark.parametrize("outage", [False, True])
def test_second_refusal_ends_the_task(site: Site, outage: bool) -> None:
    """An outage in between proves nothing, so it does not start the count again."""
    odd = NotShown("GitHub answered HTTP 403 to GET")
    site.remote.fault = odd

    def later() -> None:
        down = outage and len(site.stop.waits) == 1
        site.remote.fault = OSError() if down else odd

    site.stop.during = later
    assert site.call() == 403 and not site.sent
    view = site.engine.view(1)
    assert view.state == State.FAILED
    assert view.reason == "Repository paused. GitHub answered HTTP 403 to GET"
    assert site.stop.waits == ([2, 1] if outage else [2])
    assert site.installation.paused == odd.reason


# GATE-11
def test_private_after_an_odd_refusal_ends_the_task(site: Site) -> None:
    site.remote.fault = NotShown("GitHub answered HTTP 404 to GET")

    def later() -> None:
        site.remote.fault = RepositoryPaused("Rule A0: It is not public")

    site.stop.during = later
    assert site.call() == 403 and not site.sent
    assert site.engine.view(1).reason == "Repository paused. Rule A0: It is not public"


# GATE-10
def test_outage_waits_then_sends(site: Site) -> None:
    site.remote.fail_at = "public"

    def later() -> None:
        assert site.engine.reservations(1) == (0, 0) and not site.sent
        if len(site.stop.waits) == 7:
            site.remote.fail_at = ""

    site.stop.during = later
    assert site.call() == 200 and site.sent == ["code"]
    assert site.stop.waits == [1, 2, 4, 8, 15, 15, 15]


# GATE-10
def test_outage_ends_with_the_task(site: Site) -> None:
    """The task's own time limit applies. Nothing is ever sent unchecked."""
    site.remote.fail_at = "public"

    def later() -> None:
        site.clock.now += site.stop.waits[-1] or 0
        assert site.worker.post(site.path + "heartbeat").status_code in (200, 401)
        site.core.runner.tick()

    site.stop.during = later
    assert site.call() == 401
    assert site.engine.get(1).state == State.EXPIRED
    assert not site.sent and site.engine.spent(1) == 0


# GATE-10
def test_core_stop_ends_the_wait(site: Site) -> None:
    site.remote.fail_at = "public"
    site.stop.during = site.stop.set
    assert site.call() == 503 and not site.sent


# GATE-9
def test_installation_stop_refuses(site: Site) -> None:
    site.remote.fault = STOP
    assert site.call() == 403 and site.marker.exists()
    site.remote.fault = None
    calls = len(site.remote.calls)
    assert site.call() == 403 and len(site.remote.calls) == calls
    assert not site.sent
