"""Keep the Mac awake while at least one local task is running."""

import logging
import os
import subprocess
import sys
import time
from collections.abc import Callable
from math import inf
from threading import Lock
from typing import Protocol

from pydantic import SecretStr

from outpost.features.handoff import Assignment
from outpost.features.runner import Compute
from outpost.kernel.tasks import TaskRequest

CAFFEINATE = "/usr/bin/caffeinate"
_RETRY_SECONDS = 60
_log = logging.getLogger(__name__)


class Process(Protocol):
    def poll(self) -> int | None: ...
    def kill(self) -> None: ...
    def wait(self, timeout: float) -> int: ...


class ClosableCompute(Compute, Protocol):
    def close(self) -> None: ...


def _spawn() -> Process:
    # -i stops idle sleep. -w ends the process with the core, even after a crash.
    return subprocess.Popen(
        [CAFFEINATE, "-i", "-w", str(os.getpid())],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={},
        start_new_session=True,  # Ctrl-C must not end it before the workers.
    )


class KeepAwake:
    """Wrap the compute backend, which sees every task start and end.

    A caffeinate problem is logged once and never reaches the task.
    """

    def __init__(
        self,
        compute: ClosableCompute,
        *,
        starter: Callable[[], Process] = _spawn,
        platform: str = sys.platform,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._compute = compute
        self._starter = starter
        self._mac = platform == "darwin"
        self._clock = clock
        self._lock = Lock()  # The runner and the main thread both call in.
        self._sessions: set[str] = set()
        self._process: Process | None = None
        self._retry_at = -inf
        self._warned = False
        self._closed = False

    @property
    def deadline_seconds(self) -> int | None:
        return self._compute.deadline_seconds

    @property
    def checks(self) -> tuple[str, ...]:
        return self._compute.checks

    def launch(
        self, assignment: Assignment, request: TaskRequest, token: SecretStr
    ) -> None:
        self._compute.launch(assignment, request, token)
        with self._lock:
            if not self._closed:
                self._sessions.add(assignment.session_id)
                self._ensure()

    def exited(self, session_id: str) -> bool:
        return self._compute.exited(session_id)

    def stop_calls(self, session_id: str) -> dict[int, int]:
        return self._compute.stop_calls(session_id)

    def delete(self, session_id: str) -> None:
        # The task has ended. A failing cleanup must not keep the Mac awake.
        with self._lock:
            self._sessions.discard(session_id)
            if not self._sessions:
                self._stop()
        self._compute.delete(session_id)

    def check(self) -> None:
        """Replace a process that ended early. Call this regularly."""
        with self._lock:
            self._ensure()

    def close(self) -> None:
        try:
            self._compute.close()
        finally:
            with self._lock:
                self._closed = True
                self._sessions.clear()
                self._stop()

    def _ensure(self) -> None:
        if not self._mac or not self._sessions:
            return
        if self._process is not None:
            if self._process.poll() is None:
                return
            self._process = None
            self._warn("it ended early")
        if self._clock() < self._retry_at:
            return
        self._retry_at = self._clock() + _RETRY_SECONDS
        try:
            self._process = self._starter()
        except Exception as error:
            self._warn(type(error).__name__)

    def _stop(self) -> None:
        process, self._process = self._process, None
        self._retry_at = -inf
        if process is None:
            return
        try:
            process.kill()  # It has nothing to clean up, so do not wait for it.
            process.wait(timeout=1)
        except Exception as error:
            self._warn(type(error).__name__)

    def _warn(self, reason: str) -> None:
        if not self._warned:
            self._warned = True
            _log.warning("caffeinate failed, so the Mac may sleep: %s", reason)
