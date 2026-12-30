"""Run a bounded repository snapshot in a disposable local devcontainer."""

import hashlib
import io
import json
import os
import select
import subprocess
import tarfile
from collections.abc import Generator, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryFile
from threading import Event, Timer
from time import monotonic
from typing import cast

from outpost.adapters.compute.docker import (
    ALPINE,
    DISPOSABLE,
    REAL,
    CommandFailed,
    CommandTimeout,
    Docker,
    DockerError,
    TooMuchOutput,
    client_environment,
)
from outpost.kernel import files

MAX_FILES = 2000
MAX_BYTES = 32 << 20
MAX_CONFIG_BYTES = 64 << 10
MAX_OUTPUT = 1 << 20
CONFIG_PATHS = (".devcontainer/devcontainer.json", ".devcontainer.json")
_KEYS = {"name", "image", "build", "postCreateCommand"}


class DevcontainerError(ValueError):
    """The repository asks for a setting outside the supported subset."""


@dataclass(frozen=True)
class Snapshot:
    """Repository files held in memory: path, bytes and executable bit."""

    files: tuple[tuple[str, bytes, bool], ...]

    def __post_init__(self) -> None:
        if len(self.files) > MAX_FILES:
            raise DevcontainerError("too many files")
        if sum(len(data) for _, data, _ in self.files) > MAX_BYTES:
            raise DevcontainerError("snapshot too large")
        seen: set[str] = set()
        for path, _, _ in self.files:
            _relative(path)
            if path in seen or any(
                path.startswith(f"{p}/") or p.startswith(f"{path}/") for p in seen
            ):
                raise DevcontainerError(f"duplicate path: {path}")
            seen.add(path)

    @classmethod
    def of(cls, files: Mapping[str, bytes]) -> "Snapshot":
        return cls(tuple((path, data, False) for path, data in sorted(files.items())))

    @classmethod
    def from_directory(cls, root: Path) -> "Snapshot":
        """Load a test fixture. Production snapshots come from a base bundle."""
        files: list[tuple[str, bytes, bool]] = []
        for path in sorted(root.rglob("*")):
            if path.is_symlink():
                raise DevcontainerError("symbolic links are not supported")
            if path.is_file():
                relative = path.relative_to(root).as_posix()
                files.append(
                    (relative, path.read_bytes(), path.stat().st_mode & 0o100 != 0)
                )
        return cls(tuple(files))

    def get(self, path: str) -> bytes | None:
        return next((data for name, data, _ in self.files if name == path), None)

    def tar(self) -> bytes:
        """Return a tar of regular files with fixed ownership."""
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as tar:
            for path, data, executable in self.files:
                info = tarfile.TarInfo(path)
                info.size = len(data)
                info.mode = 0o755 if executable else 0o644
                tar.addfile(info, io.BytesIO(data))
        return buffer.getvalue()


@dataclass(frozen=True)
class Devcontainer:
    commands: tuple[tuple[str, ...], ...]


def _relative(path: str) -> str:
    parts = PurePosixPath(path).parts
    if (
        not path
        or len(path.encode()) > 1024
        or path.startswith("/")
        or "\\" in path
        or "\0" in path
        or any(part in (".", "..") for part in path.split("/"))
        or "/".join(parts) != path
    ):
        raise DevcontainerError(f"invalid path: {path!r}")
    return path


def _text(value: object, field: str, *, limit: int = 4096) -> str:
    if not isinstance(value, str) or not value or len(value) > limit:
        raise DevcontainerError(f"{field} must be a non-empty string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise DevcontainerError(f"{field} must be valid UTF-8") from None
    if "${" in value:
        raise DevcontainerError(f"{field}: variable substitution is not supported")
    if any(ord(char) < 32 and char not in "\t\n" for char in value):
        raise DevcontainerError(f"{field}: control characters are not supported")
    return value


def _strip_comments(text: str) -> str:
    """Remove JSONC comments outside strings. Trailing commas stay invalid."""
    out: list[str] = []
    index, quoted = 0, False
    while index < len(text):
        char = text[index]
        if quoted:
            out.append(char)
            if char == "\\":
                out.append(text[index + 1 : index + 2])
                index += 1
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
            out.append(char)
        elif text.startswith("//", index):
            end = text.find("\n", index)
            index = len(text) if end < 0 else end
            continue
        elif text.startswith("/*", index):
            end = text.find("*/", index + 2)
            if end < 0:
                raise DevcontainerError("unterminated comment")
            out.append(" ")
            index = end + 2
            continue
        else:
            out.append(char)
        index += 1
    return "".join(out)


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise DevcontainerError(f"duplicate key: {key}")
        result[key] = value
    return result


def _config(snapshot: Snapshot) -> tuple[str, dict[str, object]]:
    found = [(p, d) for p in CONFIG_PATHS if (d := snapshot.get(p)) is not None]
    if len(found) != 1:
        raise DevcontainerError("expected exactly one devcontainer.json")
    path, data = found[0]
    if len(data) > MAX_CONFIG_BYTES:
        raise DevcontainerError("devcontainer.json too large")
    try:
        config = json.loads(_strip_comments(data.decode()), object_pairs_hook=_unique)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise DevcontainerError("invalid devcontainer.json") from None
    if not isinstance(config, dict):
        raise DevcontainerError("devcontainer.json must be an object")
    settings = cast(dict[str, object], config)
    if settings.keys() - _KEYS:
        raise DevcontainerError("unsupported devcontainer setting")
    return path, settings


def _command(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return ("/bin/sh", "-c", _text(value, "postCreateCommand"))
    if isinstance(value, list):
        args = cast(list[object], value)
        if 0 < len(args) <= 64:
            return tuple(_text(item, "postCreateCommand") for item in args)
    raise DevcontainerError("postCreateCommand must be a string or string list")


def _setup(snapshot: Snapshot, path: str, build: object) -> Iterator[tuple[str, ...]]:
    if build != {"dockerfile": "Dockerfile"}:
        raise DevcontainerError("expected adjacent Dockerfile")
    data = snapshot.get(str(PurePosixPath(path).with_name("Dockerfile")))
    if not data or len(data) > MAX_CONFIG_BYTES:
        raise DevcontainerError("missing or oversized Dockerfile")
    try:
        lines = data.decode().splitlines()
    except UnicodeError:
        raise DevcontainerError("invalid Dockerfile") from None
    if lines[0] != f"FROM {ALPINE}":
        raise DevcontainerError("unapproved base")
    for line in lines[1:]:
        if (
            not line.startswith("RUN ")
            or line[4:].lstrip().startswith(("--", "["))
            or line.endswith("\\")
        ):
            raise DevcontainerError("expected single-line shell RUN")
        yield _command(line[4:])


def parse(snapshot: Snapshot) -> Devcontainer:
    path, config = _config(snapshot)
    if ("image" in config) == ("build" in config):
        raise DevcontainerError("set exactly one of image or build")
    if "image" in config and config["image"] != ALPINE:
        raise DevcontainerError("unapproved image")
    commands = (
        list(_setup(snapshot, path, config["build"])) if "build" in config else []
    )
    if "postCreateCommand" in config:
        commands.append(_command(config["postCreateCommand"]))
    return Devcontainer(tuple(commands))


def _exec(
    command: list[str], data: bytes, most: int = MAX_OUTPUT, seconds: float = 60
) -> bytes:
    """Bound even a noisy or stalled repository command on the host."""
    deadline = monotonic() + files.timeout(seconds)
    try:
        with TemporaryFile() as upload, client_environment() as env:
            upload.write(data)
            upload.seek(0)
            with subprocess.Popen(
                command,
                env=env,
                stdin=upload,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as process:
                try:
                    assert process.stdout is not None
                    fd = process.stdout.fileno()
                    output = bytearray()
                    while monotonic() < deadline:
                        if not select.select(
                            [fd], [], [], max(0, deadline - monotonic())
                        )[0]:
                            break
                        chunk = os.read(fd, 65536)
                        if not chunk:
                            if process.wait(timeout=deadline - monotonic()) == 0:
                                return bytes(output)
                            raise CommandFailed("command failed")
                        output.extend(chunk)
                        if len(output) > most:
                            raise TooMuchOutput("command sent too much")
                finally:
                    if process.poll() is None:
                        process.kill()
    except subprocess.TimeoutExpired:
        pass
    except (OSError, subprocess.SubprocessError):
        raise DockerError("devcontainer transport failed") from None
    raise CommandTimeout("command took too long")


@dataclass
class Worker:
    host: str
    container_id: str
    active: bool = True

    def _command(self, command: tuple[str, ...], *, admin: bool = False) -> list[str]:
        if not self.active:
            raise DockerError("inactive session")
        return [
            "docker",
            "--host",
            self.host,
            "exec",
            "-i",
            *(("--user=0:0", "-w", "/") if admin else ("-w", "/workspace")),
            self.container_id,
            *command,
        ]

    def run(
        self,
        command: tuple[str, ...],
        *,
        data: bytes = b"",
        most: int = MAX_OUTPUT,
        seconds: float = 60,
    ) -> bytes:
        return _exec(self._command(command), data, most, seconds)

    def feed(
        self,
        command: tuple[str, ...],
        contents: Iterable[tuple[str, bytes]],
        seconds: float,
    ) -> None:
        """Send files as one tar stream, with only one of them in memory."""
        with self.stream(command) as process:
            assert process.stdin is not None
            late = Event()
            timer = Timer(seconds, lambda: (late.set(), process.kill()))
            timer.start()
            try:
                with tarfile.open(fileobj=process.stdin, mode="w|") as archive:
                    for name, data in contents:
                        info = tarfile.TarInfo(name)
                        info.size = len(data)
                        archive.addfile(info, io.BytesIO(data))
                process.stdin.close()
                failed = process.wait() != 0
            except BrokenPipeError:
                failed = True
            finally:
                timer.cancel()
            if late.is_set():
                raise TimeoutError("the files took too long")
            if failed:
                raise DockerError("the container did not take the files")

    def _admin(self, args: tuple[str, ...], data: bytes = b"") -> bytes:
        # Only fixed commands on root-owned tmpfs mounts, outside the checkout.
        return _exec(self._command(args, admin=True), data)

    def stage(self, name: str, data: bytes) -> None:
        if not files.valid_name(name) or len(data) > files.MAX_BYTES:
            raise ValueError
        # A timed-out Docker exec can outlive its client. Never share
        # temporary names or replace a file published by an earlier attempt.
        script = """
umask 077
dir=$(mktemp -d /inbox/.stage.XXXXXX) || exit 1
trap 'rm -f "$dir/data"; rmdir "$dir"' EXIT
cat > "$dir/data" &&
[ "$(wc -c < "$dir/data")" -eq "$2" ] &&
chmod 444 "$dir/data" &&
(ln "$dir/data" "/inbox/$1" || cmp -s "$dir/data" "/inbox/$1")
"""
        self._admin(("sh", "-c", script, "stage", name, str(len(data))), data)

    def freeze_outputs(self) -> bytes:
        # Remove directory write access before checking any entry, preventing
        # replacement by a link between validation and open.
        return self._admin(
            (
                "sh",
                "-c",
                "chmod 755 /outbox && cd /outbox && "
                "find . -mindepth 1 -maxdepth 1 -print0",
            )
        )

    def output(self, name: str) -> bytes:
        if not files.valid_name(name):
            raise ValueError
        path = f"/outbox/{name}.ready"
        # A writer can retain an open fd across the directory lock. Verify
        # both snapshots against the actual bytes received, including length.
        script = (
            'f=$1; [ ! -L "$f" ] && [ -f "$f" ] || exit 1; '
            'set -- $(ls -nd "$f"); [ "$2" = 1 ] && '
            f'[ "$5" -le {files.MAX_BYTES} ] || exit 1; '
            'printf "%s " "$5"; '
            f'head -c {files.MAX_BYTES + 1} "$f" | sha256sum'
        )
        check = ("sh", "-c", script, "output", path)
        before = self.run(check).split()
        data = self.run(("head", "-c", str(files.MAX_BYTES + 1), path))
        after = self.run(check).split()
        expected = [str(len(data)).encode(), hashlib.sha256(data).hexdigest().encode()]
        if before != after or before[:2] != expected:
            raise DockerError("output changed during collection")
        return data

    @contextmanager
    def stream(self, command: tuple[str, ...]) -> Generator[subprocess.Popen[bytes]]:
        """Hold both directions open. The caller must bound every read.

        Leaving stops the local client. The container owns the remote process.
        """
        with (
            client_environment() as env,
            subprocess.Popen(
                self._command(command),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            ) as process,
        ):
            try:
                yield process
            finally:
                process.kill()


@contextmanager
def launch(
    snapshot: Snapshot,
    *,
    opencode: bool = False,
    session_id: str | None = None,
    image: str | None = None,
) -> Generator[Worker]:
    """With a session ID, the core can remove the container by itself.

    A real repository gets an image of the approved list and larger limits. Its own
    container settings are never used.
    """
    config = Devcontainer(()) if image else parse(snapshot)
    with Docker().devcontainer(
        opencode=opencode or image is not None,
        session_id=session_id,
        image=image,
        limits=REAL if image else DISPOSABLE,
    ) as (host, cid):
        worker = Worker(host, cid)
        try:
            worker.run(("tar", "-xf", "-"), data=snapshot.tar())
            for command in config.commands:
                worker.run(command)
            yield worker
        finally:
            worker.active = False
