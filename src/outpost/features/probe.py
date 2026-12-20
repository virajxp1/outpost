"""Exercise Docker with a dedicated, disposable local queue."""

from outpost.adapters.compute.docker import Docker, DockerError
from outpost.adapters.git import BundleError
from outpost.features.repair import verify_repair
from outpost.features.tasks import SessionDenied, TaskEngine
from outpost.kernel.tasks import Signal, State, TaskConflict


def run_probe(engine: TaskEngine, docker: Docker, *, code: bool = False) -> bool:
    """Claim one synthetic task. Never point this check at the owner's queue."""
    task = engine.claim(probe=True)
    if task is None:
        return False
    number, session = task.number, task.session_id
    assert session is not None
    try:
        token = engine.issue_token(number, session).get_secret_value()
        launch = docker.coding_worker if code else docker.worker
        with launch(session) as container:
            for signal in (Signal.READY, Signal.HEARTBEAT):
                received = docker.contact(container, token)
                state = engine.worker_contact(number, session, received, signal)
                if state != State.RUNNING:
                    raise DockerError("worker did not reach RUNNING")
            if code:
                verify_repair(docker, container, number)
            else:
                engine.cancel(number)
                try:
                    engine.worker_contact(number, session, token, Signal.HEARTBEAT)
                except SessionDenied:
                    return True
                raise DockerError("cancelled session still has access")
        engine.check_worker(number, session, token)
        if engine.signal(number, session, Signal.WORK_ACCEPTED).state != State.SHIPPING:
            raise DockerError("work was not accepted")
        return True
    except (BundleError, OSError, DockerError, SessionDenied, TaskConflict):
        # Failure must not overwrite cancellation or a timeout that won the race.
        try:
            engine.signal(number, session, Signal.FAILURE)
        except TaskConflict:
            if engine.get(number).state in (State.STARTING, State.RUNNING):
                raise
        raise
