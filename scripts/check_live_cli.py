"""Owner-run check: turn one real task into one draft, then remove it.

It pays for model calls and writes to the disposable repository. Needs --live.
"""

import argparse
import signal
import sqlite3
import subprocess
import sys
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
from threading import Event
from time import monotonic, sleep

from outpost import live
from outpost.adapters import github_live
from outpost.db.lock import owner_lock
from outpost.features.installation import stop_marker
from outpost.features.tasks import TaskEngine
from outpost.kernel.tasks import State

PROMPT = "lib/add.sh must print the sum of its two arguments. Fix it."
BUDGET_CENTS = 10
SECONDS = 600


def _last(path):
    if not path.exists():
        return 0
    with sqlite3.connect(path) as db:
        return db.execute("SELECT coalesce(max(number), 0) FROM task").fetchone()[0]


def _submit(root, repository, url, core):
    """Use the installed command, as the owner would."""
    command = subprocess.Popen(
        [
            *("outpost", "submit", repository, "--wait"),
            *("--core", url, "--token-file", str(root / live.OWNER_TOKEN)),
            *("--seconds", str(SECONDS), "--budget-cents", str(BUDGET_CENTS)),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    with command:
        try:
            command.stdin.write(PROMPT)
            command.stdin.close()
            deadline = monotonic() + SECONDS + 300
            while command.poll() is None:
                # The command alone would wait forever after either stop.
                if core.done() or stop_marker(root / live.QUEUE).exists():
                    raise live.SetupError("The core stopped GitHub access or ended")
                if monotonic() > deadline:
                    raise live.SetupError("The task did not end in time")
                sleep(0.25)
        finally:
            command.kill()
        if command.returncode:
            raise live.SetupError("The task ended without a draft")
        return command.stdout.read()


def _serve(root, repository, number):
    """Run the core for one task and return the command's output."""
    stop, url = Event(), Future()
    with ThreadPoolExecutor(1) as pool:
        core = pool.submit(live.run, root, stop, url.set_result)
        try:
            wait((core, url), return_when=FIRST_COMPLETED)
            if core.done():
                return core.result()
            output = _submit(root, repository, url.result(), core)
            engine = TaskEngine(root / live.QUEUE, create=False)
            deadline = monotonic() + 30
            while not engine.get(number).cleaned and monotonic() < deadline:
                sleep(0.25)
            return output
        finally:
            stop.set()
            core.result()


def _verify(token, root, repository, number, output):
    path = root / live.QUEUE
    engine = TaskEngine(path, create=False)
    task, tip = engine.get(number), engine.accepted_work(number).tip
    pull = github_live.request(
        token, f"/repos/{repository}/pulls/{task.draft_url.split('/')[-1]}"
    )
    default = pull["base"]["ref"]
    base = github_live.request(token, f"/repos/{repository}/branches/{default}")
    cents = engine.spent(number)
    with sqlite3.connect(path) as db:
        query = "SELECT count(*) FROM reservation WHERE number=? AND settled_cents "
        calls, unsettled = (
            db.execute(query + test, (number,)).fetchone()[0]
            for test in ("IS NOT NULL", "IS NULL")
        )
    checks = {
        "result": output == f"{number} SUCCEEDED {repository} {task.draft_url}\n",
        "open draft": pull["draft"] is True and pull["state"] == "open",
        "tested commit": pull["head"]["sha"] == tip,
        "unchanged default branch": base["commit"]["sha"] == task.base,
        "removed worker": task.cleaned,
        "settled spend": not unsettled and 0 < cents <= BUDGET_CENTS,
    }
    for name, passed in checks.items():
        if not passed:
            raise live.SetupError(f"Verification failed: {name}")
    return f"{task.draft_url} was a draft. {calls} model calls, at most {cents} cents"


def _abandon(engine, number):
    """Leave nothing that a later core would run or publish."""
    task = engine.get(number)
    if task.state in (State.QUEUED, State.STARTING, State.RUNNING):
        engine.cancel(number)
    elif task.state == State.SHIPPING:
        engine.finish_publication(number, None)
    elif task.state in (State.LOST, State.EXPIRED):
        engine.mark_recovered(number)


def _remove(token, repository, refs):
    for ref, tip in refs.items():
        branch = ref.removeprefix("refs/heads/")
        try:
            github_live.retire(token, repository, branch, tip=tip)
        except Exception as error:
            raise live.SetupError(
                f"Close the draft and delete branch {branch} on {repository} "
                f"yourself. Cleanup failed: {live.explain(error)}"
            ) from None


def check(root):
    config = live.load(root)
    repository, path = config.repository, root / live.QUEUE
    before = _last(path)
    app = (config.installation_id, config.app_id, root / live.APP_KEY)
    output = None
    try:
        output = _serve(root, repository, before + 1)
    finally:
        # The core has stopped. Only this process can change the queue now.
        numbers = range(before + 1, _last(path) + 1)
        if numbers:
            engine = TaskEngine(path, create=False)
            pushed = engine.published(repository)
            refs = {f"refs/heads/outpost/{number}" for number in numbers}
            refs = {ref: tip for ref, tip in pushed.items() if ref in refs}
            with owner_lock(path):
                for number in numbers:
                    _abandon(engine, number)
            if refs:
                print(f"Removing {', '.join(refs)} from {repository}", flush=True)
                with github_live.installation_token(*app, repository) as token:
                    try:
                        if output is not None:
                            proof = _verify(token, root, repository, before + 1, output)
                    finally:
                        _remove(token, repository, refs)
    print(f"PASS live task: {proof}. It is closed and its branch is deleted")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("directory", type=Path, help="private folder with live.json")
    parser.add_argument(
        "--live", action="store_true", required=True, help="approve paid, real calls"
    )
    args = parser.parse_args(argv)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    try:
        check(args.directory.resolve())
    except Exception as error:
        first = error.__context__
        cause = f" First error: {live.explain(first)}." if first else ""
        sys.exit(f"FAIL {live.explain(error)}.{cause}")


if __name__ == "__main__":
    main()
