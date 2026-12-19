"""Trusted core operations on the local task queue."""

import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from math import floor
from pathlib import Path
from time import time
from uuid import uuid4

from pydantic import SecretStr
from sqlalchemy import ColumnElement
from sqlmodel import Session, col, func, select, update

from outpost.db.queue import Event, Queue, Reservation, Task
from outpost.features import sessions
from outpost.features.sessions import SessionDenied
from outpost.kernel.tasks import (
    MAX_INT32,
    MAX_ROWID,
    Signal,
    State,
    TaskConflict,
    TaskRequest,
    check_transition,
    timeout,
    within,
)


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


_ACTIVE = (State.STARTING, State.RUNNING)
_CONTACT = (Signal.HEARTBEAT, Signal.READY)
_TARGET = {
    Signal.READY: State.RUNNING,
    Signal.WORK_ACCEPTED: State.SHIPPING,
    Signal.FAILURE: State.FAILED,
}


def _active_session(db: Session, number: int, session_id: str) -> Task:
    task = _get(db, number)
    if task.state not in _ACTIVE or task.session_id != session_id:
        raise TaskConflict("inactive or mismatched session")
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
        task.request.time_limit_seconds,
        task.last_contact,
        task.restarted_at,
    )


def _transition(
    db: Session, task: Task, state: State, now: float, draft_url: str | None = None
) -> Task:
    check_transition(task.state, state)
    if task.state in _ACTIVE and state not in _ACTIVE:
        sessions.revoke(db, task.number)
    change = update(Task).where(
        col(Task.number) == task.number, col(Task.state) == task.state
    )
    if state == State.STARTING:
        change = change.values(session_id=uuid4().hex, claimed_at=now)
    elif state == State.SUCCEEDED:
        change = change.values(draft_url=draft_url)
    if db.exec(change.values(state=state)).rowcount != 1:
        raise TaskConflict("task changed")
    db.add(Event(number=task.number, state=state, at=now))
    db.refresh(task)
    return task


def _apply_signal(
    db: Session, task: Task, signal: Signal, now: float, observed_at: float | None
) -> Task:
    received = now if observed_at is None else observed_at
    contact = signal in _CONTACT
    floors = (
        task.claimed_at,
        task.restarted_at,
        task.last_contact if contact else None,
    )
    latest = max(t for t in floors if t is not None)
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
    total = func.sum(func.coalesce(Reservation.settled_cents, Reservation.cents))
    return db.exec(select(func.coalesce(total, 0)).where(*where)).one()


def _day(at: float) -> str:
    # datetime rounds fractional seconds to microseconds, possibly into tomorrow.
    return datetime.fromtimestamp(floor(at), UTC).date().isoformat()


def _on_day(at: float) -> ColumnElement[bool]:
    return col(Reservation.day) == _day(at)


def _daily_budget(db: Session) -> int | None:
    """Read inside each transaction so every process sees the owner's change."""
    return db.connection().exec_driver_sql("SELECT daily_cents FROM budget").scalar()


def _reservation_budget(db: Session) -> int:
    budget = _daily_budget(db)
    if budget is None:
        raise ValueError("reserve requires a daily budget")
    return budget


def _reserve(
    db: Session, task: Task, cents: int, budget: int, now: float
) -> int | None:
    number = task.number
    due = _due(task, now)
    if due is not None:
        _transition(db, task, due, now)
        return None
    if (
        _total_cents(db, col(Reservation.number) == number) + cents
        > task.request.budget_cents
        or _total_cents(db, _on_day(now)) + cents > budget
    ):
        _transition(db, task, State.EXPIRED, now)
        return None
    reservation = Reservation(number=number, cents=cents, day=_day(now))
    db.add(reservation)
    db.flush()
    return reservation.id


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
    ) -> None:
        """With create=False, open only an existing Outpost database."""
        self._queue = Queue(path, capacity, create=create)
        self._capacity = capacity
        self._clock = clock

    def submit(self, request: TaskRequest) -> Task:
        request = TaskRequest.model_validate(request)
        with self._queue.write() as db:
            task = Task(request_json=request.model_dump_json(), state=State.QUEUED)
            db.add(task)
            db.flush()
            db.add(Event(number=task.number, state=task.state, at=self._clock()))
            return task

    def get(self, number: int) -> Task:
        with Session(self._queue.engine) as db:
            return _get(db, number)

    def history(self, number: int) -> Sequence[Event]:
        with Session(self._queue.engine) as db:
            _get(db, number)
            return db.exec(
                select(Event)
                .where(Event.number == number)
                .order_by(col(Event.sequence))
            ).all()

    def claim(self) -> Task | None:
        if self._capacity is None:
            raise ValueError("claim requires a configured capacity")
        with self._queue.write() as db:
            # Every started session must be able to spend, or be refused.
            budget = _daily_budget(db)
            if budget is None:
                raise ValueError("claim requires a daily budget")
            active = (
                select(func.count())
                .select_from(Task)
                .where(col(Task.state).in_(_ACTIVE))
            )
            if db.exec(active).one() >= self._capacity:
                return None
            now = self._clock()
            if _total_cents(db, _on_day(now)) >= budget:
                return None
            task = db.exec(
                select(Task)
                .where(Task.state == State.QUEUED)
                .order_by(col(Task.number))
                .limit(1)
            ).first()
            if task is None:
                return None
            return _transition(db, task, State.STARTING, now)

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
            # Read the clock under the writer lock so a report that waited
            # behind another writer is never older than what that writer saved.
            now = self._clock()
            return _apply_signal(db, task, signal, now, observed_at)

    def issue_token(self, number: int, session_id: str) -> SecretStr:
        """Trusted bootstrap. Each successful issue replaces the previous token."""
        with self._queue.write() as db:
            task = _active_session(db, number, session_id)
            now = self._clock()
            due = _due(task, now)
            if due is None:
                return sessions.issue(db, number)
            _transition(db, task, due, now)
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
            if state in _ACTIVE:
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

    def check_worker(self, number: int, session_id: str, token: str) -> None:
        """Check access at this instant. Mutations must verify it again."""
        with self._queue.write() as db:
            task = _worker_session(db, number, session_id, token)
            now = self._clock()
            due = _due(task, now)
            if due is None:
                return
            _transition(db, task, due, now)
        raise SessionDenied

    def reserve_for_worker(
        self, number: int, session_id: str, token: str, cents: int
    ) -> int | None:
        """The core supplies the estimate. Recheck authority at the write."""
        if not within(cents, 1, MAX_INT32):
            raise ValueError("invalid cents")
        with self._queue.write() as db:
            task = _worker_session(db, number, session_id, token)
            budget = _reservation_budget(db)
            return _reserve(db, task, cents, budget, self._clock())

    def settle(self, reservation_id: int, cents: int) -> None:
        """Record reported cost, even after the task closes."""
        if not within(cents, 0, MAX_INT32):
            raise ValueError("invalid cents")
        with self._queue.write() as db:
            reservation = (
                db.get(Reservation, reservation_id)
                if _valid_rowid(reservation_id)
                else None
            )
            if reservation is None:
                raise ReservationNotFound
            if reservation.settled_cents not in (None, cents):
                raise ReservationConflict("reservation already settled")
            reservation.settled_cents = cents

    def spent(self, number: int) -> int:
        with Session(self._queue.engine) as db:
            _get(db, number)
            return _total_cents(db, col(Reservation.number) == number)

    def spent_today(self) -> int:
        with Session(self._queue.engine) as db:
            return _total_cents(db, _on_day(self._clock()))

    def daily_usage(self) -> tuple[int | None, int]:
        """Read the limit and today's charges in one consistent snapshot."""
        with self._queue.write() as db:
            return _daily_budget(db), _total_cents(db, _on_day(self._clock()))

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

    def restart(self) -> None:
        """Call once on core restart, before processing signals or sweeping."""
        with self._queue.write() as db:
            db.exec(
                update(Task)
                .where(col(Task.state).in_(_ACTIVE))
                .values(restarted_at=self._clock())
            )

    def sweep(self) -> list[Task]:
        """Return only sessions closed by this check."""
        with self._queue.write() as db:
            now = self._clock()
            active = db.exec(select(Task).where(col(Task.state).in_(_ACTIVE))).all()
            return [
                _transition(db, task, due, now)
                for task in active
                if (due := _due(task, now)) is not None
            ]

    def pending_publications(self) -> Sequence[Task]:
        with Session(self._queue.engine) as db:
            return db.exec(
                select(Task)
                .where(Task.state == State.SHIPPING)
                .order_by(col(Task.number))
            ).all()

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
            if draft_url is None:
                return _transition(db, task, State.FAILED, self._clock())
            repo = re.escape(task.request.repository)
            if not re.fullmatch(
                rf"https://github\.com/(?ai:{repo})/pull/[1-9][0-9]*", draft_url
            ):
                raise ValueError("invalid draft URL for this repository")
            return _transition(db, task, State.SUCCEEDED, self._clock(), draft_url)
