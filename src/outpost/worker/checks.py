"""Run the owner's commands, each in its own fresh container.

Nothing that ran before can reach a command: not the agent, not its files outside the
commit and not an earlier command. What a command prints is dropped, because it may
quote the repository.
"""

from collections.abc import Callable
from time import monotonic

from outpost.adapters.compute.devcontainer import MAX_OUTPUT, Snapshot, Worker
from outpost.adapters.compute.docker import (
    CommandFailed,
    CommandTimeout,
    DockerError,
    TooMuchOutput,
)
from outpost.kernel.images import RUN_SECONDS, Environment
from outpost.kernel.stops import Fault, Stop, Stopped, check_text
from outpost.worker import packages

# Test tools that know CI never write new expected results. HOME is not the
# repository, so its files are not a user's settings.
_RUN = 'exec 2>&1; export HOME=/tmp TMPDIR=/tmp CI=true; exec sh -c "$1"'


def run(
    launch: packages.Launch,
    request: packages.Request,
    files: dict[str, str],
    environment: Environment,
    snapshot: Snapshot,
    *,
    base: bool,
    contact: Callable[[], None],
) -> None:
    """Stop at the first command that does not exit with 0.

    `contact` raises once the core has ended the session.
    """
    end = monotonic() + RUN_SECONDS
    folders = environment.folders
    for number, line in enumerate(environment.checks, 1):
        contact()
        try:
            _in_time(end)
            with packages.prepared(
                launch, snapshot, request, files, folders, end
            ) as worker:
                seconds = min(environment.check_seconds, _in_time(end))
                fault = passes(worker, line, seconds)
        except (OSError, DockerError):
            _in_time(end)  # A lack of time looks like any failure.
            raise
        if fault is not None:
            _in_time(end)
            raise Stopped(check_text(number, fault, base=base))
    contact()


def _in_time(end: float) -> float:
    left = end - monotonic()
    if left <= 0:
        raise Stopped(Stop.CHECKS)
    return left


def passes(worker: Worker, line: str, seconds: float) -> Fault | None:
    """Return why the command did not pass. Raise if it could not run."""
    command = ("sh", "-c", _RUN, "check", line)
    try:
        worker.run(command, seconds=seconds, most=MAX_OUTPUT)
    except CommandTimeout:
        return Fault.SLOW
    except TooMuchOutput:
        return Fault.NOISY
    except CommandFailed:
        worker.run(("true",))  # Raise again if the container itself is gone.
        return Fault.FAILED
    return None
