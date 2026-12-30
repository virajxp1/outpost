"""Drive the pinned server inside the session's devcontainer.

The container has no network. Every HTTP exchange crosses a core-initiated
exec stream: requests to the server through a client, and model requests
from the agent through a listener on the container's loopback interface.
"""

import base64
import json
import os
import re
import secrets
import select
import subprocess
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from http.client import HTTPException, HTTPResponse, parse_headers
from io import BufferedReader, RawIOBase
from itertools import count
from typing import Any, cast

from outpost.adapters.compute.devcontainer import Worker
from outpost.adapters.compute.docker import OPENCODE_ROOT, DockerError
from outpost.kernel.chat import unique_fields
from outpost.kernel.stops import Stop, Stopped
from outpost.kernel.validation import POSITIVE_INT_PATTERN
from outpost.worker import repository

VERSION = "2.4.6"
# The arm64 executable, identical in the image and the GitHub release archive.
EXECUTABLE = f"{OPENCODE_ROOT}/usr/local/bin/opencode"
SHA256 = "eba88cd0ad9a9ef3064538972f8fe581f3ddfb979233c37a698df57bd06a15c9"
WORKSPACE = "/workspace"
HOST = "127.0.0.1"
API_PORT = 4096
MODEL_PORT = 4097
TIMEOUT = 15
# How long a real repository's command may keep the worker waiting.
COMMAND_SECONDS = 300
MAX_REPLY = 1 << 20
# The newest message holds one model turn. Its largest part is the patch of an edit,
# with the old and the new lines. For a file of 256 KiB, the most a change may have,
# that is 3 MiB if every character needs an escape. Parsing can take 25 times as much
# memory as the reply. A larger message counts as no answer. That ends no session: it
# is the newest only until the agent's next request, and the last message is short.
_MAX_MESSAGE = 4 << 20
# OpenCode's own request also holds its longer tool definitions.
MAX_BODY = 256 << 10
REPLY_HEAD = b"HTTP/1.0 200 OK\r\nContent-Type: text/event-stream\r\n\r\n"
LISTEN = "0A"
ESTABLISHED = "01"

_SETTINGS = """
IFS= read -r OPENCODE_SERVER_PASSWORD
IFS= read -r OPENCODE_CONFIG_CONTENT
export OPENCODE_SERVER_PASSWORD OPENCODE_CONFIG_CONTENT
export SHELL=/bin/sh
export OPENCODE_DISABLE_MODELS_FETCH=1 OPENCODE_DISABLE_AUTOUPDATE=1
export OPENCODE_DISABLE_CLAUDE_CODE=1 OPENCODE_DISABLE_PROJECT_CONFIG=1
"""
# Plain Alpine lacks the C++ library. The agent's commands inherit this setting, so
# an image with its own library must not get it.
_LIBRARIES = f"export LD_LIBRARY_PATH={OPENCODE_ROOT}/usr/lib\n"
_SERVE = f"""
echo $$
exec {EXECUTABLE} serve --hostname {HOST} --port {API_PORT} </dev/null
"""


def config(sources: Sequence[str] = (repository.FIXTURE_SOURCE,)) -> dict[str, object]:
    return {
        "update": "disable",
        "snapshots": False,
        "formatter": False,
        "lsp": False,
        "agents": {"build": {"system": "Perform the requested edit and test."}},
        "permissions": [
            {"action": "*", "resource": "*", "effect": "deny"},
            *(
                {"action": "edit", "resource": source, "effect": "allow"}
                for source in sources
            ),
            {"action": "shell", "resource": repository.TEST_COMMAND, "effect": "allow"},
        ],
        "providers": providers(65536, 1024),
    }


def providers(context: int, output: int) -> dict[str, object]:
    return {
        "fixture": {
            "package": "@opencode/ai/providers/openai-compatible",
            "settings": {"baseURL": f"http://{HOST}:{MODEL_PORT}/v1"},
            "models": {
                repository.MODEL: {
                    "capabilities": {"tools": True},
                    "limit": {"context": context, "output": output},
                }
            },
        }
    }


type API = Callable[..., dict[str, Any]]


def prompt(api: API, text: str) -> str:
    session = api(
        "session",
        {
            "title": "Example",
            "model": {"id": repository.MODEL, "providerID": "fixture"},
        },
    )["data"]
    path = "session/" + session["id"]
    api(path + "/prompt", {"text": text})
    return path


def _idle(api: API, path: str) -> list[dict[str, Any]]:
    deadline = time.monotonic() + TIMEOUT
    while time.monotonic() < deadline:
        rows = api(path + "/message")["data"]
        if rows and rows[0]["type"] == "idle":
            return rows
        time.sleep(0.05)
    raise TimeoutError("Session did not return to idle")


def messages(api: API, path: str, outcome: str) -> list[dict[str, Any]]:
    rows = _idle(api, path)
    if rows[0]["outcome"] != outcome:
        raise OSError("Unexpected session outcome")
    return rows


def _relative(path: object) -> str:
    """Models may address a listed file from the workspace root."""
    text = path if isinstance(path, str) else ""
    return text.removeprefix(f"{WORKSPACE}/").removeprefix("./")


def require_success(
    rows: list[dict[str, Any]], sources: Sequence[str] = (repository.FIXTURE_SOURCE,)
) -> str:
    """Return the one edited file."""
    match rows:
        case [
            {"type": "idle", "outcome": "succeeded"},
            {"type": "assistant", "finish": "stop"},
            {
                "type": "assistant",
                "content": [
                    {
                        "name": "shell",
                        "state": {
                            "status": "completed",
                            "input": {"command": repository.TEST_COMMAND},
                            "metadata": {"exit": code, "truncated": False},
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
                            "input": {"path": edited},
                        },
                    }
                ],
            },
            {"type": "user"},
        ] if _relative(edited) in sources and type(code) is int and code == 0:
            return _relative(edited)
        case _:
            raise OSError("Expected a completed edit and successful test")


class Pipe(RawIOBase):
    """Bound reads from a stream and stop once the agent exits."""

    def __init__(
        self, process: subprocess.Popen[bytes], server: subprocess.Popen[bytes]
    ) -> None:
        assert process.stdout is not None
        self._fd = process.stdout.fileno()
        self._server = server
        self._deadline = time.monotonic() + TIMEOUT

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any, /) -> int:
        ready = False
        while not ready:
            # Check on every pass so a slow trickle cannot extend the deadline.
            if time.monotonic() > self._deadline:
                raise TimeoutError("OpenCode timed out")
            ready = bool(select.select([self._fd], [], [], 0.05)[0])
            if not ready and self._server.poll() is not None:
                raise OSError("OpenCode stopped")
        data = os.read(self._fd, len(buffer))
        buffer[: len(data)] = data
        return len(data)


@dataclass
class _Channel:
    """The one socket method that HTTPResponse needs."""

    pipe: Any

    def makefile(self, mode: str) -> Any:
        return self.pipe


def _send(process: subprocess.Popen[bytes], data: bytes) -> None:
    assert process.stdin is not None
    process.stdin.write(data)


@dataclass
class Agent:
    worker: Worker
    pid: str
    process: subprocess.Popen[bytes]
    password: str

    def exited(self) -> bool:
        return self.process.poll() is not None

    def kill(self) -> None:
        self.process.kill()
        # The process or the whole container may already be gone.
        with suppress(DockerError):
            self.worker.run(("kill", "-9", self.pid))

    def api(
        self, path: str, data: object = None, *, most: int | None = None
    ) -> dict[str, Any]:
        most = most or MAX_REPLY
        body = b"" if data is None else json.dumps(data).encode()
        auth = base64.b64encode(f"opencode:{self.password}".encode()).decode()
        head = (
            f"{'GET' if data is None else 'POST'} /api/{path} HTTP/1.1\r\n"
            f"Host: {HOST}\r\nConnection: close\r\nAuthorization: Basic {auth}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
        )
        # Keep stdin open. The server drops a half-closed connection.
        with self.worker.stream(("nc", HOST, str(API_PORT))) as client:
            _send(client, head.encode() + body)
            pipe = BufferedReader(Pipe(client, self.process))
            response = HTTPResponse(cast(Any, _Channel(pipe)))
            try:
                response.begin()
                reply = response.read(most + 1)
            except HTTPException:
                raise OSError("Invalid OpenCode reply") from None
        if response.status != 200:
            raise OSError(f"{path} returned {response.status}")
        if len(reply) > most:
            raise OSError("Oversized OpenCode reply")
        try:
            return json.loads(reply, object_pairs_hook=unique_fields)
        except ValueError:
            raise OSError("Invalid OpenCode reply") from None

    def wait_model_socket(self, state: str, *, present: bool = True) -> None:
        """Wait until the container's model port has, or has left, a TCP state."""
        local = f"0100007F:{MODEL_PORT:04X}"
        deadline = time.monotonic() + TIMEOUT
        while time.monotonic() < deadline:
            table = self.worker.run(("cat", "/proc/net/tcp")).decode()
            rows = [line.split() for line in table.splitlines()[1:]]
            if present == any(row[1] == local and row[3] == state for row in rows):
                return
            time.sleep(0.02)
        raise TimeoutError("Model socket did not reach the expected state")

    @contextmanager
    def _listen(self) -> Generator[subprocess.Popen[bytes]]:
        command = ("nc", "-l", "-s", HOST, "-p", str(MODEL_PORT))
        with self.worker.stream(command) as listener:
            self.wait_model_socket(LISTEN)
            yield listener

    def _receive(
        self, connection: subprocess.Popen[bytes], limit: int = repository.MAX_REQUEST
    ) -> bytes:
        pipe = BufferedReader(Pipe(connection, self.process))
        line = pipe.readline(limit)
        if not line:  # The container ended, or the listener did.
            raise OSError("Interrupted model request")
        try:
            headers = parse_headers(pipe)
            length = int(headers["Content-Length"] or 0)
        except (HTTPException, ValueError):
            raise Stopped(Stop.REQUEST) from None
        if (
            line != b"POST /v1/chat/completions HTTP/1.1\r\n"
            or "Authorization" in headers
            or length <= 0
        ):
            raise Stopped(Stop.REQUEST)
        if length > limit:
            raise Stopped(Stop.SIZE)
        body = pipe.read(length)
        if len(body) != length:
            raise OSError("Interrupted model request")
        return body

    def exchange(
        self,
        text: str,
        turns: int,
        reply: Callable[[bytes], bytes],
        *,
        hold: Callable[[str], None] = lambda _: None,
    ) -> str:
        """Prompt a new session and answer exactly this many model requests.

        Call hold with the session path before ending each reply.
        """
        with ExitStack() as stack:
            waiting = [stack.enter_context(self._listen())]
            path = prompt(self.api, text)
            for turn in range(turns):
                connection = waiting.pop()
                body = self._receive(connection)
                if turn + 1 < turns:
                    # Listen again before the agent can send its next request.
                    waiting.append(stack.enter_context(self._listen()))
                _send(connection, REPLY_HEAD)  # See converse.
                _send(connection, reply(body))
                hold(path)
                assert connection.stdin is not None
                connection.stdin.close()
            # Leaving kills the exec clients, even with a reply still in transit.
            _idle(self.api, path)
        return path

    def _next(self, connection: subprocess.Popen[bytes], path: str) -> bool:
        """Wait for the agent's next request. Return False once it has finished."""
        assert connection.stdout is not None
        deadline = time.monotonic() + COMMAND_SECONDS
        pause = 0.05
        while not select.select([connection.stdout], [], [], pause)[0]:
            if self.exited():
                raise OSError("OpenCode stopped")
            late = time.monotonic() > deadline
            try:
                # Only the newest message, since a long history exceeds one reply.
                rows = self.api(path + "/message?limit=1", most=_MAX_MESSAGE)["data"]
            except OSError:
                # The agent's own command can use every process and block a poll.
                rows = []
            if rows and rows[0]["type"] == "idle":
                if rows[0]["outcome"] != "succeeded":
                    raise Stopped(Stop.AGENT)
                return False
            if late:
                raise Stopped(Stop.COMMAND)
            pause = min(2 * pause, 1)
        return True

    def converse(self, text: str, reply: Callable[[bytes], bytes], calls: int) -> None:
        """Prompt a new session and answer until the agent reports success."""
        with ExitStack() as cleanup:

            def listen() -> tuple[ExitStack, subprocess.Popen[bytes]]:
                client = cleanup.enter_context(ExitStack())
                return client, client.enter_context(self._listen())

            previous = ExitStack()
            client, connection = listen()
            path = prompt(self.api, text)
            for answered in count():
                if not self._next(connection, path):
                    return
                # Closing kills the exec client. By now its reply has arrived.
                previous.close()
                if answered == calls:
                    raise Stopped(Stop.CALLS)
                body = self._receive(connection, MAX_BODY)
                # Start the reply now. OpenCode repeats a request that gets no
                # answer for five minutes, and the core would charge for both.
                _send(connection, REPLY_HEAD)
                data = reply(body)
                previous, asked = client, connection
                # Listen again before the agent can send its next request.
                client, connection = listen()
                _send(asked, data)
                assert asked.stdin is not None
                asked.stdin.close()


@contextmanager
def server(
    worker: Worker,
    sources: Sequence[str] = (repository.FIXTURE_SOURCE,),
    *,
    settings: dict[str, object] | None = None,
    environment: str = 'TMPDIR="$PWD"',
    libraries: bool = True,
) -> Generator[Agent]:
    """Start the pinned executable. The launch must have mounted its image."""
    settings = settings or config(sources)
    own = _LIBRARIES if libraries else ""
    start = f"{_SETTINGS}{own}export {environment}{_SERVE}"
    digest = worker.run(("sha256sum", EXECUTABLE)).decode()
    if digest.split()[:1] != [SHA256]:
        raise OSError(f"Expected the SHA-256 of OpenCode {VERSION} for Linux arm64")
    password = secrets.token_urlsafe()
    with worker.stream(("sh", "-c", start)) as process:
        # Pass both through stdin to keep them out of host process listings.
        _send(process, f"{password}\n{json.dumps(settings)}\n".encode())
        pipe = BufferedReader(Pipe(process, process))
        pid = pipe.readline(16).decode().strip()
        if not re.fullmatch(POSITIVE_INT_PATTERN, pid):
            raise OSError("Expected the OpenCode process ID")
        agent = Agent(worker, pid, process, password)
        try:
            line = pipe.readline(512).decode().strip()
            if line != f"server listening on http://{HOST}:{API_PORT}":
                raise OSError("OpenCode did not announce its loopback port")
            if agent.api("info")["version"] != VERSION:
                raise OSError("Unexpected server version")
            yield agent
        finally:
            agent.kill()


def repair(
    agent: Agent,
    text: str,
    model: Callable[[bytes], bytes],
    sources: Sequence[str] = (repository.FIXTURE_SOURCE,),
) -> str:
    """Require the recorded edit and test. Only its three turns are supported."""
    path = agent.exchange(text, 3, model)
    return require_success(messages(agent.api, path, "succeeded"), sources)


def approved_edit(
    stream: bytes, originals: Mapping[str, bytes]
) -> tuple[str, frozenset[bytes]]:
    """Return the file and exact results that the model's first turn allows.

    A repository test can rewrite the checkout, so compare against this before
    Git sees the file. OpenCode keeps the line endings of the text it matched.
    A file that mixes endings allows one result for each kind.
    """
    try:
        event = json.loads(stream.split(b"\n", 1)[0].removeprefix(b"data: "))
        call = event["choices"][0]["delta"]["tool_calls"][0]["function"]
        edit = json.loads(call["arguments"], object_pairs_hook=unique_fields)
        name = _relative(edit["path"])
        old, new = edit["oldString"].encode(), edit["newString"].encode()
        if call["name"] == "edit" and old:
            results = _results(originals[name], old, new)
            if results:
                return name, results
    except (
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
        ValueError,
        RecursionError,
    ):
        pass
    raise OSError("Expected one exact edit in the first turn")


def _results(original: bytes, old: bytes, new: bytes) -> frozenset[bytes]:
    plain_old, plain_new = (text.replace(b"\r\n", b"\n") for text in (old, new))
    if plain_old == plain_new:  # Only the line endings change.
        pairs = [(old, new)]
    else:
        windows = original.count(b"\r\n")
        endings = [b"\r\n"] if windows else []
        if windows != original.count(b"\n") or not windows:
            endings.append(b"\n")
        pairs = [
            (plain_old.replace(b"\n", end), plain_new.replace(b"\n", end))
            for end in endings
        ]
    return frozenset(
        original.replace(old, new) for old, new in pairs if original.count(old) == 1
    )
