import json
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager
from io import BufferedReader
from typing import Any, cast

import pytest
from test_opencode_contract import load_trace

from outpost.adapters.compute.devcontainer import Worker
from outpost.adapters.git import MAX_FILE_BYTES
from outpost.kernel.stops import Stop, Stopped
from outpost.worker import opencode
from outpost.worker.opencode import Agent, require_success, server
from outpost.worker.tools import instructions

SERVE = "server listening on http://127.0.0.1:4096"
DIGEST = "eba88cd0ad9a9ef3064538972f8fe581f3ddfb979233c37a698df57bd06a15c9"
LISTENING = b"header\n 0: 0100007F:1001 00000000:0000 0A\n"


def http(body: str, status: str = "200 OK") -> str:
    return f"HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\n\r\n{body}"


def post(
    headers: str = "", path: str = "/v1/chat/completions", body: str = "chat"
) -> str:
    head = f"POST {path} HTTP/1.1\r\nContent-Length: {len(body)}\r\n"
    return f"{head}{headers}\r\n{body}"


class Container:
    """Replace each exec with a local process that emits a fixed output."""

    def __init__(self, serve: str, api: str = "", model: str | None = "") -> None:
        self.outputs = {"sh": serve, "nc": api, "nc -l": model or ""}
        self.dead = model is None
        self.digest = DIGEST
        self.commands: list[tuple[str, ...]] = []
        self.open = 0

    def run(self, command: tuple[str, ...]) -> bytes:
        self.commands.append(command)
        if command[0] == "sha256sum":
            return f"{self.digest}  {command[1]}\n".encode()
        return LISTENING

    @contextmanager
    def stream(self, command: tuple[str, ...]) -> Generator[subprocess.Popen[bytes]]:
        self.commands.append(command)
        key = "nc -l" if "-l" in command else command[0]
        script = "import sys; print(end=sys.argv[1], flush=True); sys.stdin.read()"
        if self.dead and key == "nc -l":
            script = "pass"
        with subprocess.Popen(
            [sys.executable, "-c", script, self.outputs[key]],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            bufsize=0,
        ) as process:
            self.open += key == "nc -l"
            try:
                yield process
            finally:
                self.open -= key == "nc -l"
                process.kill()

    def worker(self) -> Worker:
        return cast(Worker, cast(Any, self))


# WORKER-1
def test_server() -> None:
    container = Container(f"42\n{SERVE}\n", http('{"version":"2.4.6"}'))
    with server(container.worker()) as agent:
        assert agent.pid == "42"
        assert not any(
            agent.password in arg for command in container.commands for arg in command
        )
    assert container.commands[-1] == ("kill", "-9", "42")
    assert agent.process.poll() is not None


# WORKER-1
@pytest.mark.parametrize(
    ("serve", "version", "error"),
    [
        ("\n", "2.4.6", "process ID"),
        ("42\nserver listening on http://0.0.0.0:4096\n", "2.4.6", "loopback"),
        (f"42\n{SERVE}\n", "2.4.7", "version"),
    ],
)
def test_pin_required(serve: str, version: str, error: str) -> None:
    container = Container(serve, http(f'{{"version":"{version}"}}'))
    with pytest.raises(OSError, match=error), server(container.worker()):
        pytest.fail("unapproved server accepted")


# WORKER-1
def test_checksum() -> None:
    container = Container(f"42\n{SERVE}\n", http('{"version":"2.4.6"}'))
    container.digest = "0" * 64
    with pytest.raises(OSError, match="SHA-256"), server(container.worker()):
        pytest.fail("unapproved executable accepted")
    # Verify the file that would run, before starting it.
    assert container.commands == [("sha256sum", "/opt/opencode/usr/local/bin/opencode")]


@contextmanager
def running(container: Container) -> Generator[Agent]:
    with container.stream(("sh",)) as process:
        yield Agent(container.worker(), "42", process, "secret")


# WORKER-5
@pytest.mark.parametrize(
    ("reply", "error"),
    [
        ("junk\r\n\r\n", "Invalid"),
        (http("{"), "Invalid"),
        (http("{}", "500 Error"), "returned 500"),
        (http("{}" + " " * 63), "Oversized"),
    ],
)
def test_bad_reply(reply: str, error: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opencode, "MAX_REPLY", 64)
    with running(Container("", reply)) as agent, pytest.raises(OSError, match=error):
        agent.api("info")


# WORKER-5
def test_model_request(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[bytes] = []
    polls: list[int] = []

    def api(agent: Agent, path: str, data: object = None) -> object:
        if not path.endswith("/message"):
            return agent_api(agent, path, data)
        polls.append(container.open)
        rows = [{"type": "idle", "outcome": "failed"}] if len(polls) > 2 else []
        return {"data": rows}

    agent_api = Agent.api
    monkeypatch.setattr(Agent, "api", api)

    def reply(body: bytes) -> bytes:
        seen.append(body)
        return b"stream"

    container = Container("", http('{"data":{"id":"ses_1"}}'), post())
    with running(container) as agent:
        assert agent.exchange("repair", 2, reply) == "session/ses_1"
    assert seen == [b"chat", b"chat"]
    # Closing the last reply before the agent is idle can lose it in transit.
    assert polls == [2, 2, 2]
    # The first listener opens before the prompt, the second before the reply.
    execs = [c for c in container.commands if c[0] == "nc"]
    assert ["-l" in command for command in execs] == [True, False, False, True]


# WORKER-5
def test_the_response_starts_before_the_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    """OpenCode repeats a request that gets no response head for five minutes."""
    sent: list[bytes] = []

    def send(process: object, data: bytes) -> None:
        sent.append(data)

    def api(agent: Agent, path: str, data: object = None) -> object:
        done = path.endswith("/message")
        return {"data": [{"type": "idle"}] if done else {"id": "ses_1"}}

    monkeypatch.setattr(opencode, "_send", send)
    monkeypatch.setattr(Agent, "api", api)

    def reply(body: bytes) -> bytes:
        assert sent == [opencode.REPLY_HEAD]
        return b"stream"

    with running(Container("", model=post())) as agent:
        agent.exchange("repair", 1, reply)
    assert sent == [opencode.REPLY_HEAD, b"stream"]


# WORKER-5
@pytest.mark.parametrize(
    "request_text",
    [
        post("Authorization: Bearer x\r\n"),
        post(path="/v1/models"),
        post(body="x" * 65537),
        post(body=""),
        post().replace("Content-Length: 4", "Content-Length: x"),
        "junk",
    ],
)
def test_bad_model_request(request_text: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opencode, "TIMEOUT", 1)
    container = Container("", http('{"data":{"id":"ses_1"}}'), request_text)

    def reply(body: bytes) -> bytes:
        pytest.fail("invalid request forwarded")

    with running(container) as agent, pytest.raises(OSError):
        agent.exchange("repair", 1, reply)


# REAL-4
@pytest.mark.parametrize(
    "request_text",
    [post("Authorization: Bearer x\r\n"), post(path="/v1/responses"), post(body="")],
)
def test_unknown_http_request_has_a_reason(request_text: str) -> None:
    container = Container("", http('{"data":{"id":"ses_1"}}'), request_text)
    with running(container) as agent, pytest.raises(Stopped, match=Stop.REQUEST.value):
        agent.exchange("repair", 1, lambda _: b"")


# REAL-1
def test_a_large_edit_fits_one_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    """OpenCode's newest message can hold a whole changed file."""
    monkeypatch.setattr(opencode, "MAX_REPLY", 5)
    with running(Container("", http('{"data":[]}'))) as agent:
        with pytest.raises(OSError, match="Oversized"):
            agent.api("session")
        assert agent.api("session", most=100) == {"data": []}


# REAL-1
def test_largest_edit_fits(monkeypatch: pytest.MonkeyPatch) -> None:
    """OpenCode 2.4.6 stores one tool call with its input and a patch of the file."""
    old = "\x01" * MAX_FILE_BYTES  # One line, and each character needs six.
    patch = f"--- a\n+++ a\n@@ -1,1 +1,1 @@\n-{old}\n+{old}\n"
    texts = {"oldString": "\x01" * (32 << 10), "newString": "\x01" * (32 << 10)}
    state = {"input": texts, "metadata": {"files": [{"patch": patch}]}}
    rows = [{"type": "assistant", "content": [{"name": "edit", "state": state}]}]
    message = json.dumps({"data": rows}).encode()
    limits: list[int] = []

    def api(path: str, data: object = None, *, most: int = 0) -> dict[str, Any]:
        limits.append(most)
        return {"data": [{"type": "idle", "outcome": "succeeded"}]}

    with running(Container("")) as agent, agent.worker.stream(("nc", "-l")) as client:
        monkeypatch.setattr(agent, "api", api)
        assert agent._next(client, "session/s") is False  # pyright: ignore[reportPrivateUsage]
    (most,) = limits
    assert 3 << 20 < len(message) < most <= 4 << 20


# REAL-1
def test_a_larger_message_does_not_end_the_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An edit of a larger file is the newest message until the next request."""
    monkeypatch.setattr(opencode, "_MAX_MESSAGE", 64)
    sizes: list[str] = []
    real_api = Agent.api

    def api(agent: Agent, *args: Any, **options: Any) -> object:
        try:
            return real_api(agent, *args, **options)
        except OSError as error:
            sizes.append(str(error))
            raise

    monkeypatch.setattr(Agent, "api", api)
    wait = (
        "import sys, time\ntime.sleep(1)\nprint('POST', flush=True)\nsys.stdin.read()"
    )
    with (
        running(Container("", http('{"data":[' + "[" * 60))) as agent,
        subprocess.Popen(
            [sys.executable, "-c", wait],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            bufsize=0,
        ) as request,
    ):
        try:
            assert agent._next(request, "session/s") is True  # pyright: ignore[reportPrivateUsage]
        finally:
            request.kill()
    # It was not parsed, which would report an invalid reply.
    assert sizes and set(sizes) == {"Oversized OpenCode reply"}
    # The message that ends the session is short, so the end is always seen.
    idle = http('{"data":[{"type":"idle","outcome":"succeeded"}]}')
    with (
        running(Container("", idle)) as agent,
        agent.worker.stream(("nc", "-l")) as client,
    ):
        assert agent._next(client, "session/s") is False  # pyright: ignore[reportPrivateUsage]


# REAL-4
def test_dead_container_is_not_an_unknown_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The listener ends with the container and sends nothing."""
    container = Container("", http('{"data":[]}'), None)

    def prompt(*_: object) -> str:
        return "session/ses_1"

    monkeypatch.setattr(opencode, "prompt", prompt)
    with running(container) as agent, pytest.raises(OSError) as caught:
        agent.converse("repair", lambda _: b"", 40)
    assert not isinstance(caught.value, Stopped)


# WORKER-5
def test_trickle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opencode, "TIMEOUT", 0.3)
    script = "import time\nwhile True: print(end='x', flush=True); time.sleep(0.02)"
    with (
        subprocess.Popen(
            [sys.executable, "-c", script], stdout=subprocess.PIPE, bufsize=0
        ) as process,
        BufferedReader(opencode.Pipe(process, process)) as pipe,
    ):
        try:
            with pytest.raises(TimeoutError):
                pipe.read(10_000)
        finally:
            process.kill()


# WORKER-5
def test_agent_death() -> None:
    container = Container("", http('{"data":{"id":"ses_1"}}'))
    with running(container) as agent:
        agent.process.kill()
        agent.process.wait()
        assert agent.exited()
        with pytest.raises(OSError, match="OpenCode stopped$"):
            agent.exchange("repair", 1, lambda _: b"")


# WORKER-1
@pytest.mark.parametrize("exit_code", [0, 1, False])
def test_requires_tool_success(exit_code: object) -> None:
    rows: list[dict[str, object]] = [
        {"type": "idle", "outcome": "succeeded"},
        {"type": "assistant", "finish": "stop"},
        {
            "type": "assistant",
            "content": [
                {
                    "name": "shell",
                    "state": {
                        "status": "completed",
                        "input": {"command": "sh test.sh"},
                        "metadata": {"exit": exit_code, "truncated": False},
                        "content": [{"type": "text", "text": "PASS"}],
                    },
                }
            ],
        },
        {
            "type": "assistant",
            "content": [
                {
                    "name": "edit",
                    "state": {
                        "status": "completed",
                        "input": {"path": "answer.txt"},
                    },
                }
            ],
        },
        {"type": "user"},
    ]
    if type(exit_code) is not int or exit_code != 0:
        with pytest.raises(OSError):
            require_success(rows)
    else:
        require_success(rows)
    with pytest.raises(OSError):
        require_success([rows[0], rows[1], rows[-1]])


# FILE-7
def test_file_instructions() -> None:
    text = instructions("Fix it.", {})
    assert text.count("/inbox") == 1 and "/outbox/NAME.ready" in text


# WORKER-1
def test_system_prompt_matches_recording() -> None:
    # The recorder compares whole requests, but needs Docker and stays outside CI.
    agents = cast(dict[str, dict[str, str]], opencode.config()["agents"])
    for call in load_trace()["calls"]:
        system = call["request"]["messages"][0]["content"]
        assert system.startswith(agents["build"]["system"] + "\n# Your Model\n")
