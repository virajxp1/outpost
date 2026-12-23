"""Shared test helpers. Fixtures live in conftest.py."""

from dataclasses import dataclass
from functools import cache
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from outpost.adapters.git import git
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
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "--allow-empty",
            "-m",
            message,
        )
        return git(repo, "rev-parse", "HEAD").decode().strip()

    base = commit("base")
    tip = commit("repair")
    return (
        base,
        tip,
        git(repo, "bundle", "create", "--version=2", "-", "refs/heads/result"),
    )


def accept(
    engine: TaskEngine, number: int, session: str, token: str | None = None
) -> Task:
    if token is None:
        token = engine.issue_token(number, session).get_secret_value()
    return engine.accept_work(
        number,
        session,
        token,
        BytesIO(example_bundle()[2]),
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
