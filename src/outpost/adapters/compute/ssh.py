"""Reach a worker VM from the core over SSH with a pinned host key.

The guest publishes its host key through its metadata server, which no other
machine can write to. The core reads the key back from the Compute Engine API.
"""

import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, sleep

from outpost.kernel.compute import ComputeError, Machine

USER = "outpost"
PYTHON = "/opt/outpost/.venv/bin/python"
BOOT_SECONDS = 240
# A VM may read or write guest attributes about ten times a minute.
_POLL_SECONDS = 7
_ENCODED = re.compile(r"[A-Za-z0-9+/]{68}")


class SshError(ComputeError):
    """The VM could not be reached or refused the command."""


@dataclass(frozen=True)
class Ssh:
    """One identity and the published host key of each machine by name."""

    identity: Path
    directory: Path
    host_key: Callable[[str], str | None]
    user: str = USER
    options: tuple[str, ...] = ()
    clock: Callable[[], float] = monotonic
    pause: Callable[[float], None] = sleep

    def command(self, name: str, address: str, *remote: str) -> list[str]:
        """Remote words reach a shell, so callers pass only fixed or checked text."""
        settings = (
            "BatchMode=yes",
            "IdentitiesOnly=yes",
            "StrictHostKeyChecking=yes",
            f"UserKnownHostsFile={self.directory / name}",
            "GlobalKnownHostsFile=/dev/null",
            "HostKeyAlgorithms=ssh-ed25519",
            f"HostKeyAlias={name}",
            "UpdateHostKeys=no",
            "ForwardAgent=no",
            "ClearAllForwardings=yes",
            "ConnectTimeout=10",
            "ServerAliveInterval=15",
            "ServerAliveCountMax=4",
            "LogLevel=ERROR",
            *self.options,
        )
        return [
            *("ssh", "-T", "-F", "/dev/null", "-i", str(self.identity)),
            *(part for setting in settings for part in ("-o", setting)),
            *("-l", self.user, "--", address, *remote),
        ]

    def run(
        self,
        name: str,
        address: str,
        *remote: str,
        data: bytes = b"",
        timeout: float = 60,
    ) -> bytes:
        try:
            done = subprocess.run(
                self.command(name, address, *remote),
                input=data,
                capture_output=True,
                timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError):
            raise SshError("SSH command failed or timed out") from None
        if done.returncode:
            raise SshError(f"SSH command exited with {done.returncode}")
        return done.stdout

    def connect(
        self, name: str, address: str, *, seconds: float = BOOT_SECONDS
    ) -> None:
        """Pin the host key, then wait until the guest accepts this identity."""
        deadline = self.clock() + seconds
        while (key := self._published(name)) is None:
            self._sleep(deadline, _POLL_SECONDS)
        if _ENCODED.fullmatch(key) is None:
            raise SshError("invalid published host key")
        self.directory.mkdir(mode=0o700, exist_ok=True)
        (self.directory / name).write_text(f"{name} ssh-ed25519 {key}\n")
        while True:
            try:
                self.run(name, address, "true", timeout=20)
                return
            except SshError:
                self._sleep(deadline, 2)

    def _published(self, name: str) -> str | None:
        try:
            return self.host_key(name)
        except (ComputeError, OSError):
            return None  # Retried until the deadline.

    def _sleep(self, deadline: float, seconds: float) -> None:
        if self.clock() + seconds >= deadline:
            raise SshError("the VM did not become reachable in time")
        self.pause(seconds)


class Delivery:
    """Start one worker process on its VM. The job travels only on stdin."""

    def __init__(self, ssh: Ssh) -> None:
        self._ssh = ssh

    def deliver(self, machine: Machine, command: str, payload: bytes) -> None:
        if machine.private_address is None:
            raise SshError("the VM has no private address")
        self._ssh.connect(machine.name, machine.private_address)
        # The guest refuses a second start, so never retry this command.
        self._ssh.run(
            machine.name,
            machine.private_address,
            *(PYTHON, "-m", "outpost.worker.start", *command.split()),
            data=payload,
        )
