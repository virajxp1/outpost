"""Reconcile interrupted cloud launches, restart grace and publication recovery."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from threading import Event, Thread
from typing import cast

import pytest
from pydantic import ValidationError
from support import Clock, Publisher, accept, core, example_bundle
from test_compute_contract import FakeGceCloud, make_policy

from outpost.adapters.compute import gce as gce_module
from outpost.adapters.compute.gce import AmbiguousCreate, Gce
from outpost.app import _Backend as AppBackend  # pyright: ignore[reportPrivateUsage]
from outpost.features import tasks as tasks_module
from outpost.features.handoff import Work
from outpost.features.publication import Publisher as PublicationPublisher
from outpost.features.reconciliation import CloudCompute, Reconciler
from outpost.features.runner import Runner
from outpost.features.tasks import TaskEngine
from outpost.kernel.compute import (
    ComputeError,
    Machine,
    labels_for,
    machine_name,
)
from outpost.kernel.tasks import Signal, State, TaskConflict, TaskRequest

pytestmark = pytest.mark.usefixtures("validation_cli")

INSTALLATION = "install-1"
OTHER_INSTALLATION = "other-install"
PIN = "e" * 64
UNKNOWN_SESSION = "f" * 32
PUBLIC_SESSION = "c" * 32
FOREIGN_SESSION = "e" * 32


@pytest.fixture(autouse=True)
def _instant_poll_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    # Keep GCE's real poll counts while avoiding wall-clock sleeps in tests.

    def no_sleep(_: float) -> None:
        return

    monkeypatch.setattr(gce_module, "sleep", no_sleep)


class CancelDuringCreateCloud(FakeGceCloud):
    """Fake cloud that lets the owner cancel while the provider call blocks."""

    def __init__(self) -> None:
        super().__init__()
        self.on_insert: Callable[[], None] | None = None

    def insert_instance(
        self, project: str, zone: str, name: str, body: Mapping[str, object]
    ) -> dict[str, object]:
        row = super().insert_instance(project, zone, name, body)
        if self.on_insert is not None:
            self.on_insert()
        return row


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


class Harness:
    def __init__(
        self,
        path: Path,
        clock: Clock,
        cloud: FakeGceCloud,
        publisher: Publisher | None = None,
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
        self.backend = AppBackend(
            self.compute, cast(PublicationPublisher, self.publisher)
        )
        self.reconciler = Reconciler(self.engine, self.gce)
        self.runner = Runner(self.engine, self.backend, reconciler=self.reconciler)
        self.tokens: dict[str, str] = {}

    def reboot(self) -> Harness:
        return Harness(self.path, self.clock, self.cloud, self.publisher)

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
    if stage == "before_request":
        assert [item.session_id for item in rebooted.engine.launch_intents()] == [
            session
        ]
    else:
        assert not rebooted.engine.launch_intents()
    assert foreign_name not in cloud.names()
    assert foreign in cloud.names()

    rebooted.engine.cancel(1)
    rebooted.runner.tick()
    assert foreign_name not in cloud.names()
    assert foreign in cloud.names()
    if stage != "before_request":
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
        after_lists=cloud.list_calls + 8,
    )
    # The first cleanup sees no machine and retains the durable intent.
    # Repeated runner ticks reconcile and remove the late machine without
    # creating a replacement or blindly deleting an unlisted name.
    for _ in range(12):
        harness.runner.tick()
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
        after_lists=cloud.list_calls + 4,
    )
    for _ in range(6):
        harness.runner.tick()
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
    machine = adapter.create(session)
    assert machine.name == name
    assert len(cloud.inserts) == 1
    assert cloud.list_calls - initial_lists >= 4


# COMPUTE-4 WORKER-4
def test_continuation_reaches_cloud_worker(tmp_path: Path, clock: Clock) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit()
    task = harness.engine.claim(managed=True)
    job = harness.engine.assignment(1)
    assert task and job
    token = harness.engine.issue_token(1, job.session_id)
    harness.compute.launch(replace(job, root_number=7), task.request, token)
    assert json.loads(cloud.bootstrap_calls[-1][2])["continued"] is True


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
    backend = AppBackend(compute, cast(PublicationPublisher, publisher))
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


# COMPUTE-5
def test_cancelled_task_during_create_is_not_bootstrapped(
    tmp_path: Path, clock: Clock
) -> None:
    cloud = CancelDuringCreateCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit()

    def cancel_task() -> None:
        harness.engine.cancel(1)

    cloud.on_insert = cancel_task
    harness.runner.tick()
    session = harness.engine.get(1).session_id
    assert session and harness.engine.get(1).state is State.CANCELLED
    assert cloud.bootstrap_calls == []
    assert machine_name(INSTALLATION, session) not in cloud.names()
    assert not harness.engine.launch_intents()
    assert len(cloud.inserts) == 1


# COMPUTE-5
@pytest.mark.parametrize(
    "changes",
    [
        {"address": "8.8.8.8"},
        {"port": 0},
        {"pin": "not-hex"},
    ],
)
def test_invalid_cloud_target_refused_before_resources(
    tmp_path: Path, clock: Clock, changes: dict[str, object]
) -> None:
    path = tmp_path / "q"
    engine = core(path, 16, clock=clock)
    cloud = FakeGceCloud()
    gce = Gce(make_policy(), cloud)
    options: dict[str, object] = {
        "address": "127.0.0.1",
        "port": 443,
        "pin": PIN,
    } | changes
    with pytest.raises(ValidationError):
        CloudCompute(
            engine,
            gce,
            address=cast(str, options["address"]),
            port=cast(int, options["port"]),
            pin=cast(str, options["pin"]),
        )
    assert cloud.inserts == [] and cloud.instances == {}
    assert not engine.launch_intents()


# COMPUTE-5
def test_pending_reconciliation_keeps_maintenance_and_liveness(
    tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit(limit=7200)
    harness.launch()
    original = cloud.list_instances

    def unavailable(project: str, zone: str) -> list[dict[str, object]]:
        raise OSError("provider unavailable")

    monkeypatch.setattr(cloud, "list_instances", unavailable)
    clock.now = 300
    harness.runner.tick()
    assert harness.engine.get(1).state is State.STARTING
    clock.now = 420
    rebooted = harness.reboot()
    assert rebooted.engine.get(1).state is State.STARTING
    assert rebooted.engine.get(1).startup_grace == 120
    monkeypatch.setattr(cloud, "list_instances", original)
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.STARTING


# COMPUTE-5
def test_pending_reconciliation_does_not_block_publication(
    tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = FakeGceCloud()
    publisher = Publisher()
    harness = Harness(tmp_path / "q", clock, cloud, publisher)
    harness.submit()
    session, token = harness.launch()
    harness.engine.worker_contact(1, session, token, Signal.READY)
    accept(harness.engine, 1, session, token)
    original = cloud.list_instances

    def unavailable(project: str, zone: str) -> list[dict[str, object]]:
        raise OSError("provider unavailable")

    monkeypatch.setattr(cloud, "list_instances", unavailable)
    harness.runner.tick()
    assert harness.engine.get(1).state is State.SUCCEEDED
    assert len(publisher.published) == 1
    monkeypatch.setattr(cloud, "list_instances", original)
    harness.runner.tick()
    assert machine_name(INSTALLATION, session) not in cloud.names()


# TASK-18
def test_owner_command_does_not_advance_core_liveness(
    tmp_path: Path, clock: Clock
) -> None:
    path = tmp_path / "q"
    cloud = FakeGceCloud()
    harness = Harness(path, clock, cloud)
    harness.submit(limit=7200)
    harness.launch()
    clock.now = 300
    harness.runner.tick()
    owner = core(path, 16, clock=clock)
    clock.now = 400
    owner.submit(
        TaskRequest(
            repository="org/repo",
            prompt="local command",
            budget_cents=100,
            time_limit_seconds=3600,
        )
    )
    clock.now = 420
    rebooted = harness.reboot()
    assert rebooted.engine.get(1).startup_grace == 120


# TASK-18
def test_clock_rollback_resets_future_liveness_before_next_outage(
    tmp_path: Path, clock: Clock
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit(limit=7200)
    session, token = harness.launch()
    clock.now = 300
    harness.engine.worker_contact(1, session, token, Signal.HEARTBEAT)
    clock.now = 1000
    harness.runner.tick()
    assert harness.engine.get(1).state is State.STARTING
    clock.now = 0
    rolled_back = harness.reboot()
    assert rolled_back.engine.get(1).startup_grace == 0
    for step in range(100, 1701, 100):
        clock.now = step
        rolled_back.runner.tick()
    clock.now = 1900
    later = rolled_back.reboot()
    assert later.engine.get(1).startup_grace == 200


class BlockingCrashCloud(FakeGceCloud):
    """Fake cloud whose create blocks for a long time, then the core dies."""

    def __init__(self, clock: Clock) -> None:
        super().__init__()
        self.clock = clock
        self.attempts = 0

    def insert_instance(
        self, project: str, zone: str, name: str, body: Mapping[str, object]
    ) -> dict[str, object]:
        self.attempts += 1
        self.clock.now += 600
        raise SystemExit


# COMPUTE-5
def test_cancel_after_ack_is_not_bootstrapped(
    tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit()
    original = harness.engine.acknowledge_launch

    def ack_then_cancel(session_id: str, machine: str) -> None:
        original(session_id, machine)
        harness.engine.cancel(1)

    monkeypatch.setattr(harness.engine, "acknowledge_launch", ack_then_cancel)
    harness.runner.tick()
    session = harness.engine.get(1).session_id
    assert session and harness.engine.get(1).state is State.CANCELLED
    assert cloud.bootstrap_calls == []
    assert machine_name(INSTALLATION, session) not in cloud.names()
    assert not harness.engine.launch_intents()
    assert len(cloud.inserts) == 1


# COMPUTE-5
def test_launch_intent_conflict_fails_active_task_without_provider_call(
    tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit()

    def conflict(number: int, session_id: str, installation_id: str) -> None:
        raise TaskConflict("conflicting creation intent")

    monkeypatch.setattr(harness.engine, "record_launch_intent", conflict)
    harness.runner.tick()
    assert harness.engine.get(1).state is State.FAILED
    assert cloud.inserts == [] and cloud.instances == {}
    assert not harness.engine.launch_intents()


# COMPUTE-5
def test_reconcile_skips_malformed_owned_row(tmp_path: Path, clock: Clock) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    valid = seed(cloud, INSTALLATION, UNKNOWN_SESSION)
    policy = make_policy()
    cloud.seed(
        policy.project,
        policy.zone,
        "Bad_Name",
        cast(dict[str, object], labels_for(INSTALLATION, "b" * 32)),
    )
    assert harness.reconciler.reconcile() is True
    assert valid not in cloud.names()
    assert "Bad_Name" in cloud.names()


# COMPUTE-5
def test_gce_delete_absent_session_is_noop() -> None:
    cloud = FakeGceCloud()
    policy = make_policy()
    adapter = Gce(policy, cloud)
    session = "a" * 32
    adapter.delete(session)
    assert cloud.deletes == []
    assert machine_name(INSTALLATION, session) not in cloud.names()


# COMPUTE-5
def test_gce_delete_does_not_touch_unlabeled_canonical_machine() -> None:
    cloud = FakeGceCloud()
    policy = make_policy()
    adapter = Gce(policy, cloud)
    session = "a" * 32
    name = machine_name(INSTALLATION, session)
    cloud.seed(policy.project, policy.zone, name, {"team": "foreign"})
    adapter.delete(session)
    assert cloud.deletes == []
    assert name in cloud.names()


# TASK-17, COMPUTE-5
def test_recovery_selection_precedes_boot_reconciliation(
    tmp_path: Path,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cloud = FakeGceCloud()
    publisher = Publisher()
    harness = Harness(tmp_path / "q", clock, cloud, publisher)
    harness.submit(limit=7200)
    session, token = harness.launch()
    harness.engine.worker_contact(1, session, token, Signal.READY)
    harness.engine.save_checkpoint(
        1,
        session,
        token,
        BytesIO(example_bundle()[2]),
        max_bytes=65536,
        max_commits=1,
    )
    expected = harness.engine.checkpoint(1)
    assert expected
    clock.now = 60
    assert harness.engine.sweep()[0].state is State.LOST
    unknown = seed(cloud, INSTALLATION, UNKNOWN_SESSION)
    original = cloud.delete_instance

    def slow_delete(project: str, zone: str, name: str) -> None:
        clock.now += 100
        original(project, zone, name)

    monkeypatch.setattr(cloud, "delete_instance", slow_delete)
    clock.now = 115
    rebooted = harness.reboot()
    assert rebooted.engine.get(1).recovery_digest == expected.digest
    assert clock.now >= 215
    assert unknown not in cloud.names()
    rebooted.runner.tick()
    assert rebooted.publisher.recovered == [expected]


# TASK-18, COMPUTE-5
def test_slow_boot_reconciliation_preserves_running_silence_window(
    tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit(limit=7200)
    session, token = harness.launch()
    harness.engine.worker_contact(1, session, token, Signal.READY)
    for step in range(50, 301, 50):
        clock.now = step
        harness.engine.worker_contact(1, session, token, Signal.HEARTBEAT)
    harness.runner.tick()
    original = cloud.list_instances

    slowed = {"done": False}

    def slow_list(project: str, zone: str) -> list[dict[str, object]]:
        if not slowed["done"]:
            slowed["done"] = True
            clock.now += 70
        return original(project, zone)

    monkeypatch.setattr(cloud, "list_instances", slow_list)
    clock.now = 420
    rebooted = harness.reboot()
    assert clock.now == 490
    monkeypatch.setattr(cloud, "list_instances", original)
    assert rebooted.engine.get(1).state is State.RUNNING
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.RUNNING
    clock.now = 549
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.RUNNING
    clock.now = 550
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.LOST


# TASK-18, COMPUTE-5
def test_provider_blocked_tick_heartbeat_limits_outage(
    tmp_path: Path, clock: Clock
) -> None:
    cloud = BlockingCrashCloud(clock)
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit(limit=7200)
    with pytest.raises(SystemExit):
        harness.runner.tick()
    assert clock.now == 600
    session = harness.engine.get(1).session_id
    assert session and not harness.engine.launch_intents()[0].acknowledged
    clock.now = 610
    rebooted = harness.reboot()
    assert rebooted.engine.get(1).startup_grace == 10


# COMPUTE-5
def test_reconcile_deletes_active_machine_with_wrong_acknowledged_name(
    tmp_path: Path, clock: Clock
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit()
    session, _ = harness.launch()
    canonical = machine_name(INSTALLATION, session)
    cloud.instances.clear()
    policy = make_policy()
    cloud.seed(
        policy.project,
        policy.zone,
        "wrong-name",
        cast(dict[str, object], labels_for(INSTALLATION, session)),
    )
    assert canonical not in cloud.names()
    assert harness.reconciler.reconcile() is True
    assert "wrong-name" not in cloud.names()
    assert [item.session_id for item in harness.engine.launch_intents()] == [session]
    assert harness.engine.get(1).state is State.STARTING


class SlowCreateCloud(FakeGceCloud):
    """Fake cloud whose create blocks and advances the core clock."""

    def __init__(self, clock: Clock, advance: float) -> None:
        super().__init__()
        self.clock = clock
        self.advance = advance

    def insert_instance(
        self, project: str, zone: str, name: str, body: Mapping[str, object]
    ) -> dict[str, object]:
        row = super().insert_instance(project, zone, name, body)
        self.clock.now += self.advance
        return row


class FailingDeleteCloud(FakeGceCloud):
    """Fake cloud that rejects deletion of one chosen machine."""

    def __init__(self) -> None:
        super().__init__()
        self.fail_name: str | None = None

    def delete_instance(self, project: str, zone: str, name: str) -> None:
        if name == self.fail_name:
            raise RuntimeError("deletion denied")
        super().delete_instance(project, zone, name)


# COMPUTE-5
def test_reconcile_keeps_healthy_active_machine_with_stray_wrong_name(
    tmp_path: Path, clock: Clock
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit()
    session, _ = harness.launch()
    canonical = machine_name(INSTALLATION, session)
    policy = make_policy()
    cloud.seed(
        policy.project,
        policy.zone,
        "wrong-name",
        cast(dict[str, object], labels_for(INSTALLATION, session)),
    )
    assert canonical in cloud.names()
    assert harness.reconciler.reconcile() is True
    assert "wrong-name" not in cloud.names()
    assert canonical in cloud.names()
    assert [item.session_id for item in harness.engine.launch_intents()] == [session]
    assert harness.engine.get(1).state is State.STARTING


# COMPUTE-5
def test_reconcile_skips_non_mapping_provider_row(tmp_path: Path, clock: Clock) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    valid = seed(cloud, INSTALLATION, UNKNOWN_SESSION)
    policy = make_policy()
    key = (policy.project, policy.zone, "non-mapping")
    cloud.instances[key] = cast(dict[str, object], "bad-row")
    assert harness.reconciler.reconcile() is True
    assert valid not in cloud.names()
    assert key in cloud.instances


# COMPUTE-5
def test_permanent_delete_failure_does_not_block_unrelated_dispatch(
    tmp_path: Path, clock: Clock
) -> None:
    cloud = FailingDeleteCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    unknown = seed(cloud, INSTALLATION, UNKNOWN_SESSION)
    cloud.fail_name = unknown
    assert harness.reconciler.reconcile() is True
    assert unknown in cloud.names()
    harness.submit()
    harness.runner.tick()
    assert len(cloud.inserts) == 1
    session = harness.engine.get(1).session_id
    assert session and harness.engine.get(1).state is State.STARTING
    cloud.fail_name = None
    harness.runner.tick()
    assert unknown not in cloud.names()


# TASK-18, COMPUTE-5
def test_slow_boot_reconciliation_preserves_starting_deadline(
    tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit(limit=7200)
    harness.launch()
    clock.now = 300
    harness.runner.tick()
    original = cloud.list_instances

    slowed = {"done": False}

    def slow_list(project: str, zone: str) -> list[dict[str, object]]:
        if not slowed["done"]:
            slowed["done"] = True
            clock.now += 70
        return original(project, zone)

    monkeypatch.setattr(cloud, "list_instances", slow_list)
    clock.now = 420
    rebooted = harness.reboot()
    assert clock.now == 490
    monkeypatch.setattr(cloud, "list_instances", original)
    assert rebooted.engine.get(1).state is State.STARTING
    assert rebooted.engine.get(1).startup_grace == 190
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.STARTING
    clock.now = 549
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.STARTING
    clock.now = 550
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.LOST


# TASK-18, COMPUTE-5
def test_hard_kill_during_blocked_call_preserves_verified_outage(
    tmp_path: Path, clock: Clock
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit(limit=7200)
    harness.launch()
    clock.now = 100
    harness.runner.tick()
    clock.now = 220
    rebooted = harness.reboot()
    assert rebooted.engine.get(1).startup_grace == 120


# TASK-18, COMPUTE-5
def test_hard_kill_during_long_blocked_call_uses_last_heartbeat(
    tmp_path: Path, clock: Clock
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit(limit=7200)
    harness.launch()
    clock.now = 600
    harness.engine.heartbeat()
    clock.now = 610
    rebooted = harness.reboot()
    assert rebooted.engine.get(1).startup_grace == 10


# TASK-18
def test_accumulated_grace_resets_on_clock_rollback(
    tmp_path: Path, clock: Clock
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit(limit=7200)
    harness.launch()
    clock.now = 300
    harness.runner.tick()
    clock.now = 420
    rebooted = harness.reboot()
    assert rebooted.engine.get(1).startup_grace == 120
    clock.now = 100
    rolled_back = rebooted.reboot()
    assert rolled_back.engine.get(1).startup_grace == 0


# TASK-18
def test_clock_rollback_during_boot_resets_restarted_baseline(
    tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit(limit=7200)
    session, token = harness.launch()
    harness.engine.worker_contact(1, session, token, Signal.READY)
    for step in range(50, 301, 50):
        clock.now = step
        harness.engine.worker_contact(1, session, token, Signal.HEARTBEAT)
    harness.runner.tick()
    original = cloud.list_instances

    def rollback_during_boot(project: str, zone: str) -> list[dict[str, object]]:
        clock.now = 370
        return original(project, zone)

    monkeypatch.setattr(cloud, "list_instances", rollback_during_boot)
    clock.now = 420
    rebooted = harness.reboot()
    assert clock.now == 370
    monkeypatch.setattr(cloud, "list_instances", original)
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.RUNNING
    clock.now = 429
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.RUNNING
    clock.now = 430
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.LOST


# COMPUTE-5, TASK-9
@pytest.mark.parametrize(
    ("advance", "limit", "expected"),
    [(360, 7200, State.LOST), (100, 100, State.EXPIRED)],
)
def test_create_past_deadline_not_bootstrapped(
    tmp_path: Path,
    clock: Clock,
    advance: float,
    limit: int,
    expected: State,
) -> None:
    cloud = SlowCreateCloud(clock, advance)
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit(limit=limit)
    harness.runner.tick()
    session = harness.engine.get(1).session_id
    assert session and harness.engine.get(1).state is expected
    assert cloud.bootstrap_calls == []
    assert machine_name(INSTALLATION, session) not in cloud.names()
    assert not harness.engine.launch_intents()


# COMPUTE-5
def test_gce_create_ignores_malformed_row_for_another_session() -> None:
    cloud = FakeGceCloud()
    policy = make_policy()
    cloud.seed(
        policy.project,
        policy.zone,
        "Bad_Name",
        cast(dict[str, object], labels_for(INSTALLATION, "b" * 32)),
    )
    adapter = Gce(policy, cloud)
    machine = adapter.create("a" * 32)
    assert machine.name == machine_name(INSTALLATION, "a" * 32)
    assert "Bad_Name" in cloud.names()


# COMPUTE-5
def test_gce_delete_preserves_unlabeled_canonical_machine() -> None:
    cloud = FakeGceCloud()
    policy = make_policy()
    adapter = Gce(policy, cloud)
    session = "a" * 32
    name = machine_name(INSTALLATION, session)
    cloud.seed(policy.project, policy.zone, name, {"team": "foreign"})
    adapter.delete(session)
    assert cloud.deletes == []
    assert name in cloud.names()


# COMPUTE-5
def test_gce_delete_machine_rejects_forged_ownership() -> None:
    cloud = FakeGceCloud()
    policy = make_policy()
    adapter = Gce(policy, cloud)
    session = "a" * 32
    cloud.seed(policy.project, policy.zone, "foreign-instance", {"team": "foreign"})
    forged = Machine(
        name="foreign-instance",
        id="foreign-instance",
        installation_id=INSTALLATION,
        session_id=session,
        labels=labels_for(INSTALLATION, session),
    )
    with pytest.raises(ComputeError):
        adapter.delete_machine(forged)
    assert cloud.deletes == []
    assert "foreign-instance" in cloud.names()


class LaggingDeleteCloud(FakeGceCloud):
    """Keep returning a deleted row for a short listing lag."""

    def __init__(self) -> None:
        super().__init__()
        self.stale: dict[str, object] | None = None
        self.stale_lists = 0

    def delete_instance(self, project: str, zone: str, name: str) -> None:
        row = self.instances.get((project, zone, name))
        if row is not None:
            self.stale = dict(row)
        super().delete_instance(project, zone, name)
        self.stale_lists = 2

    def list_instances(self, project: str, zone: str) -> list[dict[str, object]]:
        rows = super().list_instances(project, zone)
        if self.stale is not None and self.stale_lists > 0:
            self.stale_lists -= 1
            rows.append(dict(self.stale))
        return rows


# COMPUTE-5
def test_gce_delete_machine_waits_for_lagging_removal_confirmation() -> None:
    cloud = LaggingDeleteCloud()
    policy = make_policy()
    adapter = Gce(policy, cloud)
    machine = adapter.create("a" * 32)
    adapter.delete_machine(machine)
    assert cloud.deletes == [(policy.project, policy.zone, machine.name)]
    assert machine.name not in cloud.names()


# COMPUTE-5
def test_reconcile_does_not_delete_foreign_canonical_with_intent(
    tmp_path: Path, clock: Clock
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit()
    session, _ = harness.launch()
    name = machine_name(INSTALLATION, session)
    cloud.instances.clear()
    policy = make_policy()
    cloud.seed(policy.project, policy.zone, name, {"team": "foreign"})
    harness.engine.cancel(1)
    harness.runner.tick()
    assert name in cloud.names()
    assert cloud.deletes == []
    assert [item.session_id for item in harness.engine.launch_intents()] == [session]
    assert harness.engine.get(1).cleaned


# TASK-18, COMPUTE-5
def test_admission_runs_inside_blocking_marker(tmp_path: Path, clock: Clock) -> None:
    path = tmp_path / "q"
    seen: list[bool] = []
    holder: list[TaskEngine] = []

    def admit(request: TaskRequest) -> str:
        seen.append(holder[0].blocking_active())
        return example_bundle()[0]

    engine = TaskEngine(path, capacity=1, clock=clock, admit=admit)
    engine.set_daily_budget(100)
    holder.append(engine)
    engine.submit(
        TaskRequest(
            repository="org/repo",
            prompt="test",
            budget_cents=100,
            time_limit_seconds=3600,
        )
    )
    assert engine.claim(managed=True) is not None
    assert seen == [True]
    assert not engine.blocking_active()


# TASK-18, COMPUTE-5
def test_publish_runs_inside_blocking_marker(
    tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = FakeGceCloud()
    publisher = Publisher()
    harness = Harness(tmp_path / "q", clock, cloud, publisher)
    harness.submit()
    session, token = harness.launch()
    harness.engine.worker_contact(1, session, token, Signal.READY)
    accept(harness.engine, 1, session, token)
    original = publisher.publish
    seen: list[bool] = []

    def checked(work: Work) -> str | None:
        seen.append(harness.engine.blocking_active())
        return original(work)

    monkeypatch.setattr(publisher, "publish", checked)
    harness.runner.tick()
    assert seen == [True]
    assert harness.engine.get(1).state is State.SUCCEEDED
    assert not harness.engine.blocking_active()


# TASK-18, COMPUTE-5
def test_delivery_runs_inside_blocking_marker(
    tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = FakeGceCloud()
    publisher = Publisher()
    harness = Harness(tmp_path / "q", clock, cloud, publisher)
    harness.submit()
    session, token = harness.launch()
    harness.engine.worker_contact(1, session, token, Signal.READY)
    harness.engine.save_checkpoint(
        1,
        session,
        token,
        BytesIO(example_bundle()[2]),
        max_bytes=65536,
        max_commits=1,
    )
    clock.now = 60
    assert harness.engine.sweep()[0].state is State.LOST
    original = publisher.recover
    seen: list[bool] = []

    def checked(work: Work) -> None:
        seen.append(harness.engine.blocking_active())
        original(work)

    monkeypatch.setattr(publisher, "recover", checked)
    harness.runner.tick()
    assert seen == [True]
    assert not harness.engine.blocking_active()


# COMPUTE-5
def test_reconcile_deletes_active_public_address_machine(
    tmp_path: Path, clock: Clock
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit()
    session, _ = harness.launch()
    name = machine_name(INSTALLATION, session)
    cloud.instances.clear()
    policy = make_policy()
    cloud.seed(
        policy.project,
        policy.zone,
        name,
        cast(dict[str, object], labels_for(INSTALLATION, session)),
        public=True,
    )
    assert harness.reconciler.reconcile() is True
    assert name not in cloud.names()
    assert cloud.deletes == [(policy.project, policy.zone, name)]
    assert not harness.engine.launch_intents()
    assert harness.engine.get(1).state is State.STARTING


# COMPUTE-5
def test_acknowledge_contract_conflict_fails_active_launch(
    tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit()

    def conflict(session_id: str, machine: str) -> None:
        raise TaskConflict("unexpected machine name")

    monkeypatch.setattr(harness.engine, "acknowledge_launch", conflict)
    harness.runner.tick()
    session = harness.engine.get(1).session_id
    assert session and harness.engine.get(1).state is State.FAILED
    assert cloud.bootstrap_calls == []
    assert machine_name(INSTALLATION, session) not in cloud.names()
    assert not harness.engine.launch_intents()


# COMPUTE-5
def test_gce_delete_machine_waits_for_omitted_listing() -> None:
    cloud = FakeGceCloud()
    policy = make_policy()
    adapter = Gce(policy, cloud)
    machine = adapter.create("a" * 32)
    original = cloud.list_instances
    calls = {"count": 0}

    def omit_once(project: str, zone: str) -> list[dict[str, object]]:
        calls["count"] += 1
        if calls["count"] == 1:
            return []
        return original(project, zone)

    cloud.list_instances = omit_once  # type: ignore[method-assign]
    adapter.delete_machine(machine)
    assert cloud.deletes == [(policy.project, policy.zone, machine.name)]
    assert machine.name not in cloud.names()


# COMPUTE-5
def test_gce_delete_removes_owned_peer_with_foreign_canonical() -> None:
    cloud = FakeGceCloud()
    policy = make_policy()
    adapter = Gce(policy, cloud)
    session = "a" * 32
    canonical = machine_name(INSTALLATION, session)
    cloud.seed(policy.project, policy.zone, canonical, {"team": "foreign"})
    cloud.seed(
        policy.project,
        policy.zone,
        "wrong-name",
        cast(dict[str, object], labels_for(INSTALLATION, session)),
    )
    adapter.delete(session)
    assert cloud.deletes == [(policy.project, policy.zone, "wrong-name")]
    assert "wrong-name" not in cloud.names()
    assert canonical in cloud.names()


# TASK-18
def test_clock_rollback_clamps_future_last_contact(
    tmp_path: Path, clock: Clock
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit(limit=7200)
    session, token = harness.launch()
    harness.engine.worker_contact(1, session, token, Signal.READY)
    for step in range(50, 301, 50):
        clock.now = step
        harness.engine.worker_contact(1, session, token, Signal.HEARTBEAT)
    harness.runner.tick()
    clock.now = 100
    rebooted = harness.reboot()
    task = rebooted.engine.get(1)
    assert task.state is State.RUNNING
    assert task.last_contact == 100
    assert (
        rebooted.engine.worker_contact(1, session, token, Signal.HEARTBEAT)
        is State.RUNNING
    )
    clock.now = 159
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.RUNNING
    clock.now = 160
    rebooted.runner.tick()
    assert rebooted.engine.get(1).state is State.LOST


# TASK-18, COMPUTE-5
def test_blocking_scope_is_reentrant(tmp_path: Path, clock: Clock) -> None:
    engine = core(tmp_path / "q", 16, clock=clock)
    with engine.blocking():
        assert engine.blocking_active()
        with engine.blocking():
            assert engine.blocking_active()
        assert engine.blocking_active()
    assert not engine.blocking_active()


# TASK-18
def test_boot_crash_before_serving_credits_boot_and_outage(
    tmp_path: Path, clock: Clock
) -> None:
    path = tmp_path / "q"
    cloud = FakeGceCloud()
    harness = Harness(path, clock, cloud)
    harness.submit(limit=7200)
    harness.launch()
    clock.now = 100
    harness.runner.tick()
    clock.now = 200
    boot = core(path, 16, clock=clock)
    boot.restart()
    clock.now = 270
    boot.heartbeat()
    clock.now = 280
    next_core = core(path, 16, clock=clock)
    next_core.restart()
    assert next_core.get(1).startup_grace == 180


# COMPUTE-5
def test_reconcile_keeps_healthy_canonical_with_public_wrong_peer(
    tmp_path: Path, clock: Clock
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit()
    session, _ = harness.launch()
    canonical = machine_name(INSTALLATION, session)
    policy = make_policy()
    cloud.seed(
        policy.project,
        policy.zone,
        "public-wrong",
        cast(dict[str, object], labels_for(INSTALLATION, session)),
        public=True,
    )
    assert harness.reconciler.reconcile() is True
    assert canonical in cloud.names()
    assert "public-wrong" not in cloud.names()
    assert cloud.deletes == [(policy.project, policy.zone, "public-wrong")]
    assert [item.session_id for item in harness.engine.launch_intents()] == [session]


# COMPUTE-5
def test_gce_delete_attempts_all_names_when_one_fails() -> None:
    cloud = FailingDeleteCloud()
    policy = make_policy()
    adapter = Gce(policy, cloud)
    session = "a" * 32
    labels = cast(dict[str, object], labels_for(INSTALLATION, session))
    cloud.seed(policy.project, policy.zone, "a-fail", labels)
    cloud.seed(policy.project, policy.zone, "z-owned", labels)
    cloud.fail_name = "a-fail"
    with pytest.raises(ComputeError):
        adapter.delete(session)
    assert "a-fail" in cloud.names()
    assert "z-owned" not in cloud.names()


# TASK-9, COMPUTE-5
def test_creation_intent_past_deadline_issues_no_provider(
    tmp_path: Path, clock: Clock
) -> None:
    engine = core(tmp_path / "q", 1, clock=clock)
    engine.submit(
        TaskRequest(
            repository="org/repo",
            prompt="test",
            budget_cents=100,
            time_limit_seconds=7200,
        )
    )
    task = engine.claim(managed=True)
    assert task and task.session_id
    clock.now = 360
    with pytest.raises(TaskConflict):
        engine.record_launch_intent(1, task.session_id, INSTALLATION)
    assert engine.get(1).state is State.LOST
    assert not engine.launch_intents()


# TASK-18, COMPUTE-5
def test_blocking_scope_supports_concurrent_threads(
    tmp_path: Path, clock: Clock
) -> None:
    engine = core(tmp_path / "q", 16, clock=clock)
    entered = Event()
    release = Event()

    def worker() -> None:
        with engine.blocking():
            entered.set()
            release.wait(2)

    thread = Thread(target=worker)
    thread.start()
    assert entered.wait(2)
    with engine.blocking():
        assert engine.blocking_active()
    assert engine.blocking_active()
    release.set()
    thread.join(timeout=2)
    assert not engine.blocking_active()


# TASK-18
def test_blocking_setup_failure_clears_depth(
    tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = core(tmp_path / "q", 16, clock=clock)
    original = engine.heartbeat

    def broken() -> None:
        raise RuntimeError("heartbeat unavailable")

    monkeypatch.setattr(engine, "heartbeat", broken)
    with pytest.raises(RuntimeError):
        with engine.blocking():
            pass
    assert not engine.blocking_active()
    monkeypatch.setattr(engine, "heartbeat", original)
    with engine.blocking():
        assert engine.blocking_active()
    assert not engine.blocking_active()


# TASK-18
def test_small_clock_backstep_preserves_startup_grace(
    tmp_path: Path, clock: Clock
) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit(limit=7200)
    harness.launch()
    clock.now = 300
    harness.runner.tick()
    clock.now = 420
    rebooted = harness.reboot()
    assert rebooted.engine.get(1).startup_grace == 120
    clock.now = 419.5
    ntp_step = rebooted.reboot()
    assert ntp_step.engine.get(1).startup_grace == 120


# TASK-18
def test_boot_rollback_clamps_future_boot_start(tmp_path: Path, clock: Clock) -> None:
    path = tmp_path / "q"
    engine = core(path, 16, clock=clock)
    engine.submit(
        TaskRequest(
            repository="org/repo",
            prompt="test",
            budget_cents=100,
            time_limit_seconds=7200,
        )
    )
    task = engine.claim(managed=True)
    assert task
    clock.now = 100
    engine.heartbeat()
    clock.now = 420
    boot = core(path, 16, clock=clock)
    boot.restart()
    clock.now = 390
    boot.heartbeat()
    clock.now = 400
    boot.heartbeat()
    clock.now = 410
    next_core = core(path, 16, clock=clock)
    next_core.restart()
    assert next_core.get(1).startup_grace == 20


# TASK-18
def test_repeated_mark_serving_is_idempotent(tmp_path: Path, clock: Clock) -> None:
    cloud = FakeGceCloud()
    harness = Harness(tmp_path / "q", clock, cloud)
    harness.submit(limit=7200)
    harness.launch()
    clock.now = 100
    harness.runner.tick()
    clock.now = 200
    rebooted = harness.reboot()
    task = rebooted.engine.get(1)
    grace, restart = task.startup_grace, task.restarted_at
    assert grace == 100 and restart == 200
    clock.now = 260
    rebooted.engine.mark_serving()
    task = rebooted.engine.get(1)
    assert (task.startup_grace, task.restarted_at) == (grace, restart)


# COMPUTE-5
def test_acknowledge_corrupt_intent_is_task_conflict(
    tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = core(tmp_path / "q", 1, clock=clock)
    engine.submit(
        TaskRequest(
            repository="org/repo",
            prompt="test",
            budget_cents=100,
            time_limit_seconds=3600,
        )
    )
    task = engine.claim(managed=True)
    assert task and task.session_id
    engine.record_launch_intent(1, task.session_id, INSTALLATION)

    def broken(*args: object) -> str:
        raise ComputeError("corrupt")

    monkeypatch.setattr(tasks_module, "machine_name", broken)
    with pytest.raises(TaskConflict):
        engine.acknowledge_launch(task.session_id, "outpost-name")
