"""Private owner exposure and jump-host routes for live sessions.

The owner listener stays on loopback behind Tailscale Serve. Identity headers
are trusted only on that loopback owner boundary for the configured owner.
Live session access is routed through the jump host, scoped to one active
session and torn down when the session closes. Worker credentials never cross
the owner boundary.
"""

import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from ipaddress import ip_address
from secrets import compare_digest
from threading import RLock
from typing import Protocol, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from outpost.features.tasks import TaskEngine, TaskNotFound
from outpost.kernel.compute import is_private_address
from outpost.kernel.tasks import MAX_INT32, State, within
from outpost.kernel.validation import SESSION_ID

SERVE_HEADERS_INFO = "https://tailscale.com/s/serve-headers"
LOOPBACK = "127.0.0.1"
_OWNER_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+@-]{0,253}")
_ACTIVE = (State.STARTING, State.RUNNING)
_PROTECTED_HEADERS = frozenset(
    {
        "tailscale-funnel-request",
        "tailscale-headers-info",
        "tailscale-user-login",
        "tailscale-user-name",
        "tailscale-user-profile-pic",
    }
)
_UNTRUSTED_IDENTITY_HEADERS = frozenset(
    {
        "remote-user",
        "x-auth-request-email",
        "x-auth-request-user",
        "x-forwarded-email",
        "x-forwarded-user",
        "x-remote-user",
        "x-webauth-user",
    }
)
_log = logging.getLogger(__name__)


class AccessDenied(Exception):
    """Refuse a private access request with fixed text and no diagnostics."""

    def __init__(self, message: str = "Access denied") -> None:
        super().__init__(message)


def _owner_login(value: object) -> str:
    if type(value) is not str or _OWNER_LOGIN.fullmatch(value) is None:
        raise AccessDenied("Invalid configured owner")
    return value


def _port(value: object, label: str) -> int:
    if type(value) is not int or not 1 <= value <= 65535:
        raise AccessDenied(f"Invalid {label}")
    return value


def _loopback(peer: object) -> bool:
    if type(peer) is not str or not peer:
        return False
    try:
        return ip_address(peer).is_loopback
    except ValueError:
        return False


def _normalized(name: str) -> str:
    return name.lower().replace("_", "-")


def _raw_pairs(raw: Sequence[object]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for entry in raw:
        if not isinstance(entry, tuple):
            raise AccessDenied("Malformed headers")
        items = cast(tuple[object, ...], entry)
        if (
            len(items) != 2
            or not isinstance(items[0], bytes)
            or not isinstance(items[1], bytes)
        ):
            raise AccessDenied("Malformed headers")
        try:
            pairs.append((items[0].decode("latin-1"), items[1].decode("latin-1")))
        except UnicodeError:
            raise AccessDenied("Malformed headers") from None
    return pairs


def _mapping_pairs(mapping: Mapping[object, object]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for name, value in mapping.items():
        if type(name) is not str:
            raise AccessDenied("Malformed headers")
        if type(value) is str:
            pairs.append((name, value))
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            for item in cast(Sequence[object], value):
                if type(item) is not str:
                    raise AccessDenied("Malformed headers")
                pairs.append((name, item))
        else:
            raise AccessDenied("Malformed headers")
    return pairs


def _header_pairs(headers: object) -> list[tuple[str, str]]:
    raw = getattr(headers, "raw", None)
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        return _raw_pairs(cast(Sequence[object], raw))
    if isinstance(headers, Mapping):
        return _mapping_pairs(cast(Mapping[object, object], headers))
    raise AccessDenied("Malformed headers")


@dataclass(frozen=True)
class ServeSpec:
    """One private Tailscale Serve route to the loopback owner listener."""

    owner_port: int
    https_port: int = 443
    target_host: str = LOOPBACK
    funnel: bool = False

    def __post_init__(self) -> None:
        _port(self.owner_port, "owner port")
        _port(self.https_port, "HTTPS port")
        if self.target_host != LOOPBACK:
            raise AccessDenied("Owner service must be loopback only")
        if type(self.funnel) is not bool or self.funnel:
            raise AccessDenied("Public access is refused")

    @property
    def arguments(self) -> tuple[str, ...]:
        return (
            "tailscale",
            "serve",
            "--bg",
            f"--https={self.https_port}",
            f"http://{self.target_host}:{self.owner_port}",
        )


class ServeTransport(Protocol):
    """Apply or remove the private Serve route. Tests inject a fake."""

    def enable(self, spec: ServeSpec) -> None: ...

    def disable(self) -> None: ...


class TailscaleServe:
    """Build private owner-only Serve routes; never enables Tailscale Funnel."""

    def __init__(self, owner_login: str, *, https_port: int = 443) -> None:
        self.owner_login = _owner_login(owner_login)
        self.https_port = _port(https_port, "HTTPS port")

    def spec(self, owner_port: int) -> ServeSpec:
        return ServeSpec(
            owner_port=_port(owner_port, "owner port"),
            https_port=self.https_port,
        )

    def enable(self, owner_port: int, transport: ServeTransport) -> ServeSpec:
        spec = self.spec(owner_port)
        transport.enable(spec)
        return spec

    def disable(self, transport: ServeTransport) -> None:
        transport.disable()


def _check_header_names(pairs: list[tuple[str, str]]) -> None:
    for name, _ in pairs:
        normalized = _normalized(name)
        if normalized in _UNTRUSTED_IDENTITY_HEADERS:
            raise AccessDenied("Untrusted identity header")
        if normalized == "tailscale-funnel-request":
            raise AccessDenied("Public access is refused")
        if "_" in name and normalized in _PROTECTED_HEADERS:
            raise AccessDenied("Untrusted identity header")


def _one_header(pairs: list[tuple[str, str]], header: str) -> str:
    values = [value for name, value in pairs if _normalized(name) == header]
    if len(values) != 1:
        raise AccessDenied("Missing or ambiguous owner identity")
    return values[0]


class OwnerBoundary:
    """Verify the configured owner from the trusted loopback Serve boundary."""

    def __init__(self, owner_login: str) -> None:
        self.owner_login = _owner_login(owner_login)

    def verify(self, headers: object, *, peer: str, surface: str) -> str:
        if surface != "owner":
            raise AccessDenied("Identity is only accepted by the owner service")
        if not _loopback(peer):
            raise AccessDenied("Owner requests must arrive on loopback")
        pairs = _header_pairs(headers)
        _check_header_names(pairs)
        info = _one_header(pairs, "tailscale-headers-info")
        try:
            info_matches = compare_digest(
                info.encode("ascii"), SERVE_HEADERS_INFO.encode("ascii")
            )
        except UnicodeError:
            info_matches = False
        if not info_matches:
            raise AccessDenied("Untrusted identity header")
        presented = _one_header(pairs, "tailscale-user-login")
        try:
            matches = compare_digest(
                presented.encode("ascii"), self.owner_login.encode("ascii")
            )
        except UnicodeError:
            matches = False
        if not matches:
            raise AccessDenied("Wrong owner identity")
        return self.owner_login


class AccessKind(StrEnum):
    AGENT = "agent"
    SHELL = "shell"
    PORT = "port"


class AccessRequest(BaseModel):
    """One scoped live-session channel request from the owner."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    kind: AccessKind
    port: int | None = Field(default=None, ge=1, le=65535)

    @field_validator("kind", mode="before")
    @classmethod
    def kind_text(cls, value: object) -> object:
        if type(value) is str:
            try:
                return AccessKind(value)
            except ValueError:
                raise ValueError("invalid access kind") from None
        return value

    @model_validator(mode="after")
    def scoped_port(self) -> "AccessRequest":
        if self.kind == AccessKind.PORT:
            if self.port is None:
                raise ValueError("port forwarding requires a port")
        elif self.port is not None:
            raise ValueError("port is only allowed for port forwarding")
        return self


@dataclass(frozen=True)
class JumpTarget:
    """The private session endpoint one jump-host channel may reach."""

    number: int
    session: str
    address: str
    kind: AccessKind
    port: int | None = None

    def __post_init__(self) -> None:
        if not within(self.number, 1, MAX_INT32):
            raise AccessDenied("Invalid task number")
        if type(self.session) is not str or SESSION_ID.fullmatch(self.session) is None:
            raise AccessDenied("Invalid session")
        if type(self.kind) is not AccessKind:
            raise AccessDenied("Invalid access kind")
        if type(self.address) is not str or not is_private_address(self.address):
            raise AccessDenied("Session target must be private")
        if self.kind == AccessKind.PORT:
            _port(self.port, "forwarded port")
        elif self.port is not None:
            raise AccessDenied("Unscoped forwarded port")


class JumpTransport(Protocol):
    """Open and close one jump-host connection. Tests inject a fake."""

    def open(self, target: JumpTarget) -> str: ...

    def close(self, connection: str) -> None: ...


class JumpHost:
    """Resolve one session's private address and open a scoped channel."""

    def __init__(
        self,
        resolve: Callable[[str], str | None],
        transport: JumpTransport,
    ) -> None:
        self._resolve = resolve
        self._transport = transport

    def open(self, number: int, session: str, request: AccessRequest) -> str:
        if (
            not within(number, 1, MAX_INT32)
            or type(session) is not str
            or SESSION_ID.fullmatch(session) is None
            or type(request) is not AccessRequest
        ):
            raise AccessDenied("Invalid session access request")
        try:
            address = self._resolve(session)
        except Exception:
            raise AccessDenied("Session target unavailable") from None
        if type(address) is not str or not is_private_address(address):
            raise AccessDenied("Session target must be private")
        target = JumpTarget(
            number=number,
            session=session,
            address=address,
            kind=request.kind,
            port=request.port,
        )
        connection = self._transport.open(target)
        if type(connection) is not str or not 1 <= len(connection) <= 256:
            raise AccessDenied("Invalid jump-host connection")
        return connection

    def close(self, connection: str) -> None:
        if type(connection) is not str or not connection:
            raise AccessDenied("Invalid jump-host connection")
        self._transport.close(connection)


@dataclass(frozen=True)
class AccessGrant:
    connection: str
    kind: AccessKind
    port: int | None


@dataclass(frozen=True)
class _Active:
    connection: str
    owner: str
    number: int
    session: str
    kind: AccessKind
    port: int | None


class PrivateAccess:
    """One owner boundary, Serve route and jump-host session registry."""

    def __init__(
        self,
        owner_login: str,
        jump: JumpHost,
        *,
        engine: TaskEngine | None = None,
        https_port: int = 443,
    ) -> None:
        # The owner boundary and Serve route share one validated login.
        self.boundary = OwnerBoundary(owner_login)
        self.serve = TailscaleServe(owner_login, https_port=https_port)
        self._jump = jump
        self._engine = engine
        self._lock = RLock()
        self._active: dict[str, _Active] = {}

    def bind(self, engine: TaskEngine) -> None:
        with self._lock:
            if self._engine is not None and self._engine is not engine:
                raise ValueError("Access is already bound to another core")
            self._engine = engine

    def verify(self, headers: object, *, peer: str, surface: str = "owner") -> str:
        return self.boundary.verify(headers, peer=peer, surface=surface)

    def _live(self, number: int, session: str) -> bool:
        engine = self._engine
        if engine is None:
            return False
        try:
            task = engine.get(number)
        except TaskNotFound:
            return False
        return task.state in _ACTIVE and task.session_id == session

    def _pop(self, connection: str) -> _Active | None:
        return self._active.pop(connection, None)

    def _close(self, connection: str) -> None:
        self._jump.close(connection)

    def _close_many(self, connections: list[str]) -> None:
        failure: Exception | None = None
        for connection in connections:
            try:
                self._close(connection)
            except Exception as error:
                if failure is None:
                    failure = error
                else:
                    failure.add_note(f"Additional jump-host cleanup failure: {error}")
        if failure is not None:
            raise failure

    def open(
        self,
        headers: object,
        *,
        peer: str,
        number: int,
        session: str,
        request: AccessRequest,
        surface: str = "owner",
    ) -> AccessGrant:
        owner = self.verify(headers, peer=peer, surface=surface)
        if type(request) is not AccessRequest or not within(number, 1, MAX_INT32):
            raise AccessDenied("Invalid session access request")
        if type(session) is not str or SESSION_ID.fullmatch(session) is None:
            raise AccessDenied("Invalid session access request")
        with self._lock:
            if not self._live(number, session):
                raise AccessDenied("Session is not active")
            connection = self._jump.open(number, session, request)
            if connection in self._active:
                self._pop(connection)
                try:
                    self._close(connection)
                except Exception:
                    _log.warning("Jump-host duplicate cleanup failed")
                raise AccessDenied("Duplicate jump-host connection")
            self._active[connection] = _Active(
                connection=connection,
                owner=owner,
                number=number,
                session=session,
                kind=request.kind,
                port=request.port,
            )
            return AccessGrant(connection, request.kind, request.port)

    def _checked(
        self,
        headers: object,
        *,
        peer: str,
        number: int,
        session: str,
        connection: str,
        surface: str,
    ) -> _Active:
        owner = self.verify(headers, peer=peer, surface=surface)
        if (
            type(connection) is not str
            or not connection
            or type(session) is not str
            or SESSION_ID.fullmatch(session) is None
            or not within(number, 1, MAX_INT32)
        ):
            raise AccessDenied("Connection is not active")
        active = self._active.get(connection)
        if (
            active is None
            or active.owner != owner
            or active.number != number
            or active.session != session
        ):
            raise AccessDenied("Connection is not active")
        if not self._live(number, session):
            removed = self._pop(connection)
            if removed is not None:
                try:
                    self._close(connection)
                except Exception:
                    _log.warning("Jump-host cleanup failed for a closed session")
            raise AccessDenied("Session is not active")
        return active

    def check(
        self,
        headers: object,
        *,
        peer: str,
        number: int,
        session: str,
        connection: str,
        surface: str = "owner",
    ) -> None:
        with self._lock:
            self._checked(
                headers,
                peer=peer,
                number=number,
                session=session,
                connection=connection,
                surface=surface,
            )

    def disconnect(
        self,
        headers: object,
        *,
        peer: str,
        number: int,
        session: str,
        connection: str,
        surface: str = "owner",
    ) -> None:
        with self._lock:
            self._checked(
                headers,
                peer=peer,
                number=number,
                session=session,
                connection=connection,
                surface=surface,
            )
            removed = self._pop(connection)
            if removed is None:
                raise AccessDenied("Connection is not active")
            self._close(connection)

    def _revoke(self, predicate: Callable[[_Active], bool]) -> None:
        with self._lock:
            connections = [
                connection
                for connection, active in self._active.items()
                if predicate(active)
            ]
            for connection in connections:
                self._pop(connection)
            self._close_many(connections)

    def revoke_task(self, number: int) -> None:
        self._revoke(lambda active: active.number == number)

    def revoke_session(self, session: str) -> None:
        self._revoke(lambda active: active.session == session)

    def revoke_all(self) -> None:
        self._revoke(lambda _: True)

    def reap(self) -> None:
        with self._lock:
            connections = [
                connection
                for connection, active in self._active.items()
                if not self._live(active.number, active.session)
            ]
            for connection in connections:
                self._pop(connection)
            self._close_many(connections)

    def active_connections(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._active)
