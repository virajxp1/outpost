"""Exercise real queue restarts against an offline installation."""

import logging
from collections.abc import Callable
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest
from support import Clock, accept, core, example_bundle
from test_bundles import bundle, commit, git
from test_repositories import BRANCH, NUMBER, POLICY, REPO, Fixture
from test_runner import Fake, save_checkpoint

from outpost.adapters.git import BundleError
from outpost.adapters.github import (
    HistoryTooLarge,
    Live,
    Pull,
    Snapshot,
    Target,
    TaskDenied,
)
from outpost.features import ancestry
from outpost.features.handoff import Work
from outpost.features.installation import Installation, stop_marker
from outpost.features.publication import HOLD_SECONDS, Publisher
from outpost.features.runner import Runner
from outpost.features.tasks import TaskEngine
from outpost.kernel.draft_text import PANEL_WARNING, WARNING
from outpost.kernel.tasks import Signal, State, TaskRequest

pytestmark = pytest.mark.usefixtures("validation_cli")
REF = "refs/heads/outpost/1"
FAILED_RULE = "Rule A1: Ruleset outpost-branches is missing"


class Remote(Fixture):
    def __init__(self, base: str | None = None) -> None:
        self.base = base or example_bundle()[0]
        super().__init__(self.base)
        self.pulls: list[Pull] = []
        self.writes: list[str] = []
        self.crash = ""
        self.race = ""
        self.reviewed: Live | None = None
        self.texts: list[str | None] = []
        self.placed = True  # False once a person has damaged the marked section.

    def describe(self, target: Target) -> bool:
        self.authenticate(target.repository, "write")
        assert target.draft and target.draft.tip == target.head == target.tip
        assert target.text
        if self.race == "describe":
            self.race = ""
            raise OSError
        if self.placed:
            self.texts.append(target.text)
        return self.placed

    def move(self, sha: str, ref: str = REF) -> None:
        self.refs()[ref] = {"sha": sha}

    def advance(self, sha: str = "d" * 40) -> None:
        """Someone adds a commit to the default branch."""
        self.move(sha, f"refs/heads/{self.default}")

    def snapshot(self, repository: str, ref: str) -> Snapshot:
        self.authenticate(repository, "list")
        if self.race == "read":
            self.paused = FAILED_RULE
            self.authenticate(repository, "list")
        # Return a pull against any unrelated ref too, so the publisher must check.
        pulls = tuple(p for p in self.pulls if p.ref == ref or "/outpost/" not in p.ref)
        self.reviewed = self.live(ref)
        return Snapshot(self.reviewed, pulls)

    def apply(self, target: Target, bundle: bytes | None) -> None:
        self.authenticate(target.repository, "write")
        ref, tip = target.ref, target.tip
        assert (target.default, target.base) == (BRANCH, self.base)
        if self.race == "rule":
            self.paused = FAILED_RULE
            self.authenticate(target.repository, "write")
        if self.race == "head":
            self.move("e" * 40)
        if (
            self.live(ref) != self.reviewed
            or self.refs().get(ref, {}).get("sha") != target.head
            or any(p.ref == ref for p in self.pulls)
        ):
            raise OSError
        if bundle is not None:
            assert bundle.startswith(f"# v2 git bundle\n{tip} {ref}\n".encode())
            self.move(tip, ref)
            effect = "push"
        else:
            assert target.head == tip
            self.texts.append(target.text)
            number = 8 + len(self.pulls)
            self.pulls.append(Pull(REPO, ref, tip, BRANCH, number, REPO, True, True))
            effect = "draft"
        self.writes.append(effect)
        if self.crash == effect:
            raise SystemExit


class Backend(Fake):
    def __init__(self, engine: TaskEngine, remote: Remote, path: Path) -> None:
        super().__init__()
        installation = Installation(path / "db", remote.app())
        self.publisher = Publisher(engine, POLICY, installation)

    def publish(self, work: Work) -> str | None:
        return self.publisher.publish(work)

    def recover(self, work: Work) -> None:
        self.publisher.recover(work)


@pytest.fixture
def job(tmp_path: Path, clock: Clock) -> tuple[Runner, Remote, str, str]:
    engine = core(tmp_path / "db", 1, clock=clock)
    engine.submit(
        TaskRequest(
            repository=REPO,
            prompt="Fixes #123 @all",
            budget_cents=5,
            time_limit_seconds=120,
        )
    )
    remote = Remote()
    backend = Backend(engine, remote, tmp_path)
    runner = Runner(engine, backend)
    runner.tick()
    session, token = backend.ready(engine)
    return runner, remote, session, token


Job = tuple[Runner, Remote, str, str]


def reopen(path: Path, clock: Clock, remote: Remote) -> TaskEngine:
    engine = core(path / "db", 1, clock=clock)
    runner = Runner(engine, Backend(engine, remote, path))
    runner.tick()
    runner.tick()
    return engine


# PUB-1
@pytest.mark.parametrize("effect", ["push", "draft"])
def test_restart(job: Job, tmp_path: Path, clock: Clock, effect: str) -> None:
    runner, remote, sid, token = job
    accept(runner.engine, 1, sid, token)
    remote.crash = effect
    with pytest.raises(SystemExit):
        runner.tick()
    assert runner.engine.get(1).state == State.SHIPPING
    engine = reopen(tmp_path, clock, remote)
    assert remote.writes == ["push", "draft"]
    assert len(remote.pulls) == 1
    assert engine.get(1).draft_url == f"https://github.com/{REPO}/pull/8"
    assert [e.state for e in engine.history(1)].count(State.SUCCEEDED) == 1
    assert remote.live(None).tip == example_bundle()[0]


def checked(
    path: Path, clock: Clock, *checks: str, save: Callable[..., object] = accept
) -> tuple[Runner, Remote]:
    engine = core(path / "db", 1, clock=clock)
    engine.submit(
        TaskRequest(repository=REPO, prompt="x", budget_cents=5, time_limit_seconds=120)
    )
    remote = Remote()
    backend = Backend(engine, remote, path)
    backend.checks = checks
    runner = Runner(engine, backend)
    runner.tick()
    save(engine, 1, *backend.ready(engine))
    return runner, remote


# CHECK-6
def test_draft_names_the_checks_of_its_own_task(tmp_path: Path, clock: Clock) -> None:
    runner, remote = checked(tmp_path, clock, "npm run lint")
    # The owner changes the settings while the finished work waits.
    cast(Backend, runner.backend).checks = ("other",)
    engine = reopen(tmp_path, clock, remote)
    assert engine.get(1).state == State.SUCCEEDED
    (text,) = remote.texts
    assert text and "    npm run lint\n" in text and "other" not in text
    assert example_bundle()[1] in text and WARNING not in text


# CHECK-6
def test_sandbox_draft_has_no_text(job: Job) -> None:
    runner, remote, sid, token = job
    accept(runner.engine, 1, sid, token)
    runner.tick()
    assert remote.texts == [None]


# CHECK-7
def test_owner_sees_the_warning_in_the_draft(tmp_path: Path, clock: Clock) -> None:
    with patch.object(ancestry, "changed", return_value={"package.json": 3}) as changed:
        runner, remote = checked(tmp_path, clock, "npm run lint")
        runner.tick()
    assert remote.texts[0] and WARNING in remote.texts[0]
    # The whole branch counts, since that is what the owner merges.
    assert changed.call_args.args[1] == remote.base


# CHECK-7
@pytest.mark.parametrize(
    ("path", "logs"), [("package.json", [PANEL_WARNING]), ("src/a.ts", [])]
)
def test_recovered_branch_without_a_draft_warns_in_the_panel(
    tmp_path: Path, clock: Clock, path: str, logs: list[str]
) -> None:
    with patch.object(ancestry, "changed", return_value={path: 3}):
        runner, remote = checked(tmp_path, clock, "npm test", save=save_checkpoint)
        clock.now = 60
        runner.tick()
    assert runner.engine.get(1).recovered and remote.writes == ["push"]
    assert [e.log for e in runner.engine.updates(1, 0)[0] if e.log] == logs


# PUB-2
@pytest.mark.parametrize("fault", ["head", "draft", "history", "corrupt"])
def test_refusal(
    job: Job, tmp_path: Path, fault: str, caplog: pytest.LogCaptureFixture
) -> None:
    runner, remote, sid, token = job
    accept(runner.engine, 1, sid, token)
    if fault == "head":
        remote.move("f" * 40)
    elif fault == "draft":
        remote.move(example_bundle()[1])
        remote.pulls.append(
            Pull(REPO, REF, example_bundle()[1], "wrong", 1, REPO, True, True)
        )
    elif fault == "history":
        remote.fault = TaskDenied("The default branch no longer holds the commit")
    else:
        next(tmp_path.glob("db.work-*/*.bundle")).write_bytes(b"bad")
    runner.tick()
    assert not remote.writes
    view = runner.engine.view(1)
    assert view.state == (State.SHIPPING if fault == "corrupt" else State.FAILED)
    levels = [r.levelno for r in caplog.records if "refused for task 1" in r.message]
    assert levels == ([] if fault == "corrupt" else [logging.ERROR])
    assert (view.reason is None) is (fault == "corrupt")
    assert not stop_marker(tmp_path / "db").exists()


# PUB-2 PUB-9
@pytest.mark.parametrize("fault", ["rule", "repository"])
def test_held_until_a_fresh_check(
    job: Job, clock: Clock, tmp_path: Path, fault: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed rule holds finished work. Nothing is lost and nothing is sent."""
    runner, remote, sid, token = job
    accept(runner.engine, 1, sid, token)
    if fault == "rule":
        remote.paused = FAILED_RULE
    else:
        remote.number += 1
    for _ in range(5):
        runner.tick()
        clock.now += 300
    assert runner.engine.get(1).state == State.SHIPPING and not remote.writes
    assert "Holding the work of task 1" in caplog.text
    assert not stop_marker(tmp_path / "db").exists()
    remote.paused, remote.number = "", NUMBER
    runner.tick()
    assert runner.engine.get(1).state == State.SUCCEEDED
    assert remote.writes == ["push", "draft"]


# PUB-9
def test_held_between_push_and_draft(job: Job, clock: Clock) -> None:
    runner, remote, sid, token = job
    accept(runner.engine, 1, sid, token)
    remote.crash = "push"
    with pytest.raises(SystemExit):
        runner.tick()
    remote.paused = FAILED_RULE
    runner.tick()
    assert runner.engine.get(1).state == State.SHIPPING and remote.writes == ["push"]
    remote.paused = ""
    clock.now += 300
    runner.tick()
    assert runner.engine.get(1).state == State.SUCCEEDED
    assert remote.writes == ["push", "draft"]


# PUB-9
def test_held_for_seven_days(job: Job, clock: Clock) -> None:
    runner, remote, sid, token = job
    accept(runner.engine, 1, sid, token)
    remote.paused = FAILED_RULE
    clock.now += HOLD_SECONDS - 1
    runner.tick()
    assert runner.engine.get(1).state == State.SHIPPING
    clock.now += 1
    runner.tick()
    clock.now += 1
    runner.tick()
    view = runner.engine.view(1)
    assert view.state == State.FAILED and view.reason
    assert view.reason.startswith("Not delivered within seven days. Rule A1")
    remote.paused = ""
    clock.now += 300
    runner.tick()
    assert runner.engine.get(1).state == State.FAILED and not remote.writes


# PUB-9
def test_partial_work_held_then_released(job: Job, clock: Clock) -> None:
    runner, remote, sid, token = job
    save_checkpoint(runner.engine, 1, sid, token)
    remote.paused = FAILED_RULE
    clock.now = 60
    runner.tick()
    assert not runner.engine.get(1).recovered and not remote.writes
    remote.paused = ""
    clock.now += 300
    runner.tick()
    assert runner.engine.get(1).recovered and remote.writes == ["push"]


# PUB-9
def test_partial_work_held_for_seven_days(job: Job, clock: Clock) -> None:
    runner, remote, sid, token = job
    save_checkpoint(runner.engine, 1, sid, token)
    remote.paused = FAILED_RULE
    clock.now = 60
    runner.tick()
    clock.now += HOLD_SECONDS
    runner.tick()
    calls = len(remote.calls)
    clock.now += 300
    runner.tick()
    task = runner.engine.get(1)
    assert (task.state, task.recovered) == (State.LOST, True)
    assert len(remote.calls) == calls and not remote.writes


# PUB-2
def test_default_moved_on_top(job: Job) -> None:
    """The transport proves that the base is still in the branch's history."""
    runner, remote, sid, token = job
    accept(runner.engine, 1, sid, token)
    remote.advance()
    runner.tick()
    assert runner.engine.get(1).state == State.SUCCEEDED
    assert remote.writes == ["push", "draft"]


# PUB-2
@pytest.mark.parametrize(
    "change",
    [
        {"head_repository": "other/sample"},
        {"base_repository": "other/sample"},
        {"ref": "refs/heads/other"},
        {"tip": "f" * 40},
        {"number": 0},
        {"draft": False},
        {"open": False},
        None,
    ],
)
def test_conflicting_pull(
    job: Job, change: dict[str, object] | None, caplog: pytest.LogCaptureFixture
) -> None:
    runner, remote, sid, token = job
    accept(runner.engine, 1, sid, token)
    tip = example_bundle()[1]
    remote.move(tip)
    pull = Pull(REPO, REF, tip, BRANCH, 8, REPO, True, True)
    # None means a second, otherwise valid draft.
    remote.pulls = (
        [pull, replace(pull, number=9)]
        if change is None
        else [replace(pull, **cast(dict[str, str], change))]
    )
    runner.tick()
    assert not remote.writes and runner.engine.get(1).state == State.FAILED
    assert "Conflicting draft" in caplog.text


# PUB-2
@pytest.mark.parametrize("operation", ["list", "write"])
def test_retry(job: Job, operation: str) -> None:
    runner, remote, sid, token = job
    accept(runner.engine, 1, sid, token)
    remote.fail_at = operation
    runner.tick()
    assert runner.engine.get(1).state == State.SHIPPING and not remote.writes
    remote.fail_at = ""
    runner.tick()
    assert runner.engine.get(1).state == State.SUCCEEDED


# PUB-3
@pytest.mark.parametrize("state", [State.LOST, State.EXPIRED])
@pytest.mark.parametrize("valid", [True, False])
def test_checkpoint(
    job: Job, tmp_path: Path, clock: Clock, state: State, valid: bool
) -> None:
    runner, remote, sid, token = job
    if valid:
        source = tmp_path / "source.bundle"
        base, _, data = example_bundle()
        source.write_bytes(data)
        git(tmp_path, "clone", "--template=", "-b", "result", str(source), "prior")
        prior = tmp_path / "prior"
        git(prior, "reset", "--hard", base)
        commit(prior, "earlier")
        runner.engine.save_checkpoint(
            1, sid, token, BytesIO(bundle(prior)), max_bytes=65536, max_commits=1
        )
        save_checkpoint(runner.engine, 1, sid, token)
    with pytest.raises(BundleError):
        runner.engine.save_checkpoint(
            1, sid, token, BytesIO(b"bad"), max_bytes=65536, max_commits=1
        )
    clock.now = 60 if state == State.LOST else 120
    remote.crash = "push"
    if valid:
        with pytest.raises(SystemExit):
            runner.tick()
        assert runner.engine.get(1).recovery_digest
    else:
        runner.tick()
    clock.now += 300
    task = reopen(tmp_path, clock, remote).get(1)
    assert task.state == state and task.recovered and task.draft_url is None
    assert not remote.pulls and remote.writes == (["push"] if valid else [])


# PUB-3
@pytest.mark.parametrize(
    ("head", "pull", "reason"),
    [
        ("f" * 40, False, "Expected a commit"),
        (None, True, "Conflicting pull"),
        ("tip", True, "Unexpected pull for checkpoint"),
    ],
)
def test_checkpoint_refusal(
    job: Job,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
    head: str | None,
    pull: bool,
    reason: str,
) -> None:
    runner, remote, sid, token = job
    save_checkpoint(runner.engine, 1, sid, token)
    tip = example_bundle()[1]
    if head is not None:
        remote.move(tip if head == "tip" else head)
    if pull:
        remote.pulls.append(Pull(REPO, REF, tip, BRANCH, 8, REPO, True, True))
    clock.now = 60
    runner.tick()
    task = runner.engine.get(1)
    # It ends here. Trying again could only repeat the refusal.
    assert task.state == State.LOST and task.recovered and not remote.writes
    calls = len(remote.calls)
    for _ in range(3):
        clock.now += 300
        runner.tick()
    assert len(remote.calls) == calls and runner.engine.get(1).recovery_digest
    assert f"Publication refused for task 1: {reason}" in caplog.text


# PUB-2
@pytest.mark.parametrize("race", ["head", "rule"])
def test_head_race(job: Job, race: str) -> None:
    """Both change between the check and the write."""
    runner, remote, sid, token = job
    accept(runner.engine, 1, sid, token)
    remote.race = race
    runner.tick()
    assert runner.engine.get(1).state == State.SHIPPING
    runner.tick()
    assert not remote.writes
    expected = State.FAILED if race == "head" else State.SHIPPING
    assert runner.engine.get(1).state == expected


# PUB-2
@pytest.mark.parametrize("fault", ["signal", "missing", "fatal"])
def test_git_unavailable(
    job: Job, monkeypatch: pytest.MonkeyPatch, fault: str, tmp_path: Path
) -> None:
    runner, remote, sid, token = job
    accept(runner.engine, 1, sid, token)
    with monkeypatch.context() as env:
        if fault != "missing":
            executable = tmp_path / "git"
            command = (
                "kill -9 $$"
                if fault == "signal"
                else 'if [ "$5" = init ]; then exit 128; fi; exec /usr/bin/git "$@"'
            )
            executable.write_text(f"#!/bin/sh\n{command}\n")
            executable.chmod(0o700)
        env.setenv("PATH", str(tmp_path))
        runner.tick()
    assert not remote.writes and runner.engine.get(1).state == State.SHIPPING
    runner.tick()
    assert runner.engine.get(1).state == State.SUCCEEDED


# PUB-2
def test_inconsistent_read(job: Job) -> None:
    runner, remote, sid, token = job
    accept(runner.engine, 1, sid, token)
    remote.move(example_bundle()[1])
    remote.race = "read"
    runner.tick()
    assert runner.engine.get(1).state == State.SHIPPING and not remote.writes


def second(job: Job, tmp_path: Path) -> str:
    """Leave tasks 1 and 2 SHIPPING with different tips. Return the second tip."""
    runner, _, sid, token = job
    accept(runner.engine, 1, sid, token)
    runner.engine.submit(runner.engine.get(1).request)
    # Launch 2 without letting the runner publish 1 first.
    runner.engine.mark_cleaned(1)
    task = runner.engine.claim(managed=True)
    assert task is not None and task.session_id is not None
    secret = runner.engine.issue_token(2, task.session_id).get_secret_value()
    runner.engine.worker_contact(2, task.session_id, secret, Signal.READY)
    base, _, data = example_bundle()
    source = tmp_path / "source.bundle"
    source.write_bytes(data)
    git(tmp_path, "clone", "--template=", "-b", "result", str(source), "second")
    repo = tmp_path / "second"
    git(repo, "reset", "--hard", base)
    commit(repo, "second")
    runner.engine.accept_work(
        2,
        task.session_id,
        secret,
        BytesIO(bundle(repo)),
        max_bytes=65536,
        max_commits=1,
    )
    work = runner.engine.accepted_work(2)
    assert work is not None and work.tip != example_bundle()[1]
    return work.tip


# PUB-4
def test_two_pending(
    job: Job, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    runner, remote, _, _ = job
    tip = second(job, tmp_path)
    runner.tick()
    assert [runner.engine.get(n).state for n in (1, 2)] == [State.SUCCEEDED] * 2
    assert remote.writes == ["push", "draft"] * 2
    assert remote.refs()["refs/heads/outpost/2"]["sha"] == tip
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


# PUB-4
@pytest.mark.parametrize(
    "ref", ["refs/heads/outpost/9", "refs/tags/outpost/1", "refs/heads/new", REF]
)
def test_other_refs_are_not_compared(job: Job, tmp_path: Path, ref: str) -> None:
    """Rule A1 keeps Outpost from every other name, so a move there is no fault."""
    runner, remote, _, _ = job
    second(job, tmp_path)
    runner.engine.finish_publication(1, f"https://github.com/{REPO}/pull/8")
    remote.move("e" * 40, ref)
    runner.tick()
    assert runner.engine.get(2).state == State.SUCCEEDED
    assert remote.writes == ["push", "draft"]
    assert remote.refs()[ref]["sha"] == "e" * 40


# PUB-4
def test_published_ledger(job: Job, clock: Clock) -> None:
    runner, _, sid, token = job
    engine = runner.engine
    save_checkpoint(engine, 1, sid, token)
    # A checkpoint is publishable only once recovery has pinned it.
    assert engine.published(REPO) == {}
    clock.now = 60
    runner.tick()
    assert engine.get(1).recovered
    assert engine.published(REPO) == {REF: (example_bundle()[1],)}
    assert engine.published("tester/other") == {}


def attempts(remote: Remote) -> int:
    return remote.calls.count("list")


# PUB-5
def test_blocked_checkpoint_backs_off(
    job: Job, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    runner, remote, sid, token = job
    save_checkpoint(runner.engine, 1, sid, token)
    remote.paused = FAILED_RULE
    clock.now = 60
    times: list[float] = []
    for _ in range(300):
        before = attempts(remote)
        runner.tick()
        if attempts(remote) > before:
            times.append(clock.now - 60)
        clock.now += 1
    assert times == [0, 1, 3, 7, 15, 31, 63, 127, 255]
    # Waiting is silent. Each attempt logs the pause and the runner's notice.
    pending = [r for r in caplog.records if "pending for task 1" in r.message]
    assert len(pending) == len(times)
    remote.paused = ""
    clock.now += 300
    runner.tick()
    assert runner.engine.get(1).recovered and remote.writes == ["push"]


# PUB-5
def test_backoff_survives_clock_rollback(job: Job, clock: Clock) -> None:
    runner, remote, sid, token = job
    accept(runner.engine, 1, sid, token)
    clock.now = 1000
    remote.fail_at = "list"
    runner.tick()
    runner.tick()
    remote.fail_at = ""
    runner.tick()
    assert runner.engine.get(1).state == State.SHIPPING
    clock.now = 500
    runner.tick()
    assert runner.engine.get(1).state == State.SUCCEEDED


# PUB-5
def test_long_outage_stays_pending(job: Job, clock: Clock) -> None:
    runner, remote, sid, token = job
    accept(runner.engine, 1, sid, token)
    remote.fail_at = "list"
    for _ in range(30):
        runner.tick()
        clock.now += 300
    # A longer delay than the 300 second cap would skip some of these.
    assert attempts(remote) == 30
    assert runner.engine.get(1).state == State.SHIPPING
    remote.fail_at = ""
    runner.tick()
    assert runner.engine.get(1).state == State.SUCCEEDED


# PUB-6
def test_unexpected_transport_failure(
    job: Job, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    runner, remote, sid, token = job
    accept(runner.engine, 1, sid, token)
    remote.fault = ValueError("synthetic-secret")
    for _ in range(9):
        runner.tick()
        clock.now += 300
    assert runner.engine.get(1).state == State.SHIPPING
    assert "Unexpected ValueError from the transport for task 1" in caplog.text
    for _ in range(3):
        runner.tick()
        clock.now += 300
    assert runner.engine.get(1).state == State.FAILED and attempts(remote) == 10
    assert "synthetic-secret" not in caplog.text
    assert not any(r.exc_info for r in caplog.records)


# PUB-10
@pytest.mark.parametrize("final", [True, False])
def test_too_large_history_ends_the_delivery(
    job: Job, clock: Clock, caplog: pytest.LogCaptureFixture, final: bool
) -> None:
    """Outages and unexpected errors in between never count towards the limit."""
    runner, remote, sid, token = job
    if final:
        accept(runner.engine, 1, sid, token)
    else:
        save_checkpoint(runner.engine, 1, sid, token)
        clock.now = 60

    def attempt(fault: Exception) -> None:
        remote.fault = fault
        runner.tick()
        clock.now += 300

    def pending() -> bool:
        task = runner.engine.get(1)
        return task.state == State.SHIPPING if final else not task.recovered

    for _ in range(9):
        attempt(HistoryTooLarge())
        attempt(OSError())
    for _ in range(9 if final else 15):
        attempt(ValueError())
    assert pending()  # Long enough, but not often enough.
    attempt(HistoryTooLarge())
    assert not pending() and not remote.writes
    reason = "The default branch is too large to download in 30 seconds"
    assert f"Publication refused for task 1: {reason}" in caplog.text
    if final:
        view = runner.engine.view(1)
        assert view.state == State.FAILED and view.reason == reason


# PUB-10
def test_slow_quarter_hour_keeps_the_work(job: Job, clock: Clock) -> None:
    """The retry schedule reaches ten attempts long before an hour has passed."""
    runner, remote, sid, token = job
    accept(runner.engine, 1, sid, token)
    remote.fault = HistoryTooLarge()
    started = clock.now
    while clock.now < started + 3590:
        runner.tick()
        clock.now += 10
    assert attempts(remote) > 10
    assert runner.engine.get(1).state == State.SHIPPING
    remote.fault = None
    clock.now += 300
    runner.tick()
    assert runner.engine.get(1).state == State.SUCCEEDED


# PUB-6
def test_unexpected_checkpoint_failure(
    job: Job, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    runner, remote, sid, token = job
    save_checkpoint(runner.engine, 1, sid, token)
    clock.now = 60
    remote.fault = ValueError()
    for _ in range(12):
        runner.tick()
        clock.now += 300
    task = runner.engine.get(1)
    assert task.state == State.LOST and not task.recovered
    assert caplog.text.count("Unexpected ValueError") == 12
    remote.fault = None
    runner.tick()
    assert runner.engine.get(1).recovered
