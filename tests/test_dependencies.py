"""The core serves one task's packages to its worker, and nothing else."""

import asyncio
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from support_packages import Standin, answer, certificate, entry, lockfile, package
from support_worker import AUTHOR
from test_cli_flow import SECRET
from test_repositories import BRANCH, POLICY, REPO, Fixture
from test_runner import Fake

from outpost import app
from outpost.adapters.git import git
from outpost.app import Core
from outpost.features.dependencies import Dependencies, PackageFile
from outpost.features.packages import PackageCache
from outpost.features.repositories import RepositoryPolicy
from outpost.kernel.routes import task_path
from outpost.kernel.tasks import State, TaskRequest

A, B, OTHER = (package(name, data=name.encode() * 100) for name in "abz")


def pinned(name: str) -> dict[str, object]:
    return {f"node_modules/{name}": entry(name, data=name.encode() * 100)}


@pytest.fixture(scope="session")
def trusted(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return certificate(tmp_path_factory.mktemp("tls"))


@pytest.fixture
def standin(trusted: Path) -> Generator[Standin]:
    server = Standin(trusted)
    server.serve(*((item, item.name.encode() * 100) for item in (A, B, OTHER)))
    with server.running():
        yield server


class Session:
    """One task whose repository has a lockfile in two folders."""

    def __init__(
        self, root: Path, standin: Standin, files: dict[str, bytes] | None = None
    ) -> None:
        source = root / "source"
        source.mkdir()
        git(source, "init", "--template=", "--object-format=sha1", "-b", BRANCH)
        files = files or {
            "package-lock.json": lockfile(pinned("a")),
            "web/package-lock.json": lockfile(pinned("a") | pinned("b")),
        }
        for name, data in files.items():
            (source / name).parent.mkdir(exist_ok=True)
            (source / name).write_bytes(data)
        git(source, "add", "-A")
        git(source, *AUTHOR, "commit", "-m", "base")
        base = git(source, "rev-parse", "HEAD").decode().strip()
        remote = Fixture(base)
        remote.bundle = git(
            source, "bundle", "create", "--version=2", "-", f"refs/heads/{BRANCH}"
        )
        self.cache, self.backend = PackageCache(root / "cache"), Fake()
        self.files, self.leases = root / "cache/files", root / "cache/leases"
        self.dependencies = Dependencies(self.cache, (".", "web"), standin.registry())
        self.core = Core(
            root / "queue",
            SecretStr(SECRET),
            POLICY,
            remote.app(),
            self.backend,
            {},
            dependencies=self.dependencies,
        )
        self.engine = self.core.runner.engine
        self.engine.set_daily_budget(100)
        self.submit()
        self.core.runner.tick()
        job, token = self.backend.launches[0]
        self.session, self.token = job.session_id, token.get_secret_value()
        self.client = TestClient(self.core.worker)

    def submit(self) -> None:
        self.engine.submit(
            TaskRequest(
                repository=REPO, prompt="x", budget_cents=5, time_limit_seconds=3600
            )
        )

    def get(self, action: str, session: str = "", token: str = "") -> Any:
        return self.client.get(
            task_path(1, session or self.session, action),
            headers={"Authorization": f"Bearer {token or self.token}"},
        )


# INSTALL-1
def test_worker_gets_the_files_of_its_lockfiles(
    tmp_path: Path, standin: Standin
) -> None:
    session = Session(tmp_path, standin)
    listed = session.get("packages")
    assert listed.status_code == 200
    assert listed.json() == {A.path: A.digest, B.path: B.digest}
    for item in (A, B):
        assert (
            session.get(f"packages/{item.digest}").content == item.name.encode() * 100
        )
    with patch.object(RepositoryPolicy, "prepare") as again:
        assert session.get("packages").json() == listed.json()  # A lost reply.
    assert not again.called
    assert len(standin.requests) == 2 and len(list(session.leases.iterdir())) == 1


# INSTALL-2: can one task affect another?
def test_worker_learns_nothing_about_other_files(
    tmp_path: Path, standin: Standin
) -> None:
    session = Session(tmp_path, standin)
    with session.cache.hold([OTHER], standin.registry()):
        pass
    before = session.get(f"packages/{A.digest}")
    session.get("packages")
    asked = [OTHER.digest, "0" * 128, A.digest.upper(), "x", "..", "%2e%2e%2fleases"]
    replies = [session.get(f"packages/{name}") for name in asked]
    seen = {(r.status_code, r.content, *sorted(r.headers.items())) for r in replies[:4]}
    assert len(seen) == 1 and before.status_code == 503
    assert replies[0].status_code == 403
    assert all(reply.status_code in (403, 404) for reply in replies)
    # No method can change the cache.
    for method in ("PUT", "POST", "DELETE", "PATCH"):
        reply = session.client.request(
            method,
            task_path(1, session.session, f"packages/{A.digest}"),
            content=b"x",
            headers={"Authorization": f"Bearer {session.token}"},
        )
        assert reply.status_code in (404, 405)
    assert {p.name for p in session.files.iterdir()} == {
        A.digest,
        B.digest,
        OTHER.digest,
    }


# INSTALL-2
def test_packages_need_the_session_token(tmp_path: Path, standin: Standin) -> None:
    session = Session(tmp_path, standin)
    for action in ("packages", f"packages/{A.digest}"):
        assert session.get(action, token="wrong").status_code == 401
        assert session.get(action, session="f" * 32).status_code == 401
    assert not standin.requests


# INSTALL-3: can a wrong or swapped file be used?
def test_changed_cache_file_is_not_served(tmp_path: Path, standin: Standin) -> None:
    session = Session(tmp_path, standin)
    session.get("packages")
    (session.files / A.digest).write_bytes(b"swapped")
    reply = session.get(f"packages/{A.digest}")
    assert reply.status_code == 503 and not reply.content
    assert session.get(f"packages/{B.digest}").status_code == 200


# INSTALL-4
def test_refused_lockfile_ends_the_task(tmp_path: Path, standin: Standin) -> None:
    bad = entry("a", data=b"x") | {"resolved": "http://169.254.169.254/a.tgz"}
    files = {
        "package-lock.json": lockfile(pinned("a")),
        "web/package-lock.json": lockfile({"node_modules/a": bad}),
    }
    session = Session(tmp_path, standin, files)
    assert session.get("packages").status_code == 403
    assert session.engine.get(1).state == State.FAILED
    owner = TestClient(
        session.core.owner, headers={"Authorization": "Bearer " + SECRET}
    )
    assert "Dependencies refused" in owner.get("/tasks/1/events?after=0").text
    assert session.get("packages").status_code == 401 and not standin.dialed


# INSTALL-4
def test_two_folders_cannot_disagree_about_a_file(
    tmp_path: Path, standin: Standin
) -> None:
    files = {
        "package-lock.json": lockfile(pinned("a")),
        "web/package-lock.json": lockfile(
            {"node_modules/a": entry("a", data=b"other")}
        ),
    }
    session = Session(tmp_path, standin, files)
    assert session.get("packages").status_code == 403 and not standin.dialed


# INSTALL-4
def test_outage_is_not_a_refusal(tmp_path: Path, standin: Standin) -> None:
    session = Session(tmp_path, standin)
    standin.replies[B.path] = answer(b"", "503 Busy")
    assert session.get("packages").status_code == 503
    assert session.engine.get(1).state == State.STARTING
    assert not list(session.leases.iterdir())
    standin.serve((B, b"b" * 100))
    assert session.get("packages").status_code == 200


# INSTALL-5: cleanup after a kill.
def test_end_of_a_session_frees_the_cache(tmp_path: Path, standin: Standin) -> None:
    session = Session(tmp_path, standin)
    session.get("packages")
    assert len(list(session.leases.iterdir())) == 1
    session.engine.cancel(1)
    assert session.get(f"packages/{A.digest}").status_code == 401
    session.core.runner.tick()
    assert session.backend.deleted == [session.session]
    assert not list(session.leases.iterdir())


# INSTALL-5
def test_ended_download_does_not_block_the_next_task(
    tmp_path: Path, standin: Standin
) -> None:
    session = Session(tmp_path, standin)
    session.submit()
    waiting, finish = Event(), Event()

    def slow() -> list[bytes]:
        waiting.set()
        assert finish.wait(20)
        return [answer(b"a" * 100)]

    standin.replies[A.path] = slow
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(session.get, "packages")
        assert waiting.wait(10)
        # A repeated request neither waits nor starts a second download.
        assert session.get("packages").status_code == 503
        assert len(standin.requests) == 1
        session.engine.cancel(1)
        session.core.runner.tick()
        standin.serve((A, b"a" * 100))
        job, token = session.backend.launches[1]
        reply = session.client.get(
            task_path(2, job.session_id, "packages"),
            headers={"Authorization": f"Bearer {token.get_secret_value()}"},
        )
        assert reply.status_code == 200 and not first.done()
        finish.set()
        assert first.result(timeout=20).status_code == 401
    assert len(list(session.leases.iterdir())) == 1


# INSTALL-2
def test_slow_readers_cannot_fill_the_cores_memory(
    tmp_path: Path, standin: Standin
) -> None:
    session = Session(tmp_path, standin)
    session.get("packages")
    held = session.dependencies
    open_reads = [held.read(session.session, A.digest) for _ in range(4)]
    assert session.get(f"packages/{A.digest}").status_code == 503
    open_reads[0].done()
    for _ in range(9):  # Each finished reply gives its place back.
        assert session.get(f"packages/{A.digest}").content == b"a" * 100


# INSTALL-2
def test_file_counts_as_open_until_it_is_sent() -> None:
    data, sent = b"x" * (5 << 19), list[bytes]()
    done = MagicMock()

    async def send(message: Any) -> None:
        done.assert_not_called()
        sent.append(message.get("body", b""))
        if fail and len(sent) == 2:
            raise OSError("the worker is gone")

    for fail in (False, True):
        sent.clear()
        done.reset_mock()
        reply = app._PackageReply(PackageFile(data, done))  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(OSError) if fail else nullcontext():
            asyncio.run(reply({}, AsyncMock(), send))
        done.assert_called_once()
        assert fail or (b"".join(sent) == data and max(map(len, sent)) == 1 << 20)


# INSTALL-5
def test_cancel_during_a_download_frees_the_cache(
    tmp_path: Path, standin: Standin
) -> None:
    session = Session(tmp_path, standin)

    def cancelled() -> list[bytes]:
        session.engine.cancel(1)
        session.core.runner.tick()
        return [answer(b"a" * 100)]

    standin.replies[A.path] = cancelled
    assert session.get("packages").status_code == 401
    assert session.backend.deleted and not list(session.leases.iterdir())
