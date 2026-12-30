"""TASK-13 OWNER-3. Preserve legacy queues without inventing publishing authority."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from legacy import SESSION, legacy_database
from support import Clock

from outpost.features.tasks import TaskEngine
from outpost.kernel.tasks import Signal, State, TaskConflict, TaskRequest


def _copy_database(source: Path, target: Path) -> None:
    with (
        closing(sqlite3.connect(source)) as db,
        closing(sqlite3.connect(target)) as copy,
    ):
        db.backup(copy)


@pytest.mark.parametrize("version", [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14])
def test_upgrade_and_restore(tmp_path: Path, clock: Clock, version: int) -> None:
    path = tmp_path / "tasks.db"
    legacy_database(path, version)
    backup = tmp_path / "backup.db"
    restored = tmp_path / "restored.db"
    with closing(sqlite3.connect(path)) as db:
        original = list(db.iterdump())
    _copy_database(path, backup)

    engine = TaskEngine(path, create=False, clock=clock)
    active = engine.get(1)
    if version >= 10:
        assert active.deadline_seconds == 800 and active.extra_seconds == 20
    else:
        assert active.deadline_seconds is None and active.extra_seconds == 0
    if version >= 9:
        assert engine.updates(1, 3)[0][0].log == "testing"
    with pytest.raises(TaskConflict):
        engine.extend(1, 181 if version >= 10 else 1)
    assert active.origin is None and (active.checks, active.checked_tip) == ((), None)
    assert active.state == State.STARTING
    assert active.session_id == SESSION
    assert active.claimed_at == 0
    assert active.recovery_digest is None
    assert active.managed == (version >= 6)
    assert active.startup_grace == 0
    assert not active.cleaned and not active.recovered
    if version >= 5:
        assert active.base == "a" * 40
    assert active.request == TaskRequest(
        repository="team/repo", prompt="test", budget_cents=10, time_limit_seconds=600
    )
    assert [(e.sequence, e.state, e.at) for e in engine.history(1)] == [
        (1, State.QUEUED, 0),
        (2, State.STARTING, 0),
    ]
    assert engine.get(2).request.prompt == "next"
    assert [(e.sequence, e.state, e.at) for e in engine.history(2)] == [
        (3, State.QUEUED, 0)
    ]
    if version >= 3:
        assert engine.daily_usage() == (100, 3)
        assert engine.spent(1) == 3
        engine.settle(2, 0)
        assert engine.spent(1) == 2
    else:
        assert engine.daily_usage() == (None, 0)
    if version >= 4:
        assert (
            engine.worker_contact(1, SESSION, "a" * 64, Signal.READY) == State.RUNNING
        )

    # Roll back on a separate file. The old engine must see its original data.
    _copy_database(backup, restored)
    with closing(sqlite3.connect(restored)) as db:
        assert db.execute("PRAGMA application_id").fetchone() == (0x4F555450,)
        assert db.execute("PRAGMA user_version").fetchone() == (version,)
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert list(db.iterdump()) == original
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("PRAGMA user_version").fetchone() == (15,)
        assert db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name IN ('launchintent', 'coreliveness') ORDER BY name"
        ).fetchall() == [("coreliveness",), ("launchintent",)]


def test_upgrade_keeps_files(tmp_path: Path, clock: Clock) -> None:
    path = tmp_path / "tasks.db"
    legacy_database(path, 11)
    assert TaskEngine(path, create=False, clock=clock).get(1).root_number is None
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute("SELECT number, name, data FROM transfer").fetchall()
    assert rows == [(1, "note.txt", b"kept")]


@pytest.mark.parametrize("version", [1, 2, 3, 4])
def test_upgrade_requires_fresh_admission(
    tmp_path: Path, clock: Clock, version: int
) -> None:
    path = tmp_path / "tasks.db"
    legacy_database(path, version)
    owner = TaskEngine(path, capacity=1, clock=clock)
    if version < 3:
        owner.set_daily_budget(100)

    admitted: list[TaskRequest] = []

    def admit(request: TaskRequest) -> str:
        admitted.append(request)
        return "a" * 40

    core = TaskEngine(path, capacity=1, clock=clock, admit=admit)
    assert core.claim() is None
    assert core.assignment(1) is None
    assert core.get(1).session_id == SESSION
    assert core.cancel(1).state == State.CANCELLED
    assert owner.claim() is None
    assert owner.get(2).state == State.QUEUED
    assert owner.get(2).session_id is None
    assert owner.assignment(2) is None
    admitted.clear()
    claimed = core.claim()
    assert claimed and claimed.number == 2
    assert admitted == [owner.get(2).request]
    assert claimed.session_id and claimed.session_id != SESSION
    assigned = owner.assignment(2)
    assert assigned and assigned.base == "a" * 40
    assert assigned.session_id == claimed.session_id
    assert core.claim() is None


@pytest.mark.parametrize("version", [2, 3, 4])
def test_upgrade_withholds_legacy_shipping(
    tmp_path: Path, clock: Clock, version: int
) -> None:
    path = tmp_path / "tasks.db"
    legacy_database(path, version, shipping=True)
    clock.now = 3
    engine = TaskEngine(path, create=False, clock=clock)
    assert engine.get(1).state == State.SHIPPING
    assert engine.get(1).last_contact == 1
    assert engine.pending_publications() == []
    with pytest.raises(TaskConflict):
        engine.finish_publication(1, "https://github.com/team/repo/pull/1")
    with pytest.raises(TaskConflict):
        engine.finish_publication(1, None)
    assert engine.get(1).state == State.SHIPPING
    assert engine.get(1).draft_url is None
    assert [(e.state, e.at) for e in engine.history(1)] == [
        (State.QUEUED, 0),
        (State.STARTING, 0),
        (State.RUNNING, 1),
        (State.SHIPPING, 2),
    ]
