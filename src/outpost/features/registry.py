"""Cloud egress policy and persistent core storage for the first deployment.

The core owns the only durable copy of task state, mirrors, artifacts and the
gateway identity. Workers resolve names through the core, fetch registry
content only through the core's allowlist and call only the pinned model route
for owner-approved models.
"""

import os
import re
import socket
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from ipaddress import IPv4Address, IPv4Network, ip_address
from pathlib import Path
from typing import cast
from urllib.parse import SplitResult, urljoin, urlsplit

from outpost.features.identity import (
    DEFAULT_IDENTITY_DAYS,
    GatewayIdentity,
    IdentityDenied,
    has_identity_backup,
    open_gateway_identity,
    rotate_gateway_identity,
)
from outpost.kernel.compute import PRIVATE_NETWORKS
from outpost.kernel.layout import (
    DATABASE,
    GATEWAY,
    INITIALIZED,
    MIRRORS,
    work_glob,
)
from outpost.kernel.routes import task_path
from outpost.kernel.tasks import MAX_INT32, within
from outpost.kernel.validation import (
    GCP_NAME,
    GCP_NAME_ID,
    GCP_PROJECT,
    GCP_REGION,
    GCP_ZONE,
    SESSION_ID,
    SESSION_PATTERN,
    TASK_NUMBER_PATTERN,
    pin_text,
    pins_match,
    slug_text,
)
from outpost.private import (
    create_private_file,
    ensure_private_directory,
    private_directory_for_write,
    private_regular,
    private_regular_info,
    sync_directory,
)

_HOST = re.compile(rf"{GCP_NAME_ID}(?:\.{GCP_NAME_ID})+")
_MODEL_ROUTE = re.compile(
    task_path(
        rf"(?P<number>{TASK_NUMBER_PATTERN})",
        rf"(?P<session>{SESSION_PATTERN})",
        "model",
    )
)
_MAX_URL = 4096
_MAX_REDIRECTS = 5
MAX_DOWNLOAD_BYTES = 64 << 20
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

# Hosts permitted for pinned image and devcontainer feature downloads.
# Update only with policy evidence; the cloud canary verifies live redirects.
DEFAULT_REGISTRIES = frozenset(
    {
        "auth.docker.io",
        "ghcr.io",
        "mcr.microsoft.com",
        "pkg-containers.githubusercontent.com",
        "production.cloudflare.docker.com",
        "registry-1.docker.io",
    }
)


class CloudDenied(Exception):
    """Refuse this cloud network or storage operation with fixed text."""


@dataclass(frozen=True)
class NetworkPlan:
    """Dedicated project network with a private worker listener on the core."""

    project: str
    region: str = "us-central1"
    zone: str = "us-central1-a"
    network: str = "outpost"
    core_subnet: str = "outpost-core"
    worker_subnet: str = "outpost-workers"
    core_cidr: IPv4Network = IPv4Network("10.42.0.0/24")
    worker_cidr: IPv4Network = IPv4Network("10.42.1.0/24")
    core_address: IPv4Address = IPv4Address("10.42.0.2")
    resolver: IPv4Address = IPv4Address("10.42.0.2")
    gateway_port: int = 8443

    def __post_init__(self) -> None:
        self._validate_names()
        self._validate_addresses()

    def _validate_names(self) -> None:
        if type(self.project) is not str or not GCP_PROJECT.fullmatch(self.project):
            raise CloudDenied("Invalid project name")
        if (
            type(self.region) is not str
            or type(self.zone) is not str
            or not GCP_REGION.fullmatch(self.region)
            or not GCP_ZONE.fullmatch(self.zone)
            or not self.zone.startswith(self.region + "-")
        ):
            raise CloudDenied("Invalid region or zone")
        for name, label in (
            (self.network, "network"),
            (self.core_subnet, "core subnet"),
            (self.worker_subnet, "worker subnet"),
        ):
            if (
                type(name) is not str
                or not GCP_NAME.fullmatch(name)
                or name == "default"
            ):
                raise CloudDenied(f"Invalid {label}")
        if self.core_subnet == self.worker_subnet:
            raise CloudDenied("Core and worker subnets must differ")

    def _validate_addresses(self) -> None:
        if (
            type(self.core_cidr) is not IPv4Network
            or type(self.worker_cidr) is not IPv4Network
            or type(self.core_address) is not IPv4Address
            or type(self.resolver) is not IPv4Address
        ):
            raise CloudDenied("Invalid network address type")
        for cidr in (self.core_cidr, self.worker_cidr):
            if not any(cidr.subnet_of(private) for private in PRIVATE_NETWORKS):
                raise CloudDenied("Subnets must use RFC 1918 addresses")
        if self.core_cidr.overlaps(self.worker_cidr):
            raise CloudDenied("Core and worker subnets must not overlap")
        if self.core_cidr.prefixlen > 29 or self.worker_cidr.prefixlen > 29:
            raise CloudDenied("Subnets must have room for reserved addresses")
        reserved = {
            self.core_cidr.network_address,
            self.core_cidr.network_address + 1,
            self.core_cidr.broadcast_address - 1,
            self.core_cidr.broadcast_address,
        }
        if self.resolver != self.core_address:
            raise CloudDenied("Resolver must run on the core address")
        if (
            not any(self.core_address in private for private in PRIVATE_NETWORKS)
            or self.core_address not in self.core_cidr
            or self.core_address in reserved
        ):
            raise CloudDenied(
                "Core address and resolver must use usable private core addresses"
            )
        if type(self.gateway_port) is not int or not 1024 <= self.gateway_port <= 65535:
            raise CloudDenied("Invalid gateway port")

    @property
    def worker_listener(self) -> tuple[str, int]:
        return str(self.core_address), self.gateway_port

    @property
    def worker_authority(self) -> str:
        host, port = self.worker_listener
        return f"{host}:{port}"


def _pin(value: object) -> str:
    pin = pin_text(value)
    if pin is None:
        raise CloudDenied("Invalid gateway pin")
    return pin


def _verify_pin(expected: str, presented: object) -> None:
    if not pins_match(expected, presented):
        raise CloudDenied("Untrusted gateway pin")


def _is_numeric_host(value: str) -> bool:
    try:
        ip_address(value)
    except ValueError:
        try:
            socket.inet_aton(value)
        except (OSError, ValueError):
            return False
    return True


def _host(value: object) -> str:
    if type(value) is not str or _is_numeric_host(value):
        raise CloudDenied("Host must be a host name, not an IP address")
    if not _HOST.fullmatch(value):
        raise CloudDenied("Invalid host name")
    return value


def _model(value: object) -> str:
    model = slug_text(value)
    if model is None:
        raise CloudDenied("Invalid model name")
    return model


def _values(
    values: object, parse: Callable[[object], str], label: str
) -> frozenset[str]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise CloudDenied(f"Invalid {label} list")
    try:
        return frozenset(parse(value) for value in cast(Iterable[object], values))
    except TypeError:
        raise CloudDenied(f"Invalid {label} list") from None


def _work_directories(root: Path) -> list[Path]:
    try:
        return list(root.glob(work_glob(DATABASE)))
    except OSError:
        raise CloudDenied(
            "Core artifact storage must be an owner-only directory"
        ) from None


def _mirrors_have_content(root: Path) -> bool:
    try:
        return next((root / MIRRORS).iterdir(), None) is not None
    except FileNotFoundError:
        return False
    except OSError:
        raise CloudDenied(
            "Core mirror storage must be an owner-only directory"
        ) from None


@dataclass(frozen=True)
class _StorageState:
    database: bool
    database_empty: bool
    work: tuple[Path, ...]
    mirrors: bool
    gateway: bool
    marker: bool


def _marker_present(root: Path) -> bool:
    marker = root / INITIALIZED
    try:
        private_regular(marker)
    except FileNotFoundError:
        return False
    except OSError:
        raise CloudDenied(
            "Core bootstrap marker must be a private regular file"
        ) from None
    return True


def _storage_state(root: Path) -> _StorageState:
    database = root / DATABASE
    present = False
    empty = False
    try:
        info = private_regular_info(database, writable=True)
    except FileNotFoundError:
        pass
    except OSError:
        raise CloudDenied("Core database must be a private regular file") from None
    else:
        present = True
        empty = info.st_size == 0
    work = tuple(_work_directories(root))
    for path in work:
        if not private_directory_for_write(path):
            raise CloudDenied("Core artifact storage must be an owner-only directory")
    return _StorageState(
        database=present,
        database_empty=empty,
        work=work,
        mirrors=_mirrors_have_content(root),
        gateway=_gateway_present(root),
        marker=_marker_present(root),
    )


def _has_durable_facts(state: _StorageState) -> bool:
    return bool(
        state.work
        or state.mirrors
        or state.gateway
        or state.marker
        or (state.database and not state.database_empty)
    )


def _has_durable_state(root: Path) -> bool:
    return _has_durable_facts(_storage_state(root))


def _open_identity(root: Path) -> GatewayIdentity:
    folder = root / GATEWAY
    return _cloud_identity(
        lambda: open_gateway_identity(folder, required=lambda: _has_durable_state(root))
    )


def _gateway_present(root: Path) -> bool:
    folder = root / GATEWAY
    try:
        folder.lstat()
        return True
    except FileNotFoundError:
        pass
    except OSError:
        return True
    try:
        return has_identity_backup(folder)
    except IdentityDenied:
        return True


def _database_error(state: _StorageState, *, require_database: bool) -> str | None:
    if not state.database:
        if require_database or _has_durable_facts(state):
            return "Core database is missing from existing core storage"
        return None
    if state.database_empty and (state.work or state.mirrors):
        return "Core database is empty beside existing core data"
    return None


def _check_database(root: Path) -> None:
    error = _database_error(_storage_state(root), require_database=False)
    if error is not None:
        raise CloudDenied(error)


def _private_directory(path: Path, error: str, *, create: bool) -> None:
    if not ensure_private_directory(path, create=create):
        raise CloudDenied(error)


def _ensure_private_file(
    path: Path,
    *,
    validate: Callable[[Path], None],
    create_error: str,
    persist_error: str,
    invalid_error: str,
) -> None:
    try:
        created = create_private_file(path)
    except OSError:
        raise CloudDenied(create_error) from None
    if not created:
        try:
            validate(path)
        except OSError:
            raise CloudDenied(invalid_error) from None
        return
    try:
        sync_directory(path.parent)
    except OSError:
        raise CloudDenied(persist_error) from None


def _ensure_database(database: Path) -> None:
    _ensure_private_file(
        database,
        validate=lambda path: private_regular(path, writable=True),
        create_error="Cannot create core database",
        persist_error="Cannot persist core database",
        invalid_error="Core database must be a private regular file",
    )


def _ensure_marker(root: Path) -> None:
    _ensure_private_file(
        root / INITIALIZED,
        validate=private_regular,
        create_error="Cannot create core bootstrap marker",
        persist_error="Cannot persist core bootstrap marker",
        invalid_error="Core bootstrap marker must be a private regular file",
    )


def _cloud_identity(operation: Callable[[], GatewayIdentity]) -> GatewayIdentity:
    try:
        return operation()
    except IdentityDenied as error:
        raise CloudDenied(str(error)) from None


@dataclass(frozen=True)
class CoreStorage:
    """Owner-only persistent layout for one core's durable files."""

    root: Path
    database: Path
    mirrors: Path
    gateway: Path
    identity: GatewayIdentity
    require_mount: bool = False

    @classmethod
    def _layout(
        cls, root: Path, *, require_mount: bool, recovery: bool = False
    ) -> tuple[Path, Path, Path, Path]:
        if require_mount and not os.path.ismount(root):
            raise CloudDenied("Core storage must be a mounted persistent disk")
        _private_directory(
            root,
            "Core storage must be an owner-only directory",
            create=not recovery,
        )
        resolved = root.resolve()
        if recovery:
            error = _database_error(_storage_state(resolved), require_database=True)
            if error is not None:
                raise CloudDenied(error)
        else:
            _check_database(resolved)
        mirrors = resolved / MIRRORS
        _private_directory(
            mirrors,
            "Core mirror storage must be an owner-only directory",
            create=True,
        )
        return resolved, resolved / DATABASE, mirrors, resolved / GATEWAY

    @classmethod
    def open(cls, root: Path, *, require_mount: bool = False) -> "CoreStorage":
        resolved, database, mirrors, gateway = cls._layout(
            root, require_mount=require_mount
        )
        _ensure_database(database)
        identity = _open_identity(resolved)
        _ensure_marker(resolved)
        return cls(
            resolved,
            database,
            mirrors,
            gateway,
            identity,
            require_mount=require_mount,
        )

    @classmethod
    def rotate(
        cls,
        root: Path,
        *,
        days: int = DEFAULT_IDENTITY_DAYS,
        require_mount: bool = False,
    ) -> "CoreStorage":
        """Explicitly replace the gateway identity even when the old one is unusable."""
        resolved, database, mirrors, gateway = cls._layout(
            root, require_mount=require_mount, recovery=True
        )
        identity = _cloud_identity(lambda: rotate_gateway_identity(gateway, days=days))
        _ensure_marker(resolved)
        return cls(
            resolved,
            database,
            mirrors,
            gateway,
            identity,
            require_mount=require_mount,
        )

    def rotate_identity(self, *, days: int = DEFAULT_IDENTITY_DAYS) -> "CoreStorage":
        """Explicitly replace the gateway identity and return updated storage."""
        return type(self).rotate(self.root, days=days, require_mount=self.require_mount)


@dataclass(frozen=True)
class Reply:
    """One registry response; fetch stops at the supplied byte cap."""

    status: int
    location: str | None = field(default=None, repr=False)
    body: bytes = field(default=b"", repr=False)
    complete: bool = True


@dataclass(frozen=True)
class Download:
    """The final allowlisted URL and its verified body."""

    url: str = field(repr=False)
    data: bytes = field(repr=False)


def _url_text(url: object, error: str) -> str:
    if (
        type(url) is not str
        or not url
        or len(url) > _MAX_URL
        or any(ord(char) < 0x20 or ord(char) == 0x7F or char in "\\ " for char in url)
    ):
        raise CloudDenied(error)
    return url


def _https_parts(url: object, error: str) -> tuple[str, SplitResult]:
    checked = _url_text(url, error)
    if not checked.startswith("https://"):
        raise CloudDenied(error)
    try:
        parts = urlsplit(checked)
    except ValueError:
        raise CloudDenied(error) from None
    if (
        parts.scheme != "https"
        or parts.username is not None
        or parts.password is not None
        or "#" in checked
    ):
        raise CloudDenied(error)
    return checked, parts


def _valid_reply(reply: object, remaining: int) -> Reply:
    if (
        type(reply) is not Reply
        or type(reply.status) is not int
        or type(reply.body) is not bytes
        or type(reply.complete) is not bool
    ):
        raise CloudDenied("Invalid registry reply")
    if not reply.complete:
        raise CloudDenied("Incomplete registry reply")
    if len(reply.body) > remaining:
        raise CloudDenied("Registry reply is too large")
    return reply


class CloudPolicy:
    """Only approved names, downloads and pinned model requests are allowed."""

    def __init__(
        self,
        network: NetworkPlan,
        pin: str,
        models: Iterable[str],
        *,
        registries: Iterable[str] = DEFAULT_REGISTRIES,
        max_download_bytes: int = MAX_DOWNLOAD_BYTES,
    ) -> None:
        if type(network) is not NetworkPlan:
            raise CloudDenied("Invalid network plan")
        if type(max_download_bytes) is not int or not within(
            max_download_bytes, 1, MAX_INT32
        ):
            raise CloudDenied("Invalid download size limit")
        self.network = network
        self.pin = _pin(pin)
        self.models = _values(models, _model, "model")
        self.registries = _values(registries, _host, "registry")
        self.max_download_bytes = max_download_bytes

    def verify_pin(self, presented: object) -> None:
        _verify_pin(self.pin, presented)

    def resolve(self, name: str, *, via: IPv4Address) -> str:
        if type(via) is not IPv4Address or via != self.network.resolver:
            raise CloudDenied("Name resolution must use the core resolver")
        host = _host(name)
        if host not in self.registries:
            raise CloudDenied("Name is not approved")
        return host

    def model_route(self, number: int, session: str, model: str) -> str:
        if type(number) is not int or not within(number, 1, MAX_INT32):
            raise CloudDenied("Invalid task number")
        if type(session) is not str or not SESSION_ID.fullmatch(session):
            raise CloudDenied("Invalid session id")
        chosen = _model(model)
        if chosen not in self.models:
            raise CloudDenied("Model is not approved")
        host = str(self.network.core_address)
        return (
            f"https://{host}:{self.network.gateway_port}"
            f"{task_path(number, session, 'model')}"
        )

    def authorize_model(self, method: str, url: str, *, pin: object, model: str) -> str:
        self.verify_pin(pin)
        if type(method) is not str or method != "POST":
            raise CloudDenied("Only an approved model POST is allowed")
        checked, parts = _https_parts(url, "Invalid model URL")
        if parts.query or parts.netloc != self.network.worker_authority:
            raise CloudDenied("Model request must use the private core listener")
        match = _MODEL_ROUTE.fullmatch(parts.path)
        if match is None:
            raise CloudDenied("Model request path is not allowed")
        expected = self.model_route(
            int(match.group("number")), match.group("session"), model
        )
        if checked != expected:
            raise CloudDenied("Model request is not the approved route")
        return expected

    def registry_request(self, method: str, url: str) -> str:
        if type(method) is not str or method not in ("GET", "HEAD"):
            raise CloudDenied("Only registry downloads are allowed")
        _, parts = _https_parts(url, "Invalid registry URL")
        try:
            port = parts.port
        except ValueError:
            raise CloudDenied("Invalid registry URL") from None
        hostname = parts.hostname
        if (
            hostname is None
            or hostname not in self.registries
            or parts.netloc not in (hostname, f"{hostname}:443")
            or port not in (None, 443)
        ):
            raise CloudDenied("Registry endpoint is not approved")
        query = f"?{parts.query}" if parts.query else ""
        return f"https://{hostname}{parts.path}{query}"

    def request(
        self,
        method: str,
        url: str,
        fetch: Callable[[str, str, int], Reply],
    ) -> Download:
        """Follow allowlisted redirects for GET or HEAD; fetch gets the read cap."""
        if type(method) is not str or method not in ("GET", "HEAD"):
            raise CloudDenied("Only registry downloads are allowed")
        current = self.registry_request(method, url)
        seen = {current}
        redirects = 0
        remaining = self.max_download_bytes
        while True:
            reply = _valid_reply(fetch(method, current, remaining + 1), remaining)
            remaining -= len(reply.body)
            if reply.status == 200:
                return Download(current, reply.body)
            if reply.status in _REDIRECT_STATUSES:
                if redirects >= _MAX_REDIRECTS:
                    raise CloudDenied("Too many registry redirects")
                if type(reply.location) is not str or not reply.location.strip():
                    raise CloudDenied("Registry redirect has no location")
                try:
                    target = urljoin(current, reply.location)
                except ValueError:
                    raise CloudDenied("Invalid registry redirect") from None
                following = self.registry_request(method, target)
                if following in seen:
                    raise CloudDenied("Registry redirect loop")
                seen.add(following)
                redirects += 1
                current = following
                continue
            raise CloudDenied("Registry request failed")

    def download(self, url: str, fetch: Callable[[str, str, int], Reply]) -> Download:
        """GET one allowlisted registry download, following safe redirects."""
        return self.request("GET", url, fetch)
