"""Live jump-host channels from the core to one session's devcontainer."""

import logging
import os
import select
import shutil
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from secrets import token_hex
from socket import AF_UNIX, SOCK_STREAM, socket
from threading import Event, Lock, Thread

from outpost.adapters.compute.ssh import PYTHON, Ssh
from outpost.features.access import JumpTarget
from outpost.kernel.compute import machine_name

# A killed core must not leave a client that keeps a channel open.
_BOUND = ("setpriv", "--pdeathsig", "KILL") if sys.platform == "linux" else ()
_log = logging.getLogger(__name__)


@dataclass
class _Channel:
    path: Path
    listener: socket
    command: list[str]
    stop: Event = field(default_factory=Event)
    lock: Lock = field(default_factory=Lock)
    clients: list[subprocess.Popen[bytes]] = field(
        default_factory=list[subprocess.Popen[bytes]]
    )
    thread: Thread | None = None

    def serve(self) -> None:
        while not self.stop.is_set():
            if not select.select([self.listener], [], [], 0.2)[0]:
                continue
            try:
                peer, _ = self.listener.accept()
            except OSError:
                return
            with peer, self.lock:
                if self.stop.is_set():
                    return
                self.clients = [c for c in self.clients if c.poll() is None]
                try:
                    self.clients.append(
                        subprocess.Popen(
                            self.command,
                            stdin=peer.fileno(),
                            stdout=peer.fileno(),
                            stderr=subprocess.DEVNULL,
                        )
                    )
                except OSError:
                    _log.warning("Session channel could not start")

    def close(self) -> None:
        self.stop.set()
        with self.lock:
            clients = list(self.clients)
        for client in clients:
            client.kill()
        for client in clients:
            client.wait(timeout=10)
        if self.thread is not None:
            self.thread.join(timeout=10)
        self.listener.close()
        self.path.unlink(missing_ok=True)


class SshJump:
    """Bridge a private socket on the core to one session's devcontainer.

    The connection ID names the socket `<directory>/<connection>`. Only the
    core user can open it. The devcontainer has no network, so every channel
    runs through `docker exec` on the worker VM.
    """

    def __init__(self, ssh: Ssh, installation_id: str, directory: Path) -> None:
        self._ssh = ssh
        self._installation_id = installation_id
        self._directory = directory
        self._channels: dict[str, _Channel] = {}
        self._lock = Lock()

    def _remote(self, target: JumpTarget, action: str) -> tuple[str, ...]:
        port = (str(target.port),) if target.port is not None else ()
        module = (PYTHON, "-m", "outpost.worker.attach")
        return (*module, target.session, action, *port)

    def open(self, target: JumpTarget) -> str:
        name = machine_name(self._installation_id, target.session)
        # Fail here if the worker or its container is not reachable.
        self._ssh.run(name, target.address, *self._remote(target, "check"))
        self._directory.mkdir(mode=0o700, exist_ok=True)
        connection = f"{target.kind.value}-{token_hex(8)}"
        path = self._directory / connection
        listener = socket(AF_UNIX, SOCK_STREAM)
        try:
            listener.bind(str(path))
            os.chmod(path, 0o600)
            listener.listen(4)
        except OSError:
            listener.close()
            path.unlink(missing_ok=True)
            raise
        remote = self._remote(target, target.kind.value)
        command = [*_BOUND, *self._ssh.command(name, target.address, *remote)]
        channel = _Channel(path, listener, command)
        channel.thread = Thread(target=channel.serve, daemon=True)
        channel.thread.start()
        with self._lock:
            self._channels[connection] = channel
        return connection

    def close(self, connection: str) -> None:
        with self._lock:
            channel = self._channels.get(connection)
        if channel is None:
            return
        channel.close()
        with self._lock:
            self._channels.pop(connection, None)

    def reclaim(self) -> None:
        """Remove sockets left by a killed core. Its SSH clients died with it."""
        with suppress(FileNotFoundError):
            shutil.rmtree(self._directory)
