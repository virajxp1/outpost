"""Runner hooks for conditional branch delivery and verified draft publication."""

import logging
from dataclasses import dataclass, replace

from outpost.adapters.git import BundleError, GitUnavailable
from outpost.adapters.github import (
    GitHubApp,
    HistoryTooLarge,
    InspectionUnavailable,
    InstallationStop,
    Pull,
    RepositoryDenied,
    RepositoryPaused,
    Target,
    TaskDenied,
    TransportFault,
)
from outpost.db.queue import Task
from outpost.features import ancestry
from outpost.features.handoff import Work
from outpost.features.index import continuation_artifact, saved_artifact
from outpost.features.installation import Installation, InstallationHalted
from outpost.features.repositories import RepositoryNotAllowed, RepositoryPolicy
from outpost.features.tasks import TaskEngine, next_step
from outpost.kernel.draft_text import PANEL_WARNING, UNPLACED, WARNING, section
from outpost.kernel.tasks import State, TaskConflict, TaskRefused, owner_reason

# With the retry schedule this spans about 8.5 minutes, so a short outage that
# surfaces as an unexpected type does not fail accepted work.
_MAX_FAULTS = 10
# GitHub can be slow for a while, which looks like a history that is too large.
_SLOW_SECONDS = 3600
# Finished work waits this long for a paused repository.
HOLD_SECONDS = 7 * 24 * 3600
UNREPORTED = "The worker did not report passed checks on this commit"
FOREIGN_REPOSITORY = "Repository is not the one this core serves"
_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Publisher:
    engine: TaskEngine
    policy: RepositoryPolicy
    installation: Installation

    def continuation_base(self, number: int) -> tuple[str, str | None]:
        """Return the verified tip and draft. Explain a refusal to the owner.

        TaskRefused refuses this request: the branch cannot be used, or the
        repository is paused. Any other TaskConflict may pass.
        """
        task = self.engine.get(number)
        work = self._finished_work(task)
        try:
            with self.installation.access() as app:
                target, pulls = self._read(app, work)
        except (InspectionUnavailable, TransportFault):
            raise OSError("Inspection unavailable") from None
        except RepositoryNotAllowed:
            raise TaskRefused(FOREIGN_REPOSITORY) from None
        except (RepositoryPaused, TaskDenied) as error:
            raise TaskRefused(owner_reason(str(error))) from None
        except RepositoryDenied as error:
            raise TaskConflict(str(error)) from None
        if target.head is None:
            raise TaskRefused("Branch does not exist. Submit a new task.")
        if task.parent_number and target.head == work.assignment.base:
            raise _unpublished(task)
        if target.head != work.tip:
            raise TaskRefused(f"Branch is not at the saved result of task {number}")
        # A failed delivery may have opened its draft without recording it.
        recorded = task.draft_url or task.expected_draft
        try:
            draft = _url(target, pulls) if pulls else None
            if recorded and draft != recorded:
                raise RepositoryDenied("Conflicting draft")
        except RepositoryDenied:
            raise TaskRefused(
                f"Draft of task {number} was closed, merged or changed"
            ) from None
        return work.tip, draft

    def _finished_work(self, task: Task) -> Work:
        # Diagnose damaged files before reporting that recovery or shipping is pending.
        source = saved_artifact(task)
        work = (
            self.engine.saved_work(task.number, final=source)
            if source is not None
            else None
        )
        if continuation_artifact(task) is None or work is None:
            raise _unpublished(task)
        return work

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
            self.engine.refuse_publication(number, owner_reason(str(error)))
            return None

    def recover(self, work: Work) -> None:
        """Return once the pinned checkpoint is delivered or refused for good."""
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
            if isinstance(error, InstallationStop):
                raise OSError("GitHub access stopped") from None
            self.engine.retries.clear(number)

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
            faults = retries.failed(number, "fault")
            _log.error(
                "Unexpected %s from the transport for task %d (%d so far)",
                error,
                number,
                faults,
            )
            if final and faults >= _MAX_FAULTS:
                raise RepositoryDenied("Repeated transport faults") from None
            raise OSError("Transport fault") from None
        except HistoryTooLarge as error:
            tries = retries.failed(number, "history")
            _log.warning("Task %d: %s (%d so far)", number, error.reason, tries)
            lasted = retries.lasted(number, "history")
            if tries >= _MAX_FAULTS and lasted >= _SLOW_SECONDS:
                raise TaskDenied(error.reason) from None
            raise OSError("History not downloaded") from None
        except (InspectionUnavailable, InstallationHalted, GitUnavailable) as error:
            retries.failed(number)
            cause = type(error).__name__
            _log.warning("Delivery waiting for task %d: %s", number, cause)
            raise OSError("Installation or inspection unavailable") from None
        except RepositoryPaused as error:
            retries.failed(number)
            if self.engine.held_seconds(number) >= HOLD_SECONDS:
                raise TaskDenied(
                    f"Not delivered within seven days. {error.reason}"
                ) from None
            _log.warning("Holding the work of task %d. %s", number, error)
            raise OSError("Repository paused") from None
        except (OSError, RepositoryDenied, BundleError):
            retries.failed(number)
            raise
        retries.clear(number)
        return url

    def _read(self, app: GitHubApp, work: Work) -> tuple[Target, tuple[Pull, ...]]:
        job = work.assignment
        live, pulls = self.policy.publication_head(app, job.repository, job.ref)
        root = self.engine.assignment(job.root)
        if root is None:
            raise TaskDenied("The first task of this branch has no base")
        target = Target(
            job.repository, live.default, root.base, job.ref, live.head, work.tip
        )
        return target, pulls

    def _observe(self, app: GitHubApp, work: Work) -> tuple[Target, tuple[Pull, ...]]:
        target, pulls = self._read(app, work)
        job, head = work.assignment, target.head
        if job.continued:
            if head not in (job.base, work.tip):
                raise RepositoryDenied("Missing or changed continuation branch")
            draft = self.engine.get(job.number).expected_draft
            if draft:
                if (
                    pulls
                    and {head, pulls[0].tip} == {job.base, work.tip}
                    and _same_draft(replace(target, tip=pulls[0].tip), pulls, draft)
                ):
                    # After a push, either GitHub listing can lag the other.
                    raise OSError("Branch and draft not yet consistent")
                if not _same_draft(replace(target, tip=head), pulls, draft):
                    raise RepositoryDenied("Conflicting continuation draft")
                target = replace(target, draft=pulls[0])
        return target, pulls

    def _deliver(self, app: GitHubApp, work: Work, *, final: bool) -> str | None:
        if not self.engine.get(work.assignment.number).publishable(work.tip):
            raise TaskDenied(UNREPORTED)
        target, pulls = self._observe(app, work)
        ancestry.verify(work, target.head)
        if target.head != work.tip:
            if pulls and not target.draft:
                raise RepositoryDenied("Conflicting pull")
            app.apply(target, work.data)
            target, pulls = self._confirm(app, target, work)
        if not final:
            if pulls and not target.draft:
                raise RepositoryDenied("Unexpected pull for checkpoint")
            self._describe(app, target, work)
            return None
        if not pulls:
            app.apply(replace(target, text=self._text(work, target)), None)
            target, pulls = self._confirm(app, target, work)
            if not pulls:
                raise OSError("Draft not yet visible")
        elif target.draft:
            self._describe(app, target, work)
        return _url(target, pulls)

    def _text(self, work: Work, target: Target) -> str | None:
        """Describe the whole branch, since that is what the owner merges."""
        task = self.engine.get(work.assignment.number)
        if not task.checks or task.checked_tip is None:
            return None
        return section(
            task.checks, task.checked_tip, ancestry.changed(work, target.base)
        )

    def _describe(self, app: GitHubApp, target: Target, work: Work) -> None:
        """Bring the text of an earlier draft up to date with its new commit.

        A recovered first task has no draft, so only the panel can warn.
        """
        text = self._text(work, target)
        if text is None:
            return
        if target.draft:
            if app.describe(replace(target, text=text)):
                return
            self.engine.note(work.assignment.number, UNPLACED)
        if WARNING in text:
            self.engine.note(work.assignment.number, PANEL_WARNING)

    def _confirm(
        self, app: GitHubApp, previous: Target, work: Work
    ) -> tuple[Target, tuple[Pull, ...]]:
        current, pulls = self._observe(app, work)
        if current.default != previous.default:
            raise RepositoryPaused("The default branch changed")
        if current.head != work.tip:
            raise OSError("Branch update unconfirmed")
        return current, pulls


def _report(number: int, error: RepositoryDenied | BundleError) -> None:
    """Refusal reasons are fixed core text, never transport or worker output."""
    level = logging.CRITICAL if isinstance(error, InstallationStop) else logging.ERROR
    _log.log(level, "Publication refused for task %d: %s", number, error)


def _unpublished(task: Task) -> TaskRefused:
    cause = "Nothing published" if task.parent_number else "No published branch"
    return TaskRefused(f"{cause}. {next_step(task)}")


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
