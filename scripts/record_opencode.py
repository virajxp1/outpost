"""Opt-in capture from the pinned container build. See docs/architecture/opencode.md."""

import json
import re
from pathlib import Path

from outpost.adapters.compute.devcontainer import Snapshot, launch
from outpost.adapters.compute.docker import ALPINE
from outpost.worker.opencode import (
    ESTABLISHED,
    VERSION,
    messages,
    server,
    unique_fields,
)

TRACE = Path(__file__).resolve().parents[1] / "tests/fixtures/opencode/trace.json"
FIXTURE = {
    ".devcontainer.json": json.dumps({"image": ALPINE}).encode(),
    "answer.txt": b"wrong\n",
    "test.sh": b"grep -qx right answer.txt && printf PASS\n",
}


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


def capture(trace, body):
    """Store one normalized model request and return its scripted reply."""
    request = json.loads(body, object_pairs_hook=unique_fields)
    system = request["messages"][0]
    system["content"] = re.sub(
        r"Today's date: [^\n]+",
        "Today's date: <date>",
        system["content"].replace("/workspace", "/fixture"),
    )
    tools = request.pop("tools")
    original = trace.setdefault("tools", tools)
    if json.dumps(tools, sort_keys=True) != json.dumps(original, sort_keys=True):
        raise RuntimeError("Tools changed mid-session")
    response = stream(len(trace["calls"]))
    trace["calls"].append({"request": request, "response": response})
    return response.encode()


def record(worker):
    trace = {"version": VERSION, "calls": []}
    with server(worker) as agent:

        def reply(body):
            return capture(trace, body)

        task = agent.exchange("Fix answer.txt and run sh test.sh.", 3, reply)
        idle, final, test, edit, _ = messages(agent.api, task, "succeeded")
        state = test["content"][0]["state"]
        answer = worker.run(("cat", "answer.txt")).decode()
        if (
            answer != "right\n"
            or state["metadata"]["exit"] != 0
            or state["metadata"]["truncated"]
            or state["content"][0]["text"] != "PASS"
        ):
            raise RuntimeError("Expected a real edit and successful test")
        trace["result"] = {
            "outcome": idle["outcome"],
            "answer": answer,
            "exit": state["metadata"]["exit"],
            "text": final["content"][0]["text"],
            "usage": [
                {key: row["tokens"][key] for key in ("input", "output")}
                for row in (edit, test, final)
            ],
        }

        def interrupt(path):
            agent.wait_model_socket(ESTABLISHED)
            ack = agent.api(path + "/interrupt", {})
            if ack != {"interrupted": True}:
                raise RuntimeError("Expected an interrupt")
            # Our reply is still open, so only the agent can end the connection.
            agent.wait_model_socket(ESTABLISHED, present=False)
            trace["interrupt"] = {"response": ack, "provider_eof": True}

        cancel = agent.exchange("Cancel me.", 1, reply, hold=interrupt)
        idle, aborted, _ = messages(agent.api, cancel, "interrupted")
        trace["interrupt"].update(
            outcome=idle["outcome"], error=aborted["error"]["type"]
        )
    return json.dumps(trace, indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":
    with launch(Snapshot.of(FIXTURE), opencode=True) as container:
        recording = record(container)
    if TRACE.exists() and TRACE.read_text() != recording:
        raise SystemExit(
            "Recording differs from the pinned fixture. Refusing overwrite"
        )
    TRACE.write_text(recording)
    print(f"OpenCode {VERSION} for Linux: edit, test, usage, interrupt OK. No network.")
