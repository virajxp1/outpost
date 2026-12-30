"""Bounded worker messages in the durable lifecycle stream."""

from sqlalchemy import SQLColumnExpression
from sqlmodel import Session, col, func, select

from outpost.adapters.compute.docker import OPENCODE_IMAGE
from outpost.adapters.git import RULES, refusal_text
from outpost.db.queue import Event, Task
from outpost.kernel.images import IMAGES
from outpost.kernel.stops import CHECK_TEXTS, Stop, missing_image
from outpost.kernel.tasks import State

_IMAGES = (OPENCODE_IMAGE, *(image.reference for image in IMAGES.values()))
_FIXED = (
    *Stop,
    *CHECK_TEXTS,
    *map(refusal_text, RULES),
    *map(missing_image, _IMAGES),
)
_LABELS = {
    b"file transfer incomplete": "file transfer incomplete",
    b"checkout": "checkout",
    b"testing": "testing",
    b"building": "building",
    b"editing": "editing",
    b"installing": "installing",
    b"checking the base": "checking the base",
    b"checking the change": "checking the change",
} | {text.encode(): text for text in _FIXED}

_STOPS = {
    text.encode(): str(text)
    for text in (*Stop, *CHECK_TEXTS, *map(refusal_text, RULES))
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


def stop_reason(data: bytes) -> str | None:
    """The reason a worker may end its own task with, or None for any other text."""
    return _STOPS.get(data)


def note(db: Session, task: Task, now: float, text: str) -> None:
    """Tell the owner something about finished work, once. Only the core can."""
    known = select(Event).where(Event.number == task.number, Event.log == text)
    if db.exec(known).first() is None:
        db.add(Event(number=task.number, state=task.state, at=now, log=text))


def refusal(number: SQLColumnExpression[int] | int):
    """Why the task failed. A worker can only pick one of the texts in _STOPS."""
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
