"""Local Docker lifecycle for offline workers."""

import json
import os
import re
import subprocess
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from tempfile import TemporaryDirectory
from time import sleep
from typing import cast
from uuid import uuid4

from outpost.kernel.compute import (
    INSTALLATION_LABEL,
    ComputeError,
    Machine,
    checked_session_id,
    existing_machine,
    labels_for,
    machine_name,
    parse_machine_labels,
    poll_delays,
    require_deadline_seconds,
    require_installation_id,
    sort_machines,
)
from outpost.kernel.images import IMAGES
from outpost.kernel.stops import missing_image
from outpost.kernel.validation import HEX64

HARDENED_FLAGS = (
    "--network=none",
    "--read-only",
    "--cap-drop=ALL",
    "--security-opt=no-new-privileges",
    "--user=65534:65534",
    "--log-driver=none",
)
ALPINE = (
    "alpine@sha256:49340b346798875b5592e5d420241f2f9cfba5f47e62ebb1446a1b34734e898f"
)
CODE_IMAGE = (
    "mcr.microsoft.com/playwright@sha256:"
    "2f05f8a734509a7b3f26a912639488ee08f58a7b292d14d62271bcff9038768f"
)
# Official multi-platform Alpine build of OpenCode 2.4.6 with its C++ runtime.
OPENCODE_IMAGE = (
    "ghcr.io/anomalyco/opencode@sha256:"
    "d5863713d6f656a7901a7778ad3a955f206075e0c4a46494db8ba302d2571478"
)
OPENCODE_ROOT = "/opt/opencode"
_REPAIR = """
cd /tmp
export HOME=/tmp GIT_CONFIG_NOSYSTEM=1 GIT_ALLOW_PROTOCOL=file
cat > base.bundle
git clone -q --template= --branch base /tmp/base.bundle work
cd work
git switch -q -c result
status=0
python3 -B -I sum.py >&2 || status=$?
test "$status" = 1
sed -i 's/a - b/a + b/' sum.py
python3 -B -I sum.py >&2
git config user.name Outpost
git config user.email worker@example.invalid
git commit -qm 'Apply the agent change' -- sum.py
git bundle create --version=2 - refs/heads/result
"""
_READY = """
test "$(id -u)" = 65534
test ! -e /var/run/docker.sock
# Docker Desktop can expose inactive tunnel devices even with network none.
test -d /sys/class/net/lo
for path in /sys/class/net/*/flags; do
    test "$path" != /sys/class/net/lo/flags || continue
    flags=$(cat "$path")
    test "$((flags & 1))" = 0
done
grep -q ' / [^ ]* ro,' /proc/mounts
grep -q '^CapEff:[[:space:]]*0*$' /proc/self/status
grep -q '^NoNewPrivs:[[:space:]]*1$' /proc/self/status
IFS= read -r token
printf '%s' "$token"
"""


class DockerError(ComputeError):
    """Docker could not start, verify or remove the local worker."""


class ImageMissing(DockerError):
    """The owner has not pulled this pinned image."""

    def __init__(self, reference: str) -> None:
        super().__init__(missing_image(reference))
        self.reference = reference


class CommandFailed(DockerError):
    """The command ended with an error, or its container is gone."""


class CommandTimeout(DockerError):
    """The command did not end in time. It may still run in its container."""


class TooMuchOutput(DockerError):
    """The command sent more than its caller accepts."""


@contextmanager
def client_environment() -> Generator[dict[str, str]]:
    """Keep Docker CLI proxy credentials out of containers after socket lookup."""
    with TemporaryDirectory() as config:
        yield {"PATH": os.environ.get("PATH", os.defpath), "DOCKER_CONFIG": config}


def _binary(*args: str, data: bytes, timeout: float = 15) -> bytes:
    try:
        with client_environment() as env:
            result = subprocess.run(
                ["docker", *args],
                env=env if "--host" in args else None,
                input=data,
                capture_output=True,
                check=True,
                timeout=timeout,
            )
    except (OSError, subprocess.SubprocessError):
        raise DockerError("Docker command failed or timed out") from None
    return result.stdout


def _call(*args: str, data: str = "", timeout: float = 15) -> str:
    try:
        return _binary(*args, data=data.encode(), timeout=timeout).decode().strip()
    except UnicodeError:
        raise DockerError("invalid Docker text") from None


def local_host(*, timeout: float = 15) -> str:
    host = os.environ.get("DOCKER_HOST") or _call(
        "context", "inspect", "--format", "{{.Endpoints.docker.Host}}", timeout=timeout
    )
    if not host.startswith("unix:///"):
        raise DockerError("a local Docker Unix socket is required")
    return host


def _session_id(session_id: str) -> str:
    return checked_session_id(session_id, DockerError)


def _session_label(session_id: str) -> str:
    return f"outpost.session={_session_id(session_id)}"


def require_images(*names: str) -> None:
    """Fail before a task starts, since nothing here pulls an image.

    Name the images of the owner's environments to check those as well.
    """
    host = local_host()
    if _call("--host", host, "version", "--format", "{{.Server.Arch}}") != "arm64":
        raise DockerError("The pinned OpenCode needs an arm64 computer")
    extra = (IMAGES[name].reference for name in names)
    for image in (ALPINE, CODE_IMAGE, OPENCODE_IMAGE, *extra):
        try:
            _call("--host", host, "image", "inspect", image)
        except DockerError:
            raise DockerError(f"Start Docker and pull {image}") from None


DEVCONTAINER_SECONDS = 1800


@dataclass(frozen=True)
class Limits:
    """What one container may use. Memory also holds its files."""

    memory_mb: int = 512
    cpus: int = 1
    processes: int = 128
    workspace_mb: int = 128
    scratch_mb: int = 0
    seconds: int = DEVCONTAINER_SECONDS


DISPOSABLE = Limits()
# With the two transfer mounts, 2.5 GiB of files in memory.
REAL = Limits(4096, 2, 512, 1792, 734, 3600)


class Docker:
    def __init__(
        self,
        installation_id: str = "local",
        *,
        deadline_seconds: int = 1800,
    ) -> None:
        try:
            self._installation_id = require_installation_id(installation_id)
            self._deadline_seconds = require_deadline_seconds(deadline_seconds)
        except ComputeError:
            raise DockerError("invalid compute policy") from None
        self._host = local_host()
        self._active: dict[str, str] = {}

    @property
    def deadline_seconds(self) -> int:
        return self._deadline_seconds

    @property
    def installation_id(self) -> str:
        return self._installation_id

    def _run(self, *args: str, data: str = "") -> str:
        return _call("--host", self._host, *args, data=data)

    def _list(self, labels: tuple[str, ...]) -> list[str]:
        ids = self._run(
            "ps",
            "--all",
            "--no-trunc",
            "--quiet",
            *(f"--filter=label={label}" for label in labels),
        ).splitlines()
        if any(not re.fullmatch(HEX64, item) for item in ids):
            raise DockerError("invalid Docker container list")
        return ids

    def _inspect(self, container_id: str) -> tuple[str, dict[str, object]]:
        result = self._run(
            "inspect",
            "--format",
            "{{.Name}}\t{{json .Config.Labels}}",
            container_id,
        )
        name, separator, raw_labels = result.partition("\t")
        if not separator or not name.startswith("/") or len(name) == 1:
            raise DockerError("invalid Docker container details")
        try:
            labels: object = json.loads(raw_labels)
        except ValueError:
            raise DockerError("invalid Docker container labels") from None
        if not isinstance(labels, dict):
            raise DockerError("invalid Docker container labels")
        return name[1:], cast(dict[str, object], labels)

    def _labels(self, session_id: str) -> tuple[str, ...]:
        return tuple(
            f"{key}={value}"
            for key, value in labels_for(self._installation_id, session_id).items()
        )

    def _machine(
        self,
        name: str,
        container_id: str,
        session: str,
        labels: dict[str, str],
    ) -> Machine:
        return Machine(
            name=name,
            id=container_id,
            installation_id=self._installation_id,
            session_id=session,
            labels=labels,
        )

    def _machines(self, session_id: str | None = None) -> list[Machine]:
        filter_value = f"{INSTALLATION_LABEL}={self._installation_id}"
        ids = self._list((filter_value,))
        machines: list[Machine] = []
        for container_id in ids:
            try:
                name, raw_labels = self._inspect(container_id)
            except DockerError:
                # An --rm container can reach its deadline between ps and inspect.
                if container_id in self._list((filter_value,)):
                    raise
                continue
            owned = parse_machine_labels(raw_labels, self._installation_id)
            if owned is None:
                continue
            session, labels = owned
            if session_id is not None and session != session_id:
                continue
            machines.append(self._machine(name, container_id, session, labels))
        return sort_machines(machines)

    def create(self, session_id: str) -> Machine:
        """Create or return the session's isolated container idempotently."""
        session = _session_id(session_id)
        existing = existing_machine(
            self._machines(session), self._installation_id, session, DockerError
        )
        if existing is not None:
            return existing
        labels = labels_for(self._installation_id, session)
        name = machine_name(self._installation_id, session)
        try:
            container_id = self._run(
                "run",
                "--detach",
                "--rm",
                "--pull=never",
                f"--name={name}",
                *(f"--label={label}" for label in self._labels(session)),
                *HARDENED_FLAGS,
                "--pids-limit=16",
                "--memory=32m",
                "--cpus=0.25",
                "--entrypoint=/bin/sleep",
                ALPINE,
                str(self._deadline_seconds),
            )
        except DockerError:
            found = existing_machine(
                self._machines(session), self._installation_id, session, DockerError
            )
            if found is not None:
                return found
            raise
        if not re.fullmatch(HEX64, container_id):
            raise DockerError("invalid Docker container ID")
        return self._machine(name, container_id, session, labels)

    def list_owned(self, session_id: str | None = None) -> list[Machine]:
        """List owned containers for cleanup; Docker rows have no bad names."""
        return self.list(session_id)

    def list(self, session_id: str | None = None) -> list[Machine]:
        session = _session_id(session_id) if session_id is not None else None
        return self._machines(session)

    def delete(self, session_id: str) -> None:
        session = _session_id(session_id)
        self._cleanup(self._labels(session), uncertain=True)

    def _cleanup(self, labels: tuple[str, ...], *, uncertain: bool) -> None:
        containers = self._list(labels)
        if uncertain:
            # A daemon may finish creating the worker after the client exits.
            containers = poll_delays(
                lambda: self._list(labels),
                bool,
                pause=sleep,
            )
        for container in containers:
            try:
                self._run("rm", "--force", container)
            except DockerError:
                # --rm may already have removed the worker at its deadline.
                if container in self._list(labels):
                    raise DockerError("worker removal failed") from None
        if self._list(labels):
            raise DockerError("worker removal could not be confirmed")

    def _image_id(self, reference: str) -> str:
        try:
            image = self._run("image", "inspect", "--format={{.Id}}", reference)
        except DockerError:
            self._run("version")  # Raise again if Docker itself does not answer.
            raise ImageMissing(reference) from None
        if not re.fullmatch(f"sha256:{HEX64}", image):
            raise DockerError("invalid Docker image ID")
        return image

    def _opencode_mount(self) -> str:
        """An image mount is always read-only and exposes no host path."""
        image = self._image_id(OPENCODE_IMAGE)
        # Docker 29.0 and 29.1 fail with "file name too long" on a longer source.
        source = image.removeprefix("sha256:")[:32]
        return f"--mount=type=image,source={source},target={OPENCODE_ROOT}"

    def devcontainer(
        self,
        *,
        opencode: bool = False,
        session_id: str | None = None,
        image: str | None = None,
        limits: Limits = DISPOSABLE,
    ) -> AbstractContextManager[tuple[str, str]]:
        """Name an image of the approved list, or get plain Alpine."""
        reference = ALPINE
        if image is not None:
            reference = IMAGES[image].reference
            self._image_id(reference)
        labels = (
            f"outpost.devcontainer={uuid4().hex}",
            _session_label(session_id or uuid4().hex),
        )
        return self._disposable(
            labels,
            f"--pids-limit={limits.processes}",
            f"--memory={limits.memory_mb}m",
            f"--memory-swap={limits.memory_mb}m",
            f"--cpus={limits.cpus}",
            "--env=HOME=/workspace",
            f"--tmpfs=/workspace:rw,exec,nosuid,nodev,size={limits.workspace_mb}m,mode=1777",
            *(
                (
                    self._opencode_mount(),
                    "--tmpfs=/inbox:rw,noexec,nosuid,nodev,size=17m,mode=0755",
                    "--tmpfs=/outbox:rw,noexec,nosuid,nodev,size=17m,mode=1777,nr_inodes=1024",
                )
                if opencode
                else ()
            ),
            *(
                (
                    f"--tmpfs=/tmp:rw,exec,nosuid,nodev,size={limits.scratch_mb}m,mode=1777",
                )
                if limits.scratch_mb
                else ()
            ),
            "--entrypoint=/bin/sleep",
            reference,
            str(limits.seconds),
        )

    def remove_devcontainer(self, session_id: str, *, uncertain: bool) -> None:
        """Remove a session's container after its worker process is gone."""
        labels = ("outpost.devcontainer", _session_label(session_id))
        self._cleanup(labels, uncertain=uncertain)

    @contextmanager
    def _disposable(
        self, labels: tuple[str, ...], *options: str
    ) -> Generator[tuple[str, str]]:
        uncertain = True
        try:
            cid = self._run(
                "run",
                "--detach",
                "--rm",
                "--pull=never",
                *(f"--label={label}" for label in labels),
                *HARDENED_FLAGS,
                *options,
            )
            if not re.fullmatch(HEX64, cid):
                raise DockerError("invalid Docker container ID")
            uncertain = False
            yield self._host, cid
        finally:
            self._cleanup(labels, uncertain=uncertain)

    def worker(self, session_id: str) -> AbstractContextManager[str]:
        return self._worker(session_id, ALPINE)

    def coding_worker(self, session_id: str) -> AbstractContextManager[str]:
        return self._worker(session_id, CODE_IMAGE)

    @contextmanager
    def _worker(self, session_id: str, image: str) -> Generator[str, None, None]:
        scratch = ("--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=8m,mode=1777",)
        labels = (f"outpost.probe={uuid4().hex}", _session_label(session_id))
        with self._disposable(
            labels,
            "--pids-limit=16",
            "--memory=32m",
            "--cpus=0.25",
            *(scratch if image == CODE_IMAGE else ()),
            "--entrypoint=/bin/sleep",
            image,
            "120",
        ) as (_, container):
            self._active[container] = image
            try:
                yield container
            finally:
                del self._active[container]

    def contact(self, container_id: str, token: str) -> str:
        if container_id not in self._active:
            raise DockerError("invalid Docker container ID")
        return self._run(
            "exec", "-i", container_id, "/bin/sh", "-ec", _READY, data=token + "\n"
        )

    def repair(self, container_id: str, base: bytes) -> bytes:
        """Run the fixed repair on the synthetic probe fixture only."""
        if self._active.get(container_id) != CODE_IMAGE:
            raise DockerError("invalid coding worker ID")
        return _binary(
            "--host",
            self._host,
            "exec",
            "-i",
            container_id,
            "/bin/sh",
            "-ec",
            _REPAIR,
            data=base,
        )
