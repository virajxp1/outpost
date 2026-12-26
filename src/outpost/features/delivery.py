"""Each finished task is one durable inbox item until acknowledged."""

from dataclasses import dataclass

from sqlmodel import col, select

from outpost.db.queue import Queue, Task
from outpost.features.events import refusal
from outpost.kernel.tasks import FINAL, State


@dataclass(frozen=True)
class Outcome:
    """How a task ended. Only a success has a draft."""

    id: str
    state: State
    draft_url: str | None
    refusal: str | None = None


def _matches(task: Task | None, origin: str) -> bool:
    return bool(
        task
        and task.origin
        and task.origin == origin
        and task.state in FINAL
        and task.delivery_id
    )


class Inbox:
    def __init__(self, queue: Queue) -> None:
        self.queue = queue

    def routes(
        self, prefix: str, *, pending_only: bool = False
    ) -> list[tuple[int, str]]:
        with self.queue.write() as db:
            query = select(Task.number, Task.origin).where(
                col(Task.origin).startswith(prefix, autoescape=True)
            )
            if pending_only:
                query = query.where(
                    col(Task.state).in_(FINAL),
                    col(Task.delivery_id).is_not(None),
                    col(Task.delivered).is_(False),
                )
            return [(number, origin) for number, origin in db.exec(query) if origin]

    def outcome(self, number: int, origin: str) -> Outcome | None:
        with self.queue.write() as db:
            task = db.get(Task, number)
            if task and _matches(task, origin) and not task.delivered:
                assert task.delivery_id
                reason = db.exec(refusal(number)).first()
                return Outcome(task.delivery_id, task.state, task.draft_url, reason)
            return None

    def pending(self, number: int, origin: str) -> dict[str, str] | None:
        """Only a draft. The owner API reports other outcomes as task states."""
        item = self.outcome(number, origin)
        if item and item.draft_url:
            return {"id": item.id, "draft_url": item.draft_url}
        return None

    def ack(self, number: int, origin: str, item: str) -> bool:
        with self.queue.write() as db:
            task = db.get(Task, number)
            if task and _matches(task, origin) and item == task.delivery_id:
                task.delivered = True
                return True
            return False
