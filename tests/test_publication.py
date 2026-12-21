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
from outpost.features.publication import Publisher
from outpost.features.runner import Runner
from outpost.features.tasks import TaskEngine
from outpost.kernel.tasks import State, TaskRequest

pytestmark = pytest.mark.usefixtures("validation_cli")
REF = "refs/heads/outpost/1"


class Remote(Fixture):
    def __init__(self) -> None:
        super().__init__(example_bundle()[0])
        self.pulls: list[Pull] = []
        self.writes: list[str] = []
        self.crash = ""
        self.race = ""
        self.reviewed: object = None

    def inspect(self, token: SecretStr, repository: str) -> object:
        evidence = super().inspect(token, repository)
        self.reviewed = deepcopy(evidence)
        return evidence

    def move(self, sha: str) -> None:
        refs = cast(dict[str, object], self.snapshots()[-1]["refs"])
        refs[REF] = {"sha": sha, "workflows": []}

    def snapshot(self, token: SecretStr, repository: str, ref: str) -> Snapshot:
        self.authenticate(token, repository, "list")
        assert ref == REF
        if self.race == "read":
            cast(dict[str, object], self.snapshots()[-1]["protection"])["active"] = (
                False
            )
            self.pulls.append(
                Pull(REPO, REF, example_bundle()[1], BRANCH, 8, REPO, True, True)
            )
        return Snapshot(deepcopy(self.inspect(token, repository)), tuple(self.pulls))

    def apply(self, token: SecretStr, target: Target, bundle: bytes | None) -> None:
        self.authenticate(token, target.repository, "write")
        base, tip, _ = example_bundle()
        assert target.ref == REF and target.tip == tip
        assert (target.default, target.base) == (BRANCH, base)
        refs = cast(dict[str, dict[str, str]], self.snapshots()[-1]["refs"])
        if self.race == "protection":
            cast(dict[str, object], self.snapshots()[-1]["protection"])["active"] = (
                False
            )
        if self.race == "head":
            self.move("e" * 40)
        if (
            self.evidence != self.reviewed
            or refs.get(REF, {}).get("sha") != target.head
            or self.pulls
        ):
            raise OSError
        if bundle is not None:
            assert bundle.startswith(f"# v2 git bundle\n{tip} {REF}\n".encode())
            self.move(tip)
            effect = "push"
        else:
            assert target.head == tip
            self.pulls.append(Pull(REPO, REF, tip, BRANCH, 8, REPO, True, True))
            effect = "draft"
        self.writes.append(effect)
        if self.crash == effect:
            raise SystemExit


class Backend(Fake):
    def __init__(self, engine: TaskEngine, remote: Remote) -> None:
        super().__init__()
        self.publisher = Publisher(engine, POLICY, remote.app())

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
    backend = Backend(engine, remote)
    runner = Runner(engine, backend)
    runner.tick()
    session, token = backend.ready(engine)
    return runner, remote, session, token


Job = tuple[Runner, Remote, str, str]


def reopen(path: Path, clock: Clock, remote: Remote) -> TaskEngine:
    engine = core(path / "db", 1, clock=clock)
    runner = Runner(engine, Backend(engine, remote))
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
