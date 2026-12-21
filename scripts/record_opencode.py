"""Opt-in macOS capture. See docs/architecture/opencode.md for prerequisites."""

import base64
import hashlib
import json
import os
import re
import secrets
import select
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

VERSION = "2.4.6"
SHA256 = "d70e06a81dd8649f8b7fec89a3064d1f4690b05f356b10df7f0beec3ce6a250f"
TRACE = Path(__file__).resolve().parents[1] / "tests/fixtures/opencode/trace.json"
HOST = "127.0.0.1"
TIMEOUT = 15


def binary():
    bundled = (
        Path.home()
        / "Library/Application Support/com.conductor.app/agent-binaries"
        / "opencode"
        / VERSION
        / "opencode"
    )
    path = Path(os.environ.get("OPENCODE_BIN") or shutil.which("opencode") or bundled)
    if not path.is_file():
        raise SystemExit(f"Set OPENCODE_BIN to OpenCode {VERSION} for macOS arm64")
    with path.open("rb") as file:
        if hashlib.file_digest(file, "sha256").hexdigest() != SHA256:
            raise SystemExit("Wrong OpenCode binary. Check OPENCODE_BIN and SHA-256")
    return path.resolve()


def config(port):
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
                "settings": {"baseURL": f"http://{HOST}:{port}/v1"},
                "models": {
                    "synthetic": {
                        "capabilities": {"tools": True},
                        "limit": {"context": 65536, "output": 1024},
                    }
                },
            }
        },
    }


@contextmanager
def server(root, provider_port):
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
        "OPENCODE_CONFIG_CONTENT": json.dumps(config(provider_port)),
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
            if not select.select([proc.stdout], [], [], TIMEOUT)[0]:
                raise TimeoutError("OpenCode startup")
            line = proc.stdout.readline().decode().strip()
            match = re.fullmatch(r"server listening on http://127\.0\.0\.1:(\d+)", line)
            if not match:
                raise RuntimeError("OpenCode did not announce a loopback port")
            auth = base64.b64encode(f"opencode:{password}".encode()).decode()

            def api(path, data=None):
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
                        raise RuntimeError(f"{path} returned {response.status}")
                    return json.load(response, object_pairs_hook=unique_fields)
                finally:
                    http.close()

            if api("info")["version"] != VERSION:
                raise RuntimeError("Unexpected server version")
            yield api
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=TIMEOUT)
            except subprocess.TimeoutExpired:
                proc.kill()


def prompt(api, text):
    session = api(
        "session",
        {"title": "Example", "model": {"id": "synthetic", "providerID": "fixture"}},
    )["data"]
    path = "session/" + session["id"]
    api(path + "/prompt", {"text": text})
    return path


def messages(api, path, outcome):
    deadline = time.monotonic() + TIMEOUT
    while time.monotonic() < deadline:
        rows = api(path + "/message")["data"]
        if rows and rows[0]["type"] == "idle":
            if rows[0]["outcome"] != outcome:
                raise RuntimeError("Unexpected session outcome")
            return rows
        time.sleep(0.05)
    raise TimeoutError("Session did not return to idle")


def stream(i):
    def frame(delta, reason=None):
        chunk = {
            "id": f"chatcmpl-{i}",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "synthetic",
            "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
        }
        if reason:
            chunk["usage"] = {
                "prompt_tokens": 100 + i,
                "completion_tokens": 10,
                "total_tokens": 110 + i,
            }
        return "data: " + json.dumps(chunk, separators=(",", ":")) + "\n\n"

    if i == 3:
        return frame({"role": "assistant", "content": "Partial"})
    if i == 2:
        start = frame({"role": "assistant", "content": "Test passed."})
        reason = "stop"
    else:
        name, args = [
            (
                "edit",
                {"path": "answer.txt", "oldString": "wrong", "newString": "right"},
            ),
            ("shell", {"command": "sh test.sh"}),
        ][i]
        tool = {
            "index": 0,
            "id": f"call_{i}",
            "type": "function",
            "function": {
                "name": name,
                "arguments": json.dumps(args, separators=(",", ":")),
            },
        }
        start = frame({"role": "assistant", "tool_calls": [tool]})
        reason = "tool_calls"
    return start + frame({}, reason) + "data: [DONE]\n\n"


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return fields


def exchange(provider, trace, root, interrupt=None):
    # /prompt queues work, so we can service each POST synchronously.
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/v1/chat/completions" or "Authorization" in self.headers:
                raise RuntimeError("Expected an anonymous Chat Completions request")
            body = self.rfile.read(int(self.headers["Content-Length"]))
            request = json.loads(body, object_pairs_hook=unique_fields)
            system = request["messages"][0]
            system["content"] = re.sub(
                r"Today's date: [^\n]+",
                "Today's date: <date>",
                system["content"].replace(str(root), "/fixture"),
            )
            tools = request.pop("tools")
            original = trace.setdefault("tools", tools)
            if json.dumps(tools, sort_keys=True) != json.dumps(
                original, sort_keys=True
            ):
                raise RuntimeError("Tools changed mid-session")
            response = stream(len(trace["calls"]))
            trace["calls"].append({"request": request, "response": response})
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(response.encode())
            if interrupt:
                ack = interrupt()
                if ack != {"interrupted": True} or self.connection.recv(1) != b"":
                    raise RuntimeError("Expected interrupt and provider disconnect")
                trace["interrupt"] = {"response": ack, "provider_eof": True}

    connection, address = provider.get_request()
    with connection:
        connection.settimeout(TIMEOUT)
        Handler(connection, address, provider)


def record(root):
    answer = root / "answer.txt"
    answer.write_text("wrong\n")
    (root / "test.sh").write_text("grep -qx right answer.txt && printf PASS\n")
    trace = {"version": VERSION, "calls": []}
    with (
        HTTPServer((HOST, 0), BaseHTTPRequestHandler) as provider,
        server(root, provider.server_port) as api,
    ):
        provider.socket.settimeout(TIMEOUT)
        task = prompt(api, "Fix answer.txt and run sh test.sh.")
        for _ in range(3):
            exchange(provider, trace, root)
        idle, final, test, edit, _ = messages(api, task, "succeeded")
        state = test["content"][0]["state"]
        if (
            answer.read_text() != "right\n"
            or state["metadata"]["exit"] != 0
            or state["metadata"]["truncated"]
            or state["content"][0]["text"] != "PASS"
        ):
            raise RuntimeError("Expected a real edit and successful test")
        trace["result"] = {
            "outcome": idle["outcome"],
            "answer": answer.read_text(),
            "exit": state["metadata"]["exit"],
            "text": final["content"][0]["text"],
            "usage": [
                {key: row["tokens"][key] for key in ("input", "output")}
                for row in (edit, test, final)
            ],
        }
        cancel = prompt(api, "Cancel me.")
        exchange(provider, trace, root, lambda: api(cancel + "/interrupt", {}))
        idle, aborted, _ = messages(api, cancel, "interrupted")
        trace["interrupt"].update(
            outcome=idle["outcome"], error=aborted["error"]["type"]
        )
    return json.dumps(trace, indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        capture = record(Path(tmp).resolve())
    if TRACE.exists() and TRACE.read_text() != capture:
        raise SystemExit(
            "Recording differs from the pinned fixture. Refusing overwrite"
        )
    TRACE.write_text(capture)
    print(f"OpenCode {VERSION}: edit, test, usage, interrupt OK. Loopback only.")
