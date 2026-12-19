"""Local Docker lifecycle for the fixed offline worker probe."""

import os
import re
import subprocess
from collections.abc import Generator
from contextlib import contextmanager
from time import sleep
from uuid import uuid4

_IMAGE = (
    "alpine@sha256:49340b346798875b5592e5d420241f2f9cfba5f47e62ebb1446a1b34734e898f"
)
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


class DockerError(Exception):
    """Docker could not start, verify or remove the local worker."""


def _call(*args: str, data: str = "") -> str:
    try:
        result = subprocess.run(
            ["docker", *args],
            input=data,
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise DockerError("Docker command failed or timed out") from None
    return result.stdout.strip()


def _local_host() -> str:
    host = os.environ.get("DOCKER_HOST") or _call(
        "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"
    )
    if not host.startswith("unix:///"):
        raise DockerError("a local Docker Unix socket is required")
    return host


class Docker:
    def __init__(self) -> None:
        self._host = _local_host()
        self._active: set[str] = set()

    def _run(self, *args: str, data: str = "") -> str:
        return _call("--host", self._host, *args, data=data)

    def _list(self, labels: tuple[str, str]) -> list[str]:
        ids = self._run(
            "ps",
            "--all",
            "--no-trunc",
            "--quiet",
            *(f"--filter=label={label}" for label in labels),
        ).splitlines()
        if any(not re.fullmatch("[0-9a-f]{64}", item) for item in ids):
            raise DockerError("invalid Docker container list")
        return ids

    def _cleanup(self, labels: tuple[str, str], *, uncertain: bool) -> None:
        containers = self._list(labels)
        if uncertain:
            # A daemon may finish creating the worker after the client exits.
            for delay in (0.2, 0.5, 1.0):
                if containers:
                    break
                sleep(delay)
                containers = self._list(labels)
        for container in containers:
            try:
                self._run("rm", "--force", container)
            except DockerError:
                # --rm may already have removed the worker at its deadline.
                if container in self._list(labels):
                    raise DockerError("worker removal failed") from None
        if self._list(labels):
            raise DockerError("worker removal could not be confirmed")

    @contextmanager
    def worker(self, session_id: str) -> Generator[str, None, None]:
        if not re.fullmatch("[0-9a-f]{32}", session_id):
            raise DockerError("invalid session ID")
        labels = (f"outpost.probe={uuid4().hex}", f"outpost.session={session_id}")
        uncertain = True
        try:
            container = self._run(
                "run",
                "--detach",
                "--rm",
                "--pull=never",
                "--network=none",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--user=65534:65534",
                "--log-driver=none",
                "--pids-limit=16",
                "--memory=32m",
                "--cpus=0.25",
                *(f"--label={label}" for label in labels),
                "--entrypoint=/bin/sleep",
                _IMAGE,
                "120",
            )
            if not re.fullmatch("[0-9a-f]{64}", container):
                raise DockerError("invalid Docker container ID")
            uncertain = False
            self._active.add(container)
            try:
                yield container
            finally:
                self._active.discard(container)
        finally:
            self._cleanup(labels, uncertain=uncertain)

    def contact(self, container_id: str, token: str) -> str:
        if container_id not in self._active:
            raise DockerError("invalid Docker container ID")
        return self._run(
            "exec", "-i", container_id, "/bin/sh", "-ec", _READY, data=token + "\n"
        )
