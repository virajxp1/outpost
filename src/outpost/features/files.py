"""Immutable task files. Names are database keys, never filesystem paths."""

from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import Session

from outpost.features.tasks import TaskEngine, TaskNotFound
from outpost.kernel.tasks import ACTIVE_STATES, FINAL, State, TaskConflict

_MARKS = ",".join("?" for _ in FINAL)
MAX_BYTES = 1 << 20
MAX_FILES = 4096
# One direction of one task. A hostile worker must not fill the shared store.
MAX_TASK_BYTES = 16 << 20
MAX_TASK_FILES = 256
type Worker = tuple[str, str] | None


class Full(Exception):
    """The store or the task's share of it has no room."""


class FileLimits(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    retention_days: int = Field(default=7, ge=0, le=2**31 - 1)
    total_bytes: int = Field(default=64 << 20, ge=0, le=2**63 - 1)


DEFAULT_LIMITS = FileLimits()


@dataclass(frozen=True)
class Files:
    engine: TaskEngine
    limits: FileLimits

    def _expire(self, db: Session, now: float) -> None:
        db.connection().exec_driver_sql(
            f"""
            DELETE FROM transfer WHERE number IN (
                SELECT DISTINCT f.number FROM transfer f
                JOIN task t ON t.number=f.number
                JOIN event e ON e.number=t.number AND e.state=t.state
                WHERE t.state IN ({_MARKS}) AND e.at <= ?
            )
        """,
            (*FINAL, now - self.limits.retention_days * 86400),
        )

    def reap(self) -> None:
        with self.engine.file_access(None) as (db, _, now):
            self._expire(db, now)

    def listing(self, number: int, worker: Worker) -> list[dict[str, str | int]]:
        with self.engine.file_access(number, worker) as (db, _, now):
            self._expire(db, now)
            rows = db.connection().exec_driver_sql(
                "SELECT name,length(data) FROM transfer "
                "WHERE number=? AND outbox=? ORDER BY id",
                (number, worker is None),
            )
            return [{"name": str(name), "size": int(size)} for name, size in rows]

    def read(self, number: int, worker: Worker, name: str) -> bytes:
        with self.engine.file_access(number, worker) as (db, _, now):
            self._expire(db, now)
            data = (
                db.connection()
                .exec_driver_sql(
                    "SELECT data FROM transfer WHERE number=? AND outbox=? AND name=?",
                    (number, worker is None, name),
                )
                .scalar_one_or_none()
            )
        if not isinstance(data, bytes):
            raise TaskNotFound
        return data

    def put(self, number: int, worker: Worker, name: str, data: bytes) -> None:
        with self.engine.file_access(number, worker) as (db, task, now):
            assert task is not None
            if task.state != State.QUEUED and task.state not in ACTIVE_STATES:
                raise TaskConflict("task no longer accepts files")
            self._expire(db, now)
            conn = db.connection()
            used = "SELECT count(*),coalesce(sum(length(data)),0) FROM transfer"
            count, size = conn.exec_driver_sql(used).one()
            share, share_size = conn.exec_driver_sql(
                f"{used} WHERE number=? AND outbox=?", (number, worker is not None)
            ).one()
            if (
                count >= MAX_FILES
                or size + len(data) > self.limits.total_bytes
                or share >= MAX_TASK_FILES
                or share_size + len(data) > MAX_TASK_BYTES
            ):
                raise Full
            result = conn.exec_driver_sql(
                "INSERT INTO transfer(number,outbox,name,data) VALUES (?,?,?,?) "
                "ON CONFLICT DO NOTHING",
                (number, worker is not None, name, data),
            )
            if not result.rowcount:
                raise TaskConflict("duplicate file")
