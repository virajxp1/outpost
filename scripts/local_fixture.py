"""Loopback core and installed CLI with the recorded OpenCode task."""

import json
import sys
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from threading import Event
from time import monotonic, sleep

from check_worker import POLICY, REPO, Record, provider, repository
from local_core import prepare
from test_cli_flow import URL, outpost
from test_listeners import LOCAL, stored_identity
from test_publication import REF, Remote

from outpost.adapters.compute.docker import Docker
from outpost.adapters.git import git
from outpost.app import Core
from outpost.db.lock import core_lock
from outpost.features.local import LocalCompute, _scratch
from outpost.kernel.layout import DATABASE
from outpost.kernel.routes import task_path
from outpost.kernel.tasks import State
from outpost.listeners import pinned_request, serve
from outpost.surfaces.cli.client import read_token


class Manual:
    """Let each scenario control exactly when the runner claims or sweeps."""

    def run(self, stop):
        stop.wait()


class Observed(LocalCompute):
    """Local workers, with what the checks need to see of them."""

    def __init__(self, *args, report=None, **options):
        super().__init__(*args, **options)
        self._report = report

    def launch(self, assignment, request, token):
        super().launch(assignment, request, token)
        self.token = token
        self.process = self._workers[assignment.session_id]

    def target(self):
        return (*self._endpoint(), self._pin)

    def report(self, session):
        """What the scripted worker saw, or None until it has finished."""
        if not self._report.exists():
            return None
        assert containers(session)
        return json.loads(self._report.read_text())

    def idle(self):
        return not self._workers

    def check_removed(self, session):
        assert not containers(session)
        print("PASS container removed")
        assert not _scratch(session).exists()
        print("PASS scratch removed")
        if hasattr(self, "process"):
            assert self.process.poll() is not None
            print("PASS worker stopped")


class LocalSite:
    """Run the checks with Docker workers on this computer."""

    address = LOCAL
    owner_port = 0
    worker_port = 0
    seconds = 300  # For one task with the real agent.
    wait = 150

    def agent(self):
        return Observed

    def scripted(self, root, mode):
        report = root / "report"
        script = Path(__file__).with_name("local_worker.py")
        command = (sys.executable, str(script), str(report), mode)
        return partial(Observed, command=command, report=report)


@contextmanager
def harness(
    root,
    compute,
    routes,
    daily,
    *,
    chat_routes=None,
    close=True,
    remote=None,
    site=None,
    access=None,
):
    site = site or LocalSite()
    path = root / DATABASE
    if remote is None:
        owner, token, cert, key, pin = prepare(root)
        remote = repository(root / "source", Remote)
    else:
        token = root / "owner-token"
        owner = read_token(token)
        cert, key, pin = stored_identity(root)
    started = Future()
    stop = Event()
    backend = compute(lambda: (site.address, started.result()[1]), pin)
    with core_lock(path), ThreadPoolExecutor() as pool:
        core = Core(
            path,
            owner,
            POLICY,
            remote.app(),
            backend,
            routes,
            chat_routes=chat_routes,
            access=access,
        )
        core.runner.engine.set_daily_budget(daily)
        service = pool.submit(
            serve,
            core.owner,
            core.worker,
            Manual(),
            site.address,
            cert,
            key,
            stop,
            site.owner_port,
            site.worker_port,
            started,
        )
        try:
            port, _ = started.result(timeout=10)

            def cli(*args, prompt=""):
                code, out, err = outpost(
                    f"http://{LOCAL}:{port}", token, *args, prompt=prompt
                )
                assert code == 0, (out, err)
                return out

            cli.connection = port, owner
            yield core, remote, cli
        finally:
            stop.set()
            try:
                service.result(timeout=15)
            finally:
                if close:
                    backend.close()


def containers(session):
    return Docker()._run("ps", "-aq", f"--filter=label=outpost.session={session}")


def denied(core, token):
    session = core.runner.engine.get(1).session_id
    status, _ = pinned_request(
        *core.runner.backend.compute.target(),
        "POST",
        task_path(1, session, "heartbeat"),
        token.get_secret_value(),
    )
    assert status == 401, status


def cleanup(core, backend):
    task = core.runner.engine.get(1)
    denied(core, backend.token)
    print("PASS credential revoked")
    assert task.cleaned
    backend.check_removed(task.session_id)


def normal(root: Path, site=None):
    site = site or LocalSite()
    record = Record()
    chat = {"synthetic": provider("normal", record)}
    with harness(root, site.agent(), {}, 500, chat_routes=chat, site=site) as (
        core,
        remote,
        cli,
    ):
        runner = core.runner
        engine = runner.engine
        backend = runner.backend.compute
        prompt = "Fix answer.txt and run sh test.sh."
        seconds = str(site.seconds)
        queued = cli(
            "submit", REPO, "--seconds", seconds, "--budget-cents", "500", prompt=prompt
        )
        assert queued == f"1 QUEUED {REPO}\n"
        deadline = monotonic() + site.seconds
        while True:
            runner.tick()
            task = engine.get(1)
            if record.failure:
                raise record.failure
            if task.state not in (State.STARTING, State.RUNNING, State.SHIPPING):
                break
            if monotonic() > deadline:
                raise TimeoutError(task.state)
            sleep(0.5)
        assert task.state == State.SUCCEEDED, task.state
        assert cli("status", "1") == f"1 SUCCEEDED {REPO} {URL}\n"
        assert remote.writes == ["push", "draft"] and len(remote.pulls) == 1
        work = engine.accepted_work(1)
        assert (
            work and work.tip == engine.checkpoint(1).tip == remote.refs()[REF]["sha"]
        )
        source = root / "source"
        git(source, "bundle", "unbundle", "-", data=work.data)
        assert git(source, "rev-parse", work.tip + "^").decode().strip() == remote.base
        assert git(source, "show", work.tip + ":answer.txt") == b"right\n"
        _, edited, tested = (call["messages"][-1]["content"] for call in record.calls)
        assert edited == "Edited answer.txt (1 replacement)" and tested == "PASS"
        print(
            "PASS OpenCode fixture: 3 model calls, tested repair, 1 push, 1 mock draft"
        )
        # A result can arrive between cleanup and publication.
        runner.tick()
        cleanup(core, backend)
