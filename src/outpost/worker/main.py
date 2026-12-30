"""One local assignment. The launcher supplies the job and owns cleanup.

This process holds the session token. The agent and all repository code run
inside the devcontainer and reach it only through exec streams.
"""

import json
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from functools import partial
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep, time
from typing import Protocol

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
from outpost.worker import checks, packages, real, workspace
from outpost.worker.exchange import Exchange
from outpost.worker.opencode import Agent, approved_edit, repair, server
from outpost.worker.repository import (
    TEST_COMMAND,
    Base,
    checkout,
    checkout_real,
    commit_files,
    committed,
    editable,
    proposal,
    read_file,
    result_tip,
)
from outpost.worker.tools import instructions, live_chat

INTERVAL = 5.0
# A core may be away for two minutes and start again. The worker then needs time to
# notice, because one heartbeat can wait for 30 seconds.
CONTACT_SECONDS = 180
type Request = Callable[[str, bytes], bytes]
FAILS = f'{TEST_COMMAND} >/dev/null; if [ "$?" = 1 ]; then printf RED; fi'
# A continued base may already pass, but its test must still run.
RUNS = f'{TEST_COMMAND} >/dev/null; if [ "$?" -le 1 ]; then printf RAN; fi'
# Test the committed files in a fresh directory, not the agent's working copy.
_TEST = (
    'cd "$(mktemp -d -p "$PWD")" && tar -xf - && '
    f'( {TEST_COMMAND}; printf "\\n%s" "$?" )'
)
_REPORT_WAITS = (1, 3)  # The core may be starting again.
# The core validates uploads in a container and waits for the model provider.
# It allows ten minutes to download a task's packages.
_SECONDS = {
    "activity": 2,
    "log": 5,
    "stop": 5,
    "checked": 5,
    "base": 120,
    "packages": 660,
    "model": 600,
    "checkpoint": 120,
    "result": 120,
}
_MAX_LIST = 4 << 20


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
                timeout=timeout(_SECONDS.get(action, 30)),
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


class Watched(Protocol):
    def exited(self) -> bool: ...

    def kill(self) -> None: ...


@dataclass
class _Current:
    """The agent while it works. Contact continues before and after that."""

    agent: Agent | None = None

    def exited(self) -> bool:
        agent = self.agent
        # The heartbeat asks from its own thread, and a planned end is no exit.
        return agent is not None and agent.exited() and self.agent is agent

    def kill(self) -> None:
        if agent := self.agent:
            agent.kill()


class _Line:
    """Whether the core still answers. Once it is lost or refuses, that is final."""

    def __init__(self) -> None:
        self._refused, self._lost = Event(), Event()
        self._heard = monotonic()

    def beat(self, request: Request) -> bool:
        """Send one heartbeat. Return False once the session is over."""
        asked = monotonic()
        try:
            request("heartbeat", b"")
            self._heard = asked
        except PermissionError:
            self._refused.set()
            return False
        except OSError:
            pass  # The core may be starting again.
        return not self._silent()

    def _silent(self) -> bool:
        if monotonic() - self._heard >= CONTACT_SECONDS:
            self._lost.set()
        return self._lost.is_set()

    def check(self) -> None:
        if self._refused.is_set():
            raise PermissionError("worker contact refused")
        if self._silent():  # Also while a heartbeat still waits for its answer.
            raise OSError("lost contact with the core")


@contextmanager
def contact(request: Request, agent: Watched) -> Generator[Callable[[], None]]:
    """Yield a check that raises once the core has refused or lost this worker."""
    stop = Event()
    line = _Line()

    def heartbeat() -> None:
        due = monotonic() + INTERVAL
        while not stop.wait(max(0, due - monotonic())):
            # Contact must not outlive the agent, even during a model call.
            if agent.exited():
                return
            if not line.beat(request):
                agent.kill()
                return
            due += INTERVAL
            if due < monotonic():
                due = monotonic() + INTERVAL

    thread = Thread(target=heartbeat)
    thread.start()
    try:
        yield line.check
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
    launch: packages.Launch,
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


def _insist(request: Request, action: str, body: bytes) -> None:
    """Send a short report again while the core gives no answer. Repeats are safe."""
    for wait in _REPORT_WAITS:
        try:
            request(action, body)
        except PermissionError:
            raise  # The core has answered.
        except OSError:
            sleep(wait)
        else:
            return
    request(action, body)


def _give_up(request: Request, reason: str) -> None:
    """End the task with a fixed reason."""
    with suppress(OSError):  # The session may already be closed.
        _insist(request, "stop", reason.encode())


def run_real(
    request: Request,
    base: str,
    prompt: str,
    *,
    launch: packages.Launch,
    live_model: str,
    environment: Environment,
    started: Callable[[Agent], None] = lambda _: None,
    activity: Callable[[], None],
) -> None:
    """Let the agent work over many turns, then submit the files it changed.

    Before stopping, end the task with a fixed reason. The core judges only the
    result.
    """
    ends: list[float] = []

    @contextmanager
    def timed(snapshot: Snapshot) -> Generator[Worker]:
        ends.append(monotonic() + REAL.seconds)
        with launch(snapshot) as worker:
            yield worker

    give_up = partial(_give_up, request)
    try:
        text = partial(real.instructions, prompt, environment=environment)
        _run_real(
            request, base, text, timed, live_model, environment, started, activity
        )
    except Stopped as error:
        give_up(str(error))
        raise
    except ChangeRefused as error:
        # Name the rule only. A file name is the agent's own text.
        give_up(refusal_text(error.rule))
        raise
    except ImageMissing as error:
        give_up(str(error))
        raise
    except Exception:
        # Docker ends the container at its limit, which looks like any failure.
        ended = bool(ends) and monotonic() >= ends[-1]
        give_up(Stop.TIME if ended else Stop.FAILED)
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


class _RealModel:
    """Pass the agent's requests to the core, and its replies back."""

    def __init__(
        self, exchange: Exchange, model: str, activity: Callable[[], None]
    ) -> None:
        self._exchange, self._activity = exchange, activity
        self._chat = real.Conversation(model)

    def __call__(self, body: bytes) -> bytes:
        data = self._chat.request(body)
        self._activity()
        try:
            reply: object = json.loads(self._exchange.request("model", data))["text"]
        except PermissionError:
            raise Stopped(Stop.REFUSED) from None
        except OSError:
            raise Stopped(Stop.PROVIDER) from None
        if not isinstance(reply, str):
            raise Stopped(Stop.REPLY)
        self._exchange.refresh()
        return self._chat.reply(reply)


def _run_real(
    request: Request,
    base: str,
    instructions: Callable[[Base], str],
    launch: packages.Launch,
    live_model: str,
    environment: Environment,
    started: Callable[[Agent], None],
    activity: Callable[[], None],
) -> None:
    progress = _once(request)
    current = _Current()
    folders = environment.folders
    with TemporaryDirectory() as directory:
        repo = Path(directory) / "objects.git"
        bundle_base = _real_base(request)
        progress(b"checkout")
        found = checkout_real(repo, bundle_base, base)
        del bundle_base
        text = instructions(found)
        packages.require_installable(found, folders)
        files = packages.listed(request) if folders else {}
        with contact(request, current) as check:
            judge = partial(
                checks.run, launch, request, files, environment, contact=check
            )
            progress(b"checking the base")
            judge(found.snapshot, base=True)
            # The task may only take 30 minutes until here.
            request("ready", b"")
            check()
            if folders:
                progress(b"installing")
            # Close the agent's container before the next one opens. Two would need
            # twice the memory.
            with packages.prepared(
                launch, found.snapshot, request, files, folders
            ) as worker:
                exchange = Exchange(worker, request, progress)
                exchange.refresh()
                model = _RealModel(exchange, live_model, activity)
                with server(
                    worker,
                    settings=real.config(),
                    environment=real_environment(),
                    libraries=False,
                ) as agent:
                    current.agent = agent
                    # Contact lost before this line had no agent to kill.
                    check()
                    started(agent)
                    progress(b"editing")
                    agent.converse(text, model, REAL_REPOSITORY.calls)
                    check()
                    current.agent = None
                    agent.kill()
                    worker.run(real.STOP_ALL)
                    changed = workspace.changes(worker, found)
                    bundle = commit_files(repo, base, changed)
                    reports.edit(request, list(changed), repo)
                    check()
                    exchange.collect()
            check()
            progress(b"checking the change")
            final = committed(repo)
            packages.require_installable(final, folders)
            judge(final.snapshot, base=False)
            # Send nothing earlier, so that no unchecked work can be published. The
            # core keeps work only for the commit that is named here.
            _insist(request, "checked", result_tip(repo).encode())
            request("checkpoint", bundle)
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
