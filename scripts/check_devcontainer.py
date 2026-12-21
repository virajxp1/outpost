"""Exercise isolated repository setup and teardown on the local Docker daemon."""

import json
import os
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest

from outpost.adapters.compute import docker
from outpost.adapters.compute.devcontainer import DevcontainerError, Snapshot, launch

FIXTURE = Path(__file__).resolve().parents[1] / "tests/fixtures/devcontainer"


def check() -> None:
    snapshot = Snapshot.from_directory(FIXTURE)
    host = docker.local_host()

    def call(*args: str) -> str:
        return docker._call("--host", host, *args)

    def owned() -> set[str]:
        return set(
            call(
                "ps", "-aq", "--no-trunc", "--filter=label=outpost.devcontainer"
            ).splitlines()
        )

    image = (FIXTURE / "Dockerfile").read_text().split()[1]
    unsafe = json.dumps({"image": image, "privileged": True}).encode()
    with (
        pytest.raises(DevcontainerError),
        launch(Snapshot.of({".devcontainer.json": unsafe})),
    ):
        pytest.fail("unsafe configuration accepted")

    sentinel = call(
        "run",
        "--detach",
        "--network=none",
        "--pull=never",
        "--rm",
        f"--label=outpost.devcontainer={uuid4().hex}",
        image,
        "sleep",
        "180",
    )
    try:
        baseline = owned()
        assert sentinel in baseline
        with (
            patch.dict(os.environ, {"GITHUB_TOKEN": "outpost-synthetic-canary"}),
            pytest.raises(InterruptedError),
            launch(snapshot) as worker,
        ):
            assert owned() == baseline | {worker.container_id}
            details = json.loads(call("inspect", worker.container_id))[0]
            settings = details["HostConfig"]
            assert settings["NetworkMode"] == "none"
            assert settings["Memory"] == 512 << 20
            assert settings["NanoCpus"] == 1_000_000_000
            assert settings["PidsLimit"] == 128
            assert all(m["Type"] == "tmpfs" for m in details["Mounts"] or [])
            request = worker.run(("sh", "test.sh"))
            assert request == b"GET /fixture\n"
            assert (
                worker.run(("sh", "test.sh", "reply"), data=b"stub-ok\n") == b"PASS\n"
            )
            with pytest.raises(docker.DockerError):
                worker.run(("head", "-c", "1048577", "/dev/zero"))
            raise InterruptedError("cancel")
        assert owned() == baseline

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
        assert len(started) == 1 and owned() == baseline
        with (
            patch.object(docker, "_call", lose_reply),
            pytest.raises(docker.DockerError),
            launch(snapshot),
        ):
            pytest.fail("ambiguous launch accepted")
        assert len(started) == 2 and owned() == baseline
        assert call("inspect", "-f", "{{.State.Running}}", sentinel) == "true"
    finally:
        call("rm", "-f", sentinel)
    print(
        "PASS fixture, gateway, isolation, cancellation, failed build, "
        "lost reply, cleanup"
    )


if __name__ == "__main__":
    check()
