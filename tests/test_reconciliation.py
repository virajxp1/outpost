"""Reconcile interrupted cloud launches, restart grace and publication recovery."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest
from pydantic import SecretStr
from support import Clock, accept, core
from test_compute_contract import FakeGceCloud, make_policy

from outpost.adapters.compute import gce as gce_module
from outpost.adapters.compute.gce import AmbiguousCreate, Gce
from outpost.features.handoff import Assignment, Work
from outpost.features.reconciliation import CloudCompute, Reconciler
from outpost.features.runner import Runner
from outpost.kernel.compute import labels_for, machine_name
from outpost.kernel.tasks import Signal, State, TaskRequest

pytestmark = pytest.mark.usefixtures("validation_cli")

INSTALLATION = "install-1"
OTHER_INSTALLATION = "other-install"
PIN = "e" * 64
UNKNOWN_SESSION = "f" * 32
PUBLIC_SESSION = "c" * 32
FOREIGN_SESSION = "e" * 32


@pytest.fixture(autouse=True)
def _no_cleanup_delays(monkeypatch: pytest.MonkeyPatch) -> None:
    # Reconciler tests repeat reconciliation instead of sleeping between lists.
    monkeypatch.setattr(gce_module, "CLEANUP_DELAYS", ())


class CrashCloud(FakeGceCloud):
    """Fake cloud that dies before or after accepting a create call."""

    def __init__(self, stage: str) -> None:
        super().__init__()
        self.stage = stage
        self.insert_attempts = 0

    def insert_instance(
        self, project: str, zone: str, name: str, body: Mapping[str, object]
    ) -> dict[str, object]:
        self.insert_attempts += 1
        if self.stage == "before_request":
            raise SystemExit
        row = super().insert_instance(project, zone, name, body)
        if self.stage == "after_accept":
            raise SystemExit
        return row


class Publisher:
    """Idempotent fake publisher that can die before local acknowledgement."""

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


@dataclass
class Backend:
    """Runner backend mixing cloud compute with fake checkpoint delivery."""

    compute: CloudCompute
    publisher: Publisher
    costs: dict[int, int]

    def launch(
        self, assignment: Assignment, request: TaskRequest, token: SecretStr
    ) -> None:
        self.compute.launch(assignment, request, token)

    def exited(self, session_id: str) -> bool:
        return False

    def stop_calls(self, session_id: str) -> dict[int, int]:
        return dict(self.costs)

    def delete(self, session_id: str) -> None:
        self.compute.delete(session_id)

    def recover(self, work: Work) -> None:
        self.publisher.recover(work)

    def publish(self, work: Work) -> str | None:
        return self.publisher.publish(work)


class Harness:
    def __init__(
        self,
        path: Path,
        clock: Clock,
        cloud: FakeGceCloud,
        publisher: Publisher | None = None,
        costs: dict[int, int] | None = None,
    ) -> None:
        self.path = path
        self.clock = clock
        self.cloud = cloud
        self.engine = core(path, 16, clock=clock)
        self.gce = Gce(make_policy(), cloud)
        self.compute = CloudCompute(
            self.engine,
            self.gce,
            address="127.0.0.1",
            port=443,
            pin=PIN,
        )
        self.publisher = publisher if publisher is not None else Publisher()
        self.costs: dict[int, int] = costs if costs is not None else {}
        self.backend = Backend(self.compute, self.publisher, self.costs)
        self.reconciler = Reconciler(self.engine, self.gce)
        self.runner = Runner(self.engine, self.backend, reconciler=self.reconciler)
        self.tokens: dict[str, str] = {}

    def reboot(self) -> Harness:
        return Harness(self.path, self.clock, self.cloud, self.publisher, self.costs)

    def submit(self, limit: int = 3600) -> None:
        self.engine.submit(
            TaskRequest(
                repository="org/repo",
                prompt="test",
                budget_cents=100,
                time_limit_seconds=limit,
            )
        )

    def launch(self) -> tuple[str, str]:
        before = len(self.cloud.bootstrap_calls)
        self.runner.tick()
        assert len(self.cloud.bootstrap_calls) == before + 1
        _, _, payload = self.cloud.bootstrap_calls[-1]
        data = json.loads(payload)
        session = cast(str, data["session_id"])
        token = cast(str, data["token"])
        self.tokens[session] = token
        return session, token

    def machine(self, session: str) -> tuple[str, str, str]:
        policy = make_policy()
        return (policy.project, policy.zone, machine_name(INSTALLATION, session))


def seed(
    cloud: FakeGceCloud,
    installation: str,
    session: str,
    *,
    extra: dict[str, object] | None = None,
) -> str:
    policy = make_policy()
    name = machine_name(installation, session)
    labels: dict[str, object] = dict(labels_for(installation, session))
    if extra:
        labels.update(extra)
    cloud.seed(policy.project, policy.zone, name, labels)
    return name


# COMPUTE-5
@pytest.mark.parametrize("stage", ["before_request", "after_accept", "before_ack"])
def test_crash_stages_reconcile_without_orphan_or_duplicate(
    tmp_path: Path,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    cloud = CrashCloud(stage)
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit()
    if stage == "before_ack":

        def crash(*args: object, **kwargs: object) -> None:
            raise SystemExit

        monkeypatch.setattr(harness.engine, "acknowledge_launch", crash)
    with pytest.raises(SystemExit):
        harness.runner.tick()
    session = harness.engine.get(1).session_id
    assert session
    (intent,) = harness.engine.launch_intents()
    assert (
        intent.session_id,
        intent.number,
        intent.installation_id,
        intent.acknowledged,
    ) == (session, 1, INSTALLATION, False)
    assert cloud.insert_attempts == 1
    assert not harness.engine.active_sessions().isdisjoint({session})
    foreign = seed(cloud, OTHER_INSTALLATION, FOREIGN_SESSION)
    foreign_name = machine_name(INSTALLATION, session)
    assert (foreign_name in cloud.names()) == (stage != "before_request")

    rebooted = harness.reboot()
    assert cloud.insert_attempts == 1
    assert rebooted.engine.get(1).state is State.STARTING
    assert [item.session_id for item in rebooted.engine.launch_intents()] == [session]
    assert (foreign_name in cloud.names()) == (stage != "before_request")
    assert foreign in cloud.names()

    rebooted.engine.cancel(1)
    rebooted.runner.tick()
    assert foreign_name not in cloud.names()
    assert foreign in cloud.names()
    assert not rebooted.engine.launch_intents()
    assert cloud.insert_attempts == 1


# COMPUTE-5
def test_reconcile_deletes_terminal_and_unknown_but_not_foreign(
    tmp_path: Path, clock: Clock
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    for number in range(7):
        harness.submit(limit=50 if number == 6 else 3600)
    sessions: list[str] = []
    tokens: list[str] = []
    for _ in range(7):
        session, token = harness.launch()
        sessions.append(session)
        tokens.append(token)
    # 1 stays STARTING, 2 becomes RUNNING.
    harness.engine.worker_contact(2, sessions[1], tokens[1], Signal.READY)
    # 3 cancelled, 4 failed, 5 shipping, 6 lost, 7 expired.
    harness.engine.cancel(3)
    harness.engine.launch_failed(4, sessions[3])
    harness.engine.worker_contact(5, sessions[4], tokens[4], Signal.READY)
    accept(harness.engine, 5, sessions[4], tokens[4])
    harness.engine.worker_contact(6, sessions[5], tokens[5], Signal.READY)
    harness.engine.worker_contact(7, sessions[6], tokens[6], Signal.READY)
    clock.now = 30
    harness.engine.worker_contact(2, sessions[1], tokens[1], Signal.HEARTBEAT)
    clock.now = 60
    harness.engine.worker_contact(2, sessions[1], tokens[1], Signal.HEARTBEAT)
    assert {task.number: task.state for task in harness.engine.sweep()} == {
        6: State.LOST,
        7: State.EXPIRED,
    }
    unknown = seed(cloud, INSTALLATION, UNKNOWN_SESSION)
    cloud.seed(
        make_policy().project,
        make_policy().zone,
        machine_name(INSTALLATION, PUBLIC_SESSION),
        cast(dict[str, object], labels_for(INSTALLATION, PUBLIC_SESSION)),
        public=True,
    )
    public_name = machine_name(INSTALLATION, PUBLIC_SESSION)
    foreign = seed(cloud, OTHER_INSTALLATION, FOREIGN_SESSION)
    harness.cloud.seed(
        make_policy().project,
        make_policy().zone,
        "incomplete-labels",
        {"outpost-installation": INSTALLATION, "team": "not-owned"},
    )
    active_names = {machine_name(INSTALLATION, session) for session in sessions[:2]}
    deleted_names = {
        machine_name(INSTALLATION, session) for session in sessions[2:]
    } | {unknown, public_name}
    assert len(harness.engine.launch_intents()) == 7

    assert harness.reconciler.reconcile() is True

    assert cloud.names() == active_names | {foreign, "incomplete-labels"}
    assert {name for _, _, name in cloud.deletes} == deleted_names
    assert [task.state for task in (harness.engine.get(n) for n in range(1, 8))] == [
        State.STARTING,
        State.RUNNING,
        State.CANCELLED,
        State.FAILED,
        State.SHIPPING,
        State.LOST,
        State.EXPIRED,
    ]
    assert {intent.session_id for intent in harness.engine.launch_intents()} == set(
        sessions[:2]
    )


# COMPUTE-5
def test_reconcile_repeats_with_late_list_visibility(
    tmp_path: Path, clock: Clock
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit()
    session, _ = harness.launch()
    harness.engine.cancel(1)
    name = machine_name(INSTALLATION, session)
    labels = cast(dict[str, object], labels_for(INSTALLATION, session))
    cloud.instances.clear()
    cloud.seed_later(
        make_policy().project,
        make_policy().zone,
        name,
        labels,
        after_lists=cloud.list_calls + 3,
    )
    # The first attempts observe no machine yet. Repeating reconciliation must
    # still remove the late machine and never create a replacement.
    for _ in range(6):
        harness.reconciler.reconcile()
        if name not in cloud.names():
            break
        clock.now += 1
    assert harness.reconciler.reconcile() is True
    assert name not in cloud.names()
    assert len(cloud.inserts) == 1
    assert len(cloud.deletes) == 1


# COMPUTE-5
def test_reconcile_keeps_late_machine_for_active_session(
    tmp_path: Path, clock: Clock
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit()
    session, _ = harness.launch()
    name = machine_name(INSTALLATION, session)
    cloud.instances.clear()
    cloud.seed_later(
        make_policy().project,
        make_policy().zone,
        name,
        cast(dict[str, object], labels_for(INSTALLATION, session)),
        after_lists=cloud.list_calls + 3,
    )
    for _ in range(5):
        assert harness.reconciler.reconcile() is True
        clock.now += 1
    assert name in cloud.names()
    assert cloud.deletes == []
    assert len(cloud.inserts) == 1


# COMPUTE-5
def test_restart_resumes_pending_publication_and_preserves_spend(
    tmp_path: Path, clock: Clock
) -> None:
    cloud = FakeGceCloud()
    publisher = Publisher()
    harness = Harness(tmp_path / "q", clock, cloud, publisher)
    harness.submit()
    session, token = harness.launch()
    harness.engine.worker_contact(1, session, token, Signal.READY)
    reservation = harness.engine.reserve(1, session, 4)
    assert reservation
    accept(harness.engine, 1, session, token)
    work = harness.engine.accepted_work(1)
    assert work
    # The publisher stores the remote draft, then the core dies before ack.
    url = publisher.publish(work)
    assert url and len(publisher.drafts) == 1
    assert machine_name(INSTALLATION, session) in cloud.names()

    rebooted = harness.reboot()
    assert machine_name(INSTALLATION, session) not in cloud.names()
    assert rebooted.engine.get(1).state is State.SHIPPING
    assert rebooted.engine.spent(1) == 4
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.SUCCEEDED
    assert rebooted.engine.get(1).draft_url == url
    assert len(publisher.drafts) == 1
    assert rebooted.engine.spent(1) == 4
    assert rebooted.engine.reservations(1) == (0, 1)
    rebooted.engine.settle(reservation, 2, number=1)
    assert rebooted.engine.spent(1) == 2


# TASK-18
def test_running_session_survives_120s_outage_and_post_restart_silence(
    tmp_path: Path, clock: Clock
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit()
    session, token = harness.launch()
    harness.engine.worker_contact(1, session, token, Signal.READY)
    for step in range(50, 301, 50):
        clock.now = step
        harness.engine.worker_contact(1, session, token, Signal.HEARTBEAT)
    harness.runner.tick()
    clock.now = 420
    rebooted = harness.reboot()
    assert rebooted.engine.get(1).state is State.RUNNING
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.RUNNING
    clock.now = 440
    assert (
        rebooted.engine.worker_contact(1, session, token, Signal.HEARTBEAT)
        is State.RUNNING
    )
    clock.now = 499
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.RUNNING
    clock.now = 500
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.LOST


# TASK-18
def test_running_session_real_post_restart_silence_still_lost(
    tmp_path: Path, clock: Clock
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit()
    session, token = harness.launch()
    harness.engine.worker_contact(1, session, token, Signal.READY)
    for step in range(50, 301, 50):
        clock.now = step
        harness.engine.worker_contact(1, session, token, Signal.HEARTBEAT)
    harness.runner.tick()
    clock.now = 420
    rebooted = harness.reboot()
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.RUNNING
    clock.now = 479
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.RUNNING
    clock.now = 480
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.LOST


# TASK-18
@pytest.mark.parametrize("ready_deadline", [360, 1800])
def test_starting_deadline_grace_is_verified_outage_only(
    tmp_path: Path, clock: Clock, ready_deadline: int
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit(limit=7200)
    session, token = harness.launch()
    if ready_deadline == 1800:
        clock.now = 300
        harness.engine.worker_contact(1, session, token, Signal.HEARTBEAT)
        harness.runner.tick()
        clock.now = 1740
        harness.runner.tick()
        clock.now = 1860
        expected_alive = 1740
    else:
        harness.runner.tick()
        clock.now = 300
        harness.runner.tick()
        clock.now = 420
        expected_alive = 300
    rebooted = harness.reboot()
    assert rebooted.engine.get(1).state is State.STARTING
    grace = rebooted.engine.get(1).startup_grace
    assert grace == clock.now - expected_alive == 120
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.STARTING
    clock.now = ready_deadline + grace - 1
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.STARTING
    clock.now = ready_deadline + grace
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.LOST


# TASK-18
@pytest.mark.parametrize("deadline", ["first-contact", "ready", "running"])
def test_real_task_expiry_is_not_extended_by_restart_grace(
    tmp_path: Path, clock: Clock, deadline: str
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    limit = (
        450 if deadline == "first-contact" else 460 if deadline == "running" else 1900
    )
    harness.submit(limit=limit)
    session, token = harness.launch()
    if deadline == "first-contact":
        harness.runner.tick()
        clock.now = 300
        harness.runner.tick()
        clock.now = 420
    elif deadline == "running":
        harness.engine.worker_contact(1, session, token, Signal.READY)
        harness.runner.tick()
        for step in range(50, 301, 50):
            clock.now = step
            harness.engine.worker_contact(1, session, token, Signal.HEARTBEAT)
        harness.runner.tick()
        clock.now = 420
    else:
        clock.now = 300
        harness.engine.worker_contact(1, session, token, Signal.HEARTBEAT)
        harness.runner.tick()
        clock.now = 1740
        harness.runner.tick()
        clock.now = 1860
    rebooted = harness.reboot()
    assert rebooted.engine.get(1).state is not State.EXPIRED
    clock.now = limit - 1
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is not State.EXPIRED
    clock.now = limit
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.EXPIRED


# COMPUTE-5
class LateAmbiguousCloud(FakeGceCloud):
    """Accept a create without exposing the instance to lists immediately."""

    def insert_instance(
        self, project: str, zone: str, name: str, body: Mapping[str, object]
    ) -> dict[str, object]:
        self.inserts.append((project, zone, name, dict(body)))
        raise AmbiguousCreate("lost create reply")


def test_gce_create_waits_for_delayed_list_visibility(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cloud = LateAmbiguousCloud()
    policy = make_policy()
    adapter = Gce(policy, cloud)
    session = "a" * 32
    name = machine_name(INSTALLATION, session)
    initial_lists = cloud.list_calls
    cloud.seed_later(
        policy.project,
        policy.zone,
        name,
        cast(dict[str, object], labels_for(INSTALLATION, session)),
        after_lists=initial_lists + 4,
    )
    monkeypatch.setattr(gce_module, "CLEANUP_DELAYS", (0.0, 0.0, 0.0))

    def no_sleep(_: float) -> None:
        return

    monkeypatch.setattr(gce_module, "sleep", no_sleep)
    machine = adapter.create(session)
    assert machine.name == name
    assert len(cloud.inserts) == 1
    assert cloud.list_calls - initial_lists >= 4


# COMPUTE-5
def test_runner_retries_reconciliation_before_dispatch(
    tmp_path: Path, clock: Clock
) -> None:
    class Gate:
        def __init__(self) -> None:
            self.calls = 0

        def reconcile(self) -> bool:
            self.calls += 1
            return self.calls >= 3

    path = tmp_path / "q"
    engine = core(path, 16, clock=clock)
    cloud = FakeGceCloud()
    gce = Gce(make_policy(), cloud)
    compute = CloudCompute(engine, gce, address="127.0.0.1", port=443, pin=PIN)
    publisher = Publisher()
    backend = Backend(compute, publisher, {})
    gate = Gate()
    runner = Runner(engine, backend, reconciler=gate)
    assert gate.calls == 1
    engine.submit(
        TaskRequest(
            repository="org/repo",
            prompt="test",
            budget_cents=100,
            time_limit_seconds=3600,
        )
    )
    runner.tick()
    assert gate.calls == 2 and cloud.inserts == []
    runner.tick()
    assert gate.calls == 3 and len(cloud.inserts) == 1


# COMPUTE-5
def test_reconciliation_retries_after_inventory_outage(
    tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    unknown = seed(cloud, INSTALLATION, UNKNOWN_SESSION)
    original = cloud.list_instances

    def unavailable(project: str, zone: str) -> list[dict[str, object]]:
        raise OSError("provider unavailable")

    monkeypatch.setattr(cloud, "list_instances", unavailable)
    assert harness.reconciler.reconcile() is False
    assert unknown in cloud.names()
    monkeypatch.setattr(cloud, "list_instances", original)
    assert harness.reconciler.reconcile() is True
    assert unknown not in cloud.names()
