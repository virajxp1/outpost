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
    engine.submit(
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
