"""Adversarial SQLite queue races for TASK-6."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from outpost.features.tasks import TaskEngine
from outpost.kernel.tasks import State, TaskRequest


def request() -> TaskRequest:
    return TaskRequest(
        repository="org/repo",
        prompt="fix",
        time_limit_seconds=120,
        budget_cents=100,
    )


@pytest.mark.parametrize("count", [1, 2])
def test_competing_connections_claim_capacity_once(tmp_path: Path, count: int) -> None:
    path = tmp_path / "tasks.sqlite"
    first = TaskEngine(path, capacity=1)
    second = TaskEngine(path, capacity=1)
    number = first.submit(request()).number
    if count == 2:
        first.submit(request())
    gate = Barrier(3, timeout=10)

    def claim(engine: TaskEngine):
        gate.wait()
        return engine.claim()

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = [pool.submit(claim, engine) for engine in (first, second)]
        gate.wait()
        results = [future.result() for future in claims]

    winners = [task for task in results if task is not None]
    assert len(winners) == 1
    assert winners[0].number == number
    assert winners[0].state is State.STARTING
    assert winners[0].session_id
    assert sum(task is None for task in results) == 1


def test_cancel_claim_race_has_one_serialized_outcome(tmp_path: Path) -> None:
    path = tmp_path / "tasks.sqlite"
    setup = TaskEngine(path, capacity=1)
    number = setup.submit(request()).number
    claimer = TaskEngine(path, capacity=1)
    canceller = TaskEngine(path, capacity=1)
    gate = Barrier(3, timeout=10)

    def claim():
        gate.wait()
        return claimer.claim()

    def cancel():
        gate.wait()
        return canceller.cancel(number)

    with ThreadPoolExecutor(max_workers=2) as pool:
        claim_future = pool.submit(claim)
        cancel_future = pool.submit(cancel)
        gate.wait()
        claimed = claim_future.result()
        cancelled = cancel_future.result()

    current = setup.get(number)
    history = setup.history(number)
    assert current.state is State.CANCELLED
    assert [event.state for event in history][-1] is current.state
    if claimed is None:
        assert current.session_id is None
    else:
        assert claimed.session_id
        assert current.session_id == cancelled.session_id == claimed.session_id


def test_cancel_after_claim_keeps_session_across_reopen(tmp_path: Path) -> None:
    path = tmp_path / "tasks.sqlite"
    engine = TaskEngine(path, capacity=1)
    number = engine.submit(request()).number
    claimed = engine.claim()
    assert claimed is not None

    cancelled = engine.cancel(number)
    reopened = TaskEngine(path, capacity=1)
    current = reopened.get(number)

    assert cancelled.state is State.CANCELLED
    assert cancelled.session_id == claimed.session_id
    assert current.state is State.CANCELLED
    assert current.session_id == claimed.session_id
    assert [event.state for event in reopened.history(number)] == [
        State.QUEUED,
        State.STARTING,
        State.CANCELLED,
    ]
