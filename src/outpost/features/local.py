"""Run each session as a local worker process with its own devcontainer."""

import os
import signal
import subprocess
import sys
from collections.abc import Callable
from tempfile import TemporaryFile

from pydantic import SecretStr

from outpost.adapters.compute.docker import Docker, DockerError
from outpost.features.handoff import Assignment
from outpost.kernel.tasks import TaskRequest
from outpost.worker.main import Job

_COMMAND = (sys.executable, "-m", "outpost.worker.main")
# Let the worker find Git and the Docker socket. Withhold all else the core holds.
_ENVIRONMENT = (
    "PATH",
    "HOME",
    "TMPDIR",
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
)


class LocalCompute:
    """Workers outlive a core restart. A new core removes them by session ID."""

    def __init__(
        self,
        endpoint: Callable[[], tuple[str, int]],
        pin: str,
        *,
        command: tuple[str, ...] = _COMMAND,
    ) -> None:
        self._endpoint = endpoint
        self._pin = pin
        self._command = command
        self._workers: dict[str, subprocess.Popen[bytes]] = {}

    def launch(
        self, assignment: Assignment, request: TaskRequest, token: SecretStr
    ) -> None:
        address, port = self._endpoint()
        job = Job(
            address=address,
            port=port,
            pin=self._pin,
            number=assignment.number,
            session_id=assignment.session_id,
            token=token,
            base=assignment.base,
            prompt=request.prompt,
        )
        with TemporaryFile() as data:  # Unlinked, so the token leaves no path.
            data.write(job.encode())
            data.seek(0)
            self._workers[assignment.session_id] = subprocess.Popen(
                self._command,
                stdin=data,
                stdout=subprocess.DEVNULL,
                env={k: os.environ[k] for k in _ENVIRONMENT if k in os.environ},
                start_new_session=True,
            )

    def stop_calls(self, session_id: str) -> dict[int, int]:
        """The gateway aborts calls on revocation and settles known costs itself."""
        return {}

    def delete(self, session_id: str) -> None:
        worker = self._workers.get(session_id)
        # Only a worker that exited by itself has confirmed its own cleanup.
        clean = worker is not None and worker.poll() == 0
        if worker is not None and worker.poll() is None:
            # Include Docker clients, which could still create the container.
            os.killpg(worker.pid, signal.SIGKILL)
            try:
                worker.wait(timeout=10)
            except subprocess.TimeoutExpired:
                raise OSError("Worker did not stop") from None
        try:
            Docker().remove_devcontainer(session_id, uncertain=not clean)
        except DockerError:
            raise OSError("Container removal unconfirmed") from None
        self._workers.pop(session_id, None)

    def close(self) -> None:
        """Remove this process's workers. Skip it to let them outlive a restart."""
        for session_id in list(self._workers):
            self.delete(session_id)
