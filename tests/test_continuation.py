"""CONT-1 CONT-2 PUB-8. Real Git histories and private queue, offline transport."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from support import Clock, accept, example_bundle, report
from test_bundles import bundle, commit, git
from test_core_api import TASK, wired
from test_publication import FAILED_RULE, REF, REPO, Backend, Remote
from test_repositories import POLICY
from test_runner import Fake, save_checkpoint

from outpost.adapters.github import Base, Target
from outpost.app import Core
from outpost.features.installation import stop_marker
from outpost.features.runner import Runner
from outpost.features.tasks import SessionDenied, TaskEngine
from outpost.kernel.draft_text import PANEL_WARNING, UNPLACED, WARNING
from outpost.kernel.tasks import Signal, State, TaskConflict, TaskRequest

pytestmark = pytest.mark.usefixtures("validation_cli")


def request(n: int) -> TaskRequest:
    return TaskRequest(
        repository=REPO,
        prompt=f"change {n}",
        budget_cents=n + 5,
        time_limit_seconds=n * 60,
    )


class Review(Remote):
    lag = False

    def fetch(self, repository: str, base: Base) -> bytes:
        self.authenticate(repository, "fetch")
        assert (base.ref, base.origin) == (REF, self.base)
        return example_bundle()[2].replace(b"refs/heads/result", REF.encode(), 1)

    def apply(self, target: Target, bundle: bytes | None) -> None:
        if not self.pulls:
            return super().apply(target, bundle)
        assert bundle and target.head == self.refs()[REF]["sha"]
        assert target.ref == REF and target.head == self.pulls[0].tip
        self.move(target.tip)
        if not self.lag:
            self.pulls[0] = replace(self.pulls[0], tip=target.tip)
        self.writes.append("push")


def opened(path: Path, clock: Clock, remote: Remote) -> TaskEngine:
    def check(number: int) -> tuple[str, str | None]:
        return Backend(engine, remote, path).publisher.continuation_base(number)

    engine = TaskEngine(
        path / "db",
        capacity=1,
        clock=clock,
        admit=lambda _: remote.base,
        continue_base=check,
    )
    if engine.daily_budget() is None:
        engine.set_daily_budget(20)
    return engine


def test_chain(tmp_path: Path, clock: Clock) -> None:
    remote = Review()
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "result")
    git(repo, "bundle", "unbundle", "-", data=example_bundle()[2])
    sessions: set[str] = set()
    deliveries: set[str] = set()
    old = ""
    for n in (1, 2, 3):
        engine = opened(tmp_path, clock, remote)
        if n == 1:
            engine.submit(request(n))
            data = example_bundle()[2]
            git(repo, "reset", "--hard", example_bundle()[1])
        else:
            engine.continue_task(n - 1, request(n), context="private note")
            engine = opened(tmp_path, clock, remote)
            assert "private note" in engine.get(n).request.prompt
            assert "private note" not in repr(engine.get(n))
            commit(repo, f"file{n}")
            data = bundle(repo)
        task = engine.claim()
        assert task and task.session_id and task.number == n
        assert task.request.budget_cents == 5 + n
        assigned = engine.assignment(n)
        assert assigned and assigned.ref == REF
        if n > 1:
            assert assigned.base == remote.pulls[0].tip
            with pytest.raises(SessionDenied):
                engine.check_worker(n, task.session_id, old)
        sid = task.session_id
        sessions.add(sid)
        engine.signal(n, sid, Signal.READY)
        old = engine.issue_token(n, sid).get_secret_value()
        charge = engine.reserve(n, sid, n)
        assert charge
        engine.settle(charge, n)
        engine.accept_work(n, sid, old, BytesIO(data), max_bytes=65536, max_commits=1)
        work = engine.accepted_work(n)
        assert work
        url = deliver(engine, remote, tmp_path, n)
        assert url == f"https://github.com/{REPO}/pull/8"
        engine.finish_publication(n, url)
        item = engine.inbox.pending(n, "local")
        assert item and engine.inbox.ack(n, "local", item["id"])
        deliveries.add(item["id"])
    assert len(deliveries) == len(sessions) == 3
    assert engine.spent_today() == 6 and [engine.spent(i) for i in (1, 2, 3)] == [
        1,
        2,
        3,
    ]
    assert remote.writes == ["push", "draft", "push", "push"]
    assert remote.live(None).tip == remote.base
    check_refusals(engine, remote)


def send(engine: TaskEngine, remote: Review, path: Path, n: int) -> str | None:
    work = engine.accepted_work(n)
    assert work
    return Backend(engine, remote, path).publisher.publish(work)


def continued(
    path: Path, clock: Clock, remote: Review, *, lost: bool = False
) -> TaskEngine:
    """Ship a first task, then save its continuation. Both have checks."""
    engine = opened(path, clock, remote)
    engine.submit(request(1))
    repo = path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "result")
    git(repo, "bundle", "unbundle", "-", data=example_bundle()[2])
    git(repo, "reset", "--hard", example_bundle()[1])
    for n, data in ((1, example_bundle()[2]), (2, b"")):
        if n == 2:
            engine.continue_task(1, request(2), context="note")
            commit(repo, "package.json", "{}")
            data = bundle(repo)
        task = engine.claim(managed=True, checks=(f"check {n}",))
        assert task and task.session_id
        engine.signal(n, task.session_id, Signal.READY)
        if n == 2 and lost:
            token = engine.issue_token(n, task.session_id).get_secret_value()
            report(engine, n, task.session_id, token, data)
            engine.save_checkpoint(
                *(n, task.session_id, token, BytesIO(data)),
                max_bytes=65536,
                max_commits=1,
            )
            continue
        accept(engine, n, task.session_id, data=data)
        if n == 1:
            engine.finish_publication(1, send(engine, remote, path, 1))
            engine.mark_cleaned(1)
    return engine


# CHECK-8
def test_continuation_updates_the_text_of_its_draft(
    tmp_path: Path, clock: Clock
) -> None:
    remote = Review()
    engine = continued(tmp_path, clock, remote)
    first = remote.texts[0]
    assert first and "check 1" in first and WARNING not in first
    remote.race = "describe"  # GitHub fails once, after the push.
    with pytest.raises(OSError):
        send(engine, remote, tmp_path, 2)
    clock.now += 300
    assert send(engine, remote, tmp_path, 2)
    assert remote.writes == ["push", "draft", "push"]
    second = remote.texts[-1]
    assert len(remote.texts) == 2 and second and remote.pulls[0].tip in second
    assert "check 2" in second and "check 1" not in second and WARNING in second
    assert not [e.log for e in engine.updates(2, 0)[0] if e.log]


# CHECK-8
def test_damaged_text_is_left_alone_and_the_panel_warns(
    tmp_path: Path, clock: Clock
) -> None:
    remote = Review()
    engine = continued(tmp_path, clock, remote)
    remote.placed = False
    for _ in range(2):  # A crash before the outcome was stored repeats this.
        assert send(engine, remote, tmp_path, 2)
    logs = [e.log for e in engine.updates(2, 0)[0] if e.log]
    assert logs == [UNPLACED, PANEL_WARNING] and len(remote.texts) == 1


# CHECK-7 CHECK-8
@pytest.mark.parametrize("placed", [True, False])
def test_recovered_continuation_updates_the_text(
    tmp_path: Path, clock: Clock, placed: bool
) -> None:
    """The worker was lost after its checks passed, so its work is still pushed."""
    remote = Review()
    engine = continued(tmp_path, clock, remote, lost=True)
    remote.placed = placed
    clock.now += 3600
    engine.sweep()
    assert engine.get(2).state in (State.LOST, State.EXPIRED)
    assert engine.select_recovery(2)
    work = engine.checkpoint(2)
    assert work
    Backend(engine, remote, tmp_path).publisher.recover(work)
    assert remote.writes == ["push", "draft", "push"]
    logs = [e.log for e in engine.updates(2, 0)[0] if e.log]
    if placed:
        text = remote.texts[-1]
        assert text and work.tip in text and WARNING in text and not logs
    else:
        assert logs == [UNPLACED, PANEL_WARNING] and len(remote.texts) == 1


def check_refusals(engine: TaskEngine, remote: Remote) -> None:
    engine.set_daily_budget(6)
    with pytest.raises(TaskConflict, match="daily"):
        engine.continue_task(3, request(4), context="note")
    engine.set_daily_budget(20)
    tip = remote.pulls[0].tip
    del remote.refs()[REF]
    for missing in (True, False):
        if not missing:
            remote.move("d" * 40)
        reason = "Branch does not exist" if missing else "Branch is not at"
        with pytest.raises(TaskConflict, match=reason):
            engine.continue_task(3, request(4), context="note")
        assert engine.last_number() == 3
    remote.move(tip)

    def attempt(_: int) -> bool:
        try:
            engine.continue_task(3, request(4), context="note")
            return True
        except TaskConflict:
            return False

    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(attempt, range(2))) == 1
    remote.fault = RuntimeError("private")
    with pytest.raises(OSError):
        engine.claim()
    remote.fault = None
    engine.retries.clear(4)
    remote.move("e" * 40)
    assert engine.claim() is None
    assert engine.get(4).state == State.QUEUED
    engine.cancel(4)
    remote.move(tip)
    assert engine.continue_task(3, request(5), context="note").number == 5


# CONT-3
def test_owner(tmp_path: Path) -> None:
    remote = Review()
    core, backend, owner = wired(tmp_path / "db", remote)
    engine = core.runner.engine
    owner.post("/tasks", json=TASK)
    path = "/tasks/1/continue"
    body = dict(TASK, context="approved")
    assert TestClient(core.owner).post(path, json=body).status_code == 401
    assert TestClient(core.worker).post(path, json=body).status_code == 404
    assert owner.post(path, json=body).status_code == 409
    core.runner.tick()
    engine.extend(1, 30)
    accept(engine, 1, *backend.ready(engine))
    core.runner.tick()
    assert owner.post(path, json=dict(body, origin="local")).status_code == 422
    body["time_limit_seconds"] = 85
    assert owner.post(path, json=body).json() == {"number": 2}
    assert engine.get(2).origin == "owner"
    core.runner.tick()
    assert engine.get(1).extra_seconds == 30
    child = engine.get(2)
    assert child.extra_seconds == 0 and child.request.time_limit_seconds == 85
    job, secret = backend.launches[1]
    worker = TestClient(core.worker)
    worker.headers["Authorization"] = "Bearer " + secret.get_secret_value()
    url = f"/tasks/2/{job.session_id}/base"
    assert worker.get(url).content.startswith(
        f"# v2 git bundle\n{job.base} refs/heads/base".encode()
    )
    remote.move("e" * 40)
    assert worker.get(url).status_code == 403


# PUB-8
def deliver(engine: TaskEngine, remote: Review, path: Path, n: int) -> str | None:
    work = engine.accepted_work(n)
    assert work
    publisher = Backend(engine, remote, path).publisher
    if n > 1:
        # Other tasks can still be admitted before the push.
        POLICY.check(remote.app(), POLICY.owner, REPO)
        tip = remote.pulls[0].tip

        # Look at each refusal without ending the task.
        def refused(*_: object) -> None:
            engine.retries.clear(n)

        with patch.object(engine, "refuse_publication", side_effect=refused) as refuse:
            del remote.refs()[REF]
            assert publisher.publish(work) is None
            remote.move("e" * 40)
            assert publisher.publish(work) is None
            remote.move(tip)
            pull = remote.pulls[0]
            remote.pulls[0] = replace(pull, number=99)
            assert publisher.publish(work) is None
            remote.pulls[0] = pull
        assert refuse.call_count == 3
    url = publisher.publish(work)
    assert publisher.publish(work) == url
    return url


# CONT-2 PUB-8
def test_parent_finishes_during_submission(tmp_path: Path) -> None:
    from test_core_api import shipping

    remote = Review()
    core, _ = shipping(tmp_path / "db", remote)
    runner = core.runner
    assert runner.engine.get(1).state == State.SHIPPING

    def verify(number: int) -> tuple[str, str | None]:
        runner.tick()
        return core.publisher.continuation_base(number)

    owner = TaskEngine(tmp_path / "db", continue_base=verify)
    child = owner.continue_task(1, request(2), context="summary")
    assert child.expected_draft and child.expected_draft == owner.get(1).draft_url


def finished(
    path: Path,
    clock: Clock | None = None,
    before_task: Callable[[], None] = lambda: None,
) -> tuple[Core, Fake, TestClient, Review]:
    """Publish task 1 so the owner can continue it."""
    remote = Review()
    core, backend, owner = wired(
        path / "db", remote, clock=clock, before_task=before_task
    )
    assert owner.post("/tasks", json=TASK).status_code == 201
    core.runner.tick()
    accept(core.runner.engine, 1, *backend.ready(core.runner.engine))
    core.runner.tick()
    assert core.runner.engine.get(1).state == State.SUCCEEDED
    return core, backend, owner, remote


def follow_up(path: Path) -> bytes:
    """One commit on top of the published result of task 1."""
    repo = path / "next"
    repo.mkdir()
    git(repo, "init", "-b", "result")
    git(repo, "bundle", "unbundle", "-", data=example_bundle()[2])
    git(repo, "reset", "--hard", example_bundle()[1])
    commit(repo, "next")
    return bundle(repo)


def ship(core: Core, backend: Fake, data: bytes) -> int:
    """Launch the queued continuation and accept its result, without a tick."""
    engine = core.runner.engine
    core.runner.tick()
    job, secret = backend.launches[-1]
    token = secret.get_secret_value()
    engine.worker_contact(job.number, job.session_id, token, Signal.READY)
    engine.accept_work(
        job.number, job.session_id, token, BytesIO(data), max_bytes=65536, max_commits=1
    )
    return job.number


FOLLOW = dict(TASK, context="approved")
CONTINUE = "/tasks/1/continue"


# FILE-9
def test_files_stay_with_their_task(tmp_path: Path) -> None:
    core, backend, owner = wired(tmp_path / "db", Review())
    engine = core.runner.engine

    def worker(number: int) -> tuple[TestClient, str]:
        job, secret = backend.launches[-1]
        assert job.number == number
        client = TestClient(core.worker)
        client.headers["Authorization"] = "Bearer " + secret.get_secret_value()
        return client, f"/tasks/{number}/{job.session_id}/files"

    assert owner.post("/tasks", json=TASK).is_success
    for name in ("shared", "private"):
        assert owner.put(f"/tasks/1/files/{name}", content=b"parent").is_success
    core.runner.tick()
    parent, old = worker(1)
    assert parent.put(old + "/output", content=b"parent").is_success
    accept(engine, 1, *backend.ready(engine))
    core.runner.tick()
    assert owner.post(CONTINUE, json=FOLLOW).json() == {"number": 2}
    # The same name is free again, before and after the claim.
    assert owner.put("/tasks/2/files/shared", content=b"child").is_success
    core.runner.tick()
    child, new = worker(2)
    assert child.get(new).json() == [{"name": "shared", "size": 5}]
    assert child.get(new + "/shared").content == b"child"
    for name in ("private", "output"):
        assert child.get(f"{new}/{name}").status_code == 404
    for route in (old, new.replace("/2/", "/1/")):
        assert child.get(route).status_code == 401
        assert child.get(route + "/private").status_code == 401
        assert child.put(route + "/x", content=b"x").status_code == 401
    assert owner.get("/tasks/2/files").json() == []
    assert child.put(new + "/output", content=b"child").is_success
    for number, data in ((1, b"parent"), (2, b"child")):
        assert owner.get(f"/tasks/{number}/files/output").content == data


# CONT-2
def test_retry_after_unpublished_attempt(tmp_path: Path) -> None:
    core, backend, owner, remote = finished(tmp_path)
    engine = core.runner.engine

    def reason(number: int) -> str:
        reply = owner.post(f"/tasks/{number}/continue", json=FOLLOW)
        assert reply.status_code == 409
        return reply.json()["detail"]

    assert owner.post(CONTINUE, json=FOLLOW).json() == {"number": 2}
    refused = owner.post(CONTINUE, json=FOLLOW)
    assert refused.status_code == 409 and "task 2" in refused.json()["detail"]
    core.runner.tick()
    engine.launch_failed(2, backend.launches[-1][0].session_id)
    assert (
        reason(2) == "Nothing published. Continue task 1 instead or submit a new task."
    )
    assert owner.post(CONTINUE, json=FOLLOW).json() == {"number": 3}
    # This attempt ships, but its push is refused and the branch stays put.
    data = follow_up(tmp_path)
    assert ship(core, backend, data) == 3
    pull = remote.pulls[0]
    remote.pulls[0] = replace(pull, draft=False)
    core.runner.tick()
    assert engine.get(3).state == State.FAILED
    remote.pulls[0] = pull
    assert (
        reason(3) == "Nothing published. Continue task 1 instead or submit a new task."
    )
    assert owner.post(CONTINUE, json=FOLLOW).json() == {"number": 4}
    core.runner.tick()
    job, secret = backend.launches[-1]
    base = TestClient(core.worker).get(
        f"/tasks/4/{job.session_id}/base",
        headers={"Authorization": "Bearer " + secret.get_secret_value()},
    )
    assert base.status_code == 200 and job.base == example_bundle()[1]
    assert ship(core, backend, data) == 4
    core.runner.tick()
    assert engine.get(4).draft_url == engine.get(1).draft_url
    stale = owner.post(CONTINUE, json=FOLLOW)
    assert stale.status_code == 409 and engine.last_number() == 4


# CONT-2
def test_lost_attempt_blocks_until_recovered(tmp_path: Path, clock: Clock) -> None:
    remote = Review()
    engine = opened(tmp_path, clock, remote)
    engine.submit(request(1))
    runner = Runner(engine, Backend(engine, remote, tmp_path))
    runner.tick()
    accept(engine, 1, *cast(Backend, runner.backend).ready(engine))
    runner.tick()
    engine.continue_task(1, request(2), context="note")
    runner.tick()
    job, secret = cast(Backend, runner.backend).launches[-1]
    token = secret.get_secret_value()
    engine.worker_contact(2, job.session_id, token, Signal.READY)
    engine.save_checkpoint(
        2,
        job.session_id,
        token,
        BytesIO(follow_up(tmp_path)),
        max_bytes=65536,
        max_commits=1,
    )
    clock.now = 60
    engine.sweep()
    assert engine.get(2).state == State.LOST
    with pytest.raises(TaskConflict, match="task 2"):
        engine.continue_task(1, request(3), context="note")
    runner.tick()
    assert engine.get(2).recovered and remote.pulls[0].tip == remote.refs()[REF]["sha"]
    assert len(remote.pulls) == 1
    child = engine.continue_task(2, request(3), context="note")
    assert child.expected_draft == engine.get(1).draft_url and child.root_number == 1


# CONT-4 TASK-15
def test_changed_branch_backs_off(
    tmp_path: Path, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    remote = Review()
    engine = opened(tmp_path, clock, remote)
    engine.submit(request(1))
    runner = Runner(engine, Backend(engine, remote, tmp_path))
    runner.tick()
    accept(engine, 1, *cast(Backend, runner.backend).ready(engine))
    runner.tick()
    engine.continue_task(1, request(2), context="note")
    tip = remote.pulls[0].tip
    remote.move("e" * 40)
    for _ in range(3):
        runner.tick()
    calls = len(remote.calls)
    runner.tick()
    assert len(remote.calls) == calls and engine.get(2).state == State.QUEUED
    assert "Task 2 is waiting: Branch is not at" in caplog.text
    remote.move(tip)
    clock.now += 300
    runner.tick()
    assert engine.get(2).state == State.STARTING


# PUB-8
def test_draft_head_lags_push(tmp_path: Path) -> None:
    core, backend, owner, remote = finished(tmp_path)
    engine = core.runner.engine
    assert owner.post(CONTINUE, json=FOLLOW).status_code == 201
    ship(core, backend, follow_up(tmp_path))
    remote.lag = True
    core.runner.tick()
    core.runner.tick()
    assert engine.get(2).state == State.SHIPPING
    assert remote.writes == ["push", "draft", "push"]
    # The branch listing can be the late one instead.
    tip = str(remote.refs()[REF]["sha"])
    remote.pulls[0] = replace(remote.pulls[0], tip=tip)
    remote.move(example_bundle()[1])
    engine.retries.clear(2)
    core.runner.tick()
    assert engine.get(2).state == State.SHIPPING
    remote.move(tip)
    engine.retries.clear(2)
    core.runner.tick()
    assert engine.get(2).draft_url == engine.get(1).draft_url
    assert remote.writes == ["push", "draft", "push"]


# CONT-2
def test_refusal_reasons(tmp_path: Path) -> None:
    core, _, owner, remote = finished(tmp_path)
    tip = remote.refs().pop(REF)

    def reason() -> str:
        reply = owner.post(CONTINUE, json=FOLLOW)
        assert reply.status_code == 409 and core.runner.engine.last_number() == 1
        return reply.json()["detail"]

    assert "Branch does not exist" in reason()
    remote.move("e" * 40)
    assert "Branch is not at the saved result of task 1" in reason()
    remote.move(str(tip["sha"]))
    draft = remote.pulls[0]
    for change in (replace(draft, open=False), replace(draft, draft=False)):
        remote.pulls[0] = change
        assert "Draft of task 1 was closed, merged or changed" in reason()
    remote.pulls[0] = draft
    reply = owner.post(CONTINUE, json=dict(FOLLOW, context="  "))
    assert reply.status_code == 422
    remote.paused = FAILED_RULE
    assert FAILED_RULE in reason()
    remote.paused = ""
    assert owner.post(CONTINUE, json=FOLLOW).status_code == 201
    assert remote.writes == ["push", "draft"]


# PUB-8
def test_late_branch_listing_after_success(tmp_path: Path) -> None:
    core, backend, owner, remote = finished(tmp_path)
    assert owner.post(CONTINUE, json=FOLLOW).status_code == 201
    ship(core, backend, follow_up(tmp_path))
    core.runner.tick()
    assert core.runner.engine.get(2).state == State.SUCCEEDED
    remote.move(example_bundle()[1])
    # An old listing refuses a continuation but does not stop the installation.
    assert owner.post("/tasks/2/continue", json=FOLLOW).status_code == 409
    assert owner.post("/tasks", json=TASK).status_code == 201


# CONT-2
def test_continue_pushed_failure(tmp_path: Path) -> None:
    core, backend, owner, remote = finished(tmp_path)
    engine = core.runner.engine
    assert owner.post(CONTINUE, json=FOLLOW).status_code == 201
    data = follow_up(tmp_path)
    ship(core, backend, data)
    remote.lag = True
    core.runner.tick()
    # The push landed, then the owner touched the draft before it was confirmed.
    tip = str(remote.refs()[REF]["sha"])
    draft = replace(remote.pulls[0], tip=tip)
    remote.pulls[0] = replace(draft, draft=False)
    core.runner.tick()
    assert engine.get(2).state == State.FAILED
    remote.pulls[0] = draft
    assert owner.post(CONTINUE, json=FOLLOW).status_code == 409
    assert owner.post("/tasks/2/continue", json=FOLLOW).json() == {"number": 3}
    core.runner.tick()
    assert backend.launches[-1][0].base == tip
    assert engine.get(3).expected_draft == engine.get(1).draft_url


# CONT-3
def test_move_during_transfer_is_no_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    core, backend, owner, remote = finished(tmp_path)
    assert owner.post(CONTINUE, json=FOLLOW).status_code == 201
    core.runner.tick()
    job, secret = backend.launches[-1]
    fetch = remote.fetch

    def moved(repository: str, base: Base) -> bytes:
        data = fetch(repository, base)
        return data.replace(job.base.encode(), b"e" * 40, 1)

    monkeypatch.setattr(remote, "fetch", moved)
    url = f"/tasks/2/{job.session_id}/base"
    headers = {"Authorization": "Bearer " + secret.get_secret_value()}
    worker = TestClient(core.worker)
    assert worker.get(url, headers=headers).status_code == 403
    # Only this task ends. Its branch can be continued again at once.
    view = core.runner.engine.view(2)
    assert view.state == State.FAILED and "another base" in (view.reason or "")
    assert not stop_marker(tmp_path / "db").exists()
    monkeypatch.setattr(remote, "fetch", fetch)
    assert owner.post(CONTINUE, json=FOLLOW).json() == {"number": 3}


# PUB-8
def test_draft_closed_during_push(tmp_path: Path) -> None:
    core, backend, owner, remote = finished(tmp_path)
    engine = core.runner.engine
    assert owner.post(CONTINUE, json=FOLLOW).status_code == 201
    ship(core, backend, follow_up(tmp_path))
    remote.lag = True
    core.runner.tick()
    assert engine.get(2).state == State.SHIPPING
    # A closed pull keeps its old head, so waiting for it would never end.
    remote.pulls[0] = replace(remote.pulls[0], open=False)
    core.runner.tick()
    assert engine.get(2).state == State.FAILED


# CONT-2
def test_unfinished_parent_asks_to_wait(tmp_path: Path, clock: Clock) -> None:
    remote = Review()
    engine = opened(tmp_path, clock, remote)
    engine.submit(request(2))
    runner = Runner(engine, Backend(engine, remote, tmp_path))
    with pytest.raises(TaskConflict, match="not finished"):
        engine.continue_task(1, request(2), context="note")
    runner.tick()
    sid, token = cast(Backend, runner.backend).ready(engine)
    save_checkpoint(engine, 1, sid, token)
    clock.now = 60
    engine.sweep()
    assert engine.get(1).state == State.LOST
    with pytest.raises(TaskConflict, match="not finished"):
        engine.continue_task(1, request(2), context="note")
    runner.tick()
    assert engine.continue_task(1, request(2), context="note").expected_draft is None


# CONT-2
def test_continue_root_with_unrecorded_draft(tmp_path: Path) -> None:
    remote = Review()
    core, backend, owner = wired(tmp_path / "db", remote)
    engine = core.runner.engine
    assert owner.post("/tasks", json=TASK).status_code == 201
    core.runner.tick()
    accept(engine, 1, *backend.ready(engine))
    remote.crash = "draft"
    with pytest.raises(SystemExit):
        core.runner.tick()
    remote.crash = ""
    # The core stopped before recording the draft. Then the owner touched it.
    draft = remote.pulls[0]
    remote.pulls[0] = replace(draft, draft=False)
    core.runner.tick()
    assert engine.get(1).state == State.FAILED
    remote.pulls[0] = draft
    assert owner.post(CONTINUE, json=FOLLOW).json() == {"number": 2}
    ship(core, backend, follow_up(tmp_path))
    core.runner.tick()
    assert engine.get(2).draft_url == f"https://github.com/{REPO}/pull/{draft.number}"
    assert len(remote.pulls) == 1
