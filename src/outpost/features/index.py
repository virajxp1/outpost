"""Owner task summaries. Never load a bundle or contact a provider here."""

from sqlalchemy import ColumnElement, Integer, case, func, literal_column, select
from sqlalchemy.orm import Session
from sqlmodel import col

from outpost.db.queue import Artifact, Event, Reservation, Task
from outpost.kernel.tasks import FINAL, State, TaskConflict


def holds_branch():
    unpublished = col(Task.state).in_([State.CANCELLED, State.FAILED]) | (
        col(Task.recovered) & col(Task.recovery_digest).is_(None)
    )
    return ~unpublished


def task_holds_branch(task: Task) -> bool:
    """Apply the rule of holds_branch to one loaded task. Keep both the same."""
    return not (
        task.state in (State.CANCELLED, State.FAILED)
        or (task.recovered and task.recovery_digest is None)
    )


def blockers():
    """Only an attempt with a pinned checkpoint can release a branch it holds."""
    pinned = col(Task.recovery_digest).is_not(None)
    return (
        select(
            func.max(case((~pinned, Task.number))).label("latest"),
            func.max(case((pinned, Task.number))).label("pinned"),
            col(Task.root_number),
        )
        .where(col(Task.root_number).is_not(None), holds_branch())
        .group_by(col(Task.root_number))
    )


def saved_artifact(task: Task) -> bool | None:
    """True selects final work, False selects a checkpoint."""
    if task.state in (State.SHIPPING, State.SUCCEEDED, State.FAILED):
        return True
    if task.state in (State.LOST, State.EXPIRED):
        return False
    return None


def continuation_artifact(task: Task) -> bool | None:
    recovering = task.state in (State.LOST, State.EXPIRED) and not task.recovered
    if task.state not in FINAL or recovering:
        raise TaskConflict(f"Task {task.number} is not finished. Try again later.")
    source = saved_artifact(task)
    return None if source is False and not task.recovery_digest else source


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
    # Scan newer attempts once for the whole page. Root numbers are unindexed.
    window = select(number)
    if before is not None:
        window = window.where(number < before)
    bounds = window.order_by(number.desc()).limit(limit + 1).subquery()
    oldest = select(func.min(bounds.c.number)).scalar_subquery()
    later = blockers().where(number > oldest).subquery()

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
        (today < budget) & (func.coalesce(later.c.latest, 0) <= number),
        func.coalesce(later.c.pinned, 0) > number,
    ).outerjoin(later, later.c.root_number == func.coalesce(Task.root_number, number))
    if before is not None:
        query = query.where(number < before)
    return db.execute(query.order_by(number.desc()).limit(limit + 1)).all()
