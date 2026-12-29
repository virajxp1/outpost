"""One persistent stop for every use of a queue's installation credential."""

import logging
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

from outpost.adapters.github import (
    AccessMissing,
    GitHubApp,
    InspectionUnavailable,
    InstallationStop,
    RepositoryDenied,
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

    @contextmanager
    def access(self) -> Generator[GitHubApp]:
        with self._lock:
            if self._stopped or self._marker.exists():
                raise InstallationHalted("Installation stopped")
            try:
                yield self._app
            except AccessMissing as error:
                logging.getLogger(__name__).error("Access is waiting: %s", error)
                raise  # Less access than agreed is no danger.
            except InspectionUnavailable:
                raise  # An outage says nothing about the safeguards.
            except InstallationStop:
                self._stopped = True
                logging.getLogger(__name__).critical(
                    "Access stopped. Immediately suspend or uninstall the App"
                )
                self._marker.touch(mode=0o600)
                raise
