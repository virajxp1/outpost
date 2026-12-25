"""Owner task summaries. Never load bundle contents or contact a provider."""

from sqlalchemy import ColumnElement, Integer, func, literal_column, select
from sqlalchemy.orm import Mapped, Session, aliased
from sqlmodel import col

from outpost.db.queue import Artifact, Event, Reservation, Task
from outpost.kernel.tasks import FINAL, State, TaskConflict


def latest_blocker(root: int | ColumnElement[int], number: int | Mapped[int]):
    later = aliased(Task)
    unpublished = col(later.state).in_([State.CANCELLED, State.FAILED]) | (
        col(later.recovered) & col(later.recovery_digest).is_(None)
    )
    return (
        select(col(later.number))
        .where(col(later.root_number) == root, col(later.number) > number, ~unpublished)
        .order_by(col(later.number).desc())
        .limit(1)
    )


def continuation_artifact(task: Task) -> bool | None:
    """True selects final work, False selects a checkpoint."""
    recovering = task.state in (State.LOST, State.EXPIRED) and not task.recovered
    if task.state not in FINAL or recovering:
        raise TaskConflict(f"Task {task.number} is not finished. Try again later.")
    if task.state in (State.SUCCEEDED, State.FAILED):
        return True
    return False if task.recovery_digest else None


def charges():
    total = func.sum(func.coalesce(Reservation.settled_cents, Reservation.cents))
    return func.coalesce(total, 0)


def page(db: Session, day: str, now: float, before: int | None, limit: int):
    number = col(Task.number)
    history = (
        select(col(Event.sequence)).where(col(Event.number) == number).correlate(Task)
    )
    first = history.order_by(col(Event.sequence)).limit(1).scalar_subquery()
    last = history.order_by(col(Event.sequence).desc()).limit(1).scalar_subquery()
    stop = (
        history.where(
            col(Event.state).not_in([State.QUEUED, State.STARTING, State.RUNNING])
        )
        .order_by(col(Event.sequence))
        .limit(1)
        .scalar_subquery()
    )

    def at(sequence: ColumnElement[int]):
        return (
            select(col(Event.at))
            .where(col(Event.sequence) == sequence)
            .scalar_subquery()
        )

    spent = select(charges()).where(col(Reservation.number) == number).scalar_subquery()
    today = select(charges()).where(col(Reservation.day) == day).scalar_subquery()
    budget = literal_column("(SELECT daily_cents FROM budget)", Integer())
    blocker = latest_blocker(
        func.coalesce(Task.root_number, number), number
    ).scalar_subquery()

    def artifact(final: bool):
        return (
            select(Artifact)
            .where(col(Artifact.number) == number, col(Artifact.final) == final)
            .exists()
        )

    query = select(
        Task,
        at(first),
        at(last),
        func.coalesce(at(stop), now),
        select(col(Event.log)).where(col(Event.sequence) == last).scalar_subquery(),
        spent,
        artifact(True),
        artifact(False),
        (today < budget) & blocker.is_(None),
    )
    if before is not None:
        query = query.where(number < before)
    return db.execute(query.order_by(number.desc()).limit(limit + 1)).all()
