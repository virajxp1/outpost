"""One fixture assignment. The launcher supplies transport and owns cleanup.

This process holds the session token. The agent and all repository code run
inside the devcontainer and reach it only through exec streams.
"""

import json
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic

from outpost.adapters.compute.devcontainer import Snapshot, Worker
from outpost.worker.opencode import Agent, repair, server
from outpost.worker.repository import MAX_ANSWER, checkout, proposal

INTERVAL = 5.0
type Request = Callable[[str, bytes], bytes]
READ_ANSWER = (
    f"[ -f answer.txt ] && [ ! -L answer.txt ] && head -c {MAX_ANSWER + 1} answer.txt"
)
# Test the committed files in a fresh directory, not the agent's working copy.
_TEST = 'cd "$(mktemp -d -p "$PWD")" && tar -xf - && sh test.sh'
type Launch = Callable[[Snapshot], AbstractContextManager[Worker]]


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
    started: Callable[[Agent], None] = lambda _: None,
    activity: Callable[[], None],
) -> None:
    """Request must bound each call and support concurrent ones.

    It raises PermissionError on denial and another OSError on lost transport.
    """

    def model(body: bytes) -> bytes:
        activity()
        stream: object = json.loads(request("model", body))["text"]
        if not isinstance(stream, str):
            raise OSError("invalid model response")
        return stream.encode()

    with TemporaryDirectory() as directory:
        repo = Path(directory) / "objects.git"
        snapshot = checkout(repo, request("base", b""), base)
        with launch(snapshot) as worker:
            red = ("sh", "-c", 'sh test.sh; [ "$?" = 1 ] && printf RED')
            if worker.run(red) != b"RED":
                raise OSError("expected failing fixture")
            with server(worker) as agent:
                request("ready", b"")
                with contact(request, agent) as check:
                    started(agent)
                    repair(agent, prompt, model)
                    check()
                    answer = worker.run(("sh", "-c", READ_ANSWER))
                    bundle = proposal(repo, base, answer)
                    files = {name: data for name, data, _ in snapshot.files}
                    tested = Snapshot.of(files | {"answer.txt": answer})
                    if worker.run(("sh", "-c", _TEST), data=tested.tar()) != b"PASS":
                        raise OSError("fixture test failed")
                    check()
                    request("checkpoint", bundle)
                    check()
                    request("result", bundle)
