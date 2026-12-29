"""A cache of npm files, named by hash and shared by the tasks of this machine.

Each user of the cache holds one lease: a locked file that lists the hashes it
needs and reserves a task's full share of the space. The operating system drops
the lock when a process ends, so a crash cannot keep files or space.
"""

import fcntl
import os
from collections.abc import Callable, Collection, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha512
from pathlib import Path
from uuid import uuid4

from outpost.adapters.npm import (
    DIGEST,
    Package,
    PackageRefused,
    PackagesUnavailable,
    PackageTooLarge,
    Registry,
)
from outpost.kernel.validation import SESSION_ID
from outpost.private import ensure_private_directory, private_read


@dataclass(frozen=True)
class Limits:
    packages: int = 3000
    file_bytes: int = 64 << 20
    task_bytes: int = 1 << 30
    cache_bytes: int = 2 << 30
    seconds: float = 600


@dataclass(frozen=True)
class TaskPackages:
    """The files of one task. It cannot reach any other file in the cache."""

    packages: tuple[Package, ...]
    _cache: "PackageCache"
    _listed: set[str]

    def read(self, digest: str) -> bytes:
        """Return the exact bytes that match this hash now."""
        if digest not in self._listed:
            raise PackageRefused("the hash is not on this task's list")
        data = self._cache.load(digest)
        if data is None:
            raise PackagesUnavailable("A cached dependency is missing or damaged")
        return data


class PackageCache:
    def __init__(self, root: Path, limits: Limits | None = None) -> None:
        self._limits = limits or Limits()
        self._root = root
        self._files = root / "files"
        self._leases = root / "leases"
        for folder in (root, self._files, self._leases):
            if not ensure_private_directory(folder):
                raise PermissionError("Expected a private package cache")

    @contextmanager
    def hold(
        self,
        packages: Collection[Package],
        registry: Registry,
        check: Callable[[], None] = lambda: None,
    ) -> Generator[TaskPackages]:
        """Download what is missing, then keep every file until the block ends.

        `check` runs before each download and can raise to stop the rest.
        """
        wanted = {package.digest: package for package in packages}
        if len(packages) > self._limits.packages:
            raise PackageRefused(
                f"a task may use at most {self._limits.packages} packages"
            )
        with self._lease(wanted) as part:
            self._fill(wanted, part, registry, check)
            listed = set(wanted)
            try:
                yield TaskPackages(tuple(packages), self, listed)
            finally:
                listed.clear()  # The files may go once the lease ends.

    @contextmanager
    def _locked(self) -> Generator[None]:
        """Serialize changes to the folders. Never wait for the network inside."""
        fd = _open(self._root / "lock", os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    @contextmanager
    def _lease(self, wanted: Collection[str]) -> Generator[Path]:
        """Yield a path for the one file this user may be downloading."""
        lease = self._leases / uuid4().hex
        part = lease.with_suffix(".part")
        with self._locked():
            self._make_room(wanted)
            fd = _open(lease, os.O_CREAT | os.O_EXCL)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with os.fdopen(os.dup(fd), "w") as file:
                    file.write("\n".join(wanted))
            except BaseException:
                lease.unlink()
                os.close(fd)
                raise
        try:
            yield part
        finally:
            # A lease that outlives its part file lets the next user remove both.
            try:
                part.unlink(missing_ok=True)
                lease.unlink(missing_ok=True)
            finally:
                os.close(fd)

    def _live(self) -> list[set[str]]:
        """Read the leases of running users and remove those of dead ones."""
        live: list[set[str]] = []
        for lease in self._leases.iterdir():
            if not SESSION_ID.fullmatch(lease.name):
                continue
            try:
                fd = _open(lease)
            except FileNotFoundError:
                continue  # Its user has just finished.
            with os.fdopen(fd) as file:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    live.append(set(file.read().split()))
                    continue
                lease.with_suffix(".part").unlink(missing_ok=True)
                lease.unlink(missing_ok=True)
        return live

    def _make_room(self, wanted: Collection[str]) -> None:
        """Reserve a full share for this task. Remove the oldest unused files."""
        live = self._live()
        found: dict[str, os.stat_result] = {}
        with os.scandir(self._files) as rows:
            for row in rows:
                if not DIGEST.fullmatch(row.name):
                    continue
                info = row.stat(follow_symlinks=False)
                if info.st_size > self._limits.file_bytes:
                    os.unlink(row.path)  # Damaged, since no such file is stored.
                else:
                    found[row.name] = info

        # A list can cover more than a share: other tasks store files from it too.
        def reserved(digests: Collection[str]) -> int:
            size = sum(found[name].st_size for name in digests if name in found)
            return max(self._limits.task_bytes, size)

        spare = self._limits.cache_bytes - sum(map(reserved, [wanted, *live]))
        if spare < 0:
            raise PackagesUnavailable("Other tasks use all of the package cache")
        used = set(wanted).union(*live)
        idle = [digest for digest in found if digest not in used]
        for digest in sorted(idle, key=lambda name: -found[name].st_mtime_ns):
            spare -= found[digest].st_size
            if spare < 0:
                (self._files / digest).unlink(missing_ok=True)

    def _too_much(self) -> PackageRefused:
        limit = self._limits.task_bytes >> 20
        return PackageRefused(f"the packages exceed {limit} MiB in total")

    def load(self, digest: str, *, drop: bool = False) -> bytes | None:
        """Return bytes that match the hash, or None if the file cannot be used."""
        data = self._load(digest)
        if data is None:
            # Another user may have replaced the file during the read. Nobody can
            # while this holds the lock.
            with self._locked():
                data = self._load(digest)
                if data is None and drop:
                    (self._files / digest).unlink(missing_ok=True)
        return data

    def _load(self, digest: str) -> bytes | None:
        try:
            data = private_read(self._files / digest, self._limits.file_bytes)
        except (FileNotFoundError, PermissionError):  # Also a file that is too large.
            return None
        return data if sha512(data).hexdigest() == digest else None

    def _fill(
        self,
        wanted: dict[str, Package],
        part: Path,
        registry: Registry,
        check: Callable[[], None],
    ) -> None:
        left = self._limits.task_bytes
        missing: list[Package] = []
        for digest, package in wanted.items():
            data = self.load(digest, drop=True)
            if data is None:
                missing.append(package)
            else:
                os.utime(self._files / digest)  # Mark it as used.
                left -= len(data)
        if left < 0:
            raise self._too_much()
        if not missing:
            return
        with registry.connect(self._limits.seconds) as connection:
            waiting = {package.digest for package in missing}
            for package in missing:
                check()
                waiting.remove(package.digest)
                limit = min(left, self._limits.file_bytes)
                with os.fdopen(_open(part, os.O_CREAT | os.O_EXCL), "wb") as file:
                    try:
                        left -= connection.save(package, file, limit)
                    except PackageTooLarge:
                        if limit < self._limits.file_bytes:
                            raise self._too_much() from None
                        raise
                # A crash can still damage it. Every use checks the hash again.
                with self._locked():
                    if self._stored(waiting) > left:
                        raise self._too_much()
                    part.replace(self._files / package.digest)

    def _stored(self, digests: set[str]) -> int:
        """Return the size of those that other tasks have stored meanwhile."""
        present = digests.intersection(os.listdir(self._files))
        return sum((self._files / digest).lstat().st_size for digest in present)


def _open(path: Path, flags: int = 0) -> int:
    return os.open(path, os.O_RDWR | os.O_NOFOLLOW | flags, 0o600)
