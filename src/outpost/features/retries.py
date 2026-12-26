"""Pace repeated admission and delivery attempts for each task."""

from collections.abc import Callable
from dataclasses import dataclass

_MAX_DELAY = 300


@dataclass
class _Attempts:
    failures: int = 0
    faults: int = 0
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

    def failed(self, number: int, *, fault: bool = False) -> int:
        """Schedule the next attempt. Return the unexpected faults so far."""
        attempts = self._tasks.setdefault(number, _Attempts())
        attempts.failures += 1
        attempts.faults += fault
        attempts.at = self._clock()
        return attempts.faults

    def forgive(self, number: int) -> None:
        """Drop the delay added by outages. Keep the fault count."""
        if attempts := self._tasks.get(number):
            attempts.failures = attempts.faults

    def clear(self, number: int) -> None:
        self._tasks.pop(number, None)
