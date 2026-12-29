"""Give each task's worker the packages of its lockfiles, and nothing else."""

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock

from outpost.adapters.npm import Package, PackageRefused, Registry
from outpost.features.lockfile import read_lockfile, select_packages
from outpost.features.packages import PackageCache, TaskPackages


@dataclass
class Dependencies:
    cache: PackageCache
    folders: tuple[str, ...]
    registry: Registry = field(default_factory=Registry)
    _held: dict[str, tuple[TaskPackages, ExitStack]] = field(
        default_factory=dict[str, tuple[TaskPackages, ExitStack]], init=False
    )
    _busy: Lock = field(default_factory=Lock, init=False)

    def select(self, mirror: Path, base: str, first: str) -> list[Package]:
        """Read the lockfiles of the assigned commit. Contact nothing."""
        chosen: dict[str, Package] = {}
        for folder in self.folders:
            data = read_lockfile(mirror, base, folder, first=first)
            for package in select_packages(data):
                if chosen.setdefault(package.path, package) != package:
                    raise PackageRefused("one file has two hashes", package.label)
        return list(chosen.values())

    def hold(
        self, session: str, packages: list[Package], check: Callable[[], None]
    ) -> dict[str, str]:
        """Download the files and keep them until the session ends.

        Return the hash of each registry path. `check` raises once the session has
        ended, which can happen during the download.
        """
        with self._busy:  # A worker that lost the reply asks again.
            if session not in self._held:
                stack = ExitStack()
                held = stack.enter_context(self.cache.hold(packages, self.registry))
                self._held[session] = held, stack
            try:
                check()
            except BaseException:
                self.release(session)
                raise
            return {package.path: package.digest for package in packages}

    def read(self, session: str, digest: str) -> bytes:
        """Answer the same for a file of another task and one that does not exist."""
        held = self._held.get(session)
        if held is None:
            raise PackageRefused("the hash is not on this task's list")
        return held[0].read(digest)

    def release(self, session: str) -> None:
        held = self._held.pop(session, None)
        if held is not None:
            held[1].close()
