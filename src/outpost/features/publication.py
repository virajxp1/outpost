"""Runner hooks for conditional branch delivery and verified draft publication."""

import logging
from dataclasses import dataclass, replace

from outpost.adapters.git import BundleError, GitUnavailable
from outpost.adapters.github import (
    GitHubApp,
    InspectionUnavailable,
    InstallationStop,
    Pull,
    RepositoryDenied,
    Target,
    TransportFault,
)
from outpost.features.ancestry import verify
from outpost.features.handoff import Work
from outpost.features.installation import Installation, InstallationHalted
from outpost.features.repositories import RepositoryPolicy
from outpost.features.tasks import TaskEngine
from outpost.kernel.tasks import State, TaskConflict

# With the retry schedule this spans about 8.5 minutes, so a short outage that
# surfaces as an unexpected type does not fail accepted work.
_MAX_FAULTS = 10
_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Publisher:
    engine: TaskEngine
    policy: RepositoryPolicy
    installation: Installation

    def continuation_base(self, number: int) -> str:
        task = self.engine.get(number)
        work = (
            self.engine.accepted_work(number)
            if task.state == State.SUCCEEDED
            else self.engine.checkpoint(number)
            if task.recovered and task.recovery_digest
            else None
        )
        if not work:
            raise TaskConflict("No published branch. Submit a new task.")
        job = work.assignment
        try:
            with self.installation.access() as app:
                base, head, pulls = self.policy.publication_head(
                    app,
                    job.repository,
                    job.ref,
                    final=True,
                    published=self.engine.published(job.repository),
                )
                if head is None:
                    raise TaskConflict("Branch no longer exists. Submit a new task.")
                if head != work.tip:
                    raise TaskConflict("Branch moved since the last accepted result")
                if base.sha != self.engine.get(job.root).base:
                    raise TaskConflict("Default branch moved. Submit a new task.")
                target = Target(
                    job.repository, base.branch, base.sha, job.ref, head, work.tip
                )
                if not _same_draft(
                    target, pulls, task.draft_url or task.expected_draft
                ):
                    raise TaskConflict("Draft was closed, marked ready or changed")
                return work.tip
        except (InspectionUnavailable, TransportFault):
            raise OSError("Inspection unavailable") from None
        except RepositoryDenied as error:
            raise TaskConflict(str(error)) from None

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
            return self._attempt(work, final=True)
        except (RepositoryDenied, BundleError) as error:
            _report(number, error)
            self.engine.retries.clear(number)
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
            self._attempt(work, final=False)
        except (RepositoryDenied, BundleError) as error:
            _report(number, error)
            raise OSError("Checkpoint delivery blocked") from None

    def _attempt(self, work: Work, *, final: bool) -> str | None:
        """Raise OSError to retry later. Every failure backs off."""
        number = work.assignment.number
        retries = self.engine.retries
        if not retries.due(number):
            raise OSError("Retry not due")
        try:
            with self.installation.access() as app:
                url = self._deliver(app, work, final=final)
        except TransportFault as error:
            faults = retries.failed(number, fault=True)
            _log.error(
                "Unexpected %s from the transport for task %d (%d so far)",
                error,
                number,
                faults,
            )
            if final and faults >= _MAX_FAULTS:
                raise RepositoryDenied("Repeated transport faults") from None
            raise OSError("Transport fault") from None
        except (InspectionUnavailable, InstallationHalted, GitUnavailable) as error:
            retries.failed(number)
            cause = type(error).__name__
            _log.warning("Delivery waiting for task %d: %s", number, cause)
            raise OSError("Installation or inspection unavailable") from None
        except (OSError, RepositoryDenied, BundleError):
            retries.failed(number)
            raise
        retries.clear(number)
        return url

    def _observe(
        self, app: GitHubApp, work: Work, final: bool
    ) -> tuple[Target, tuple[Pull, ...]]:
        job = work.assignment
        base, head, pulls = self.policy.publication_head(
            app,
            job.repository,
            job.ref,
            final=final,
            published=self.engine.published(job.repository),
        )
        if base.sha != self.engine.get(job.root).base:
            raise RepositoryDenied("Default branch conflict")
        target = Target(job.repository, base.branch, base.sha, job.ref, head, work.tip)
        if job.continued:
            if head not in (job.base, work.tip):
                raise RepositoryDenied("Missing or changed continuation branch")
            draft = self.engine.get(job.number).expected_draft
            if draft:
                if len(pulls) == 1 and {head, pulls[0].tip} == {job.base, work.tip}:
                    # After a push, either GitHub listing can lag the other.
                    raise OSError("Branch and draft not yet consistent")
                if not _same_draft(replace(target, tip=head), pulls, draft):
                    raise RepositoryDenied("Conflicting continuation draft")
                target = replace(target, draft=pulls[0])
        return target, pulls

    def _deliver(self, app: GitHubApp, work: Work, *, final: bool) -> str | None:
        target, pulls = self._observe(app, work, final)
        verify(work, target.head)
        if target.head != work.tip:
            if pulls and not target.draft:
                raise RepositoryDenied("Conflicting pull")
            app.apply(target, work.data)
            target, pulls = self._confirm(app, target, work, final)
        if not final:
            if pulls and not target.draft:
                raise RepositoryDenied("Unexpected pull for checkpoint")
            return None
        if not pulls:
            app.apply(target, None)
            target, pulls = self._confirm(app, target, work, final)
            if not pulls:
                raise OSError("Draft not yet visible")
        return _url(target, pulls)

    def _confirm(
        self, app: GitHubApp, previous: Target, work: Work, final: bool
    ) -> tuple[Target, tuple[Pull, ...]]:
        current, pulls = self._observe(app, work, final)
        if current.default != previous.default:
            raise RepositoryDenied("Default branch changed")
        if current.head != work.tip:
            raise OSError("Branch update unconfirmed")
        return current, pulls


def _report(number: int, error: RepositoryDenied | BundleError) -> None:
    """Refusal reasons are fixed core text, never transport or worker output."""
    level = logging.CRITICAL if isinstance(error, InstallationStop) else logging.ERROR
    _log.log(level, "Publication refused for task %d: %s", number, error)


def _same_draft(target: Target, pulls: tuple[Pull, ...], draft: str | None) -> bool:
    try:
        return (_url(target, pulls) if pulls else None) == draft
    except RepositoryDenied:
        return False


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
