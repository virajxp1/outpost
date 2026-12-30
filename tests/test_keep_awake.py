"""Keep the Mac awake while at least one task runs (LIVE-10)."""

import logging
import subprocess

import pytest
from pydantic import SecretStr

from outpost.features import keep_awake
from outpost.features.handoff import Assignment
from outpost.features.keep_awake import CAFFEINATE, KeepAwake
from outpost.kernel.tasks import TaskRequest


class FakeProcess:
    def __init__(self) -> None:
        self.returncode: int | None = None
        self.terminated = 0
        self.killed = 0
        self.ignore_terminate = False

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated += 1
        if not self.ignore_terminate:
            self.returncode = -15

    def wait(self, timeout: float) -> int:
        if self.returncode is None:
            raise subprocess.TimeoutExpired("caffeinate", timeout)
        return self.returncode

    def kill(self) -> None:
        self.killed += 1
        self.returncode = -9


class Starter:
    def __init__(self) -> None:
        self.started = 0
        self.processes: list[FakeProcess] = []
        self.failure: Exception | None = None

    def __call__(self) -> FakeProcess:
        if self.failure is not None:
            raise self.failure
        self.started += 1
        process = FakeProcess()
        self.processes.append(process)
        return process

    @property
    def process(self) -> FakeProcess:
        assert len(self.processes) == 1
        return self.processes[0]


class FakeCompute:
    deadline_seconds = 1800

    def __init__(self) -> None:
        self.launches: list[str] = []
        self.deleted: list[str] = []
        self.closed = 0
        self.launch_failure: Exception | None = None
        self.delete_failure: Exception | None = None
        self.close_failure: Exception | None = None

    def launch(
        self, assignment: Assignment, request: TaskRequest, token: SecretStr
    ) -> None:
        if self.launch_failure is not None:
            raise self.launch_failure
        self.launches.append(assignment.session_id)

    def exited(self, session_id: str) -> bool:
        return False

    def stop_calls(self, session_id: str) -> dict[int, int]:
        return {}

    def delete(self, session_id: str) -> None:
        self.deleted.append(session_id)
        if self.delete_failure is not None:
            raise self.delete_failure

    def close(self) -> None:
        self.closed += 1
        if self.close_failure is not None:
            raise self.close_failure


def assignment(session_id: str = "one") -> Assignment:
    return Assignment(1, session_id, "org/repo", "a" * 40)


def request() -> TaskRequest:
    return TaskRequest(
        repository="org/repo", prompt="test", time_limit_seconds=60, budget_cents=10
    )


def guard(
    compute: FakeCompute,
    starter: Starter,
    *,
    platform: str = "darwin",
    available: bool = True,
) -> KeepAwake:
    return KeepAwake(
        compute,
        starter=starter,
        platform=platform,
        available=lambda: available,
    )


def start(keeper: KeepAwake, session_id: str = "one") -> None:
    keeper.launch(assignment(session_id), request(), SecretStr("token"))


# LIVE-10
def test_starts_once_and_stops_after_last_task() -> None:
    compute, starter = FakeCompute(), Starter()
    keeper = guard(compute, starter)
    start(keeper, "one")
    start(keeper, "two")
    assert compute.launches == ["one", "two"]
    assert starter.started == 1
    process = starter.process
    assert process.terminated == 0
    keeper.delete("one")
    assert compute.deleted == ["one"]
    assert process.terminated == 0
    keeper.delete("two")
    assert process.terminated == 1
    assert process.poll() is not None


# LIVE-10
def test_stops_when_cleanup_raises() -> None:
    compute, starter = FakeCompute(), Starter()
    keeper = guard(compute, starter)
    start(keeper)
    process = starter.process
    compute.delete_failure = OSError("cleanup failed")
    with pytest.raises(OSError):
        keeper.delete("one")
    assert process.terminated == 1


# LIVE-10
def test_stops_on_core_shutdown_even_when_close_raises() -> None:
    compute, starter = FakeCompute(), Starter()
    keeper = guard(compute, starter)
    start(keeper)
    process = starter.process
    compute.close_failure = OSError("close failed")
    with pytest.raises(OSError):
        keeper.close()
    assert compute.closed == 1
    assert process.terminated == 1


# LIVE-10
def test_start_failure_does_not_affect_task(
    caplog: pytest.LogCaptureFixture,
) -> None:
    compute, starter = FakeCompute(), Starter()
    starter.failure = OSError("no caffeinate")
    keeper = guard(compute, starter)
    with caplog.at_level(logging.WARNING):
        start(keeper)
        start(keeper, "two")
    assert compute.launches == ["one", "two"]
    assert starter.started == 0
    warnings = [
        record for record in caplog.records if record.levelno >= logging.WARNING
    ]
    assert len(warnings) == 1
    keeper.delete("one")
    keeper.delete("two")


# LIVE-10
def test_missing_caffeinate_warns_once_on_mac(
    caplog: pytest.LogCaptureFixture,
) -> None:
    compute, starter = FakeCompute(), Starter()
    keeper = guard(compute, starter, available=False)
    with caplog.at_level(logging.WARNING):
        start(keeper)
        start(keeper, "two")
    assert compute.launches == ["one", "two"]
    assert starter.started == 0
    assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 1


# LIVE-10
def test_linux_is_a_silent_noop(caplog: pytest.LogCaptureFixture) -> None:
    compute, starter = FakeCompute(), Starter()
    keeper = guard(compute, starter, platform="linux", available=True)
    with caplog.at_level(logging.WARNING):
        start(keeper)
        keeper.delete("one")
        keeper.close()
    assert compute.launches == ["one"] and compute.deleted == ["one"]
    assert starter.started == 0
    assert not caplog.records


# LIVE-10
def test_stops_with_kill_when_terminate_times_out() -> None:
    compute, starter = FakeCompute(), Starter()
    keeper = guard(compute, starter)
    start(keeper)
    process = starter.process
    process.ignore_terminate = True
    keeper.delete("one")
    assert process.terminated == 1
    assert process.killed == 1
    assert process.poll() == -9


# LIVE-10
def test_command_is_fixed_without_secrets() -> None:
    compute = FakeCompute()
    process = FakeProcess()
    popen = FakePopen(process)
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(keep_awake.subprocess, "Popen", popen)
        monkeypatch.setattr(keep_awake.os, "getpid", lambda: 4321)
        keeper = KeepAwake(compute, platform="darwin", available=lambda: True)
        start(keeper, "secret-task-name")
    assert CAFFEINATE == "/usr/bin/caffeinate"
    (call,) = popen.calls
    assert call["args"] == ["/usr/bin/caffeinate", "-i", "-w", "4321"]
    assert call["env"] == {}
    assert call["stdin"] == subprocess.DEVNULL
    assert call["stdout"] == subprocess.DEVNULL
    assert call["stderr"] == subprocess.DEVNULL
    assert call["close_fds"] is True
    assert call["shell"] is False
    assert "secret-task-name" not in repr(call)
    keeper.delete("secret-task-name")


class FakePopen:
    def __init__(self, process: FakeProcess) -> None:
        self.calls: list[dict[str, object]] = []
        self._process = process

    def __call__(self, args: list[str], **kwargs: object) -> FakeProcess:
        self.calls.append({"args": args, **kwargs})
        return self._process


# LIVE-10
def test_failed_task_start_does_not_leave_a_process() -> None:
    compute, starter = FakeCompute(), Starter()
    compute.launch_failure = OSError("worker did not start")
    keeper = guard(compute, starter)
    with pytest.raises(OSError):
        start(keeper)
    assert starter.started == 0
    keeper.delete("one")
    assert starter.started == 0


# LIVE-10
def test_closed_guard_never_starts_again() -> None:
    compute, starter = FakeCompute(), Starter()
    keeper = guard(compute, starter)
    keeper.close()
    start(keeper)
    assert compute.launches == ["one"]
    assert starter.started == 0
