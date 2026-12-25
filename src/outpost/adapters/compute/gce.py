"""Compute Engine machines: one private temporary VM per session.

The cloud transport is injected. Offline tests use a fake. The live transport
is in gce_live.py; this module makes no network calls and holds no credentials.
"""

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from time import sleep
from typing import NoReturn, Protocol, cast

from pydantic import BaseModel, ConfigDict, ValidationInfo, field_validator

from outpost.kernel.compute import (
    CLEANUP_DELAYS,
    WORKER_RUNTIME,
    WORKER_TAG,
    ComputeError,
    Machine,
    MachineAddressError,
    WorkerBootstrap,
    checked_session_id,
    existing_machine,
    is_private_address,
    labels_for,
    machine_name,
    parse_machine_labels,
    poll_delays,
    require_deadline_seconds,
    require_installation_id,
    sort_machines,
)
from outpost.kernel.validation import GCP_NAME as _INSTANCE
from outpost.kernel.validation import GCP_NAME_ID as _NAME_ID
from outpost.kernel.validation import GCP_PROJECT as _PROJECT
from outpost.kernel.validation import GCP_PROJECT_ID as _PROJECT_ID
from outpost.kernel.validation import GCP_REGION_ID as _REGION_ID
from outpost.kernel.validation import GCP_ZONE as _ZONE
from outpost.kernel.validation import SSH_KEY

_IMAGE = re.compile(
    rf"projects/(?P<project>{_PROJECT_ID})/global/images/(?P<name>{_NAME_ID})"
)
_NETWORK = re.compile(
    rf"projects/(?P<project>{_PROJECT_ID})/global/networks/(?P<name>{_NAME_ID})"
)
_SUBNET = re.compile(
    rf"projects/(?P<project>{_PROJECT_ID})/regions/"
    rf"(?P<region>{_REGION_ID})/subnetworks/(?P<name>{_NAME_ID})"
)


# Arm only, since the pinned OpenCode is an arm64 build. T2A also takes the
# Persistent Disk type below, which newer Arm series refuse.
_MACHINE_TYPE = re.compile(r"t2a-standard-(?:1|2|4|8|16|32|48)")
_DISK_TYPE = "pd-balanced"
# Compute Engine refuses a shorter time limit.
MIN_DEADLINE_SECONDS = 30


class GceError(ComputeError):
    """Compute Engine could not create, list, delete or bootstrap the VM."""


class AmbiguousCreate(ComputeError):
    """The create call failed without a definite provider answer."""


def _reference(
    value: str, pattern: re.Pattern[str], field: str, project: object
) -> str:
    match = pattern.fullmatch(value)
    if match is None or match.group("project") != project:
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
    core_address: str
    core_ssh_key: str
    machine_type: str = "t2a-standard-1"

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

    @field_validator("image")
    @classmethod
    def image_ref(cls, value: str, info: ValidationInfo) -> str:
        return _reference(value, _IMAGE, "pinned image", info.data.get("project"))

    @field_validator("network")
    @classmethod
    def network_ref(cls, value: str, info: ValidationInfo) -> str:
        return _reference(value, _NETWORK, "network", info.data.get("project"))

    @field_validator("subnet")
    @classmethod
    def subnet_ref(cls, value: str, info: ValidationInfo) -> str:
        return _reference(value, _SUBNET, "subnet", info.data.get("project"))

    @field_validator("core_address")
    @classmethod
    def private_core(cls, value: str) -> str:
        if not is_private_address(value, allow_loopback=False):
            raise ValueError("invalid core address")
        return value

    @field_validator("core_ssh_key")
    @classmethod
    def public_key(cls, value: str) -> str:
        if SSH_KEY.fullmatch(value) is None:
            raise ValueError("invalid core SSH public key")
        return value

    @field_validator("machine_type")
    @classmethod
    def machine_type_name(cls, value: str) -> str:
        if _MACHINE_TYPE.fullmatch(value) is None:
            raise ValueError("invalid machine type")
        return value

    @field_validator("deadline_seconds")
    @classmethod
    def deadline(cls, value: int) -> int:
        try:
            seconds = require_deadline_seconds(value)
        except ComputeError:
            raise ValueError("invalid deletion deadline") from None
        if seconds < MIN_DEADLINE_SECONDS:
            raise ValueError("invalid deletion deadline")
        return seconds


class GceTransport(Protocol):
    """Minimal Compute Engine boundary used by the adapter and fake cloud."""

    def insert_instance(
        self, project: str, zone: str, name: str, body: Mapping[str, object]
    ) -> object:
        """Create the instance and return its resource.

        Raise AmbiguousCreate when the request may have created the instance,
        such as after a lost reply or timeout. Any other exception means the
        instance was not created.
        """
        ...

    def list_instances(self, project: str, zone: str) -> object:
        """List visible instances in the zone, including their labels."""
        ...

    def delete_instance(self, project: str, zone: str, name: str) -> None:
        """Delete the named instance and confirm it is gone before returning.

        Absence is not an error. Raise if deletion cannot be confirmed.
        """
        ...

    def bootstrap(self, machine: Machine, runtime: str, payload: bytes) -> None:
        """Install and start the pinned runtime on the private VM's stdin.

        Never put the payload in logs, labels or commands.
        """
        ...


def _private_address(row: Mapping[str, object]) -> str:
    interfaces = row.get("networkInterfaces")
    if not isinstance(interfaces, list):
        raise MachineAddressError("malformed network interfaces")
    items = cast(list[object], interfaces)
    if len(items) != 1:
        raise MachineAddressError("malformed network interfaces")
    raw_interface = items[0]
    if not isinstance(raw_interface, Mapping):
        raise MachineAddressError("malformed network interfaces")
    interface = cast(Mapping[str, object], raw_interface)
    if interface.get("accessConfigs") or interface.get("ipv6AccessConfigs"):
        raise MachineAddressError("instance exposes a public address")
    raw_ip = interface.get("networkIP")
    if not isinstance(raw_ip, str):
        raise MachineAddressError("malformed network address")
    if not is_private_address(raw_ip, allow_loopback=False):
        raise MachineAddressError("instance address is not private")
    return raw_ip


def _make_machine(
    policy: GcePolicy,
    name: str,
    session_id: str,
    labels: dict[str, str],
    private_address: str | None,
) -> Machine:
    return Machine(
        name=name,
        id=name,
        installation_id=policy.installation_id,
        session_id=session_id,
        labels=labels,
        private_address=private_address,
    )


def _machine_from_row(
    row: Mapping[str, object],
    policy: GcePolicy,
    *,
    session_id: str | None = None,
    skip_malformed: bool = False,
) -> Machine | None:
    raw_labels = row.get("labels")
    if not isinstance(raw_labels, Mapping):
        return None
    owned = parse_machine_labels(
        cast(Mapping[str, object], raw_labels), policy.installation_id
    )
    if owned is None:
        return None
    session, labels = owned
    if session_id is not None and session != session_id:
        return None
    name = row.get("name")
    if not isinstance(name, str) or _INSTANCE.fullmatch(name) is None or len(name) > 63:
        if skip_malformed:
            return None
        raise GceError("malformed instance name")
    return _make_machine(policy, name, session, labels, None)


class Gce:
    """Create, list, delete and bootstrap one private VM per session."""

    def __init__(self, policy: GcePolicy, transport: GceTransport) -> None:
        self._policy = GcePolicy.model_validate(policy)
        self._transport = transport

    @property
    def deadline_seconds(self) -> int:
        return self._policy.deadline_seconds

    @property
    def installation_id(self) -> str:
        return self._policy.installation_id

    def _session_id(self, value: str) -> str:
        return checked_session_id(value, GceError)

    def _rows(self, *, tolerant: bool = False) -> list[Mapping[str, object]]:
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
        rows: list[Mapping[str, object]] = []
        for raw in cast(Sequence[object], listed):
            if not isinstance(raw, Mapping):
                if tolerant:
                    continue
                raise GceError("malformed instance list")
            rows.append(cast(Mapping[str, object], raw))
        return rows

    def _owned_from_rows(
        self,
        rows: Sequence[Mapping[str, object]],
        session_id: str | None = None,
        *,
        check_addresses: bool = True,
        skip_malformed: bool = False,
        tolerate_addresses: bool = False,
    ) -> list[Machine]:
        machines: list[Machine] = []
        for row in rows:
            machine = _machine_from_row(
                row,
                self._policy,
                session_id=session_id,
                skip_malformed=skip_malformed,
            )
            if machine is None:
                continue
            if check_addresses:
                try:
                    address: str | None = _private_address(row)
                except MachineAddressError:
                    if not tolerate_addresses:
                        raise
                    address = None
                machine = replace(machine, private_address=address)
            machines.append(machine)
        return sort_machines(machines)

    def _owned(
        self,
        session_id: str | None = None,
        *,
        check_addresses: bool = True,
        skip_malformed: bool = False,
    ) -> list[Machine]:
        return self._owned_from_rows(
            self._rows(tolerant=skip_malformed),
            session_id,
            check_addresses=check_addresses,
            skip_malformed=skip_malformed,
        )

    def _body(self, session_id: str, name: str) -> dict[str, object]:
        policy = self._policy
        labels = labels_for(policy.installation_id, session_id)
        # Any project member can read metadata, so it holds nothing secret.
        metadata = {
            "block-project-ssh-keys": "TRUE",
            "enable-guest-attributes": "TRUE",
            "outpost-core-address": policy.core_address,
            "outpost-role": "worker",
            "outpost-ssh-key": policy.core_ssh_key,
        }
        return {
            "name": name,
            "machineType": (
                f"projects/{policy.project}/zones/{policy.zone}/"
                f"machineTypes/{policy.machine_type}"
            ),
            "labels": labels,
            "tags": {"items": [WORKER_TAG]},
            "metadata": {
                "items": [{"key": k, "value": v} for k, v in metadata.items()]
            },
            "disks": [
                {
                    "boot": True,
                    "autoDelete": True,
                    "initializeParams": {
                        "sourceImage": policy.image,
                        "diskType": (
                            f"projects/{policy.project}/zones/{policy.zone}/"
                            f"diskTypes/{_DISK_TYPE}"
                        ),
                        "labels": labels,
                    },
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
                "maxRunDuration": {"seconds": str(policy.deadline_seconds)},
            },
        }

    def _recover_create(self, session: str) -> Machine:
        policy = self._policy

        def visible() -> tuple[list[Mapping[str, object]], Machine] | None:
            rows = self._rows()
            found = existing_machine(
                self._owned_from_rows(rows, session, check_addresses=False),
                policy.installation_id,
                session,
                GceError,
            )
            return None if found is None else (rows, found)

        seen = poll_delays(
            visible,
            lambda item: item is not None,
            delays=CLEANUP_DELAYS,
            pause=sleep,
        )
        if seen is None:
            raise GceError("instance creation failed") from None
        rows, found = seen
        try:
            checked = existing_machine(
                self._owned_from_rows(rows, session),
                policy.installation_id,
                session,
                GceError,
            )
        except (GceError, MachineAddressError) as error:
            failure = self._discard(found.name)
            if failure is not None:
                raise GceError(
                    f"{error}; instance cleanup failed ({failure})"
                ) from None
            raise
        if checked is None:
            raise GceError("instance creation failed") from None
        return checked

    def _discard(self, name: str) -> str | None:
        try:
            self._transport.delete_instance(
                self._policy.project, self._policy.zone, name
            )
        except Exception as error:
            return type(error).__name__
        return None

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
        return _make_machine(policy, name, session, expected, _private_address(reply))

    def create(self, session_id: str) -> Machine:
        session = self._session_id(session_id)
        existing = existing_machine(
            self._owned(session),
            self._policy.installation_id,
            session,
            GceError,
        )
        if existing is not None:
            return existing
        policy = self._policy
        name = machine_name(policy.installation_id, session)
        expected = labels_for(policy.installation_id, session)
        body = self._body(session, name)
        try:
            reply: object = self._transport.insert_instance(
                policy.project, policy.zone, name, body
            )
        except AmbiguousCreate:
            return self._recover_create(session)
        except Exception:
            raise GceError("instance creation failed") from None
        try:
            if not isinstance(reply, Mapping):
                raise GceError("malformed instance reply")
            return self._reply_machine(
                cast(Mapping[str, object], reply), session, name, expected
            )
        except (GceError, MachineAddressError) as error:
            failure = self._discard(name)
            if failure is not None:
                raise GceError(
                    f"{error}; instance cleanup failed ({failure})"
                ) from None
            raise

    def list_owned(self, session_id: str | None = None) -> list[Machine]:
        """List owned machines with private addresses tolerated for cleanup."""
        session = self._session_id(session_id) if session_id is not None else None
        return self._owned_from_rows(
            self._rows(tolerant=True),
            session,
            check_addresses=True,
            skip_malformed=True,
            tolerate_addresses=True,
        )

    def list(self, session_id: str | None = None) -> list[Machine]:
        session = self._session_id(session_id) if session_id is not None else None
        return self._owned(session)

    def _remove_names(
        self,
        names: set[str],
        confirmed: Callable[[], bool],
    ) -> None:
        policy = self._policy
        failed = False
        for name in sorted(names):
            try:
                self._transport.delete_instance(policy.project, policy.zone, name)
            except Exception:
                failed = True
        if failed or not poll_delays(
            confirmed, bool, delays=CLEANUP_DELAYS, pause=sleep
        ):
            raise GceError("instance removal could not be confirmed")

    def _delete(self, session: str) -> None:
        def snapshot() -> tuple[list[Mapping[str, object]], list[Machine]]:
            rows = self._rows(tolerant=True)
            return rows, self._owned_from_rows(
                rows,
                session,
                check_addresses=False,
                skip_malformed=True,
            )

        _, machines = poll_delays(
            snapshot,
            lambda item: bool(item[1]),
            delays=CLEANUP_DELAYS,
            pause=sleep,
        )
        names = {machine.name for machine in machines}

        def absent() -> bool:
            return not self.list_owned(session)

        self._remove_names(names, absent)

    def delete(self, session_id: str) -> None:
        session = self._session_id(session_id)
        self._delete(session)

    def _rows_named(self, name: str) -> Sequence[Mapping[str, object]]:
        return [row for row in self._rows(tolerant=True) if row.get("name") == name]

    def delete_machine(self, machine: Machine) -> None:
        """Delete one owned named machine without touching its session peers."""
        policy = self._policy
        if machine.installation_id != policy.installation_id:
            raise GceError("instance is not owned by this installation")
        session = self._session_id(machine.session_id)
        if _INSTANCE.fullmatch(machine.name) is None or len(machine.name) > 63:
            raise GceError("malformed instance name")
        matching = poll_delays(
            lambda: self._rows_named(machine.name),
            bool,
            delays=CLEANUP_DELAYS,
            pause=sleep,
        )
        if not matching:
            return  # Already absent; never blindly delete an unlisted name.
        owned = _machine_from_row(
            matching[0],
            policy,
            session_id=session,
            skip_malformed=True,
        )
        if owned is None:
            raise GceError("instance is not owned by this installation")

        def absent() -> bool:
            return not self._rows_named(machine.name)

        self._remove_names({machine.name}, absent)

    def _failed_bootstrap(
        self,
        job: WorkerBootstrap,
        revoke: Callable[[int, str], None],
    ) -> tuple[GceError | None, BaseException | None]:
        failures: list[str] = []
        interrupted: BaseException | None = None
        try:
            revoke(job.number, job.session_id)
        except BaseException as error:
            failures.append(f"revocation failed ({type(error).__name__})")
            if not isinstance(error, Exception):
                interrupted = error
        try:
            self.delete(job.session_id)
        except BaseException as error:
            failures.append(f"instance removal failed ({type(error).__name__})")
            if not isinstance(error, Exception) and interrupted is None:
                interrupted = error
        failure = (
            GceError("bootstrap cleanup incomplete: " + "; ".join(failures))
            if failures
            else None
        )
        return failure, interrupted

    def _check_bootstrap(self, machine: Machine, job: WorkerBootstrap) -> None:
        if machine.installation_id != self._policy.installation_id:
            raise GceError("instance is not owned by this installation")
        if machine.session_id != job.session_id:
            raise GceError("bootstrap session mismatch")
        if machine.name != machine_name(self._policy.installation_id, job.session_id):
            raise GceError("unexpected instance name")

    @staticmethod
    def _raise_bootstrap_failure(
        error: BaseException,
        failure: GceError | None,
        interrupted: BaseException | None,
    ) -> NoReturn:
        if not isinstance(error, Exception):
            if failure is not None:
                error.add_note(str(failure))
            raise error
        if interrupted is not None:
            if failure is not None:
                interrupted.add_note(str(failure))
            raise interrupted from None
        if failure is not None:
            raise failure from None
        raise GceError("worker bootstrap failed") from None

    def bootstrap(
        self,
        machine: Machine,
        job: WorkerBootstrap,
        revoke: Callable[[int, str], None],
    ) -> None:
        self._check_bootstrap(machine, job)
        try:
            current = existing_machine(
                self._owned(job.session_id),
                self._policy.installation_id,
                job.session_id,
                GceError,
            )
            if current is None or current.name != machine.name:
                raise GceError("instance is not available")
            self._transport.bootstrap(current, WORKER_RUNTIME, job.encode())
        except BaseException as error:
            failure, interrupted = self._failed_bootstrap(job, revoke)
            self._raise_bootstrap_failure(error, failure, interrupted)
