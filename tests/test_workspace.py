"""Read an agent's files from a container that may answer anything."""

import io
import re
import subprocess
import sys
import tarfile
from collections.abc import Callable
from pathlib import Path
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


def listed(*names: str) -> bytes:
    return "".join(f"./{name}\0" for name in names).encode(errors="surrogateescape")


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
    with pytest.raises(Stopped, match=re.escape(reason.value)):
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
    with pytest.raises(Stopped, match=re.escape(Stop.UNREADABLE.value)):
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
    with pytest.raises(Stopped, match=re.escape(Stop.UNREADABLE.value)):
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
    with pytest.raises(Stopped, match=re.escape(Stop.FILES.value)):
        workspace.changes(worker, BASE)
    worker.run.side_effect = [b"./a.txt\0", TooMuchOutput("x")]
    with pytest.raises(Stopped, match=re.escape(Stop.TOTAL.value)):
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
    }
    base = Base(Snapshot.of(files))
    built = [
        *files,
        *("dist/app.js", "deep/x.log", "Build/a", "web/out/b c.txt", "web/out/\udcff"),
        *("node_modules/x/y.js", "web/node_modules/.bin/z", ".venv/bin/python", "venv"),
    ]
    kept = {"keep.log": b"new\n", "build/a": b"new\n", "out/a": b"new\n"}
    now = files | kept | {"old.log": b"changed\n", ".gitignore": b"*\n"}
    worker = MagicMock()
    stream = tar(*(entry(f"./{name}", data) for name, data in now.items()))
    worker.run.side_effect = [listed(*built, *kept), stream]
    assert set(workspace.changes(worker, base)) == {
        *kept,
        "old.log",
        ".gitignore",
    }
    assert worker.run.call_args.kwargs["data"].decode().split("\n")[:-1] == sorted(
        f"./{name}" for name in now
    )


OWN = "web/node_modules/own/a.js"
TRACKED = {".gitignore": b"cache\n", "a.txt": b"one\n", OWN: b"a\n"}


# REAL-11
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({OWN: b"b\n"}, Stop.PACKAGES),
        ({OWN: None}, Stop.PACKAGES),
        ({"web/node_modules/new.js": b"x"}, Stop.PACKAGES),
        ({"web/node_modules/a b.js": b"x"}, Stop.PACKAGES),
        ({"web/node_modules/x/node_modules/y.js": b"x"}, Stop.PACKAGES),
        ({"web/node_modules/cache": b"x"}, Stop.UNCHANGED),
        ({"web/node_modules/x/cache/y": b"x"}, Stop.UNCHANGED),
        ({"node_modules/x.js": b"x", "venv/x": b"x"}, Stop.UNCHANGED),
    ],
    ids=[
        *("edit", "delete", "add", "add-bad-name", "add-nested"),
        *("ignored", "ignored-folder", "untracked-folder"),
    ],
)
def test_tracked_package_folder(change: dict[str, bytes | None], reason: Stop) -> None:
    base = Base(Snapshot.of(TRACKED))
    now = {name: data for name, data in (TRACKED | change).items() if data is not None}
    worker = MagicMock()
    known = [entry(f"./{n}", data) for n, data in now.items() if n in TRACKED]
    worker.run.side_effect = [listed(*now), tar(*known)]
    with pytest.raises(Stopped, match=re.escape(reason.value)):
        workspace.changes(worker, base)
    assert worker.run.call_args_list[0].kwargs["data"] == b"./web/node_modules\n"


# REAL-11
def test_tracked_package_folder_without_a_change() -> None:
    worker = MagicMock()
    now = TRACKED | {"a.txt": b"two\n"}
    copy = tar(*(entry(f"./{name}", data) for name, data in now.items()))
    worker.run.side_effect = [listed(*now), copy]
    found = workspace.changes(worker, Base(Snapshot.of(TRACKED)))
    assert found == {"a.txt": (b"two\n", False)}


# REAL-11
def test_tracked_link_in_a_package_folder() -> None:
    """The link itself is not in the container, so a file there is a change."""
    base = Base(Snapshot.of(FILES), frozenset({"node_modules/own"}))
    worker = MagicMock()
    worker.run.side_effect = [listed(*FILES, "node_modules/own/a.js"), b""]
    with pytest.raises(Stopped, match=re.escape(Stop.PACKAGES.value)):
        workspace.changes(worker, base)


# REAL-11
@pytest.mark.parametrize(
    ("link", "name", "reason"),
    [
        ("node_modules/own", "node_modules/own", Stop.PACKAGES),
        ("node_modules/own", "node_modules/own/a.js", Stop.PACKAGES),
        ("dist", "dist/a.js", Stop.LINK),
    ],
)
def test_ignore_rules_do_not_hide_a_tracked_link(
    link: str, name: str, reason: Stop
) -> None:
    files = {".gitignore": b"node_modules\ndist\n"}
    worker = MagicMock()
    worker.run.side_effect = [listed(*files, name), tar(entry("./.gitignore", b"x"))]
    with pytest.raises(Stopped, match=re.escape(reason.value)):
        workspace.changes(worker, Base(Snapshot.of(files), frozenset({link})))


# REAL-11
def test_listing_command(tmp_path: Path) -> None:
    """Look inside a package folder only when the base tracks files there."""
    paths = [
        *("a.txt", "[x]/node_modules/a/node_modules/b.js", "[x]/venv/c", "venv/d"),
        "node_modules/e",
    ]
    for name in paths:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).touch()
    (tmp_path / "node_modules/link").symlink_to("/")

    def run(command: tuple[str, ...], *, data: bytes, most: int) -> bytes:
        return subprocess.run(
            command, cwd=tmp_path, input=data, check=True, capture_output=True
        ).stdout

    worker = MagicMock(run=run)
    roots = {"[x]/node_modules", "node_modules", "gone/node_modules"}
    assert cast(Any, workspace)._listing(worker, roots) == {
        *("a.txt", "[x]/node_modules/a/node_modules/b.js"),
        *("node_modules/e", "node_modules/link"),
    }


# REAL-10
def test_too_many_files_before_their_names() -> None:
    """Odd names in build output are not the reason to report."""
    worker = MagicMock()
    worker.run.side_effect = [listed(*FILES, *(f"out/{n} x" for n in range(21)))]
    with pytest.raises(Stopped, match=re.escape(Stop.FILES.value)):
        workspace.changes(worker, BASE)
