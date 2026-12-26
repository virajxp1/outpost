"""Repeat one safe action until it works or a time limit passes."""

from collections.abc import Callable
from time import monotonic, sleep


def persist[T](
    action: Callable[[], T],
    *,
    seconds: float,
    every: float,
    passing: Callable[[Exception], bool],
    clock: Callable[[], float] = monotonic,
    pause: Callable[[float], None] = sleep,
) -> T:
    """Retry only errors that can pass by themselves. Never use it for a create."""
    deadline = clock() + seconds
    while True:
        try:
            return action()
        except Exception as error:
            if not passing(error) or clock() >= deadline:
                raise
            pause(every)
