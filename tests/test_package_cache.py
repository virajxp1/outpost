"""The package cache with two users, crashes, damage and tight limits."""

import os
import subprocess
import sys
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from itertools import count
from pathlib import Path
from threading import Barrier, Event
from time import sleep

import pytest
from support_packages import Standin, answer, certificate, entry, lockfile, package

from outpost.adapters.npm import Package, PackageRefused, PackagesUnavailable
from outpost.features.lockfile import select_packages
from outpost.features.packages import Limits, PackageCache

A, B, C, D = (package(name, data=name.encode() * 100) for name in "abcd")
SMALL = Limits(packages=3, file_bytes=200, task_bytes=300, cache_bytes=600)


@pytest.fixture(scope="session")
def trusted(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return certificate(tmp_path_factory.mktemp("tls"))


@pytest.fixture
def standin(trusted: Path) -> Generator[Standin]:
    server = Standin(trusted)
    server.serve(*((item, item.name.encode() * 100) for item in (A, B, C, D)))
    with server.running():
        yield server


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "packages"


def stored(root: Path) -> set[str]:
    return {path.name for path in (root / "files").iterdir()}


def clean(root: Path) -> bool:
    return not list((root / "leases").iterdir())


def fill(cache: PackageCache, standin: Standin, *items: Package) -> None:
    with cache.hold(items, standin.registry()):
        pass


# PKG-11
def test_download_once_and_read(root: Path, standin: Standin) -> None:
    cache = PackageCache(root)
    data = lockfile({"node_modules/a": entry("a", data=b"a" * 100)})
    with cache.hold(select_packages(data), standin.registry()) as held:
        assert held.packages == (A,)
        assert held.read(A.digest) == b"a" * 100
    assert stored(root) == {A.digest} and clean(root)
    with cache.hold([A], standin.registry()) as held:
        assert held.read(A.digest) == b"a" * 100
    assert len(standin.dialed) == 1  # A full cache needs no connection.
    for path in [root, *root.rglob("*")]:
        assert path.stat().st_mode & 0o077 == 0


# PKG-12
def test_serves_only_the_tasks_list(root: Path, standin: Standin) -> None:
    cache = PackageCache(root)
    fill(cache, standin, B)
    with cache.hold([A], standin.registry()) as held:
        for digest in (B.digest, "", "../files/" + A.digest, A.digest.upper()):
            with pytest.raises(PackageRefused, match="list"):
                held.read(digest)
        held.read(A.digest)
    with pytest.raises(PackageRefused, match="list"):
        held.read(A.digest)  # The task has ended.


# PKG-13
def test_changed_file_is_never_served(root: Path, standin: Standin) -> None:
    cache = PackageCache(root)
    path = root / "files" / A.digest
    outside = root.parent / "outside"
    outside.write_bytes(b"a" * 100)

    def swap(data: bytes) -> None:
        path.unlink()
        path.write_bytes(data)
        path.chmod(0o600)

    def link() -> None:
        path.unlink()
        path.symlink_to(outside)

    changes = (
        lambda: swap(b"b" * 100),
        lambda: swap(b"a" * 99),
        lambda: swap(b""),
        lambda: swap(b"a" * (65 << 20)),
        link,
        path.unlink,
    )
    for total, change in enumerate(changes, 2):
        with cache.hold([A], standin.registry()) as held:
            held.read(A.digest)
            change()
            with pytest.raises(PackagesUnavailable):
                held.read(A.digest)
        # The next task repairs the cache.
        with cache.hold([A], standin.registry()) as held:
            assert held.read(A.digest) == b"a" * 100
        assert len(standin.requests) == total
    assert outside.read_bytes() == b"a" * 100


# PKG-13
@pytest.mark.parametrize("extra", [100, 250, 5000])
def test_grown_file_is_repaired(root: Path, standin: Standin, extra: int) -> None:
    """Its size on disk must not count against the task."""
    cache = PackageCache(root, SMALL)
    fill(cache, standin, A, B, C)
    with (root / "files" / A.digest).open("ab") as file:
        file.write(b"x" * extra)
    with cache.hold([A, B, C], standin.registry()) as held:
        assert held.read(A.digest) == b"a" * 100


# PKG-14
def test_failed_download_leaves_nothing(root: Path, standin: Standin) -> None:
    cache = PackageCache(root)
    standin.replies[B.path] = answer(b"evil")
    with pytest.raises(PackageRefused, match='"b@1.3.0"'):
        fill(cache, standin, A, B, C)
    assert stored(root) == {A.digest} and clean(root)
    standin.replies[B.path] = lambda: [answer(b"b", length=100)]
    with pytest.raises(PackagesUnavailable):
        fill(cache, standin, B)
    assert stored(root) == {A.digest} and clean(root)
    # Work that did arrive is kept for the retry.
    standin.serve((B, b"b" * 100))
    fill(cache, standin, A, B)
    assert standin.paths.count(A.path) == 1


# PKG-15
def test_task_limits(root: Path, standin: Standin) -> None:
    cache = PackageCache(root, SMALL)
    with pytest.raises(PackageRefused, match="3 packages"):
        fill(cache, standin, A, B, C, D)
    # Names count even if they share one file.
    with pytest.raises(PackageRefused, match="3 packages"):
        fill(cache, standin, *(Package(name, "1.0.0", A.digest) for name in "wxyz"))
    assert standin.dialed == []
    fill(cache, standin, A, B, C)  # Exactly 300 bytes.
    big, huge = package("big", data=b"x" * 150), package("huge", data=b"y" * 201)
    standin.serve((big, b"x" * 150), (huge, b"y" * 201))
    with pytest.raises(PackageRefused, match='"huge@1.3.0".*large'):
        fill(cache, standin, huge)
    # Files that are already here count towards the same limit.
    with pytest.raises(PackageRefused, match="in total"):
        fill(cache, standin, A, B, big)
    assert big.digest not in stored(root) and clean(root)


# PKG-15
def test_cached_files_count_for_the_task(
    root: Path, standin: Standin, monkeypatch: pytest.MonkeyPatch
) -> None:
    fill(PackageCache(root), standin, A, B, C)
    tight = Limits(packages=3, file_bytes=200, task_bytes=299, cache_bytes=600)
    with pytest.raises(PackageRefused, match="in total"):
        fill(PackageCache(root, tight), standin, A, B, C)
    assert clean(root)

    # Another task can add a file just after this one has reserved its space.
    def nothing(_cache: PackageCache, _wanted: object) -> None:
        return

    monkeypatch.setattr(PackageCache, "_make_room", nothing)
    with pytest.raises(PackageRefused, match="in total"):
        fill(PackageCache(root, tight), standin, A, B, C)


# PKG-15
def test_time_limit(root: Path, standin: Standin) -> None:
    limits = Limits(seconds=0.5)
    standin.replies[A.path] = lambda: (sleep(0.02) or b"X" for _ in count())
    with pytest.raises(PackagesUnavailable, match="time"):
        fill(PackageCache(root, limits), standin, A)
    assert clean(root)


# PKG-16
def test_oldest_unused_files_go_first(root: Path, standin: Standin) -> None:
    cache = PackageCache(root, SMALL)
    fill(cache, standin, A, B, C)
    for age, item in enumerate((B, C, A)):
        os.utime(root / "files" / item.digest, (age, age))
    fill(cache, standin, B)  # Using a file makes it recent.
    fill(cache, standin, D)
    # A task reserves 300 bytes, so 300 bytes of other files may stay.
    assert stored(root) == {A.digest, B.digest, C.digest, D.digest}
    fill(cache, standin, D)
    assert stored(root) == {A.digest, B.digest, C.digest, D.digest}
    e = package("e", data=b"e" * 100)
    standin.serve((e, b"e" * 100))
    fill(cache, standin, e)
    assert stored(root) == {A.digest, B.digest, D.digest, e.digest}


# PKG-16
def test_total_size_never_passes_the_limit(root: Path, standin: Standin) -> None:
    cache = PackageCache(root, SMALL)
    items: list[Package] = []
    for number in range(12):
        data = bytes([number]) * 100
        items.append(package(f"p{number}", data=data))
        standin.serve((items[-1], data))
    for start in range(0, 12, 3):
        with cache.hold(items[start : start + 3], standin.registry()):
            assert sum(p.stat().st_size for p in (root / "files").iterdir()) <= 600


# PKG-16
def test_long_list_cannot_protect_more_than_the_limit(
    root: Path, standin: Standin
) -> None:
    """Other tasks can store files from the list of one that is still waiting."""
    limits = Limits(packages=9, file_bytes=200, task_bytes=300, cache_bytes=600)
    items: list[Package] = []
    for number in range(9):
        data = bytes([number]) * 100
        items.append(package(f"p{number}", data=data))
        standin.serve((items[-1], data))
    first, last = Event(), Event()

    def wait() -> list[bytes]:
        first.set()
        last.wait(20)
        return [answer(b"\0" * 100)]

    standin.replies[items[0].path] = wait
    with ThreadPoolExecutor(1) as pool:
        slow = pool.submit(fill, PackageCache(root, limits), standin, *items[:7])
        try:
            assert first.wait(20)
            other = PackageCache(root, limits)
            fill(other, standin, *items[1:4])
            fill(other, standin, *items[1:4])
            with pytest.raises(PackageRefused, match="in total"):
                fill(other, standin, *items[1:5])
            fill(other, standin, *items[4:7])
            assert len(stored(root)) == 6
            with pytest.raises(PackagesUnavailable, match="use"):
                fill(other, standin, *items[7:])
        finally:
            last.set()
        with pytest.raises(PackageRefused, match="in total"):
            slow.result(20)
    assert len(stored(root)) == 6 and clean(root)


# PKG-17
def test_files_in_use_stay(root: Path, standin: Standin) -> None:
    cache = PackageCache(root, SMALL)
    with cache.hold([A, B, C], standin.registry()) as first:
        for item in (A, B, C):
            os.utime(root / "files" / item.digest, (0, 0))
        # Another user, with its own handle on the same folder.
        with PackageCache(root, SMALL).hold([A, D], standin.registry()) as second:
            assert second.read(D.digest) and second.read(A.digest)
            with pytest.raises(PackagesUnavailable, match="use"):
                fill(cache, standin, D)
        assert first.read(A.digest) and first.read(B.digest) and first.read(C.digest)
    fill(cache, standin, D)


# PKG-17
def test_file_replaced_during_a_read(
    root: Path, standin: Standin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two users that miss the same file both download and store it."""
    lstat = Path.lstat
    path = root / "files" / A.digest
    swaps = 0

    def swapping(self: Path) -> os.stat_result:
        nonlocal swaps
        info = lstat(self)
        if self == path and not swaps:
            swaps += 1
            copy = root / "copy"
            copy.write_bytes(b"a" * 100)
            copy.chmod(0o600)
            copy.replace(path)
        return info

    with PackageCache(root).hold([A], standin.registry()) as held:
        monkeypatch.setattr(Path, "lstat", swapping)
        assert held.read(A.digest) == b"a" * 100
    assert swaps == 1


# PKG-17
def test_two_users_at_once(root: Path, standin: Standin) -> None:
    limits = Limits(packages=3, file_bytes=200, task_bytes=300, cache_bytes=1200)
    barrier = Barrier(4)

    def use(items: list[Package]) -> None:
        cache = PackageCache(root, limits)
        for _ in range(20):
            barrier.wait(20)
            with cache.hold(items, standin.registry()) as held:
                for item in items:
                    assert held.read(item.digest) == item.name.encode() * 100

    with ThreadPoolExecutor(4) as pool:
        for done in pool.map(use, ([A, B, C], [A, B, D], [B, C, D], [A, C, D])):
            assert done is None
    assert stored(root) == {A.digest, B.digest, C.digest, D.digest} and clean(root)


CRASH = """
import os, sys
from pathlib import Path
from outpost.adapters.npm import Package, Registry
from outpost.features.packages import Limits, PackageCache
root, digest, stop = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
def resolve(host):
    part = next((root / "leases").iterdir())
    part.with_suffix(".part").write_bytes(b"x" * 90)
    print("ready", flush=True)
    if stop == "crash":
        os._exit(9)
    sys.stdin.read()
    return []
small = Limits(packages=3, file_bytes=200, task_bytes=300, cache_bytes=600)
with PackageCache(root, small).hold(
    [Package("a", "1.3.0", digest), Package("z", "1.3.0", "0" * 128)],
    Registry(resolve=resolve),
):
    pass
"""


def other_process(root: Path, stop: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", CRASH, str(root), A.digest, stop],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )


# PKG-17, PKG-18
def test_other_process_keeps_its_files_until_it_dies(
    root: Path, standin: Standin
) -> None:
    cache = PackageCache(root, SMALL)
    fill(cache, standin, A)
    os.utime(root / "files" / A.digest, (0, 0))
    with other_process(root, "wait") as other:
        assert other.stdout and other.stdout.readline() == b"ready\n"
        fill(cache, standin, B, C, D)
        assert A.digest in stored(root)
        assert len(list((root / "leases").iterdir())) == 2
        with cache.hold([B], standin.registry()):
            with pytest.raises(PackagesUnavailable, match="use"):
                fill(cache, standin, C)
        other.kill()
        other.wait(20)
    fill(cache, standin, B, C, D)
    os.utime(root / "files" / A.digest, (0, 0))
    e = package("e", data=b"e" * 100)
    standin.serve((e, b"e" * 100))
    fill(cache, standin, e)
    assert A.digest not in stored(root)
    assert clean(root)


# PKG-18
def test_crash_leaves_a_usable_cache(root: Path, standin: Standin) -> None:
    PackageCache(root, SMALL)
    with other_process(root, "crash") as other:
        assert other.wait(20) == 9
    assert len(list((root / "leases").iterdir())) == 2
    cache = PackageCache(root, SMALL)
    # Two crashed tasks must not use up the space of two live ones.
    with cache.hold([A], standin.registry()), cache.hold([B], standin.registry()):
        assert len(list((root / "leases").iterdir())) == 2
    assert clean(root)


# PKG-18
def test_unknown_files_are_left_alone(root: Path, standin: Standin) -> None:
    cache = PackageCache(root, SMALL)
    note = root / "files" / "note.txt"
    note.write_bytes(b"x" * 1000)
    other = root / "leases" / ".DS_Store"
    other.touch()
    fill(cache, standin, A, B, C)
    fill(cache, standin, D)
    assert note.exists() and other.exists()


# PKG-11
def test_folder_must_be_private(root: Path, tmp_path: Path) -> None:
    root.mkdir(mode=0o755)
    root.chmod(0o755)
    with pytest.raises(PermissionError):
        PackageCache(root)
    target = tmp_path / "target"
    target.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(PermissionError):
        PackageCache(link)
