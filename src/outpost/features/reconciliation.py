"""Cloud creation intent, launch delivery and restart reconciliation."""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from pydantic import SecretStr

from outpost.features.handoff import Assignment
from outpost.features.tasks import TaskEngine
from outpost.kernel.compute import (
    ComputeAdapter,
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
class CloudAdapter(ComputeAdapter, Protocol):
    """Cloud compute operations for launch and reconciliation."""

    def delete_machine(self, machine: Machine) -> None: ...

    def bootstrap(
        self,
        machine: Machine,
        job: WorkerBootstrap,
        revoke: Callable[[int, str], None],
    ) -> None: ...


def _blocking_call[T](engine: TaskEngine, action: Callable[[], T]) -> T:
    with engine.blocking():
        return action()


def _blocking_delete(
    engine: TaskEngine,
    action: Callable[[], None],
) -> None:
    try:
        _blocking_call(engine, action)
    except ComputeError:
        raise OSError("machine deletion failed") from None


def _delete_owned(
    adapter: CloudAdapter,
    engine: TaskEngine,
    session_id: str,
) -> None:
    _blocking_delete(engine, lambda: adapter.delete(session_id))
    engine.forget_launch_intent(session_id, adapter.installation_id)


def _delete_machine(
    adapter: CloudAdapter,
    engine: TaskEngine,
    machine: Machine,
) -> None:
    _blocking_delete(engine, lambda: adapter.delete_machine(machine))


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

    @property
    def deadline_seconds(self) -> int | None:
        return self._adapter.deadline_seconds

    @property
    def checks(self) -> tuple[str, ...]:
        return ()  # Cloud workers do not serve real repositories yet.

    def _job(
        self,
        number: int,
        session_id: str,
        token: SecretStr,
        base: str,
        prompt: str,
        continued: bool,
    ) -> WorkerBootstrap:
        return WorkerBootstrap.for_target(
            self._target,
            number=number,
            session_id=session_id,
            token=token,
            base=base,
            prompt=prompt,
            continued=continued,
        )

    def _fatal_conflict(self, number: int, session_id: str) -> bool:
        current = self._engine.get(number)
        return (
            current.managed
            and current.session_id == session_id
            and current.state in (State.STARTING, State.RUNNING)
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
            assignment.continued,
        )
        try:
            self._engine.record_launch_intent(
                assignment.number, assignment.session_id, self._installation_id
            )
        except TaskConflict:
            if self._fatal_conflict(assignment.number, assignment.session_id):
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
            if self._fatal_conflict(assignment.number, assignment.session_id):
                raise  # Unexpected machine name or intent is a launch failure.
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
        try:
            visible = _blocking_call(
                self._engine, lambda: self._adapter.list_owned(session_id)
            )
        except ComputeError:
            raise OSError("machine deletion failed") from None
        if not visible:
            return  # Keep the durable intent for a later reconciliation lookup.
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

    def _cleanup(self, session_id: str, machine: Machine | None = None) -> bool:
        try:
            if machine is None:
                _delete_owned(self._adapter, self._engine, session_id)
            else:
                _delete_machine(self._adapter, self._engine, machine)
        except OSError:
            _log.warning("Machine cleanup pending for session %s", session_id)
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
            machine.session_id
            for machine in machines
            if machine.installation_id == self._installation_id
            and machine.session_id not in active
        }
        for session_id in sorted(orphans):
            self._cleanup(session_id)
        for machine in machines:
            if machine.installation_id != self._installation_id:
                continue
            if machine.session_id not in active:
                continue
            intent = known.get(machine.session_id)
            canonical = machine_name(self._installation_id, machine.session_id)
            trusted = (
                intent is not None
                and intent.acknowledged
                and intent.machine_name == canonical
                and machine.name == canonical
            )
            if not trusted or machine.private_address is None:
                if self._cleanup(machine.session_id, machine) and (
                    machine.name == canonical
                ):
                    self._engine.forget_launch_intent(
                        machine.session_id, self._installation_id
                    )
        return True


@dataclass(frozen=True)
class CloudSetup:
    """What a core needs to run sessions on cloud machines instead of locally."""

    adapter: CloudAdapter
    address: str
    port: int
    pin: str
    live_model: str | None = None

    def compose(self, engine: TaskEngine) -> tuple[CloudCompute, Reconciler]:
        """Both parts must share the core's one engine."""
        compute = CloudCompute(
            engine,
            self.adapter,
            address=self.address,
            port=self.port,
            pin=self.pin,
            live_model=self.live_model,
        )
        return compute, Reconciler(engine, self.adapter)
