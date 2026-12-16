"""Trusted core operations on the local task queue."""

from collections.abc import Callable, Sequence
from pathlib import Path
from time import time
from uuid import uuid4

from sqlmodel import Session, col, func, select, update

from outpost.db.queue import Event, Queue, Task
from outpost.kernel.tasks import State, TaskConflict, TaskRequest, check_transition


class TaskNotFound(Exception):
    """The task number does not exist in this queue."""


def _get(db: Session, number: int) -> Task:
    if type(number) is not int or not 1 <= number < 2**63:
        raise TaskNotFound
    task = db.get(Task, number)
    if task is None:
        raise TaskNotFound
    return task


def _transition(db: Session, task: Task, state: State, now: float) -> Task:
    check_transition(task.state, state)
    change = update(Task).where(
        col(Task.number) == task.number, col(Task.state) == task.state
    )
    if state == State.STARTING:
        change = change.values(session_id=uuid4().hex, claimed_at=now)
    if db.exec(change.values(state=state)).rowcount != 1:
        raise TaskConflict("task changed")
    db.add(Event(number=task.number, state=state, at=now))
    db.refresh(task)
    return task


class TaskEngine:
    def __init__(
        self,
        path: Path,
        *,
        capacity: int | None = None,
        clock: Callable[[], float] = time,
    ) -> None:
        self._queue = Queue(path, capacity)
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
                .where(col(Task.state).in_([State.STARTING, State.RUNNING]))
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
