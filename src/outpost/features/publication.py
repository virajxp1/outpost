"""Runner hooks for conditional branch delivery and verified draft publication."""

import logging
from dataclasses import dataclass

from outpost.adapters.git import BundleError, GitUnavailable
from outpost.adapters.github import (
    GitHubApp,
    InspectionUnavailable,
    InstallationStop,
    Pull,
    RepositoryDenied,
    Target,
)
from outpost.features.ancestry import verify
from outpost.features.handoff import Work
from outpost.features.repositories import RepositoryPolicy
from outpost.features.tasks import TaskEngine
from outpost.kernel.tasks import State


@dataclass(frozen=True)
class Publisher:
    engine: TaskEngine
    policy: RepositoryPolicy
    app: GitHubApp

    def publish(self, work: Work) -> str | None:
        """Runner commits the outcome through finish_publication."""
        number = work.assignment.number
        task = self.engine.get(number)
        if (
            task.probe
            or task.state != State.SHIPPING
            or self.engine.accepted_work(number) != work
        ):
            raise OSError("No matching accepted result")
        try:
            return self._deliver(work, final=True)
        except (InspectionUnavailable, GitUnavailable):
            raise OSError("Inspection unavailable") from None
        except (RepositoryDenied, BundleError) as error:
            _report(number, error)
            return None

    def recover(self, work: Work) -> None:
        """Only acknowledge the pinned checkpoint after observing its exact tip."""
        number = work.assignment.number
        task = self.engine.get(number)
        if (
            task.probe
            or task.state not in (State.LOST, State.EXPIRED)
            or task.recovered
            or task.recovery_digest != work.digest
            or self.engine.checkpoint(number) != work
        ):
            raise OSError("No matching selected checkpoint")
        try:
            self._deliver(work, final=False)
        except (InspectionUnavailable, GitUnavailable):
            raise OSError("Inspection unavailable") from None
        except (RepositoryDenied, BundleError) as error:
            _report(number, error)
            raise OSError("Checkpoint delivery blocked") from None

    def _observe(self, work: Work, final: bool) -> tuple[Target, tuple[Pull, ...]]:
        job = work.assignment
        base, head, pulls = self.policy.publication_head(
            self.app, job.repository, job.ref, final=final
        )
        if base.sha != job.base:
            raise RepositoryDenied("Default branch conflict")
        target = Target(job.repository, base.branch, base.sha, job.ref, head, work.tip)
        return target, pulls

    def _deliver(self, work: Work, *, final: bool) -> str | None:
        target, pulls = self._observe(work, final)
        verify(work, target.head)
        if target.head != work.tip:
            if pulls:
                raise RepositoryDenied("Conflicting pull")
            self.app.apply(target, work.data)
            target, pulls = self._confirm(target, work, final)
        if not final:
            if pulls:
                raise RepositoryDenied("Unexpected pull for checkpoint")
            return None
        if not pulls:
            self.app.apply(target, None)
            target, pulls = self._confirm(target, work, final)
            if not pulls:
                raise OSError("Draft not yet visible")
        return _url(target, pulls)

    def _confirm(
        self, previous: Target, work: Work, final: bool
    ) -> tuple[Target, tuple[Pull, ...]]:
        current, pulls = self._observe(work, final)
        if current.default != previous.default:
            raise RepositoryDenied("Default branch changed")
        if current.head != work.tip:
            raise OSError("Branch update unconfirmed")
        return current, pulls


def _report(number: int, error: RepositoryDenied | BundleError) -> None:
    """Refusal reasons are fixed core text, never transport or worker output."""
    level = logging.CRITICAL if isinstance(error, InstallationStop) else logging.ERROR
    logging.getLogger(__name__).log(
        level, "Publication refused for task %d: %s", number, error
    )


def _url(target: Target, pulls: tuple[Pull, ...]) -> str:
    pull = pulls[0]
    if (
        len(pulls) != 1
        or type(pull) is not Pull
        or type(pull.number) is not int
        or pull.number <= 0
        or pull.open is not True
        or pull.draft is not True
        or pull.head_repository != target.repository
        or pull.base_repository != target.repository
        or pull.ref != target.ref
        or pull.tip != target.tip
        or pull.base != target.default
    ):
        raise RepositoryDenied("Conflicting draft")
    return f"https://github.com/{target.repository}/pull/{pull.number}"
