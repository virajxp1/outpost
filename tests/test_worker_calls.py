"""A worker gets few costly calls, and one at a time (API-8)."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import patch

import pytest
from support_packages import Standin, answer
from test_dependencies import B, Session
from test_dependencies import standin as standin
from test_dependencies import trusted as trusted

from outpost.features.repositories import RepositoryPolicy
from outpost.kernel.routes import task_path
from outpost.kernel.tasks import Signal, State


def post(session: Session, action: str, data: bytes = b"") -> Any:
    return session.client.post(
        task_path(1, session.session, action),
        content=data,
        headers={"Authorization": f"Bearer {session.token}"},
    )


def ready(session: Session) -> None:
    session.engine.worker_contact(1, session.session, session.token, Signal.READY)


# API-8
@pytest.mark.usefixtures("validation_cli")
def test_costly_calls_run_one_at_a_time(tmp_path: Path, standin: Standin) -> None:
    session = Session(tmp_path, standin)
    ready(session)
    waiting, finish = Event(), Event()
    prepare = RepositoryPolicy.prepare
    downloads: list[int] = []

    def slow(*args: Any, **options: Any) -> Any:
        downloads.append(1)
        waiting.set()
        assert finish.wait(20)
        return prepare(*args, **options)

    with (
        patch.object(RepositoryPolicy, "prepare", slow),
        patch.object(session.engine, "_stage") as stage,
        ThreadPoolExecutor(1) as pool,
    ):
        first = pool.submit(session.get, "base")
        assert waiting.wait(10)
        try:
            for _ in range(20):  # Being told to wait uses nothing up.
                assert session.get("base").status_code == 503
            assert session.get("packages").status_code == 503
            for action in ("checkpoint", "result"):
                assert post(session, action, b"x").status_code == 503
            # The rest of the session goes on.
            assert post(session, "heartbeat").status_code == 200
        finally:
            finish.set()
        assert first.result(timeout=20).status_code == 200
        assert len(downloads) == 1 and not stage.called
        assert session.get("base").status_code == 200


# API-8
@pytest.mark.usefixtures("validation_cli")
def test_costly_calls_have_a_fixed_total(tmp_path: Path, standin: Standin) -> None:
    session = Session(tmp_path, standin)
    ready(session)
    for _ in range(6):
        assert session.get("base").status_code == 200
    for action in ("checkpoint", "result") * 3:  # A refused upload counts too.
        assert post(session, action, b"bad").status_code == 422
    with (
        patch.object(RepositoryPolicy, "prepare") as prepare,
        patch.object(session.engine, "_stage") as stage,
    ):
        assert session.get("base").status_code == 429
        assert session.get("packages").status_code == 429
        for action in ("checkpoint", "result"):
            assert post(session, action, b"x").status_code == 429
    assert not prepare.called and not stage.called and not standin.requests
    assert post(session, "heartbeat").status_code == 200
    # Another task starts from zero.
    session.engine.cancel(1)
    session.submit()
    session.core.runner.tick()
    job, token = session.backend.launches[1]
    reply = session.client.get(
        task_path(2, job.session_id, "base"),
        headers={"Authorization": f"Bearer {token.get_secret_value()}"},
    )
    assert reply.status_code == 200


# API-8
@pytest.mark.usefixtures("validation_cli")
def test_total_leaves_room_for_lost_replies(tmp_path: Path, standin: Standin) -> None:
    """Every costly call may be sent three times, like the worker's short reports."""
    session = Session(tmp_path, standin)
    ready(session)
    for _ in range(3):
        assert session.get("base").status_code == 200
    standin.replies[B.path] = answer(b"", "503 Busy")
    for _ in range(2):
        assert session.get("packages").status_code == 503
    standin.serve((B, b"b" * 100))
    for _ in range(20):  # The core only repeats its list, so this costs nothing.
        assert session.get("packages").status_code == 200
    for action in ("checkpoint", "result"):
        for _ in range(3):
            assert post(session, action, b"bad").status_code == 422
    assert session.engine.get(1).state == State.RUNNING


# API-8
@pytest.mark.usefixtures("validation_cli")
def test_a_call_without_the_token_uses_nothing_up(
    tmp_path: Path, standin: Standin
) -> None:
    session = Session(tmp_path, standin)
    for _ in range(20):
        assert session.get("base", token="wrong").status_code == 401
    assert session.get("base").status_code == 200
