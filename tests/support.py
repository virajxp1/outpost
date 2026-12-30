"""Shared test helpers. Fixtures live in conftest.py."""

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cache, partial
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from outpost.adapters.git import AUTHOR_FLAGS, MESSAGE, git
from outpost.db.queue import Task
from outpost.features.handoff import Work
from outpost.features.tasks import TaskEngine
from outpost.kernel.tasks import MAX_INT32


@dataclass
class Clock:
    """A controllable core clock in Unix seconds."""

    now: float = 0

    def __call__(self) -> float:
        return self.now


@contextmanager
def core_clock(clock: Clock) -> Generator[None]:
    """Use the same task clock for the engine and its retry queue."""
    with patch("outpost.app.TaskEngine", partial(TaskEngine, clock=clock)):
        yield


def core(path: Path, capacity: int, **options: Any) -> TaskEngine:
    """Open a claiming core. Claims need a daily budget, so set a high one."""
    engine = TaskEngine(
        path, capacity=capacity, admit=lambda _: example_bundle()[0], **options
    )
    if engine.daily_budget() is None:
        engine.set_daily_budget(MAX_INT32)
    return engine


@cache
def example_bundle() -> tuple[str, str, bytes]:
    """One real base and proposal shared by the offline lifecycle tests."""
    with TemporaryDirectory() as temp:
        return proposal(Path(temp))


def proposal(repo: Path) -> tuple[str, str, bytes]:
    git(repo, "init", "--template=", "--object-format=sha1", "-b", "result")

    def commit(message: str) -> str:
        git(
            repo,
            *AUTHOR_FLAGS,
            "commit",
            "--allow-empty",
            "-m",
            message,
        )
        return git(repo, "rev-parse", "HEAD").decode().strip()

    base = commit("base")
    tip = commit(MESSAGE)
    return (
        base,
        tip,
        git(repo, "bundle", "create", "--version=2", "-", "refs/heads/result"),
    )


def report(engine: TaskEngine, number: int, session: str, token: str, data: bytes):
    """Report passed checks for this bundle, as the worker of a real task does."""
    if engine.get(number).checks:
        tip = data.splitlines()[1].split()[0]
        engine.record_checked(number, session, token, tip)


def accept(
    engine: TaskEngine,
    number: int,
    session: str,
    token: str | None = None,
    data: bytes | None = None,
) -> Task:
    if token is None:
        token = engine.issue_token(number, session).get_secret_value()
    data = data or example_bundle()[2]
    report(engine, number, session, token, data)
    return engine.accept_work(
        number,
        session,
        token,
        BytesIO(data),
        max_bytes=65536,
        max_commits=1,
    )


class Publisher:
    """Idempotent fake publisher with controllable retry failure."""

    def __init__(self) -> None:
        self.recovered: list[Work] = []
        self.published: list[Work] = []
        self.drafts: dict[int, str] = {}
        self.retry = False

    def recover(self, work: Work) -> None:
        self.recovered.append(work)

    def publish(self, work: Work) -> str | None:
        self.published.append(work)
        url = self.drafts.setdefault(
            work.assignment.number,
            f"https://github.com/org/repo/pull/{len(self.drafts) + 1}",
        )
        if self.retry:
            raise OSError
        return url
