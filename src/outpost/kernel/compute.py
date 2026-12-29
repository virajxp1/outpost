"""Shared lifecycle contract for disposable Docker and Compute Engine machines."""

import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from hashlib import sha256
from ipaddress import IPv4Address, IPv4Network
from time import sleep
from typing import Protocol, Self, runtime_checkable

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)

from outpost.kernel.images import Environment
from outpost.kernel.validation import (
    INSTALLATION,
    PIN_ANCHORED,
    SESSION_ANCHORED,
    SESSION_ID,
    SHA1_PATTERN,
)

INSTALLATION_LABEL = "outpost-installation"
SESSION_LABEL = "outpost-session"
# Firewall rules select machines by these network tags.
CORE_TAG = "outpost-core"
WORKER_TAG = "outpost-worker"
MAX_DEADLINE_SECONDS = 8 * 60 * 60
CLEANUP_DELAYS = (0.2, 0.5, 1.0)
WORKER_RUNTIME = "outpost.worker.main"
_INSTALLATION = INSTALLATION
LOOPBACK = IPv4Network("127.0.0.0/8")
PRIVATE_NETWORKS = (
    IPv4Network("10.0.0.0/8"),
    IPv4Network("172.16.0.0/12"),
    IPv4Network("192.168.0.0/16"),
)


class ComputeError(Exception):
    """A compute resource could not be created, listed, deleted or booted."""


class MachineAddressError(ComputeError):
    """An owned machine violates the private-address policy."""


def require_installation_id(value: object) -> str:
    if not isinstance(value, str) or _INSTALLATION.fullmatch(value) is None:
        raise ComputeError("invalid installation ID")
    return value


def require_session_id(value: object) -> str:
    if not isinstance(value, str) or SESSION_ID.fullmatch(value) is None:
        raise ComputeError("invalid session ID")
    return value


def checked_session_id(value: object, error: type[ComputeError]) -> str:
    """Validate a session ID and raise the adapter's error class on failure."""
    try:
        return require_session_id(value)
    except ComputeError:
        raise error("invalid session ID") from None


def require_deadline_seconds(value: int) -> int:
    if type(value) is not int or not 0 < value <= MAX_DEADLINE_SECONDS:
        raise ComputeError("invalid deletion deadline")
    return value


def labels_for(installation_id: str, session_id: str) -> dict[str, str]:
    return {
        INSTALLATION_LABEL: require_installation_id(installation_id),
        SESSION_LABEL: require_session_id(session_id),
    }


def machine_name(installation_id: str, session_id: str) -> str:
    """Return one provider-safe name per installation and session."""
    installation = require_installation_id(installation_id)
    session = require_session_id(session_id)
    digest = sha256(installation.encode()).hexdigest()[:8]
    return f"outpost-{digest}-{session}"


def parse_machine_labels(
    raw: Mapping[str, object], installation_id: str
) -> tuple[str, dict[str, str]] | None:
    """Keep only this installation's contract labels, ignoring unrelated ones."""
    installation = require_installation_id(installation_id)
    if raw.get(INSTALLATION_LABEL) != installation:
        return None
    session = raw.get(SESSION_LABEL)
    if not isinstance(session, str) or SESSION_ID.fullmatch(session) is None:
        return None
    return session, {
        INSTALLATION_LABEL: installation,
        SESSION_LABEL: session,
    }


def is_private_address(value: object, *, allow_loopback: bool = True) -> bool:
    if not isinstance(value, str):
        return False
    try:
        address = IPv4Address(value)
    except ValueError:
        return False
    networks = (
        PRIVATE_NETWORKS if not allow_loopback else (LOOPBACK,) + PRIVATE_NETWORKS
    )
    return any(address in network for network in networks)


@dataclass(frozen=True)
class Machine:
    """A machine owned by one installation for one session."""

    name: str
    id: str
    installation_id: str
    session_id: str
    labels: Mapping[str, str]
    private_address: str | None = None


def unique_machine(
    machines: Iterable[Machine], error: type[ComputeError]
) -> Machine | None:
    """Return the session's one existing machine, refusing duplicates."""
    found = list(machines)
    if len(found) > 1:
        raise error("duplicate compute resources")
    return found[0] if found else None


def existing_machine(
    machines: Iterable[Machine],
    installation_id: str,
    session_id: str,
    error: type[ComputeError],
) -> Machine | None:
    """Return the canonical existing machine for a session, if any."""
    machine = unique_machine(machines, error)
    if machine is not None and machine.name != machine_name(
        installation_id, session_id
    ):
        raise error("unexpected instance name")
    return machine


def sort_machines(machines: Iterable[Machine]) -> list[Machine]:
    return sorted(machines, key=lambda item: (item.name, item.session_id))


def no_confirmed_costs(session_id: str) -> dict[int, int]:
    """The gateway aborts calls on revocation and settles known costs itself."""
    return {}


def poll_delays[T](
    probe: Callable[[], T],
    done: Callable[[T], bool],
    *,
    delays: tuple[float, ...] = CLEANUP_DELAYS,
    pause: Callable[[float], None] = sleep,
) -> T:
    """Poll at the bounded cleanup cadence, returning the last value."""
    value = probe()
    for delay in delays:
        if done(value):
            return value
        pause(delay)
        value = probe()
    return value


@runtime_checkable
class ComputeAdapter(Protocol):
    """Create, list and delete one machine per session idempotently."""

    @property
    def deadline_seconds(self) -> int: ...

    @property
    def installation_id(self) -> str: ...

    def create(self, session_id: str) -> Machine:
        """Create or return the session's existing machine. Never duplicate it."""
        ...

    def list_owned(self, session_id: str | None = None) -> list[Machine]:
        """List owned machines for cleanup, tolerating unusable remote rows."""
        ...

    def list(self, session_id: str | None = None) -> list[Machine]:
        """List machines owned by this installation, excluding unrelated labels."""
        ...

    def delete(self, session_id: str) -> None:
        """Remove the session's machine. Deleting an absent machine is safe."""
        ...


class WorkerTarget(BaseModel):
    """Validated private core target shared by worker launch configuration."""

    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )

    address: str
    port: int = Field(ge=1, le=65535)
    pin: str = Field(pattern=PIN_ANCHORED)
    live_model: str | None = Field(default=None, min_length=1)
    # Nothing selects this yet. The checks are only shown to the agent.
    real_repository: bool = False
    environment: Environment | None = None
    checks: tuple[str, ...] = ()

    @model_validator(mode="after")
    def real_needs_model(self) -> Self:
        if self.real_repository and self.live_model is None:
            raise ValueError("a real repository needs a live model")
        if self.real_repository and self.environment is None:
            raise ValueError("a real repository needs an environment")
        return self

    @field_validator("address")
    @classmethod
    def private_core(cls, value: str) -> str:
        if not is_private_address(value):
            raise ValueError("core address must be loopback or RFC 1918")
        return value


class WorkerBootstrap(WorkerTarget):
    """Shared private L11 worker job. Reveal the token only through encode()."""

    number: int = Field(ge=1)
    session_id: str = Field(pattern=SESSION_ANCHORED)
    token: SecretStr
    base: str = Field(pattern=SHA1_PATTERN)
    prompt: str = Field(min_length=1, repr=False)
    continued: bool = False

    @classmethod
    def for_target(
        cls,
        target: WorkerTarget,
        *,
        number: int,
        session_id: str,
        token: SecretStr,
        base: str,
        prompt: str,
        continued: bool = False,
    ) -> "WorkerBootstrap":
        data: object = target.model_dump() | {
            "number": number,
            "session_id": session_id,
            "token": token,
            "base": base,
            "prompt": prompt,
            "continued": continued,
        }
        return cls.model_validate(data)

    @field_validator("token")
    @classmethod
    def nonempty_token(cls, value: SecretStr) -> SecretStr:
        secret = value.get_secret_value()
        if (
            not secret
            or not secret.isascii()
            or not secret.isprintable()
            or " " in secret
        ):
            raise ValueError("invalid session token")
        return value

    def encode(self) -> bytes:
        """Return the job bytes for private one-session delivery only."""
        data = self.model_dump(exclude_none=True, mode="json")
        data["token"] = self.token.get_secret_value()
        return json.dumps(data).encode()
