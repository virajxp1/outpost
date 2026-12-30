"""Trusted core operations on the local task queue."""

import json
import logging
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import partial
from io import BytesIO, FileIO
from math import floor
from pathlib import Path
from threading import Event as ThreadEvent
from threading import Lock, Thread, get_ident
from time import time
from uuid import uuid4

from pydantic import SecretStr
from sqlalchemy import ColumnElement
from sqlmodel import Session, col, func, select, update

from outpost.adapters.git import ChangeRefused
from outpost.db.queue import (
    Artifact,
    CoreLiveness,
    Event,
    LaunchIntent,
    Queue,
    Reservation,
    Task,
)
from outpost.features import delivery, events, handoff, index, sessions
from outpost.features.retries import Retries
from outpost.features.sessions import SessionDenied
from outpost.kernel.compute import (
    MAX_DEADLINE_SECONDS,
    ComputeError,
    machine_name,
    require_installation_id,
)
from outpost.kernel.redaction import redact
from outpost.kernel.spending import SpendingLimits
from outpost.kernel.tasks import (
    ACTIVE_STATES,
    FINAL,
    MAX_INT32,
    MAX_ROWID,
    Signal,
    State,
    TaskConflict,
    TaskRefused,
    TaskRequest,
    TaskView,
    accepts_files,
    can_transition,
    check_transition,
    is_draft_url,
    owner_reason,
    timeout,
    within,
)
from outpost.kernel.text import continuation_prompt, task_name
from outpost.kernel.validation import SHA1_ID

_CLOCK_BACKSTEP = 5.0
# With the retry schedule this spans at least 15 seconds, so one late GitHub
# listing does not end a task.
_MAX_REFUSALS = 5
_log = logging.getLogger(__name__)


class TaskNotFound(Exception):
    """The task number does not exist in this queue."""


class ReservationNotFound(Exception):
    """The reservation ID does not exist in this queue."""


class ReservationConflict(Exception):
    """The reservation was already settled with a different cost."""


def _valid_rowid(value: int) -> bool:
    return within(value, 1, MAX_ROWID)


def _get(db: Session, number: int) -> Task:
    if not _valid_rowid(number):
        raise TaskNotFound
    task = db.get(Task, number)
    if task is None:
        raise TaskNotFound
    return task


_CONTACT = (Signal.HEARTBEAT, Signal.READY)
_TARGET = {
    Signal.READY: State.RUNNING,
    Signal.WORK_ACCEPTED: State.SHIPPING,
    Signal.FAILURE: State.FAILED,
}


def _active_session(
    db: Session, number: int, session_id: str, *, managed: bool = False
) -> Task:
    task = _get(db, number)
    if (
        task.state not in ACTIVE_STATES
        or task.session_id != session_id
        or (managed and not task.managed)
    ):
        raise TaskConflict(
            "no active managed session" if managed else "inactive or mismatched session"
        )
    return task


def _worker_session(db: Session, number: int, session_id: str, token: str) -> Task:
    try:
        task = _active_session(db, number, session_id)
    except (TaskNotFound, TaskConflict):
        raise SessionDenied from None
    sessions.verify(db, number, token)
    return task


def _due(task: Task, now: float) -> State | None:
    assert task.claimed_at is not None
    return timeout(
        task.state,
        now,
        task.claimed_at,
        task.request.time_limit_seconds + task.extra_seconds,
        task.last_contact,
        task.restarted_at,
        task.startup_grace,
    )


def _expire_due(db: Session, task: Task, now: float) -> bool:
    due = _due(task, now)
    if due is None:
        return False
    _transition(db, task, due, now)
    return True


def _transition(
    db: Session,
    task: Task,
    state: State,
    now: float,
    draft_url: str | None = None,
    reason: str | None = None,
) -> Task:
    check_transition(task.state, state)
    if task.state in ACTIVE_STATES and state not in ACTIVE_STATES:
        sessions.revoke(db, task.number)
    change = update(Task).where(
        col(Task.number) == task.number, col(Task.state) == task.state
    )
    if state == State.STARTING:
        change = change.values(session_id=uuid4().hex, claimed_at=now)
    elif state == State.SUCCEEDED:
        change = change.values(draft_url=draft_url)
    if state in FINAL and task.origin:
        change = change.values(delivery_id=uuid4().hex)
    if db.exec(change.values(state=state)).rowcount != 1:
        raise TaskConflict("task changed")
    db.add(Event(number=task.number, state=state, at=now, log=reason))
    db.refresh(task)
    return task


def _report_floor(task: Task, *, include_contact: bool) -> float:
    floors = (
        task.claimed_at,
        task.restarted_at,
        task.last_contact if include_contact else None,
    )
    return max(t for t in floors if t is not None)


def _apply_signal(
    db: Session, task: Task, signal: Signal, now: float, observed_at: float | None
) -> Task:
    received = now if observed_at is None else observed_at
    contact = signal in _CONTACT
    latest = _report_floor(task, include_contact=contact)
    if not latest <= received <= now:
        raise TaskConflict("stale or future session report")
    due = _due(task, now)
    if due is not None:
        return _transition(db, task, due, now)
    if contact:
        task.last_contact = received
    # A repeated READY is a delivery retry, not a new transition.
    if signal == Signal.HEARTBEAT or (
        signal == Signal.READY and task.state == State.RUNNING
    ):
        return task
    return _transition(db, task, _TARGET[signal], now)


def _total_cents(db: Session, *where: ColumnElement[bool]) -> int:
    # An unsettled reservation keeps counting at its reserved amount.
    return db.exec(select(index.charges()).where(*where)).one()


def _day(at: float) -> str:
    # datetime rounds fractional seconds to microseconds, possibly into tomorrow.
    return datetime.fromtimestamp(floor(at), UTC).date().isoformat()


def _on_day(at: float) -> ColumnElement[bool]:
    return col(Reservation.day) == _day(at)


def _day_spent(db: Session, budget: int, now: float) -> bool:
    return _total_cents(db, _on_day(now)) >= budget


def _daily_budget(db: Session) -> int | None:
    """Read inside each transaction so every process sees the owner's change."""
    return db.connection().exec_driver_sql("SELECT daily_cents FROM budget").scalar()


def _reservation_budget(db: Session) -> int:
    budget = _daily_budget(db)
    if budget is None:
        raise ValueError("reserve requires a daily budget")
    return budget


def _reserve(
    db: Session,
    task: Task,
    cents: int,
    budget: int,
    now: float,
    limits: SpendingLimits | None = None,
) -> int | None:
    number = task.number
    if _expire_due(db, task, now):
        return None
    allowed = task.request.budget_cents
    spent = False
    if limits is not None:
        allowed = min(allowed, limits.task_cents)
        budget = min(budget, limits.daily_cents)
        # Every reservation is a call that may have been sent, even if its reply
        # was lost.
        calls = select(func.count(col(Reservation.id))).where(
            Reservation.number == number
        )
        spent = db.exec(calls).one() >= limits.calls
    if (
        spent
        or _total_cents(db, col(Reservation.number) == number) + cents > allowed
        or _total_cents(db, _on_day(now)) + cents > budget
    ):
        _transition(db, task, State.EXPIRED, now)
        return None
    reservation = Reservation(number=number, cents=cents, day=_day(now))
    db.add(reservation)
    db.flush()
    return reservation.id


def _ledger(db: Session, repository: str) -> dict[str, tuple[str, ...]]:
    rows = db.exec(
        select(Task, Artifact)
        .where(
            Artifact.number == Task.number,
            ~col(Task.probe),
            col(Artifact.final) | (col(Artifact.digest) == col(Task.recovery_digest)),
        )
        .order_by(col(Task.number))
    ).all()
    return {
        assigned.ref: (assigned.base, artifact.tip)
        if task.parent_number
        else (artifact.tip,)
        for task, artifact in rows
        if (assigned := handoff.assignment(task)) is not None
        and assigned.repository == repository
    }


def _released(
    db: Session, parent: Task, damaged: Callable[[Session, Task], bool]
) -> list[Task]:
    """Return later attempts whose damaged checkpoint no longer holds the branch.

    Refuse while any other may still move, or has moved, the branch.
    """
    root = parent.root_number or parent.number
    later = db.exec(
        select(Task)
        .where(
            Task.root_number == root,
            col(Task.number) > parent.number,
            index.holds_branch(),
        )
        .order_by(col(Task.number).desc())
    )
    released: list[Task] = []
    for task in later:
        if not (task.recovery_digest and damaged(db, task)):
            raise TaskConflict(f"Branch already continued by task {task.number}")
        released.append(task)
    if released:
        # A tip outside the PUB-4 ledger is drift, so nothing may build on it.
        saved = _saved(db, parent, final=index.saved_artifact(parent) is True)
        ledger = _ledger(db, parent.request.repository)
        if not saved or saved[1].tip not in ledger.get(saved[0].ref, ()):
            raise TaskConflict(
                f"Branch moved past task {parent.number}. Submit a new task."
            )
    return released


def _headroom(task: Task) -> int:
    return max(
        0,
        (task.deadline_seconds or 0)
        - task.request.time_limit_seconds
        - task.extra_seconds,
    )


def _extendable(task: Task, now: float) -> bool:
    return (
        task.state in ACTIVE_STATES and _report_floor(task, include_contact=True) <= now
    )


def _actions(
    task: Task, room: int, possible: bool, final: bool, checkpoint: bool
) -> list[str]:
    actions: list[str] = []
    if task.state == State.CANCELLED or can_transition(task.state, State.CANCELLED):
        actions.append("cancel")
    if room:
        actions.append("extend")
    if accepts_files(task.state):
        actions.append("upload")
    if possible and handoff.assignment(task):
        try:
            source = index.continuation_artifact(task)
        except TaskConflict:
            source = None
        if (source is True and final) or (source is False and checkpoint):
            actions.append("continue")
    if task.draft_url:
        actions.append("open_draft")
    return actions


def _saved(
    db: Session, task: Task, *, final: bool
) -> tuple[handoff.Assignment, Artifact] | None:
    assigned = handoff.assignment(task)
    record = db.get(Artifact, (task.number, final))
    return (assigned, record) if assigned and record else None


def next_step(task: Task, *, damaged: bool = False) -> str:
    """What the owner can do when this task cannot be continued."""
    pinned = task.recovery_digest is not None
    held = index.task_holds_branch(task) and not (pinned and damaged)
    if task.parent_number and not held:
        return f"Continue task {task.parent_number} instead or submit a new task."
    if task.parent_number and damaged and task.state in (State.LOST, State.EXPIRED):
        parent = task.parent_number
        return f"Continue task {parent} after recovery ends or submit a new task."
    return "Submit a new task."


def _shipped(db: Session, number: int) -> bool:
    shipping = select(Event).where(
        Event.number == number, Event.state == State.SHIPPING
    )
    return db.exec(shipping).first() is not None


class TaskEngine:
    def __init__(
        self,
        path: Path,
        *,
        capacity: int | None = None,
        clock: Callable[[], float] = time,
        create: bool = True,
        continue_base: Callable[[int], tuple[str, str | None]] | None = None,
        admit: Callable[[TaskRequest], str | None] | None = None,
    ) -> None:
        """With create=False, open only an existing Outpost database."""
        self._queue = Queue(path, capacity, create=create)
        self.inbox = delivery.Inbox(self._queue)
        self._capacity = capacity
        self._clock = clock
        self._admit = admit
        self._continue_base = continue_base
        self.retries = Retries(clock)
        self._damage_hints = handoff.DamageHints()
        # Serialize checkpoint delivery with owner verification and submission.
        self.continuation_lock = Lock()
        self._block_lock = Lock()
        self._block_depth: dict[int, int] = {}
        self._block_heartbeat: tuple[ThreadEvent, Thread] | None = None

    def submit_probe(self, request: TaskRequest) -> Task:
        """A disposable fixture is never eligible for ordinary dispatch."""
        return self._submit(request, probe=True)

    def assignment(self, number: int) -> handoff.Assignment | None:
        return handoff.assignment(self.get(number))

    def submit(
        self,
        request: TaskRequest,
        *,
        origin: str = "local",
        unique_prefix: str | None = None,
    ) -> Task:
        return self._submit(
            request, probe=False, origin=origin, unique_prefix=unique_prefix
        )

    def continue_task(
        self, number: int, request: TaskRequest, *, context: str, origin: str = "local"
    ) -> Task:
        parent = self.get(number)
        request = TaskRequest.model_validate(request)
        if parent.request.repository != request.repository or not context.strip():
            raise TaskConflict("Require matching repository and approved context")
        if not self._continue_base:
            raise TaskConflict("Cannot verify branch")
        combined = TaskRequest.model_validate(
            {
                **request.model_dump(),
                "prompt": continuation_prompt(context, request.prompt),
            }
        )
        with self.continuation_lock:
            _, draft = self._continue_base(number)
            return self._submit(
                combined, probe=False, origin=origin, parent_number=number, draft=draft
            )

    def _submit(
        self,
        request: TaskRequest,
        *,
        probe: bool,
        origin: str | None = None,
        parent_number: int | None = None,
        draft: str | None = None,
        unique_prefix: str | None = None,
    ) -> Task:
        request = TaskRequest.model_validate(request)
        with self._queue.write() as db:
            if unique_prefix:
                if not origin or not origin.startswith(unique_prefix):
                    raise ValueError("invalid origin")
                existing = db.exec(
                    select(Task).where(
                        col(Task.origin).startswith(unique_prefix, autoescape=True)
                    )
                ).first()
                if existing:
                    return existing
            task = Task(
                origin=origin,
                request_json=request.model_dump_json(),
                state=State.QUEUED,
                probe=probe,
            )
            if parent_number is not None:
                parent = _get(db, parent_number)
                if _day_spent(db, _daily_budget(db) or 0, self._clock()):
                    raise TaskConflict("No daily budget remaining")
                root = parent.root_number or parent.number
                for lost in _released(db, parent, self._damaged):
                    # Give up delivery. Keep the digest as evidence of a prior push.
                    lost.recovered = True
                task.parent_number = parent.number
                task.root_number = root
                task.expected_draft = draft
            db.add(task)
            db.flush()
            db.add(Event(number=task.number, state=task.state, at=self._clock()))
            return task

    def get(self, number: int) -> Task:
        with Session(self._queue.engine) as db:
            return _get(db, number)

    def view(self, number: int) -> TaskView:
        """The owner's view, with the reason if the core refused to start it."""
        with Session(self._queue.engine) as db:
            if not _valid_rowid(number):
                raise TaskNotFound
            # One statement, so the reason always belongs to the state.
            reason = events.refusal(col(Task.number)).correlate(Task).scalar_subquery()
            row = db.exec(select(Task, reason).where(Task.number == number)).first()
            if row is None:
                raise TaskNotFound
            task, refusal = row
            return task.view.model_copy(update={"reason": refusal})

    def history(self, number: int) -> Sequence[Event]:
        with Session(self._queue.engine) as db:
            _get(db, number)
            return db.exec(
                select(Event)
                .where(
                    Event.number == number,
                    # Workers log only while active. A refusal is a transition.
                    col(Event.log).is_(None) | (col(Event.state) == State.FAILED),
                    col(Event.added_seconds).is_(None),
                )
                .order_by(col(Event.sequence))
            ).all()

    def updates(self, number: int, after: int) -> tuple[list[Event], int]:
        with self._queue.write() as db:
            _get(db, number)
            return events.replay(db, number, after), _total_cents(
                db, col(Reservation.number) == number
            )

    def worker_log(
        self, number: int, session_id: str, token: str, data: bytes
    ) -> State:
        with self._queue.write() as db:
            task = _worker_session(db, number, session_id, token)
            now = self._clock()
            if not _expire_due(db, task, now):
                events.record(db, task, now, data)
                return task.state
        raise SessionDenied

    def note(self, number: int, text: str) -> None:
        """Show the owner a fixed text about finished work. Repeats do nothing."""
        with self._queue.write() as db:
            events.note(db, _get(db, number), self._clock(), text)

    def _candidate(self, db: Session, now: float) -> Task | None:
        if self._capacity is None:
            raise ValueError("claim requires a configured capacity")
        budget = _daily_budget(db)
        if budget is None:
            raise ValueError("claim requires a daily budget")
        occupied = col(Task.state).in_(ACTIVE_STATES)
        occupied |= col(Task.managed) & ~col(Task.cleaned)
        active = select(func.count()).select_from(Task).where(occupied)
        if db.exec(active).one() >= self._capacity or _day_spent(db, budget, now):
            return None
        return db.exec(
            select(Task)
            .where(Task.state == State.QUEUED)
            .order_by(col(Task.number))
            .limit(1)
        ).first()

    def _resolve_base(self, candidate: Task) -> str | None:
        if candidate.parent_number:
            if not self._continue_base:
                return None
            base, draft = self._continue_base(candidate.parent_number)
            if draft != candidate.expected_draft:
                raise TaskRefused("Draft changed since the request")
            return base
        assert self._admit
        return self._admit(candidate.request)

    def _admitted_base(self, candidate: Task) -> str | None:
        """Pace retries. End the task only once a refusal of it is confirmed."""
        try:
            with self.blocking():
                base = self._resolve_base(candidate)
        except OSError:
            self.retries.failed(candidate.number)
            raise
        except TaskConflict as error:
            refused = isinstance(error, TaskRefused)
            if refused:
                # Outages must not slow the confirmation.
                self.retries.forgive(candidate.number)
            kind = "refusal" if refused else None
            refusals = self.retries.failed(candidate.number, kind)
            if refused and refusals >= _MAX_REFUSALS:
                self._refuse(candidate, str(error))
                return None
            _log.warning("Task %d is waiting: %s", candidate.number, error)
            return None
        self.retries.clear(candidate.number)
        return base

    def _refuse(self, candidate: Task, reason: str) -> None:
        """End a task that cannot start, so it does not block the queue."""
        with self._queue.write() as db:
            task = _get(db, candidate.number)
            if (
                task.state != State.QUEUED
                or task.request_json != candidate.request_json
            ):
                return
            _transition(db, task, State.FAILED, self._clock(), reason=reason)
        self.retries.clear(candidate.number)
        _log.error("Task %d refused: %s", candidate.number, reason)

    def claim(
        self,
        *,
        probe: bool = False,
        managed: bool = False,
        deadline_seconds: int | None = None,
        checks: tuple[str, ...] = (),
    ) -> Task | None:
        """Resolve a fresh base outside the lock. Never transfer it to another job."""
        with self._queue.write() as db:
            candidate = self._candidate(db, self._clock())
            if candidate is None or candidate.probe != probe:
                return None
            # Both checkpoint and final validation require a supported Git root.
            if not within(candidate.number, 1, MAX_INT32 - 1):
                return None
            if probe:
                return _transition(db, candidate, State.STARTING, self._clock())
        if self._admit is None or not self.retries.due(candidate.number):
            return None
        base = self._admitted_base(candidate)
        if type(base) is not str or not SHA1_ID.fullmatch(base):
            return None
        with self._queue.write() as db:
            now = self._clock()
            task = self._candidate(db, now)
            if (
                task is None
                or task.probe
                or task.number != candidate.number
                or task.request_json != candidate.request_json
            ):
                return None
            task.managed = managed
            if managed and within(deadline_seconds, 1, MAX_DEADLINE_SECONDS):
                task.deadline_seconds = deadline_seconds
            task.base = base
            # The owner can change the settings while finished work waits.
            task.checks_json = json.dumps(checks) if checks else None
            return _transition(db, task, State.STARTING, now)

    def extend(self, number: int, seconds: int) -> Task:
        """Keep the original request and machine deadline fixed across restarts."""
        if not within(seconds, 1, MAX_INT32):
            raise ValueError("invalid extension")
        with self._queue.write() as db:
            task = _get(db, number)
            now = self._clock()
            if not _extendable(task, now):
                raise TaskConflict("no active task at this time")
            if not _expire_due(db, task, now):
                if seconds > _headroom(task):
                    raise TaskConflict("machine deadline unavailable or exceeded")
                task.extra_seconds += seconds
                db.add(
                    Event(
                        number=number, state=task.state, at=now, added_seconds=seconds
                    )
                )
                return task
        # Commit timeout and revocation before reporting the conflict.
        raise TaskConflict("task timed out")

    def cancel(self, number: int) -> Task:
        with self._queue.write() as db:
            task = _get(db, number)
            if task.state == State.CANCELLED:
                return task
            return _transition(db, task, State.CANCELLED, self._clock())

    def signal(
        self,
        number: int,
        session_id: str,
        signal: Signal,
        *,
        observed_at: float | None = None,
    ) -> Task:
        """Apply a trusted report. A due timeout wins over a late report."""
        with self._queue.write() as db:
            task = _active_session(db, number, session_id)
            if signal == Signal.WORK_ACCEPTED and (
                not task.probe or task.base is not None
            ):
                raise TaskConflict("use accept_work for assigned sessions")
            # Read the clock under the writer lock so a report that waited
            # behind another writer is never older than what that writer saved.
            now = self._clock()
            return _apply_signal(db, task, signal, now, observed_at)

    def launch_failed(self, number: int, session_id: str) -> None:
        """Close an ambiguous launch even if the clock regressed during I/O."""
        with self._queue.write() as db:
            task = _get(db, number)
            if task.session_id != session_id or task.state not in ACTIVE_STATES:
                return
            now = max(self._clock(), _report_floor(task, include_contact=True))
            _transition(db, task, _due(task, now) or State.FAILED, now)

    def issue_token(self, number: int, session_id: str) -> SecretStr:
        """Trusted bootstrap. Each successful issue replaces the previous token."""
        with self._queue.write() as db:
            task = _active_session(db, number, session_id)
            if not _expire_due(db, task, self._clock()):
                return sessions.issue(db, number)
        # Commit timeout and revocation before reporting the refusal.
        raise TaskConflict("session timed out")

    def revoke_token(self, number: int, session_id: str) -> None:
        """Withdraw access without cancelling the task."""
        with self._queue.write() as db:
            _active_session(db, number, session_id)
            sessions.revoke(db, number)

    def worker_contact(
        self, number: int, session_id: str, token: str, signal: Signal
    ) -> State:
        """Only the worker's own heartbeat and readiness may enter here."""
        if type(signal) is not Signal or signal not in _CONTACT:
            raise SessionDenied
        with self._queue.write() as db:
            task = _worker_session(db, number, session_id, token)
            try:
                state = _apply_signal(db, task, signal, self._clock(), None).state
            except TaskConflict:
                raise SessionDenied from None
            if state in ACTIVE_STATES:
                return state
        # A valid but late request closed the task. Do not roll that back.
        raise SessionDenied

    def reserve(self, number: int, session_id: str, cents: int) -> int | None:
        """Reserve model cost before forwarding a request.

        Return the reservation ID. Return None after closing the task, either
        because a timeout is due or because the cost does not fit the task or
        UTC day budget, which expires it.
        """
        if not within(cents, 1, MAX_INT32):
            raise ValueError("invalid cents")
        with self._queue.write() as db:
            budget = _reservation_budget(db)
            task = _active_session(db, number, session_id)
            return _reserve(db, task, cents, budget, self._clock())

    @contextmanager
    def file_access(
        self, number: int | None, worker: tuple[str, str] | None = None
    ) -> Generator[tuple[Session, Task | None, float], None, None]:
        """Serialize file access with cancellation, expiry and quota changes."""
        with self._queue.write() as db:
            now = self._clock()
            if worker is None:
                yield db, None if number is None else _get(db, number), now
                return
            assert number is not None
            task = _worker_session(db, number, *worker)
            if not _expire_due(db, task, now):
                yield db, task, now
                return
        raise SessionDenied

    @contextmanager
    def activity_access(
        self, number: int, worker: tuple[str, str]
    ) -> Generator[Session, None, None]:
        """Do not advance timeouts or renew contact for optional reports."""
        with self._queue.write() as db:
            task = _worker_session(db, number, *worker)
            if _due(task, self._clock()) is not None:
                raise SessionDenied
            yield db

    def check_worker(self, number: int, session_id: str, token: str) -> None:
        """Check access at this instant. Mutations must verify it again."""
        with self.file_access(number, (session_id, token)):
            pass

    def reserve_for_worker(
        self,
        number: int,
        session_id: str,
        token: str,
        cents: int,
        limits: SpendingLimits | None = None,
    ) -> int | None:
        """The core supplies the estimate. Recheck authority at the write."""
        if not within(cents, 1, MAX_INT32):
            raise ValueError("invalid cents")
        with self._queue.write() as db:
            task = _worker_session(db, number, session_id, token)
            budget = _reservation_budget(db)
            return _reserve(db, task, cents, budget, self._clock(), limits)

    def settle(
        self, reservation_id: int, cents: int, *, number: int | None = None
    ) -> None:
        """Record reported cost, even after the task closes."""
        if not within(cents, 0, MAX_INT32):
            raise ValueError("invalid cents")
        with self._queue.write() as db:
            reservation = (
                db.get(Reservation, reservation_id)
                if _valid_rowid(reservation_id)
                else None
            )
            if reservation is None or (
                number is not None and number != reservation.number
            ):
                raise ReservationNotFound
            if reservation.settled_cents not in (None, cents):
                raise ReservationConflict("reservation already settled")
            reservation.settled_cents = cents

    def spent(self, number: int) -> int:
        with Session(self._queue.engine) as db:
            _get(db, number)
            return _total_cents(db, col(Reservation.number) == number)

    def reservations(self, number: int) -> tuple[int, int]:
        """Return settled and unsettled reservation counts for one task."""
        with Session(self._queue.engine) as db:
            _get(db, number)
            rows = db.exec(
                select(Reservation).where(col(Reservation.number) == number)
            ).all()
        settled = sum(1 for row in rows if row.settled_cents is not None)
        return settled, len(rows) - settled

    def last_number(self) -> int:
        """Highest task number, or zero for an empty queue."""
        with Session(self._queue.engine) as db:
            value = db.exec(select(func.max(Task.number))).one()
        return int(value or 0)

    def spent_today(self) -> int:
        with Session(self._queue.engine) as db:
            return _total_cents(db, _on_day(self._clock()))

    def _damaged(self, db: Session, task: Task, *, hint: bool = False) -> bool:
        """True only if the pinned checkpoint is gone for good, not just unreadable.

        A hint reads an unchanged file only once.
        """
        damaged = self._damage_hints.damaged if hint else handoff.damaged
        saved = _saved(db, task, final=False)
        try:
            return saved is not None and damaged(self._queue.work, *saved)
        except OSError:
            return False

    def _branch_is_free(self, db: Session, task: Task) -> bool:
        """Answer as the write would. Read files only if a checkpoint decides."""
        try:
            _released(db, task, partial(self._damaged, hint=True))
        except TaskConflict:
            return False
        return True

    def task_page(
        self, before: int | None, limit: int, repository: str
    ) -> dict[str, object]:
        now = self._clock()
        with Session(self._queue.engine) as db:
            rows = index.page(db, _day(now), now, before, limit)
            held = {
                task.number
                for task, *_, possible, pinned in rows[:limit]
                if possible and pinned and not self._branch_is_free(db, task)
            }
        tasks: list[dict[str, object]] = []
        for (
            task,
            created,
            last,
            stop,
            log,
            spent,
            final,
            checkpoint,
            possible,
            _,
        ) in rows[:limit]:
            room = (
                _headroom(task)
                if _extendable(task, now) and _due(task, now) is None
                else 0
            )
            elapsed = 0 if task.claimed_at is None else max(0, stop - task.claimed_at)
            view = task.view.model_copy(
                update={"reason": log if task.state == State.FAILED else None}
            )
            tasks.append(
                dict(
                    **view.model_dump(),
                    name=task_name(
                        task.request.prompt, continued=task.parent_number is not None
                    ),
                    created_at=created,
                    ended_at=last if task.state in FINAL else None,
                    elapsed_seconds=elapsed,
                    activity=log or task.state.value,
                    spent_cents=spent,
                    time_limit_seconds=task.request.time_limit_seconds
                    + task.extra_seconds,
                    budget_cents=task.request.budget_cents,
                    extension_seconds=room,
                    root_branch=f"outpost/{task.root_number or task.number}",
                    parent_number=task.parent_number,
                    actions=_actions(
                        task,
                        room,
                        possible
                        and task.number not in held
                        and view.repository == repository,
                        final,
                        checkpoint,
                    ),
                )
            )
        return dict(
            tasks=tasks,
            next_before=tasks[-1]["number"] if len(rows) > limit else None,
            continue_requires_live_check=True,
        )

    def today(self) -> tuple[str, int | None, int]:
        with self._queue.write() as db:
            now = self._clock()
            return _day(now), _daily_budget(db), _total_cents(db, _on_day(now))

    def daily_usage(self) -> tuple[int | None, int]:
        """Read the limit and today's charges in one consistent snapshot."""
        _, limit, used = self.today()
        return limit, used

    def set_daily_budget(self, cents: int) -> None:
        """Owner operation. The new limit applies to the current UTC day."""
        if not within(cents, 1, MAX_INT32):
            raise ValueError("invalid daily budget")
        with self._queue.write() as db:
            connection = db.connection()
            connection.exec_driver_sql("DELETE FROM budget")
            connection.exec_driver_sql("INSERT INTO budget VALUES (?)", (cents,))

    def daily_budget(self) -> int | None:
        with Session(self._queue.engine) as db:
            return _daily_budget(db)

    @staticmethod
    def _active_tasks(db: Session) -> Sequence[Task]:
        return db.exec(select(Task).where(col(Task.state).in_(ACTIVE_STATES))).all()

    @staticmethod
    def _grant_startup_grace(task: Task, seconds: float) -> None:
        if seconds > 0:
            task.startup_grace = float(task.startup_grace or 0.0) + seconds

    @staticmethod
    def _advance_liveness(db: Session, now: float) -> tuple[float | None, bool]:
        """Advance the core heartbeat and report its verified previous tick.

        A backward clock rollback starts a fresh timeline instead of leaving a
        future timestamp that would later be miscounted as outage time.
        """
        status = db.get(CoreLiveness, 1)
        if status is None:
            db.add(CoreLiveness(id=1, alive_at=now, serving=False, boot_started_at=now))
            return None, False
        previous = status.alive_at
        if now < previous:
            if previous - now <= _CLOCK_BACKSTEP:
                return previous, False
            status.alive_at = now
            return None, True
        status.alive_at = now
        return previous, False

    @staticmethod
    def _reset_rollback(db: Session, now: float) -> None:
        status = db.get(CoreLiveness, 1)
        if (
            status is not None
            and status.boot_started_at is not None
            and status.boot_started_at > now
        ):
            status.boot_started_at = now
        for task in TaskEngine._active_tasks(db):
            if task.state == State.STARTING and task.managed:
                task.startup_grace = 0.0
            if task.restarted_at is not None and task.restarted_at > now:
                task.restarted_at = now
            if task.last_contact is not None and task.last_contact > now:
                task.last_contact = now

    def _advance_with_rollback(
        self, db: Session, now: float
    ) -> tuple[float | None, bool]:
        previous, rolled_back = self._advance_liveness(db, now)
        if rolled_back:
            self._reset_rollback(db, now)
        return previous, rolled_back

    def heartbeat(self) -> None:
        """Record that the core is alive and making progress."""
        with self._queue.write() as db:
            self._advance_with_rollback(db, self._clock())

    def blocking_active(self) -> bool:
        with self._block_lock:
            return bool(self._block_depth)

    @contextmanager
    def blocking(self) -> Generator[None]:
        """Advance liveness while a potentially slow provider call runs."""
        tid = get_ident()
        with self._block_lock:
            first = not self._block_depth
            self._block_depth[tid] = self._block_depth.get(tid, 0) + 1
        try:
            if first:
                self.heartbeat()
                stop = ThreadEvent()

                def beat() -> None:
                    while not stop.wait(0.5):
                        try:
                            self.heartbeat()
                        except Exception:
                            _log.warning("Liveness heartbeat failed, retrying")

                thread = Thread(target=beat, daemon=True, name="outpost-liveness")
                thread.start()
                with self._block_lock:
                    self._block_heartbeat = (stop, thread)
            yield
        finally:
            with self._block_lock:
                depth = self._block_depth.get(tid, 0) - 1
                if depth > 0:
                    self._block_depth[tid] = depth
                else:
                    self._block_depth.pop(tid, None)
                finished = not self._block_depth
                heartbeat = self._block_heartbeat if finished else None
                if finished:
                    self._block_heartbeat = None
            if finished and heartbeat is not None:
                stop, thread = heartbeat
                stop.set()
                thread.join(timeout=1)
                self.heartbeat()

    def mark_serving(self) -> None:
        """Start silence and startup timers fairly only when the core is ready."""
        with self._queue.write() as db:
            status = db.get(CoreLiveness, 1)
            if status is not None and status.serving:
                return
            now = self._clock()
            _, rolled_back = self._advance_with_rollback(db, now)
            for task in self._active_tasks(db):
                if (
                    not rolled_back
                    and task.state == State.STARTING
                    and task.managed
                    and task.restarted_at is not None
                ):
                    self._grant_startup_grace(task, max(0.0, now - task.restarted_at))
                task.restarted_at = now
            status = db.get(CoreLiveness, 1)
            assert status is not None
            status.serving = True

    def restart(self) -> None:
        """Call once on core restart, before processing signals or sweeping."""
        with self._queue.write() as db:
            now = self._clock()
            status = db.get(CoreLiveness, 1)
            unserved_boot = (
                None if status is None or status.serving else status.boot_started_at
            )
            previous, rolled_back = self._advance_with_rollback(db, now)
            handoff.recover(db, self._queue.work)
            for task in self._active_tasks(db):
                if (
                    not rolled_back
                    and previous is not None
                    and task.state == State.STARTING
                    and task.managed
                ):
                    assert task.claimed_at is not None
                    outage = max(0.0, now - max(previous, task.claimed_at))
                    boot = 0.0
                    if unserved_boot is not None:
                        boot = max(
                            0.0,
                            min(previous, now) - max(unserved_boot, task.claimed_at),
                        )
                    self._grant_startup_grace(task, outage + boot)
                task.restarted_at = now
            updated = db.get(CoreLiveness, 1)
            assert updated is not None
            updated.serving = False
            updated.boot_started_at = now

    def record_launch_intent(
        self, number: int, session_id: str, installation_id: str
    ) -> None:
        """Persist creation intent before issuing any provider request."""
        try:
            installation_id = require_installation_id(installation_id)
        except ComputeError:
            raise ValueError("invalid installation ID") from None
        timed_out = False
        with self._queue.write() as db:
            task = _active_session(db, number, session_id, managed=True)
            if _expire_due(db, task, self._clock()):
                timed_out = True
            else:
                existing = db.get(LaunchIntent, session_id)
                if existing is not None:
                    if (
                        existing.number != number
                        or existing.installation_id != installation_id
                    ):
                        raise TaskConflict("creation intent differs")
                else:
                    used = db.exec(
                        select(LaunchIntent).where(col(LaunchIntent.number) == number)
                    ).first()
                    if used is not None:
                        raise TaskConflict("task already has another creation intent")
                    db.add(
                        LaunchIntent(
                            session_id=session_id,
                            number=number,
                            installation_id=installation_id,
                        )
                    )
        if timed_out:
            raise TaskConflict("session timed out")

    def check_session_active(self, number: int, session_id: str) -> None:
        """Recheck authority and deadlines immediately before worker delivery."""
        timed_out = False
        with self._queue.write() as db:
            task = _active_session(db, number, session_id, managed=True)
            timed_out = _expire_due(db, task, self._clock())
        if timed_out:
            raise TaskConflict("session timed out")

    def acknowledge_launch(self, session_id: str, machine: str) -> None:
        timed_out = False
        with self._queue.write() as db:
            intent = db.get(LaunchIntent, session_id)
            if intent is None:
                raise TaskConflict("no creation intent")
            task = _active_session(db, intent.number, session_id, managed=True)
            try:
                expected = machine_name(intent.installation_id, session_id)
            except ComputeError:
                raise TaskConflict("invalid creation intent") from None
            if machine != expected:
                raise TaskConflict("unexpected machine name")
            if intent.machine_name not in (None, machine):
                raise TaskConflict("creation intent differs")
            if _expire_due(db, task, self._clock()):
                timed_out = True
            else:
                intent.machine_name = machine
                intent.acknowledged = True
        if timed_out:
            raise TaskConflict("session timed out")

    def launch_intents(self) -> Sequence[LaunchIntent]:
        with Session(self._queue.engine) as db:
            return db.exec(
                select(LaunchIntent).order_by(col(LaunchIntent.number))
            ).all()

    def has_launch_intent(self, session_id: str, installation_id: str) -> bool:
        with Session(self._queue.engine) as db:
            intent = db.get(LaunchIntent, session_id)
            return intent is not None and intent.installation_id == installation_id

    def forget_launch_intent(self, session_id: str, installation_id: str) -> None:
        with self._queue.write() as db:
            intent = db.get(LaunchIntent, session_id)
            if intent is not None and intent.installation_id == installation_id:
                db.delete(intent)

    def active_sessions(self) -> frozenset[str]:
        """Managed sessions whose machines this installation may still own."""
        with Session(self._queue.engine) as db:
            return frozenset(
                task.session_id
                for task in self._active_tasks(db)
                if task.managed and task.session_id is not None
            )

    def sweep(self) -> list[Task]:
        """Return only sessions closed by this check."""
        with self._queue.write() as db:
            now = self._clock()
            self._advance_with_rollback(db, now)
            active = db.exec(
                select(Task).where(col(Task.state).in_(ACTIVE_STATES))
            ).all()
            return [
                _transition(db, task, due, now)
                for task in active
                if (due := _due(task, now)) is not None
            ]

    def accept_work(
        self,
        number: int,
        session_id: str,
        token: str,
        stream: BytesIO | FileIO,
        *,
        max_bytes: int,
        max_commits: int,
    ) -> Task:
        """Validate the final worker bundle and atomically close the session."""
        return self._save(
            number, session_id, token, stream, max_bytes, max_commits, final=True
        )

    def save_checkpoint(
        self,
        number: int,
        session_id: str,
        token: str,
        stream: BytesIO | FileIO,
        *,
        max_bytes: int,
        max_commits: int,
    ) -> Task:
        """Keep the latest validated checkpoint without accepting it for publication."""
        return self._save(
            number, session_id, token, stream, max_bytes, max_commits, final=False
        )

    def _save(
        self,
        number: int,
        session_id: str,
        token: str,
        stream: BytesIO | FileIO,
        max_bytes: int,
        max_commits: int,
        *,
        final: bool,
    ) -> Task:
        self.check_worker(number, session_id, token)
        task = self.get(number)
        assigned = handoff.assignment(task)
        if (
            task.state != State.RUNNING
            or assigned is None
            or assigned.session_id != session_id
        ):
            raise SessionDenied
        record = self._stage(
            task, assigned, token, stream, (max_bytes, max_commits), final=final
        )
        with self._queue.write() as db:
            task = _worker_session(db, number, session_id, token)
            if task.state != State.RUNNING or handoff.assignment(task) != assigned:
                raise SessionDenied
            if handoff.read(self._queue.work, assigned, record) is None:
                raise TaskConflict("staged work missing or corrupt")
            now = self._clock()
            if not _report_floor(task, include_contact=True) <= now:
                raise SessionDenied
            due = _due(task, now)
            if due is not None:
                _transition(db, task, due, now)
                previous = None
            else:
                previous = db.exec(
                    select(Artifact.key).where(
                        Artifact.number == number, col(Artifact.final) == final
                    )
                ).one_or_none()
                db.merge(record)
                if final:
                    _transition(db, task, State.SHIPPING, now)
        # Never unlink on ambiguous commit. Restart handles any leftovers.
        if due is not None:
            raise SessionDenied
        if previous:
            handoff.discard(self._queue.work, previous)
        return task

    def _stage(
        self,
        task: Task,
        assigned: handoff.Assignment,
        token: str,
        stream: BytesIO | FileIO,
        limits: tuple[int, int],
        *,
        final: bool,
    ) -> Artifact:
        """Validate and store an upload. Take only the commit that passed its checks."""
        if task.checks and task.checked_tip is None:
            raise TaskConflict("no report of passed checks")
        try:
            record = handoff.stage(
                self._queue.work,
                assigned,
                stream,
                final=final,
                max_bytes=limits[0],
                max_commits=limits[1],
            )
        except ChangeRefused as error:
            self._refuse_change(assigned, token, redact(str(error)))
            raise
        if not task.publishable(record.tip):
            handoff.discard(self._queue.work, record.key)
            raise TaskConflict("the checks passed on another commit")
        return record

    def _refuse_change(
        self, assigned: handoff.Assignment, token: str, reason: str
    ) -> None:
        """End a task that broke a rule. Retrying cannot make its change safe."""
        with self._queue.write() as db:
            task = _worker_session(db, assigned.number, assigned.session_id, token)
            if task.state != State.RUNNING:
                raise SessionDenied
            now = max(self._clock(), _report_floor(task, include_contact=True))
            if _expire_due(db, task, now):
                return
            _transition(db, task, State.FAILED, now, reason=reason)
        _log.error("Task %d: %s", assigned.number, reason)

    def _work(self, db: Session, task: Task, *, final: bool) -> handoff.Work | None:
        saved = _saved(db, task, final=final)
        return handoff.read(self._queue.work, *saved) if saved else None

    def saved_work(self, number: int, *, final: bool) -> handoff.Work | None:
        """Return None only if nothing was saved. Explain a file that is unusable."""
        with self._queue.write() as db:
            task = _get(db, number)
            saved = _saved(db, task, final=final)
            if saved is None:
                return None
            name = f"Saved {'result' if final else 'checkpoint'} for task {number}"
            try:
                work = handoff.load(self._queue.work, *saved)
            except OSError:
                raise TaskConflict(
                    f"{name} cannot be read. Check the core's private files."
                ) from None
            if work is None:
                advice = next_step(task, damaged=True)
                raise TaskRefused(f"{name} is missing or damaged. {advice}")
            return work

    def checkpoint(self, number: int) -> handoff.Work | None:
        """Core-only access. Never promote a checkpoint to a publication."""
        # Serialize selection and read with replacement of the previous file.
        with self._queue.write() as db:
            return self._work(db, _get(db, number), final=False)

    def accepted_work(self, number: int) -> handoff.Work | None:
        with Session(self._queue.engine) as db:
            return self._work(db, _get(db, number), final=True)

    def pending_publications(self) -> Sequence[Task]:
        with Session(self._queue.engine) as db:
            pending = db.exec(
                select(Task)
                .where(Task.state == State.SHIPPING)
                .order_by(col(Task.number))
            )
            return [
                task
                for task in pending
                if self.retries.due(task.number)
                and self._work(db, task, final=True) is not None
            ]

    def published(self, repository: str) -> dict[str, tuple[str, ...]]:
        """Map each ref to the tips the core may have pushed there.

        A continuation keeps its parent's tip too, because its push may be
        pending or refused and a GitHub listing can lag behind it.

        A result becomes eligible in the transaction that enters SHIPPING and
        a checkpoint once recovery pins it, both before any remote write.
        """
        with Session(self._queue.engine) as db:
            return _ledger(db, repository)

    def finish_publication(self, number: int, draft_url: str | None) -> Task:
        """Record a verified draft or a definitive failure. Leave retries pending."""
        with self._queue.write() as db:
            task = _get(db, number)
            if task.state == State.SUCCEEDED and draft_url == task.draft_url:
                return task
            if (
                draft_url is None
                and task.state == State.FAILED
                and _shipped(db, number)
            ):
                return task
            if task.state != State.SHIPPING:
                raise TaskConflict("task is not shipping")
            if self._work(db, task, final=True) is None:
                raise TaskConflict("accepted work missing or corrupt")
            if draft_url is None:
                return _transition(db, task, State.FAILED, self._clock())
            if not is_draft_url(task.request.repository, draft_url):
                raise ValueError("invalid draft URL for this repository")
            return _transition(db, task, State.SUCCEEDED, self._clock(), draft_url)

    def refuse_publication(self, number: int, reason: str) -> None:
        """End finished work that can never be published, and tell the owner why."""
        with self._queue.write() as db:
            task = _get(db, number)
            if task.state != State.SHIPPING:
                raise TaskConflict("task is not shipping")
            _transition(db, task, State.FAILED, self._clock(), reason=reason)
        self.retries.clear(number)

    def refuse_active(
        self, number: int, session_id: str, token: str, reason: str
    ) -> None:
        """End a running task whose repository or model service cannot be used."""
        with self._queue.write() as db:
            task = _worker_session(db, number, session_id, token)
            now = max(self._clock(), _report_floor(task, include_contact=True))
            if not _expire_due(db, task, now):
                _transition(db, task, State.FAILED, now, reason=reason)
        _log.error("Task %d refused: %s", number, reason)

    def worker_stopped(
        self, number: int, session_id: str, token: str, data: bytes
    ) -> State:
        """End the task of a worker that gave up, with one of the fixed reasons.

        Leave a session with a checkpoint to the silence rule, which delivers it.
        """
        reason = events.stop_reason(data)
        if reason is None:
            raise ValueError("unknown reason")
        with self._queue.write() as db:
            task = _worker_session(db, number, session_id, token)
            now = max(self._clock(), _report_floor(task, include_contact=True))
            if not _expire_due(db, task, now):
                if db.get(Artifact, (number, False)) is not None:
                    events.record(db, task, now, data)
                else:
                    _transition(
                        db, task, State.FAILED, now, reason=owner_reason(reason)
                    )
            return task.state

    def record_checked(
        self, number: int, session_id: str, token: str, data: bytes
    ) -> State:
        """Store which commit passed the owner's checks, as the worker reports it.

        It is a claim, not a proof. It holds for one commit and never changes.
        """
        tip = data.decode("ascii", "replace")
        if not SHA1_ID.fullmatch(tip):
            raise ValueError("invalid commit")
        with self._queue.write() as db:
            task = _worker_session(db, number, session_id, token)
            now = max(self._clock(), _report_floor(task, include_contact=True))
            if not _expire_due(db, task, now):
                if task.state != State.RUNNING or not task.checks:
                    raise TaskConflict("no checks to report")
                if task.checked_tip not in (None, tip):
                    raise TaskConflict("the checks passed on another commit")
                task.checked_tip = tip
                return task.state
        raise SessionDenied

    def held_seconds(self, number: int) -> float:
        """How long finished or partial work has waited for its delivery."""
        with Session(self._queue.engine) as db:
            task = _get(db, number)
            since = db.exec(
                select(func.min(Event.at)).where(
                    Event.number == number, Event.state == task.state
                )
            ).one()
        return self._clock() - since

    def starting(self) -> Sequence[Task]:
        with Session(self._queue.engine) as db:
            return db.exec(
                select(Task).where(col(Task.managed), Task.state == State.STARTING)
            ).all()

    def pending_exits(self) -> Sequence[Task]:
        """A session ID is the durable compute key, even across a launch crash."""
        with Session(self._queue.engine) as db:
            recovery = col(Task.state).in_((State.LOST, State.EXPIRED)) & ~col(
                Task.recovered
            )
            exits = db.exec(
                select(Task)
                .where(
                    col(Task.managed),
                    col(Task.state).not_in(ACTIVE_STATES),
                    ~col(Task.cleaned) | recovery,
                )
                .order_by(col(Task.number))
            )
            # Cleanup never waits for a delivery that is backing off.
            return [
                task
                for task in exits
                if not task.cleaned or self.retries.due(task.number)
            ]

    def _collection_open(self, exited_at: float) -> bool:
        elapsed = self._clock() - exited_at
        if elapsed < 0:
            raise TaskConflict("clock precedes session exit")
        return elapsed < 60

    def select_recovery(self, number: int) -> str | None:
        """Select verified work within 60s. Retry delivery only for that digest."""
        with self._queue.write() as db:
            task = _get(db, number)
            if task.state not in (State.LOST, State.EXPIRED) or task.recovered:
                return None
            if task.recovery_digest is not None:
                return task.recovery_digest
            at = db.exec(
                select(Event.at).where(
                    Event.number == number, Event.state == task.state
                )
            ).one()
            if not self._collection_open(at):
                return None
            work = self._work(db, task, final=False)
            if work is None and db.get(Artifact, (number, False)) is not None:
                raise OSError("checkpoint unavailable")
            if work is None or not self._collection_open(at):
                return None
            if not task.publishable(work.tip):
                _log.error("Task %d: checkpoint without passed checks", number)
                return None
            task.recovery_digest = work.digest
            return work.digest

    def mark_recovered(self, number: int) -> None:
        with self._queue.write() as db:
            task = _get(db, number)
            if task.state not in (State.LOST, State.EXPIRED):
                raise TaskConflict("no recovery due")
            task.recovered = True

    def mark_cleaned(self, number: int) -> None:
        with self._queue.write() as db:
            task = _get(db, number)
            if not task.managed or task.state in ACTIVE_STATES:
                raise TaskConflict("no cleanup due")
            task.cleaned = True
