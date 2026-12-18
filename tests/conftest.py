from dataclasses import dataclass

import pytest


@dataclass
class Clock:
    """A controllable core clock in Unix seconds."""

    now: float = 0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()
