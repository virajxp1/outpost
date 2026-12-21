import json

import pytest

from outpost.adapters.compute import devcontainer as dev
from outpost.adapters.compute import docker


def snapshot(**settings: object) -> dev.Snapshot:
    return dev.Snapshot.of({".devcontainer.json": json.dumps(settings).encode()})


# DEV-1
@pytest.mark.parametrize(
    "option",
    [
        "mounts",
        "privileged",
        "runArgs",
        "containerUser",
        "containerEnv",
        "features",
        "initializeCommand",
        "workspaceMount",
    ],
)
def test_reject_options(option: str):
    with pytest.raises(dev.DevcontainerError):
        dev.parse(snapshot(image=docker.ALPINE, **{option: "root"}))


# DEV-1
def test_only_approved_base():
    with pytest.raises(dev.DevcontainerError):
        dev.parse(snapshot(image="other@sha256:" + "a" * 64))
    assert dev.parse(snapshot(image=docker.ALPINE)).commands == ()


# DEV-2
def test_session(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[str, ...]] = []
    cid = "a" * 64

    def call(*args: str, **kwargs: object) -> str:
        calls.append(args)
        return cid if "run" in args else ""

    monkeypatch.setenv("DOCKER_HOST", "unix:///fake")
    monkeypatch.setattr(docker, "_call", call)

    def execute(*args: object) -> bytes:
        return b"ok"

    monkeypatch.setattr(dev, "_exec", execute)
    with dev.launch(snapshot(image=docker.ALPINE)) as worker:
        assert worker.run(("true",)) == b"ok"
    assert {
        "--read-only",
        "--network=none",
        "--pull=never",
        "--cap-drop=ALL",
        "--memory=512m",
        "--cpus=1",
        "--pids-limit=128",
    } <= set(calls[0])
    assert "ps" in calls[-1]
    with pytest.raises(docker.DockerError):
        worker.run(("true",))


# DEV-1
@pytest.mark.parametrize(
    "instruction",
    ["VOLUME /data", "RUN --mount=type=secret true", "FROM scratch", "COPY . /"],
)
def test_build_policy(instruction: str):
    files = {
        ".devcontainer/devcontainer.json": b'{"build":{"dockerfile":"Dockerfile"}}',
        ".devcontainer/Dockerfile": f"FROM {docker.ALPINE}\n{instruction}".encode(),
    }
    with pytest.raises(dev.DevcontainerError):
        dev.parse(dev.Snapshot.of(files))


# DEV-1
@pytest.mark.parametrize(
    "path", ["../secret", "/absolute", "a/../b", "a//b", "a\\b", "./a"]
)
def test_snapshot_paths(path: str):
    with pytest.raises(dev.DevcontainerError):
        dev.Snapshot.of({path: b""})


# DEV-1
@pytest.mark.parametrize("command", ["echo \ud800", ["echo", "\udcff"]])
def test_invalid_command_encoding(command: object):
    with pytest.raises(dev.DevcontainerError, match="UTF-8"):
        dev.parse(snapshot(image=docker.ALPINE, postCreateCommand=command))
