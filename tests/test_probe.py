"""Offline canary tests for PROBE-1 and PROBE-2."""

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest
from support import core

from outpost.adapters.compute.docker import Docker, DockerError
from outpost.features.probe import run_probe
from outpost.features.sessions import SessionDenied
from outpost.kernel.tasks import Signal, State, TaskRequest


class FakeDocker(Docker):
    def __init__(self, *, response: str | None = None, fail_launch: bool = False):
        self.fail_cleanup = False
        self.response = response
        self.fail_launch = fail_launch
        self.worker_calls = 0
        self.contact_tokens: list[str] = []
        self.cleaned = 0

    @contextmanager
    def worker(self, session_id: str) -> Generator[str, None, None]:
        self.worker_calls += 1
        if self.fail_launch:
            raise DockerError("launch failed")
        try:
            yield f"container-{session_id}"
        finally:
            self.cleaned += 1
            if self.fail_cleanup:
                raise DockerError("worker removal failed")

    def contact(self, container_id: str, token: str) -> str:
        self.contact_tokens.append(token)
        return token if self.response is None else self.response


def _engine(tmp_path: Path):
    engine = core(tmp_path / "probe.sqlite", capacity=1)
    engine.submit_probe(
        TaskRequest(
            repository="org/repo",
            prompt="probe",
            time_limit_seconds=120,
            budget_cents=100,
        )
    )
    return engine


def test_cancelled_queued_task_does_not_start_docker(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    task = engine.get(1)
    engine.cancel(task.number)
    docker = FakeDocker()

    assert run_probe(engine, docker) is False
    assert docker.worker_calls == 0
    assert docker.contact_tokens == []
    assert docker.cleaned == 0


def test_probe_authenticates_cancels_denies_and_cleans_container(
    tmp_path: Path,
) -> None:
    engine = _engine(tmp_path)
    docker = FakeDocker()

    assert run_probe(engine, docker) is True

    task = engine.get(1)
    states = [event.state for event in engine.history(task.number)]
    assert states == [State.QUEUED, State.STARTING, State.RUNNING, State.CANCELLED]
    assert docker.worker_calls == 1
    assert docker.cleaned == 1
    assert len(docker.contact_tokens) == 2
    assert len(set(docker.contact_tokens)) == 1
    assert task.session_id is not None
    with pytest.raises(SessionDenied):
        engine.worker_contact(
            task.number,
            task.session_id,
            docker.contact_tokens[0],
            Signal.HEARTBEAT,
        )


def test_bad_worker_token_fails_probe_and_cleans_container(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    docker = FakeDocker(response="invalid-token")

    with pytest.raises(SessionDenied):
        run_probe(engine, docker)

    task = engine.get(1)
    assert task.state is State.FAILED
    assert docker.worker_calls == 1
    assert docker.cleaned == 1


def test_docker_launch_failure_fails_task_and_cleans_up(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    docker = FakeDocker(fail_launch=True)

    with pytest.raises(DockerError):
        run_probe(engine, docker)

    task = engine.get(1)
    assert task.state is State.FAILED
    assert docker.worker_calls == 1
    assert docker.contact_tokens == []
    assert docker.cleaned == 0


# CLI-8
def test_probe_command(monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from outpost.surfaces.cli import app

    fake = FakeDocker()
    monkeypatch.setattr("outpost.adapters.compute.docker.Docker", lambda: fake)
    result = CliRunner().invoke(app, ["docker-check"])
    assert result.exit_code == 0
    assert "container removed" in result.stdout
    assert fake.cleaned == 1
    assert fake.contact_tokens[0] not in result.output
    fake.fail_cleanup = True
    failed = CliRunner().invoke(app, ["docker-check"])
    assert failed.exit_code == 1
    assert "worker removal failed" in failed.stderr
    assert "passed" not in failed.output
    assert fake.contact_tokens[-1] not in failed.output


# CLI-8
def test_missing_docker(tmp_path: Path) -> None:
    import os
    import subprocess
    from shutil import which

    command = which("outpost")
    assert command
    env = dict(os.environ, PATH=str(tmp_path))
    env.pop("DOCKER_HOST", None)
    result = subprocess.run(
        [command, "docker-check"], capture_output=True, text=True, env=env
    )
    assert result.returncode == 1
    assert "Docker check failed" in result.stderr
    assert "Traceback" not in result.stderr
    assert not result.stdout


class CodingDocker(FakeDocker):
    coding_worker = FakeDocker.worker

    def __init__(self, repo: Path, *, fault: str = ""):
        super().__init__()
        self.repo = repo
        self.fault = fault
        self.repairs = 0

    def repair(self, container_id: str, base: bytes) -> bytes:
        from outpost.adapters.git import git

        self.repairs += 1
        if self.fault == "malformed":
            return b"private invalid result"
        path = self.repo / "input.bundle"
        path.write_bytes(base)
        git(self.repo, "clone", "--template=", "-b", "base", str(path), "worker")
        work = self.repo / "worker"
        git(work, "switch", "-c", "result")
        source = work / "sum.py"
        assert "a - b" in source.read_text()
        source.write_text(source.read_text().replace("a - b", "a + b"))
        if self.fault == "extra":
            (work / "unexpected").write_text("extra")
        git(work, "add", ".")
        git(
            work,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-m",
            "repair",
        )
        return git(work, "bundle", "create", "--version=2", "-", "refs/heads/result")


# PROBE-3
@pytest.mark.usefixtures("validation_cli")
def test_repair_reaches_shipping(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    docker = CodingDocker(tmp_path)
    assert run_probe(engine, docker, code=True)
    assert docker.cleaned == docker.repairs == 1
    assert [event.state for event in engine.history(1)] == [
        State.QUEUED,
        State.STARTING,
        State.RUNNING,
        State.SHIPPING,
    ]
    assert engine.get(1).draft_url is None
    assert engine.pending_publications() == []
    assert engine.accepted_work(1) is None


# PROBE-3
@pytest.mark.parametrize("fault", ["extra", "malformed", "cleanup", "auth"])
@pytest.mark.usefixtures("validation_cli")
def test_repair_failure(tmp_path: Path, fault: str) -> None:
    from outpost.features.bundles import BundleError

    engine = _engine(tmp_path)
    docker = CodingDocker(tmp_path, fault=fault)
    docker.fail_cleanup = fault == "cleanup"
    if fault == "auth":
        docker.response = "bad"
    error = {"auth": SessionDenied, "cleanup": DockerError}.get(fault, BundleError)
    with pytest.raises(error):
        run_probe(engine, docker, code=True)
    assert docker.cleaned == 1
    assert docker.repairs == (0 if fault == "auth" else 1)
    assert engine.get(1).state == State.FAILED


# PROBE-3
@pytest.mark.usefixtures("validation_cli")
def test_cancel_during_repair(tmp_path: Path) -> None:
    engine = _engine(tmp_path)

    class Cancelled(CodingDocker):
        def repair(self, container_id: str, base: bytes) -> bytes:
            engine.cancel(1)
            return super().repair(container_id, base)

    docker = Cancelled(tmp_path)
    with pytest.raises(SessionDenied):
        run_probe(engine, docker, code=True)
    assert docker.cleaned == 1
    assert engine.get(1).state == State.CANCELLED


# CLI-9
@pytest.mark.parametrize("fault", ["", "malformed"])
@pytest.mark.usefixtures("validation_cli")
def test_code_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    from typer.testing import CliRunner

    from outpost.surfaces.cli import app

    fake = CodingDocker(tmp_path, fault=fault)
    monkeypatch.setattr("outpost.adapters.compute.docker.Docker", lambda: fake)
    result = CliRunner().invoke(app, ["docker-check", "--code"])
    assert result.exit_code == (1 if fault else 0)
    assert ("Repair verified" in result.stdout) == (not fault)
    assert ("reached SHIPPING" in result.stdout) == (not fault)
    assert "private" not in result.output
    assert fake.contact_tokens[0] not in result.output
    assert fake.cleaned == 1
