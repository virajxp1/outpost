"""Exercise real queue restarts against an offline installation."""

import logging
from copy import deepcopy
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import cast

import pytest
from pydantic import SecretStr
from support import Clock, accept, core, example_bundle
from test_bundles import bundle, commit, git
from test_repositories import BRANCH, POLICY, REPO, Fixture
from test_runner import Fake, save_checkpoint

from outpost.adapters.git import BundleError
from outpost.adapters.github import Pull, Snapshot, Target
from outpost.features.handoff import Work
from outpost.features.installation import Installation
from outpost.features.publication import Publisher
from outpost.features.runner import Runner
from outpost.features.tasks import TaskEngine
from outpost.kernel.tasks import Signal, State, TaskRequest

pytestmark = pytest.mark.usefixtures("validation_cli")
REF = "refs/heads/outpost/1"


class Remote(Fixture):
    def __init__(self, base: str | None = None) -> None:
        self.base = base or example_bundle()[0]
        super().__init__(self.base)
        self.pulls: list[Pull] = []
        self.writes: list[str] = []
        self.crash = ""
        self.race = ""
        self.reviewed: object = None
        self.fault: Exception | None = None

    def inspect(self, token: SecretStr, repository: str) -> object:
        evidence = super().inspect(token, repository)
        self.reviewed = deepcopy(evidence)
        return evidence

    def refs(self) -> dict[str, dict[str, object]]:
        return cast(dict[str, dict[str, object]], self.snapshots()[-1]["refs"])

    def move(self, sha: str, ref: str = REF) -> None:
        self.refs()[ref] = {"sha": sha, "workflows": []}

    def snapshot(self, token: SecretStr, repository: str, ref: str) -> Snapshot:
        self.authenticate(token, repository, "list")
        if self.fault is not None:
            raise self.fault
        if self.race == "read":
            cast(dict[str, object], self.snapshots()[-1]["protection"])["active"] = (
                False
            )
            self.pulls.append(
                Pull(REPO, REF, example_bundle()[1], BRANCH, 8, REPO, True, True)
            )
        # Return a pull against any unrelated ref too, so the publisher must check.
        pulls = tuple(p for p in self.pulls if p.ref == ref or "/outpost/" not in p.ref)
        return Snapshot(deepcopy(self.inspect(token, repository)), pulls)

    def apply(self, token: SecretStr, target: Target, bundle: bytes | None) -> None:
        self.authenticate(token, target.repository, "write")
        ref, tip = target.ref, target.tip
        assert (target.default, target.base) == (BRANCH, self.base)
        if self.race == "protection":
            cast(dict[str, object], self.snapshots()[-1]["protection"])["active"] = (
                False
            )
        if self.race == "head":
            self.move("e" * 40)
        if (
            self.evidence != self.reviewed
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
    assert remote.snapshots()[-1]["tip"] == example_bundle()[0]


# PUB-2
@pytest.mark.parametrize("fault", ["repository", "head", "draft", "gate", "corrupt"])
def test_refusal(
    job: Job, tmp_path: Path, fault: str, caplog: pytest.LogCaptureFixture
) -> None:
    runner, remote, sid, token = job
    accept(runner.engine, 1, sid, token)
    if fault == "repository":
        remote.snapshots()[-1]["repository"] = "tester/other"
    elif fault == "head":
        remote.move("f" * 40)
    elif fault == "draft":
        remote.move(example_bundle()[1])
        remote.pulls.append(
            Pull(REPO, REF, example_bundle()[1], "wrong", 1, REPO, True, True)
        )
    elif fault == "gate":
        remote.snapshots()[-1]["repository_secrets"] = 1
    else:
        next(tmp_path.glob("db.work-*/*.bundle")).write_bytes(b"bad")
    runner.tick()
    assert not remote.writes
    assert runner.engine.get(1).state == (
        State.SHIPPING if fault == "corrupt" else State.FAILED
    )
    levels = [r.levelno for r in caplog.records if "refused for task 1" in r.message]
    if fault == "corrupt":
        assert not levels
    elif fault in ("repository", "gate"):
        assert levels == [logging.CRITICAL]
        assert "suspend or uninstall the App" in caplog.text
    else:
        assert levels == [logging.ERROR]
    if fault == "gate":
        assert "handoff drift" in caplog.text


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
@pytest.mark.parametrize("operation", ["inspect", "list", "write"])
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
    assert task.state == State.LOST and not task.recovered and not remote.writes
    assert f"Publication refused for task 1: {reason}" in caplog.text


# PUB-2
@pytest.mark.parametrize("race", ["head", "protection"])
def test_head_race(job: Job, race: str) -> None:
    runner, remote, sid, token = job
    accept(runner.engine, 1, sid, token)
    remote.race = race
    runner.tick()
    assert runner.engine.get(1).state == State.SHIPPING
    runner.tick()
    assert not remote.writes and runner.engine.get(1).state == State.FAILED


# PUB-2
@pytest.mark.parametrize("grant", ["contents", "pull_requests"])
def test_read_only(job: Job, grant: str) -> None:
    runner, remote, sid, token = job
    accept(runner.engine, 1, sid, token)
    for scope in [
        remote.evidence["installed"],
        *(s["requested"] for s in remote.snapshots()),
    ]:
        cast(dict[str, dict[str, str]], scope)["permissions"][grant] = "read"
    runner.tick()
    assert not remote.writes and runner.engine.get(1).state == State.FAILED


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
    assert runner.engine.get(1).state == State.FAILED and not remote.writes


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
    ("ref", "sha"),
    [
        (REF, "e" * 40),
        (REF, "other"),
        (REF, "base"),
        ("refs/heads/outpost/9", "tip"),
        ("refs/heads/outpost/01", "tip"),
        ("refs/tags/outpost/1", "tip"),
        ("refs/heads/new", "tip"),
    ],
)
def test_real_drift(
    job: Job, tmp_path: Path, ref: str, sha: str, caplog: pytest.LogCaptureFixture
) -> None:
    runner, remote, _, _ = job
    base, tip, _ = example_bundle()
    other = second(job, tmp_path)
    runner.engine.finish_publication(1, f"https://github.com/{REPO}/pull/8")
    remote.move(tip)
    remote.move({"other": other, "base": base, "tip": tip}.get(sha, sha), ref)
    runner.tick()
    assert not remote.writes and runner.engine.get(2).state == State.FAILED
    assert "handoff drift" in caplog.text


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
    remote.move("f" * 40)
    clock.now = 60
    times: list[float] = []
    for _ in range(300):
        before = attempts(remote)
        runner.tick()
        if attempts(remote) > before:
            times.append(clock.now - 60)
        clock.now += 1
    assert times == [0, 1, 3, 7, 15, 31, 63, 127, 255]
    # Waiting is silent. Each attempt logs its refusal and the runner's notice.
    pending = [r for r in caplog.records if "pending for task 1" in r.message]
    assert len(pending) == len(times)
    del remote.refs()[REF]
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
