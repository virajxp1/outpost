"""Pace repeated admission and delivery attempts for each task."""

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field

_MAX_DELAY = 300


@dataclass
class _Attempts:
    failures: int = 0
    kinds: Counter[str] = field(default_factory=Counter[str])
    first: dict[str, float] = field(default_factory=dict[str, float])
    at: float = 0


class Retries:
    """Retry once on the next tick, then after 2, 4, 8... up to 300 seconds.

    Kept in memory for the single queue driver. A restart makes all work due.
    """

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._tasks: dict[int, _Attempts] = {}

    def due(self, number: int) -> bool:
        attempts = self._tasks.get(number)
        if attempts is None or attempts.failures == 1:
            return True
        delay = min(2 ** min(attempts.failures - 1, 9), _MAX_DELAY)
        # A clock rollback must not strand the task.
        return not 0 <= self._clock() - attempts.at < delay

    def failed(self, number: int, kind: str | None = None) -> int:
        """Schedule the next attempt. Return the failures of this kind so far."""
        attempts = self._tasks.setdefault(number, _Attempts())
        attempts.failures += 1
        attempts.at = self._clock()
        if kind is None:
            return attempts.failures
        attempts.first.setdefault(kind, attempts.at)
        attempts.kinds[kind] += 1
        return attempts.kinds[kind]

    def lasted(self, number: int, kind: str) -> float:
        """Seconds since the first failure of this kind."""
        attempts = self._tasks.get(number)
        first = attempts.first.get(kind) if attempts else None
        return 0 if first is None else self._clock() - first

    def forgive(self, number: int) -> None:
        """Drop the delay added by outages. Keep the count of each kind."""
        if attempts := self._tasks.get(number):
            attempts.failures = attempts.kinds.total()

    def clear(self, number: int) -> None:
        self._tasks.pop(number, None)
