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
    require_installation_id,
)
from outpost.kernel.tasks import TaskConflict, TaskRequest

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

    def launch(
        self, assignment: Assignment, request: TaskRequest, token: SecretStr
    ) -> None:
        try:
            self._engine.record_launch_intent(
                assignment.number, assignment.session_id, self._installation_id
            )
        except TaskConflict:
            return  # Cancelled or closed before any provider request.
        try:
            machine = self._adapter.create(assignment.session_id)
        except ComputeError:
            raise OSError("machine creation failed") from None
        self._engine.acknowledge_launch(assignment.session_id, machine.name)
        job = WorkerBootstrap(
            address=self._address,
            port=self._port,
            pin=self._pin,
            number=assignment.number,
            session_id=assignment.session_id,
            token=token,
            base=assignment.base,
            prompt=request.prompt,
            live_model=self._live_model,
        )
        try:
            self._adapter.bootstrap(machine, job, self._revoke)
        except ComputeError:
            raise OSError("worker bootstrap failed") from None

    def exited(self, session_id: str) -> bool:
        """Only task liveness decides a cloud session is gone."""
        return False

    def stop_calls(self, session_id: str) -> dict[int, int]:
        """The gateway aborts calls on revocation and settles known costs."""
        return {}

    def delete(self, session_id: str) -> None:
        try:
            self._adapter.delete(session_id)
        except ComputeError:
            raise OSError("machine deletion failed") from None
        self._engine.forget_launch_intent(session_id)


class Reconciler:
    """Remove this installation's machines for terminal or unknown sessions."""

    def __init__(
        self,
        engine: TaskEngine,
        adapter: ReconciledAdapter,
        *,
        installation_id: str | None = None,
    ) -> None:
        self._engine = engine
        self._adapter = adapter
        expected = (
            adapter.installation_id if installation_id is None else installation_id
        )
        self._installation_id = require_installation_id(expected)

    def _machines(self) -> list[Machine]:
        if isinstance(self._adapter, RawInventory):
            return self._adapter.list_owned()
        return self._adapter.list()

    def _delete(self, session_id: str) -> bool:
        try:
            self._adapter.delete(session_id)
        except (ComputeError, OSError):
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
        active = self._engine.active_sessions()
        deleted: set[str] = set()
        complete = True
        for machine in machines:
            if machine.installation_id != self._installation_id:
                continue
            if machine.session_id in active:
                continue
            if not self._delete(machine.session_id):
                complete = False
                continue
            deleted.add(machine.session_id)
        for intent in self._engine.launch_intents():
            if intent.installation_id != self._installation_id:
                continue
            if intent.session_id in active:
                continue
            if intent.session_id not in deleted and not self._delete(intent.session_id):
                complete = False
                continue
            self._engine.forget_launch_intent(intent.session_id)
        return complete
