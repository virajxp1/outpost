"""Keep the Mac awake while at least one local task is running."""

import logging
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from threading import Lock
from typing import Protocol

from pydantic import SecretStr

from outpost.features.handoff import Assignment
from outpost.kernel.tasks import TaskRequest

CAFFEINATE = "/usr/bin/caffeinate"
_log = logging.getLogger(__name__)


class Process(Protocol):
    def poll(self) -> int | None: ...
    def terminate(self) -> None: ...
    def wait(self, timeout: float) -> int: ...
    def kill(self) -> None: ...


class Compute(Protocol):
    @property
    def deadline_seconds(self) -> int | None: ...

    def launch(
        self, assignment: Assignment, request: TaskRequest, token: SecretStr
    ) -> None: ...
    def exited(self, session_id: str) -> bool: ...
    def stop_calls(self, session_id: str) -> dict[int, int]: ...
    def delete(self, session_id: str) -> None: ...


class _ClosableCompute(Compute, Protocol):
    def close(self) -> None: ...


def _spawn() -> Process:
    return subprocess.Popen(
        [CAFFEINATE, "-i", "-w", str(os.getpid())],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={},
        close_fds=True,
        shell=False,
    )


def _available() -> bool:
    return Path(CAFFEINATE).is_file()


class KeepAwake:
    """Run one caffeinate child while at least one launched task is active.

    Delegates the compute operations so the live core only needs to wrap its
    backend. A failure to start or stop caffeinate is logged and ignored.
    """

    def __init__(
        self,
        compute: _ClosableCompute,
        *,
        starter: Callable[[], Process] | None = None,
        platform: str = sys.platform,
        available: Callable[[], bool] = _available,
    ) -> None:
        self._compute = compute
        self._starter = starter
        self._platform = platform
        self._available = available
        self._lock = Lock()
        self._tasks: set[str] = set()
        self._process: Process | None = None
        self._unavailable = False
        self._closed = False

    @property
    def deadline_seconds(self) -> int | None:
        return self._compute.deadline_seconds

    def launch(
        self, assignment: Assignment, request: TaskRequest, token: SecretStr
    ) -> None:
        self._compute.launch(assignment, request, token)
        self._hold(assignment.session_id)

    def exited(self, session_id: str) -> bool:
        return self._compute.exited(session_id)

    def stop_calls(self, session_id: str) -> dict[int, int]:
        return self._compute.stop_calls(session_id)

    def delete(self, session_id: str) -> None:
        self._release(session_id)
        self._compute.delete(session_id)

    def close(self) -> None:
        try:
            self._compute.close()
        finally:
            with self._lock:
                self._closed = True
                self._tasks.clear()
                self._stop()

    def _hold(self, session_id: str) -> None:
        with self._lock:
            if self._closed:
                return
            self._tasks.add(session_id)
            self._ensure()

    def _release(self, session_id: str) -> None:
        with self._lock:
            self._tasks.discard(session_id)
            if not self._tasks:
                self._stop()

    def _ensure(self) -> None:
        if self._process is not None and self._process.poll() is not None:
            self._process = None
        if self._process is not None or self._unavailable:
            return
        if self._platform != "darwin":
            self._unavailable = True
            return
        try:
            if not self._available():
                self._fail("caffeinate is missing")
                return
            starter = _spawn if self._starter is None else self._starter
            self._process = starter()
        except Exception:
            self._fail("caffeinate failed to start")

    def _fail(self, reason: str) -> None:
        self._unavailable = True
        _log.warning("%s; sleep prevention is off", reason)

    def _stop(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        try:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
        except Exception:
            _log.warning("Could not stop caffeinate")
