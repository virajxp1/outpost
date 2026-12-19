"""Shared test helpers. Fixtures live in conftest.py."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from outpost.features.tasks import TaskEngine
from outpost.kernel.tasks import MAX_INT32


@dataclass
class Clock:
    """A controllable core clock in Unix seconds."""

    now: float = 0

    def __call__(self) -> float:
        return self.now


def core(path: Path, capacity: int, **options: Any) -> TaskEngine:
    """Open a claiming core. Claims need a daily budget, so set a high one."""
    engine = TaskEngine(path, capacity=capacity, **options)
    if engine.daily_budget() is None:
        engine.set_daily_budget(MAX_INT32)
    return engine
