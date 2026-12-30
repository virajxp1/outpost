"""Single core queue driver. All external effects use trusted, bounded adapters."""

import logging
from collections.abc import Callable, Sequence
from threading import Event, Lock
from typing import Protocol

from pydantic import SecretStr

from outpost.db.queue import Task
from outpost.features.handoff import Assignment, Work, assignment
from outpost.features.tasks import ReservationConflict, ReservationNotFound, TaskEngine
from outpost.kernel.tasks import State, TaskConflict, TaskRequest

_log = logging.getLogger(__name__)


class Compute(Protocol):
    """Use session ID as idempotency key. Raise OSError for retryable I/O."""

    @property
    def deadline_seconds(self) -> int | None: ...

    @property
    def checks(self) -> tuple[str, ...]:
        """The owner's commands that each worker runs before it sends a result."""
        ...

    def launch(
        self, assignment: Assignment, request: TaskRequest, token: SecretStr
    ) -> None:
        """Deliver token privately. Never log or persist it."""
        ...

    def exited(self, session_id: str) -> bool:
        """Return True only for a worker known to be gone. False if unsure."""
        ...

    def stop_calls(self, session_id: str) -> dict[int, int]:
        """Return only confirmed reservation costs in cents, replayable on retry."""
        ...

    def delete(self, session_id: str) -> None:
        """Ensure the resource is absent, including after ambiguous creation."""
        ...


class Backend(Compute, Protocol):
    """Compute plus delivery. The core supplies its own publisher for delivery."""

    def recover(self, work: Work) -> None:
        """Schedule core-held partial work without creating a draft."""
        ...

    def publish(self, work: Work) -> str | None:
        """Return a verified draft URL, or None for definitive failure."""
        ...


class Reconciler(Protocol):
    """Reconcile owned cloud machines at boot before dispatching new work."""

    def reconcile(self) -> bool:
        """Return True once cleanup is complete, False to retry next tick."""
        ...


class Runner:
    def __init__(
        self,
        engine: TaskEngine,
        backend: Backend,
        *,
        reconciler: Reconciler | None = None,
        after_sweep: Callable[[], None] | None = None,
    ) -> None:
        self.engine = engine
        self.backend = backend
        self._after_sweep = after_sweep
        self._lock = Lock()
        self._reconciler = reconciler
        engine.restart()
        # Persist recoverable checkpoint selection before reconciliation may
        # delete compute or consume the 60-second collection window.
        self._select_recoveries(engine.pending_exits())
        try:
            if reconciler is not None:
                self._try_reconcile()
        finally:
            engine.mark_serving()

    def run(self, stop: Event) -> None:
        while not stop.is_set():
            self.tick()
            stop.wait(1)

    def _try_reconcile(self) -> bool:
        if self._reconciler is None:
            return True
        try:
            return self._reconciler.reconcile()
        except OSError:
            _log.warning("Reconciliation pending")
            return False

    def tick(self) -> None:
        try:
            with self._lock:
                swept = bool(self.engine.sweep())
            if swept and self._after_sweep is not None:
                self._after_sweep()
            with self._lock:
                try:
                    self._failed_starts()
                    self._exits()
                    self.engine.heartbeat()
                    self._publish()
                    self.engine.heartbeat()
                    if self._reconciler is not None and not self._try_reconcile():
                        _log.warning("Reconciliation pending, dispatch deferred")
                        return
                    self.engine.heartbeat()
                    task: Task | None = None
                    try:
                        task = self.engine.claim(
                            managed=True,
                            deadline_seconds=self.backend.deadline_seconds,
                            checks=self.backend.checks,
                        )
                    except OSError:
                        _log.warning("Admission unavailable, retrying next tick")
                    if task is not None:
                        self._launch(task)
                        self._exits()
                finally:
                    self.engine.heartbeat()
        finally:
            if self._after_sweep is not None:
                self._after_sweep()

    def _launch(self, task: Task) -> None:
        job = assignment(task)
        assert job is not None
        try:
            token = self.engine.issue_token(task.number, job.session_id)
        except TaskConflict:
            return  # Cancelled or timed out after claim.
        try:
            with self.engine.blocking():
                self.backend.launch(job, task.request, token)
        except TaskConflict:
            _log.warning("Launch interrupted for task %d", task.number)
            self.engine.launch_failed(task.number, job.session_id)
        except OSError:
            _log.warning("Launch failed for task %d", task.number)
            self.engine.launch_failed(task.number, job.session_id)

    def _failed_starts(self) -> None:
        """Free the slot at once if a worker dies before it is ready.

        Leave a running session to the silence rule, which keeps its checkpoint.
        """
        for task in self.engine.starting():
            assert task.session_id is not None
            if (
                self.backend.exited(task.session_id)
                # It may have become ready before it exited.
                and self.engine.get(task.number).state == State.STARTING
            ):
                _log.warning("Worker exited before ready for task %d", task.number)
                self.engine.launch_failed(task.number, task.session_id)

    def _select_recoveries(self, exits: Sequence[Task]) -> dict[int, str]:
        # Pin every eligible digest before backend I/O can consume another
        # session's window. Keep only one bundle in memory at a time.
        selected: dict[int, str] = {}
        for task in exits:
            if task.state in (State.LOST, State.EXPIRED) and not task.recovered:
                try:
                    digest = self.engine.select_recovery(task.number)
                except (OSError, TaskConflict):
                    _log.warning("Checkpoint unavailable for task %d", task.number)
                    continue
                if digest is None:
                    self.engine.mark_recovered(task.number)
                else:
                    selected[task.number] = digest
        return selected

    def _exits(self) -> None:
        exits = self.engine.pending_exits()
        selected = self._select_recoveries(exits)
        for task in exits:
            if task.number in selected:
                self._deliver(task.number, selected[task.number])
            if not task.cleaned:
                self._cleanup(task)

    def _deliver(self, number: int, digest: str) -> None:
        with self.engine.blocking(), self.engine.continuation_lock:
            work = self.engine.checkpoint(number)
            if work is None or work.digest != digest:
                _log.warning("Selected checkpoint unavailable for task %d", number)
                return
            try:
                self.backend.recover(work)
            except OSError:
                _log.warning("Recovery pending for task %d", number)
                return
            self.engine.mark_recovered(number)

    def _cleanup(self, task: Task) -> None:
        assert task.session_id is not None
        try:
            try:
                with self.engine.blocking():
                    costs = self.backend.stop_calls(task.session_id)
                for reservation, cents in costs.items():
                    try:
                        self.engine.settle(reservation, cents, number=task.number)
                    except (ReservationNotFound, ReservationConflict, ValueError):
                        _log.error("Rejected settlement for task %d", task.number)
            finally:
                with self.engine.blocking():
                    self.backend.delete(task.session_id)
        except OSError:
            _log.warning("Cleanup pending for task %d", task.number)
            return
        self.engine.mark_cleaned(task.number)

    def _publish(self) -> None:
        for task in self.engine.pending_publications():
            work = self.engine.accepted_work(task.number)
            if work is None:
                continue
            try:
                with self.engine.blocking():
                    url = self.backend.publish(work)
            except OSError:
                _log.warning("Publication pending for task %d", task.number)
                continue
            try:
                self.engine.finish_publication(task.number, url)
            except (TaskConflict, ValueError):
                _log.error("Rejected publication result for task %d", task.number)
