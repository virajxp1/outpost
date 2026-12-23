"""Cloud creation intent, launch delivery and restart reconciliation."""

import logging
from collections.abc import Callable
from typing import Protocol, runtime_checkable

from pydantic import SecretStr

from outpost.features.handoff import Assignment
from outpost.features.tasks import TaskEngine
from outpost.kernel.compute import (
    ComputeError,
    Machine,
    WorkerBootstrap,
    WorkerTarget,
    machine_name,
    no_confirmed_costs,
    require_installation_id,
)
from outpost.kernel.tasks import State, TaskConflict, TaskRequest

_log = logging.getLogger(__name__)


@runtime_checkable
class CloudAdapter(Protocol):
    """Installation-scoped cloud operations for launch and reconciliation."""

    @property
    def installation_id(self) -> str: ...

    def create(self, session_id: str) -> Machine: ...

    def list_owned(self, session_id: str | None = None) -> list[Machine]: ...

    def delete(self, session_id: str) -> None: ...

    def delete_created(self, session_id: str) -> None: ...

    def delete_machine(self, machine: Machine) -> None: ...

    def bootstrap(
        self,
        machine: Machine,
        job: WorkerBootstrap,
        revoke: Callable[[int, str], None],
    ) -> None: ...


def _delete_owned(
    adapter: CloudAdapter,
    engine: TaskEngine,
    session_id: str,
) -> None:
    created = engine.has_launch_intent(session_id)
    try:
        with engine.blocking():
            if created:
                adapter.delete_created(session_id)
            else:
                adapter.delete(session_id)
    except ComputeError:
        raise OSError("machine deletion failed") from None
    engine.forget_launch_intent(session_id)


def _delete_machine(
    adapter: CloudAdapter,
    engine: TaskEngine,
    machine: Machine,
) -> None:
    try:
        with engine.blocking():
            adapter.delete_machine(machine)
    except ComputeError:
        raise OSError("machine deletion failed") from None


def _idempotent_revoke(engine: TaskEngine) -> Callable[[int, str], None]:
    def revoke(number: int, session_id: str) -> None:
        try:
            engine.revoke_token(number, session_id)
        except TaskConflict:
            # A terminal task already revoked its credential.
            return

    return revoke


class CloudCompute:
    """Persist creation intent before provider calls and deliver one job."""

    def __init__(
        self,
        engine: TaskEngine,
        adapter: CloudAdapter,
        *,
        address: str,
        port: int,
        pin: str,
        live_model: str | None = None,
    ) -> None:
        self._engine = engine
        self._adapter = adapter
        self._installation_id = require_installation_id(adapter.installation_id)
        self._target = WorkerTarget(
            address=address, port=port, pin=pin, live_model=live_model
        )
        self._revoke = _idempotent_revoke(engine)

    def _job(
        self,
        number: int,
        session_id: str,
        token: SecretStr,
        base: str,
        prompt: str,
    ) -> WorkerBootstrap:
        return WorkerBootstrap(
            address=self._target.address,
            port=self._target.port,
            pin=self._target.pin,
            number=number,
            session_id=session_id,
            token=token,
            base=base,
            prompt=prompt,
            live_model=self._target.live_model,
        )

    def launch(
        self, assignment: Assignment, request: TaskRequest, token: SecretStr
    ) -> None:
        job = self._job(
            assignment.number,
            assignment.session_id,
            token,
            assignment.base,
            request.prompt,
        )
        try:
            self._engine.record_launch_intent(
                assignment.number, assignment.session_id, self._installation_id
            )
        except TaskConflict:
            current = self._engine.get(assignment.number)
            if (
                current.managed
                and current.session_id == assignment.session_id
                and current.state in (State.STARTING, State.RUNNING)
            ):
                raise  # Conflicting intent is a real launch failure.
            return  # Cancelled or closed before any provider request.
        try:
            with self._engine.blocking():
                machine = self._adapter.create(assignment.session_id)
        except ComputeError:
            raise OSError("machine creation failed") from None
        try:
            self._engine.acknowledge_launch(assignment.session_id, machine.name)
        except TaskConflict:
            return  # Closed or timed out while creating; cleanup removes machine.
        try:
            self._engine.check_session_active(assignment.number, assignment.session_id)
        except TaskConflict:
            return  # Cancelled or ended before delivery; never deliver the job.
        try:
            with self._engine.blocking():
                self._adapter.bootstrap(machine, job, self._revoke)
        except ComputeError:
            raise OSError("worker bootstrap failed") from None

    def exited(self, session_id: str) -> bool:
        """Only task liveness decides a cloud session is gone."""
        return False

    def stop_calls(self, session_id: str) -> dict[int, int]:
        return no_confirmed_costs(session_id)

    def delete(self, session_id: str) -> None:
        _delete_owned(self._adapter, self._engine, session_id)


class Reconciler:
    """Remove this installation's machines for terminal or unknown sessions."""

    def __init__(self, engine: TaskEngine, adapter: CloudAdapter) -> None:
        self._engine = engine
        self._adapter = adapter
        self._installation_id = require_installation_id(adapter.installation_id)

    def _machines(self) -> list[Machine]:
        with self._engine.blocking():
            return self._adapter.list_owned()

    def _delete_session(self, session_id: str) -> bool:
        try:
            _delete_owned(self._adapter, self._engine, session_id)
        except OSError:
            _log.warning("Machine cleanup pending for session %s", session_id)
            return False
        return True

    def _delete_machine(self, machine: Machine) -> bool:
        try:
            _delete_machine(self._adapter, self._engine, machine)
        except OSError:
            _log.warning("Machine cleanup pending for session %s", machine.session_id)
            return False
        return True

    def reconcile(self) -> bool:
        """Return False only when inventory is unavailable."""
        try:
            machines = self._machines()
        except (ComputeError, OSError):
            _log.warning("Compute inventory unavailable, reconciliation pending")
            return False
        intents = list(self._engine.launch_intents())
        active = self._engine.active_sessions()
        known = {
            intent.session_id: intent
            for intent in intents
            if intent.installation_id == self._installation_id
        }
        orphans = {
            item.session_id
            for item in [*machines, *intents]
            if item.installation_id == self._installation_id
            and item.session_id not in active
        }
        for session_id in sorted(orphans):
            self._delete_session(session_id)
        for machine in machines:
            if machine.installation_id != self._installation_id:
                continue
            if machine.session_id not in active:
                continue
            intent = known.get(machine.session_id)
            canonical = machine_name(self._installation_id, machine.session_id)
            if (
                intent is None
                or not intent.acknowledged
                or intent.machine_name != canonical
                or machine.name != canonical
            ):
                self._delete_machine(machine)
        return True
