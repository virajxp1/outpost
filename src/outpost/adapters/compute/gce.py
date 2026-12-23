"""Compute Engine machines: one private temporary VM per session.

The cloud transport is injected. Offline tests use a fake; this module does
not make live GCP calls or hold credentials.
"""

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Protocol, cast

from pydantic import BaseModel, ConfigDict, field_validator

from outpost.kernel.compute import (
    WORKER_RUNTIME,
    ComputeError,
    Machine,
    WorkerBootstrap,
    is_private_address,
    labels_for,
    machine_name,
    parse_machine_labels,
    require_deadline_seconds,
    require_installation_id,
    require_session_id,
)

_PROJECT = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]")
_ZONE = re.compile(r"[a-z]+-[a-z]+[0-9]+-[a-z]")
_INSTANCE = re.compile(r"[a-z](?:[-a-z0-9]{0,61}[a-z0-9])?")


class GceError(ComputeError):
    """Compute Engine could not create, list, delete or bootstrap the VM."""


def _identifier(value: str, field: str, *, limit: int = 1024) -> str:
    if (
        not value
        or len(value) > limit
        or value.strip() != value
        or any(char.isspace() or ord(char) < 32 for char in value)
    ):
        raise ValueError(f"invalid {field}")
    return value


class GcePolicy(BaseModel):
    """Explicit private-network policy. Every secret remains outside it."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    installation_id: str
    project: str
    zone: str
    image: str
    network: str
    subnet: str
    deadline_seconds: int
    machine_type: str = "e2-medium"

    @field_validator("installation_id")
    @classmethod
    def installation(cls, value: str) -> str:
        try:
            return require_installation_id(value)
        except ComputeError:
            raise ValueError("invalid installation ID") from None

    @field_validator("project")
    @classmethod
    def project_id(cls, value: str) -> str:
        if _PROJECT.fullmatch(value) is None:
            raise ValueError("invalid dedicated project ID")
        return value

    @field_validator("zone")
    @classmethod
    def zone_name(cls, value: str) -> str:
        if _ZONE.fullmatch(value) is None:
            raise ValueError("invalid zone")
        return value

    @field_validator("image", "network", "subnet", "machine_type")
    @classmethod
    def resource(cls, value: str) -> str:
        return _identifier(value, "resource")

    @field_validator("deadline_seconds")
    @classmethod
    def deadline(cls, value: int) -> int:
        try:
            return require_deadline_seconds(value)
        except ComputeError:
            raise ValueError("invalid deletion deadline") from None


class GceTransport(Protocol):
    """Minimal Compute Engine boundary used by the adapter and fake cloud."""

    def insert_instance(
        self, project: str, zone: str, name: str, body: Mapping[str, object]
    ) -> object:
        """Create the instance, returning its resource.

        A lost reply may still create it.
        """
        ...

    def list_instances(self, project: str, zone: str) -> object:
        """List visible instances in the zone, including their labels."""
        ...

    def delete_instance(self, project: str, zone: str, name: str) -> None:
        """Delete the named instance. Absence is not an error."""
        ...

    def bootstrap(self, machine: Machine, runtime: str, payload: bytes) -> None:
        """Install and start the pinned runtime on the private VM's stdin.

        Never put the payload in logs, labels or commands.
        """
        ...


def _private_address(row: Mapping[str, object]) -> str | None:
    interfaces = row.get("networkInterfaces")
    if interfaces is None:
        return None
    if not isinstance(interfaces, list):
        raise GceError("malformed network interfaces")
    items = cast(list[object], interfaces)
    if len(items) != 1:
        raise GceError("unexpected network interfaces")
    raw_interface = items[0]
    if not isinstance(raw_interface, Mapping):
        raise GceError("malformed network interfaces")
    interface = cast(Mapping[str, object], raw_interface)
    if interface.get("accessConfigs") or interface.get("ipv6AccessConfigs"):
        raise GceError("instance exposes a public address")
    raw_ip = interface.get("networkIP")
    if raw_ip is None:
        return None
    if not isinstance(raw_ip, str):
        raise GceError("malformed network address")
    if not is_private_address(raw_ip, allow_loopback=False):
        raise GceError("instance address is not private")
    return raw_ip


def _machine_from_row(
    row: Mapping[str, object], policy: GcePolicy, *, check_address: bool = True
) -> Machine | None:
    raw_labels = row.get("labels")
    if not isinstance(raw_labels, Mapping):
        return None
    owned = parse_machine_labels(
        cast(Mapping[str, object], raw_labels), policy.installation_id
    )
    if owned is None:
        return None
    session_id, labels = owned
    name = row.get("name")
    if not isinstance(name, str) or _INSTANCE.fullmatch(name) is None or len(name) > 63:
        raise GceError("malformed instance name")
    return Machine(
        name=name,
        id=name,
        installation_id=policy.installation_id,
        session_id=session_id,
        labels=labels,
        private_address=_private_address(row) if check_address else None,
    )


class Gce:
    """Create, list, delete and bootstrap one private VM per session."""

    def __init__(self, policy: GcePolicy, transport: GceTransport) -> None:
        self._policy = GcePolicy.model_validate(policy)
        self._transport = transport

    def _session_id(self, value: str) -> str:
        try:
            return require_session_id(value)
        except ComputeError:
            raise GceError("invalid session ID") from None

    def _owned(
        self, session_id: str | None = None, *, check_addresses: bool = True
    ) -> list[Machine]:
        try:
            listed: object = self._transport.list_instances(
                self._policy.project, self._policy.zone
            )
        except ComputeError:
            raise
        except Exception:
            raise GceError("instance listing failed") from None
        if not isinstance(listed, Sequence) or isinstance(listed, str):
            raise GceError("malformed instance list")
        machines: list[Machine] = []
        for raw in cast(Sequence[object], listed):
            if not isinstance(raw, Mapping):
                raise GceError("malformed instance list")
            row = cast(Mapping[str, object], raw)
            machine = _machine_from_row(row, self._policy, check_address=False)
            if machine is None:
                continue
            if session_id is not None and machine.session_id != session_id:
                continue
            if check_addresses:
                machine = replace(machine, private_address=_private_address(row))
            machines.append(machine)
        return sorted(machines, key=lambda item: (item.name, item.session_id))

    def _body(self, session_id: str, name: str) -> dict[str, object]:
        policy = self._policy
        return {
            "name": name,
            "machineType": (
                f"projects/{policy.project}/zones/{policy.zone}/"
                f"machineTypes/{policy.machine_type}"
            ),
            "labels": labels_for(policy.installation_id, session_id),
            "disks": [
                {
                    "boot": True,
                    "autoDelete": True,
                    "initializeParams": {"sourceImage": policy.image},
                }
            ],
            "networkInterfaces": [
                {"network": policy.network, "subnetwork": policy.subnet}
            ],
            "serviceAccounts": [],
            "canIpForward": False,
            "shieldedInstanceConfig": {
                "enableSecureBoot": True,
                "enableVtpm": True,
                "enableIntegrityMonitoring": True,
            },
            "scheduling": {
                "automaticRestart": False,
                "onHostMaintenance": "TERMINATE",
                "instanceTerminationAction": "DELETE",
                "maxRunDuration": f"{policy.deadline_seconds}s",
            },
        }

    def _recover_create(self, session: str) -> Machine:
        try:
            found = self._owned(session)
        except GceError:
            found = []
        if len(found) > 1:
            raise GceError("duplicate compute resources")
        if found:
            return found[0]
        raise GceError("instance creation failed")

    def _discard(self, name: str) -> None:
        try:
            self._transport.delete_instance(
                self._policy.project, self._policy.zone, name
            )
        except Exception:
            pass

    def _reply_machine(
        self,
        reply: Mapping[str, object],
        session: str,
        name: str,
        expected: dict[str, str],
    ) -> Machine:
        policy = self._policy
        if reply.get("name") != name:
            raise GceError("unexpected instance name")
        raw_labels = reply.get("labels")
        if not isinstance(raw_labels, Mapping):
            raise GceError("malformed instance reply")
        owned = parse_machine_labels(
            cast(Mapping[str, object], raw_labels),
            policy.installation_id,
        )
        if owned is None or owned[0] != session or owned[1] != expected:
            raise GceError("unexpected instance labels")
        private_address = _private_address(reply)
        return Machine(
            name=name,
            id=name,
            installation_id=policy.installation_id,
            session_id=session,
            labels=expected,
            private_address=private_address,
        )

    def create(self, session_id: str) -> Machine:
        session = self._session_id(session_id)
        existing = self._owned(session)
        if len(existing) > 1:
            raise GceError("duplicate compute resources")
        if existing:
            return existing[0]
        policy = self._policy
        name = machine_name(policy.installation_id, session)
        expected = labels_for(policy.installation_id, session)
        body = self._body(session, name)
        try:
            reply: object = self._transport.insert_instance(
                policy.project, policy.zone, name, body
            )
        except Exception:
            return self._recover_create(session)
        try:
            if not isinstance(reply, Mapping):
                raise GceError("malformed instance reply")
            return self._reply_machine(
                cast(Mapping[str, object], reply), session, name, expected
            )
        except GceError:
            self._discard(name)
            raise

    def list(self, session_id: str | None = None) -> list[Machine]:
        session = self._session_id(session_id) if session_id is not None else None
        return self._owned(session)

    def delete(self, session_id: str) -> None:
        session = self._session_id(session_id)
        policy = self._policy
        for machine in self._owned(session, check_addresses=False):
            try:
                self._transport.delete_instance(
                    policy.project, policy.zone, machine.name
                )
            except Exception:
                remaining = self._owned(session, check_addresses=False)
                if any(item.name == machine.name for item in remaining):
                    raise GceError("instance deletion failed") from None
        if self._owned(session, check_addresses=False):
            raise GceError("instance removal could not be confirmed")

    def _failed_bootstrap(
        self,
        job: WorkerBootstrap,
        revoke: Callable[[int, str], None],
    ) -> GceError | None:
        failures: list[str] = []
        try:
            revoke(job.number, job.session_id)
        except BaseException as error:
            failures.append(f"revocation failed ({type(error).__name__})")
        try:
            self.delete(job.session_id)
        except BaseException as error:
            failures.append(f"instance removal failed ({type(error).__name__})")
        if failures:
            return GceError("bootstrap cleanup incomplete: " + "; ".join(failures))
        return None

    def bootstrap(
        self,
        machine: Machine,
        job: WorkerBootstrap,
        revoke: Callable[[int, str], None],
    ) -> None:
        if machine.installation_id != self._policy.installation_id:
            raise GceError("instance is not owned by this installation")
        if machine.session_id != job.session_id:
            raise GceError("bootstrap session mismatch")
        try:
            current = self._owned(job.session_id)
            if len(current) != 1 or current[0].name != machine.name:
                raise GceError("instance is not available")
            self._transport.bootstrap(current[0], WORKER_RUNTIME, job.encode())
        except BaseException as error:
            failure = self._failed_bootstrap(job, revoke)
            if failure is not None:
                raise failure from None
            if isinstance(error, Exception):
                raise GceError("worker bootstrap failed") from None
            raise
