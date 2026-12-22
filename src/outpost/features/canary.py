"""Assertions shared by the local Docker canary and the offline checks."""

from dataclasses import dataclass, field

from outpost.features.gateway import ModelRequest, Route
from outpost.features.tasks import TaskEngine
from outpost.kernel.tasks import State


def check_statuses(actual: dict[str, int], expected: dict[str, int]) -> None:
    for name, code in expected.items():
        assert actual.get(name) == code, (
            f"{name} expected {code}, got {actual.get(name)}"
        )
        print(f"PASS {name} HTTP {code}")
    assert actual.keys() == expected.keys()


@dataclass
class Provider:
    unknown: bool = False
    calls: list[ModelRequest] = field(default_factory=list)

    def routes(self) -> dict[str, Route]:
        # Four input and six output tokens reserve ceil(0.4 + 1.5) cents.
        return {"local": Route(True, 10, 100_000, 250_000, len, self.send)}

    def send(self, request: ModelRequest) -> object:
        self.calls.append(request)
        if self.unknown:
            raise TimeoutError
        return {"text": "answer", "cost_cents": 2}


def check_budget(
    engine: TaskEngine, provider: Provider, status: int, calls: int
) -> None:
    check_statuses({"model": status}, {"model": 200 if calls else 403})
    assert len(provider.calls) == calls
    assert engine.spent(1) == engine.spent_today() == 2 * calls
    state = State.RUNNING if calls else State.EXPIRED
    assert engine.get(1).state == state
    print(f"PASS {state}, {calls} forwards, {2 * calls} cents")
