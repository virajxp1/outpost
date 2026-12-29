"""Download files from the public npm registry, each pinned by its SHA-512.

The caller names a package, never an address. The registry, the network and the
name service are not trusted: a file counts only after its hash matches.
"""

import os
import re
import socket
import ssl
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from hashlib import sha512
from http.client import HTTPException, HTTPResponse, HTTPSConnection
from ipaddress import IPv6Address, IPv6Network, ip_address
from queue import Empty, SimpleQueue
from threading import Lock, Thread, Timer
from time import monotonic, sleep
from typing import BinaryIO

from outpost.adapters.git import shown

HOST = "registry.npmjs.org"
_CHUNK = 64 << 10
_STALL_SECONDS = 20
_CONNECT_SECONDS = 5
_TRIES = 3
_BUSY = (408, 429)
_PART = r"[A-Za-z0-9][A-Za-z0-9._~-]*"
NAME = rf"(?:@{_PART}/)?{_PART}"
_NAME = re.compile(NAME)
_RESERVED = ("node_modules", "favicon.ico")
_NUMBER = r"(?:0|[1-9][0-9]{0,15})"
_VERSION = re.compile(
    rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
DIGEST = re.compile(r"[0-9a-f]{128}")
_UNICAST = IPv6Network("2000::/3")
# Inside that block, but for tunnels, special uses or documentation.
_SPECIAL = tuple(map(IPv6Network, ("2001::/23", "2002::/16", "3fff::/20")))


class PackageRefused(Exception):
    """The lockfile or a file breaks a rule. The text is safe to show the owner."""

    def __init__(self, reason: str, name: str | None = None) -> None:
        where = "" if name is None else f'"{shown(name)}": '
        super().__init__(f"Dependencies refused: {where}{reason}")


class PackageTooLarge(PackageRefused):
    """The registry states a size above the limit."""


class PackagesUnavailable(OSError):
    """Nothing is wrong with the task. A later try can work."""


@dataclass(frozen=True)
class Package:
    """One registry file. Its address follows from checked parts alone."""

    name: str
    version: str
    digest: str  # SHA-512 in lowercase hexadecimal.

    def __post_init__(self) -> None:
        if (
            len(self.name) > 214
            or not _NAME.fullmatch(self.name)
            or self.name.rsplit("/", 1)[-1].lower() in _RESERVED
        ):
            raise PackageRefused("the package name is not valid", self.name)
        if len(self.version) > 256 or not _VERSION.fullmatch(self.version):
            raise PackageRefused("the version is not valid", self.label)
        if not DIGEST.fullmatch(self.digest):
            raise PackageRefused("the hash is not valid", self.label)

    @property
    def label(self) -> str:
        return f"{self.name}@{self.version}"

    @property
    def path(self) -> str:
        return f"/{self.name}/-/{self.name.rsplit('/', 1)[-1]}-{self.version}.tgz"

    @property
    def url(self) -> str:
        return f"https://{HOST}{self.path}"


def is_public(text: str) -> bool:
    """Whether this is an ordinary internet address, never an internal one."""
    try:
        address = ip_address(text)
    except ValueError:
        return False
    if isinstance(address, IPv6Address):
        # Other blocks can carry an internal IPv4 address inside them.
        if address not in _UNICAST or any(address in block for block in _SPECIAL):
            return False
    return address.is_global and not address.is_multicast


def _look_up(host: str) -> list[str]:
    rows = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(row[4][0]) for row in rows))


def _dial(address: str, seconds: float) -> socket.socket:
    return socket.create_connection((address, 443), seconds)


@dataclass
class Registry:
    """How to reach the registry. Tests replace the parts around the checks."""

    resolve: Callable[[str], list[str]] = _look_up
    dial: Callable[[str, float], socket.socket] = _dial
    context: ssl.SSLContext = field(default_factory=ssl.create_default_context)
    pause: float = 1

    def _addresses(self, seconds: float) -> list[str]:
        """Look the name up once. The system call has no time limit of its own."""
        answers: SimpleQueue[list[str]] = SimpleQueue()

        def ask() -> None:
            try:
                answers.put(self.resolve(HOST))
            except OSError:
                answers.put([])

        Thread(target=ask, daemon=True).start()
        try:
            found = answers.get(timeout=seconds)
        except Empty:
            found = []
        if not found:
            raise PackagesUnavailable(f"Cannot find the address of {HOST}")
        if not all(map(is_public, found)):
            raise PackagesUnavailable(f"{HOST} has an internal address here")
        return found

    @contextmanager
    def connect(self, seconds: float) -> Generator["Connection"]:
        """Allow downloads until the time is up. Then end any that still runs."""
        deadline = monotonic() + seconds
        addresses = self._addresses(min(seconds, _STALL_SECONDS))
        client = _Client(self, addresses, deadline)
        timer = Timer(max(0, deadline - monotonic()), client.stop)
        timer.daemon = True
        timer.start()
        try:
            yield Connection(client, self.pause)
        finally:
            timer.cancel()
            client.close()
            client.release()


class _Client(HTTPSConnection):
    """Connect to checked addresses only, and never look the name up again."""

    def __init__(
        self, registry: Registry, addresses: list[str], deadline: float
    ) -> None:
        super().__init__(HOST, context=registry.context)
        self._registry = registry
        self._addresses = addresses
        self._deadline = deadline
        self._guard = Lock()
        self._handle: socket.socket | None = None
        self.stopped = False

    def _dial(self) -> socket.socket:
        for address in self._addresses:
            left = self._deadline - monotonic()
            if left <= 0:
                break
            with suppress(OSError):
                return self._registry.dial(address, min(left, _CONNECT_SECONDS))
        raise ConnectionError("No address answered in time")

    def connect(self) -> None:
        raw = self._dial()
        # Start the next try elsewhere, in case this address only half works.
        self._addresses = self._addresses[1:] + self._addresses[:1]
        try:
            raw.settimeout(_STALL_SECONDS)
            # A second handle can end the connection without touching TLS state.
            with self._guard:
                self._release()
                self._handle = socket.socket(fileno=os.dup(raw.fileno()))
                if self.stopped:
                    raise ConnectionError("Out of time")
            self.sock = self._registry.context.wrap_socket(raw, server_hostname=HOST)
        except BaseException:
            raw.close()
            raise

    @property
    def expired(self) -> bool:
        return self.stopped or monotonic() >= self._deadline

    def stop(self) -> None:
        with self._guard:
            self.stopped = True
            if self._handle is not None:
                with suppress(OSError):
                    self._handle.shutdown(socket.SHUT_RDWR)

    def _release(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None

    def release(self) -> None:
        """Not part of close, which http.client calls before it reads some replies."""
        with self._guard:
            self._release()


class Connection:
    def __init__(self, client: _Client, pause: float) -> None:
        self._client = client
        self._pause = pause

    def save(self, package: Package, target: BinaryIO, limit: int) -> int:
        """Write one file and return its size, or raise. Ignore the target then.

        A refusal ends this connection's use, because the reply was not read.
        """
        for attempt in range(_TRIES):
            sleep(self._pause * attempt)
            target.seek(0)
            target.truncate()
            try:
                return self._save(package, target, limit)
            except PackagesUnavailable:
                self._client.close()
                if self._client.expired:
                    raise PackagesUnavailable(
                        "Downloading the dependencies took too much time"
                    ) from None
                if attempt == _TRIES - 1:
                    raise
        raise AssertionError("unreachable")

    def _save(self, package: Package, target: BinaryIO, limit: int) -> int:
        size, seen = 0, sha512()
        for data in self._read(package, limit):
            size += len(data)
            seen.update(data)
            target.write(data)
        if seen.hexdigest() != package.digest:
            raise PackageRefused(
                "the file does not match its SHA-512 hash", package.label
            )
        return size

    def _read(self, package: Package, limit: int) -> Iterator[bytes]:
        """Yield at most limit bytes. Report every network fault as an outage."""
        try:
            self._client.request("GET", package.path, headers={"User-Agent": "outpost"})
            reply = self._client.getresponse()
            _check_status(reply, package)
            # Without a length http.client can read far past the limit in one call.
            if reply.chunked or reply.length is None:
                raise PackagesUnavailable(f"{HOST} did not state the size of a file")
            left = reply.length
            if left > limit:
                raise PackageTooLarge("the file is too large", package.label)
            while data := reply.read(_CHUNK):
                left -= len(data)
                yield data
            if left:
                raise PackagesUnavailable(f"{HOST} sent an incomplete file")
        except (OSError, HTTPException, ValueError) as error:
            if isinstance(error, PackagesUnavailable):
                raise
            raise PackagesUnavailable(f"Cannot download from {HOST}") from None


def _check_status(reply: HTTPResponse, package: Package) -> None:
    status = reply.status
    if status >= 500 or status in _BUSY:
        raise PackagesUnavailable(f"{HOST} answered HTTP {status}")
    if 300 <= status < 400:
        raise PackageRefused("the registry answered with a redirect", package.label)
    if status != 200:
        raise PackageRefused(f"the registry answered HTTP {status}", package.label)
