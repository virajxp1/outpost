"""Local task storage. One short transaction per public operation."""

from collections.abc import Generator
from contextlib import contextmanager, suppress
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlmodel import Field, Session, SQLModel

from outpost.kernel.tasks import MAX_INT32, State, TaskRequest, within


class Task(SQLModel, table=True):
    number: int = Field(default=None, primary_key=True)
    request_json: str = Field(repr=False)
    state: State
    session_id: str | None = Field(default=None, unique=True)
    claimed_at: float | None = None
    last_contact: float | None = None
    restarted_at: float | None = None
    draft_url: str | None = None

    @property
    def request(self) -> TaskRequest:
        return TaskRequest.model_validate_json(self.request_json)


class Event(SQLModel, table=True):
    sequence: int = Field(default=None, primary_key=True)
    number: int = Field(foreign_key="task.number")
    state: State
    at: float


class Credential(SQLModel, table=True):
    number: int = Field(primary_key=True, foreign_key="task.number")
    digest: bytes = Field(repr=False)


class Reservation(SQLModel, table=True):
    id: int = Field(default=None, primary_key=True)
    number: int = Field(foreign_key="task.number")
    cents: int
    settled_cents: int | None = None
    day: str


def _create_tables(op: Operations) -> None:
    op.create_table(
        "task",
        sa.Column("number", sa.Integer, primary_key=True),
        sa.Column("request_json", sa.String, nullable=False),
        sa.Column("state", sa.String, nullable=False),
        sa.Column("session_id", sa.String, unique=True),
        sa.Column("claimed_at", sa.Float()),
    )
    op.create_index("queue_order", "task", ["state", "number"])
    op.create_table(
        "event",
        sa.Column("sequence", sa.Integer, primary_key=True),
        sa.Column("number", sa.Integer, sa.ForeignKey("task.number"), nullable=False),
        sa.Column("state", sa.String, nullable=False),
        sa.Column("at", sa.Float(), nullable=False),
    )
    op.create_index("task_history", "event", ["number", "sequence"])
    op.create_table("settings", sa.Column("capacity", sa.Integer, nullable=False))


def _migrate(connection: sa.Connection, *, create: bool) -> None:
    version = connection.exec_driver_sql("PRAGMA user_version").scalar_one()
    app_id = connection.exec_driver_sql("PRAGMA application_id").scalar_one()
    op = Operations(MigrationContext.configure(connection))
    if (
        create
        and not app_id
        and not version
        and connection.exec_driver_sql("SELECT 1 FROM sqlite_master LIMIT 1").first()
        is None
    ):
        connection.exec_driver_sql("PRAGMA application_id = 0x4F555450")
        _create_tables(op)
        version = 1
    elif app_id != 0x4F555450 or version not in (1, 2, 3, 4):
        raise ValueError("unsupported task database")
    if version == 1:
        for name in ("last_contact", "restarted_at"):
            op.add_column("task", sa.Column(name, sa.Float()))
        op.add_column("task", sa.Column("draft_url", sa.String))
        connection.exec_driver_sql("PRAGMA user_version = 2")
        version = 2
    if version == 2:
        op.create_table(
            "reservation",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column(
                "number", sa.Integer, sa.ForeignKey("task.number"), nullable=False
            ),
            sa.Column("cents", sa.Integer, nullable=False),
            sa.Column("settled_cents", sa.Integer),
            sa.Column("day", sa.String, nullable=False),
        )
        op.create_table("budget", sa.Column("daily_cents", sa.Integer, nullable=False))
        op.create_index("ix_reservation_number", "reservation", ["number"])
        op.create_index("ix_reservation_day", "reservation", ["day"])
        connection.exec_driver_sql("PRAGMA user_version = 3")
        version = 3
    if version == 3:
        op.create_table(
            "credential",
            sa.Column(
                "number", sa.Integer, sa.ForeignKey("task.number"), primary_key=True
            ),
            sa.Column("digest", sa.LargeBinary, nullable=False),
        )
        connection.exec_driver_sql("PRAGMA user_version = 4")


class Queue:
    def __init__(
        self, path: Path, capacity: int | None, *, create: bool = True
    ) -> None:
        if capacity is not None and not within(capacity, 1, MAX_INT32):
            raise ValueError("invalid capacity")
        # Resolve first so even a dangling link gets an owner-only target.
        path = path.resolve()
        if create:
            with suppress(FileExistsError):
                path.touch(mode=0o600, exist_ok=False)
        # Do not let SQLite recreate a missing file with the process umask.
        self.engine = sa.create_engine(
            sa.URL.create(
                "sqlite", database=path.as_uri(), query={"uri": "true", "mode": "rw"}
            ),
            poolclass=sa.pool.NullPool,
            hide_parameters=True,
        )
        with self.write() as db:
            connection = db.connection()
            _migrate(connection, create=create)
            if capacity is not None:
                saved = connection.exec_driver_sql(
                    "SELECT capacity FROM settings"
                ).scalar()
                if saved is None:
                    connection.exec_driver_sql(
                        "INSERT INTO settings VALUES (?)", (capacity,)
                    )
                elif saved != capacity:
                    raise ValueError("capacity differs from task database")

    @contextmanager
    def write(self) -> Generator[Session, None, None]:
        with Session(self.engine, expire_on_commit=False) as db, db.begin():
            connection = db.connection()
            connection.exec_driver_sql("PRAGMA foreign_keys = ON")
            # Acquire the SQLite writer lock before any capacity or state read.
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            yield db
