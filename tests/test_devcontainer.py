import json
from contextlib import nullcontext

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
    assert not any("--mount" in arg for arg in calls[0])
    with pytest.raises(docker.DockerError):
        worker.run(("true",))
    with pytest.raises(docker.DockerError), worker.stream(("true",)):
        pytest.fail("inactive session opened a stream")


# DEV-3
def test_opencode_mount(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[str, ...]] = []
    image = "sha256:" + "0123456789abcdef" * 4

    def call(*args: str, **kwargs: object) -> str:
        calls.append(args)
        if "inspect" in args:
            return image
        return "a" * 64 if "run" in args else ""

    monkeypatch.setenv("DOCKER_HOST", "unix:///fake")
    monkeypatch.setattr(docker, "_call", call)
    with docker.Docker().devcontainer() as _:
        pass
    plain = calls[0]
    calls.clear()
    with docker.Docker().devcontainer(opencode=True) as _:
        pass
    lookup, started = calls[:2]
    digest = "d5863713d6f656a7901a7778ad3a955f206075e0c4a46494db8ba302d2571478"
    assert lookup[2:4] == ("image", "inspect")
    assert lookup[-1] == f"ghcr.io/anomalyco/opencode@sha256:{digest}"
    (mount,) = [arg for arg in started if "mount" in arg]
    source = "0123456789abcdef" * 2
    assert mount == f"--mount=type=image,source={source},target=/opt/opencode"
    # Docker 29.1 names the mount's folder like this. A name has 255 bytes at most.
    assert len(f"{'a' * 64},src={source},dst=/opt/opencode".encode().hex()) <= 255
    # Only the pinned image and the two transfer mounts may differ.
    expected = [a for a in plain if "label" not in a]
    start = expected.index("--entrypoint=/bin/sleep")
    expected[start:start] = [
        mount,
        "--tmpfs=/inbox:rw,noexec,nosuid,nodev,size=17m,mode=0755",
        "--tmpfs=/outbox:rw,noexec,nosuid,nodev,size=17m,mode=1777,nr_inodes=1024",
    ]
    assert [a for a in started if "label" not in a] == expected
    # OCHECK-4: no option gives the agent a folder of this computer.
    assert not [
        a for a in started if a.startswith(("-v", "--volume", "--mount=type=b"))
    ]
    image = "unexpected"
    calls.clear()
    with pytest.raises(docker.DockerError), docker.Docker().devcontainer(opencode=True):
        pytest.fail("started without the pinned image")
    assert not any("run" in args for args in calls)


# DEV-3
def test_real_launch(monkeypatch: pytest.MonkeyPatch):
    asked: list[dict[str, object]] = []
    ran: list[tuple[str, ...]] = []

    def start(_: object, **options: object):
        asked.append(options)
        return nullcontext(("unix:///fake", "a" * 64))

    def run(_: object, command: tuple[str, ...], *, data: bytes = b"") -> bytes:
        ran.append(command)
        return b""

    monkeypatch.setattr(docker.Docker, "devcontainer", start)
    monkeypatch.setattr(dev.Worker, "run", run)
    # The repository's own setup must neither run nor stop the task.
    files = {".devcontainer.json": b'{"image": "other", "postCreateCommand": "x"}'}
    with dev.launch(dev.Snapshot.of(files), image="node-22-alpine"):
        pass
    assert asked == [
        {
            "opencode": True,
            "session_id": None,
            "image": "node-22-alpine",
            "limits": docker.REAL,
        }
    ]
    assert ran == [("tar", "-xf", "-")]


# DEV-3
def test_stream(monkeypatch: pytest.MonkeyPatch):
    def command(self: dev.Worker, args: tuple[str, ...]) -> list[str]:
        return list(args)

    monkeypatch.setattr(dev.Worker, "_command", command)
    with dev.Worker("unix:///fake", "a" * 64).stream(("cat",)) as process:
        assert process.stdin and process.stdout
        for data in (b"one", b"two"):
            process.stdin.write(data)
            assert process.stdout.read(3) == data
    assert process.poll() is not None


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
