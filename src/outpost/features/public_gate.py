"""Rule A0 before each model call: never send code that is no longer public."""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from threading import Event

from outpost.adapters.github import (
    InspectionUnavailable,
    NotShown,
    RepositoryDenied,
    RepositoryPaused,
)
from outpost.features.installation import Installation
from outpost.features.tasks import TaskEngine
from outpost.kernel.tasks import owner_reason

_DELAYS = (1, 2, 4, 8, 15)
_CONFIRM_SECONDS = 2
_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PublicGate:
    engine: TaskEngine
    installation: Installation
    repository: str
    stop: Event

    def __call__(
        self, number: int, session: str, token: str, refused: Callable[[], Exception]
    ) -> None:
        """Return only if GitHub just showed the repository as public and owned.

        Without an answer, ask again until the task ends. Its own time limit
        applies, since the runner ends it and the next check then refuses.
        A single 403 or 404 can be GitHub's own error, so only a second ends it.
        """
        waits, doubted = 0, False
        while True:
            delay = _DELAYS[min(waits, len(_DELAYS) - 1)]
            try:
                with self.installation.access(whole=False) as app:
                    try:
                        app.public(self.repository)
                        return
                    except NotShown as error:
                        # Caught in here, so that the owner sees no pause yet.
                        if doubted:
                            raise
                        doubted, delay = True, _CONFIRM_SECONDS
                        _log.warning("Asking again for task %d. %s", number, error)
            except InspectionUnavailable:
                if not waits:
                    _log.warning("A model call of task %d waits for GitHub", number)
                waits += 1
            except RepositoryPaused as error:
                reason = owner_reason(str(error))
                self.engine.refuse_active(number, session, token, reason)
                raise refused() from None
            except RepositoryDenied:
                raise refused() from None
            if self.stop.wait(delay):
                raise OSError("The core is stopping")
            self.engine.check_worker(number, session, token)
