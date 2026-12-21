"""Opt-in macOS capture. See docs/architecture/opencode.md for prerequisites."""

import json
import re
import tempfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from outpost.worker.opencode import (
    HOST,
    TIMEOUT,
    VERSION,
    messages,
    process,
    prompt,
    unique_fields,
)

TRACE = Path(__file__).resolve().parents[1] / "tests/fixtures/opencode/trace.json"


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
        process(root, provider.server_port, "") as (api, _),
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
