"""Shared compute lifecycle, GCE request policy and private worker bootstrap."""

import hashlib
import json
import subprocess
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import Protocol, cast

import pytest
from fastapi import FastAPI, Request
from pydantic import SecretStr, ValidationError

from outpost.adapters.compute.docker import Docker
from outpost.adapters.compute.gce import AmbiguousCreate, Gce, GcePolicy
from outpost.features.tasks import SessionDenied, TaskEngine
from outpost.kernel.compute import (
    INSTALLATION_LABEL,
    MAX_DEADLINE_SECONDS,
    SESSION_LABEL,
    WORKER_RUNTIME,
    WORKER_TAG,
    ComputeAdapter,
    ComputeError,
    Machine,
    WorkerBootstrap,
    labels_for,
    machine_name,
)
from outpost.kernel.tasks import TaskRequest
from outpost.worker import main

INSTALLATION = "install-1"
OTHER_INSTALLATION = "other-install"
SESSION = "a" * 32
OTHER_SESSION = "b" * 32
COMMIT = "c" * 40
TOKEN = "d" * 64
PIN = "e" * 64
HOST = "unix:///fake"
PORT = 443
CORE_KEY = "ssh-ed25519 " + "AAAAC3NzaC1lZDI1NTE5AAAAI" + "A" * 43


def policy_data() -> dict[str, object]:
    return {
        "installation_id": INSTALLATION,
        "project": "outpost-test-123",
        "zone": "us-central1-a",
        "image": "projects/outpost-test-123/global/images/outpost-worker",
        "network": "projects/outpost-test-123/global/networks/private",
        "subnet": "projects/outpost-test-123/regions/us-central1/subnetworks/private",
        "deadline_seconds": 28800,
        "core_address": "10.42.0.2",
        "core_ssh_key": CORE_KEY,
    }


def make_policy(**changes: object) -> GcePolicy:
    return GcePolicy.model_validate(policy_data() | changes)


def make_job(
    *,
    session_id: str = SESSION,
    port: int = PORT,
    pin: str = PIN,
    address: str = "127.0.0.1",
) -> WorkerBootstrap:
    return WorkerBootstrap(
        address=address,
        port=port,
        pin=pin,
        number=1,
        session_id=session_id,
        token=SecretStr(TOKEN),
        base=COMMIT,
        prompt="Fix answer.txt",
    )


class FakeDockerCloud:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.containers: dict[str, dict[str, object]] = {}
        self.pending: list[tuple[int, str, dict[str, str]]] = []
        self.ambiguous_next = False
        self.disappear_before_inspect = False
        self.ps_calls = 0

    def seed(self, name: str, labels: dict[str, str]) -> None:
        cid = hashlib.sha256(f"{name}:{len(self.containers)}".encode()).hexdigest()
        self.containers[cid] = {"name": name, "labels": dict(labels)}

    def seed_later(self, name: str, labels: dict[str, str], *, after_ps: int) -> None:
        self.pending.append((after_ps, name, labels))

    def names(self) -> set[str]:
        return {cast(str, info["name"]) for info in self.containers.values()}

    def _settle(self) -> None:
        self.ps_calls += 1
        ready = [item for item in self.pending if self.ps_calls >= item[0]]
        self.pending = [item for item in self.pending if self.ps_calls < item[0]]
        for _, delayed_name, delayed_labels in ready:
            self.seed(delayed_name, delayed_labels)

    def _inspect(
        self, args: list[str], rest: list[str]
    ) -> subprocess.CompletedProcess[bytes]:
        assert rest[:2] == ["--format", "{{.Name}}\t{{json .Config.Labels}}"]
        cid = rest[2]
        if self.disappear_before_inspect:
            self.disappear_before_inspect = False
            self.containers.pop(cid, None)
        info = self.containers.get(cid)
        if info is None:
            raise subprocess.CalledProcessError(1, args, stderr=b"missing")
        labels = json.dumps(info["labels"]).encode()
        output = f"/{info['name']}\t".encode() + labels
        return subprocess.CompletedProcess(args, 0, output)

    def run(
        self, args: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        self.calls.append(args)
        assert kwargs["timeout"]
        assert args[0] == "docker"
        assert args[1:3] == ["--host", HOST]
        operation = args[3]
        rest = args[4:]
        if operation == "run":
            name = next(
                arg.removeprefix("--name=") for arg in rest if arg.startswith("--name=")
            )
            labels = {}
            for arg in rest:
                if arg.startswith("--label="):
                    key, value = arg.removeprefix("--label=").split("=", 1)
                    labels[key] = value
            if any(
                cast(str, item["name"]) == name for item in self.containers.values()
            ):
                raise subprocess.CalledProcessError(1, args, stderr=b"name in use")
            cid = hashlib.sha256(f"{name}:{len(self.containers)}".encode()).hexdigest()
            self.containers[cid] = {"name": name, "labels": labels}
            if self.ambiguous_next:
                self.ambiguous_next = False
                raise subprocess.TimeoutExpired(args, 1, output=b"private")
            return subprocess.CompletedProcess(args, 0, cid.encode())
        if operation == "ps":
            self._settle()
            filters = [
                arg.removeprefix("--filter=label=")
                for arg in rest
                if arg.startswith("--filter=label=")
            ]
            ids = [
                cid
                for cid, info in self.containers.items()
                if all(
                    _has_label(cast(dict[str, str], info["labels"]), item)
                    for item in filters
                )
            ]
            return subprocess.CompletedProcess(args, 0, "\n".join(sorted(ids)).encode())
        if operation == "inspect":
            return self._inspect(args, rest)
        if operation == "rm":
            self.containers.pop(rest[-1], None)
            return subprocess.CompletedProcess(args, 0, rest[-1].encode())
        raise AssertionError(f"Unexpected Docker operation: {operation}")


def _has_label(labels: dict[str, str], filter_value: str) -> bool:
    key, value = filter_value.split("=", 1)
    return labels.get(key) == value


class FakeGceCloud:
    def __init__(self) -> None:
        self.instances: dict[tuple[str, str, str], dict[str, object]] = {}
        self.inserts: list[tuple[str, str, str, dict[str, object]]] = []
        self.deletes: list[tuple[str, str, str]] = []
        self.bootstrap_calls: list[tuple[Machine, str, bytes]] = []
        self.pending: list[tuple[int, str, str, str, dict[str, object]]] = []
        self.list_calls = 0
        self.ambiguous_next = False
        self.fail_bootstrap: BaseException | None = None
        self.fail_delete: Exception | None = None
        self.fail_insert: Exception | None = None
        self.leave_after_delete = False
        self.public_reply = False
        self.omit_labels_reply = False

    def seed(
        self,
        project: str,
        zone: str,
        name: str,
        labels: dict[str, object],
        *,
        network_ip: str | None = "10.0.0.5",
        public: bool = False,
        interfaces: bool = True,
    ) -> None:
        row: dict[str, object] = {"name": name, "labels": dict(labels)}
        if interfaces:
            interface: dict[str, object] = {}
            if network_ip is not None:
                interface["networkIP"] = network_ip
            if public:
                interface["accessConfigs"] = [{"natIP": "34.1.2.3"}]
            row["networkInterfaces"] = [interface]
        self.instances[(project, zone, name)] = row

    def seed_later(
        self,
        project: str,
        zone: str,
        name: str,
        labels: dict[str, object],
        *,
        after_lists: int,
    ) -> None:
        self.pending.append((after_lists, project, zone, name, labels))

    def names(self) -> set[str]:
        return {name for _, _, name in self.instances}

    def insert_instance(
        self, project: str, zone: str, name: str, body: Mapping[str, object]
    ) -> dict[str, object]:
        if self.fail_insert is not None:
            error = self.fail_insert
            self.fail_insert = None
            raise error
        stored = dict(body)
        self.inserts.append((project, zone, name, stored))
        if (project, zone, name) in self.instances:
            raise RuntimeError("already exists")
        row: dict[str, object] = {
            "name": name,
            "networkInterfaces": [
                {
                    "networkIP": "10.0.0.5",
                    **(
                        {"accessConfigs": [{"natIP": "34.1.2.3"}]}
                        if self.public_reply
                        else {}
                    ),
                }
            ],
        }
        if not self.omit_labels_reply:
            row["labels"] = stored.get("labels")
        self.instances[(project, zone, name)] = row
        if self.ambiguous_next:
            self.ambiguous_next = False
            raise AmbiguousCreate("lost create reply")
        return row

    def list_instances(self, project: str, zone: str) -> list[dict[str, object]]:
        self.list_calls += 1
        ready = [item for item in self.pending if self.list_calls >= item[0]]
        self.pending = [item for item in self.pending if self.list_calls < item[0]]
        for _, item_project, item_zone, item_name, item_labels in ready:
            self.seed(item_project, item_zone, item_name, item_labels)
        return [
            row
            for (row_project, row_zone, _), row in self.instances.items()
            if (row_project, row_zone) == (project, zone)
        ]

    def delete_instance(self, project: str, zone: str, name: str) -> None:
        self.deletes.append((project, zone, name))
        if self.fail_delete is not None:
            error = self.fail_delete
            self.fail_delete = None
            raise error
        if not self.leave_after_delete:
            self.instances.pop((project, zone, name), None)

    def bootstrap(self, machine: Machine, runtime: str, payload: bytes) -> None:
        self.bootstrap_calls.append((machine, runtime, payload))
        if self.fail_bootstrap is not None:
            failure = self.fail_bootstrap
            self.fail_bootstrap = None
            raise failure


class ContractHarness(Protocol):
    adapter: ComputeAdapter

    def seed(self, name: str, labels: dict[str, str]) -> None: ...
    def raw_names(self) -> set[str]: ...
    def make_ambiguous(self) -> None: ...


class DockerHarness:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.cloud = FakeDockerCloud()
        monkeypatch.setenv("DOCKER_HOST", HOST)
        monkeypatch.setattr(subprocess, "run", self.cloud.run)
        self.adapter: ComputeAdapter = Docker(installation_id=INSTALLATION)

    def seed(self, name: str, labels: dict[str, str]) -> None:
        self.cloud.seed(name, labels)

    def raw_names(self) -> set[str]:
        return self.cloud.names()

    def make_ambiguous(self) -> None:
        self.cloud.ambiguous_next = True


class GceHarness:
    def __init__(self) -> None:
        self.cloud = FakeGceCloud()
        self.policy = make_policy()
        self.adapter: ComputeAdapter = Gce(self.policy, self.cloud)

    def seed(self, name: str, labels: dict[str, str]) -> None:
        self.cloud.seed(
            self.policy.project,
            self.policy.zone,
            name,
            cast(dict[str, object], labels),
        )

    def raw_names(self) -> set[str]:
        return self.cloud.names()

    def make_ambiguous(self) -> None:
        self.cloud.ambiguous_next = True


@pytest.fixture(params=["docker", "gce"])
def harness(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> ContractHarness:
    if request.param == "docker":
        return DockerHarness(monkeypatch)
    return GceHarness()


# COMPUTE-1
def test_contract_create_list_delete(harness: ContractHarness) -> None:
    adapter = harness.adapter
    assert isinstance(adapter, ComputeAdapter)
    machine = adapter.create(SESSION)
    assert machine.installation_id == INSTALLATION
    assert machine.session_id == SESSION
    assert machine.name == machine_name(INSTALLATION, SESSION)
    assert dict(machine.labels) == labels_for(INSTALLATION, SESSION)
    assert adapter.list() == [machine]
    assert adapter.list(SESSION) == [machine]
    assert adapter.list(OTHER_SESSION) == []
    adapter.delete(SESSION)
    assert adapter.list() == []
    assert harness.raw_names() == set()
    adapter.delete(SESSION)
    assert adapter.list() == []


# COMPUTE-1
def test_contract_retry_does_not_duplicate(harness: ContractHarness) -> None:
    adapter = harness.adapter
    first = adapter.create(SESSION)
    second = adapter.create(SESSION)
    assert second == first
    assert adapter.list() == [first]
    assert harness.raw_names() == {first.name}


# COMPUTE-1
def test_contract_ambiguous_create_reconciles(harness: ContractHarness) -> None:
    adapter = harness.adapter
    harness.make_ambiguous()
    machine = adapter.create(SESSION)
    assert adapter.create(SESSION) == machine
    assert adapter.list() == [machine]
    assert harness.raw_names() == {machine.name}


# COMPUTE-1
def test_contract_delete_twice_and_unrelated_labels(
    harness: ContractHarness,
) -> None:
    adapter = harness.adapter
    owned = adapter.create(SESSION)
    harness.seed(
        "foreign-installation",
        {INSTALLATION_LABEL: OTHER_INSTALLATION, SESSION_LABEL: SESSION},
    )
    harness.seed("missing-session", {INSTALLATION_LABEL: INSTALLATION})
    harness.seed("unrelated", {"application": "other"})
    harness.seed(
        "same-installation-other-session",
        {
            INSTALLATION_LABEL: INSTALLATION,
            SESSION_LABEL: OTHER_SESSION,
            "team": "excluded",
        },
    )
    listed = adapter.list()
    assert {machine.name for machine in listed} == {
        owned.name,
        "same-installation-other-session",
    }
    other = next(machine for machine in listed if machine.session_id == OTHER_SESSION)
    assert dict(other.labels) == labels_for(INSTALLATION, OTHER_SESSION)
    adapter.delete(SESSION)
    adapter.delete(SESSION)
    assert [machine.session_id for machine in adapter.list()] == [OTHER_SESSION]
    assert harness.raw_names() >= {
        "foreign-installation",
        "missing-session",
        "unrelated",
        "same-installation-other-session",
    }
    adapter.delete(OTHER_SESSION)
    assert adapter.list() == []
    assert harness.raw_names() == {
        "foreign-installation",
        "missing-session",
        "unrelated",
    }


# COMPUTE-1
def test_contract_create_rejects_noncanonical_existing(
    harness: ContractHarness,
) -> None:
    harness.seed("wrong-name", labels_for(INSTALLATION, SESSION))
    with pytest.raises(ComputeError):
        harness.adapter.create(SESSION)
    assert harness.raw_names() == {"wrong-name"}


# COMPUTE-1
@pytest.mark.parametrize(
    "session_id", ["", "*", "A" * 32, "a" * 31, "../session", "a" * 33]
)
def test_contract_invalid_session_refused(
    harness: ContractHarness, session_id: str
) -> None:
    adapter = harness.adapter
    with pytest.raises(ComputeError):
        adapter.create(session_id)
    with pytest.raises(ComputeError):
        adapter.list(session_id)
    with pytest.raises(ComputeError):
        adapter.delete(session_id)
    assert adapter.list() == []
    assert harness.raw_names() == set()


# COMPUTE-2
def test_docker_contract_uses_isolated_canonical_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = DockerHarness(monkeypatch)
    adapter = service.adapter
    machine = adapter.create(SESSION)
    run = next(args for args in service.cloud.calls if "run" in args)
    assert f"--name={machine.name}" in run
    labels = [arg for arg in run if arg.startswith("--label=")]
    assert set(labels) == {
        f"--label={INSTALLATION_LABEL}={INSTALLATION}",
        f"--label={SESSION_LABEL}={SESSION}",
    }
    assert {
        "--network=none",
        "--read-only",
        "--pull=never",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=65534:65534",
        "--log-driver=none",
        "--rm",
    } <= set(run)
    assert any(arg.startswith("alpine@sha256:") for arg in run)
    adapter.delete(SESSION)
    delete_list = [
        args
        for args in service.cloud.calls
        if "ps" in args and f"--filter=label={SESSION_LABEL}={SESSION}" in args
    ]
    assert delete_list
    assert f"--filter=label={INSTALLATION_LABEL}={INSTALLATION}" in delete_list[-1]


# COMPUTE-1 COMPUTE-2
def test_docker_delete_waits_for_ambiguous_create_to_materialize(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = DockerHarness(monkeypatch)
    name = machine_name(INSTALLATION, SESSION)
    service.cloud.seed_later(name, labels_for(INSTALLATION, SESSION), after_ps=3)
    service.adapter.delete(SESSION)
    assert service.adapter.list() == []
    assert service.raw_names() == set()


# COMPUTE-1 COMPUTE-2
def test_docker_list_skips_container_removed_before_inspect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = DockerHarness(monkeypatch)
    machine = service.adapter.create(SESSION)
    service.cloud.disappear_before_inspect = True
    assert service.adapter.list() == []
    assert service.raw_names() == set()
    assert service.adapter.create(SESSION).name == machine.name


# COMPUTE-2
@pytest.mark.parametrize(
    ("installation_id", "deadline_seconds"),
    [
        ("Bad_Upper", 1800),
        (INSTALLATION, 0),
        (INSTALLATION, MAX_DEADLINE_SECONDS + 1),
    ],
)
def test_docker_refuses_invalid_policy_before_connecting(
    monkeypatch: pytest.MonkeyPatch, installation_id: str, deadline_seconds: int
) -> None:
    calls: list[object] = []

    def run(*args: object, **kwargs: object) -> object:
        calls.append((args, kwargs))
        raise AssertionError("Docker must not be contacted")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(ComputeError):
        Docker(installation_id=installation_id, deadline_seconds=deadline_seconds)
    assert calls == []


# COMPUTE-3
@pytest.mark.parametrize(
    "field",
    [
        "installation_id",
        "project",
        "zone",
        "image",
        "network",
        "subnet",
        "deadline_seconds",
        "core_address",
        "core_ssh_key",
    ],
)
def test_gce_refuses_incomplete_policy(field: str) -> None:
    data = policy_data()
    del data[field]
    with pytest.raises(ValidationError):
        GcePolicy.model_validate(data)


# COMPUTE-3
@pytest.mark.parametrize(
    "changes",
    [
        {"installation_id": ""},
        {"installation_id": "Bad_Upper"},
        {"project": "BAD"},
        {"project": "short"},
        {"zone": "bad zone"},
        {"image": ""},
        {"network": "network with space"},
        {"subnet": ""},
        {"deadline_seconds": 0},
        {"deadline_seconds": MAX_DEADLINE_SECONDS + 1},
        {"deadline_seconds": "28800"},
        {"service_account": "default"},
        {"image": "projects/outpost-test-123/global/images/outpost-worker?x=1"},
        {"network": "projects/other-project-123/global/networks/private"},
        {"network": "projects/outpost-test-123/global/networks/../evil"},
        {"subnet": "projects/outpost-test-123/regions/us-central1/subnetworks/p#x"},
        {"machine_type": "e2-medium#x"},
        {"machine_type": "e2-medium"},
        {"machine_type": "c4a-standard-1"},
        {"deadline_seconds": 29},
        {"core_address": "8.8.8.8"},
        {"core_address": "127.0.0.1"},
        {"core_ssh_key": "ssh-rsa AAAA"},
        {"core_ssh_key": CORE_KEY + "\nssh-ed25519 other"},
    ],
)
def test_gce_refuses_invalid_policy(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        GcePolicy.model_validate(policy_data() | changes)


# COMPUTE-3
def test_gce_refuses_incomplete_policy_before_transport() -> None:
    cloud = FakeGceCloud()
    with pytest.raises(ValidationError):
        Gce(cast(GcePolicy, {"installation_id": INSTALLATION}), cloud)
    assert cloud.inserts == []
    assert cloud.deletes == []
    assert cloud.bootstrap_calls == []


# COMPUTE-3
def test_gce_instance_request_has_deadline_private_network_and_no_identity() -> None:
    cloud = FakeGceCloud()
    policy = make_policy()
    adapter = Gce(policy, cloud)
    machine = adapter.create(SESSION)
    assert machine.private_address == "10.0.0.5"
    assert cloud.inserts and len(cloud.inserts) == 1
    project, zone, name, body = cloud.inserts[0]
    assert (project, zone) == (policy.project, policy.zone)
    assert name == machine.name == machine_name(INSTALLATION, SESSION)
    assert body["name"] == name
    assert body["labels"] == labels_for(INSTALLATION, SESSION)
    assert set(cast(dict[str, str], body["labels"])) == {
        INSTALLATION_LABEL,
        SESSION_LABEL,
    }
    scheduling = cast(dict[str, object], body["scheduling"])
    # The v1 API takes a Duration object. It refuses the "28800s" text form.
    assert scheduling["maxRunDuration"] == {"seconds": "28800"}
    assert scheduling["instanceTerminationAction"] == "DELETE"
    assert scheduling["automaticRestart"] is False
    assert scheduling["onHostMaintenance"] == "TERMINATE"
    interfaces = cast(list[dict[str, object]], body["networkInterfaces"])
    assert len(interfaces) == 1
    interface = interfaces[0]
    assert interface["network"] == policy.network
    assert interface["subnetwork"] == policy.subnet
    assert "accessConfigs" not in interface
    assert "ipv6AccessConfigs" not in interface
    assert "natIP" not in json.dumps(body)
    assert "serviceAccounts" not in body  # Naming it needs one more permission.
    assert "serviceAccount" not in body
    assert body["canIpForward"] is False
    disks = cast(list[dict[str, object]], body["disks"])
    assert disks[0]["boot"] is True
    assert disks[0]["autoDelete"] is True
    params = cast(dict[str, object], disks[0]["initializeParams"])
    assert params["sourceImage"] == policy.image
    assert params["labels"] == body["labels"]
    # The deny rules select this tag. Without it they do not cover the worker.
    assert body["tags"] == {"items": [WORKER_TAG]}
    # The pinned OpenCode is an arm64 build.
    assert str(body["machineType"]).endswith("/machineTypes/t2a-standard-1")
    metadata = cast(dict[str, list[dict[str, str]]], body["metadata"])
    assert {item["key"]: item["value"] for item in metadata["items"]} == {
        "block-project-ssh-keys": "TRUE",
        "enable-guest-attributes": "TRUE",
        "outpost-core-address": policy.core_address,
        "outpost-role": "worker",
        "outpost-ssh-key": policy.core_ssh_key,
    }
    assert "startup-script" not in json.dumps(body)


# COMPUTE-3
def test_gce_rejects_public_address_in_listing() -> None:
    cloud = FakeGceCloud()
    policy = make_policy()
    cloud.seed(
        policy.project,
        policy.zone,
        "public-instance",
        {
            INSTALLATION_LABEL: INSTALLATION,
            SESSION_LABEL: SESSION,
        },
        public=True,
    )
    with pytest.raises(ComputeError):
        Gce(policy, cloud).list()
    assert cloud.inserts == []


# COMPUTE-3
def test_gce_rejects_public_address_in_create_reply() -> None:
    cloud = FakeGceCloud()
    cloud.public_reply = True
    policy = make_policy()
    adapter = Gce(policy, cloud)
    with pytest.raises(ComputeError):
        adapter.create(SESSION)
    name = machine_name(INSTALLATION, SESSION)
    assert cloud.deletes == [(policy.project, policy.zone, name)]
    assert adapter.list() == []
    assert cloud.inserts and len(cloud.inserts) == 1


# COMPUTE-3
def test_gce_ambiguous_create_rejects_public_instance() -> None:
    cloud = FakeGceCloud()
    cloud.ambiguous_next = True
    cloud.public_reply = True
    policy = make_policy()
    adapter = Gce(policy, cloud)
    with pytest.raises(ComputeError, match="public address"):
        adapter.create(SESSION)
    name = machine_name(INSTALLATION, SESSION)
    assert cloud.deletes == [(policy.project, policy.zone, name)]
    assert cloud.names() == set()


# COMPUTE-3
def test_gce_create_transport_error_is_not_ambiguous() -> None:
    cloud = FakeGceCloud()
    cloud.fail_insert = RuntimeError("quota " + TOKEN)
    adapter = Gce(make_policy(), cloud)
    with pytest.raises(ComputeError) as error:
        adapter.create(SESSION)
    assert "instance creation failed" in str(error.value)
    assert "quota" not in str(error.value)
    assert TOKEN not in str(error.value)
    assert cloud.list_calls == 1
    assert cloud.inserts == []


# COMPUTE-3
def test_gce_create_cleanup_failure_is_reported() -> None:
    cloud = FakeGceCloud()
    cloud.omit_labels_reply = True
    cloud.fail_delete = RuntimeError("private " + TOKEN)
    adapter = Gce(make_policy(), cloud)
    with pytest.raises(ComputeError) as error:
        adapter.create(SESSION)
    assert "cleanup failed" in str(error.value)
    assert "RuntimeError" in str(error.value)
    assert TOKEN not in str(error.value)
    assert len(cloud.deletes) == 1


# COMPUTE-3
@pytest.mark.parametrize(
    ("network_ip", "interfaces"),
    [(None, True), ("10.0.0.5", False)],
)
def test_gce_rejects_missing_network_interface(
    network_ip: str | None, interfaces: bool
) -> None:
    cloud = FakeGceCloud()
    policy = make_policy()
    cloud.seed(
        policy.project,
        policy.zone,
        "missing-network",
        {INSTALLATION_LABEL: INSTALLATION, SESSION_LABEL: SESSION},
        network_ip=network_ip,
        interfaces=interfaces,
    )
    with pytest.raises(ComputeError):
        Gce(policy, cloud).list()


# COMPUTE-3
def test_gce_rejects_create_reply_without_contract_labels() -> None:
    cloud = FakeGceCloud()
    cloud.omit_labels_reply = True
    policy = make_policy()
    adapter = Gce(policy, cloud)
    with pytest.raises(ComputeError):
        adapter.create(SESSION)
    name = machine_name(INSTALLATION, SESSION)
    assert cloud.deletes == [(policy.project, policy.zone, name)]
    assert adapter.list() == []
    assert len(cloud.inserts) == 1


# COMPUTE-3
def test_gce_delete_waits_for_ambiguous_create_to_materialize() -> None:
    cloud = FakeGceCloud()
    policy = make_policy()
    adapter = Gce(policy, cloud)
    name = machine_name(INSTALLATION, SESSION)
    cloud.seed_later(
        policy.project,
        policy.zone,
        name,
        {INSTALLATION_LABEL: INSTALLATION, SESSION_LABEL: SESSION},
        after_lists=3,
    )
    adapter.delete(SESSION)
    assert cloud.deletes == [(policy.project, policy.zone, name)]
    assert adapter.list() == []


# COMPUTE-3
def test_gce_delete_removes_owned_instance_with_public_address() -> None:
    cloud = FakeGceCloud()
    policy = make_policy()
    adapter = Gce(policy, cloud)
    name = machine_name(INSTALLATION, SESSION)
    cloud.seed(
        policy.project,
        policy.zone,
        name,
        {INSTALLATION_LABEL: INSTALLATION, SESSION_LABEL: SESSION},
        public=True,
    )
    with pytest.raises(ComputeError):
        adapter.list()
    adapter.delete(SESSION)
    assert cloud.deletes == [(policy.project, policy.zone, name)]
    assert adapter.list() == []


# COMPUTE-3
def test_gce_delete_rejects_unconfirmed_removal() -> None:
    cloud = FakeGceCloud()
    policy = make_policy()
    adapter = Gce(policy, cloud)
    adapter.create(SESSION)
    cloud.leave_after_delete = True
    with pytest.raises(ComputeError, match="could not be confirmed"):
        adapter.delete(SESSION)
    assert adapter.list(SESSION)


# COMPUTE-3
def test_gce_public_instance_does_not_block_other_session() -> None:
    cloud = FakeGceCloud()
    policy = make_policy()
    adapter = Gce(policy, cloud)
    cloud.seed(
        policy.project,
        policy.zone,
        machine_name(INSTALLATION, SESSION),
        {INSTALLATION_LABEL: INSTALLATION, SESSION_LABEL: SESSION},
        public=True,
    )
    other = adapter.create(OTHER_SESSION)
    assert other.session_id == OTHER_SESSION
    adapter.delete(OTHER_SESSION)
    assert adapter.list(OTHER_SESSION) == []
    adapter.delete(SESSION)
    assert adapter.list() == []


# COMPUTE-4
def test_bootstrap_payload_is_private_and_pinned(
    caplog: pytest.LogCaptureFixture,
) -> None:
    job = make_job()
    encoded = job.encode()
    parsed = main.Job.model_validate_json(encoded)
    assert issubclass(main.Job, WorkerBootstrap)
    assert isinstance(parsed, WorkerBootstrap)
    assert parsed.token.get_secret_value() == TOKEN
    assert parsed.address == "127.0.0.1"
    assert parsed.pin == PIN
    assert TOKEN not in repr(job)
    assert TOKEN not in str(job)
    assert "Fix answer.txt" not in repr(job)
    assert TOKEN not in caplog.text
    with pytest.raises(ValidationError):
        make_job(address="8.8.8.8")
    with pytest.raises(ValidationError):
        make_job(pin="0" * 63)
    with pytest.raises(ValidationError) as error:
        make_job(session_id="*")
    assert TOKEN not in str(error.value)


# COMPUTE-4
def test_gce_bootstrap_delivers_token_privately(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cloud = FakeGceCloud()
    policy = make_policy()
    adapter = Gce(policy, cloud)
    machine = adapter.create(SESSION)
    job = make_job()
    revoked: list[tuple[int, str]] = []
    caplog.set_level("DEBUG")
    adapter.bootstrap(
        machine, job, lambda number, session: revoked.append((number, session))
    )
    assert revoked == []
    assert adapter.list(SESSION) == [machine]
    assert len(cloud.bootstrap_calls) == 1
    sent_machine, runtime, payload = cloud.bootstrap_calls[0]
    assert sent_machine == machine
    assert runtime == WORKER_RUNTIME
    assert payload == job.encode()
    created = json.dumps(
        [
            {"project": project, "zone": zone, "name": name, "body": body}
            for project, zone, name, body in cloud.inserts
        ]
    )
    assert TOKEN not in created
    assert TOKEN not in repr(machine)
    assert TOKEN not in caplog.text


@contextmanager
def worker_core(
    app: FastAPI, cert: Path, key: Path, port_holder: list[int]
) -> Generator[None]:
    from test_listeners import LOCAL

    from outpost.listeners import serve

    class Silence:
        def run(self, stop: Event) -> None:
            stop.wait(10)

    stop = Event()
    from concurrent.futures import Future, ThreadPoolExecutor

    started = Future[tuple[int, int]]()
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(
            serve, FastAPI(), app, Silence(), LOCAL, cert, key, stop, 0, 0, started
        )
        try:
            _, port_holder[0] = started.result(timeout=10)
            yield
        finally:
            stop.set()
            task.result(timeout=10)


# COMPUTE-4
def test_bootstrapped_worker_contacts_only_pinned_core(tmp_path: Path) -> None:
    from test_listeners import LOCAL, identity

    good_requests: list[tuple[str, str]] = []
    bad_requests: list[tuple[str, str]] = []

    def app_for(log: list[tuple[str, str]]) -> FastAPI:
        app = FastAPI()

        @app.post("/tasks/1/{session}/ready")
        def ready(session: str, request: Request) -> dict[str, str]:
            log.append((session, request.headers.get("authorization", "")))
            return {"state": "RUNNING"}

        return app

    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    good_cert, good_key, good_pin = identity(first)
    bad_cert, bad_key, _ = identity(second)
    good_port: list[int] = [0]
    bad_port: list[int] = [0]
    with (
        worker_core(app_for(good_requests), good_cert, good_key, good_port),
        worker_core(app_for(bad_requests), bad_cert, bad_key, bad_port),
    ):
        wrong_server = main.Job.model_validate_json(
            make_job(address=LOCAL, port=bad_port[0], pin=good_pin).encode()
        )
        with pytest.raises(OSError):
            wrong_server.request("ready", b"")
        assert bad_requests == [] and good_requests == []
        wrong_pin = main.Job.model_validate_json(
            make_job(address=LOCAL, port=good_port[0], pin="f" * 64).encode()
        )
        with pytest.raises(OSError):
            wrong_pin.request("ready", b"")
        assert good_requests == []
        right = main.Job.model_validate_json(
            make_job(address=LOCAL, port=good_port[0], pin=good_pin).encode()
        )
        assert right.request("ready", b"") == b'{"state":"RUNNING"}'
        assert good_requests == [(SESSION, f"Bearer {TOKEN}")]
        assert bad_requests == []


def active_task(tmp_path: Path) -> tuple[TaskEngine, int, str, SecretStr]:
    engine = TaskEngine(tmp_path / "queue", capacity=1, admit=lambda _: COMMIT)
    engine.set_daily_budget(100)
    engine.submit(
        TaskRequest(
            repository="team/repo",
            prompt="Fix answer.txt",
            time_limit_seconds=300,
            budget_cents=10,
        )
    )
    task = engine.claim(managed=True)
    assert task is not None and task.session_id is not None
    return (
        engine,
        task.number,
        task.session_id,
        engine.issue_token(task.number, task.session_id),
    )


# COMPUTE-4
def test_failed_bootstrap_revokes_access_and_removes_instance(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    engine, number, session, token = active_task(tmp_path)
    cloud = FakeGceCloud()
    policy = make_policy()
    adapter = Gce(policy, cloud)
    machine = adapter.create(session)
    cloud.fail_bootstrap = RuntimeError("private failure " + TOKEN)
    job = WorkerBootstrap(
        address="127.0.0.1",
        port=PORT,
        pin=PIN,
        number=number,
        session_id=session,
        token=token,
        base=COMMIT,
        prompt="Fix answer.txt",
    )
    caplog.set_level("DEBUG")
    with pytest.raises(ComputeError) as error:
        adapter.bootstrap(machine, job, engine.revoke_token)
    assert TOKEN not in str(error.value)
    assert TOKEN not in caplog.text
    assert adapter.list() == []
    assert cloud.deletes == [(policy.project, policy.zone, machine.name)]
    with pytest.raises(SessionDenied):
        engine.check_worker(number, session, token.get_secret_value())


# COMPUTE-4
def test_bootstrap_cleanup_attempts_both_and_hides_secret() -> None:
    cloud = FakeGceCloud()
    policy = make_policy()
    adapter = Gce(policy, cloud)
    machine = adapter.create(SESSION)
    cloud.fail_bootstrap = RuntimeError("private " + TOKEN)
    calls: list[tuple[int, str]] = []

    def revoke(number: int, session: str) -> None:
        calls.append((number, session))
        raise RuntimeError("revoke failed " + TOKEN)

    with pytest.raises(ComputeError) as error:
        adapter.bootstrap(machine, make_job(), revoke)
    assert calls == [(1, SESSION)]
    assert machine.name not in cloud.names()
    assert "revocation failed" in str(error.value)
    assert TOKEN not in str(error.value)
    assert cloud.bootstrap_calls and len(cloud.bootstrap_calls) == 1


# COMPUTE-4
def test_bootstrap_rejects_mismatched_session_and_public_address() -> None:
    cloud = FakeGceCloud()
    policy = make_policy()
    adapter = Gce(policy, cloud)
    machine = adapter.create(OTHER_SESSION)
    revoked: list[tuple[int, str]] = []
    with pytest.raises(ComputeError):
        adapter.bootstrap(
            machine, make_job(session_id=SESSION), lambda n, s: revoked.append((n, s))
        )
    assert revoked == []
    assert cloud.bootstrap_calls == []
    assert machine.name in cloud.names()
    with pytest.raises(ValidationError):
        make_job(address="8.8.8.8")


# COMPUTE-4
def test_bootstrap_forged_name_has_no_side_effects() -> None:
    cloud = FakeGceCloud()
    adapter = Gce(make_policy(), cloud)
    machine = adapter.create(SESSION)
    forged = replace(machine, name="other-instance")
    revoked: list[tuple[int, str]] = []
    with pytest.raises(ComputeError):
        adapter.bootstrap(
            forged,
            make_job(),
            lambda number, session: revoked.append((number, session)),
        )
    assert revoked == []
    assert cloud.bootstrap_calls == []
    assert machine.name in cloud.names()


# COMPUTE-4
def test_bootstrap_cleanup_continues_after_cancellation() -> None:
    cloud = FakeGceCloud()
    adapter = Gce(make_policy(), cloud)
    machine = adapter.create(SESSION)
    cloud.fail_bootstrap = RuntimeError("bootstrap failed")

    def revoke(number: int, session: str) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        adapter.bootstrap(machine, make_job(), revoke)
    assert cloud.deletes == [(make_policy().project, make_policy().zone, machine.name)]
    assert adapter.list() == []


# COMPUTE-4
def test_bootstrap_cancellation_keeps_cleanup_failure_note() -> None:
    cloud = FakeGceCloud()
    policy = make_policy()
    adapter = Gce(policy, cloud)
    machine = adapter.create(SESSION)
    cloud.fail_bootstrap = KeyboardInterrupt()

    def revoke(number: int, session: str) -> None:
        raise RuntimeError("private " + TOKEN)

    with pytest.raises(KeyboardInterrupt) as error:
        adapter.bootstrap(machine, make_job(), revoke)
    notes = getattr(error.value, "__notes__", [])
    assert any("revocation failed (RuntimeError)" in note for note in notes)
    assert all(TOKEN not in note for note in notes)
    assert cloud.deletes == [(policy.project, policy.zone, machine.name)]
    assert adapter.list() == []


# COMPUTE-4
def test_bootstrap_cancellation_cleans_up_and_reraises() -> None:
    cloud = FakeGceCloud()
    adapter = Gce(make_policy(), cloud)
    machine = adapter.create(SESSION)
    cloud.fail_bootstrap = KeyboardInterrupt()
    revoked: list[tuple[int, str]] = []
    with pytest.raises(KeyboardInterrupt):
        adapter.bootstrap(
            machine,
            make_job(),
            lambda number, session: revoked.append((number, session)),
        )
    assert revoked == [(1, SESSION)]
    assert cloud.deletes == [(make_policy().project, make_policy().zone, machine.name)]
    assert adapter.list() == []
