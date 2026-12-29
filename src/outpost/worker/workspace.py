"""Work out what an agent changed, from one copy of its files.

Everything the container answers is untrusted. Its files stay in memory and are
never written to the host. The core checks the resulting commit again.
"""

import io
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory

from outpost.adapters.compute.devcontainer import Snapshot, Worker
from outpost.adapters.compute.docker import DockerError, TooMuchOutput
from outpost.adapters.git import MAX_CHANGE_BYTES, MAX_CHANGED_FILES, BundleError, git
from outpost.kernel.stops import Stop, Stopped
from outpost.worker.repository import Base, valid_path

MAX_COPY = 64 << 20
MAX_LISTING = 8 << 20
# Installed packages. They are never part of a change.
_PACKAGES = ("node_modules", ".venv", "venv")
_NAMED = " -o ".join(f"-name {name}" for name in _PACKAGES)
# Input lines name the package folders to look into as well.
_LIST = f"""find . \\( {_NAMED} \\) -prune -o ! -type d -print0 || exit 1
while IFS= read -r folder; do
    if [ -e "$folder" ] || [ -L "$folder" ]; then
        find "$folder" ! -type d -print0 || exit 1
    fi
done"""
# Use no temporary file. The agent may have filled every place that it can write.
_COPY = "tar -cf - -T -"
_PLAIN = (tarfile.REGTYPE, tarfile.AREGTYPE)

type File = tuple[bytes, bool]  # The contents and the executable bit.
type Changes = dict[str, File | None]  # None deletes the file.


def changes(worker: Worker, base: Base) -> Changes:
    """Return the edited, new and deleted files."""
    before = {
        name: (data, executable) for name, data, executable in base.snapshot.files
    }
    # A package folder counts only if the base has files or links there.
    tracked = {_package(name) for name in before.keys() | base.links} - {""}
    found = {
        name for name in _listing(worker, tracked) if _package(name) in tracked | {""}
    }
    new = found - before.keys()
    # Git tracks a link even if an ignore rule covers it.
    replaced = {
        name
        for name in new
        if any(name == link or name.startswith(f"{link}/") for link in base.links)
    }
    new -= _ignored(base.snapshot, new - replaced)
    if any(map(_package, new)):
        raise Stopped(Stop.PACKAGES)
    if replaced:
        raise Stopped(Stop.LINK)
    if len(new) > MAX_CHANGED_FILES:
        raise Stopped(Stop.FILES)
    if not all(map(valid_path, new)):
        raise Stopped(Stop.NAME)
    after = _copy(worker, new | (found & before.keys()))
    changed: Changes = {
        name: after.get(name)
        for name in sorted(before.keys() | after.keys())
        if before.get(name) != after.get(name)
    }
    if not changed:
        raise Stopped(Stop.UNCHANGED)
    if any(map(_package, changed)):
        raise Stopped(Stop.PACKAGES)
    if len(changed) > MAX_CHANGED_FILES:
        raise Stopped(Stop.FILES)
    if sum(len(file[0]) for file in changed.values() if file) > MAX_CHANGE_BYTES:
        raise Stopped(Stop.TOTAL)
    return changed


def _package(name: str) -> str:
    """Return the outermost package folder that holds this file, or nothing."""
    parts = name.split("/")
    for index, part in enumerate(parts, 1):
        if part in _PACKAGES:
            return "/".join(parts[:index])
    return ""


def _run(
    worker: Worker, script: str, most: int, excess: Stop, data: bytes = b""
) -> bytes:
    try:
        return worker.run(("sh", "-c", script), data=data, most=most)
    except TooMuchOutput:
        raise Stopped(excess) from None
    except DockerError:
        worker.run(("true",))  # Raise again if the container itself is gone.
        raise Stopped(Stop.UNREADABLE) from None


def _listing(worker: Worker, folders: set[str]) -> set[str]:
    names: set[str] = set()
    data = "".join(f"./{name}\n" for name in sorted(folders)).encode()
    output = _run(worker, _LIST, MAX_LISTING, Stop.FILES, data)
    for path in output.decode(errors="surrogateescape").split("\0")[:-1]:
        name = path.removeprefix("./")
        if name == path or {"", ".", ".."} & set(name.split("/")):
            raise Stopped(Stop.UNREADABLE)
        names.add(name)
    return names


def _ignored(snapshot: Snapshot, names: set[str]) -> set[str]:
    """Apply only the ignore files of the base. An agent may have changed its own."""
    if not names:
        return set()
    with TemporaryDirectory() as directory:
        root = Path(directory)
        git(root, "init", "--template=", "--object-format=sha1")
        git(root, "config", "core.ignorecase", "false")
        for name, data, _ in snapshot.files:
            if name.rsplit("/", 1)[-1] == ".gitignore":
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_bytes(data)
        # This command refuses literal paths. The prefix keeps Git from reading a
        # leading colon as a pattern.
        listed = "".join(f"./{name}\0" for name in names).encode(
            errors="surrogateescape"
        )
        check = ("check-ignore", "--no-index", "-z", "--stdin")
        try:
            output = git(root, *check, data=listed, literal=False)
        except BundleError as error:
            if type(error) is not BundleError:
                raise
            return set()  # Git reports that nothing matches as a failure.
    matches = output.decode(errors="surrogateescape").split("\0")[:-1]
    return {name.removeprefix("./") for name in matches}


def _copy(worker: Worker, names: set[str]) -> dict[str, File]:
    """Ask for exactly these files once, and accept nothing else."""
    if not names:
        return {}
    data = "".join(f"./{name}\n" for name in sorted(names)).encode()
    stream = _run(worker, _COPY, MAX_COPY, Stop.TOTAL, data)
    files: dict[str, File] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(stream), mode="r:") as archive:
            for member in archive:
                name = member.name.removeprefix("./")
                if name not in names or name in files:
                    raise Stopped(Stop.UNREADABLE)
                # A sparse file could expand far beyond the stream.
                if member.type not in _PLAIN or member.issparse():
                    raise Stopped(Stop.LINK)
                start = member.offset_data
                contents = stream[start : start + member.size]
                if len(contents) != member.size:
                    raise Stopped(Stop.UNREADABLE)
                files[name] = contents, member.mode & 0o100 != 0
    except (tarfile.TarError, ValueError, OverflowError, RecursionError):
        raise Stopped(Stop.UNREADABLE) from None
    if files.keys() != names:  # The stream was cut.
        raise Stopped(Stop.UNREADABLE)
    return files
