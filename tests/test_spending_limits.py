"""The spending profile for real repositories, with fake providers only."""

import json
from collections.abc import Callable, Generator, Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier, Event
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import SecretStr
from support import Clock, core
from support_chat import TRACE, request
from test_gateway import start
from test_live_smoke import KEY, KEY_NOW, Reply, Socket, key_clock, key_info
from test_openrouter import events

from outpost.adapters import openrouter_live
from outpost.adapters.openrouter import OpenRouter
from outpost.adapters.openrouter_live import REAL_KEY, LiveRouter, check_key
from outpost.features.gateway import Gateway, ModelRefused, ModelRequest, Route
from outpost.features.tasks import TaskEngine
from outpost.kernel.spending import REAL_REPOSITORY
from outpost.kernel.tasks import State

LONG = 98_000
MOST = 192 << 10


@pytest.fixture
def engine(tmp_path: Path, clock: Clock) -> TaskEngine:
    return core(tmp_path / "local.db", 5, clock=clock)


def paid(cents: int) -> Callable[[ModelRequest], object]:
    return lambda _: {"text": "ok", "cost_cents": cents}


def gateway(engine: TaskEngine, send: Callable[[ModelRequest], object]) -> Gateway:
    route = Route(True, 4096, 10, 50, len, send, REAL_REPOSITORY)
    return Gateway(engine, {"local": route})


def ask(size: int, output: int = 4096) -> dict[str, object]:
    return {"model": "local", "prompt": "x" * size, "max_output_tokens": output}


# LIMIT-1
def test_approved_amounts() -> None:
    limits = REAL_REPOSITORY
    assert (limits.calls, limits.task_cents, limits.daily_cents) == (40, 50, 200)
    assert (limits.request_bytes, limits.output_tokens) == (MOST, 4096)


# LIMIT-1
def test_forty_calls(engine: TaskEngine) -> None:
    access = start(engine, 1000)
    client = gateway(engine, paid(0))
    for _ in range(40):
        client.complete(*access, ask(10))
    assert engine.get(1).state == State.STARTING
    with pytest.raises(ModelRefused):
        gateway(engine, lambda _: pytest.fail("call 41 was sent")).complete(
            *access, ask(10)
        )
    assert engine.get(1).state == State.EXPIRED
    assert engine.reservations(1) == (40, 0)
    # Another task has its own forty calls.
    client.complete(*start(engine, 1000), ask(10))


# LIMIT-2
@pytest.mark.parametrize(
    ("size", "cents"),
    [(LONG - 1, 2), (LONG, 2), (LONG + 1, 6), (MOST, 11)],
)
def test_higher_price(engine: TaskEngine, size: int, cents: int) -> None:
    access = start(engine, 50)

    def send(_: ModelRequest) -> object:
        assert engine.spent(1) == engine.spent_today() == cents
        return {"text": "ok", "cost_cents": 1}

    assert gateway(engine, send).complete(*access, ask(size)) == "ok"


# LIMIT-2
def test_price_uses_bytes_not_a_low_count(engine: TaskEngine) -> None:
    access = start(engine, 50)

    def send(_: ModelRequest) -> object:
        assert engine.spent(1) == 6
        return {"text": "ok", "cost_cents": 1}

    route = Route(True, 4096, 10, 50, lambda _: 1, send, REAL_REPOSITORY)
    wide = ask(1) | {"prompt": "\u00e9" * (LONG // 2) + "x"}
    Gateway(engine, {"local": route}).complete(*access, wide)


# LIMIT-3
@pytest.mark.parametrize("body", [ask(MOST + 1), ask(10, 4097)])
def test_request_limits(engine: TaskEngine, body: dict[str, object]) -> None:
    access = start(engine, 50)
    route = Route(
        True,
        10_000,
        10,
        50,
        len,
        lambda _: pytest.fail("refused request was sent"),
        REAL_REPOSITORY,
    )
    with pytest.raises(ModelRefused):
        Gateway(engine, {"local": route}).complete(*access, body)
    assert engine.spent_today() == 0 and engine.get(1).state == State.STARTING


# LIMIT-1
def test_task_limit_beats_a_larger_budget(engine: TaskEngine) -> None:
    access = start(engine, 1000)
    client = gateway(engine, paid(1))
    for _ in range(39):
        client.complete(*access, ask(10))
    # 39 calls at one cent and one full reservation are exactly 50 cents.
    client.complete(*access, ask(MOST))
    assert engine.spent(1) == 40
    other = start(engine, 1000)
    client.complete(*other, ask(10))
    for _ in range(4):
        gateway(engine, paid(11)).complete(*other, ask(MOST))
    assert engine.spent(2) == 45
    with pytest.raises(ModelRefused):
        client.complete(*other, ask(LONG + 1))
    assert engine.spent(2) == 45 and engine.get(2).state == State.EXPIRED


# LIMIT-1
def test_smaller_owner_limits_still_apply(engine: TaskEngine) -> None:
    access = start(engine, 5)
    with pytest.raises(ModelRefused):
        gateway(engine, paid(1)).complete(*access, ask(LONG + 1))
    engine.set_daily_budget(5)
    access = start(engine, 50)
    with pytest.raises(ModelRefused):
        gateway(engine, paid(1)).complete(*access, ask(LONG + 1))
    assert engine.spent_today() == 0


# LIMIT-1
def test_daily_limit(engine: TaskEngine, clock: Clock) -> None:
    for number in range(1, 5):
        access = start(engine, 50)
        gateway(engine, paid(49)).complete(*access, ask(10))
        gateway(engine, paid(1)).complete(*access, ask(10))
        assert engine.spent(number) == 50
        engine.cancel(number)
    access = start(engine, 50)
    with pytest.raises(ModelRefused):
        gateway(engine, paid(1)).complete(*access, ask(10))
    assert engine.spent_today() == 200
    clock.now = 86_400
    gateway(engine, paid(1)).complete(*start(engine, 50), ask(10))


# LIMIT-4
def test_requests_at_once(engine: TaskEngine) -> None:
    access = start(engine, 1000)
    gate, release = Barrier(8, timeout=10), Event()
    sent: list[int] = []

    def send(_: ModelRequest) -> object:
        sent.append(engine.spent(1))
        assert engine.spent(1) <= 50
        assert release.wait(10)
        return {"text": "ok", "cost_cents": 11}

    def attempt(_: int) -> bool:
        gate.wait()
        try:
            gateway(engine, send).complete(*access, ask(MOST))
        except Exception:
            # A refusal expires the task, so replies in flight are withheld.
            release.set()
            return False
        return True

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert not any(pool.map(attempt, range(8)))
    assert len(sent) == 4
    assert engine.spent(1) == engine.spent_today() == 44
    assert engine.reservations(1) == (4, 0)


# LIMIT-4
def test_calls_at_once(engine: TaskEngine) -> None:
    access = start(engine, 1000)
    for _ in range(38):
        gateway(engine, paid(0)).complete(*access, ask(10))
    gate = Barrier(6, timeout=10)
    sent: list[int] = []

    def attempt(_: int) -> None:
        gate.wait()
        try:
            gateway(engine, lambda _: sent.append(1) or paid(0)(_)).complete(
                *access, ask(10)
            )
        except Exception:
            pass

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(attempt, range(6)))
    assert len(sent) == 2 and sum(engine.reservations(1)) == 40


# LIMIT-4
def test_lost_reply_keeps_its_price_and_its_call(engine: TaskEngine) -> None:
    access = start(engine, 1000)

    def lost(_: ModelRequest) -> object:
        raise ConnectionError

    for _ in range(4):
        with pytest.raises(ConnectionError):
            gateway(engine, lost).complete(*access, ask(MOST))
    assert engine.spent(1) == 44 and engine.reservations(1) == (0, 4)
    with pytest.raises(ModelRefused):
        gateway(engine, paid(1)).complete(*access, ask(MOST))
    assert engine.spent(1) == 44

    access = start(engine, 1000)
    for _ in range(39):
        gateway(engine, paid(0)).complete(*access, ask(10))
    with pytest.raises(ConnectionError):
        gateway(engine, lost).complete(*access, ask(10))
    with pytest.raises(ModelRefused):
        gateway(engine, paid(0)).complete(*access, ask(10))


def chat(size: int) -> dict[str, Any]:
    """A chat request whose counted JSON has exactly this many bytes."""
    body: dict[str, Any] = json.loads(json.dumps(request(0)))
    text = body["messages"][1]["content"]
    body["messages"][1]["content"] = text + "x" * (size - len(json.dumps(body)))
    assert len(json.dumps(body)) == size
    return body


# LIMIT-2
@pytest.mark.parametrize(
    ("size", "cents", "price"), [(LONG, 2, (0.1, 0.5)), (LONG + 1, 6, (0.5, 2.5))]
)
def test_chat_price_matches_its_ceiling(
    engine: TaskEngine, size: int, cents: int, price: tuple[float, float]
) -> None:
    access = start(engine, 50)
    server = Socket([Reply("".join(events(0)).encode())])
    live = LiveRouter(SecretStr(KEY), 10, 50, REAL_REPOSITORY)

    def send(body: str, abort: Event) -> Iterable[str]:
        assert engine.spent(1) == cents
        return live(body, abort)

    tools = json.dumps(TRACE["tools"], sort_keys=True)
    route = OpenRouter(
        "approved", True, tools, 4096, 10, 50, len, send, REAL_REPOSITORY
    )
    body = chat(size)
    body["max_completion_tokens"] = 4096
    assert len(json.dumps(body)) == size
    with patch.object(openrouter_live, "HTTPSConnection", server):
        Gateway(engine, {}, chat_routes={"synthetic": route}).complete(*access, body)
    ((_, _, sent, _),) = server.requests
    assert sent["provider"]["max_price"] == {
        "prompt": price[0],
        "completion": price[1],
        "request": 0,
    }


# LIMIT-5
def test_disposable_repository_keeps_one_price(engine: TaskEngine) -> None:
    access = start(engine, 50)

    def send(_: ModelRequest) -> object:
        assert engine.spent(1) == 2
        return {"text": "ok", "cost_cents": 1}

    route = Route(True, 4096, 10, 50, len, send)
    assert route.limits is None
    Gateway(engine, {"local": route}).complete(*access, ask(LONG + 1))


@pytest.fixture
def clock_for_keys() -> Generator[None]:
    with key_clock():
        yield


def _key(**change: object) -> Socket:
    return Socket([Reply(key_info(**change))])


# LIMIT-6
@pytest.mark.usefixtures("clock_for_keys")
def test_real_key(monkeypatch: pytest.MonkeyPatch) -> None:
    good = {
        "limit": 2,
        "limit_reset": "daily",
        "expires_at": (KEY_NOW + timedelta(days=89)).isoformat(),
    }
    monkeypatch.setattr(openrouter_live, "HTTPSConnection", _key(**good))
    check_key(SecretStr(KEY), rule=REAL_KEY)
    for change, message in (
        ({"limit": 2.01}, r"\$2"),
        ({"limit": None}, r"\$2"),
        ({"limit_reset": None}, "reset daily"),
        ({"limit_reset": "monthly"}, "reset daily"),
        ({"expires_at": None}, "90 days"),
        ({"expires_at": (KEY_NOW + timedelta(days=91)).isoformat()}, "90 days"),
    ):
        monkeypatch.setattr(openrouter_live, "HTTPSConnection", _key(**good | change))
        with pytest.raises(ValueError, match=message):
            check_key(SecretStr(KEY), rule=REAL_KEY)
    # The disposable repository's key keeps its stricter rule.
    monkeypatch.setattr(openrouter_live, "HTTPSConnection", _key(**good))
    with pytest.raises(ValueError, match=r"\$1"):
        check_key(SecretStr(KEY))
