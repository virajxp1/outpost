"""Bounded worker messages in the durable lifecycle stream."""

from sqlalchemy import SQLColumnExpression
from sqlmodel import Session, col, func, select

from outpost.adapters.compute.docker import OPENCODE_IMAGE
from outpost.adapters.git import RULES, refusal_text
from outpost.db.queue import Event, Task
from outpost.kernel.images import IMAGES
from outpost.kernel.stops import Stop, missing_image
from outpost.kernel.tasks import State

_IMAGES = (OPENCODE_IMAGE, *(image.reference for image in IMAGES.values()))
_FIXED = (*Stop, *map(refusal_text, RULES), *map(missing_image, _IMAGES))
_LABELS = {
    b"file transfer incomplete": "file transfer incomplete",
    b"checkout": "checkout",
    b"testing": "testing",
    b"building": "building",
    b"editing": "editing",
    b"installing": "installing",
} | {
    text.encode(): text
    for text in (*Stop, *map(refusal_text, RULES), *map(missing_image, _IMAGES))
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


def refusal(number: SQLColumnExpression[int] | int):
    """Why the core refused the task or its change. Workers cannot set this."""
    return select(Event.log).where(
        Event.number == number,
        Event.state == State.FAILED,
        col(Event.log).is_not(None),
    )


def replay(db: Session, number: int, after: int) -> list[Event]:
    return list(
        db.exec(
            select(Event)
            .where(Event.number == number, col(Event.sequence) > after)
            .order_by(col(Event.sequence))
        ).all()
    )
