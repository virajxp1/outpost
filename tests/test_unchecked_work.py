"""CHECK-10. Work whose checks did not pass never leaves the core.

The real worker code talks to the real core. Only GitHub, Docker and OpenCode are
replaced.
"""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from support import Clock
from support_worker import commit
from test_continuation import Review
from test_core_api import TASK, wired
from test_publication import REF
from test_real_worker import MODEL, Workspace
from test_repositories import BRANCH

from outpost.adapters.compute.devcontainer import Snapshot, Worker
from outpost.adapters.git import ChangeRefused, refusal_text
from outpost.adapters.github import Base, Target
from outpost.features import handoff
from outpost.kernel.images import Environment
from outpost.kernel.stops import Stop
from outpost.kernel.tasks import State, TaskConflict, TaskView
from outpost.worker import main, repository

pytestmark = pytest.mark.usefixtures("validation_cli")
CHECK = "test ! -e package.json"
HOSTILE = {"package.json": "{}\n"}
LIMIT = 120  # The time limit of TASK.
LIMITS = {"max_bytes": 1 << 20, "max_commits": 1}


class Origin(Review):
    """GitHub, which returns the branch that was pushed to it."""

    def __init__(self, folder: Path) -> None:
        base, data = commit(folder / "source", {"README.md": "x\n"})
        super().__init__(base)
        self.bundle = data.replace(b"refs/heads/base", f"refs/heads/{BRANCH}".encode())
        self.pushed = b""

    def fetch(self, repository: str, base: Base) -> bytes:
        self.authenticate(repository, "fetch")
        return self.pushed if base.ref == REF else self.bundle

    def apply(self, target: Target, bundle: bytes | None) -> None:
        super().apply(target, bundle)
        self.pushed = bundle or self.pushed


class Site:
    def __init__(self, folder: Path) -> None:
        self.folder, self.clock = folder, Clock(10 * 86400)
        self.remote = Origin(folder)
        self.core, self.backend, self.owner = wired(
            folder / "db", self.remote, clock=self.clock
        )
        self.backend.checks = (CHECK,)
        self.engine = self.core.runner.engine
        self.sent: list[str] = []
        self.opened = 0

    def start(self, parent: int = 0) -> None:
        """Submit a task, or continue one, and claim it."""
        path = f"/tasks/{parent}/continue" if parent else "/tasks"
        body = dict(TASK, context="note") if parent else TASK
        assert self.owner.post(path, json=body).status_code == 201
        self.core.runner.tick()

    @property
    def session(self) -> tuple[int, str, str]:
        job, token = self.backend.launches[-1]
        return job.number, job.session_id, token.get_secret_value()

    def request(self, action: str, body: bytes) -> bytes:
        """Answer as `Job.request` does."""
        self.sent.append(action)
        number, session, token = self.session
        reply = TestClient(self.core.worker).request(
            "GET" if action in ("base", "files") else "POST",
            f"/tasks/{number}/{session}/{action}",
            content=body,
            headers={"Authorization": f"Bearer {token}"},
        )
        if reply.status_code != 200:
            raise (PermissionError if reply.status_code < 500 else OSError)(action)
        return reply.content

    @contextmanager
    def container(self, snapshot: Snapshot) -> Generator[Worker]:
        self.opened += 1
        folder = self.folder / f"container-{self.opened}"
        folder.mkdir()
        space = Workspace(folder)
        space.load(snapshot)
        yield cast(Worker, cast(Any, space))

    def work(self, files: dict[str, str]) -> Exception | None:
        """Run the worker of the last task. Its agent writes these files."""
        self.sent.clear()

        def write(*_: object) -> None:
            for name, text in files.items():
                (self.folder / f"container-{self.opened}" / name).write_text(text)

        with patch.object(main, "server") as server:
            agent = server.return_value.__enter__.return_value
            agent.exited.return_value = False
            agent.converse.side_effect = write
            try:
                main.run_real(
                    self.request,
                    self.backend.launches[-1][0].base,
                    "Fix it.",
                    launch=self.container,
                    live_model=MODEL,
                    environment=Environment(image="node-22-alpine", checks=(CHECK,)),
                    activity=lambda: None,
                )
            except Exception as error:
                return error
        return None

    def end(self, state: State = State.LOST) -> None:
        """Let the worker go silent, or let the task's time run out."""
        self.clock.now += 61 if state == State.LOST else LIMIT
        for _ in range(3):
            self.core.runner.tick()
            self.clock.now += 61

    def view(self, number: int) -> TaskView:
        return self.engine.view(number)


@pytest.fixture(params=["first", "continued"])
def site(request: pytest.FixtureRequest, tmp_path: Path) -> Site:
    """A core with one running task. A continued one already has a checked draft."""
    site = Site(tmp_path)
    site.start()
    if request.param == "continued":
        assert site.work({"a.ts": "x\n"}) is None
        site.core.runner.tick()
        assert site.view(1).state == State.SUCCEEDED
        assert site.remote.writes == ["push", "draft"]
        site.start(1)
    return site


ENDS = pytest.mark.parametrize("end", [State.LOST, State.EXPIRED])


def unpublished(site: Site) -> Callable[[], None]:
    """Return a check that nothing was sent to GitHub from now on."""
    before = list(site.remote.writes), dict(site.remote.refs()), len(site.remote.texts)

    def check() -> None:
        remote = site.remote
        assert (remote.writes, remote.refs(), len(remote.texts)) == before

    return check


def test_change_that_only_the_worker_refuses_is_never_published(site: Site) -> None:
    """The two rule checks can disagree. The checks never ran on this commit."""
    nothing_sent = unpublished(site)
    number = site.session[0]

    def refuse(*_: object) -> None:
        raise ChangeRefused("json", "package.json")

    with patch.object(repository, "check_changes", refuse):
        failure = site.work(HOSTILE)
    assert isinstance(failure, ChangeRefused)
    assert not {"checked", "checkpoint", "result"} & set(site.sent)
    # The task ends at once, with the rule and without a name from the worker.
    view = site.view(number)
    assert (view.state, view.reason) == (State.FAILED, refusal_text("json"))
    site.end()
    nothing_sent()


def stored(site: Site, files: dict[str, tuple[bytes, bool] | None]) -> bytes:
    """A valid commit on the task's base, made without the worker's own rules."""
    repo = site.folder / f"made-{len(list(site.folder.glob('made-*')))}"
    base = site.backend.launches[-1][0].base
    found = repository.checkout_real(repo, site.request("base", b""), base)
    assert found
    return repository.commit_files(repo, base, files)


def tip(data: bytes) -> bytes:
    return data.splitlines()[1].split()[0]


@ENDS
@pytest.mark.parametrize("record", ["none", "other"])
def test_core_keeps_no_work_without_a_record(
    site: Site, record: str, end: State
) -> None:
    """A worker that skips the checks, or names another commit, gets nowhere."""
    nothing_sent = unpublished(site)
    number = site.session[0]
    site.request("ready", b"")
    data = stored(site, {"package.json": (b"{}\n", False)})
    if record == "other":
        site.request("checked", tip(stored(site, {"a.md": (b"x\n", False)})))
    for action in ("checkpoint", "result"):
        with pytest.raises(PermissionError):
            site.request(action, data)
    assert site.view(number).state == State.RUNNING
    assert site.engine.saved_work(number, final=False) is None
    site.end(end)
    assert site.view(number).state == end
    nothing_sent()


@pytest.mark.parametrize(
    ("end", "pinned"),
    [
        (State.FAILED, False),
        *((end, pinned) for end in (State.LOST, State.EXPIRED) for pinned in (0, 1)),
    ],
)
def test_stored_work_without_a_record_is_refused(
    site: Site, end: State, pinned: bool
) -> None:
    """Work that an earlier version saved, before the core kept such a record."""
    nothing_sent = unpublished(site)
    number = site.session[0]
    site.request("ready", b"")
    data = stored(site, {"b.ts": (b"x\n", False)})
    site.request("checked", tip(data))
    site.request("result" if end == State.FAILED else "checkpoint", data)
    if pinned:
        site.clock.now += 61 if end == State.LOST else LIMIT
        site.engine.sweep()
        assert site.engine.select_recovery(number)
    with site.engine._queue.write() as db:  # pyright: ignore[reportPrivateUsage]
        connection = db.connection()
        connection.exec_driver_sql("DROP TRIGGER immutable_checked_tip")
        connection.exec_driver_sql("UPDATE task SET checked_tip = NULL")
    site.end(end)
    view = site.view(number)
    assert view.state == end
    if end == State.FAILED:
        assert view.reason == "The worker did not report passed checks on this commit"
    else:
        assert site.engine.get(number).recovered
    nothing_sent()


@ENDS
def test_checked_work_is_still_recovered(site: Site, end: State) -> None:
    number = site.session[0]
    site.request("ready", b"")
    data = stored(site, {"b.ts": (b"x\n", False)})
    site.request("checked", tip(data))
    site.request("checkpoint", data)
    site.end(end)
    assert site.view(number).state == end
    assert site.remote.refs()[REF]["sha"] == tip(data).decode()
    if number == 2:
        text = site.remote.texts[-1]
        assert text and tip(data).decode() in text
        # The core did not see the checks itself, so the draft may not claim that.
        assert "worker reported" in text and "did not check that itself" in text


def test_record_is_for_one_commit_of_a_running_task(site: Site) -> None:
    first, other = b"a" * 40, b"b" * 40
    with pytest.raises(PermissionError):
        site.request("checked", first)  # Not ready yet.
    site.request("ready", b"")
    for bad in (b"", b"a" * 39, b"A" * 40, first + b"\n", b"passed"):
        with pytest.raises(PermissionError):
            site.request("checked", bad)
    assert site.engine.get(site.session[0]).checked_tip is None
    site.request("checked", first)
    site.request("checked", first)  # The reply was lost.
    with pytest.raises(PermissionError):
        site.request("checked", other)
    assert site.engine.get(site.session[0]).checked_tip == first.decode()


# TASK-21
def test_giving_up_opens_no_way_to_publish(site: Site) -> None:
    nothing_sent = unpublished(site)
    number, session, token = site.session
    site.request("ready", b"")
    data = stored(site, {"b.ts": (b"x\n", False)})
    site.request("stop", Stop.FAILED.value.encode())
    for action, body in (
        *(("checked", tip(data)), ("checkpoint", data)),
        *(("result", data), ("stop", Stop.FAILED.value.encode())),
    ):
        with pytest.raises(PermissionError):
            site.request(action, body)
    assert site.engine.get(number).checked_tip is None and session and token
    site.end()
    assert site.view(number).state == State.FAILED
    nothing_sent()


@pytest.mark.parametrize("stored", [True, False])
def test_lost_answer_to_the_report_keeps_the_work(site: Site, stored: bool) -> None:
    """Without the report the core takes no checkpoint, so an hour of work is lost."""
    number, send, lost = site.session[0], site.request, [1, 1]

    def flaky(action: str, body: bytes) -> bytes:
        if action == "checked" and lost:
            lost.pop()
            if stored:
                send(action, body)
            raise OSError
        return send(action, body)

    with patch.object(site, "request", flaky), patch.object(main, "sleep"):
        assert site.work({"b.ts": "x\n"}) is None
    site.core.runner.tick()
    assert site.view(number).state == State.SUCCEEDED and not lost


# TASK-21
def test_giving_up_during_the_upload_keeps_the_work(site: Site) -> None:
    """The connection broke, but the core is still validating the checkpoint."""
    number = site.session[0]
    site.request("ready", b"")
    data = stored(site, {"b.ts": (b"x\n", False)})
    site.request("checked", tip(data))
    stage = handoff.stage

    def interrupted(*args: Any, **options: Any) -> Any:
        site.request("stop", Stop.FAILED.value.encode())
        return stage(*args, **options)

    with patch.object(handoff, "stage", interrupted):
        site.request("checkpoint", data)
    site.end()
    assert site.view(number).state == State.LOST
    assert site.remote.refs()[REF]["sha"] == tip(data).decode()
    logs = [event.log for event in site.engine.updates(number, 0)[0]]
    assert Stop.FAILED.value in logs


def test_task_without_checks_has_no_record(tmp_path: Path) -> None:
    """The disposable worker runs its own test and keeps its path."""
    site = Site(tmp_path)
    site.backend.checks = ()
    site.start()
    site.request("ready", b"")
    with pytest.raises(PermissionError):
        site.request("checked", b"a" * 40)
    number, session, token = site.session
    data = stored(site, {"b.ts": (b"x\n", False)})
    with pytest.raises(TaskConflict):
        site.engine.record_checked(number, session, token, tip(data))
    site.engine.accept_work(number, session, token, BytesIO(data), **LIMITS)
    site.core.runner.tick()
    assert site.view(1).state == State.SUCCEEDED and site.remote.texts == [None]
