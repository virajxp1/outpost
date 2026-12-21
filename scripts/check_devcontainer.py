"""Exercise isolated repository setup and teardown on the local Docker daemon."""

import json
import os
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

from outpost.adapters.compute import docker
from outpost.adapters.compute.devcontainer import (
    DevcontainerError,
    Snapshot,
    Worker,
    launch,
)

FIXTURE = Path(__file__).resolve().parents[1] / "tests/fixtures/devcontainer"


@contextmanager
def synthetic_credentials(host: str):
    with TemporaryDirectory() as config:
        proxy = {"default": {"httpProxy": "http://outpost-canary.invalid:8080"}}
        Path(config, "config.json").write_text(json.dumps({"proxies": proxy}))
        with patch.dict(
            os.environ,
            {
                "GITHUB_TOKEN": "outpost-synthetic-canary",
                "DOCKER_HOST": host,
                "DOCKER_CONFIG": config,
            },
        ):
            yield


def check_tool(worker: Worker) -> None:
    assert b"outpost-canary.invalid" not in worker.run(("env",))
    request = worker.run(("./test.sh",))
    assert request == b"GET /fixture\n"
    assert worker.run(("sh", "test.sh", "reply"), data=b"stub-ok\n") == b"PASS\n"
    with pytest.raises(docker.DockerError):
        worker.run(("head", "-c", "1048577", "/dev/zero"))


def check() -> None:
    snapshot = Snapshot.from_directory(FIXTURE)
    host = docker.local_host()

    def call(*args: str) -> str:
        return docker._call("--host", host, *args)

    def present(cid: str) -> bool:
        return call("ps", "-aq", "--no-trunc", f"--filter=id={cid}") == cid

    image = (FIXTURE / "Dockerfile").read_text().split()[1]
    unsafe = json.dumps({"image": image, "privileged": True}).encode()
    with (
        pytest.raises(DevcontainerError),
        launch(Snapshot.of({".devcontainer.json": unsafe})),
    ):
        pytest.fail("unsafe configuration accepted")

    with ExitStack() as cleanup:
        sentinels: list[str] = []
        with (
            synthetic_credentials(host),
            pytest.raises(InterruptedError),
            launch(snapshot) as worker,
        ):
            assert present(worker.container_id)
            details = json.loads(call("inspect", worker.container_id))[0]
            # Each unrelated container matches exactly one cleanup filter.
            labels = details["Config"]["Labels"]
            for key in ("outpost.devcontainer", "outpost.session"):
                sentinel = call(
                    "run",
                    "--detach",
                    "--network=none",
                    "--pull=never",
                    "--rm",
                    f"--label={key}={labels[key]}",
                    image,
                    "sleep",
                    "180",
                )
                cleanup.callback(call, "rm", "-f", sentinel)
                sentinels.append(sentinel)
            settings = details["HostConfig"]
            assert settings["NetworkMode"] == "none"
            assert settings["Memory"] == 512 << 20
            assert settings["NanoCpus"] == 1_000_000_000
            assert settings["PidsLimit"] == 128
            assert all(m["Type"] == "tmpfs" for m in details["Mounts"] or [])
            check_tool(worker)
            raise InterruptedError("cancel")
        assert not present(worker.container_id)

        original = docker._call
        started: list[str] = []

        def observe(*args: str, **kwargs: object) -> str:
            result = original(*args, **kwargs)
            if "run" in args:
                started.append(result)
            return result

        def lose_reply(*args: str, **kwargs: object) -> str:
            result = observe(*args, **kwargs)
            if "run" in args:
                raise docker.DockerError("lost run response")
            return result

        files = {name: data for name, data, _ in snapshot.files}
        files["Dockerfile"] += b"RUN exit 17\n"
        with (
            patch.object(docker, "_call", observe),
            pytest.raises(docker.DockerError),
            launch(Snapshot.of(files)),
        ):
            pytest.fail("failed build accepted")
        assert len(started) == 1 and not present(started[-1])
        with (
            patch.object(docker, "_call", lose_reply),
            pytest.raises(docker.DockerError),
            launch(snapshot),
        ):
            pytest.fail("ambiguous launch accepted")
        assert len(started) == 2 and not present(started[-1])
        for sentinel in sentinels:
            assert call("inspect", "-f", "{{.State.Running}}", sentinel) == "true"
    print(
        "PASS fixture, gateway, isolation, cancellation, failed build, "
        "lost reply, cleanup"
    )


if __name__ == "__main__":
    check()
