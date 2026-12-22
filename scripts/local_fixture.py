"""Loopback core and installed CLI with the recorded OpenCode task."""

from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from ssl import PEM_cert_to_DER_cert
from threading import Event
from time import monotonic, sleep

from check_worker import POLICY, REPO, Record, provider, repository
from local_core import prepare
from test_cli_flow import URL, outpost
from test_listeners import LOCAL
from test_publication import REF, Remote

from outpost.adapters.compute.docker import Docker
from outpost.adapters.git import git
from outpost.app import Core
from outpost.db.lock import core_lock
from outpost.features.local import LocalCompute, _scratch
from outpost.kernel.tasks import State
from outpost.listeners import pinned_request, serve
from outpost.surfaces.cli.client import read_token


class Manual:
    """Let each scenario control exactly when the runner claims or sweeps."""

    def run(self, stop):
        stop.wait()


@contextmanager
def harness(root, compute, routes, daily, *, chat_routes=None, close=True, remote=None):
    path = root / "tasks.db"
    if remote is None:
        owner, token, cert, key = prepare(root)
        remote = repository(root / "source", Remote)
    else:
        token = root / "owner-token"
        owner = read_token(token)
        cert, key = root / "cert", root / "key"
    pin = sha256(PEM_cert_to_DER_cert(cert.read_text())).hexdigest()
    started = Future()
    stop = Event()
    backend = compute(lambda: (LOCAL, started.result()[1]), pin)
    with core_lock(path), ThreadPoolExecutor() as pool:
        core = Core(
            path,
            owner,
            POLICY,
            remote.app(),
            backend,
            routes,
            chat_routes=chat_routes,
        )
        core.runner.engine.set_daily_budget(daily)
        service = pool.submit(
            serve,
            core.owner,
            core.worker,
            Manual(),
            LOCAL,
            cert,
            key,
            stop,
            0,
            0,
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

            yield core, remote, cli
        finally:
            stop.set()
            try:
                service.result(timeout=15)
            finally:
                if close:
                    backend.close()


class Observed(LocalCompute):
    def launch(self, assignment, request, token):
        super().launch(assignment, request, token)
        self.token = token
        self.process = self._workers[assignment.session_id]


def containers(session):
    return Docker()._run("ps", "-aq", f"--filter=label=outpost.session={session}")


def denied(core, token):
    backend = core.runner.backend.compute
    session = core.runner.engine.get(1).session_id
    status, _ = pinned_request(
        *backend._endpoint(),
        backend._pin,
        "POST",
        f"/tasks/1/{session}/heartbeat",
        token.get_secret_value(),
    )
    assert status == 401, status


def cleanup(core, backend):
    task = core.runner.engine.get(1)
    denied(core, backend.token)
    print("PASS credential revoked")
    assert task.cleaned and not containers(task.session_id)
    print("PASS container removed")
    assert not _scratch(task.session_id).exists()
    print("PASS scratch removed")
    assert backend.process.poll() is not None
    print("PASS worker stopped")


def normal(root: Path):
    record = Record()
    chat = {"synthetic": provider("normal", record)}
    with harness(root, Observed, {}, 500, chat_routes=chat) as (core, remote, cli):
        runner = core.runner
        engine = runner.engine
        backend = runner.backend.compute
        prompt = "Fix answer.txt and run sh test.sh."
        queued = cli(
            "submit", REPO, "--seconds", "300", "--budget-cents", "500", prompt=prompt
        )
        assert queued == f"1 QUEUED {REPO}\n"
        deadline = monotonic() + 300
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
