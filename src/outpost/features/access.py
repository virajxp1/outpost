"""Private owner exposure and jump-host routes for live sessions.

The owner listener stays on loopback behind Tailscale Serve. Identity headers
are trusted only on that loopback owner boundary for the configured owner.
Live session access is routed through the jump host, scoped to one active
session and torn down when the session closes. Worker credentials never cross
the owner boundary.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from ipaddress import ip_address
from secrets import compare_digest
from threading import Condition, Lock, RLock
from time import monotonic, sleep
from typing import Protocol, cast

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from outpost.db.queue import Task
from outpost.features.tasks import TaskEngine, TaskNotFound
from outpost.kernel.compute import is_private_address
from outpost.kernel.tasks import ACTIVE_STATES, MAX_INT32, within
from outpost.kernel.validation import SESSION_ID

SERVE_HEADERS_INFO = "https://tailscale.com/s/serve-headers"
LOOPBACK = "127.0.0.1"
MAX_ACTIVE_FORWARDS = 16
CLOSE_WAIT_SECONDS = 5.0
CLEANUP_ATTEMPTS = 3
CLEANUP_BACKOFF_SECONDS = 0.05
_OWNER_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+@-]{0,253}")
_CONNECTION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._~-]{0,255}")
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


class AccessCleanupError(Exception):
    """Private access shutdown left channels or a Serve route behind."""


def _owner_login(value: object) -> str:
    if type(value) is not str or _OWNER_LOGIN.fullmatch(value) is None:
        raise AccessDenied("Invalid configured owner")
    return value


def _valid_port(value: object) -> bool:
    return type(value) is int and 1 <= value <= 65535


def _port(value: object, label: str) -> int:
    if not _valid_port(value):
        raise AccessDenied(f"Invalid {label}")
    return cast(int, value)


def _valid_session(number: object, session: object) -> bool:
    return (
        within(number, 1, MAX_INT32)
        and type(session) is str
        and SESSION_ID.fullmatch(session) is not None
    )


def _valid_connection(number: object, session: object, connection: object) -> bool:
    return (
        _valid_session(number, session)
        and type(connection) is str
        and _CONNECTION_ID.fullmatch(connection) is not None
    )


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

    def __init__(
        self, owner_login: str | OwnerBoundary, *, https_port: int = 443
    ) -> None:
        self.owner_login = (
            owner_login.owner_login
            if isinstance(owner_login, OwnerBoundary)
            else _owner_login(owner_login)
        )
        self.https_port = _port(https_port, "HTTPS port")

    def spec(self, owner_port: int) -> ServeSpec:
        return ServeSpec(owner_port=owner_port, https_port=self.https_port)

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


def claims_identity(headers: object) -> bool:
    """Return True when a request carries Tailscale or proxy identity headers."""
    try:
        pairs = _header_pairs(headers)
    except AccessDenied:
        return True
    return any(
        (normalized := _normalized(name)).startswith(("tailscale-", "x-auth-request-"))
        or normalized in _UNTRUSTED_IDENTITY_HEADERS
        for name, _ in pairs
    )


def _one_header(pairs: list[tuple[str, str]], header: str) -> str:
    values = [value for name, value in pairs if _normalized(name) == header]
    if len(values) != 1:
        raise AccessDenied("Missing or ambiguous owner identity")
    return values[0]


class OwnerBoundary:
    """Verify the configured owner from the trusted loopback Serve boundary."""

    def __init__(self, owner_login: str) -> None:
        self.owner_login = _owner_login(owner_login)

    def matches(self, presented: object) -> bool:
        if type(presented) is not str:
            return False
        try:
            return compare_digest(
                presented.encode("ascii"), self.owner_login.encode("ascii")
            )
        except UnicodeError:
            return False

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
        if not self.matches(presented):
            raise AccessDenied("Wrong owner identity")
        return self.owner_login


class AccessKind(StrEnum):
    AGENT = "agent"
    SHELL = "shell"
    PORT = "port"


def _channel_error(kind: AccessKind, port: object) -> str | None:
    if kind == AccessKind.PORT:
        if port is None:
            return "port forwarding requires a port"
        if not _valid_port(port):
            return "Invalid forwarded port"
        return None
    if port is not None:
        return "port is only allowed for port forwarding"
    return None


class AccessRequest(BaseModel):
    """One scoped live-session channel request from the owner."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    kind: AccessKind
    port: int | None = None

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
    def scoped_port(self) -> AccessRequest:
        error = _channel_error(self.kind, self.port)
        if error is not None:
            raise ValueError(error)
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
        if not _valid_session(self.number, self.session):
            raise AccessDenied("Invalid task or session")
        if type(self.kind) is not AccessKind:
            raise AccessDenied("Invalid access kind")
        if type(self.address) is not str or not is_private_address(
            self.address, allow_loopback=False
        ):
            raise AccessDenied("Session target must be private")
        error = _channel_error(self.kind, self.port)
        if error is not None:
            raise AccessDenied(error)


class JumpTransport(Protocol):
    """Open and close one jump-host connection. Tests inject a fake."""

    def open(self, target: JumpTarget) -> str:
        """Open one channel and return a new unique URL-safe connection id."""
        ...

    def close(self, connection: str) -> None: ...

    def reclaim(self) -> None:
        """Close any channels left by an earlier core process, if supported."""
        ...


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
        if not _valid_session(number, session) or type(request) is not AccessRequest:
            raise AccessDenied("Invalid session access request")
        try:
            address = self._resolve(session)
        except Exception:
            raise AccessDenied("Session target unavailable") from None
        if type(address) is not str:
            raise AccessDenied("Session target must be private")
        target = JumpTarget(
            number=number,
            session=session,
            address=address,
            kind=request.kind,
            port=request.port,
        )
        connection = self._transport.open(target)
        if type(connection) is not str:
            try:
                self._transport.close(connection)
            except Exception:
                _log.warning("Invalid jump-host connection cleanup failed")
            raise AccessDenied("Invalid jump-host connection")
        return connection

    def close(self, connection: str) -> None:
        self._transport.close(connection)

    def reclaim(self) -> None:
        reclaim = getattr(self._transport, "reclaim", None)
        if callable(reclaim):
            reclaim()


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
        self.boundary = OwnerBoundary(owner_login)
        self.serve = TailscaleServe(self.boundary, https_port=https_port)
        self._jump = jump
        self._engine = engine
        self._lock = RLock()
        self._cond = Condition(self._lock)
        self._close_lock = Lock()
        self._active: dict[str, _Active] = {}
        self._pending: set[str] = set()
        self._closing: set[str] = set()
        self._opening = 0
        self._closed = False
        self._serve_transport: ServeTransport | None = None

    def bind(self, engine: TaskEngine) -> None:
        with self._lock:
            if self._closed:
                raise AccessDenied("Access is closed")
            if self._engine is not None and self._engine is not engine:
                raise ValueError("Access is already bound to another core")
            self._jump.reclaim()
            self._engine = engine

    def enable_serve(self, owner_port: int, transport: ServeTransport) -> ServeSpec:
        spec = self.serve.spec(owner_port)
        with self._lock:
            if self._closed:
                raise AccessDenied("Access is closed")
            if self._serve_transport is not None:
                raise AccessDenied("Serve route is already configured")
            self._serve_transport = transport
            try:
                return self.serve.enable(spec.owner_port, transport)
            except BaseException:
                try:
                    self.serve.disable(transport)
                except Exception:
                    _log.warning("Tailscale Serve rollback failed; close will retry")
                    raise
                if self._serve_transport is transport:
                    self._serve_transport = None
                raise

    def _wait_for(self, predicate: Callable[[], bool]) -> bool:
        deadline = monotonic() + CLOSE_WAIT_SECONDS
        with self._cond:
            while predicate():
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
            return True

    def _retry(self, action: Callable[[], bool], label: str) -> bool:
        for attempt in range(CLEANUP_ATTEMPTS):
            if action():
                return True
            if attempt < CLEANUP_ATTEMPTS - 1:
                sleep(CLEANUP_BACKOFF_SECONDS * (attempt + 1))
        _log.warning("%s failed after retries", label)
        return False

    def _drain_once(self) -> bool:
        with self._cond:
            pending = list(self._pending)
        for connection in pending:
            self._attempt_close(connection)
        self._wait_for(lambda: bool(self._closing))
        with self._cond:
            return not self._pending and not self._closing

    def _disable_once(self) -> bool:
        with self._lock:
            transport = self._serve_transport
        if transport is None:
            return True
        try:
            self.serve.disable(transport)
        except Exception:
            return False
        with self._lock:
            if self._serve_transport is transport:
                self._serve_transport = None
        return True

    def close(self) -> None:
        """Tear down every channel and remove the private Serve route.

        Active channels close before waiting briefly for in-flight opens.
        Transient transport failures are retried and leftovers raise
        AccessCleanupError. New opens, checks and Serve routes are refused once
        closed.
        """
        with self._close_lock:
            with self._cond:
                self._closed = True
            try:
                self.revoke_all()
            finally:
                drained_opens = self._wait_for(lambda: self._opening > 0)
                self._retry(self._drain_once, "Jump-host cleanup")
                self._retry(self._disable_once, "Tailscale Serve disable")
            with self._cond:
                incomplete = (
                    not drained_opens
                    or bool(self._pending)
                    or bool(self._closing)
                    or bool(self._opening)
                    or self._serve_transport is not None
                )
            if incomplete:
                raise AccessCleanupError("Private access cleanup incomplete")

    def verify(self, headers: object, *, peer: str, surface: str = "owner") -> str:
        return self.boundary.verify(headers, peer=peer, surface=surface)

    def _verified_owner(self, owner: object) -> str:
        if not self.boundary.matches(owner):
            raise AccessDenied("Wrong owner identity")
        return self.boundary.owner_login

    def _live(self, number: int, session: str) -> bool:
        engine = self._engine
        if engine is None:
            return False
        try:
            task = engine.get(number)
        except TaskNotFound:
            return False
        return task.state in ACTIVE_STATES and task.session_id == session

    def _attempt_close(self, connection: str) -> None:
        with self._cond:
            if connection not in self._pending or connection in self._closing:
                return
            self._closing.add(connection)
        try:
            self._jump.close(connection)
        except Exception:
            _log.warning("Jump-host cleanup failed; will retry")
            with self._cond:
                self._closing.discard(connection)
                self._pending.add(connection)
                self._cond.notify_all()
            return
        with self._cond:
            self._closing.discard(connection)
            self._pending.discard(connection)
            self._cond.notify_all()

    def _retire(self, predicate: Callable[[_Active], bool]) -> None:
        with self._lock:
            connections: list[str] = []
            for connection, active in list(self._active.items()):
                if predicate(active):
                    self._active.pop(connection)
                    self._pending.add(connection)
                    connections.append(connection)
        for connection in connections:
            self._attempt_close(connection)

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
        return self._open(owner, number=number, session=session, request=request)

    def open_verified(
        self,
        owner: object,
        *,
        number: int,
        session: str,
        request: AccessRequest,
    ) -> AccessGrant:
        return self._open(
            self._verified_owner(owner),
            number=number,
            session=session,
            request=request,
        )

    def _register(
        self,
        owner: str,
        connection: str,
        number: int,
        session: str,
        request: AccessRequest,
    ) -> str | None:
        with self._lock:
            if (
                type(connection) is not str
                or _CONNECTION_ID.fullmatch(connection) is None
            ):
                reason = "Invalid jump-host connection"
            elif self._closed:
                reason = "Access is closed"
            elif not self._live(number, session):
                reason = "Session is not active"
            elif connection in self._active or connection in self._pending:
                self._active.pop(connection, None)
                reason = "Duplicate jump-host connection"
            else:
                self._active[connection] = _Active(
                    connection=connection,
                    owner=owner,
                    number=number,
                    session=session,
                    kind=request.kind,
                    port=request.port,
                )
                return None
            self._pending.add(connection)
            return reason

    def _open(
        self, owner: str, *, number: int, session: str, request: AccessRequest
    ) -> AccessGrant:
        if type(request) is not AccessRequest or not _valid_session(number, session):
            raise AccessDenied("Invalid session access request")
        with self._lock:
            if self._closed:
                raise AccessDenied("Access is closed")
            if not self._live(number, session):
                raise AccessDenied("Session is not active")
            if self._active_or_pending() + self._opening >= MAX_ACTIVE_FORWARDS:
                raise AccessDenied("Too many active forwards")
            self._opening += 1
        connection: str | None = None
        reason: str | None = None
        try:
            connection = self._jump.open(number, session, request)
            reason = self._register(owner, connection, number, session, request)
            if reason is None:
                return AccessGrant(connection, request.kind, request.port)
        except BaseException:
            self._discard_open(connection)
            raise
        finally:
            with self._cond:
                self._opening -= 1
                self._cond.notify_all()
        self._discard_open(connection)
        raise AccessDenied(reason)

    def _discard_open(self, connection: str | None) -> None:
        if connection is None:
            return
        with self._lock:
            self._active.pop(connection, None)
            self._pending.add(connection)
        self._attempt_close(connection)

    def _active_or_pending(self) -> int:
        return len(self._active) + len(self._pending)

    def _claimed_active(
        self, owner: str, number: int, session: str, connection: str
    ) -> _Active | None:
        if not _valid_connection(number, session, connection):
            raise AccessDenied("Connection is not active")
        active = self._active.get(connection)
        if active is None:
            return None
        if (
            active.owner != owner
            or active.number != number
            or active.session != session
        ):
            raise AccessDenied("Connection is not active")
        return active

    def _check(self, owner: str, *, number: int, session: str, connection: str) -> None:
        with self._lock:
            if self._closed:
                raise AccessDenied("Access is closed")
            if self._claimed_active(owner, number, session, connection) is None:
                raise AccessDenied("Connection is not active")
            if self._live(number, session):
                return
            self._active.pop(connection, None)
            self._pending.add(connection)
        self._attempt_close(connection)
        raise AccessDenied("Session is not active")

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
        owner = self.verify(headers, peer=peer, surface=surface)
        self._check(owner, number=number, session=session, connection=connection)

    def check_verified(
        self, owner: object, *, number: int, session: str, connection: str
    ) -> None:
        self._check(
            self._verified_owner(owner),
            number=number,
            session=session,
            connection=connection,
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
        owner = self.verify(headers, peer=peer, surface=surface)
        self._disconnect(owner, number=number, session=session, connection=connection)

    def disconnect_verified(
        self, owner: object, *, number: int, session: str, connection: str
    ) -> None:
        self._disconnect(
            self._verified_owner(owner),
            number=number,
            session=session,
            connection=connection,
        )

    def _disconnect(
        self, owner: str, *, number: int, session: str, connection: str
    ) -> None:
        if not _valid_connection(number, session, connection):
            raise AccessDenied("Connection is not active")
        with self._lock:
            if self._closed:
                return
            if self._claimed_active(owner, number, session, connection) is None:
                return
            self._active.pop(connection, None)
            self._pending.add(connection)
        self._attempt_close(connection)

    def revoke_task(self, number: int) -> None:
        self._retire(lambda active: active.number == number)

    def revoke_all(self) -> None:
        self._retire(lambda _: True)

    def reap(self) -> None:
        with self._lock:
            if not self._active and not self._pending:
                return
            pending = list(self._pending)
        for connection in pending:
            self._attempt_close(connection)
        self._retire(lambda active: not self._live(active.number, active.session))

    def active_connections(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._active)

    def pending_closures(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._pending)


def cancel_task(engine: TaskEngine, access: PrivateAccess | None, number: int) -> Task:
    """Every owner surface must also close the task's live connections."""
    task = engine.cancel(number)
    if access is not None:
        access.revoke_task(number)
    return task
