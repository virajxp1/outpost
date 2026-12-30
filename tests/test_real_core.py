"""The core's side of a session in a real repository, with fake providers."""

import json
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from support_live import (
    KEY,
    KEY_NOW,
    Reply,
    Socket,
    key_clock,
    key_info,
    zero_retention,
)
from support_long import FakeOpenCode, events, steps, turn, used
from test_cli_flow import SECRET
from test_repositories import POLICY, REPO, Fixture
from test_runner import Fake

from outpost import live
from outpost.adapters import openrouter_live
from outpost.adapters.git import RULES, refusal_text
from outpost.adapters.openrouter import OpenRouter
from outpost.adapters.openrouter_live import REAL_KEY
from outpost.app import Core
from outpost.kernel.compute import WorkerTarget
from outpost.kernel.images import IMAGES
from outpost.kernel.routes import task_path
from outpost.kernel.spending import REAL_REPOSITORY, SpendingLimits
from outpost.kernel.stops import CHECK_TEXTS, Stop, missing_image
from outpost.kernel.tasks import State, TaskRequest
from outpost.worker import real
from outpost.worker.tools import TOOLS

MODEL = "vendor/model"
MOST = 192 << 10


class Upstream:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def __call__(self, body: str, abort: Event) -> list[str]:
        self.sent.append(json.loads(body))
        index = len(self.sent) - 1
        script = steps()
        return events(turn(index, script[index % 12], MODEL, used(index)))


class Session:
    def __init__(
        self,
        root: Path,
        limits: SpendingLimits | None = REAL_REPOSITORY,
        budget: int = 500,
        *,
        ready: bool = True,
    ) -> None:
        self.upstream, self.backend = Upstream(), Fake()
        tools, output = (real.TOOLS, 4096) if limits else (TOOLS, 1024)
        route = OpenRouter(
            "vendor", True, tools, output, 10, 50, len, self.upstream, limits
        )
        self.core = Core(
            root / "queue",
            SecretStr(SECRET),
            POLICY,
            Fixture().app(),
            self.backend,
            {},
            chat_routes={MODEL: route},
        )
        self.engine = self.core.runner.engine
        self.engine.set_daily_budget(500)
        self.engine.submit(
            TaskRequest(
                repository=REPO,
                prompt="Fix it.",
                budget_cents=budget,
                time_limit_seconds=300,
            )
        )
        self.core.runner.tick()
        job, token = self.backend.launches[0]
        self.path = task_path(1, job.session_id, "")
        self.client = TestClient(
            self.core.worker,
            headers={"Authorization": f"Bearer {token.get_secret_value()}"},
        )
        assert not ready or self.post("ready") == 200
        self.agent, self.chat = FakeOpenCode(), real.Conversation(MODEL)

    def post(self, action: str, data: bytes = b"") -> int:
        self.reply = self.client.post(self.path + action, content=data)
        return self.reply.status_code

    def call(self) -> int:
        status = self.post("model", self.chat.request(self.agent.body()))
        if status == 200:
            self.agent.receive(self.chat.reply(self.reply.json()["text"]))
        return status


# REAL-4 LIMIT-1
def test_forty_calls_through_the_core(tmp_path: Path) -> None:
    session = Session(tmp_path)
    assert [session.call() for _ in range(40)] == [200] * 40
    assert session.call() == 403 and len(session.upstream.sent) == 40
    assert session.engine.get(1).state == State.EXPIRED


# REAL-4
def test_budget_ends_a_long_session(tmp_path: Path) -> None:
    session = Session(tmp_path, budget=5)
    statuses = [session.call() for _ in range(6)]
    # Each settled call costs a cent, so the sixth does not fit.
    assert statuses == [200] * 5 + [403] and len(session.upstream.sent) == 5
    assert session.engine.get(1).state == State.EXPIRED


# REAL-6
def test_lost_in_the_middle(tmp_path: Path) -> None:
    session = Session(tmp_path)
    assert [session.call() for _ in range(12)] == [200] * 12
    engine = session.engine
    silent = (engine.get(1).last_contact or 0) + 60
    with patch.object(engine, "_clock", return_value=silent):
        session.core.runner.tick()
        assert engine.get(1).state == State.LOST
        assert session.call() == 401 and session.post("result", b"x") == 401
    assert engine.accepted_work(1) is None and engine.checkpoint(1) is None
    assert engine.spent(1) == 12 and len(session.backend.deleted) == 1


# REAL-3
def test_request_size_on_its_own_route(tmp_path: Path) -> None:
    session = Session(tmp_path)
    session.agent.messages[1]["content"] = "x" * 150_000
    assert session.call() == 200
    assert session.post("model", b"x" * (MOST + 1)) == 413
    assert session.post("activity", b"x" * (17 << 10)) == 413


# REAL-3
def test_disposable_route_keeps_its_size(tmp_path: Path) -> None:
    session = Session(tmp_path, None)
    assert session.post("model", b"x" * (64 << 10)) == 422
    assert session.post("model", b"x" * ((64 << 10) + 1)) == 413


# REAL-4 OWNER-2
def test_owner_sees_the_reason(tmp_path: Path) -> None:
    session = Session(tmp_path)
    for reason in Stop:
        assert session.post("log", reason.value.encode()) == 200
    assert session.post("log", b"the agent used all 41 model calls") == 200
    owner = TestClient(
        session.core.owner, headers={"Authorization": "Bearer " + SECRET}
    )
    text = owner.get("/tasks/1/events?after=0").text
    assert all(reason.value in text for reason in Stop)
    assert "used all 41" not in text and "[redacted]" in text


# TASK-21
@pytest.mark.parametrize("ready", [True, False])
@pytest.mark.parametrize(
    "text",
    [
        *Stop,
        *CHECK_TEXTS,
        *map(refusal_text, RULES),
        missing_image(IMAGES["node-22-alpine"].reference),
    ],
)
def test_worker_that_gives_up_ends_the_task_with_its_reason(
    tmp_path: Path, text: str, ready: bool
) -> None:
    session = Session(tmp_path, ready=ready)
    assert session.post("stop", text.encode()) == 200
    owner = TestClient(
        session.core.owner, headers={"Authorization": "Bearer " + SECRET}
    )
    view = owner.get("/tasks/1").json()
    assert (view["state"], view["reason"]) == ("FAILED", text)
    # The session is over, so its place is free and it can say nothing more.
    session.core.runner.tick()
    assert len(session.backend.deleted) == 1
    for action in ("stop", "result", "log"):
        assert session.post(action, b"checkout") == 401


# TASK-21
@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"SUCCEEDED",
        b"checkout",
        b"all checks passed",
        Stop.CALLS.value.encode() + b" ",
        Stop.CALLS.value.upper().encode(),
        refusal_text("ci", ".github/x").encode(),
        missing_image("evil.example/x").encode(),
        "check 1 failed on the chänge".encode(),
        b"\xff",
    ],
)
def test_worker_cannot_choose_the_reason(tmp_path: Path, data: bytes) -> None:
    session = Session(tmp_path)
    assert session.post("stop", data) == 422
    engine = session.engine
    assert engine.get(1).state == State.RUNNING and engine.view(1).reason is None
    assert [event.log for event in engine.updates(1, 0)[0] if event.log] == []
    assert session.post("stop", b"x" * 1025) == 413


# TASK-21 TASK-9
def test_time_limit_wins_over_a_late_stop(tmp_path: Path) -> None:
    session = Session(tmp_path)
    engine = session.engine
    late = (engine.get(1).claimed_at or 0) + 300
    with patch.object(engine, "_clock", return_value=late):
        session.post("stop", Stop.AGENT.value.encode())
    assert engine.get(1).state == State.EXPIRED and engine.view(1).reason is None


# REAL-12 OWNER-2
def test_owner_sees_a_rule_but_no_name_from_a_worker(tmp_path: Path) -> None:
    session = Session(tmp_path)
    rules = [refusal_text(rule) for rule in RULES]
    # A name could carry anything, so only the core may add one.
    for text in [*rules, refusal_text("ci", ".github/x")]:
        assert session.post("log", text.encode()) == 200
    owner = {"Authorization": "Bearer " + SECRET}
    events = TestClient(session.core.owner, headers=owner)
    logs = [
        row["log"] for row in events.get("/tasks/1/events?after=0").json()["events"]
    ]
    assert logs[-len(rules) - 1 :] == [*rules, "[redacted]"]


# REAL-9
@pytest.mark.parametrize("missing", ["limits", "key"])
def test_profile_needs_both_limits(missing: str) -> None:
    fields: dict[str, Any] = {"limits": REAL_REPOSITORY, "key": REAL_KEY}
    fields[missing] = None
    with pytest.raises(live.SetupError, match="spending limits and key rule"):
        live.Profile(real.TOOLS, 4096, True, **fields)
    assert not live.DISPOSABLE.real_repository and live.REAL.real_repository


def route(
    tmp_path: Path, limit: int, reset: str | None, *, accept: bool = False
) -> Any:
    (tmp_path / "router-key").touch(mode=0o600)
    (tmp_path / "router-key").write_text(KEY)
    config = live.Settings(
        repository=REPO,
        app_id=1,
        installation_id=1,
        model=MODEL,
        provider="vendor",
        input_price=10,
        output_price=50,
        daily_cents=200,
    )
    replies = [Reply(key_info(limit=limit, limit_reset=reset))]
    server = Socket([*replies, Reply(zero_retention(MODEL, "vendor"))])
    with key_clock(), patch.object(openrouter_live, "HTTPSConnection", server):
        return live._route(  # pyright: ignore[reportPrivateUsage]
            tmp_path, config, print if accept else None, live.REAL
        )


# REAL-9
def test_real_route(tmp_path: Path) -> None:
    assert KEY_NOW
    made = route(tmp_path, 2, "daily")
    assert made.limits == REAL_REPOSITORY and made.max_output_tokens == 4096
    assert made.approved_tools == real.TOOLS
    with pytest.raises(ValueError, match="daily"):
        route(tmp_path, 2, None)
    with pytest.raises(live.SetupError, match="other limits"):
        route(tmp_path, 5, "daily", accept=True)


# REAL-9
def test_real_repository_needs_a_model() -> None:
    target = {"address": "127.0.0.1", "port": 1, "pin": "b" * 64}
    with pytest.raises(ValueError, match="live model"):
        WorkerTarget.model_validate(target | {"real_repository": True})
    with pytest.raises(ValueError, match="environment"):
        WorkerTarget.model_validate(
            target | {"real_repository": True, "live_model": MODEL}
        )
