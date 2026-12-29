"""One local assignment. The launcher supplies the job and owns cleanup.

This process holds the session token. The agent and all repository code run
inside the devcontainer and reach it only through exec streams.
"""

import json
import sys
from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass
from functools import partial
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, time

from outpost.adapters.compute.devcontainer import Snapshot, Worker, launch
from outpost.adapters.compute.docker import REAL, ImageMissing
from outpost.adapters.git import ChangeRefused, refusal_text
from outpost.features.bundles import MAX_BASE_BYTES
from outpost.features.packages import Limits as PackageLimits
from outpost.kernel.compute import WorkerBootstrap
from outpost.kernel.files import MAX_BYTES, timeout, valid_name
from outpost.kernel.images import Environment
from outpost.kernel.routes import task_path
from outpost.kernel.spending import REAL_REPOSITORY
from outpost.kernel.stops import Stop, Stopped
from outpost.listeners import pinned_request
from outpost.worker import activity as reports
from outpost.worker import packages, real, workspace
from outpost.worker.exchange import Exchange
from outpost.worker.opencode import Agent, approved_edit, repair, server
from outpost.worker.repository import (
    TEST_COMMAND,
    Base,
    checkout,
    checkout_real,
    commit_files,
    editable,
    proposal,
    read_file,
)
from outpost.worker.tools import instructions, live_chat

INTERVAL = 5.0
type Request = Callable[[str, bytes], bytes]
FAILS = f'{TEST_COMMAND} >/dev/null; if [ "$?" = 1 ]; then printf RED; fi'
# A continued base may already pass, but its test must still run.
RUNS = f'{TEST_COMMAND} >/dev/null; if [ "$?" -le 1 ]; then printf RAN; fi'
# Test the committed files in a fresh directory, not the agent's working copy.
_TEST = (
    'cd "$(mktemp -d -p "$PWD")" && tar -xf - && '
    f'( {TEST_COMMAND}; printf "\\n%s" "$?" )'
)
# The core validates uploads in a container and waits for the model provider.
# It allows ten minutes to download a task's packages.
_SECONDS = {
    "activity": 2,
    "base": 120,
    "packages": 660,
    "model": 600,
    "checkpoint": 120,
    "result": 120,
}
_MAX_LIST = 4 << 20
type Launch = Callable[[Snapshot], AbstractContextManager[Worker]]


def test_output(data: bytes) -> tuple[bytes, bool]:
    """The shell appends the status after stdout, even on success."""
    output, separator, status = data.rpartition(b"\n")
    if not separator:
        raise OSError("missing test status")
    return output, status == b"0" and output == b"PASS"


class Job(WorkerBootstrap):
    """Worker-side request binding for the shared private launch input."""

    def request(self, action: str, body: bytes) -> bytes:
        method = "GET" if action in ("base", "files", "packages") else "POST"
        limit = {"files": 65536, "packages": _MAX_LIST}.get(action, MAX_BASE_BYTES)
        if action.startswith("packages/"):
            method, limit = "GET", PackageLimits().file_bytes
        if action.startswith(("files/", "put/")):
            operation, _, name = action.partition("/")
            if not valid_name(name) or len(body) > MAX_BYTES:
                raise OSError("invalid file transfer")
            action = f"files/{name}"
            method = "PUT" if operation == "put" else "GET"
            limit = MAX_BYTES if method == "GET" else 65536
        try:
            status, reply = pinned_request(
                self.address,
                self.port,
                self.pin,
                method,
                task_path(self.number, self.session_id, action),
                self.token.get_secret_value(),
                body,
                timeout=timeout(_SECONDS.get(action, 5 if action == "log" else 30)),
                limit=limit,
            )
        except HTTPException:
            raise OSError("invalid core reply") from None
        if action == "files" or action.startswith("files/"):
            if status in (401, 403):
                raise PermissionError("file access denied")
            if status != (201 if method == "PUT" else 200):
                # A lost PUT response can mean the name is already committed.
                raise OSError(f"file transfer failed ({status})")
        elif status != 200:
            raise (PermissionError if status < 500 else OSError)(action)
        return reply


@contextmanager
def contact(
    request: Request, agent: Agent, *, finished: Event | None = None
) -> Generator[Callable[[], None]]:
    """Once finished is set, contact continues without the agent."""
    stop = Event()
    refused = Event()

    def check() -> None:
        if refused.is_set():
            raise PermissionError("worker contact refused")

    def heartbeat() -> None:
        due = monotonic() + INTERVAL
        while not stop.wait(max(0, due - monotonic())):
            # Contact must not outlive the agent, even during a model call.
            if agent.exited() and not (finished and finished.is_set()):
                return
            try:
                request("heartbeat", b"")
            except PermissionError:
                refused.set()
                agent.kill()
                return
            except OSError:
                pass  # The core decides how much silence ends the session.
            due += INTERVAL
            if due < monotonic():
                due = monotonic() + INTERVAL

    thread = Thread(target=heartbeat)
    thread.start()
    try:
        yield check
    finally:
        stop.set()
        thread.join()


def _progress(request: Request, label: bytes) -> None:
    try:
        request("log", label)
    except PermissionError:
        raise
    except OSError:
        pass  # Losing an optional update must not abort the repair.


@dataclass
class _Model:
    exchange: Exchange
    live_model: str | None
    activity: Callable[[], None]
    originals: dict[str, bytes]
    approved: tuple[str, frozenset[bytes]] | None = None

    def __call__(self, body: bytes) -> bytes:
        if self.live_model is not None:
            body = live_chat(body, self.live_model)
        self.activity()
        stream: object = json.loads(self.exchange.request("model", body))["text"]
        if not isinstance(stream, str) or not stream:
            raise OSError("invalid model response")
        data = stream.encode()
        if self.approved is None:
            # Stop before the edit runs and further model calls cost money.
            self.approved = approved_edit(data, self.originals)
        self.exchange.refresh()
        return data


def run(
    request: Request,
    base: str,
    prompt: str,
    *,
    launch: Launch,
    live_model: str | None = None,
    continued: bool = False,
    started: Callable[[Agent], None] = lambda _: None,
    activity: Callable[[], None],
) -> None:
    """Request must bound each call and support concurrent ones.

    It raises PermissionError on denial and another OSError on lost transport.
    """

    progress = partial(_progress, request)

    with TemporaryDirectory() as directory:
        repo = Path(directory) / "objects.git"
        bundle_base = request("base", b"")
        progress(b"checkout")
        snapshot = checkout(repo, bundle_base, base, live=live_model is not None)
        del bundle_base
        sources = editable(snapshot)
        originals = {path: data for path, data, _ in snapshot.files}
        if live_model is not None:
            prompt = instructions(prompt, originals)
        with launch(snapshot) as worker:
            check_base, expected = (RUNS, b"RAN") if continued else (FAILS, b"RED")
            if worker.run(("sh", "-c", check_base)) != expected:
                raise OSError(
                    "test did not run" if continued else "expected failing test"
                )
            exchange = Exchange(worker, request, progress)
            exchange.refresh()
            with server(worker, sources) as agent:
                request("ready", b"")
                with contact(request, agent) as check:
                    started(agent)
                    progress(b"editing")
                    model = _Model(exchange, live_model, activity, originals)
                    name = repair(agent, prompt, model, sources)
                    check()
                    answer = worker.run(("sh", "-c", read_file(name)))
                    if model.approved is None or (
                        name != model.approved[0] or answer not in model.approved[1]
                    ):
                        raise OSError("Checkout differs from the approved edit")
                    bundle = proposal(repo, base, answer, name)
                    tested = Snapshot(
                        tuple(
                            (path, answer if path == name else data, executable)
                            for path, data, executable in snapshot.files
                        )
                    )
                    reports.edit(request, [name], repo)
                    progress(b"testing")
                    output = worker.run(("sh", "-c", _TEST), data=tested.tar())
                    stdout, passed = test_output(output)
                    reports.result(request, stdout, passed)
                    if not passed:
                        raise OSError("test failed")
                    check()
                    request("checkpoint", bundle)
                    check()
                    exchange.collect()
                    check()
                    request("result", bundle)


def run_real(
    request: Request,
    base: str,
    prompt: str,
    *,
    launch: Launch,
    live_model: str,
    environment: Environment,
    checks: Sequence[str] = (),
    started: Callable[[Agent], None] = lambda _: None,
    activity: Callable[[], None],
) -> None:
    """Let the agent work over many turns, then submit the files it changed.

    Report a fixed reason before stopping. The core judges only the result.
    """
    ends: list[float] = []

    @contextmanager
    def timed(snapshot: Snapshot) -> Generator[Worker]:
        ends.append(monotonic() + REAL.seconds)
        with launch(snapshot) as worker:
            yield worker

    def explain(reason: str) -> None:
        with suppress(OSError):  # The session may already be closed.
            request("log", reason.encode())

    try:
        text = partial(
            real.instructions, prompt, checks=checks, environment=environment
        )
        _run_real(
            request, base, text, timed, live_model, environment, started, activity
        )
    except Stopped as error:
        explain(str(error))
        raise
    except ChangeRefused:
        raise  # The rule is in the log already.
    except ImageMissing as error:
        explain(str(error))
        raise
    except Exception:
        # Docker ends the container at its limit, which looks like any failure.
        ended = bool(ends) and monotonic() >= ends[0]
        explain(Stop.TIME if ended else Stop.FAILED)
        raise


def real_environment() -> str:
    """Keep OpenCode's own files out of the repository."""
    zone = real.steady_zone(time(), REAL.seconds)
    return "HOME=/tmp TMPDIR=/tmp" + (f" TZ={zone}" if zone else "")


def _once(request: Request) -> Callable[[bytes], None]:
    """Repeat no label. The core keeps few lines, and a reason comes last."""
    told: set[bytes] = set()

    def progress(label: bytes) -> None:
        if label not in told:
            told.add(label)
            _progress(request, label)

    return progress


def _real_base(request: Request) -> bytes:
    try:
        return request("base", b"")
    except PermissionError:
        raise Stopped(Stop.BASE) from None


def _allowed(request: Request, bundle: bytes, refusal: ChangeRefused | None) -> bytes:
    if refusal is None:
        return bundle
    _progress(request, refusal_text(refusal.rule).encode())
    # The core refuses the commit too, names the file and ends the task.
    with suppress(OSError):
        request("checkpoint", bundle)
    raise refusal


@contextmanager
def _prepared(
    request: Request,
    found: Base,
    launch: Launch,
    environment: Environment,
    progress: Callable[[bytes], None],
) -> Generator[Worker]:
    """Install the packages before any code of the repository runs."""
    folders = environment.folders
    packages.require_installable(found, folders)
    files = packages.listed(request) if folders else {}
    with launch(found.snapshot) as worker:
        if folders:
            progress(b"installing")
            packages.install(worker, request, files, folders)
        yield worker


def _run_real(
    request: Request,
    base: str,
    instructions: Callable[[Base], str],
    launch: Launch,
    live_model: str,
    environment: Environment,
    started: Callable[[Agent], None],
    activity: Callable[[], None],
) -> None:
    progress = _once(request)
    chat = real.Conversation(live_model)
    finished = Event()
    with TemporaryDirectory() as directory:
        repo = Path(directory) / "objects.git"
        bundle_base = _real_base(request)
        progress(b"checkout")
        found = checkout_real(repo, bundle_base, base)
        del bundle_base
        text = instructions(found)
        with _prepared(request, found, launch, environment, progress) as worker:
            exchange = Exchange(worker, request, progress)
            exchange.refresh()

            def model(body: bytes) -> bytes:
                data = chat.request(body)
                activity()
                try:
                    reply: object = json.loads(request("model", data))["text"]
                except PermissionError:
                    raise Stopped(Stop.REFUSED) from None
                except OSError:
                    raise Stopped(Stop.PROVIDER) from None
                if not isinstance(reply, str):
                    raise Stopped(Stop.REPLY)
                exchange.refresh()
                return chat.reply(reply)

            with (
                server(
                    worker,
                    settings=real.config(),
                    environment=real_environment(),
                    libraries=False,
                ) as agent,
            ):
                request("ready", b"")
                with contact(request, agent, finished=finished) as check:
                    started(agent)
                    progress(b"editing")
                    agent.converse(text, model, REAL_REPOSITORY.calls)
                    check()
                    finished.set()
                    agent.kill()
                    worker.run(real.STOP_ALL)
                    changed = workspace.changes(worker, found)
                    bundle = _allowed(request, *commit_files(repo, base, changed))
                    reports.edit(request, list(changed), repo)
                    check()
                    request("checkpoint", bundle)
                    check()
                    exchange.collect()
                    check()
                    request("result", bundle)


def main() -> None:
    try:
        job = Job.model_validate_json(sys.stdin.buffer.read())
        if job.real_repository:
            # The job's own rules require both.
            assert job.live_model is not None and job.environment is not None
            image = job.environment.image
            run_real(
                job.request,
                job.base,
                job.prompt,
                launch=partial(launch, session_id=job.session_id, image=image),
                live_model=job.live_model,
                environment=job.environment,
                checks=job.checks,
                activity=lambda: None,
            )
            return
        run(
            job.request,
            job.base,
            job.prompt,
            live_model=job.live_model,
            continued=job.continued,
            launch=partial(launch, opencode=True, session_id=job.session_id),
            activity=lambda: None,
        )
    except Exception as error:
        # A message or traceback could quote the prompt or repository content.
        sys.exit(f"Worker stopped: {type(error).__name__}")


if __name__ == "__main__":
    main()
