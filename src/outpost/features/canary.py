"""Limits and assertions shared by the canaries and the offline checks."""

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import cast

from outpost.features.gateway import ModelRequest, Route
from outpost.features.tasks import TaskEngine
from outpost.kernel.compute import CORE_TAG, WORKER_TAG
from outpost.kernel.tasks import State


def check_statuses(actual: dict[str, int], expected: dict[str, int]) -> None:
    for name, code in expected.items():
        assert actual.get(name) == code, (
            f"{name} expected {code}, got {actual.get(name)}"
        )
        print(f"PASS {name} HTTP {code}")
    assert actual.keys() == expected.keys()


@dataclass
class Provider:
    unknown: bool = False
    calls: list[ModelRequest] = field(default_factory=list)

    def routes(self) -> dict[str, Route]:
        # Four input and six output tokens reserve ceil(0.4 + 1.5) cents.
        return {"local": Route(True, 10, 100_000, 250_000, len, self.send)}

    def send(self, request: ModelRequest) -> object:
        self.calls.append(request)
        if self.unknown:
            raise TimeoutError
        return {"text": "answer", "cost_cents": 2}


def check_budget(
    engine: TaskEngine, provider: Provider, status: int, calls: int
) -> None:
    check_statuses({"model": status}, {"model": 200 if calls else 403})
    assert len(provider.calls) == calls
    assert engine.spent(1) == engine.spent_today() == 2 * calls
    state = State.RUNNING if calls else State.EXPIRED
    assert engine.get(1).state == state
    print(f"PASS {state}, {calls} forwards, {2 * calls} cents")


@dataclass(frozen=True)
class CloudCaps:
    """Hard limits for one cloud run. No option can raise them."""

    machine_type: str = "t2a-standard-1"
    disk_gb: int = 20
    data_gb: int = 10
    alive: int = 2  # The core or image builder, and one worker.
    workers: int = 12
    worker_seconds: int = 1800
    core_seconds: int = 3 * 3600
    builder_seconds: int = 3600


CAPS = CloudCaps()
_COMPUTE = "https://cloud.google.com/products/compute/pricing/general-purpose"
_DISKS = "https://cloud.google.com/compute/disks-image-pricing"
_NAT = "https://cloud.google.com/nat/pricing"
_VPC = "https://cloud.google.com/vpc/network-pricing"


@dataclass(frozen=True)
class Cost:
    """USD list prices for us-central1, read on 2026-12-25."""

    item: str
    quantity: float
    unit: str
    price: float
    source: str

    @property
    def dollars(self) -> float:
        return self.quantity * self.price


def worst_case(caps: CloudCaps = CAPS) -> list[Cost]:
    """Assume that every VM runs until its provider deadline."""
    core, builder = caps.core_seconds / 3600, caps.builder_seconds / 3600
    workers = caps.workers * caps.worker_seconds / 3600
    hours = core + builder
    disks = caps.disk_gb * (hours + workers) + caps.data_gb * core
    return [
        Cost("Core VM", core, "hour", 0.0385, _COMPUTE),
        Cost("Image builder VM", builder, "hour", 0.0385, _COMPUTE),
        Cost(f"{caps.workers} worker VMs", workers, "hour", 0.0385, _COMPUTE),
        Cost("Balanced disks", disks, "GiB-hour", 0.000136986, _DISKS),
        Cost("Custom image", caps.disk_gb * hours, "GiB-hour", 0.000068493, _DISKS),
        Cost("Cloud NAT gateway", caps.alive * hours, "VM-hour", 0.0014, _NAT),
        Cost("Cloud NAT address", hours, "hour", 0.005, _VPC),
        Cost("Cloud NAT traffic (allowance)", 5, "GiB", 0.045, _NAT),
        Cost("Internet egress (allowance)", 1, "GiB", 0.12, _VPC),
    ]


def abandoned_month(caps: CloudCaps = CAPS) -> list[Cost]:
    """What stays billable if cleanup never runs. Provider deadlines end the VMs."""
    size = caps.disk_gb * 730
    return [
        Cost("Custom image", size, "GiB-hour", 0.000068493, _DISKS),
        Cost("Stopped builder disk", size, "GiB-hour", 0.000136986, _DISKS),
        Cost("Cloud NAT address", 730, "hour", 0.005, _VPC),
    ]


def _mapping(value: object) -> Mapping[str, object]:
    assert isinstance(value, Mapping), "malformed instance"
    return cast(Mapping[str, object], value)


def check_vm(
    row: Mapping[str, object], *, tag: str, seconds: int, identity: bool
) -> None:
    """Inspect what the provider stored, not what was requested."""
    scheduling = _mapping(row.get("scheduling"))
    duration = _mapping(scheduling.get("maxRunDuration"))
    assert str(duration.get("seconds")) == str(seconds), "wrong provider deadline"
    assert scheduling.get("instanceTerminationAction") == "DELETE"
    assert not scheduling.get("automaticRestart")
    assert str(row.get("machineType")).endswith(f"/{CAPS.machine_type}")
    assert _mapping(row.get("tags")).get("items") == [tag], "wrong network tag"
    assert bool(row.get("serviceAccounts")) == identity, "wrong service account"
    assert not row.get("canIpForward")
    interfaces = row.get("networkInterfaces")
    assert isinstance(interfaces, list)
    (interface,) = cast(list[object], interfaces)
    assert_private_interface(interface)


def assert_private_interface(interface: object) -> None:
    entry = _mapping(interface)
    assert not (entry.get("accessConfigs") or entry.get("ipv6AccessConfigs")), (
        "public address"
    )


def check_worker_vm(row: Mapping[str, object], seconds: int) -> None:
    check_vm(row, tag=WORKER_TAG, seconds=seconds, identity=False)


def check_core_vm(row: Mapping[str, object]) -> None:
    check_vm(row, tag=CORE_TAG, seconds=CAPS.core_seconds, identity=True)


# What a worker VM must not reach, apart from its one allowed route.
BLOCKED = (
    "internet",
    "public_dns",
    "metadata",
    "metadata_dns",
    "google_api",
    "core_ssh",
    "core_owner",
    "core_dns",
    "name_lookup",
)


def check_network(seen: Mapping[str, object]) -> None:
    """A probe that cannot reach the gateway proves nothing about the rest."""
    assert seen.get("gateway") == "open", "the worker cannot reach the gateway"
    for name in BLOCKED:
        assert seen.get(name) == "blocked", f"{name} is {seen.get(name)}"
        print(f"PASS {name} blocked")
    assert set(seen) == {"gateway", *BLOCKED}


def check_outage(
    states: Collection[str], *, down: float, contact: float, back: float
) -> None:
    """The same session must outlive the outage and speak again after it."""
    assert down >= 120, f"the core was down for only {down:.0f} seconds"
    assert contact > back, "no contact after the restart"
    assert list(states) == [
        State.QUEUED,
        State.STARTING,
        State.RUNNING,
        State.SHIPPING,
        State.SUCCEEDED,
    ], f"unexpected states: {', '.join(states)}"
    print(f"PASS task SUCCEEDED across a {down:.0f}-second core outage")


def check_provider_deletion(operations: Collection[str]) -> None:
    """Only the provider's own deadline may have removed the machine."""
    kinds = [kind.rsplit(".", 1)[-1] for kind in operations]
    assert "deferredDelete" in kinds, "no provider deletion was recorded"
    assert "delete" not in kinds, "the machine was deleted by a caller"
    print("PASS provider deleted the worker with no core running")


def console_tail(name: str, text: str) -> str:
    return "\n".join([f"\nConsole of {name}:", *text.splitlines()[-40:]])


type Inventory = Mapping[str, Collection[str]]


def check_inventory(before: Inventory, after: Inventory) -> None:
    left = {
        f"{kind} {name}"
        for kind, names in after.items()
        for name in set(names) - set(before.get(kind, ()))
    }
    assert not left, f"left behind: {', '.join(sorted(left))}"
    print("PASS no resources left behind")
