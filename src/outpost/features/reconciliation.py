"""Cloud creation intent, launch delivery and restart reconciliation."""

import logging
from collections.abc import Callable, Iterable
from typing import Protocol, runtime_checkable

from pydantic import SecretStr

from outpost.features.handoff import Assignment
from outpost.features.tasks import TaskEngine
from outpost.kernel.compute import (
    ComputeError,
    Machine,
    WorkerBootstrap,
    no_confirmed_costs,
    require_installation_id,
)
from outpost.kernel.tasks import State, TaskConflict, TaskRequest

_log = logging.getLogger(__name__)


@runtime_checkable
class CloudAdapter(Protocol):
    """Provider operations needed to launch and clean up one cloud machine."""

    @property
    def installation_id(self) -> str: ...

    def create(self, session_id: str) -> Machine: ...

    def delete(self, session_id: str) -> None: ...

    def bootstrap(
        self,
        machine: Machine,
        job: WorkerBootstrap,
        revoke: Callable[[int, str], None],
    ) -> None: ...


@runtime_checkable
class ReconciledAdapter(Protocol):
    """Installation-scoped inventory with idempotent deletion."""

    @property
    def installation_id(self) -> str: ...

    def list(self, session_id: str | None = None) -> list[Machine]: ...

    def delete(self, session_id: str) -> None: ...


@runtime_checkable
class RawInventory(Protocol):
    """Optional adapter view that includes owned bad-address machines."""

    def list_owned(self, session_id: str | None = None) -> list[Machine]: ...


class Scoped(Protocol):
    """A machine or creation intent carrying its installation and session."""

    @property
    def installation_id(self) -> str: ...

    @property
    def session_id(self) -> str: ...


def _delete_owned(
    adapter: CloudAdapter | ReconciledAdapter,
    engine: TaskEngine,
    session_id: str,
) -> None:
    try:
        adapter.delete(session_id)
    except ComputeError:
        raise OSError("machine deletion failed") from None
    finally:
        engine.heartbeat()
    engine.forget_launch_intent(session_id)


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
        self._address = address
        self._port = port
        self._pin = pin
        self._live_model = live_model
        self._revoke = _idempotent_revoke(engine)
        # Validate the shared job target before any provider resource can exist.
        self._job(1, "0" * 32, SecretStr("x"), "0" * 40, "x")

    def _job(
        self,
        number: int,
        session_id: str,
        token: SecretStr,
        base: str,
        prompt: str,
    ) -> WorkerBootstrap:
        return WorkerBootstrap(
            address=self._address,
            port=self._port,
            pin=self._pin,
            number=number,
            session_id=session_id,
            token=token,
            base=base,
            prompt=prompt,
            live_model=self._live_model,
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
            try:
                machine = self._adapter.create(assignment.session_id)
            except ComputeError:
                raise OSError("machine creation failed") from None
        finally:
            self._engine.heartbeat()
        try:
            self._engine.acknowledge_launch(assignment.session_id, machine.name)
        except TaskConflict:
            return  # Task closed while creating; cleanup removes the machine.
        try:
            self._engine.check_session_active(assignment.number, assignment.session_id)
        except TaskConflict:
            return  # Cancelled after acknowledgement; never deliver the job.
        try:
            try:
                self._adapter.bootstrap(machine, job, self._revoke)
            except ComputeError:
                raise OSError("worker bootstrap failed") from None
        finally:
            self._engine.heartbeat()

    def exited(self, session_id: str) -> bool:
        """Only task liveness decides a cloud session is gone."""
        return False

    def stop_calls(self, session_id: str) -> dict[int, int]:
        return no_confirmed_costs(session_id)

    def delete(self, session_id: str) -> None:
        _delete_owned(self._adapter, self._engine, session_id)


class Reconciler:
    """Remove this installation's machines for terminal or unknown sessions."""

    def __init__(self, engine: TaskEngine, adapter: ReconciledAdapter) -> None:
        self._engine = engine
        self._adapter = adapter
        self._installation_id = require_installation_id(adapter.installation_id)

    def _machines(self) -> list[Machine]:
        try:
            if isinstance(self._adapter, RawInventory):
                return self._adapter.list_owned()
            return self._adapter.list()
        finally:
            self._engine.heartbeat()

    def _orphans(self, items: Iterable[Scoped], active: frozenset[str]) -> set[str]:
        return {
            item.session_id
            for item in items
            if item.installation_id == self._installation_id
            and item.session_id not in active
        }

    def _delete(self, session_id: str) -> bool:
        try:
            _delete_owned(self._adapter, self._engine, session_id)
        except OSError:
            _log.warning("Machine cleanup pending for session %s", session_id)
            return False
        return True

    def reconcile(self) -> bool:
        """Return False when an inventory or deletion step needs another pass."""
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
        orphans = self._orphans(machines, active) | self._orphans(intents, active)
        for machine in machines:
            if machine.installation_id != self._installation_id:
                continue
            if machine.session_id not in active:
                continue
            intent = known.get(machine.session_id)
            if (
                intent is None
                or not intent.acknowledged
                or intent.machine_name != machine.name
            ):
                orphans.add(machine.session_id)
        complete = True
        for session_id in sorted(orphans):
            if not self._delete(session_id):
                complete = False
        return complete
