"""Adversarial worker-token races for SESSION-4."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

import pytest
from sqlalchemy.exc import IntegrityError
from support import Clock, core

from outpost.features.tasks import SessionDenied
from outpost.kernel.tasks import Signal, State, TaskRequest


def request() -> TaskRequest:
    return TaskRequest(
        repository="org/repo",
        prompt="fix",
        time_limit_seconds=120,
        budget_cents=100,
    )


@pytest.mark.parametrize("action", ["cancel", "revoke", "rotate"])
def test_contact_races_revocation(tmp_path: Path, action: str) -> None:
    path = tmp_path / "tasks.sqlite"
    owner = core(path, capacity=1, clock=Clock())
    owner.submit(request())
    claimed = owner.claim()
    assert claimed is not None and claimed.session_id is not None
    number, session_id = claimed.number, claimed.session_id
    token = owner.issue_token(number, session_id).get_secret_value()
    worker = core(path, capacity=1, clock=Clock())
    controller = core(path, capacity=1, clock=Clock())
    gate = Barrier(3, timeout=10)

    def contact() -> State | None:
        gate.wait()
        try:
            return worker.worker_contact(number, session_id, token, Signal.HEARTBEAT)
        except SessionDenied:
            return None

    def retire_token() -> str | None:
        gate.wait()
        if action == "rotate":
            return controller.issue_token(number, session_id).get_secret_value()
        if action == "cancel":
            controller.cancel(number)
        else:
            controller.revoke_token(number, session_id)
        return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        contact_future = pool.submit(contact)
        retirement = pool.submit(retire_token)
        gate.wait()
        result = contact_future.result()
        replacement = retirement.result()

    current = owner.get(number)
    assert current.state == (State.CANCELLED if action == "cancel" else State.STARTING)
    assert result in {None, State.STARTING}
    assert (current.last_contact is None) == (result is None)
    with pytest.raises(SessionDenied):
        worker.worker_contact(number, session_id, token, Signal.READY)
    assert owner.get(number).last_contact == current.last_contact
    if action == "rotate":
        assert replacement
        assert (
            worker.worker_contact(number, session_id, replacement, Signal.READY)
            == State.RUNNING
        )


def test_cancel_event_abort_rolls_back_token_revocation(tmp_path: Path) -> None:
    path = tmp_path / "tasks.sqlite"
    engine = core(path, capacity=1, clock=Clock())
    engine.submit(request())
    claimed = engine.claim()
    assert claimed is not None and claimed.session_id is not None
    token = engine.issue_token(claimed.number, claimed.session_id).get_secret_value()
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            """CREATE TRIGGER reject_cancel BEFORE INSERT ON event
               WHEN NEW.state = 'CANCELLED'
               BEGIN SELECT RAISE(ABORT, 'injected cancellation failure'); END"""
        )

    with pytest.raises(IntegrityError, match="injected cancellation failure"):
        engine.cancel(claimed.number)

    reopened = core(path, capacity=1, clock=Clock())
    assert reopened.get(claimed.number).state is State.STARTING
    assert (
        reopened.worker_contact(
            claimed.number,
            claimed.session_id,
            token,
            Signal.HEARTBEAT,
        )
        is State.STARTING
    )
