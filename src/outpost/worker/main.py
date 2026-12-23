"""One local assignment. The launcher supplies the job and owns cleanup.

This process holds the session token. The agent and all repository code run
inside the devcontainer and reach it only through exec streams.
"""

import json
import shlex
import sys
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from functools import partial
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from outpost.adapters.compute.devcontainer import Snapshot, Worker, launch
from outpost.listeners import pinned_request
from outpost.worker.opencode import Agent, repair, server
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
# Test the committed files in a fresh directory, not the agent's working copy.
_TEST = f'cd "$(mktemp -d -p "$PWD")" && tar -xf - && {TEST_COMMAND}'
# The core validates uploads in a container and waits for the model provider.
_SECONDS = {"base": 120, "model": 600, "checkpoint": 120, "result": 120}
type Launch = Callable[[Snapshot], AbstractContextManager[Worker]]


def read_file(name: str) -> str:
    """Read one file past the size limit by one byte. Refuse a symbolic link."""
    quoted = shlex.quote(name)
    return f"[ -f {quoted} ] && [ ! -L {quoted} ] && head -c {MAX_ANSWER + 1} {quoted}"


class Job(BaseModel):
    """Private launch input. It arrives on standard input, never in arguments."""

    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    address: str
    port: int
    pin: str
    number: int
    session_id: str
    token: SecretStr
    base: str
    prompt: str = Field(repr=False)
    live_model: str | None = Field(default=None, min_length=1)

    def encode(self) -> bytes:
        """Reveal the token for the launcher's private pipe only."""
        secret = {"token": self.token.get_secret_value()}
        return json.dumps(self.model_dump(exclude_none=True) | secret).encode()

    def request(self, action: str, body: bytes) -> bytes:
        try:
            status, reply = pinned_request(
                self.address,
                self.port,
                self.pin,
                "GET" if action == "base" else "POST",
                f"/tasks/{self.number}/{self.session_id}/{action}",
                self.token.get_secret_value(),
                body,
                timeout=_SECONDS.get(action, 30),
            )
        except HTTPException:
            raise OSError("invalid core reply") from None
        if status != 200:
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


def run(
    request: Request,
    base: str,
    prompt: str,
    *,
    launch: Launch,
    live_model: str | None = None,
    started: Callable[[Agent], None] = lambda _: None,
    activity: Callable[[], None],
) -> None:
    """Request must bound each call and support concurrent ones.

    It raises PermissionError on denial and another OSError on lost transport.
    """

    def model(body: bytes) -> bytes:
        if live_model is not None:
            body = live_chat(body, live_model)
        activity()
        stream: object = json.loads(request("model", body))["text"]
        if not isinstance(stream, str):
            raise OSError("invalid model response")
        return stream.encode()

    with TemporaryDirectory() as directory:
        repo = Path(directory) / "objects.git"
        live = live_model is not None
        snapshot = checkout(repo, request("base", b""), base, live=live)
        sources = editable(snapshot)
        if live:
            files = {path: data for path, data, _ in snapshot.files}
            prompt = instructions(prompt, files)
        with launch(snapshot) as worker:
            if worker.run(("sh", "-c", FAILS)) != b"RED":
                raise OSError("expected failing test")
            with server(worker, sources) as agent:
                request("ready", b"")
                with contact(request, agent) as check:
                    started(agent)
                    name = repair(agent, prompt, model, sources)
                    check()
                    answer = worker.run(("sh", "-c", read_file(name)))
                    bundle = proposal(repo, base, answer, name)
                    tested = Snapshot(
                        tuple(
                            (path, answer if path == name else data, executable)
                            for path, data, executable in snapshot.files
                        )
                    )
                    if worker.run(("sh", "-c", _TEST), data=tested.tar()) != b"PASS":
                        raise OSError("test failed")
                    check()
                    request("checkpoint", bundle)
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
            launch=partial(launch, opencode=True, session_id=job.session_id),
            activity=lambda: None,
        )
    except Exception as error:
        # A message or traceback could quote the prompt or repository content.
        sys.exit(f"Worker stopped: {type(error).__name__}")


if __name__ == "__main__":
    main()
