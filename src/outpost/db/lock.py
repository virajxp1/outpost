"""Keep local owner commands and a second core away from a served queue."""

import fcntl
import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path


class CoreRunning(Exception):
    """Another process owns this queue."""


def _path(database: Path) -> Path:
    # Lock beside the database. A lock on the file itself can clash with SQLite.
    database = database.resolve()
    return database.with_name(database.name + ".core-lock")


@contextmanager
def _hold(fd: int, mode: int) -> Generator[None]:
    try:
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CoreRunning("Queue is in use by another process") from None
        yield
    finally:
        os.close(fd)


@contextmanager
def core_lock(database: Path) -> Generator[None]:
    """Hold for the core's whole life, including its restart recovery.

    Never remove the file. The operating system drops the lock on exit.
    """
    fd = os.open(_path(database), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with _hold(fd, fcntl.LOCK_EX):
        yield


@contextmanager
def owner_lock(database: Path) -> Generator[None]:
    """Hold for one local command. Several may run at once."""
    try:
        fd = os.open(_path(database), os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        yield  # No core has served this queue.
        return
    with _hold(fd, fcntl.LOCK_SH):
        yield
