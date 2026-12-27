"""The cloud canary's limits, assertions, setup and cleanup, without a cloud."""

import os
import signal
import sys
from collections.abc import Callable, Iterator
from io import BytesIO, TextIOWrapper
from pathlib import Path
from socket import create_server
from subprocess import DEVNULL, CompletedProcess, run
from tarfile import TarInfo
from tarfile import open as open_tar
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr
from support import Clock
from support_cloud import BILLING, OWNER, CloudDouble
from support_live import script
from test_compute_contract import SESSION, make_job, make_policy
from test_gce_live import ApiDouble, Recorder, compute
from test_repositories import POLICY
from test_repositories import Fixture as Repository

from outpost.adapters.compute.gce import Gce, GceError
from outpost.adapters.compute.gce_live import GceLive
from outpost.adapters.compute.ssh import Ssh, SshError
from outpost.app import Core
from outpost.features.canary import (
    BLOCKED,
    CAPS,
    CloudCaps,
    abandoned_month,
    check_inventory,
    check_network,
    check_outage,
    check_provider_deletion,
    check_worker_vm,
    worst_case,
)
from outpost.features.reconciliation import CloudSetup
from outpost.kernel.compute import INSTALLATION_LABEL, SESSION_LABEL, WORKER_TAG
from outpost.kernel.tasks import State

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
CHECK = script("check_cloud")
HOST = script("cloud_host")
WORKER = script("cloud_worker")
PROJECT = "outpost-canary-test"
COMMIT = "c" * 40
WORKER_VM = "outpost-worker-vm"


@pytest.fixture(autouse=True)
def signals() -> Iterator[None]:
    kept = {number: signal.getsignal(number) for number in CHECK.SIGNALS}
    yield
    for number, handler in kept.items():
        signal.signal(number, handler)


def cloud() -> CloudDouble:
    double = CloudDouble(PROJECT)
    double.rows["account"]["a"] = {"name": BILLING}
    return double


SITE = CHECK.Site


def site(double: CloudDouble) -> Any:
    gcloud = CHECK.Gcloud(PROJECT, double, double.pause, double.clock)
    return SITE(gcloud, CHECK.NetworkPlan(PROJECT))


def use(monkeypatch: pytest.MonkeyPatch, double: CloudDouble) -> None:
    def make(*_: object) -> Any:
        return site(double)

    monkeypatch.setattr(CHECK, "Site", make)


def arguments(*more: str) -> Any:
    return CHECK.options(["--live", "--project", PROJECT, "--skip-tailnet", *more])


class ShellDouble:
    """The image build and the scenarios, as the project sees them."""

    def __init__(
        self,
        double: CloudDouble,
        mark: str,
        during: Callable[[], None] = lambda: None,
    ) -> None:
        self.cloud = double
        self.mark = mark
        self.during = during
        self.builds = 0

    def key(self) -> str:
        return "ssh-ed25519 AAAA"

    def prepare(self, archive: bytes) -> None:
        self.builds += 1
        self.cloud.rows["instance"]["outpost-builder"]["status"] = "TERMINATED"

    def worker(self, seconds: int = 180) -> None:
        label = f"{self.mark},{SESSION_LABEL}={SESSION}"
        self.cloud.act(
            "instance",
            "create",
            [WORKER_VM],
            {
                "zone": "us-central1-a",
                "max-run-duration": f"{seconds}s",
                "instance-termination-action": "DELETE",
                "no-restart-on-failure": "",
                "machine-type": CAPS.machine_type,
                "tags": WORKER_TAG,
                "labels": label,
                "no-address": "",
            },
        )
        self.cloud.rows["disk"][WORKER_VM]["labels"] = {INSTALLATION_LABEL: "x"}

    def host(self, config: dict[str, str], events: object) -> tuple[str, int]:
        self.worker()
        self.during()
        return WORKER_VM, 180


def quiet(_: str) -> None:
    pass


def go(
    double: CloudDouble, *more: str, during: Callable[[], None] = lambda: None
) -> ShellDouble:
    if PROJECT not in double.rows["project"]:
        CHECK.prepare(site(double), None)
    target = site(double)
    shell = ShellDouble(double, target.mark, during)
    CHECK.live(target, arguments(*more), shell, (COMMIT, b"tar"), quiet)
    return shell


def leftovers(double: CloudDouble) -> dict[str, list[str]]:
    ignored = ("project", "account", "operation")
    return {
        kind: names
        for kind, rows in double.rows.items()
        if kind not in ignored
        and (
            names := [
                n
                for n, r in rows.items()
                if not r.get("deleted") and (n != CHECK.LOCK_NETWORK or double.active())
            ]
        )
    }


# CLOUD-6
@pytest.mark.parametrize(
    "words",
    [
        [],
        ["--project", PROJECT],
        ["--live", "--skip-tailnet"],
        ["--live", "--project", PROJECT],
        ["--live", "--plan", "--project", PROJECT],
        ["--live", "--prepare", "--project", PROJECT, "--skip-tailnet"],
        ["--live", "--project", PROJECT, "--skip-tailnet", "--billing-account=A"],
        ["--prepare", "--project", PROJECT, "--delete-project"],
        ["--live", "--project", PROJECT, "--tailnet-key-file", "key"],
        ["--live", "--project", PROJECT, "--skip-tailnet", "--workers=99"],
    ],
)
def test_needs_approval_and_project(words: list[str]) -> None:
    with pytest.raises(SystemExit) as stop:
        CHECK.options(words)
    assert stop.value.code == 2


# CLOUD-6
def test_empty_tailnet_key_is_refused(tmp_path: Path) -> None:
    key = tmp_path / "key"
    key.write_text("  ")
    with pytest.raises(SystemExit):
        CHECK.options(
            [
                "--live",
                "--project",
                PROJECT,
                "--tailnet-key-file",
                str(key),
                "--owner-login",
                OWNER,
            ]
        )


# CLOUD-6
def test_plan_contacts_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(*_: object, **__: object) -> None:
        pytest.fail("contacted something")

    monkeypatch.setattr("subprocess.Popen", refuse)
    CHECK.main(["--plan", "--project", PROJECT])
    out = capsys.readouterr().out
    total = sum(cost.dollars for cost in worst_case())
    assert f"{total:6.2f}  Total" in out and total < 1
    assert "Estimated cost for one run" in out
    assert "Traffic and cleanup time can raise the actual cost" in out
    assert sum(cost.dollars for cost in abandoned_month()) < 10
    assert all(cost.source.startswith("https://") for cost in worst_case())


# CLOUD-6
def test_cost_grows_with_each_cap() -> None:
    def total(**caps: Any) -> float:
        return sum(cost.dollars for cost in worst_case(CloudCaps(**caps)))

    for name in ("workers", "worker_seconds", "core_seconds", "builder_seconds"):
        assert total(**{name: getattr(CAPS, name) * 2}) > total()


# CLOUD-6
def test_only_committed_source(monkeypatch: pytest.MonkeyPatch) -> None:
    def dirty(command: list[str], **_: object) -> CompletedProcess[bytes]:
        assert "status" in command
        return CompletedProcess(command, 0, b" M file\n", b"")

    monkeypatch.setattr("subprocess.run", dirty)
    with pytest.raises(CHECK.CloudError, match="Commit your changes"):
        CHECK.source()


# CLOUD-7
def test_run_creates_checks_and_removes_everything(
    capsys: pytest.CaptureFixture[str],
) -> None:
    double = cloud()
    seen: dict[str, list[str]] = {}
    shell = go(double, during=lambda: seen.update(leftovers(double)))
    assert shell.builds == 1
    assert {kind: len(names) for kind, names in seen.items()} == {
        "instance": 2,
        "disk": 3,
        "image": 1,
        "firewall rule": 7,
        "router": 1,
        "network": 3,  # Includes the default network and the canary lock.
        "subnet": 2,
        "service account": 1,
        "role": 1,
    }
    assert leftovers(double) == {"network": ["default"]}
    assert not double.bindings
    assert "PASS provider deleted the worker" in capsys.readouterr().out
    created = [call for call in double.calls if call[1:4] == INSTANCE_CREATE]
    assert len(created) == 2
    for call in created:
        assert "--no-address" in call
        assert "--instance-termination-action=DELETE" in call
        assert f"--machine-type={CAPS.machine_type}" in call
    # Everything but the project and login lookups names the project.
    for call in double.calls:
        if call[1] not in ("projects", "billing", "config"):
            assert f"--project={PROJECT}" in call


INSTANCE_CREATE = ["compute", "instances", "create"]


# CLOUD-7
def test_setup_is_repeatable() -> None:
    double = cloud()
    target = site(double)
    target.create(None)
    for _ in range(2):
        target.network()
        target.identity()
    assert len(double.rows["firewall rule"]) == 7
    creations = [" ".join(call) for call in double.calls if "create" in call]
    assert len(creations) == len(set(creations))
    # Refusals exist before any allowance.
    rules = list(double.rows["firewall rule"].values())
    assert [rule["flags"]["action"] for rule in rules] == ["DENY"] * 3 + ["ALLOW"] * 4


# CLOUD-11
def test_project_can_be_launched_in_only_once() -> None:
    """Restoring a deleted project brings back what was in it."""
    double = cloud()
    go(double, "--delete-project")
    double.rows["project"][PROJECT]["lifecycleState"] = "ACTIVE"
    seen = len(double.calls)
    with pytest.raises(CHECK.CloudError, match="not fresh from --prepare"):
        go(double, "--delete-project")
    assert double.active() and only_reads(double.calls[seen:])
    with pytest.raises(CHECK.CloudError, match="already exists. Choose a new ID"):
        CHECK.prepare(site(double), None)
    assert double.active() and only_reads(double.calls[seen:])


# CLOUD-11
@pytest.mark.parametrize("step", ["", "projects update"])
def test_deleted_project_cannot_be_restored_for_a_launch(step: str) -> None:
    double = cloud()
    CHECK.prepare(site(double), None)
    if step:  # The launch fails to mark the project, then deletes it.
        double.fail[step] = "503"
        double.recover = double.clock.now + 5
        with pytest.raises(CHECK.CloudError, match="503"):
            go(double, "--delete-project")
    else:
        CHECK.finish(site(double), None, True)
    double.rows["project"][PROJECT]["lifecycleState"] = "ACTIVE"
    with pytest.raises(CHECK.CloudError, match="not fresh from --prepare"):
        go(double)


# CLOUD-11
def test_prepare_survives_a_failed_mark() -> None:
    double = cloud()

    def fail_once(words: str) -> None:
        if words == f"projects update {PROJECT}":
            double.hook = lambda _: None
            raise CHECK.CloudError("503")

    double.hook = fail_once
    go(double)


# CLOUD-11
def test_prepare_waits_until_billing_is_settled() -> None:
    double = cloud()
    double.unbilled = ((0, 60), (75, 120))  # It can also disappear again.
    CHECK.prepare(site(double), None)
    assert double.clock.now >= 140
    assert leftovers(double) == {"network": ["default"]}


# CLOUD-11
def test_billing_link_waits_for_a_new_project_and_hides_the_account() -> None:
    double = cloud()
    double.fail["billing projects link"] = f"denied for {BILLING}"
    double.recover = 25
    CHECK.prepare(site(double), None)
    double = cloud()
    double.fail["billing projects link"] = f"denied for {BILLING}"
    with pytest.raises(CHECK.CloudError, match="denied for billingAccounts/<account>"):
        CHECK.prepare(site(double), None)
    assert not double.active()


# CLOUD-11
def test_unsettled_project_is_removed_and_never_launched() -> None:
    double = cloud()
    double.unbilled = ((0, 1000),)
    with pytest.raises(CHECK.CloudError, match="Billing is not active"):
        CHECK.prepare(site(double), None)
    assert not double.active()
    double.clock.now = 1000
    double.rows["project"][PROJECT]["lifecycleState"] = "ACTIVE"
    with pytest.raises(CHECK.CloudError, match="not fresh from --prepare"):
        go(double)


# CLOUD-11
def test_killed_prepare_does_not_leave_a_project_to_launch_in() -> None:
    double = cloud()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(CHECK.Site, "ready", failure(CHECK.Interrupted("killed")))
        patch.setattr(CHECK.Site, "abandon_project", quiet)
        with pytest.raises(BaseException):  # noqa: B017
            CHECK.prepare(site(double), None)
    assert double.active() and double.billed
    with pytest.raises(CHECK.CloudError, match="not fresh from --prepare"):
        go(double)


# CLOUD-11
def test_launch_refuses_unless_the_project_is_ready() -> None:
    def unbill(double: CloudDouble) -> None:
        double.billed = False

    def lock(double: CloudDouble) -> None:
        site(double).acquire()

    def pending(double: CloudDouble) -> None:
        double.late_lock = (1e9, {})

    def image(double: CloudDouble) -> None:
        double.create("image", "old", {"labels": site(double).mark})

    def address(double: CloudDouble) -> None:
        double.create("address", "other", {})

    for change, reason in (
        (unbill, "Billing is not active"),
        (lock, f"network {CHECK.LOCK_NETWORK}"),
        (pending, "still changing"),
        (image, "image old"),
        (address, "address other"),
    ):
        double = cloud()
        CHECK.prepare(site(double), None)
        change(double)
        kept, seen = leftovers(double), len(double.calls)
        with pytest.raises(CHECK.CloudError, match=reason):
            go(double, "--delete-project")
        assert double.active() and leftovers(double) == kept
        assert only_reads(double.calls[seen:])


def only_reads(calls: list[list[str]]) -> bool:
    return all({"list", "describe"} & set(call) for call in calls)


# CLOUD-7
def test_firewall_leaves_workers_one_route() -> None:
    double = cloud()
    target = site(double)
    target.create(None)
    target.network()
    workers = {
        name: rule["flags"]
        for name, rule in double.rows["firewall rule"].items()
        if rule["flags"]["target-tags"] == WORKER_TAG
    }
    for direction, side in (("EGRESS", "destination"), ("INGRESS", "source")):
        deny, allow = (
            next(
                flags
                for flags in workers.values()
                if (flags["direction"], flags["action"]) == (direction, action)
            )
            for action in ("DENY", "ALLOW")
        )
        assert deny[f"{side}-ranges"] == "0.0.0.0/0" and deny["rules"] == "all"
        assert allow[f"{side}-ranges"] == "10.42.0.2/32"
        assert int(allow["priority"]) < int(deny["priority"])
        assert allow["rules"] == ("tcp:8443" if direction == "EGRESS" else "tcp:22")
    assert len(workers) == 4


# CLOUD-8
def test_foreign_project_is_never_used() -> None:
    double = cloud()
    double.rows["project"][PROJECT] = {"name": PROJECT, "labels": {}}
    with pytest.raises(CHECK.CloudError, match="lacks the label"):
        go(double, "--delete-project")
    assert not double.enabled and not double.billed
    assert PROJECT in double.rows["project"]
    with pytest.raises(CHECK.CloudError, match="not Outpost's"):
        site(double).delete_project()


# CLOUD-8
def test_description_alone_does_not_own_a_labelable_resource() -> None:
    double = cloud()
    target = site(double)
    target.create(None)
    double.rows["disk"]["unrelated"] = {
        "name": "unrelated",
        "zone": "zones/us-central1-a",
        "description": target.mark,
    }
    target.teardown()
    assert "unrelated" in double.rows["disk"]


# CLOUD-8
def test_launch_never_creates_a_project() -> None:
    double = cloud()
    target = site(double)
    with pytest.raises(CHECK.CloudError, match="Run --prepare first"):
        CHECK.live(target, arguments(), ShellDouble(double, ""), (COMMIT, b""), quiet)
    assert not double.rows["project"]


# CLOUD-8
def test_ambiguous_billing_account_stops_before_creation() -> None:
    double = cloud()
    double.rows["account"]["b"] = {"name": "billingAccounts/OTHER"}
    with pytest.raises(CHECK.CloudError, match="Found 2 open"):
        go(double)
    assert not double.rows["project"]


# CLOUD-8
def test_foreign_resources_survive_and_stop_setup() -> None:
    double = cloud()
    target = site(double)
    target.create(None)
    foreign: dict[str, Any] = {"zone": "zones/z", "region": "regions/r"}
    for kind in CHECK.KINDS:
        name = "outpost" if kind.name == "network" else f"foreign-{kind.name}"
        double.rows[kind.name][name] = foreign | {
            "name": name,
            "email": name,
            "due": 1e9,
            "status": "RUNNING",
            "labels": {INSTALLATION_LABEL: "canary-other"},
            "description": f"{INSTALLATION_LABEL}=canary-other",
        }
    kept = leftovers(double)
    with pytest.raises(CHECK.CloudError, match="is not empty"):
        go(double)
    with pytest.raises(CHECK.CloudError, match="network outpost exists but is not"):
        target.network()
    target.teardown()
    assert leftovers(double) == kept


def failure(error: BaseException) -> Callable[[], None]:
    def stop() -> None:
        raise error

    return stop


# CLOUD-8
@pytest.mark.parametrize(
    "stop",
    [
        failure(AssertionError("probe reached the internet")),
        failure(SshError("gone")),
        failure(MemoryError()),
        lambda: signal.raise_signal(signal.SIGINT),
        lambda: signal.raise_signal(signal.SIGTERM),
        lambda: signal.raise_signal(signal.SIGHUP),
    ],
)
def test_cleans_up_after_failure_or_signal(stop: Callable[[], None]) -> None:
    double = cloud()
    for number in CHECK.SIGNALS:
        signal.signal(number, CHECK._interrupt)
    with pytest.raises(BaseException) as raised:
        go(double, during=stop)
    assert not isinstance(raised.value, CHECK.CloudError)
    assert leftovers(double) == {"network": ["default"]}
    assert not double.bindings


# CLOUD-8
@pytest.mark.parametrize("more", [(), ("--delete-project",)])
def test_cleanup_continues_without_a_terminal(
    monkeypatch: pytest.MonkeyPatch, more: tuple[str, ...]
) -> None:
    """Ctrl-C also stops a program that this output is piped into."""
    double = cloud()
    reader, writer = os.pipe()
    os.close(reader)
    with os.fdopen(writer, "wb", buffering=0) as raw:
        gone = TextIOWrapper(raw, write_through=True)

        def stop() -> None:
            monkeypatch.setattr(sys, "stdout", gone)
            monkeypatch.setattr(sys, "stderr", gone)
            raise SshError("gone")

        with pytest.raises(SshError):
            go(double, *more, during=stop)
        monkeypatch.undo()
        gone.detach()
    assert leftovers(double) == {"network": ["default"]}
    assert not double.bindings and double.active() != bool(more)


# CLOUD-8
def test_teardown_removes_another_logins_binding() -> None:
    double = cloud()
    target = site(double)
    target.create(None)
    target.identity()
    role = "roles/iap.tunnelResourceAccessor"
    foreign = {
        ("user:other@example.com", role, "None"),
        ("user:other@example.com", "roles/owner", "None"),
        (
            f"serviceAccount:{target.account}",
            f"projects/{PROJECT}/roles/outpostCore_foreign",
            "None",
        ),
    }
    double.bindings = {
        (m.replace("person", "other"), r, c) for m, r, c in double.bindings
    } | foreign
    target.teardown()
    assert double.bindings == foreign


LAST_RULE = "compute firewall-rules create outpost-allow-operator-iap"


# CLOUD-7
@pytest.mark.parametrize(
    "change",
    [
        {"disabled": True},
        {"priority": 2000},
        {"targetTags": []},
        {"sourceTags": ["extra"]},
        {"sourceServiceAccounts": ["other@example.com"]},
        {"destinationRanges": ["10.0.0.0/8"]},
        {"denied": [{"IPProtocol": "tcp"}]},
        {"network": "networks/default"},
    ],
)
def test_changed_firewall_rule_stops_the_run(change: dict[str, Any]) -> None:
    double = cloud()

    def alter(words: str) -> None:
        if words == LAST_RULE:
            double.rows["firewall rule"]["outpost-deny-worker-egress"] |= change

    double.hook = alter
    with pytest.raises(AssertionError, match="outpost-deny-worker-egress"):
        go(double)
    assert not double.rows["operation"]


# CLOUD-7
def test_extra_firewall_rule_stops_the_run() -> None:
    double = cloud()

    def add(words: str) -> None:
        if words == LAST_RULE:
            rules = double.rows["firewall rule"]
            flags = rules["outpost-allow-core-jump"]["flags"]
            double.act("firewall rule", "create", ["surprise"], flags)

    double.hook = add
    with pytest.raises(AssertionError, match="surprise"):
        go(double)


# CLOUD-8
def test_signal_during_cleanup_does_not_stop_it() -> None:
    double = cloud()
    for number in CHECK.SIGNALS:
        signal.signal(number, CHECK._interrupt)

    def again(words: str) -> None:
        if "firewall-rules delete" in words:
            signal.raise_signal(signal.SIGINT)

    double.hook = again
    go(double)
    assert leftovers(double) == {"network": ["default"]}


# CLOUD-8
def test_cleanup_waits_for_a_late_machine() -> None:
    """A create call that was cut off can still take effect."""
    double = cloud()

    def interrupted() -> None:
        row = double.rows["instance"].pop(WORKER_VM)
        double.rows["disk"].pop(WORKER_VM)
        double.late.append((double.clock.now + 90, WORKER_VM, row))
        raise CHECK.Interrupted("stopped")

    with pytest.raises(CHECK.Interrupted):
        go(double, during=interrupted)
    assert not double.late and leftovers(double) == {"network": ["default"]}


# CLOUD-8
def test_incomplete_cleanup_is_reported_and_can_resume() -> None:
    double = cloud()
    double.fail["images delete"] = f"denied for {OWNER}"
    with pytest.raises(CHECK.CloudError, match="Run --teardown") as raised:
        go(double)
    assert OWNER not in str(raised.value) and "<account>" in str(raised.value)
    assert leftovers(double)["image"] == [f"outpost-{COMMIT[:12]}"]
    double.fail.clear()
    CHECK.finish(site(double), None, False)
    assert leftovers(double) == {"network": ["default"]}


# CLOUD-8
def test_project_is_deleted_even_when_cleanup_fails() -> None:
    double = cloud()
    double.fail["images delete"] = "denied"
    with pytest.raises(CHECK.CloudError, match="incomplete"):
        go(double, "--delete-project")
    assert not double.active()


# CLOUD-8
def test_second_run_cannot_enter_before_the_first_creates_vms() -> None:
    double = cloud()

    def both_passed(_: object) -> dict[str, set[str]]:
        return {}

    def run_competing_canary(words: str) -> None:
        if words != f"projects update {PROJECT}":
            return
        double.hook = lambda _: None
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(CHECK.Site, "ready", both_passed)
            with pytest.raises(CHECK.InUse, match="already exists"):
                go(double, "--delete-project")
        assert double.active()

    CHECK.prepare(site(double), None)
    double.hook = run_competing_canary
    go(double)
    assert double.active()


# CLOUD-8
def test_failed_preflight_preserves_a_retained_project() -> None:
    double = cloud()
    site(double).create(None)
    double.fail["instances list"] = "unavailable"
    with pytest.raises(CHECK.CloudError, match="unavailable"):
        go(double, "--delete-project")
    assert double.active()


# CLOUD-8
def test_failed_or_stopped_reservation_leaves_an_empty_project() -> None:
    stops: list[Callable[[], None]] = [
        failure(CHECK.CloudError("unavailable")),
        failure(CHECK.Interrupted("stopped")),
    ]
    for stop in stops:
        double = cloud()
        CHECK.prepare(site(double), None)

        def reserve(words: str, stop: Callable[[], None] = stop) -> None:
            if words == f"compute networks create {CHECK.LOCK_NETWORK}":
                stop()

        double.hook = reserve
        with pytest.raises((CHECK.CloudError, CHECK.Interrupted)):
            go(double, "--delete-project")
        assert double.active()
        assert leftovers(double) == {"network": ["default"]}


# CLOUD-8
def test_stopped_reservation_removes_a_late_lock_but_never_another_runs() -> None:
    for owner in ("this run", "another run"):
        double = cloud()
        site(double).create(None)

        def stop(words: str, double: CloudDouble = double, owner: str = owner) -> None:
            if words != f"compute networks create {CHECK.LOCK_NETWORK}":
                return
            double.hook = lambda _: None
            lock = double.rows["network"].pop(CHECK.LOCK_NETWORK)
            if owner == "another run":
                site(double).acquire()
            else:
                double.late_lock = (double.clock.now + 25, lock)
            raise CHECK.Interrupted("stopped")

        double.hook = stop
        with pytest.raises(CHECK.Interrupted):
            go(double)
        double.clock.now += 100
        double.expire()
        kept = CHECK.LOCK_NETWORK in double.rows["network"]
        assert kept == (owner == "another run")


# CLOUD-8
def test_unreachable_zone_is_not_an_empty_one() -> None:
    double = cloud()
    target = site(double)
    target.create(None)
    double.rows["disk"]["paid"] = {
        "name": "paid",
        "zone": "zones/us-central1-a",
        "labels": {INSTALLATION_LABEL: target.id},
    }
    double.unreachable = {"disk"}
    with pytest.raises(CHECK.CloudError, match="zone unreachable"):
        CHECK.finish(target, None, delete_project=False)
    double.unreachable.clear()
    CHECK.finish(target, None, delete_project=False)
    assert not double.rows["disk"]


# CLOUD-8
def test_failed_setup_spares_a_project_another_run_reserved() -> None:
    double = cloud()

    def compete(words: str) -> None:
        if words == "iam roles list":
            double.hook = lambda _: None
            site(double).acquire()
            raise CHECK.Interrupted("stopped")

    double.hook = compete
    with pytest.raises(CHECK.Interrupted):
        go(double, "--delete-project")
    assert double.active()


# CLOUD-8
@pytest.mark.parametrize("step", ["billing projects link", "services enable"])
def test_failed_project_setup_removes_the_new_project(step: str) -> None:
    double = cloud()
    double.fail[step] = "refused"
    with pytest.raises(CHECK.CloudError, match="refused"):
        go(double, "--delete-project")
    assert not double.active()


# CLOUD-8
@pytest.mark.parametrize("step", ["iam roles list", "compute snapshots list"])
def test_failed_first_inventory_removes_the_new_project(step: str) -> None:
    double = cloud()
    double.fail[step] = "API has not been used in project"
    with pytest.raises(CHECK.CloudError, match="has not been used"):
        go(double, "--delete-project")
    assert not double.active()


# CLOUD-8
def test_teardown_refuses_a_foreign_project_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    double = cloud()
    double.enabled = True
    double.rows["project"][PROJECT] = {"name": PROJECT, "labels": {}}
    binding = (f"user:{OWNER}", "roles/iap.tunnelResourceAccessor", "None")
    double.bindings.add(binding)
    use(monkeypatch, double)
    with pytest.raises(SystemExit, match="not Outpost's"):
        CHECK.main(["--teardown", "--project", PROJECT, "--delete-project"])
    assert double.bindings == {binding} and double.active()


# CLOUD-8
def test_teardown_can_repeat_after_project_deletion(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    double = cloud()
    go(double)
    use(monkeypatch, double)
    for _ in range(2):
        CHECK.main(["--teardown", "--project", PROJECT, "--delete-project"])
        assert not double.active()
    assert "already shut down" in capsys.readouterr().out


# CLOUD-8
@pytest.mark.parametrize(
    "step", ["instances list", "get-iam-policy", "networks list", "projects describe"]
)
def test_cleanup_survives_a_failed_lookup(step: str) -> None:
    double = cloud()

    def outage() -> None:
        double.fail[step] = "503"
        double.recover = double.clock.now + 25
        raise SshError("gone")

    with pytest.raises(SshError):
        go(double, "--delete-project", during=outage)
    assert leftovers(double) == {"network": ["default"]}
    assert not double.bindings and not double.active()


# CLOUD-9
@pytest.mark.parametrize("step", ["instances list", "operations list"])
def test_one_failed_lookup_does_not_waste_the_run(step: str) -> None:
    double = cloud()

    def blip() -> None:
        double.fail[step] = "503"
        double.recover = double.clock.now + 25

    real = CHECK.Site.provider_deletion

    def deletion(target: Any, name: str, seconds: int) -> None:
        blip()
        real(target, name, seconds)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(CHECK.Site, "provider_deletion", deletion)
        go(double)
    assert leftovers(double) == {"network": ["default"]}


# CLOUD-8
def test_teardown_passes_once_an_unready_project_is_deleted(
    capsys: pytest.CaptureFixture[str],
) -> None:
    double = cloud()
    double.fail |= {"billing projects link": "refused", "projects delete": "refused"}
    with pytest.raises(CHECK.CloudError, match="refused"):
        go(double)
    assert double.active() and not double.enabled
    double.fail.clear()
    CHECK.finish(site(double), None, True)
    assert not double.active()
    assert "shut down" in capsys.readouterr().out


# CLOUD-9
def test_machine_found_after_a_lost_reply_is_inspected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(HOST, "LEDGER", tmp_path / "created")
    api = ApiDouble(lose="POST")
    adapter = Gce(
        make_policy(deadline_seconds=1800),
        HOST.CanaryTransport(compute(api), None, 1800),
    )
    machine = adapter.create(SESSION)
    api.instances[machine.name]["serviceAccounts"] = [{"email": "x"}]

    with pytest.raises(AssertionError, match="wrong service account"):
        adapter._transport.bootstrap(machine, "m", b"")  # pyright: ignore[reportPrivateUsage]


# CLOUD-9
def test_worker_must_outlive_the_core() -> None:
    double = cloud()

    def slow(words: str) -> None:
        if "instances delete outpost-core" in words:
            double.pause(200)
            double.expire()

    double.hook = slow
    with pytest.raises(AssertionError, match="before the core was gone"):
        go(double)


# CLOUD-8
def test_leftover_machine_blocks_a_new_run() -> None:
    double = cloud()
    target = site(double)
    target.create(None)
    ShellDouble(double, target.mark).worker()
    with pytest.raises(CHECK.CloudError, match="use --teardown"):
        go(double, "--delete-project")
    assert double.active()  # Another run may be using it.


# CLOUD-6
def test_quota_and_machine_cap_stop_before_a_machine() -> None:
    double = cloud()
    double.t2a = 1
    for _ in range(2):  # First --prepare refuses, then --live.
        with pytest.raises(CHECK.CloudError, match="Request more quota"):
            go(double)
        assert leftovers(double) == {"network": ["default"]} and double.active()
    target = site(double)
    for name in ("one", "two"):
        double.rows["instance"][name] = {"name": name, "due": 1e9}
    with pytest.raises(CHECK.CloudError, match="cap"):
        target.machine("three", "k", 60, user="u", image=(), options=())


# CLOUD-6
@pytest.mark.parametrize(
    "created,alive,seconds,message",
    [
        (CAPS.workers, 0, 180, "VM cap"),
        (0, CAPS.alive, 180, "VM cap"),
        (0, 0, CAPS.worker_seconds + 1, "lifetime"),
        (1, 1, CAPS.worker_seconds, None),
    ],
)
def test_worker_caps_hold_on_the_core(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    created: int,
    alive: int,
    seconds: int,
    message: str | None,
) -> None:
    ledger = tmp_path / "created"
    ledger.write_text("name\n" * created)
    monkeypatch.setattr(HOST, "LEDGER", ledger)
    api = ApiDouble()
    api.instances = {str(n): {"name": str(n)} for n in range(alive)}
    transport = HOST.CanaryTransport(compute(api), None, seconds)
    adapter = Gce(make_policy(deadline_seconds=seconds), transport)
    if message is None:
        assert adapter.create(SESSION)
        assert len(ledger.read_text().split()) == created + 1
    else:
        with pytest.raises(GceError, match=message):
            transport.insert_instance(
                "outpost-test-123", "us-central1-a", "name", {"name": "name"}
            )
        assert "POST" not in [method for method, _ in api.calls]


# CLOUD-9
@pytest.mark.parametrize("stage,machines", [("before", 0), ("after", 1)])
def test_crash_is_a_real_kill_around_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, machines: int
) -> None:
    class Killed(BaseException):
        pass

    def kill(_: int, number: int) -> None:
        assert number == signal.SIGKILL
        raise Killed

    monkeypatch.setattr(HOST, "LEDGER", tmp_path / "created")
    monkeypatch.setattr("os.kill", kill)
    api = ApiDouble()
    transport = HOST.CanaryTransport(compute(api), None, 1800, crash=stage)
    with pytest.raises(Killed):
        Gce(make_policy(deadline_seconds=1800), transport).create(SESSION)
    assert len(api.instances) == machines


DIE = """
import os, sys, threading, time
sys.path.insert(0, sys.argv[1])
import cloud_host

memory = [bytes(1000) for _ in range(300_000)]  # A large process ends slowly.

def crash():
    cloud_host.die()
    os.write(1, b"alive")

threading.Thread(target=crash).start()
time.sleep(30)
"""


# CLOUD-9
def test_nothing_runs_after_the_crash() -> None:
    """The core creates VMs on a thread, which can briefly outlive a plain kill."""
    scripts = str(Path(__file__).parents[1] / "scripts")
    for _ in range(3):
        done = run([sys.executable, "-c", DIE, scripts], capture_output=True)
        assert done.returncode == -signal.SIGKILL and not done.stdout


GOOD_VM: dict[str, Any] = {
    "scheduling": {
        "maxRunDuration": {"seconds": "180"},
        "instanceTerminationAction": "DELETE",
    },
    "machineType": f"zones/z/machineTypes/{CAPS.machine_type}",
    "tags": {"items": [WORKER_TAG]},
    "networkInterfaces": [{"networkIP": "10.42.1.2"}],
}


BAD_VMS: list[dict[str, Any]] = [
    {"scheduling": {}},
    {
        "scheduling": {
            "maxRunDuration": {"seconds": "181"},
            "instanceTerminationAction": "DELETE",
        }
    },
    {
        "scheduling": {
            "maxRunDuration": {"seconds": "180"},
            "instanceTerminationAction": "STOP",
        }
    },
    {"scheduling": GOOD_VM["scheduling"] | {"automaticRestart": True}},
    {"machineType": "machineTypes/n2-standard-8"},
    {"tags": {}},
    {"serviceAccounts": [{"email": "x"}]},
    {"canIpForward": True},
    {"networkInterfaces": [{"accessConfigs": [{"natIP": "1.2.3.4"}]}]},
    {"networkInterfaces": [{"ipv6AccessConfigs": [{}]}]},
]


# CLOUD-9
@pytest.mark.parametrize("change", BAD_VMS)
def test_bad_worker_vm_fails(change: dict[str, Any]) -> None:
    check_worker_vm(GOOD_VM, 180)
    with pytest.raises(AssertionError):
        check_worker_vm(GOOD_VM | change, 180)


# CLOUD-9
def test_any_open_path_fails() -> None:
    good = {"gateway": "open"} | dict.fromkeys(BLOCKED, "blocked")
    check_network(good)
    for name, value in good.items():
        wrong = "blocked" if value == "open" else "open"
        with pytest.raises(AssertionError):
            check_network(good | {name: wrong})
        with pytest.raises(AssertionError):
            check_network({k: v for k, v in good.items() if k != name})


# CLOUD-9
def test_outage_needs_two_minutes_contact_and_success() -> None:
    states = ["QUEUED", "STARTING", "RUNNING", "SHIPPING", "SUCCEEDED"]
    check_outage(states, down=120, contact=201, back=200)
    for changed in (
        {"down": 119.0},
        {"contact": 200.0},
    ):
        with pytest.raises(AssertionError):
            values = {"down": 120.0, "contact": 201.0, "back": 200.0} | changed
            check_outage(states, **values)
    with pytest.raises(AssertionError, match="LOST"):
        check_outage([*states[:3], "LOST"], down=120, contact=201, back=200)


# CLOUD-9
def test_outage_waits_for_publication_after_cleanup() -> None:
    """The core removes the VM first and publishes in a later step."""

    def task(state: State, cleaned: bool) -> SimpleNamespace:
        return SimpleNamespace(state=state, cleaned=cleaned)

    assert not HOST.finished(task(State.SHIPPING, True))
    assert not HOST.finished(task(State.SUCCEEDED, False))
    for state in (State.SUCCEEDED, State.LOST, State.FAILED):
        assert HOST.finished(task(state, True))


# CLOUD-9
def test_failed_inspection_names_the_property(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(HOST, "LEDGER", tmp_path / "created")
    transport = HOST.CanaryTransport(compute(ApiDouble()), None, 1800)
    with pytest.raises(GceError):  # The VM gets another deadline than expected.
        Gce(make_policy(deadline_seconds=900), transport).create(SESSION)
    assert "wrong provider deadline" in capsys.readouterr().out


# CLOUD-9
def test_worker_log_is_shown_before_its_machine_goes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    events: list[str] = []

    class Site:
        def read(self, session: str, name: str) -> str:
            events.append(f"read {name}")
            return "agent exited early"

    def removed(_: object, session: str) -> None:
        events.append("deleted")

    monkeypatch.setattr(HOST.CloudCompute, "delete", removed)
    backend = object.__new__(HOST.Backend)
    backend._site = Site()
    backend.delete(SESSION)
    assert events == ["read log", "deleted"]
    assert "agent exited early" in capsys.readouterr().out


# CLOUD-9
@pytest.mark.parametrize("joined", [False, True])
def test_tailnet_is_left_only_if_it_was_joined(
    monkeypatch: pytest.MonkeyPatch, joined: bool
) -> None:
    ran: list[list[str]] = []

    def record(command: list[str], **_: object) -> CompletedProcess[bytes]:
        ran.append(command)
        return CompletedProcess(command, 0, b"", b"")

    class Access:
        def close(self) -> None:
            raise OSError("cleanup failed")

    monkeypatch.setattr("subprocess.run", record)
    with pytest.raises(OSError, match="cleanup failed"):
        HOST.leave(Access(), SimpleNamespace(joined=joined))
    assert ran == ([["tailscale", "logout"]] if joined else [])


# CLOUD-9
def test_only_the_provider_may_delete() -> None:
    check_provider_deletion(["insert", "compute.instances.deferredDelete"])
    for kinds in ([], ["insert", "delete"], ["delete", "deferredDelete"]):
        with pytest.raises(AssertionError):
            check_provider_deletion(kinds)


# CLOUD-9
def test_inventory_names_what_is_left() -> None:
    check_inventory({"disk": {"old"}}, {"disk": {"old"}, "image": set()})
    with pytest.raises(AssertionError, match="disk new"):
        check_inventory({"disk": {"old"}}, {"disk": {"old", "new"}})


# CLOUD-9
def test_run_fails_if_a_caller_deletes_the_worker() -> None:
    double = cloud()
    gone: list[float] = []

    def later(words: str) -> None:
        if "instances delete outpost-core" in words:
            gone.append(double.clock.now)
        waiting = gone and double.clock.now > gone[0]
        if waiting and WORKER_VM in double.rows["instance"]:
            double.delete("instance", WORKER_VM)

    double.hook = later
    with pytest.raises(AssertionError, match="no provider deletion"):
        go(double)
    assert leftovers(double) == {"network": ["default"]}


# CLOUD-9
def test_failure_shows_each_console_before_cleanup(
    capsys: pytest.CaptureFixture[str],
) -> None:
    double = cloud()
    with pytest.raises(SshError):
        go(double, during=failure(SshError("unreachable")))
    out = capsys.readouterr().out
    for name in ("outpost-core", WORKER_VM):
        assert f"Guest setup failed on {name} for <account>" in out
    double = cloud()
    double.fail["get-serial-port-output outpost-core"] = "denied"
    with pytest.raises(SshError):
        go(double, during=failure(SshError("unreachable")))
    assert f"Guest setup failed on {WORKER_VM} for <account>" in capsys.readouterr().out
    assert leftovers(double) == {"network": ["default"]}


# CLOUD-9
def test_refused_worker_creation_shows_the_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(HOST, "LEDGER", tmp_path / "created")
    api = ApiDouble(refuse={"POST": (403, "forbidden")})
    transport = HOST.CanaryTransport(compute(api), None, 1800)
    with pytest.raises(GceError):
        Gce(make_policy(deadline_seconds=1800), transport).create(SESSION)
    assert "Compute Engine returned 403 forbidden" in capsys.readouterr().out


# CLOUD-8
def test_leftover_data_disk_blocks_a_new_run() -> None:
    """Its files would mix with those of the new run."""
    double = cloud()
    target = site(double)
    target.create(None)
    flags = {"labels": target.mark, "zone": "us-central1-b"}
    double.create("disk", "outpost-core-data", flags)
    with pytest.raises(CHECK.CloudError, match="use --teardown"):
        go(double)
    assert not double.rows["operation"] and "outpost" not in double.rows["network"]


# CLOUD-7
def test_new_project_and_released_address_may_lag() -> None:
    double = cloud()
    double.fail["billing projects describe"] = "permission denied"
    double.recover = 25

    def release(words: str) -> None:
        if "routers delete" in words:
            double.rows["address"]["nat"] = {"name": "nat", "purpose": "NAT_AUTO"}
            double.released = double.clock.now + 40

    double.hook = release
    go(double)
    assert not double.rows["address"]


# CLOUD-9
def test_failed_delivery_shows_the_worker_console(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Unreachable:
        def connect(self, *_: object) -> None:
            raise SshError("unreachable")

    def no_revoke_needed(*_: object) -> None:
        pass

    def console(*_: object) -> str:
        return "Guest setup failed: CalledProcessError nft"

    monkeypatch.setattr(HOST, "LEDGER", tmp_path / "created")
    api = compute(ApiDouble())
    monkeypatch.setattr(api, "console", console)
    policy = make_policy(deadline_seconds=1800)
    adapter = Gce(policy, HOST.CanaryTransport(api, Unreachable(), 1800))
    with pytest.raises(GceError):
        adapter.bootstrap(adapter.create(SESSION), make_job(), no_revoke_needed)
    assert "Guest setup failed: CalledProcessError nft" in capsys.readouterr().out


# CLOUD-6
def test_zone_is_limited_to_the_machine_series() -> None:
    assert arguments().zone == "us-central1-a"
    assert arguments("--zone", "us-central1-f").zone == "us-central1-f"
    with pytest.raises(SystemExit):
        arguments("--zone", "us-central1-c")


# CLOUD-9
def test_image_script_cannot_be_swallowed_by_its_commands(tmp_path: Path) -> None:
    ran: list[tuple[list[str], dict[str, Any]]] = []
    copies: list[str] = []
    payloads: list[bytes] = []

    def record(command: list[str], **options: Any) -> CompletedProcess[bytes]:
        ran.append((command, options))
        return CompletedProcess(command, 0, b"", b"")

    class Remote:
        def connect(self, *_: object, **__: object) -> None:
            pass

        def run(self, *remote: object, **options: Any) -> bytes:
            copies.append(str(remote[-1]))
            payloads.append(options["data"])
            if len(copies) in (1, 3):
                raise SshError("the proxy was slow")
            return b""

        def command(self, *remote: str) -> list[str]:
            return list(remote)

    def remote(_: str) -> Remote:
        return Remote()

    shell = CHECK.Shell(site(cloud()), tmp_path, run=record)
    shell._ssh = remote
    script_bytes = b"#!/bin/sh\n# committed image script\n"
    archive = BytesIO()
    with open_tar(fileobj=archive, mode="w") as packed:
        member = TarInfo("scripts/cloud_image.sh")
        member.size = len(script_bytes)
        packed.addfile(member, BytesIO(script_bytes))
    shell.prepare(archive.getvalue())
    assert payloads[-1] == script_bytes
    command, options = ran[-1]
    assert command[-1] == "sudo sh /tmp/cloud_image.sh"
    assert copies == [
        *["cat > /tmp/outpost.tar"] * 2,
        *["cat > /tmp/cloud_image.sh"] * 2,
    ]
    assert options["stdin"] == DEVNULL and "input" not in options


# CLOUD-9
def test_public_address_or_forwarding_rule_fails() -> None:
    double = cloud()
    target = site(double)
    target.create(None)
    double.rows["address"]["nat"] = {"name": "nat", "purpose": "NAT_AUTO"}
    target.public_checks()
    for kind, row in (
        ("address", {"name": "a"}),
        ("forwarding rule", {"name": "f"}),
        (
            "instance",
            {"name": "i", "due": 1e9, "networkInterfaces": [{"accessConfigs": [1]}]},
        ),
        (
            "instance",
            {
                "name": "i",
                "due": 1e9,
                "networkInterfaces": [{"ipv6AccessConfigs": [1]}],
            },
        ),
    ):
        double.rows[kind]["bad"] = row
        with pytest.raises(AssertionError):
            target.public_checks()
        del double.rows[kind]["bad"]


HOST_SCRIPT = """
import json, sys
config = json.loads(sys.stdin.readline())
print("PASS one", flush=True)
print("@" + json.dumps({"tailnet": "host", "owner": config["secret"]}), flush=True)
assert json.loads(sys.stdin.readline()) == {"answer": 1}
if len(sys.argv) == 1:
    print("@" + json.dumps({"deadline": "vm", "seconds": 180}), flush=True)
"""


# CLOUD-9
def test_host_events_are_answered_and_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    more: list[str] = []

    def connect(*_: object, **__: object) -> None:
        pass

    def command(*_: object) -> list[str]:
        return [sys.executable, "-c", HOST_SCRIPT, *more]

    monkeypatch.setattr(Ssh, "connect", connect)
    monkeypatch.setattr(Ssh, "command", command)
    shell = CHECK.Shell(site(cloud()), tmp_path)

    def answer(event: dict[str, str]) -> dict[str, int]:
        assert event["owner"] == "sentinel"
        return {"answer": 1}

    config = {"secret": "sentinel"}
    assert shell.host(config, answer) == ("vm", 180)
    out = capsys.readouterr().out
    assert "PASS one" in out and "sentinel" not in out
    more.append("no deadline")
    with pytest.raises(CHECK.CloudError, match="scenarios"):
        shell.host(config, answer)


# CLOUD-10
def test_worker_keeps_contact_through_an_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock()
    sent: list[str] = []

    class Job:
        base = "b" * 40
        session_id = SESSION

        def request(self, action: str, body: bytes) -> bytes:
            sent.append(action)
            if action == "heartbeat" and sent.count(action) == 1:
                raise ConnectionRefusedError
            return b""

    class Container:
        def __enter__(self) -> "Container":
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def run(self, command: tuple[str, ...]) -> bytes:
            return b"PASS" if command[0] == "sh" else b"right\n"

    def container(*_: object, **__: object) -> Container:
        return Container()

    def nothing(*_: object) -> bytes:
        return b"bundle"

    def pause(_: float) -> None:
        clock.now += 1

    monkeypatch.setattr("outpost.worker.main.INTERVAL", 0.01)
    monkeypatch.setattr(WORKER, "launch", container)
    monkeypatch.setattr(WORKER, "checkout", nothing)
    monkeypatch.setattr("local_worker.proposal", nothing)
    monkeypatch.setattr(WORKER, "sleep", pause)
    WORKER.outlive(Job())
    assert sent[:2] == ["base", "ready"]
    assert sent.count("heartbeat") >= 2
    assert [a for a in sent if a != "heartbeat"][2:] == ["checkpoint", "result"]


# CLOUD-10
def test_probe_reports_open_and_blocked_tcp() -> None:
    with create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        assert WORKER.tcp("127.0.0.1", port) == "open"
    assert WORKER.tcp("127.0.0.1", port) == "blocked"


# CLOUD-10
def test_core_controls_every_outside_target(monkeypatch: pytest.MonkeyPatch) -> None:
    """The other targets are on the core. The firewall comparison covers them."""

    def opened(*_: object) -> str:
        return "open"

    for name in ("tcp", "dns", "lookup"):
        monkeypatch.setattr(WORKER, name, opened)
    assert set(BLOCKED) - set(WORKER.outside()) == {
        "core_ssh",
        "core_owner",
        "core_dns",
    }


# CLOUD-9
@pytest.mark.parametrize(
    "step", ["instances list", "forwarding-rules list", "addresses list"]
)
def test_public_checks_survive_a_failed_lookup(step: str) -> None:
    double = cloud()
    target = site(double)
    target.create(None)
    double.fail[step] = "503"
    double.recover = double.clock.now + 25
    target.public_checks()


# CLOUD-10
def test_probe_covers_every_blocked_target(monkeypatch: pytest.MonkeyPatch) -> None:
    def blocked(*_: object) -> str:
        return "blocked"

    for name in ("tcp", "dns", "lookup"):
        monkeypatch.setattr(WORKER, name, blocked)

    class Job:
        address, port = "10.42.0.2", 8443

    assert set(WORKER.probe(Job())) == {"gateway", *BLOCKED}


# COMPUTE-6
def test_core_composes_cloud_compute_with_its_reconciler(tmp_path: Path) -> None:
    api = ApiDouble()
    policy = make_policy()
    adapter = Gce(policy, GceLive(compute(api), Recorder()))
    adapter.create(SESSION)  # An orphan from an earlier core.
    core = Core(
        tmp_path / "tasks.db",
        SecretStr("a" * 64),
        POLICY,
        Repository().app(),
        CloudSetup(adapter, "10.42.0.2", 8443, "ab" * 32),
        {},
    )
    core.runner.engine.set_daily_budget(100)
    core.runner.tick()
    assert not api.instances
