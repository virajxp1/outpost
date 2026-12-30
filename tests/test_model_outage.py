"""A short outage of the model service costs budget, but not the task."""

import json
import logging
from collections.abc import Callable
from http.client import RemoteDisconnected
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from support import Clock, core
from support_chat import TRACE, request
from support_live import Reply, Socket
from test_gateway import start
from test_openrouter import events
from test_public_gate import KEY, Site, Waits

from outpost.adapters import openrouter_live
from outpost.adapters.openrouter import Busy, OpenRouter, pinned
from outpost.adapters.openrouter_live import LiveRouter
from outpost.features import gateway as gateway_module
from outpost.features.gateway import UNAVAILABLE, Gateway, ModelRefused
from outpost.features.tasks import SessionDenied, TaskEngine
from outpost.kernel.spending import REAL_REPOSITORY, SpendingLimits
from outpost.kernel.tasks import State

ROUTER = LiveRouter(SecretStr(KEY), 10, 50)
BODY = json.dumps(request(0) | {"provider": pinned("approved")})
WAITS = [5, 15, 45]


class Time(Waits):
    """The core's stop signal. Waiting moves the clock instead of sleeping."""

    def __init__(self) -> None:
        super().__init__()
        self.now = 0.0

    def wait(self, timeout: float | None = None) -> bool:
        self.now += timeout or 0
        return super().wait(timeout)


@pytest.fixture
def time(monkeypatch: pytest.MonkeyPatch) -> Time:
    value = Time()
    monkeypatch.setattr(gateway_module, "monotonic", lambda: value.now)
    return value


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, time: Time) -> Site:
    with patch("test_public_gate.Waits", lambda: time):
        return Site(tmp_path, monkeypatch)


@pytest.fixture
def engine(tmp_path: Path, clock: Clock) -> TaskEngine:
    return core(tmp_path / "local.db", 2, clock=clock)


def client(
    engine: TaskEngine, stop: Event, limits: SpendingLimits | None = None
) -> Gateway:
    """The live transport behind a route whose call reserves two cents."""
    tools = json.dumps(TRACE["tools"], sort_keys=True)
    route = OpenRouter(
        "approved", True, tools, 1024, 1000, 1000, lambda _: 976, ROUTER, limits
    )
    return Gateway(engine, {}, chat_routes={"synthetic": route}, stop=stop)


def answer() -> Reply:
    return Reply("".join(events(0)).encode())


def serve(*replies: Any) -> Any:
    server = Socket(list(replies))
    return server, patch.object(openrouter_live, "HTTPSConnection", server)


# GATE-12
@pytest.mark.parametrize(
    ("reply", "wait"),
    [
        (Reply(b"secret", 429), 0),
        (Reply(b"secret", 503), 0),
        (Reply(b"secret", 429, Retry_After="7"), 7),
        (Reply(b"secret", 503, Retry_After=" 7 "), 7),
        (Reply(b"secret", 402, Retry_After="7"), 7),
        (Reply(b"secret", 429, Retry_After="99999999999"), 99999999999),
        # A date is legal HTTP. The fixed delays apply.
        (Reply(b"secret", 429, Retry_After="Wed, 21 Oct 2026 07:28:00 GMT"), 0),
        (Reply(b"secret", 429, Retry_After="-1"), 0),
        (Reply(b"secret", 429, Retry_After="nan"), 0),
        (Reply(b"secret", 429, Retry_After="7.5"), 7.5),
    ],
)
def test_clear_refusals(reply: Reply, wait: float) -> None:
    server, patched = serve(reply)
    with patched, pytest.raises(Busy) as error:
        list(ROUTER(BODY, Event()))
    assert error.value.wait == wait and "secret" not in str(error.value)
    assert len(server.requests) == server.closed == 1


# GATE-12
@pytest.mark.parametrize(
    "reply",
    [
        *(Reply(b"", code) for code in (400, 401, 402, 403, 404, 408, 413)),
        *(Reply(b"", code) for code in (500, 502, 504, 524, 529)),
        Reply(b"", 502, Retry_After="1"),
        Reply(b"", 429, X_Should_Retry="false", Retry_After="1"),
        Reply(b"", 402, Retry_After="soon"),
        # The provider accepted these calls, so they may have run.
        Reply(b'data: {"error":{"code":429}}\n\n'),
        Reply("".join(events(0)[:1]).encode()),
        Reply(b""),
    ],
)
def test_no_retry_when_the_call_may_have_run(
    engine: TaskEngine, time: Time, reply: Reply
) -> None:
    access = start(engine)
    server, patched = serve(reply, answer())
    with patched, pytest.raises((OSError, ValueError)):
        client(engine, time).complete(*access, request(0))
    assert len(server.requests) == 1 and not time.waits
    assert engine.spent(1) == 2 and engine.get(1).state == State.STARTING


# GATE-12
@pytest.mark.parametrize(
    "error", [TimeoutError(), RemoteDisconnected("gone"), OSError()]
)
def test_no_retry_after_a_lost_connection(
    engine: TaskEngine, time: Time, error: Exception
) -> None:
    access = start(engine)
    server, patched = serve(answer())
    with (
        patched,
        patch.object(server, "getresponse", side_effect=error),
        pytest.raises(OSError),
    ):
        client(engine, time).complete(*access, request(0))
    assert len(server.requests) == 1 and not time.waits and engine.spent(1) == 2


# GATE-12, GATE-13
def test_a_short_outage_does_not_end_the_task(engine: TaskEngine, time: Time) -> None:
    access = start(engine)
    server, patched = serve(Reply(b"", 429), Reply(b"", 503), answer())
    with patched:
        text = client(engine, time).complete(*access, request(0))
    assert text == "".join(events(0)) and time.now == sum(WAITS[:2])
    bodies = [body for _, _, body, _ in server.requests]
    assert len(bodies) == 3 and bodies[0] == bodies[1] == bodies[2]
    # Both refused calls stay at their full price. Only the reply is settled.
    assert engine.spent(1) == engine.spent_today() == 2 + 2 + 1
    assert engine.reservations(1) == (1, 2)


# GATE-12
@pytest.mark.parametrize(
    ("asked", "waited"), [("1", 5), ("30", 30), ("120", 120), ("121", 0)]
)
def test_retry_after(engine: TaskEngine, time: Time, asked: str, waited: int) -> None:
    """Never ask sooner than told. Give up at once if that is too long."""
    access = start(engine)
    server, patched = serve(Reply(b"", 429, Retry_After=asked), answer())
    with patched:
        if waited:
            client(engine, time).complete(*access, request(0))
        else:
            with pytest.raises(ModelRefused):
                client(engine, time).complete(*access, request(0))
            assert engine.view(1).reason == UNAVAILABLE
    assert time.now == waited and len(server.requests) == 1 + bool(waited)


# GATE-12
def test_waits_share_one_limit(site: Site, time: Time) -> None:
    site.refusals = [Busy(429, 60), Busy(429, 60), Busy(429, 0)]
    assert site.call() == 403 and len(site.sent) == 3 and time.now == 120
    assert site.engine.view(1).reason == UNAVAILABLE


# GATE-12
def test_a_slow_refusal_uses_up_the_limit(engine: TaskEngine, time: Time) -> None:
    access = start(engine)
    server, patched = serve(answer())

    def slow() -> Reply:
        time.now += 58
        return Reply(b"", 503)

    with (
        patched,
        patch.object(server, "getresponse", slow),
        pytest.raises(ModelRefused),
    ):
        client(engine, time).complete(*access, request(0))
    # 58 + 5 + 58 seconds leave no room for another wait.
    assert len(server.requests) == 2 and engine.view(1).reason == UNAVAILABLE


# GATE-14
def test_outage_ends_the_task_with_a_reason(
    site: Site, time: Time, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    site.refusals = [Busy(429, 0) for _ in range(4)]
    reply = site.worker.post(
        site.path + "model",
        json={"model": "local", "prompt": "code", "max_output_tokens": 5},
    )
    assert (reply.status_code, reply.content) == (403, b"")
    assert len(site.sent) == 4 and time.now == sum(WAITS)
    view = site.engine.view(1)
    assert view.state == State.FAILED and view.reason == UNAVAILABLE
    owner = TestClient(site.core.owner, headers={"Authorization": f"Bearer {KEY}"})
    assert owner.get("/tasks/1").json()["reason"] == UNAVAILABLE
    # Every refused call stays counted.
    assert site.engine.reservations(1) == (0, 4)
    assert KEY not in caplog.text and "code" not in caplog.text


# GATE-14
def test_provider_text_stays_out(
    engine: TaskEngine, time: Time, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    access = start(engine)
    _, patched = serve(*(Reply(b"provider words", 429) for _ in range(4)))
    with patched, pytest.raises(ModelRefused) as error:
        client(engine, time).complete(*access, request(0))
    seen = caplog.text + str(error.value) + str(engine.updates(1, 0))
    assert "provider words" not in seen and KEY not in seen
    assert error.value.__cause__ is None and error.value.__suppress_context__


# GATE-13
def test_each_attempt_looks_first(site: Site) -> None:
    site.refusals = [Busy(429, 0), Busy(503, 0)]
    before = site.remote.calls.count("public")
    assert site.call() == 200 and len(site.sent) == 3
    assert site.remote.calls.count("public") == before + 3


# GATE-13
def test_private_repository_ends_the_retry(site: Site) -> None:
    site.refusals = [Busy(429, 0)]

    def later() -> None:
        site.remote.paused = "Rule A0: It is not public"

    site.stop.during = later
    assert site.call() == 403 and len(site.sent) == 1
    assert site.engine.view(1).reason == "Repository paused. Rule A0: It is not public"


# GATE-13
@pytest.mark.parametrize("action", ["cancel", "revoke", "stop"])
def test_cancel_and_stop_end_the_wait(site: Site, time: Time, action: str) -> None:
    site.refusals = [Busy(429, 60)]
    task = site.engine.get(1)
    assert task.session_id
    session = task.session_id
    actions: dict[str, Callable[[], object]] = {
        "cancel": lambda: site.engine.cancel(1),
        "revoke": lambda: site.engine.revoke_token(1, session),
        "stop": site.stop.set,
    }

    def later() -> None:
        if len(time.waits) == 4:
            actions[action]()

    time.during = later
    assert site.call() == (503 if action == "stop" else 401)
    assert len(site.sent) == 1 and len(time.waits) == 4 and time.now <= 1


# GATE-13
def test_time_limit_ends_the_wait(engine: TaskEngine, time: Time, clock: Clock) -> None:
    access = start(engine)  # Its limit is 60 seconds.

    def later() -> None:
        clock.now = time.now

    time.during = later
    server, patched = serve(*(Reply(b"", 429) for _ in range(4)))
    with patched, pytest.raises(SessionDenied):
        client(engine, time).complete(*access, request(0))
    assert len(server.requests) == 3 and time.now == 60
    assert engine.get(1).state == State.EXPIRED


# GATE-13
@pytest.mark.parametrize(("task", "day"), [(5, 100), (100, 5)])
def test_retries_stay_within_the_budgets(
    engine: TaskEngine, time: Time, task: int, day: int
) -> None:
    engine.set_daily_budget(day)
    access = start(engine, task)
    server, patched = serve(*(Reply(b"", 429) for _ in range(4)))
    with patched, pytest.raises(ModelRefused):
        client(engine, time).complete(*access, request(0))
    assert len(server.requests) == 2 and engine.spent_today() == 4
    assert engine.get(1).state == State.EXPIRED


# GATE-13
def test_retries_count_as_calls(engine: TaskEngine, time: Time) -> None:
    access = start(engine, 1000)
    calls = REAL_REPOSITORY.calls
    for _ in range(calls - 2):
        engine.settle(engine.reserve(1, access[1], 1) or 0, 0)
    server, patched = serve(*(Reply(b"", 429) for _ in range(4)))
    with patched, pytest.raises(ModelRefused):
        client(engine, time, REAL_REPOSITORY).complete(*access, request(0))
    assert len(server.requests) == 2 and sum(engine.reservations(1)) == calls


# GATE-13
def test_crash_during_a_retry_keeps_every_charge(
    tmp_path: Path, engine: TaskEngine, time: Time, clock: Clock
) -> None:
    access = start(engine)

    def later() -> None:
        if time.now > WAITS[0]:
            raise KeyboardInterrupt

    time.during = later
    server, patched = serve(*(Reply(b"", 429) for _ in range(4)))
    with patched, pytest.raises(KeyboardInterrupt):
        client(engine, time).complete(*access, request(0))
    again = core(tmp_path / "local.db", 2, clock=clock)
    assert len(server.requests) == 2 and again.reservations(1) == (0, 2)
    assert again.spent(1) == again.spent_today() == 4
