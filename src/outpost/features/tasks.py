"""Trusted core operations on the local task queue."""

import re
from collections.abc import Callable, Sequence
from pathlib import Path
from time import time
from uuid import uuid4

from sqlmodel import Session, col, func, select, update

from outpost.db.queue import Event, Queue, Task
from outpost.kernel.tasks import (
    Signal,
    State,
    TaskConflict,
    TaskRequest,
    check_transition,
    timeout,
)


class TaskNotFound(Exception):
    """The task number does not exist in this queue."""


def _get(db: Session, number: int) -> Task:
    if type(number) is not int or not 1 <= number < 2**63:
        raise TaskNotFound
    task = db.get(Task, number)
    if task is None:
        raise TaskNotFound
    return task


_ACTIVE = (State.STARTING, State.RUNNING)
_TARGET = {
    Signal.READY: State.RUNNING,
    Signal.WORK_ACCEPTED: State.SHIPPING,
    Signal.FAILURE: State.FAILED,
    Signal.BUDGET_REFUSED: State.EXPIRED,
}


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
            active = (
                select(func.count())
                .select_from(Task)
                .where(col(Task.state).in_(_ACTIVE))
            )
            if db.exec(active).one() >= self._capacity:
                return None
            task = db.exec(
                select(Task)
                .where(Task.state == State.QUEUED)
                .order_by(col(Task.number))
                .limit(1)
            ).first()
            if task is None:
                return None
            return _transition(db, task, State.STARTING, self._clock())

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
            task = _get(db, number)
            if task.state not in _ACTIVE or task.session_id != session_id:
                raise TaskConflict("inactive or mismatched session")
            # Read the clock under the writer lock so a report that waited
            # behind another writer is never older than what that writer saved.
            now = self._clock()
            received = now if observed_at is None else observed_at
            contact = signal in (Signal.HEARTBEAT, Signal.READY)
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
