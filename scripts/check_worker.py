"""Exercise the macOS pin with offline core routes and local Docker."""

import asyncio
import json
import sys
from contextlib import ExitStack, nullcontext
from itertools import pairwise
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import SecretStr

from outpost.adapters.compute import docker
from outpost.adapters.compute.devcontainer import launch
from outpost.adapters.git import git
from outpost.adapters.openrouter import OpenRouter
from outpost.app import Core
from outpost.kernel.tasks import State, TaskRequest
from outpost.worker.main import run

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from support_chat import TRACE  # noqa: E402
from test_openrouter import events  # noqa: E402
from test_repositories import BRANCH, POLICY, REPO, Fixture  # noqa: E402
from test_runner import Fake  # noqa: E402
from test_worker_repository import fixture  # noqa: E402


def repository(root):
    base, _ = fixture(root)
    git(root, "branch", BRANCH, base)
    remote = Fixture(base)
    remote.bundle = git(
        root, "bundle", "create", "--version=2", "-", f"refs/heads/{BRANCH}"
    )
    return remote.app()


class Local(Fake):
    """The core owns the Docker lifetime, even if the agent dies."""

    def __init__(self, stack):
        super().__init__()
        self.stack = stack

    def boot(self, snapshot):
        self.worker = self.stack.enter_context(launch(snapshot))
        return nullcontext(self.worker)

    def delete(self, session_id):
        self.stack.close()
        super().delete(session_id)

    def publish(self, work):
        raise OSError("no publication in this check")

    def present(self):
        return (
            docker._call(
                "--host",
                self.worker.host,
                "ps",
                "-aq",
                "--no-trunc",
                f"--filter=id={self.worker.container_id}",
            )
            == self.worker.container_id
        )


async def cancel_transfer(core, path, auth, data):
    """Cancel only once the API has consumed part of the actual final bundle."""
    chunks = iter(((True, data[:64]), (False, data[64:])))
    sent = []

    async def receive():
        first, chunk = next(chunks)
        if not first:
            core.runner.engine.cancel(1)
        return dict(type="http.request", body=chunk, more_body=first)

    async def send(message):
        sent.append(message)

    scope = dict(
        type="http",
        method="POST",
        path=path,
        query_string=b"",
        headers=[(b"authorization", auth.encode())],
    )
    await core.worker(scope, receive, send)
    assert sent[0]["status"] == 401
    raise PermissionError("cancelled")


def check(root, backend, scenario):
    agents = []
    activity = []
    calls = []
    beats = []
    refused = []
    source = root / "source"
    route = provider(scenario, calls, agents, beats, activity)
    core = Core(
        root / "queue",
        SecretStr("a" * 32),
        POLICY,
        repository(source),
        backend,
        {},
        chat_routes={"synthetic": route},
    )
    engine = core.runner.engine
    engine.set_daily_budget(500)
    task = TaskRequest(
        repository=REPO,
        prompt="Fix answer.txt and run sh test.sh.",
        budget_cents=1 if scenario == "refuse" else 500,
        time_limit_seconds=300,
    )
    engine.submit(task)
    core.runner.tick()
    job, token = backend.launches[0]
    path = f"/tasks/1/{job.session_id}/"
    auth = "Bearer " + token.get_secret_value()
    client = TestClient(core.worker, headers={"Authorization": auth})

    def request(action, data):
        if action == "result" and scenario == "cancel":
            asyncio.run(cancel_transfer(core, path + action, auth, data))
        response = client.request(
            "GET" if action == "base" else "POST", path + action, content=data
        )
        if response.status_code != 200:
            refused.append((action, response.status_code))
            raise PermissionError(action, response.status_code)
        if action == "heartbeat":
            beats.append(monotonic())
        return response.content

    try:
        run(
            request,
            job.base,
            task.prompt,
            started=agents.append,
            launch=backend.boot,
            activity=lambda: activity.append(monotonic()),
        )
    except (RuntimeError, OSError):
        if scenario == "success":
            raise
    else:
        assert scenario == "success"

    if scenario == "kill":
        assert len(calls) == 1 and engine.get(1).state == State.RUNNING
        with patch.object(
            engine, "_clock", return_value=engine.get(1).last_contact + 60
        ):
            core.runner.tick()
    assert scenario != "refuse" or (not calls and ("model", 403) in refused)
    expected = {
        "success": State.SHIPPING,
        "kill": State.LOST,
        "refuse": State.EXPIRED,
        "cancel": State.CANCELLED,
    }[scenario]
    assert engine.get(1).state == expected
    assert client.post(path + "heartbeat").status_code == 401
    verify_result(scenario, engine, source, job, calls, activity, backend)
    if scenario != "kill":
        assert backend.present()
        core.runner.tick()
    assert backend.deleted == [job.session_id] and not backend.present()
    print(f"{scenario}: {engine.get(1).state}, token denied, container removed")


def verify_result(scenario, engine, root, job, calls, activity, backend):
    work = engine.accepted_work(1)
    if scenario == "success":
        assert backend.worker.run(("sh", "test.sh")) == b"PASS"
        print("devcontainer test: exit 1 before OpenCode, PASS after")
        assert activity and len(calls) == 3
        assert work and work.tip == engine.checkpoint(1).tip
        git(root, "bundle", "unbundle", "-", data=work.data)
        assert git(root, "rev-parse", work.tip + "^").decode().strip() == job.base
        assert git(root, "show", work.tip + ":answer.txt") == b"right\n"
        print(f"validated {job.base} -> {work.tip}")
    else:
        assert work is None


def provider(scenario, calls, agents, beats, activity):
    def upstream(encoded, abort):
        index = len(calls)
        calls.append(json.loads(encoded))
        if scenario == "kill":
            agents[0].kill()
        if scenario == "success" and index == 0:
            start = monotonic()
            before = len(activity)
            assert not abort.wait(10.5)
            assert before == len(activity)
            during = [t for t in beats if t >= start]
            assert len(during) >= 2
            assert all(4.5 <= b - a <= 5.5 for a, b in pairwise(during))
            print(f"slow model: {during[1] - during[0]:.2f}s heartbeat, no activity")
        return events(index)

    return OpenRouter(
        "fixture",
        True,
        json.dumps(TRACE["tools"], sort_keys=True),
        1024,
        1000,
        1000,
        len,
        upstream,
    )


if __name__ == "__main__":
    for scenario in ("success", "kill", "refuse", "cancel"):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            check(Path(directory), Local(stack), scenario)
