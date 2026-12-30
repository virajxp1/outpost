"""Owner-run check: turn one real task into one draft, then remove it.

It pays for model calls and writes to the disposable repository. Needs --live.
"""

import argparse
import signal
import subprocess
import sys
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import suppress
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from urllib.parse import quote

from outpost import live
from outpost.adapters import github_live
from outpost.db.lock import CoreRunning, core_lock
from outpost.features.installation import stop_marker
from outpost.features.tasks import TaskEngine
from outpost.kernel.tasks import FINAL, State
from outpost.surfaces.cli.client import Client, Unavailable, read_token

PROMPT = "lib/add.sh must print the sum of its two arguments. Fix it."
BUDGET_CENTS = 10
SECONDS = 600
_STOPPING = False


class Interrupted(Exception):
    """The owner stopped the check."""


def _interrupt(number, frame):
    global _STOPPING
    if not _STOPPING:
        _STOPPING = True
        raise Interrupted("Stopped by signal")


def _last(path):
    if not path.exists():
        return 0
    return TaskEngine(path, create=False).last_number()


def _submit(root, repository, url, core):
    """Use the installed command, as the owner would."""
    owner = Client(url, read_token(root / live.OWNER_TOKEN))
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
                # A paused repository holds the work for days.
                with suppress(Unavailable):
                    if paused := owner.standing().paused:
                        raise live.SetupError(paused)
                if monotonic() > deadline:
                    raise live.SetupError("The task did not end in time")
                sleep(0.25)
        finally:
            command.kill()
        if command.returncode:
            raise live.SetupError("The task ended without a draft")
        return command.stdout.read()


def _warn(limits):
    print(limits, file=sys.stderr, flush=True)


def _serve(root, repository, number, accept_limits):
    """Run the core for one task and return the command's output."""
    stop, url = Event(), Future()
    with ThreadPoolExecutor(1) as pool:
        core = pool.submit(
            lambda: live.run(
                root,
                stop,
                url.set_result,
                accept_limits=accept_limits,
                locked=True,
                commands=False,  # The channel must not add tasks to this check.
            )
        )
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
    default = quote(pull["base"]["ref"], safe="")
    base = github_live.request(token, f"/repos/{repository}/branches/{default}")
    cents = engine.spent(number)
    calls, unsettled = engine.reservations(number)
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


def _unfinished(path):
    """Tasks that a core would run or publish beside this check's own."""
    if not path.exists():
        return []
    engine = TaskEngine(path, create=False)
    numbers = range(1, engine.last_number() + 1)
    return [
        n
        for n in numbers
        if ((task := engine.get(n)).state not in FINAL)
        or (task.state in (State.LOST, State.EXPIRED) and not task.recovered)
    ]


def _finish(app, root, repository, refs, number, output):
    """Verify the draft if there is one. Remove every pushed branch regardless."""
    names = ", ".join(ref.removeprefix("refs/heads/") for ref in refs)
    print(f"Removing {names} from {repository}", flush=True)
    proof = failure = cleanup_error = None
    try:
        with github_live.installation_token(*app, repository) as token:
            if output is not None:
                try:
                    proof = _verify(token, root, repository, number, output)
                except BaseException as error:  # Ctrl-C must not skip removal.
                    failure = error
            for ref, tip in refs.items():
                branch = ref.removeprefix("refs/heads/")
                try:
                    github_live.retire(token, repository, branch, tip=tip)
                except Exception as error:
                    if cleanup_error is None:
                        cleanup_error = error
            if cleanup_error is not None:
                raise cleanup_error
    except Exception as error:
        raise live.SetupError(
            f"Close the draft and delete {names} on {repository} yourself. "
            f"Cleanup failed: {live.explain(error)}"
        ) from failure
    if failure is not None:
        raise failure
    return proof


def _check_locked(root, config, repository, path, accept_limits):
    global _STOPPING
    if unfinished := _unfinished(path):
        raise live.SetupError(
            f"Task {unfinished[0]} is unfinished. Serve the folder to finish it, or "
            f"run outpost cancel {unfinished[0]} --db {path}"
        )
    if config.daily_cents < BUDGET_CENTS:
        raise live.SetupError(f"The daily limit must be at least {BUDGET_CENTS} cents")
    if path.exists() and TaskEngine(path, create=False).spent_today() + BUDGET_CENTS > (
        config.daily_cents
    ):
        raise live.SetupError("The daily limit cannot cover another check today")
    number = _last(path) + 1
    app = (config.installation_id, config.app_id, root / live.APP_KEY)
    output = proof = None
    failure = None
    cleanup_error = abandon_error = None
    try:
        output = _serve(root, repository, number, accept_limits)
    except BaseException as error:
        failure = error
    finally:
        _STOPPING = True  # Signals must not skip or abort cleanup.
        if _last(path) >= number and not isinstance(failure, CoreRunning):
            engine = TaskEngine(path, create=False)
            refs = {
                ref: tips[-1]
                for ref, tips in engine.published(repository).items()
                if int(ref.rsplit("/", 1)[1]) >= number
            }
            try:
                for new in range(number, _last(path) + 1):
                    _abandon(engine, new)
            except Exception as error:
                abandon_error = error
            if refs:
                try:
                    proof = _finish(app, root, repository, refs, number, output)
                except BaseException as error:
                    cleanup_error = error
    if cleanup_error is not None:
        if failure is not None and cleanup_error is not failure:
            raise cleanup_error from failure
        raise cleanup_error
    if abandon_error is not None:
        if failure is not None:
            raise failure from abandon_error
        raise abandon_error
    if failure is not None:
        raise failure
    if proof is None:
        raise live.SetupError("No draft was verified")
    print(f"PASS live task: {proof}. It is closed and its branch is deleted")


def check(root, accept_limits=None):
    config = live.load(root)
    if config.worker == "real":  # Its prompt, limits and proof fit no other worker.
        raise live.SetupError('This check needs "worker": "disposable" in live.json')
    repository, path = config.repository, root / live.QUEUE
    with core_lock(path):
        _check_locked(root, config, repository, path, accept_limits)


def _causes(error):
    """The last error first, then what led to it."""
    texts = []
    while error is not None:
        if (text := live.explain(error)) not in texts:
            texts.append(text)
        error = error.__cause__ or error.__context__
    return ". First error: ".join((texts[0], texts[-1]) if texts[1:] else texts)


def main(argv=None):
    global _STOPPING
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("directory", type=Path, help="private folder with live.json")
    parser.add_argument(
        "--live", action="store_true", required=True, help="approve paid, real calls"
    )
    parser.add_argument(
        "--accept-key-limits",
        action="store_true",
        help="allow a key above $1, with a reset or a later expiry",
    )
    args = parser.parse_args(argv)
    _STOPPING = False
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, _interrupt)
    try:
        check(args.directory.resolve(), _warn if args.accept_key_limits else None)
    except (Exception, KeyboardInterrupt) as error:
        sys.exit(f"FAIL {_causes(error)}")


if __name__ == "__main__":
    main()
