import subprocess
from functools import partial
from importlib.metadata import version
from pathlib import Path

import pytest
from support import Clock, accept, core
from typer.testing import CliRunner

from outpost.features.tasks import TaskEngine
from outpost.kernel.tasks import Signal
from outpost.surfaces.cli import app


# CLI-1
def test_installed_version() -> None:
    result = subprocess.run(
        ["outpost", "--version"], check=True, capture_output=True, text=True
    )
    assert result.stdout.strip() == f"outpost {version('outpost')}"


# CLI-2
def test_rejects_unknown_commands() -> None:
    result = subprocess.run(["outpost", "unknown"], capture_output=True, text=True)
    assert result.returncode == 2
    assert "unknown" in result.stderr


def run_task(
    path: Path, *args: str, prompt: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["outpost", *args, "--db", str(path)],
        input=prompt,
        capture_output=True,
        text=True,
    )


SUBMIT = ("submit", "team/repo", "--seconds", "600", "--budget-cents", "50")


# CLI-3
def test_owner_commands(tmp_path: Path) -> None:
    path = tmp_path / "queue.db"
    result = run_task(path, *SUBMIT, prompt="private task")
    assert result.returncode == 0
    assert result.stdout.strip() == "1 QUEUED team/repo"
    assert path.stat().st_mode & 0o077 == 0
    assert run_task(path, "status", "1").stdout == result.stdout
    for _ in range(2):
        cancelled = run_task(path, "cancel", "1")
        assert cancelled.returncode == 0
        assert cancelled.stdout.strip() == "1 CANCELLED team/repo"
    assert core(path, capacity=1).claim() is None
    assert "private task" not in result.stdout + result.stderr


# CLI-4
def test_task_errors(tmp_path: Path) -> None:
    path = tmp_path / "queue.db"
    for args, prompt in [(SUBMIT, "  "), ((*SUBMIT[:-1], "0"), "private task")]:
        result = run_task(path, *args, prompt=prompt)
        assert result.returncode == 2
        assert "private task" not in result.stderr
        assert not path.exists()
    missing = run_task(path, "status", "1")
    assert missing.returncode == 1 and "not found" in missing.stderr
    assert not path.exists()
    foreign = tmp_path / "notes.txt"
    foreign.write_bytes(b"")
    for command in ("status", "cancel"):
        refused = run_task(foreign, command, "1")
        assert refused.returncode == 1 and "Cannot use" in refused.stderr
    assert foreign.read_bytes() == b""
    storage = run_task(tmp_path, *SUBMIT, prompt="private task")
    assert storage.returncode == 1
    assert "private task" not in storage.stderr
    assert "Traceback" not in storage.stderr


# CLI-3, CLI-4
@pytest.mark.usefixtures("validation_cli")
def test_shipping_status(tmp_path: Path) -> None:
    path = tmp_path / "queue.db"
    assert run_task(path, *SUBMIT, prompt="test").returncode == 0
    engine = core(path, capacity=1, clock=Clock())
    task = engine.claim()
    assert task and task.session_id
    engine.signal(1, task.session_id, Signal.READY)
    accept(engine, 1, task.session_id)
    refused = run_task(path, "cancel", "1")
    assert refused.returncode == 1 and "SHIPPING" in refused.stderr
    url = "https://github.com/team/repo/pull/5"
    engine.finish_publication(1, url)
    assert (
        run_task(path, "status", "1").stdout.strip() == f"1 SUCCEEDED team/repo {url}"
    )
    assert run_task(path, "cancel", "99").returncode == 1


# CLI-5
def test_help() -> None:
    for args in ([], ["--help"]):
        result = subprocess.run(["outpost", *args], capture_output=True, text=True)
        assert result.returncode == 0
        for command in ("submit", "cancel", "status", "budget"):
            assert command in result.stdout


# CLI-6
def test_daily_budget(
    tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "queue.db"
    assert run_task(path, *SUBMIT, prompt="test").returncode == 0
    engine = TaskEngine(path, capacity=1, clock=clock, admit=lambda _: "a" * 40)

    # Freeze both sides of the usage query so midnight cannot split the test.
    monkeypatch.setattr(
        "outpost.features.tasks.TaskEngine", partial(TaskEngine, clock=clock)
    )

    def usage() -> str:
        result = CliRunner().invoke(app, ["budget", "--db", str(path)])
        assert result.exit_code == 0
        return result.stdout.strip()

    assert usage() == "UTC daily limit unset, used 0 cents"
    result = run_task(path, "budget", "--set-cents", "50")
    assert result.returncode == 0
    assert result.stdout.strip() == "UTC daily limit set to 50 cents"
    task = engine.claim()
    assert task and task.session_id
    reservation = engine.reserve(task.number, task.session_id, 40)
    assert reservation
    assert usage() == "UTC daily limit 50 cents, used 40 cents"
    engine.settle(reservation, 15)
    assert run_task(path, "budget", "--set-cents", "10").returncode == 0
    assert usage() == "UTC daily limit 10 cents, used 15 cents"
    assert engine.reserve(task.number, task.session_id, 1) is None


# CLI-7
def test_budget_errors(tmp_path: Path) -> None:
    path = tmp_path / "queue.db"
    assert run_task(path, "budget").returncode == 1
    for invalid in ("0", "-1", "1.5", str(2**31)):
        assert run_task(path, "budget", "--set-cents", invalid).returncode == 2
    assert not path.exists()
    foreign = tmp_path / "notes"
    foreign.touch()
    assert run_task(foreign, "budget").returncode == 1
    assert foreign.read_bytes() == b""
    assert run_task(path, "budget", "--set-cents", str(2**31 - 1)).returncode == 0
    assert TaskEngine(path).daily_budget() == 2**31 - 1
    assert path.stat().st_mode & 0o077 == 0


# CLI-15
def test_files_require_core(tmp_path: Path) -> None:
    for args in (["send", "1", "x"], ["files", "1"], ["fetch", "1", "x", "y"]):
        result = CliRunner().invoke(app, args + ["--db", str(tmp_path / "db")])
        assert result.exit_code == 2
    assert not (tmp_path / "db").exists()
