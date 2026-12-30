"""Local task storage. One short transaction per public operation."""

import json
from collections.abc import Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import UUID, uuid4

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlmodel import Field, Session, SQLModel

from outpost.kernel.layout import work_name
from outpost.kernel.tasks import MAX_INT32, State, TaskRequest, TaskView, within


class Task(SQLModel, table=True):
    number: int = Field(default=None, primary_key=True)
    request_json: str = Field(repr=False)
    state: State
    session_id: str | None = Field(default=None, unique=True)
    deadline_seconds: int | None = None
    extra_seconds: int = 0
    claimed_at: float | None = None
    last_contact: float | None = None
    restarted_at: float | None = None
    parent_number: int | None = None
    root_number: int | None = None
    expected_draft: str | None = None
    origin: str | None = None
    delivery_id: str | None = None
    delivered: bool = False
    draft_url: str | None = None
    base: str | None = None
    probe: bool = False
    managed: bool = False
    cleaned: bool = False
    recovered: bool = False
    recovery_digest: str | None = None
    startup_grace: float = 0.0
    checks_json: str | None = None
    # The one commit whose checks passed, as the worker reported it.
    checked_tip: str | None = None

    @property
    def request(self) -> TaskRequest:
        return TaskRequest.model_validate_json(self.request_json)

    @property
    def checks(self) -> tuple[str, ...]:
        """The owner's commands at the time of the claim."""
        return tuple(json.loads(self.checks_json or "[]"))

    def publishable(self, tip: str) -> bool:
        """A task with checks may only publish the commit that passed them."""
        return not self.checks or self.checked_tip == tip

    @property
    def view(self) -> TaskView:
        return TaskView(
            number=self.number,
            state=self.state,
            repository=self.request.repository,
            draft_url=self.draft_url,
        )


class Artifact(SQLModel, table=True):
    number: int = Field(primary_key=True, foreign_key="task.number")
    final: bool = Field(primary_key=True)
    key: str = Field(unique=True)
    digest: str
    size: int
    tip: str


class Event(SQLModel, table=True):
    sequence: int = Field(default=None, primary_key=True)
    number: int = Field(foreign_key="task.number")
    state: State
    at: float
    added_seconds: int | None = None
    log: str | None = None


class Credential(SQLModel, table=True):
    number: int = Field(primary_key=True, foreign_key="task.number")
    digest: bytes = Field(repr=False)


class Reservation(SQLModel, table=True):
    id: int = Field(default=None, primary_key=True)
    number: int = Field(foreign_key="task.number")
    cents: int
    settled_cents: int | None = None
    day: str


class LaunchIntent(SQLModel, table=True):
    """Durable provider creation intent recorded before any cloud request."""

    session_id: str = Field(primary_key=True)
    number: int = Field(foreign_key="task.number", unique=True)
    installation_id: str
    machine_name: str | None = None
    acknowledged: bool = False


class CoreLiveness(SQLModel, table=True):
    """Last persisted core tick, used only to measure verified outage time."""

    id: int = Field(default=1, primary_key=True)
    alive_at: float
    serving: bool = False
    boot_started_at: float | None = None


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
    elif app_id != 0x4F555450 or version not in range(1, 16):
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
        version = 4
    if version == 4:
        # Existing rows have no trusted base. Never manufacture an assignment.
        op.add_column("task", sa.Column("base", sa.String))
        op.add_column(
            "task",
            sa.Column("probe", sa.Boolean, nullable=False, server_default=sa.false()),
        )
        connection.exec_driver_sql("""
            CREATE TRIGGER immutable_assignment
            BEFORE UPDATE OF number, request_json, session_id, base, probe ON task
            WHEN OLD.session_id IS NOT NULL
            BEGIN SELECT RAISE(ABORT, 'immutable assignment'); END
        """)
        # Reusing a database path must not give a new queue ownership of old files.
        op.create_table("artifact_store", sa.Column("id", sa.String, primary_key=True))
        connection.exec_driver_sql(
            "INSERT INTO artifact_store VALUES (?)", (uuid4().hex,)
        )
        op.create_table(
            "artifact",
            sa.Column(
                "number", sa.Integer, sa.ForeignKey("task.number"), primary_key=True
            ),
            sa.Column("final", sa.Boolean, primary_key=True),
            sa.Column("key", sa.String, nullable=False, unique=True),
            sa.Column("digest", sa.String, nullable=False),
            sa.Column("size", sa.Integer, nullable=False),
            sa.Column("tip", sa.String, nullable=False),
        )
        connection.exec_driver_sql("PRAGMA user_version = 5")
        version = 5
    _migrate_runner(connection, op, version)
    _migrate_owner(connection, op, version)


def _migrate_owner(connection: sa.Connection, op: Operations, version: int) -> None:
    if version < 9:
        for name in ("origin", "delivery_id"):
            op.add_column("task", sa.Column(name, sa.String))
        op.add_column(
            "task",
            sa.Column(
                "delivered", sa.Boolean, nullable=False, server_default=sa.false()
            ),
        )
        op.add_column("event", sa.Column("log", sa.String))
        connection.exec_driver_sql("PRAGMA user_version = 9")
    if version < 10:
        op.add_column("task", sa.Column("deadline_seconds", sa.Integer))
        op.add_column(
            "task",
            sa.Column("extra_seconds", sa.Integer, nullable=False, server_default="0"),
        )
        op.add_column("event", sa.Column("added_seconds", sa.Integer))
        connection.exec_driver_sql("PRAGMA user_version = 10")
    if version < 11:
        connection.exec_driver_sql("""
            CREATE TABLE transfer (
                id INTEGER PRIMARY KEY, number INTEGER NOT NULL REFERENCES task(number),
                outbox BOOLEAN NOT NULL, name TEXT NOT NULL, data BLOB NOT NULL,
                UNIQUE(number, outbox, name)
            )
        """)
        connection.exec_driver_sql("PRAGMA user_version = 11")
    _migrate_continuation(connection, op, version)
    if version < 13:
        op.add_column(
            "task",
            sa.Column(
                "activity_limited",
                sa.Boolean,
                nullable=False,
                server_default=sa.false(),
            ),
        )
        connection.exec_driver_sql("""
            CREATE TABLE activity (
                id INTEGER PRIMARY KEY, number INTEGER NOT NULL REFERENCES task(number),
                kind TEXT NOT NULL, data BLOB NOT NULL, UNIQUE(number,kind)
            )
        """)
        connection.exec_driver_sql("PRAGMA user_version = 13")
    if version < 14:
        op.add_column("task", sa.Column("checks_json", sa.String))
        connection.exec_driver_sql("""
            CREATE TRIGGER immutable_checks BEFORE UPDATE OF checks_json ON task
            WHEN OLD.session_id IS NOT NULL
            BEGIN SELECT RAISE(ABORT, 'immutable checks'); END
        """)
        connection.exec_driver_sql("PRAGMA user_version = 14")
    if version < 15:
        # Existing rows have no such report. Never invent one.
        op.add_column("task", sa.Column("checked_tip", sa.String))
        connection.exec_driver_sql("""
            CREATE TRIGGER immutable_checked_tip BEFORE UPDATE OF checked_tip ON task
            WHEN OLD.checked_tip IS NOT NULL AND NEW.checked_tip IS NOT OLD.checked_tip
            BEGIN SELECT RAISE(ABORT, 'immutable checked tip'); END
        """)
        connection.exec_driver_sql("PRAGMA user_version = 15")


def _migrate_continuation(
    connection: sa.Connection, op: Operations, version: int
) -> None:
    if version >= 12:
        return
    for name in ("parent_number", "root_number"):
        op.add_column("task", sa.Column(name, sa.Integer))
    op.add_column("task", sa.Column("expected_draft", sa.String))
    # The root names the assigned branch, so TASK-11 covers it too.
    connection.exec_driver_sql("""
        CREATE TRIGGER immutable_continuation
        BEFORE UPDATE OF parent_number, root_number, expected_draft ON task
        BEGIN SELECT RAISE(ABORT, 'immutable continuation'); END
    """)
    connection.exec_driver_sql("PRAGMA user_version = 12")


def _migrate_runner(connection: sa.Connection, op: Operations, version: int) -> None:
    if version == 5:
        # Legacy sessions were never launched by the queue driver.
        for name in ("managed", "cleaned", "recovered"):
            op.add_column(
                "task",
                sa.Column(name, sa.Boolean, nullable=False, server_default=sa.false()),
            )
        connection.exec_driver_sql("PRAGMA user_version = 6")
        version = 6
    if version == 6:
        op.add_column("task", sa.Column("recovery_digest", sa.String))
        connection.exec_driver_sql("PRAGMA user_version = 7")
        version = 7
    if version == 7:
        op.add_column(
            "task",
            sa.Column("startup_grace", sa.Float, nullable=False, server_default="0"),
        )
        op.create_table(
            "launchintent",
            sa.Column("session_id", sa.String, primary_key=True),
            sa.Column(
                "number",
                sa.Integer,
                sa.ForeignKey("task.number"),
                nullable=False,
                unique=True,
            ),
            sa.Column("installation_id", sa.String, nullable=False),
            sa.Column("machine_name", sa.String),
            sa.Column(
                "acknowledged",
                sa.Boolean,
                nullable=False,
                server_default=sa.false(),
            ),
        )
        op.create_table(
            "coreliveness",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("alive_at", sa.Float, nullable=False),
            sa.Column("serving", sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column("boot_started_at", sa.Float),
        )
        connection.exec_driver_sql("PRAGMA user_version = 8")


def _store_id(db: Session) -> UUID:
    return UUID(
        db.connection().exec_driver_sql("SELECT id FROM artifact_store").scalar_one()
    )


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
        with self._locked() as db:
            connection = db.connection()
            _migrate(connection, create=create)
            self._store = _store_id(db)
            self.work = path.with_name(work_name(path.name, self._store.hex))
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
        with self._locked() as db:
            # NullPool reopens by name. Never use cached capacity or clean files
            # for a different database now occupying the same path.
            if _store_id(db) != self._store:
                raise ValueError("task database was replaced")
            yield db

    @contextmanager
    def _locked(self) -> Generator[Session, None, None]:
        with Session(self.engine, expire_on_commit=False) as db, db.begin():
            connection = db.connection()
            connection.exec_driver_sql("PRAGMA foreign_keys = ON")
            # Acquire the SQLite writer lock before any capacity or state read.
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            yield db
