"""Run disposable CLI-to-Docker sessions with loopback-only test transports."""

import json
import sys
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import patch

from local_fixture import (
    REF,
    REPO,
    Observed,
    cleanup,
    containers,
    denied,
    harness,
    normal,
)

from outpost.features.canary import Provider, check_budget, check_statuses
from outpost.features.local import LocalCompute, _scratch
from outpost.kernel.tasks import State


def submit(cli, limit, number=1):
    out = cli(
        "submit",
        REPO,
        "--seconds",
        "600",
        "--budget-cents",
        str(limit),
        prompt="local check",
    )
    assert out == f"{number} QUEUED {REPO}\n"


def scripted(root, mode):
    command = (
        sys.executable,
        str(Path(__file__).with_name("local_worker.py")),
        str(root / "report"),
        mode,
    )
    return partial(Observed, command=command)


def launch(root, core, cli, limit):
    submit(cli, limit)
    core.runner.tick()
    backend = core.runner.backend.compute
    session = core.runner.engine.get(1).session_id
    deadline = monotonic() + 150
    report = root / "report"
    while not report.exists():
        if backend.exited(session) or monotonic() >= deadline:
            raise RuntimeError(f"Missing worker report for {root.name}")
        sleep(0.1)
    assert containers(session)
    return backend, json.loads(report.read_text())


def budget(root, limit, daily, calls):
    print(f"Budget task={limit} daily={daily}")
    provider = Provider()
    # Keep reservation and admission on one UTC day even across midnight.
    with (
        harness(root, scripted(root, "budget"), provider.routes(), daily) as (
            core,
            remote,
            cli,
        ),
        patch.object(
            core.runner.engine, "_clock", return_value=core.runner.engine._clock()
        ),
    ):
        backend, report = launch(root, core, cli, limit)
        engine = core.runner.engine
        check_budget(engine, provider, report["model"], calls)
        if calls:
            cli("cancel", "1")
            core.runner.tick()
            submit(cli, limit, 2)
        core.runner.tick()
        if calls:
            task = engine.get(2)
            assert task.state == State.QUEUED and task.session_id is None
            print("PASS daily limit exhausted before claim, QUEUED")
            engine.set_daily_budget(daily + limit)
            assert cli("cancel", "2") == f"2 CANCELLED {REPO}\n"
            core.runner.tick()
            assert engine.get(2).state == State.CANCELLED
            assert engine.get(2).session_id is None and not backend._workers
            assert not any(
                ref.startswith("refs/heads/outpost/") for ref in remote.refs()
            )
            print("PASS queued cancellation without a session")
        assert not remote.writes and not remote.pulls
        print("PASS no push or draft")
        cleanup(core, backend)


def attack(root):
    provider = Provider()
    with harness(root, scripted(root, "attack"), provider.routes(), 50) as (
        core,
        remote,
        cli,
    ):
        backend, report = launch(root, core, cli, 50)
        check_statuses(
            report,
            dict(
                cross_session=401,
                cross_task=401,
                model=403,
                provider=403,
                price=403,
                zero_retention=403,
                malformed=422,
                protected=422,
            ),
        )
        engine = core.runner.engine
        assert engine.get(1).state == State.RUNNING
        assert engine.accepted_work(1) is None and engine.checkpoint(1) is None
        cli("cancel", "1")
        core.runner.tick()
        assert not provider.calls and not engine.spent(1)
        print("PASS no unauthorized forward")
        assert not remote.writes and not remote.pulls
        print("PASS no unauthorized push or draft")
        cleanup(core, backend)
        return backend.token


def restart(root, old_token):
    provider = Provider(unknown=True)
    with ExitStack() as stack:
        with harness(
            root, scripted(root, "hang"), provider.routes(), 50, close=False
        ) as (core, remote, cli):
            stack.callback(core.runner.backend.compute.close)
            backend, report = launch(root, core, cli, 50)
            denied(core, old_token)
            print("PASS prior session credential denied on active session")
            tip = report.pop("tip")
            check_statuses(report, dict(checkpoint=200, unknown=503))
            assert len(provider.calls) == 1 and not remote.writes
        with harness(root, LocalCompute, provider.routes(), 50, remote=remote) as (
            reopened,
            remote,
            cli,
        ):
            runner = reopened.runner
            engine = runner.engine
            start = engine.get(1).restarted_at
            with patch.object(engine, "_clock", return_value=start + 59):
                runner.tick()
                assert engine.get(1).state == State.RUNNING
            with patch.object(engine, "_clock", return_value=start + 60):
                runner.tick()
                task = engine.get(1)
                assert task.state == State.LOST and task.recovered
            print("PASS RUNNING at 59s, LOST at 60s after restart")
            assert remote.writes == ["push"] and not remote.pulls
            assert remote.refs()[REF]["sha"] == engine.checkpoint(1).tip == tip
            print("PASS only the verified checkpoint pushed, no draft")
            assert engine.spent(1) == 2
            print("PASS unknown two-cent charge retained")
            assert task.cleaned and not containers(task.session_id)
            assert not _scratch(task.session_id).exists()
            # WORKER-7. Only the original compute owns the hung process group.
            stack.close()
            cleanup(reopened, backend)


def main():
    # local_fixture loads check_worker, which adds the test fixtures to sys.path.
    from budget_cases import BUDGET_CASES

    if not __debug__:
        raise RuntimeError("Canary requires Python assertions")
    with TemporaryDirectory() as temp:
        root = Path(temp)
        normal(root / "fixture")
        for case in BUDGET_CASES:
            budget(root / f"budget-{case[0]}-{case[1]}", *case)
        token = attack(root / "attack")
        restart(root / "restart", token)
    print("PASS local canary")


if __name__ == "__main__":
    main()
