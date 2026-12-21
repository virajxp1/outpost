"""One fixture assignment. The launcher supplies transport and owns cleanup."""

import json
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic

from outpost.adapters.compute.devcontainer import Snapshot, Worker
from outpost.worker.opencode import Agent, server
from outpost.worker.repository import checkout, proposal

INTERVAL = 5.0
type Request = Callable[[str, bytes], bytes]
type Launch = Callable[[Snapshot], AbstractContextManager[Worker]]


@contextmanager
def _contact(request: Request, agent: Agent) -> Generator[Callable[[], None]]:
    stop = Event()
    refused = Event()

    def check() -> None:
        if refused.is_set():
            raise PermissionError("worker contact refused")

    def heartbeat() -> None:
        due = monotonic() + INTERVAL
        while not stop.wait(max(0, due - monotonic())):
            try:
                request("heartbeat", b"")
            except Exception:
                refused.set()
                agent.kill()
                return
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
    """Request must raise on denial and support concurrent, bounded calls."""

    def model(body: bytes) -> bytes:
        stream: object = json.loads(request("model", body))["text"]
        if not isinstance(stream, str):
            raise OSError("invalid model response")
        return stream.encode()

    with TemporaryDirectory() as directory:
        root = Path(directory) / "work"
        snapshot = checkout(root, request("base", b""), base)
        with launch(snapshot) as worker:
            red = ("sh", "-c", 'sh test.sh; [ "$?" = 1 ] && printf RED')
            if worker.run(red) != b"RED":
                raise OSError("expected failing fixture")
            with server(root, model, activity) as agent:
                request("ready", b"")
                with _contact(request, agent) as check:
                    started(agent)
                    agent.run(prompt)
                    check()
                    bundle, answer = proposal(root, base)
                    worker.run(("sh", "-c", "cat >answer.txt"), data=answer)
                    if worker.run(("sh", "test.sh")) != b"PASS":
                        raise OSError("fixture test failed")
                    check()
                    request("checkpoint", bundle)
                    check()
                    request("result", bundle)
