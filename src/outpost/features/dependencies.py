"""Give each task's worker the packages of its lockfiles, and nothing else."""

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from threading import BoundedSemaphore, Lock

from outpost.adapters.npm import (
    Package,
    PackageRefused,
    PackagesUnavailable,
    Registry,
)
from outpost.features.lockfile import read_lockfile, select_packages
from outpost.features.packages import PackageCache, TaskPackages

# A file can have 64 MiB, and a hostile worker can ask for many without reading any.
_READS = 4


@dataclass(frozen=True)
class PackageFile:
    data: bytes
    done: Callable[[], None]  # Call it once the bytes have left memory.


@dataclass
class _Held:
    packages: TaskPackages
    stack: ExitStack
    listing: dict[str, str]
    places: BoundedSemaphore = field(default_factory=lambda: BoundedSemaphore(_READS))


@dataclass
class Dependencies:
    cache: PackageCache
    folders: tuple[str, ...]
    registry: Registry = field(default_factory=Registry)
    _held: dict[str, _Held] = field(default_factory=dict[str, _Held], init=False)
    _loading: set[str] = field(default_factory=set[str], init=False)
    _lock: Lock = field(default_factory=Lock, init=False)

    def select(self, mirror: Path, base: str, first: str) -> list[Package]:
        """Read the lockfiles of the assigned commit. Contact nothing."""
        chosen: dict[str, Package] = {}
        for folder in self.folders:
            data = read_lockfile(mirror, base, folder, first=first)
            for package in select_packages(data):
                if chosen.setdefault(package.path, package) != package:
                    raise PackageRefused("one file has two hashes", package.label)
        return list(chosen.values())

    def listing(self, session: str) -> dict[str, str] | None:
        """Return what `hold` answered, for a worker that lost the reply."""
        held = self._held.get(session)
        return held.listing if held else None

    def hold(
        self, session: str, packages: list[Package], check: Callable[[], None]
    ) -> dict[str, str]:
        """Download the files and keep them until the session ends.

        Return the hash of each registry path. `check` raises once the session has
        ended, which also stops its download before the next file.
        """
        with self._lock:
            if session in self._loading:
                raise PackagesUnavailable("The dependencies are still downloading")
            # A worker that lost the reply asks again.
            ready = session in self._held
            if not ready:
                self._loading.add(session)
        try:
            if not ready:
                stack = ExitStack()
                held = self.cache.hold(packages, self.registry, check)
                listing = {package.path: package.digest for package in packages}
                self._held[session] = _Held(stack.enter_context(held), stack, listing)
            check()
        except BaseException:
            self.release(session)
            raise
        finally:
            if not ready:
                self._loading.discard(session)
        return {package.path: package.digest for package in packages}

    def read(self, session: str, digest: str) -> PackageFile:
        """Answer the same for a file of another task and one that does not exist."""
        held = self._held.get(session)
        if held is None:  # The core has restarted, or the worker has not asked yet.
            raise PackagesUnavailable("The dependencies are not ready")
        if not held.places.acquire(blocking=False):
            raise PackagesUnavailable("Too many files are being read at once")
        try:
            return PackageFile(held.packages.read(digest), held.places.release)
        except BaseException:
            held.places.release()
            raise

    def release(self, session: str) -> None:
        held = self._held.pop(session, None)
        if held is not None:
            held.stack.close()
