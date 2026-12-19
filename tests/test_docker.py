import subprocess
from uuid import uuid4

import pytest

from outpost.adapters.compute.docker import Docker, DockerError

ID = "a" * 64
SESSION = uuid4().hex


class FakeDocker:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.endpoint = "unix:///var/run/docker.sock"
        self.container = ""
        self.fail = ""
        self.delay_launch = False

    def run(
        self, args: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        assert kwargs["timeout"]
        if args[1] == "context":
            return subprocess.CompletedProcess(args, 0, self.endpoint)
        assert args[1:3] == ["--host", self.endpoint]
        operation = args[3]
        result = ""
        if operation == "run":
            self.container = result = ID
        if operation == "ps":
            result = self.container
            if self.delay_launch:
                result = ""
                self.delay_launch = False
        if operation == "exec":
            result = str(kwargs["input"])
        if operation == "rm":
            assert args[-1] == ID
            if self.fail != "rm":
                self.container = ""
        if self.fail == operation:
            raise subprocess.TimeoutExpired(args, 1, output="private")
        return subprocess.CompletedProcess(args, 0, result)


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    fake = FakeDocker()
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(subprocess, "run", fake.run)
    return fake


# DOCKER-1, DOCKER-2
def test_launch_and_cleanup(cli: FakeDocker) -> None:
    docker = Docker()
    with docker.worker(SESSION) as container:
        assert container == ID
        token = "b" * 64
        assert docker.contact(container, token) == token
        assert token not in str(cli.calls)
    assert not cli.container
    run = next(args for args in cli.calls if "run" in args)
    assert {
        "--pull=never",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=65534:65534",
        "--rm",
        "--log-driver=none",
        "--pids-limit=16",
        "--memory=32m",
        "--cpus=0.25",
    } <= set(run)
    assert not any(arg.startswith(("-v", "--mount", "--env")) for arg in run)
    assert any(arg.startswith("alpine@sha256:") for arg in run)
    labels = [arg.removeprefix("--label=") for arg in run if arg.startswith("--label=")]
    assert len(labels) == 2 and any(SESSION in label for label in labels)
    for args in cli.calls:
        if "ps" in args:
            assert all("--filter=label=" + label in args for label in labels)
            assert "--no-trunc" in args


# DOCKER-1
def test_remote_refused(cli: FakeDocker) -> None:
    cli.endpoint = "tcp://example.invalid:2375"
    with pytest.raises(DockerError):
        with Docker().worker(SESSION):
            pytest.fail("remote worker started")
    assert len(cli.calls) == 1


# DOCKER-2
@pytest.mark.parametrize("failure", ["run", "exec", "rm"])
def test_timeout(cli: FakeDocker, failure: str) -> None:
    cli.fail = failure
    docker = Docker()
    with pytest.raises(DockerError) as exc:
        with docker.worker(SESSION) as container:
            docker.contact(container, "b" * 64)
    assert "private" not in str(exc.value)
    assert bool(cli.container) == (failure == "rm")


# DOCKER-2
def test_contact_requires_live_owned_id(cli: FakeDocker) -> None:
    docker = Docker()
    with pytest.raises(DockerError):
        docker.contact(ID, "b" * 64)
    with docker.worker(SESSION) as container:
        with pytest.raises(DockerError):
            docker.contact("c" * 64, "b" * 64)
    with pytest.raises(DockerError):
        docker.contact(container, "b" * 64)
    assert all("exec" not in args for args in cli.calls)


# DOCKER-2
def test_late_launch(cli: FakeDocker) -> None:
    cli.fail = "run"
    cli.delay_launch = True
    with pytest.raises(DockerError):
        with Docker().worker(SESSION):
            pytest.fail("timed out")
    assert not cli.container
