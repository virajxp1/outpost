"""Exercise the agent in its devcontainer with offline core routes."""

import asyncio
import json
import sys
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from functools import partial
from itertools import pairwise
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import SecretStr

from outpost.adapters.compute import docker
from outpost.adapters.compute.devcontainer import launch
from outpost.adapters.git import git
from outpost.adapters.openrouter import OpenRouter
from outpost.app import Core
from outpost.kernel.images import IMAGES, Environment
from outpost.kernel.routes import task_path
from outpost.kernel.spending import REAL_REPOSITORY
from outpost.kernel.tasks import State, TaskRequest
from outpost.listeners import serve
from outpost.worker import real
from outpost.worker.main import Job, run, run_real
from outpost.worker.opencode import EXECUTABLE
from outpost.worker.repository import ANSWER, TEST_COMMAND
from outpost.worker.tools import TOOLS

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
import support_long  # noqa: E402
from support_chat import TRACE  # noqa: E402
from support_live import repository_turn  # noqa: E402
from support_worker import FILES, FIXED, LIVE_FILE, commit  # noqa: E402
from test_cli_flow import SECRET, outpost, token_file  # noqa: E402
from test_listeners import LOCAL, identity  # noqa: E402
from test_openrouter import events  # noqa: E402
from test_repositories import BRANCH, POLICY, REPO, Fixture  # noqa: E402
from test_runner import Fake  # noqa: E402
from test_worker_repository import fixture  # noqa: E402


NODE = Environment(image="node-22-alpine", checks=("test -e run.sh",))


class Unpublished(Fixture):
    """Keep accepted work in SHIPPING. This check never publishes."""

    def snapshot(self, repository, ref):
        raise OSError

    apply = snapshot


def repository(root, remote=Unpublished, *, live=False):
    file_test = """\
set -e
test "$(sh lib/add.sh 3 1)" = 4
cp /inbox/input.bin /outbox/staging
mv /outbox/staging /outbox/output.bin.ready
touch /outbox/partial
printf PASS
"""
    base, _ = commit(root, FILES | {"test.sh": file_test}) if live else fixture(root)
    git(root, "branch", BRANCH, base)
    remote = remote(base)
    remote.bundle = git(
        root, "bundle", "create", "--version=2", "-", f"refs/heads/{BRANCH}"
    )
    return remote


class Local(Fake):
    """The core owns the Docker lifetime, even if the agent dies."""

    def __init__(self, stack, *, image=None):
        super().__init__()
        self.stack, self.image = stack, image

    def boot(self, snapshot):
        if self.image:
            return self._real(snapshot)
        self.worker = self.stack.enter_context(
            launch(snapshot, opencode=True, image=self.image)
        )
        return nullcontext(self.worker)

    @contextmanager
    def _real(self, snapshot):
        """Close each container before the next one opens, as in production."""
        with launch(snapshot, image=self.image) as self.worker:
            yield self.worker

    def delete(self, session_id):
        self.stack.close()
        super().delete(session_id)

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


def inspect_agent(agent, scenario):
    """The agent must be the pinned Linux build in a container without a network."""
    worker = agent.worker
    details = json.loads(
        docker._call("--host", worker.host, "inspect", worker.container_id)
    )[0]
    assert details["HostConfig"]["NetworkMode"] == "none"
    image = IMAGES[NODE.image].reference if scenario == "real" else docker.ALPINE
    assert details["Config"]["Image"] == image
    (mount,) = [m for m in details["Mounts"] if m["Type"] != "tmpfs"]
    assert mount["Type"] == "image" and not mount["RW"]
    pinned = docker._call(
        *("--host", worker.host, "image", "inspect", "--format={{.Id}}"),
        docker.OPENCODE_IMAGE,
    )
    assert len(mount["Name"]) == 32 and pinned.startswith("sha256:" + mount["Name"])
    executable = worker.run(("readlink", f"/proc/{agent.pid}/exe")).decode().strip()
    assert executable == EXECUTABLE
    environment = worker.run(("cat", f"/proc/{agent.pid}/environ"))
    assert b"OUTPOST" not in environment and b"TOKEN" not in environment
    print(f"agent: PID {agent.pid} in container {worker.container_id[:12]}, no network")

    if scenario == "live":
        # Exercise the agent's own UID and filesystem permissions.
        mounts = details["HostConfig"]["Tmpfs"]
        for path in ("/inbox", "/outbox"):
            assert "noexec" in mounts[path].split(",")
        assert agent.worker.run(("cat", "/inbox/input.bin")) == PAYLOAD
        agent.worker.run(
            (
                "sh",
                "-ec",
                "test ! -w /inbox && test ! -w /inbox/input.bin || exit 1; "
                "test ! -e /outbox/input.bin; test ! -e /inbox/output.bin.ready",
            )
        )


def kill_in_container(agent):
    agent.worker.run(("kill", "-9", agent.pid))
    agent.process.wait(timeout=10)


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


LIVE_MODEL = "synthetic/live"
PAYLOAD = bytes(range(256)) * 300


def expected(scenario, record, error):
    denied = isinstance(error, PermissionError)
    if scenario == "kill":
        return record.killed and not denied
    return denied and str(error) == {"refuse": "model", "cancel": "cancelled"}.get(
        scenario
    )


def transfer(client, path, action, data):
    if action.startswith("put/"):
        return client.put(
            path + "files/" + action.removeprefix("put/"), content=data
        ), 201
    if action.split("/")[0] in {"base", "files"}:
        return client.get(path + action), 200
    return client.post(path + action, content=data), 200


def drive(core, backend, prompt, scenario, record, transport=None):
    """Run the worker over the core's HTTP surface and return a closed session."""
    job, token = backend.launches[0]
    path = task_path(1, job.session_id, "")
    auth = "Bearer " + token.get_secret_value()
    client = TestClient(core.worker, headers={"Authorization": auth})

    def request(action, data):
        if action == "result" and scenario == "cancel":
            asyncio.run(cancel_transfer(core, path + action, auth, data))
        response, expected_status = transfer(client, path, action, data)
        if response.status_code != expected_status:
            record.refused.append((action, response.status_code))
            denied = response.status_code < 500
            raise (PermissionError if denied else OSError)(action)
        if action == "heartbeat":
            record.beats.append(monotonic())
        return response.content

    def started(agent):
        inspect_agent(agent, scenario)
        record.agents.append(agent)

    try:
        execute = partial(run_real, environment=NODE) if scenario == "real" else run
        execute(
            transport.request if transport is not None else request,
            job.base,
            prompt,
            started=started,
            launch=backend.boot,
            activity=lambda: record.activity.append(monotonic()),
            live_model=LIVE_MODEL if scenario in ("live", "real") else None,
        )
    except OSError as error:
        if not expected(scenario, record, error):
            raise
    else:
        assert scenario in ("success", "live", "real")
    finally:
        # The core hides provider failures from the worker. Surface them here.
        if record.failure:
            raise record.failure
    return job, lambda: client.post(path + "heartbeat").status_code


@dataclass
class Record:
    agents: list = field(default_factory=list)
    activity: list = field(default_factory=list)
    calls: list = field(default_factory=list)
    beats: list = field(default_factory=list)
    refused: list = field(default_factory=list)
    killed: bool = False
    failure: BaseException | None = None


class ManualQueue:
    def run(self, stop):
        stop.wait()


@contextmanager
def file_listeners(root, core):
    cert, key, pin = identity(root)
    started = Future()
    stop = Event()
    with ThreadPoolExecutor(1) as pool:
        service = pool.submit(
            serve,
            core.owner,
            core.worker,
            ManualQueue(),
            LOCAL,
            cert,
            key,
            stop,
            0,
            0,
            started,
        )
        try:
            owner, worker = started.result(timeout=10)
            yield f"http://{LOCAL}:{owner}", worker, pin
        finally:
            stop.set()
            service.result(timeout=20)


def exchange(root, core, backend, task, record):
    # The owner CLI rejects symlinked parents, including macOS's /var alias.
    root = root.resolve()
    source = root / "input.bin"
    source.write_bytes(PAYLOAD)
    token = token_file(root)
    with file_listeners(root, core) as (owner, port, pin):
        status, _, error = outpost(owner, token, "send", "1", str(source))
        assert status == 0, error
        core.runner.tick()
        assignment, secret = backend.launches[0]
        transport = Job(
            address=LOCAL,
            port=port,
            pin=pin,
            number=assignment.number,
            session_id=assignment.session_id,
            token=secret,
            base=assignment.base,
            prompt=task.prompt,
        )
        job, contact = drive(core, backend, task.prompt, "live", record, transport)
        assert outpost(owner, token, "files", "1")[:2] == (
            0,
            f"output.bin {len(PAYLOAD)}\n",
        )
        target = root / "download.bin"
        status, _, error = outpost(
            owner, token, "fetch", "1", "output.bin", str(target)
        )
        assert status == 0, error
        assert target.read_bytes() == PAYLOAD
        try:
            transport.request("files", b"")
        except PermissionError:
            pass
        else:
            raise AssertionError("Completed worker can still list inbox files")
        print("files: byte-identical CLI round trip and isolated mounts")
    return job, contact


def check(root, backend, scenario):
    record = Record()
    source = root / "source"
    core = Core(
        root / "queue",
        SecretStr(SECRET),
        POLICY,
        repository(source, live=scenario == "live").app(),
        backend,
        {},
        chat_routes={
            LIVE_MODEL if scenario == "live" else "synthetic": provider(
                scenario, record
            )
        },
    )
    engine = core.runner.engine
    engine.set_daily_budget(500)
    prompt = (
        f"Fix {LIVE_FILE} and run {TEST_COMMAND}."
        if scenario == "live"
        else f"Fix {ANSWER} and run {TEST_COMMAND}."
    )
    task = TaskRequest(
        repository=REPO,
        prompt=prompt,
        budget_cents=1 if scenario == "refuse" else 500,
        time_limit_seconds=300,
    )
    engine.submit(task)
    if scenario == "live":
        job, contact = exchange(root, core, backend, task, record)
    else:
        core.runner.tick()
        job, contact = drive(core, backend, task.prompt, scenario, record)
    assert len(record.agents) == 1
    if scenario == "kill":
        assert len(record.calls) == 1 and engine.get(1).state == State.RUNNING
        with patch.object(
            engine, "_clock", return_value=engine.get(1).last_contact + 60
        ):
            core.runner.tick()
    if scenario == "refuse":
        assert not record.calls and record.refused == [("model", 403)]
    expected = {
        "success": State.SHIPPING,
        "live": State.SHIPPING,
        "kill": State.LOST,
        "refuse": State.EXPIRED,
        "cancel": State.CANCELLED,
    }[scenario]
    assert engine.get(1).state == expected
    assert contact() == 401
    if scenario in ("success", "live"):
        owner = TestClient(core.owner, headers={"Authorization": "Bearer " + SECRET})
        feed = owner.get("/tasks/1/activity").json()
        edit, result = feed["entries"]
        assert feed["source"] == "worker" and not feed["limited"]
        assert edit["path"] == (ANSWER if scenario == "success" else LIVE_FILE)
        assert edit["added"] and edit["removed"] and "@@" in edit["diff"]
        assert result["command"] == TEST_COMMAND and result["passed"]
        assert result["output"] == "PASS"
        print("owner activity: worker edit, diff and passing test")
    verify_result(scenario, engine, source, job, record, backend)
    if scenario != "kill":
        assert backend.present()
        core.runner.tick()
    assert backend.deleted == [job.session_id] and not backend.present()
    print(f"{scenario}: {engine.get(1).state}, token denied, container removed")


def verify_result(scenario, engine, root, job, record, backend):
    work = engine.accepted_work(1)
    if scenario == "live":
        assert work
        git(root, "bundle", "unbundle", "-", data=work.data)
        assert git(root, "show", work.tip + ":" + LIVE_FILE) == FIXED
        print(
            "repository task: one edit and passing file test through the narrowed tools"
        )
        return
    if scenario != "success":
        assert work is None
        return
    assert backend.worker.run(("sh", "test.sh")) == b"PASS"
    # The agent's own tool results reached the provider.
    _, edited, tested = (call["messages"][-1]["content"] for call in record.calls)
    assert edited == "Edited answer.txt (1 replacement)" and tested == "PASS"
    assert len(record.activity) == 3
    print("devcontainer test: exit 1 before OpenCode, PASS after its edit")
    assert work and work.tip == engine.checkpoint(1).tip
    git(root, "bundle", "unbundle", "-", data=work.data)
    assert git(root, "rev-parse", work.tip + "^").decode().strip() == job.base
    assert git(root, "show", work.tip + ":answer.txt") == b"right\n"
    print(f"validated {job.base} -> {work.tip}")


def provider(scenario, record):
    def upstream(encoded, abort):
        try:
            return respond(encoded, abort)
        except BaseException as error:
            record.failure = error
            raise

    def respond(encoded, abort):
        index = len(record.calls)
        record.calls.append(json.loads(encoded))
        if scenario == "kill":
            kill_in_container(record.agents[0])
            before = len(record.beats)
            assert not abort.wait(6)
            assert len(record.beats) == before
            record.killed = True
            print("dead agent: no heartbeat during its model call")
        if scenario == "success" and index == 0:
            start = monotonic()
            before = len(record.activity)
            assert not abort.wait(10.5)
            assert before == len(record.activity) == 1
            during = [t for t in record.beats if t >= start]
            assert len(during) >= 2
            assert all(4.5 <= b - a <= 5.5 for a, b in pairwise(during))
            print(f"slow model: {during[1] - during[0]:.2f}s heartbeat, no activity")
        if scenario == "live":
            return repository_turn(index, LIVE_MODEL)
        return events(index)

    return OpenRouter(
        "fixture",
        True,
        TOOLS if scenario == "live" else json.dumps(TRACE["tools"], sort_keys=True),
        1024,
        1000,
        1000,
        len,
        upstream,
    )


def check_real(root, backend):
    """Read files over many turns with a nearly full context, then change several."""
    record = Record()
    script = support_long.steps()

    def upstream(encoded, abort):
        index = len(record.calls)
        record.calls.append(json.loads(encoded))
        used = support_long.used(index)
        return support_long.events(
            support_long.turn(index, script[index], LIVE_MODEL, used)
        )

    source = root / "source"
    base, _ = support_long.commit(source)
    git(source, "branch", BRANCH, base)
    remote = Unpublished(base)
    remote.bundle = git(
        source, "bundle", "create", "--version=2", "-", f"refs/heads/{BRANCH}"
    )
    route = OpenRouter(
        "fixture", True, real.TOOLS, 4096, 10, 50, len, upstream, REAL_REPOSITORY
    )
    core = Core(
        root / "queue",
        SecretStr(SECRET),
        POLICY,
        remote.app(),
        backend,
        {},
        chat_routes={LIVE_MODEL: route},
    )
    backend.checks = NODE.checks  # As LocalCompute has them from the same settings.
    engine = core.runner.engine
    engine.set_daily_budget(500)
    task = TaskRequest(
        repository=REPO,
        prompt="Fix the price.",
        budget_cents=500,
        time_limit_seconds=300,
    )
    engine.submit(task)
    core.runner.tick()
    job, contact = drive(core, backend, task.prompt, "real", record)
    assert engine.get(1).state == State.SHIPPING and contact() == 401

    # A summary or a title request would be one more call.
    assert len(record.calls) == len(script)
    messages = record.calls[-1]["messages"]
    calls = [call for row in messages for call in row.get("tool_calls") or []]
    written = [call["function"]["arguments"] for call in calls]
    assert written == support_long.sent_calls(script)
    results = [row["content"] for row in messages if row["role"] == "tool"]
    assert support_long.LINK not in results[0].split()
    assert "partial" in results[3] and "3" in results[3]
    assert "жж Keep prices whole." in results[4] and "no link" in results[5]
    assert "library path: unset" in results[5]
    assert len(results[9]) < 20_000 and "waited" in results[10]
    assert support_long.NEW.strip() in results[11]

    work = engine.accepted_work(1)
    git(source, "bundle", "unbundle", "-", data=work.data)
    assert git(source, "rev-parse", work.tip + "^").decode().strip() == job.base
    changed = git(source, "diff", "--name-only", "-z", job.base, work.tip)
    names = ["README.md", support_long.PAGE, "lib/new.ts", support_long.SCRIPT]
    assert changed.decode().split("\0")[:-1] == names
    form = ("ls-tree", "--format=%(objectmode)", work.tip)
    assert git(source, *form, support_long.SCRIPT) == b"100755\n"
    shown = git(source, "show", f"{work.tip}:{support_long.PAGE}")
    assert shown == support_long.NEW.encode()
    core.runner.tick()
    assert backend.deleted == [job.session_id] and not backend.present()
    print(f"real: {len(script)} calls, four changed files, no summary request")


if __name__ == "__main__":
    with TemporaryDirectory() as directory, ExitStack() as stack:
        check_real(Path(directory), Local(stack, image=NODE.image))
    for scenario in ("success", "live", "kill", "refuse", "cancel"):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            check(Path(directory), Local(stack), scenario)
