"""Keep the Mac awake while at least one task runs (LIVE-10)."""

import logging
import subprocess
from pathlib import Path

import pytest
from pydantic import SecretStr

from outpost.features import keep_awake
from outpost.features.handoff import Assignment
from outpost.features.keep_awake import CAFFEINATE, KeepAwake
from outpost.kernel.tasks import TaskRequest


class FakeProcess:
    def __init__(self) -> None:
        self.returncode: int | None = None
        self.killed = 0
        self.stuck = False

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float) -> int:
        if self.returncode is None:
            raise subprocess.TimeoutExpired("caffeinate", timeout)
        return self.returncode

    def kill(self) -> None:
        self.killed += 1
        if not self.stuck:
            self.returncode = -9


class Starter:
    def __init__(self) -> None:
        self.attempts = 0
        self.processes: list[FakeProcess] = []
        self.failure: Exception | None = None

    def __call__(self) -> FakeProcess:
        self.attempts += 1
        if self.failure is not None:
            raise self.failure
        process = FakeProcess()
        self.processes.append(process)
        return process

    @property
    def started(self) -> int:
        return len(self.processes)

    @property
    def process(self) -> FakeProcess:
        assert len(self.processes) == 1
        return self.processes[0]


class FakeCompute:
    deadline_seconds = 1800
    checks: tuple[str, ...] = ("npm test",)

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


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def guard(
    compute: FakeCompute,
    starter: Starter,
    *,
    platform: str = "darwin",
    clock: Clock | None = None,
) -> KeepAwake:
    return KeepAwake(
        compute, starter=starter, platform=platform, clock=clock or Clock()
    )


def warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


def start(keeper: KeepAwake, session_id: str = "one") -> None:
    keeper.launch(assignment(session_id), request(), SecretStr("token"))


# CHECK-6
def test_passes_on_the_settings_of_the_backend() -> None:
    """The core stores the checks at the claim and names them in the draft."""
    compute = FakeCompute()
    keeper = guard(compute, Starter())
    assert keeper.checks == compute.checks
    assert keeper.deadline_seconds == compute.deadline_seconds


# LIVE-10
def test_starts_once_and_stops_after_last_task() -> None:
    compute, starter = FakeCompute(), Starter()
    keeper = guard(compute, starter)
    start(keeper, "one")
    start(keeper, "two")
    assert compute.launches == ["one", "two"]
    assert starter.started == 1
    process = starter.process
    assert process.killed == 0
    keeper.delete("one")
    assert compute.deleted == ["one"]
    assert process.killed == 0
    keeper.delete("two")
    assert process.killed == 1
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
    assert process.killed == 1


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
    assert process.killed == 1


# LIVE-10
def test_start_failure_does_not_affect_task(
    caplog: pytest.LogCaptureFixture,
) -> None:
    compute, starter, clock = FakeCompute(), Starter(), Clock()
    starter.failure = OSError("no process left")
    keeper = guard(compute, starter, clock=clock)
    start(keeper, "one")
    start(keeper, "two")
    keeper.check()
    assert compute.launches == ["one", "two"]
    assert starter.attempts == 1
    # A passing fault must not switch this off for the rest of the run.
    clock.now = 60
    keeper.check()
    assert starter.attempts == 2
    starter.failure, clock.now = None, 120
    keeper.check()
    assert starter.started == 1
    assert len(warnings(caplog)) == 1
    keeper.close()
    assert starter.process.killed == 1


# LIVE-10
def test_missing_caffeinate_warns_once(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(keep_awake, "CAFFEINATE", str(tmp_path / "missing"))
    compute = FakeCompute()
    keeper = KeepAwake(compute, platform="darwin")
    start(keeper, "one")
    keeper.delete("one")
    start(keeper, "two")
    keeper.delete("two")
    assert compute.launches == compute.deleted == ["one", "two"]
    (warning,) = warnings(caplog)
    assert "FileNotFoundError" in warning


# LIVE-10
def test_replaces_a_process_that_ended_early(
    caplog: pytest.LogCaptureFixture,
) -> None:
    compute, starter, clock = FakeCompute(), Starter(), Clock()
    keeper = guard(compute, starter, clock=clock)
    keeper.check()
    assert starter.started == 0
    start(keeper)
    keeper.check()
    assert starter.started == 1
    # Do not start one every second if it always ends at once.
    starter.processes[0].returncode = 1
    keeper.check()
    assert starter.started == 1
    clock.now = 60
    keeper.check()
    assert starter.started == 2
    starter.processes[1].returncode, clock.now = 1, 120
    keeper.check()
    assert starter.started == 3
    assert len(warnings(caplog)) == 1
    keeper.delete("one")
    assert starter.processes[2].killed == 1
    keeper.check()
    assert starter.started == 3


# LIVE-10
def test_next_task_starts_a_new_process_at_once() -> None:
    compute, starter = FakeCompute(), Starter()
    keeper = guard(compute, starter)
    start(keeper, "one")
    keeper.delete("one")
    start(keeper, "two")
    first, second = starter.processes
    assert first.killed == 1 and second.poll() is None


# LIVE-10
def test_linux_is_a_silent_noop(caplog: pytest.LogCaptureFixture) -> None:
    compute, starter = FakeCompute(), Starter()
    keeper = guard(compute, starter, platform="linux")
    start(keeper)
    keeper.check()
    keeper.delete("one")
    keeper.close()
    assert compute.launches == ["one"] and compute.deleted == ["one"]
    assert starter.attempts == 0
    assert not caplog.records


# LIVE-10
def test_stop_failure_does_not_affect_cleanup(
    caplog: pytest.LogCaptureFixture,
) -> None:
    compute, starter = FakeCompute(), Starter()
    keeper = guard(compute, starter)
    start(keeper)
    starter.process.stuck = True
    keeper.delete("one")
    assert compute.deleted == ["one"] and starter.process.killed == 1
    assert len(warnings(caplog)) == 1


# LIVE-10
def test_command_is_fixed_without_secrets() -> None:
    compute = FakeCompute()
    process = FakeProcess()
    popen = FakePopen(process)
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(keep_awake.subprocess, "Popen", popen)
        monkeypatch.setattr(keep_awake.os, "getpid", lambda: 4321)
        keeper = KeepAwake(compute, platform="darwin")
        start(keeper, "secret-task-name")
    assert CAFFEINATE == "/usr/bin/caffeinate"
    (call,) = popen.calls
    assert call["args"] == ["/usr/bin/caffeinate", "-i", "-w", "4321"]
    assert call["env"] == {}
    assert not call.get("shell")
    # Ctrl-C reaches the core's group. The core itself must end this process.
    assert call["start_new_session"] is True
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
