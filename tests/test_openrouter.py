import json
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
from budget_cases import BUDGET_CASES
from support import Clock, core
from support_chat import TRACE, request
from test_gateway import start

from outpost.adapters.openrouter import OpenRouter
from outpost.features.gateway import Gateway, ModelRefused
from outpost.features.tasks import SessionDenied, TaskEngine
from outpost.kernel.tasks import State


def events(index: int) -> list[str]:
    sse: str = TRACE["calls"][index]["response"]
    charged = sse.replace('"usage":{', '"usage":{"cost":0.009,')
    return [part + "\n\n" for part in charged.split("\n\n") if part]


@pytest.fixture
def engine(tmp_path: Path, clock: Clock) -> TaskEngine:
    return core(tmp_path / "local.db", 2, clock=clock)


def gateway(engine: TaskEngine, route: OpenRouter) -> Gateway:
    return Gateway(engine, {}, chat_routes={"synthetic": route})


@pytest.fixture
def route() -> OpenRouter:
    def forbidden(body: str, abort: Event) -> Iterable[str]:
        pytest.fail("unexpected transport call")

    return OpenRouter(
        provider="approved",
        zero_retention=True,
        approved_tools=json.dumps(TRACE["tools"], sort_keys=True),
        max_output_tokens=1024,
        input_cents_per_million=1000,
        output_cents_per_million=1000,
        count_input=lambda _: 976,
        transport=forbidden,
    )


# GATE-5
@pytest.mark.parametrize(("task", "day", "calls"), BUDGET_CASES)
def test_budget(
    engine: TaskEngine, route: OpenRouter, task: int, day: int, calls: int
) -> None:
    engine.set_daily_budget(day)
    access = start(engine, task)
    sent: list[str] = []

    def send(body: str, abort: Event) -> Iterable[str]:
        sent.append(body)
        assert engine.spent_today() == 2
        return events(0)

    client = gateway(engine, replace(route, transport=send))
    if calls:
        client.complete(*access, request(0))
        assert engine.spent(1) == engine.spent_today() == 1
    else:
        with pytest.raises(ModelRefused):
            client.complete(*access, request(0))
        assert engine.spent_today() == 0
        assert engine.get(1).state == State.EXPIRED
        with pytest.raises(SessionDenied):
            engine.check_worker(*access)
    assert len(sent) == calls


# GATE-5, GATE-6
def test_trace(engine: TaskEngine, route: OpenRouter) -> None:
    access = start(engine)
    counted: list[object] = []
    sent: list[object] = []

    def count(body: str) -> int:
        counted.append(json.loads(body))
        return 977  # 977 + 1,024 crosses the two-cent boundary.

    def send(body: str, abort: Event) -> Iterable[str]:
        index = len(sent)
        assert engine.spent_today() == index + 3
        assert not abort.is_set()
        sent.append(json.loads(body))
        return events(index)

    client = gateway(engine, replace(route, count_input=count, transport=send))
    for index in range(3):
        assert client.complete(*access, request(index)) == "".join(events(index))
    with pytest.raises(ValueError):
        client.complete(*access, request(3))
    assert engine.spent_today() == engine.spent(1) == 6
    policy = {
        "only": ["approved"],
        "allow_fallbacks": False,
        "data_collection": "deny",
        "zdr": True,
    }
    assert counted == [request(i) for i in range(4)]
    assert sent == [request(i) | {"provider": policy} for i in range(4)]


# GATE-5
def test_refusals(engine: TaskEngine, route: OpenRouter) -> None:
    access = start(engine)
    client = gateway(engine, route)
    for change in (
        {"provider": {"only": ["other"]}},
        {"price": 0},
        {"model": "other"},
        {"tools": [{"type": "function", "function": {"name": "unknown"}}]},
        {"messages": [{"role": "user", "content": [{"type": "image_url"}]}]},
        {"max_completion_tokens": 1025},
    ):
        with pytest.raises(ModelRefused):
            client.complete(*access, request(0) | change)

    def unknown_count(body: str) -> int:
        return 0

    for refused in (
        replace(route, provider="  "),
        replace(route, zero_retention=False),
        replace(route, input_cents_per_million=0),
        replace(route, output_cents_per_million=0),
        replace(route, count_input=unknown_count),
    ):
        with pytest.raises(ModelRefused):
            gateway(engine, refused).complete(*access, request(0))

    def forbidden(body: str) -> int:
        pytest.fail("invalid session reached estimation")

    with pytest.raises(SessionDenied):
        gateway(engine, replace(route, count_input=forbidden)).complete(
            access[0], access[1], "invalid", request(0)
        )
    assert engine.spent_today() == 0
    assert engine.get(1).state == State.STARTING


# GATE-6
@pytest.mark.parametrize("action", ["cancel", "revoke", "expire"])
def test_abort_and_late_usage(
    engine: TaskEngine, route: OpenRouter, clock: Clock, action: str
) -> None:
    access = start(engine)
    calls: list[str] = []

    def send(body: str, abort: Event) -> Iterable[str]:
        calls.append(body)
        yield events(2)[0]
        if action == "cancel":
            engine.cancel(1)
        elif action == "revoke":
            engine.revoke_token(1, access[1])
        else:
            clock.now = 60
        assert abort.wait(5)
        assert engine.spent(1) == 2
        yield from events(2)[1:]

    with pytest.raises(SessionDenied):
        gateway(engine, replace(route, transport=send)).complete(*access, request(2))
    assert len(calls) == 1
    assert engine.spent(1) == engine.spent_today() == 1


# GATE-6
def test_interrupted_transport(engine: TaskEngine, route: OpenRouter) -> None:
    access = start(engine)
    calls: list[str] = []

    def send(body: str, abort: Event) -> Iterable[str]:
        calls.append(body)
        yield events(3)[0]
        raise ConnectionError

    with pytest.raises(ConnectionError):
        gateway(engine, replace(route, transport=send)).complete(*access, request(3))
    assert len(calls) == 1
    assert engine.spent_today() == 2


# GATE-6
@pytest.mark.parametrize("cost", ["true", "-0.001", '"0.01"', "null", '0,"cost":0'])
def test_invalid_cost(engine: TaskEngine, route: OpenRouter, cost: str) -> None:
    access = start(engine)

    def send(body: str, abort: Event) -> Iterable[str]:
        return [event.replace("0.009", cost) for event in events(2)]

    with pytest.raises(ValueError):
        gateway(engine, replace(route, transport=send)).complete(*access, request(2))
    assert engine.spent_today() == 2


# GATE-6
@pytest.mark.parametrize(
    "change", ["tool", "arguments", "error", "empty", "lf", "cr", "nan"]
)
def test_unsafe_reply_is_charged_but_withheld(
    engine: TaskEngine, route: OpenRouter, change: str
) -> None:
    access = start(engine)

    def send(body: str, abort: Event) -> Iterable[str]:
        first, final, done = events(0)
        if change == "tool":
            first = first.replace('"edit"', '"write"')
        elif change == "arguments":
            first = first.replace("oldString", "unknown")
        elif change in ("lf", "cr"):
            first = first.replace("{", "{\n" if change == "lf" else "{\r", 1)
        elif change == "nan":
            final = final.replace('"prompt_tokens":100', '"prompt_tokens":NaN')
        elif change == "error":
            first = first.replace('{"id"', '{"error":{},"id"')
        else:
            return events(2)[1:]
        return [first, final, done]

    with pytest.raises(ModelRefused):
        gateway(engine, replace(route, transport=send)).complete(*access, request(0))
    assert engine.spent_today() == 1


# GATE-5, GATE-6
def test_edit_only(engine: TaskEngine, route: OpenRouter) -> None:
    access = start(engine)
    tools = [t for t in TRACE["tools"] if t["function"]["name"] == "edit"]
    calls: list[str] = []

    def send(body: str, abort: Event) -> Iterable[str]:
        calls.append(body)
        return events(1)

    client = gateway(
        engine,
        replace(
            route, approved_tools=json.dumps(tools, sort_keys=True), transport=send
        ),
    )
    with pytest.raises(ModelRefused):
        client.complete(*access, request(2) | {"tools": tools})
    assert not calls and engine.spent_today() == 0
    with pytest.raises(ModelRefused):
        client.complete(*access, request(0) | {"tools": tools})
    assert len(calls) == engine.spent_today() == 1
