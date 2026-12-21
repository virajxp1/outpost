"""Drive the pinned macOS server against the isolated L04 fixture only."""

import base64
import hashlib
import json
import os
import re
import secrets
import select
import shutil
import subprocess
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any


def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return fields


VERSION = "2.4.6"
SHA256 = "d70e06a81dd8649f8b7fec89a3064d1f4690b05f356b10df7f0beec3ce6a250f"

HOST = "127.0.0.1"
TIMEOUT = 15


def binary() -> Path:
    bundled = (
        Path.home()
        / "Library/Application Support/com.conductor.app/agent-binaries"
        / "opencode"
        / VERSION
        / "opencode"
    )
    path = Path(os.environ.get("OPENCODE_BIN") or shutil.which("opencode") or bundled)
    if not path.is_file():
        raise OSError(f"Set OPENCODE_BIN to OpenCode {VERSION} for macOS arm64")
    with path.open("rb") as file:
        if hashlib.file_digest(file, "sha256").hexdigest() != SHA256:
            raise OSError("Wrong OpenCode binary. Check OPENCODE_BIN and SHA-256")
    return path.resolve()


def config(port: int, prefix: str) -> dict[str, object]:
    return {
        "update": "disable",
        "snapshots": False,
        "formatter": False,
        "lsp": False,
        "agents": {"build": {"system": "Perform the requested edit and test."}},
        "permissions": [
            {"action": "*", "resource": "*", "effect": "deny"},
            {"action": "edit", "resource": "answer.txt", "effect": "allow"},
            {"action": "shell", "resource": "sh test.sh", "effect": "allow"},
        ],
        "providers": {
            "fixture": {
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {"baseURL": f"http://{HOST}:{port}{prefix}/v1"},
                "models": {
                    "synthetic": {
                        "capabilities": {"tools": True},
                        "limit": {"context": 65536, "output": 1024},
                    }
                },
            }
        },
    }


type API = Callable[..., dict[str, Any]]


@contextmanager
def process(
    root: Path, provider_port: int, prefix: str
) -> Generator[tuple[API, subprocess.Popen[bytes]]]:
    # Only the fixture port can receive outbound connections from this tree.
    profile = f"""
        (version 1) (allow default) (deny network*)
        (allow network-bind network-inbound (local ip "localhost:*"))
        (allow network-outbound (remote ip "localhost:{provider_port}"))
    """
    password = secrets.token_urlsafe()
    env = {
        "HOME": str(root),
        "TMPDIR": str(root),
        "PATH": "/usr/bin:/bin",
        "SHELL": "/bin/bash",
        "OPENCODE_SERVER_PASSWORD": password,
        "OPENCODE_DISABLE_MODELS_FETCH": "1",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "OPENCODE_DISABLE_CLAUDE_CODE": "1",
        "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
        "OPENCODE_CONFIG_CONTENT": json.dumps(config(provider_port, prefix)),
    }
    cmd = [
        "/usr/bin/sandbox-exec",
        "-p",
        profile,
        binary(),
        "serve",
        "--hostname",
        HOST,
        "--port",
        "0",
    ]
    with subprocess.Popen(cmd, env=env, cwd=root, stdout=subprocess.PIPE) as proc:
        try:
            assert proc.stdout is not None
            if not select.select([proc.stdout], [], [], TIMEOUT)[0]:
                raise TimeoutError("OpenCode startup")
            line = proc.stdout.readline(512).decode().strip()
            match = re.fullmatch(r"server listening on http://127\.0\.0\.1:(\d+)", line)
            if not match:
                raise OSError("OpenCode did not announce a loopback port")
            auth = base64.b64encode(f"opencode:{password}".encode()).decode()

            def api(path: str, data: object = None) -> dict[str, Any]:
                http = HTTPConnection(HOST, int(match[1]), timeout=TIMEOUT)
                try:
                    headers = {
                        "Authorization": f"Basic {auth}",
                        "Content-Type": "application/json",
                    }
                    body = json.dumps(data) if data is not None else None
                    http.request(
                        "POST" if body else "GET", "/api/" + path, body, headers
                    )
                    response = http.getresponse()
                    if response.status != 200:
                        raise OSError(f"{path} returned {response.status}")
                    data_bytes = response.read(1048577)
                    if len(data_bytes) > 1048576:
                        raise OSError("Oversized OpenCode reply")
                    return json.loads(data_bytes, object_pairs_hook=unique_fields)
                finally:
                    http.close()

            if api("info")["version"] != VERSION:
                raise OSError("Unexpected server version")
            yield api, proc
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=TIMEOUT)
            except subprocess.TimeoutExpired:
                proc.kill()


def prompt(api: API, text: str) -> str:
    session = api(
        "session",
        {"title": "Example", "model": {"id": "synthetic", "providerID": "fixture"}},
    )["data"]
    path = "session/" + session["id"]
    api(path + "/prompt", {"text": text})
    return path


def messages(api: API, path: str, outcome: str) -> list[dict[str, Any]]:
    deadline = time.monotonic() + TIMEOUT
    while time.monotonic() < deadline:
        rows = api(path + "/message")["data"]
        if rows and rows[0]["type"] == "idle":
            if rows[0]["outcome"] != outcome:
                raise OSError("Unexpected session outcome")
            return rows
        time.sleep(0.05)
    raise TimeoutError("Session did not return to idle")


def require_success(rows: list[dict[str, Any]]) -> None:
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
                            "input": {"command": "sh test.sh"},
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
                            "input": {"path": "answer.txt"},
                        },
                    }
                ],
            },
            {"type": "user"},
        ] if type(code) is int and code == 0:
            return
        case _:
            raise OSError("Expected a completed edit and successful test")


@dataclass
class Agent:
    api: API
    proc: subprocess.Popen[bytes]
    provider: HTTPServer
    handler: type[BaseHTTPRequestHandler]

    def kill(self) -> None:
        self.proc.kill()

    def run(self, prompt_text: str) -> None:
        path = prompt(self.api, prompt_text)
        # Only three turns are supported by the recorded protocol.
        for _ in range(3):
            deadline = time.monotonic() + TIMEOUT
            while not select.select([self.provider], [], [], 0.05)[0]:
                if self.proc.poll() is not None or time.monotonic() > deadline:
                    raise OSError("OpenCode stopped responding")
            connection, address = self.provider.get_request()
            with connection:
                connection.settimeout(TIMEOUT)
                self.handler(connection, address, self.provider)
        require_success(messages(self.api, path, "succeeded"))


@contextmanager
def server(
    root: Path, model: Callable[[bytes], bytes], activity: Callable[[], None]
) -> Generator[Agent]:
    prefix = "/" + secrets.token_urlsafe()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            # Request paths carry the private provider URL.
            pass

        def do_POST(self) -> None:
            if (
                self.path != f"{prefix}/v1/chat/completions"
                or "Authorization" in self.headers
            ):
                raise OSError("Unexpected provider request")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 65536:
                raise OSError("Invalid request length")
            body = self.rfile.read(length)
            if len(body) != length:
                raise OSError("Interrupted request")
            activity()
            response = model(body)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(response)

    with (
        HTTPServer((HOST, 0), Handler) as provider,
        process(root, provider.server_port, prefix) as (api, proc),
    ):
        yield Agent(api, proc, provider, Handler)
