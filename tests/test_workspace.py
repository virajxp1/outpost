"""Read an agent's files from a container that may answer anything."""

import io
import sys
import tarfile
from collections.abc import Callable
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from outpost.adapters.compute import devcontainer
from outpost.adapters.compute.devcontainer import Snapshot
from outpost.adapters.compute.docker import DockerError, TooMuchOutput
from outpost.kernel.stops import Stop, Stopped
from outpost.worker import workspace
from outpost.worker.repository import Base

FILES = {"a.txt": b"one\n", "b/c.txt": b"two\n"}
BASE = Base(Snapshot.of(FILES))


def entry(name: str, data: bytes = b"", **fields: Any) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    for key, value in fields.items():
        setattr(info, key, value)
    return info, data


def tar(
    *entries: tuple[tarfile.TarInfo, bytes], form: int = tarfile.GNU_FORMAT
) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=form) as archive:
        for info, data in entries:
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


GOOD = [entry("./a.txt", b"one\n"), entry("./b/c.txt", b"two\n")]


def collect(stream: bytes, listing: bytes = b"./a.txt\0./b/c.txt\0") -> Any:
    worker = MagicMock()
    worker.run.side_effect = [listing, stream, b""]
    return workspace.changes(worker, BASE)


# REAL-10
def test_plain_copy() -> None:
    changed = [entry("./a.txt", b"new\n"), GOOD[1]]
    assert collect(tar(*changed)) == {"a.txt": (b"new\n", False)}
    long = f"d/{'n' * 200}.txt"
    listing = f"./a.txt\0./b/c.txt\0./{long}\0".encode()
    for form in (tarfile.GNU_FORMAT, tarfile.PAX_FORMAT):
        stream = tar(*GOOD, entry(f"./{long}", b"x\n"), form=form)
        assert collect(stream, listing) == {long: (b"x\n", False)}


# REAL-10
@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        (entry("./a.txt", type=tarfile.SYMTYPE, linkname="/etc/passwd"), Stop.LINK),
        (entry("./a.txt", type=tarfile.LNKTYPE, linkname="./b/c.txt"), Stop.LINK),
        (entry("./a.txt", type=tarfile.CHRTYPE), Stop.LINK),
        (entry("./a.txt", type=tarfile.BLKTYPE), Stop.LINK),
        (entry("./a.txt", type=tarfile.FIFOTYPE), Stop.LINK),
        (entry("./a.txt", type=tarfile.DIRTYPE), Stop.LINK),
        (entry("../a.txt", b"x"), Stop.UNREADABLE),
        (entry("./b/../a.txt", b"x"), Stop.UNREADABLE),
        (entry("/a.txt", b"x"), Stop.UNREADABLE),
        (entry("./other.txt", b"x"), Stop.UNREADABLE),
        (entry("./b/c.txt", b"x"), Stop.UNREADABLE),
        (entry("b/c.txt", b"x"), Stop.UNREADABLE),
    ],
    ids=[
        "link",
        "hard-link",
        "character-device",
        "block-device",
        "pipe",
        "folder",
        "parent",
        "inner-parent",
        "absolute",
        "unlisted",
        "duplicate",
        "duplicate-spelling",
    ],
)
def test_hostile_entry(extra: tuple[tarfile.TarInfo, bytes], reason: Stop) -> None:
    with pytest.raises(Stopped, match=reason.value):
        collect(tar(GOOD[1], extra))


def huge() -> bytes:
    """Declare eight GiB and send nothing."""
    info = tarfile.TarInfo("./a.txt")
    info.size = 8 << 30
    return info.tobuf(tarfile.GNU_FORMAT)


def sparse() -> bytes:
    """A few bytes that would expand to a terabyte."""
    info = tarfile.TarInfo("./a.txt")
    fields = {"GNU.sparse.major": "0", "GNU.sparse.minor": "1"}
    fields |= {"GNU.sparse.realsize": str(1 << 40), "GNU.sparse.map": "0,0"}
    info.pax_headers = fields
    return tar((info, b""), form=tarfile.PAX_FORMAT)


def nested() -> bytes:
    """Long-name headers that each describe the next one."""
    info = tarfile.TarInfo("././@LongLink")
    info.type, info.size = tarfile.GNUTYPE_LONGNAME, 1
    return (info.tobuf(tarfile.GNU_FORMAT) + b"a".ljust(512, b"\0")) * 5000


# REAL-10
@pytest.mark.parametrize(
    "make",
    [
        lambda: tar(*GOOD)[:700],
        lambda: tar(*GOOD)[:1024],
        lambda: tar(GOOD[0]),
        lambda: b"",
        lambda: b"junk" * 1000,
        lambda: bytes(10_240),
        huge,
        nested,
    ],
    ids=["mid-file", "between", "missing", "empty", "junk", "zeros", "huge", "nested"],
)
def test_broken_stream(make: Callable[[], bytes]) -> None:
    with pytest.raises(Stopped, match=Stop.UNREADABLE.value):
        collect(make())


# REAL-10
def test_sparse_file_does_not_expand() -> None:
    with pytest.raises(Stopped):
        collect(sparse(), b"./a.txt\0")


# REAL-10
@pytest.mark.parametrize(
    "listing",
    [b"a.txt\0", b"/a.txt\0", b"./../x\0", b"./b//c\0", b"./b/./c\0", b".\0", b"./\0"],
)
def test_hostile_listing(listing: bytes) -> None:
    with pytest.raises(Stopped, match=Stop.UNREADABLE.value):
        collect(b"", listing)


# REAL-10
def test_stream_limits() -> None:
    """Even a worker command that never ends is cut off on the host."""
    endless = [sys.executable, "-c", "while True: print('x' * 65536)"]
    run = cast(Any, devcontainer)._exec
    with pytest.raises(TooMuchOutput):
        run(endless, b"", 3 << 20)
    with pytest.raises(DockerError) as failed:
        run([sys.executable, "-c", "raise SystemExit(1)"], b"", 10)
    assert not isinstance(failed.value, TooMuchOutput)
    worker = MagicMock()
    worker.run.side_effect = TooMuchOutput("x")
    with pytest.raises(Stopped, match=Stop.FILES.value):
        workspace.changes(worker, BASE)
    worker.run.side_effect = [b"./a.txt\0", TooMuchOutput("x")]
    with pytest.raises(Stopped, match=Stop.TOTAL.value):
        workspace.changes(worker, BASE)
    limits = [call.kwargs["most"] for call in worker.run.call_args_list]
    assert limits[1:] == [8 << 20, 64 << 20]


# REAL-10
@pytest.mark.parametrize("answered", [0, 1])
@pytest.mark.parametrize("gone", [True, False])
def test_lost_container_is_not_a_bad_file(answered: int, gone: bool) -> None:
    lost = DockerError("command failed or exceeded limits")
    worker = MagicMock()
    answers = [b"./a.txt\0"][:answered]
    worker.run.side_effect = [*answers, lost, lost if gone else b""]
    with pytest.raises(DockerError if gone else Stopped):
        workspace.changes(worker, BASE)


# REAL-11
def test_only_the_base_decides_what_is_ignored() -> None:
    files = {
        ".gitignore": b"/dist/\n*.log\n!keep.log\nBuild\n",
        "web/.gitignore": b"out\n",
        "old.log": b"kept in Git\n",
        "node_modules/own/a.js": b"a\n",
    }
    base = Base(Snapshot.of(files))
    listed = [
        *files,
        *("dist/app.js", "deep/x.log", "Build/a", "web/out/b c.txt", "web/out/\udcff"),
        *("node_modules/x/y.js", "web/node_modules/.bin/z", ".venv/bin/python"),
    ]
    kept = {"keep.log": b"new\n", "build/a": b"new\n", "out/a": b"new\n"}
    now = files | kept | {"old.log": b"changed\n", ".gitignore": b"*\n"}
    del now["node_modules/own/a.js"]
    listing = "".join(f"./{name}\0" for name in [*listed, *kept])
    worker = MagicMock()
    stream = tar(*(entry(f"./{name}", data) for name, data in now.items()))
    worker.run.side_effect = [listing.encode(errors="surrogateescape"), stream]
    assert set(workspace.changes(worker, base)) == {
        *kept,
        "old.log",
        ".gitignore",
    }
    assert worker.run.call_args.kwargs["data"].decode().split("\n")[:-1] == sorted(
        f"./{name}" for name in now
    )
