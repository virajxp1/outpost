"""Each successful task is one durable inbox item until acknowledged."""

from sqlmodel import col, select

from outpost.db.queue import Queue, Task
from outpost.kernel.tasks import State


def _matches(task: Task | None, origin: str) -> bool:
    return bool(
        task
        and task.origin
        and task.origin == origin
        and task.state == State.SUCCEEDED
        and task.draft_url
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
                    Task.state == State.SUCCEEDED, col(Task.delivered).is_(False)
                )
            return [(number, origin) for number, origin in db.exec(query) if origin]

    def pending(self, number: int, origin: str) -> dict[str, str] | None:
        with self.queue.write() as db:
            task = db.get(Task, number)
            if task and _matches(task, origin) and not task.delivered:
                assert task.delivery_id and task.draft_url
                return {"id": task.delivery_id, "draft_url": task.draft_url}
            return None

    def ack(self, number: int, origin: str, item: str) -> bool:
        with self.queue.write() as db:
            task = db.get(Task, number)
            if task and _matches(task, origin) and item == task.delivery_id:
                task.delivered = True
                return True
            return False
