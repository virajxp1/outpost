"""One local assignment. The launcher supplies the job and owns cleanup.

This process holds the session token. The agent and all repository code run
inside the devcontainer and reach it only through exec streams.
"""

import json
import shlex
import sys
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from functools import partial
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic

from outpost.adapters.compute.devcontainer import Snapshot, Worker, launch
from outpost.features.bundles import MAX_BASE_BYTES
from outpost.kernel.compute import WorkerBootstrap
from outpost.kernel.files import MAX_BYTES, timeout, valid_name
from outpost.kernel.routes import task_path
from outpost.listeners import pinned_request
from outpost.worker import activity as reports
from outpost.worker.exchange import Exchange
from outpost.worker.opencode import Agent, approved_edit, repair, server
from outpost.worker.repository import (
    MAX_ANSWER,
    TEST_COMMAND,
    checkout,
    editable,
    proposal,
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
_SECONDS = {"activity": 2, "base": 120, "model": 600, "checkpoint": 120, "result": 120}
type Launch = Callable[[Snapshot], AbstractContextManager[Worker]]


def test_output(data: bytes) -> tuple[bytes, bool]:
    """The shell appends the status after stdout, even on success."""
    output, separator, status = data.rpartition(b"\n")
    if not separator:
        raise OSError("missing test status")
    return output, status == b"0" and output == b"PASS"


def read_file(name: str) -> str:
    """Read one file past the size limit by one byte. Refuse a symbolic link."""
    quoted = shlex.quote(name)
    return f"[ -f {quoted} ] && [ ! -L {quoted} ] && head -c {MAX_ANSWER + 1} {quoted}"


class Job(WorkerBootstrap):
    """Worker-side request binding for the shared private launch input."""

    def request(self, action: str, body: bytes) -> bytes:
        method = "GET" if action in ("base", "files") else "POST"
        limit = 65536 if action == "files" else MAX_BASE_BYTES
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
def contact(request: Request, agent: Agent) -> Generator[Callable[[], None]]:
    stop = Event()
    refused = Event()

    def check() -> None:
        if refused.is_set():
            raise PermissionError("worker contact refused")

    def heartbeat() -> None:
        due = monotonic() + INTERVAL
        while not stop.wait(max(0, due - monotonic())):
            # Contact must not outlive the agent, even during a model call.
            if agent.exited():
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
                    reports.edit(request, name, originals[name], answer)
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


def main() -> None:
    try:
        job = Job.model_validate_json(sys.stdin.buffer.read())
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
