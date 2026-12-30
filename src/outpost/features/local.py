"""Run each session as a local worker process with its own devcontainer."""

import os
import signal
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from shutil import rmtree
from tempfile import TemporaryFile, gettempdir

from pydantic import SecretStr

from outpost.adapters.compute.docker import DISPOSABLE, REAL, Docker, DockerError
from outpost.features.handoff import Assignment
from outpost.kernel.compute import no_confirmed_costs
from outpost.kernel.images import Environment
from outpost.kernel.tasks import TaskRequest
from outpost.worker.main import Job

_COMMAND = (sys.executable, "-m", "outpost.worker.main")
# Let the worker find Git and the Docker socket. Withhold all else the core holds.
_ENVIRONMENT = (
    "PATH",
    "HOME",
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
)


def _scratch(session_id: str) -> Path:
    """A killed worker cannot clean up, so the core must know where it wrote."""
    return Path(gettempdir()) / f"outpost-{session_id}"


class LocalCompute:
    """A restarted core can remove containers by session ID but cannot kill workers."""

    def __init__(
        self,
        endpoint: Callable[[], tuple[str, int]],
        pin: str,
        *,
        command: tuple[str, ...] = _COMMAND,
        live_model: str | None = None,
        real_repository: bool = False,
        environment: Environment | None = None,
    ) -> None:
        if real_repository != (environment is not None):
            raise ValueError("Only a real repository has the owner's environment")
        limits = REAL if real_repository else DISPOSABLE
        self.deadline_seconds = limits.seconds
        self._environment = environment
        self.checks = environment.checks if environment else ()
        self._endpoint = endpoint
        self._pin = pin
        self._command = command
        self._live_model = live_model
        self._real_repository = real_repository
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
            live_model=self._live_model,
            real_repository=self._real_repository,
            environment=self._environment,
            continued=assignment.continued,
        )
        scratch = _scratch(assignment.session_id)
        scratch.mkdir(mode=0o700)
        environment = {k: os.environ[k] for k in _ENVIRONMENT if k in os.environ}
        with TemporaryFile() as data:  # Unlinked, so the token leaves no path.
            data.write(job.encode())
            data.seek(0)
            self._workers[assignment.session_id] = subprocess.Popen(
                self._command,
                stdin=data,
                stdout=subprocess.DEVNULL,
                env=environment | {"TMPDIR": str(scratch)},
                start_new_session=True,
            )

    def exited(self, session_id: str) -> bool:
        worker = self._workers.get(session_id)
        return worker is not None and worker.poll() is not None

    def stop_calls(self, session_id: str) -> dict[int, int]:
        return no_confirmed_costs(session_id)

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
        scratch = _scratch(session_id)
        if scratch.exists():
            rmtree(scratch)  # An OSError here retries the whole deletion.
        self._workers.pop(session_id, None)

    def close(self) -> None:
        """Remove this process's workers. Skip it to leave them running."""
        failure: OSError | None = None
        for session_id in list(self._workers):
            try:
                self.delete(session_id)
            except OSError as error:
                if failure is None:
                    failure = error
                else:
                    failure.add_note(f"Additional worker cleanup failure: {error}")
        if failure is not None:
            raise failure
