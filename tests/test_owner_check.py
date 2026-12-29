"""The owner's saved check: how long it counts and what ends it early."""

import json
import os
import signal
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from outpost.adapters.github import RepositoryPaused
from outpost.features.owner_check import (
    AGE,
    FILE,
    OWNER_CHECK_SECONDS,
    CheckRunning,
    OwnerCheck,
    Subject,
    record_check,
)
from outpost.features.repo_check import Approvals, Facts, Fault, Result
from outpost.kernel.tasks import owner_reason

DAY = 24 * 3600
NOW = 1_800_000_000.0
SUBJECT = Subject("tester/sample", 4242, 3, 17, Approvals(repository_id=4242))
FACTS = Facts(
    "main", frozenset({"pages"}), {"outpost-branches": "a", "outpost-tags": "b"}
)
READY = Result("tester/sample", "main", "a" * 40, (), (), FACTS)
FAULT = Fault("A4", "The repository has a self-hosted runner", "Remove it.")
REFUSED = replace(READY, faults=(FAULT,))


class Times:
    """The wall clock can jump. The steady one cannot."""

    def __init__(self) -> None:
        self.wall = NOW
        self.steady = 50.0

    def sleep(self, seconds: float) -> None:
        self.wall += seconds
        self.steady += seconds


@pytest.fixture
def times() -> Times:
    return Times()


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    root = tmp_path / "live"
    root.mkdir(mode=0o700)
    return root


def save(
    folder: Path, times: Times, result: Result = READY, subject: Subject = SUBJECT
) -> float | None:
    return record_check(folder, subject, lambda _: result, clock=lambda: times.wall)[1]


def reader(
    folder: Path,
    times: Times,
    subject: Subject = SUBJECT,
) -> OwnerCheck:
    return OwnerCheck(
        folder,
        subject,
        clock=lambda: times.wall,
        steady=lambda: times.steady,
    )


def paused(check: OwnerCheck, reason: str) -> None:
    with pytest.raises(RepositoryPaused, match=reason) as caught:
        check.current()
    assert "--settings with the folder of this core" in str(caught.value)
    status = check.status()
    assert (
        status.until is None and status.problem and status.problem in str(caught.value)
    )


# OCHECK-1
def test_counts_for_24_hours(folder: Path, times: Times) -> None:
    assert OWNER_CHECK_SECONDS == DAY
    assert save(folder, times) == NOW + DAY
    check = reader(folder, times)
    times.sleep(DAY - 1)
    record = check.current()
    assert (record.branch, record.environments) == ("main", ["pages"])
    assert record.rulesets == dict(FACTS.rulesets)
    assert check.status().until == NOW + DAY
    times.sleep(1)
    paused(check, "over 24 hours old")
    # A new check releases it without a restart.
    save(folder, times)
    assert check.current().checked_at == times.wall


# OCHECK-1
def test_age_runs_from_the_start_of_the_check(folder: Path, times: Times) -> None:
    def slow(_: Callable[[], None]) -> Result:
        times.sleep(600)
        return READY

    until = record_check(folder, SUBJECT, slow, clock=lambda: times.wall)[1]
    assert until == NOW + DAY


# OCHECK-2
@pytest.mark.parametrize(
    "subject",
    [
        replace(SUBJECT, repository="tester/other"),
        replace(SUBJECT, repository_id=1),
        replace(SUBJECT, app_id=4),
        replace(SUBJECT, installation_id=18),
        replace(
            SUBJECT,
            approvals=Approvals(
                repository_id=4242, confirmed_apps={"render": "builds-off"}
            ),
        ),
        replace(
            SUBJECT,
            approvals=Approvals(
                repository_id=4242, accepted_workflows={"a.yml": ["a" * 64]}
            ),
        ),
    ],
)
def test_other_settings_do_not_count(
    folder: Path, times: Times, subject: Subject
) -> None:
    save(folder, times)
    paused(reader(folder, times, subject), "for other settings")
    problem = reader(folder, times, subject).status().problem
    assert problem and owner_reason(problem) == problem  # Nothing is cut off.


# OCHECK-3
def test_missing(folder: Path, times: Times) -> None:
    paused(reader(folder, times), "missing or unreadable")


# OCHECK-3
@pytest.mark.parametrize("change", ["empty", "text", "field", "type", "large", "link"])
def test_damaged(folder: Path, times: Times, change: str) -> None:
    save(folder, times)
    file = folder / FILE
    data = json.loads(file.read_bytes())
    match change:
        case "empty":
            file.write_bytes(b"")
        case "text":
            file.write_text("READY")
        case "field":
            file.write_text(json.dumps(data | {"extra": 1}))
        case "type":
            file.write_text(json.dumps(data | {"checked_at": str(NOW)}))
        case "large":
            file.write_text(json.dumps(data) + " " * (1 << 20))
        case _:
            file.rename(folder / "real.json")
            file.symlink_to(folder / "real.json")
    paused(reader(folder, times), "missing or unreadable")


# OCHECK-4
@pytest.mark.parametrize("target", ["file", "folder"])
def test_others_may_not_reach_it(folder: Path, times: Times, target: str) -> None:
    save(folder, times)
    assert (folder / FILE).stat().st_mode & 0o777 == 0o600
    if target == "file":
        (folder / FILE).chmod(0o644)
    else:
        folder.chmod(0o755)
    paused(reader(folder, times), "missing or unreadable")


# OCHECK-5
def test_refused_result_replaces_a_pass(folder: Path, times: Times) -> None:
    save(folder, times)
    assert save(folder, times, REFUSED) is None
    paused(reader(folder, times), "found a fault")


# OCHECK-5
def test_pass_without_its_facts_does_not_count(folder: Path, times: Times) -> None:
    assert save(folder, times, replace(READY, facts=None)) is None
    paused(reader(folder, times), "found a fault")


# OCHECK-5
@pytest.mark.parametrize("fault", [True, False])
def test_crash_during_a_check(folder: Path, times: Times, fault: bool) -> None:
    save(folder, times)
    check = reader(folder, times)

    def crash(found: Callable[[], None]) -> Result:
        check.current()  # The older result counts while the new check runs.
        if fault:
            found()
            paused(check, "did not finish|found a fault")
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        record_check(folder, SUBJECT, crash, clock=lambda: times.wall)
    paused(check, "found a fault" if fault else "did not finish")
    save(folder, times)
    assert check.current()


# OCHECK-5
def test_killed_check(folder: Path, times: Times) -> None:
    """The operating system drops the lock of a dead process."""
    save(folder, times)
    program = """
import os, signal, sys
from pathlib import Path
from test_owner_check import SUBJECT
from outpost.features.owner_check import record_check
record_check(Path(sys.argv[1]), SUBJECT, lambda _: os.kill(os.getpid(), signal.SIGKILL))
"""
    paths = os.pathsep.join(p for p in sys.path if p)
    done = subprocess.run(
        [sys.executable, "-c", program, str(folder)],
        env=dict(os.environ, PYTHONPATH=paths),
    )
    assert done.returncode == -signal.SIGKILL
    paused(reader(folder, times), "did not finish")


# OCHECK-5
def test_dead_check_then_a_running_one(folder: Path, times: Times) -> None:
    """The next check must not bring back the pass that the dead one left."""
    save(folder, times)
    with pytest.raises(ZeroDivisionError):
        record_check(folder, SUBJECT, lambda _: 1 // 0)  # pyright: ignore[reportArgumentType]
    check = reader(folder, times)

    def look(_: Callable[[], None]) -> Result:
        paused(check, "did not finish")
        return READY

    record_check(folder, SUBJECT, look, clock=lambda: times.wall)
    assert check.current()


# OCHECK-5
def test_one_check_at_a_time(
    folder: Path, times: Times, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("outpost.features.owner_check._LOCK_TRIES", 1)

    def second(_: Callable[[], None]) -> Result:
        with pytest.raises(CheckRunning):
            save(folder, times)
        return READY

    record_check(folder, SUBJECT, second, clock=lambda: times.wall)
    assert reader(folder, times).current()


# OCHECK-6
def test_future_date(folder: Path, times: Times) -> None:
    times.wall += 60
    save(folder, times)
    times.wall -= 60
    paused(reader(folder, times), "dated in the future")


# OCHECK-6
def test_clock_set_back_while_the_core_runs(folder: Path, times: Times) -> None:
    save(folder, times)
    check = reader(folder, times)
    times.sleep(DAY - 10)
    assert check.current()
    times.wall = NOW + 5  # Someone sets the clock back almost a day.
    assert check.current()
    times.sleep(10)
    paused(check, "over 24 hours old")


# OCHECK-6
def test_wall_clock_counts_sleep(folder: Path, times: Times) -> None:
    """The steady clock can stand still while the computer sleeps."""
    save(folder, times)
    check = reader(folder, times)
    times.wall += DAY
    paused(check, "over 24 hours old")


# OCHECK-6
def test_clock_set_back_between_runs(folder: Path, times: Times) -> None:
    """A restart must not give an old check its hours back."""
    save(folder, times)
    check = reader(folder, times)
    times.sleep(20 * 3600)
    assert check.current()
    times.wall -= 19 * 3600
    times.sleep(3600)
    assert check.current()
    restarted = reader(folder, times)
    until = restarted.status().until
    assert until and until - times.wall < 3 * 3600 + 60
    times.sleep(3 * 3600)
    paused(restarted, "over 24 hours old")
    paused(reader(folder, times), "over 24 hours old")
    save(folder, times)
    assert reader(folder, times).current()


# OCHECK-6
@pytest.mark.parametrize("damage", ["text", "open", "folder"])
def test_unreadable_age(folder: Path, times: Times, damage: str) -> None:
    save(folder, times)
    times.sleep(3600)
    assert reader(folder, times).current()
    path = folder / AGE
    if damage == "text":
        path.write_text("{}")
    elif damage == "open":
        path.chmod(0o644)
    else:
        path.unlink()
        path.mkdir()
    paused(reader(folder, times), "age is unreadable")
    if damage != "folder":
        save(folder, times)
        assert reader(folder, times).current()
