"""One persistent stop for every use of a queue's installation credential."""

import logging
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

from outpost.adapters.github import (
    CheckNeeded,
    GitHubApp,
    InspectionUnavailable,
    InstallationStop,
    RepositoryDenied,
    RepositoryPaused,
)


class InstallationHalted(RepositoryDenied):
    """An earlier stop still awaits the operator. Nothing was sent."""


def stop_marker(database: Path) -> Path:
    database = database.resolve()
    return database.with_name(database.name + ".installation-stop")


class Installation:
    """Hold the App privately so callers cannot skip the lock or the stop.

    Share one instance per queue. The marker keeps the stop across restarts.
    """

    def __init__(self, database: Path, app: GitHubApp) -> None:
        self._marker = stop_marker(database)
        self._app = app
        self._lock = Lock()
        self._stopped = False
        self.paused: str | None = None  # Why the last use paused, for the owner.
        self._paused_at = 0.0

    @property
    def stopped(self) -> bool:
        return self._stopped or self._marker.exists()

    def pause_after(self, checked_at: float | None) -> str | None:
        """Forget a pause that the owner has checked since. The next use decides."""
        return None if checked_at and checked_at > self._paused_at else self.paused

    @contextmanager
    def access(self, *, whole: bool = True) -> Generator[GitHubApp]:
        """Only a use that applies the whole set of rules can end a pause."""
        with self._lock:
            if self.stopped:
                raise InstallationHalted("Installation stopped")
            try:
                yield self._app
                if whole:
                    self.paused = None
            except CheckNeeded as error:
                logging.getLogger(__name__).error("%s", error)
                raise
            except RepositoryPaused as error:
                self.paused = error.reason
                self._paused_at = time.time()
                logging.getLogger(__name__).error("%s", error)
                raise  # A fresh check may pass, so leave no lasting stop.
            except InspectionUnavailable:
                raise  # An outage says nothing about the rules.
            except InstallationStop:
                self._stopped = True
                logging.getLogger(__name__).critical(
                    "Access stopped. Immediately suspend or uninstall the App"
                )
                self._marker.touch(mode=0o600)
                raise
