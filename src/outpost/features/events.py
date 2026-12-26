"""Bounded worker messages in the durable lifecycle stream."""

from sqlmodel import Session, col, func, select

from outpost.db.queue import Event, Task

_LABELS = {
    b"file transfer incomplete": "file transfer incomplete",
    b"checkout": "checkout",
    b"testing": "testing",
    b"building": "building",
    b"editing": "editing",
    b"installing": "installing",
}


def record(db: Session, task: Task, now: float, data: bytes) -> None:
    count = db.exec(
        select(func.count(col(Event.log))).where(Event.number == task.number)
    ).one()
    if count < 32:
        db.add(
            Event(
                number=task.number,
                state=task.state,
                at=now,
                log=_LABELS.get(data, "[redacted]"),
            )
        )


def replay(db: Session, number: int, after: int) -> list[Event]:
    return list(
        db.exec(
            select(Event)
            .where(Event.number == number, col(Event.sequence) > after)
            .order_by(col(Event.sequence))
        ).all()
    )
