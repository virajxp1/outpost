from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from support import Clock, core

from outpost.features.gateway import Gateway, ModelRefused, ModelRequest, Route
from outpost.features.tasks import SessionDenied, TaskEngine
from outpost.kernel.tasks import State, TaskRequest

REQUEST = {"model": "local", "prompt": "test", "max_output_tokens": 6}


@pytest.fixture
def engine(tmp_path: Path, clock: Clock) -> TaskEngine:
    return core(tmp_path / "local.db", 2, clock=clock)


def start(engine: TaskEngine, budget: int = 10) -> tuple[int, str, str]:
    engine.submit(
        TaskRequest(
            repository="team/repo",
            prompt="test",
            time_limit_seconds=60,
            budget_cents=budget,
        )
    )
    task = engine.claim()
    assert task and task.session_id
    token = engine.issue_token(task.number, task.session_id).get_secret_value()
    return task.number, task.session_id, token


def gateway(
    engine: TaskEngine,
    send: Callable[[ModelRequest], object],
    *,
    zero_retention: bool = True,
    count: Callable[[str], int] = len,
    input_rate: int = 100_000,
) -> Gateway:
    return Gateway(
        engine,
        {
            "local": Route(
                zero_retention=zero_retention,
                max_output_tokens=10,
                input_cents_per_million=input_rate,
                output_cents_per_million=250_000,
                count_input=count,
                send=send,
            )
        },
    )


def forbidden(_: ModelRequest) -> object:
    pytest.fail("refused request reached the provider")


# GATE-1
def test_policy(engine: TaskEngine) -> None:
    access = start(engine)
    client = gateway(engine, forbidden)
    for change in (
        {"model": "other"},
        {"prompt": " "},
        {"max_output_tokens": 0},
        {"max_output_tokens": 11},
        {"max_output_tokens": True},
        {"max_output_tokens": 1.5},
        {"price": 0},
        {"provider": "elsewhere"},
        {"zero_retention": False},
        {"tools": ["extra"]},
    ):
        with pytest.raises(ModelRefused):
            client.complete(*access, REQUEST | change)
    with pytest.raises(ModelRefused):
        gateway(engine, forbidden, zero_retention=False).complete(*access, REQUEST)
    assert engine.spent_today() == 0
    assert engine.get(1).state == State.STARTING


# GATE-2
def test_session_guards(engine: TaskEngine, clock: Clock) -> None:
    number, session, token = start(engine)
    second, other, key = start(engine)
    client = gateway(engine, forbidden)
    for bad in (
        (number, session, key),
        (second, other, token),
        (999, session, token),
        (number, session, ""),
        (number, other, token),
    ):
        with pytest.raises(SessionDenied):
            client.complete(*bad, REQUEST)
    engine.revoke_token(number, session)
    with pytest.raises(SessionDenied):
        client.complete(number, session, token, REQUEST)
    clock.now = 60
    with pytest.raises(SessionDenied):
        client.complete(second, other, key, REQUEST)
    assert engine.get(second).state == State.EXPIRED
    with pytest.raises(SessionDenied):
        client.complete(second, other, key, REQUEST)
    assert engine.spent_today() == 0


# GATE-2
def test_revoked_during_estimate(engine: TaskEngine) -> None:
    access = start(engine)

    def count(prompt: str) -> int:
        engine.revoke_token(access[0], access[1])
        return len(prompt)

    with pytest.raises(SessionDenied):
        gateway(engine, forbidden, count=count).complete(*access, REQUEST)
    assert engine.spent_today() == 0


# GATE-3, GATE-4
@pytest.mark.parametrize("cost", [0, 1, 3])
def test_reserve_then_settle(engine: TaskEngine, cost: int) -> None:
    access = start(engine, 2)

    def send(request: ModelRequest) -> object:
        assert request.model_dump() == REQUEST
        # Four input tokens and six output tokens cost 1.9 cents combined.
        assert engine.spent(1) == 2
        return {"text": "answer", "cost_cents": cost}

    assert gateway(engine, send).complete(*access, REQUEST) == "answer"
    assert engine.spent_today() == cost
    assert engine.get(1).state == State.STARTING
    assert engine.get(1).last_contact is None


# GATE-4
def test_interruption_keeps_charge(engine: TaskEngine) -> None:
    access = start(engine)

    def interrupted(_: ModelRequest) -> object:
        raise TimeoutError

    with pytest.raises(TimeoutError):
        gateway(engine, interrupted).complete(*access, REQUEST)
    assert engine.spent(1) == 2
    with pytest.raises(ValueError):
        gateway(engine, lambda _: {"text": "answer", "cost_cents": False}).complete(
            *access, REQUEST
        )
    assert engine.spent(1) == 4


# GATE-2, GATE-3
def test_last_budget(engine: TaskEngine) -> None:
    engine.set_daily_budget(2)
    workers = [start(engine), start(engine)]
    gate = Barrier(2, timeout=10)
    forwarded: list[ModelRequest] = []

    def send(request: ModelRequest) -> object:
        forwarded.append(request)
        return {"text": "ok", "cost_cents": 2}

    def attempt(access: tuple[int, str, str]) -> bool:
        gate.wait()
        try:
            gateway(engine, send).complete(*access, REQUEST)
        except ModelRefused:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, workers))
    assert sum(results) == len(forwarded) == 1
    assert engine.spent_today() == 2
    denied = workers[results.index(False)]
    assert engine.get(denied[0]).state == State.EXPIRED
    with pytest.raises(SessionDenied):
        gateway(engine, forbidden).complete(*denied, REQUEST)


# GATE-4
@pytest.mark.parametrize("action", ["cancel", "revoke", "timeout"])
def test_late_completion_still_settles(
    engine: TaskEngine, clock: Clock, action: str
) -> None:
    access = start(engine)

    def send(_: ModelRequest) -> object:
        if action == "cancel":
            engine.cancel(1)
        elif action == "revoke":
            engine.revoke_token(1, access[1])
        else:
            clock.now = 60
        return {"text": "private result", "cost_cents": 1}

    with pytest.raises(SessionDenied):
        gateway(engine, send).complete(*access, REQUEST)
    assert engine.spent(1) == 1


# GATE-3
@pytest.mark.parametrize(
    ("prompt", "cap", "expected"), [("x", 1, 1), ("12345", 2, 1), ("123456", 2, 2)]
)
def test_round_once(engine: TaskEngine, prompt: str, cap: int, expected: int) -> None:
    access = start(engine)

    def send(_: ModelRequest) -> object:
        assert engine.spent_today() == expected
        return {"text": "ok", "cost_cents": 0}

    gateway(engine, send).complete(
        *access, REQUEST | {"prompt": prompt, "max_output_tokens": cap}
    )


# GATE-3
def test_invalid_estimate(engine: TaskEngine) -> None:
    access = start(engine)
    for count in (0, -1, True, 2**31):
        with pytest.raises(ModelRefused):
            gateway(engine, forbidden, input_rate=count).complete(*access, REQUEST)
        with pytest.raises(ModelRefused):
            gateway(engine, forbidden, count=lambda _, value=count: value).complete(
                *access, REQUEST
            )
    with pytest.raises(ModelRefused):
        gateway(
            engine, forbidden, input_rate=2**31 - 1, count=lambda _: 2**31 - 1
        ).complete(*access, REQUEST)
    assert engine.spent_today() == 0


# GATE-2
def test_timeout_during_estimate(engine: TaskEngine, clock: Clock) -> None:
    access = start(engine)

    def count(prompt: str) -> int:
        clock.now = 60
        return len(prompt)

    with pytest.raises(ModelRefused):
        gateway(engine, forbidden, count=count).complete(*access, REQUEST)
    assert engine.get(1).state == State.EXPIRED
    assert engine.spent_today() == 0


# GATE-1
def test_exact_prompt(engine: TaskEngine) -> None:
    access = start(engine)
    prompt = "    return 'cafe\u0301'\n"
    seen: list[str] = []

    def count(text: str) -> int:
        seen.append(text)
        return len(text)

    def send(request: ModelRequest) -> object:
        seen.append(request.prompt)
        return {"text": "ok", "cost_cents": 1}

    gateway(engine, send, count=count).complete(*access, REQUEST | {"prompt": prompt})
    assert seen == [prompt, prompt]
