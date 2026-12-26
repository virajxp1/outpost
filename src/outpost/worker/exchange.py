"""Best-effort file delivery during a single active worker session."""

from collections.abc import Callable
from dataclasses import dataclass, field
from time import monotonic

from outpost.adapters.compute.devcontainer import Worker
from outpost.kernel.compute import ComputeError
from outpost.kernel.files import (
    MAX_BYTES,
    MAX_TASK_BYTES,
    MAX_TASK_FILES,
    listing,
    transfer_deadline,
    valid_name,
)

_FAILURE = (ValueError, ComputeError, OSError, RecursionError)
_TRANSFER_SECONDS = 30


@dataclass
class Exchange:
    worker: Worker
    request: Callable[[str, bytes], bytes]
    progress: Callable[[bytes], None]
    staged: set[str] = field(default_factory=set)

    def refresh(self) -> None:
        deadline = monotonic() + _TRANSFER_SECONDS
        token = transfer_deadline.set(deadline)
        try:
            failed = self._refresh(deadline)
        finally:
            transfer_deadline.reset(token)
        if failed:
            self.progress(b"file transfer incomplete")

    def _refresh(self, deadline: float) -> bool:
        try:
            entries = listing(self.request("files", b""))
        except PermissionError:
            raise
        except _FAILURE:
            return True
        failed = False
        for name, size in entries.items():
            try:
                if name in self.staged:
                    continue
                if monotonic() >= deadline:
                    return True
                data = self.request("files/" + name, b"")
                if len(data) != size:
                    raise ValueError
                self.worker.stage(name, data)
                self.staged.add(name)
            except PermissionError:
                raise
            except TimeoutError:
                return True
            except _FAILURE:
                failed = True
        return failed

    def collect(self) -> None:
        deadline = monotonic() + _TRANSFER_SECONDS
        token = transfer_deadline.set(deadline)
        try:
            failed = self._collect(deadline)
        except (ComputeError, TimeoutError):
            failed = True
        finally:
            transfer_deadline.reset(token)
        if failed:
            self.progress(b"file transfer incomplete")

    def _collect(self, deadline: float) -> bool:
        paths = self.worker.freeze_outputs()
        remaining = MAX_TASK_BYTES
        failed = False
        for index, path in enumerate(paths.split(b"\0")[:-1]):
            if index >= MAX_TASK_FILES or monotonic() >= deadline:
                failed = True
                break
            try:
                name = path.removeprefix(b"./").decode("ascii").removesuffix(".ready")
                if not path.endswith(b".ready") or not valid_name(name):
                    raise ValueError
                data = self.worker.output(name)
                if len(data) > min(MAX_BYTES, remaining):
                    raise ValueError
                remaining -= len(data)
                # An interrupted PUT may already have committed. Never resend.
                self.request("put/" + name, data)
            except (PermissionError, TimeoutError):
                raise
            except _FAILURE:
                failed = True
        return failed
