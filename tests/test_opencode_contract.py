"""Replay only the captured subset. Never execute commands from a recording."""

import hashlib
import json
import runpy
import socket
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

TRACE = Path(__file__).parent / "fixtures/opencode/trace.json"
SYSTEM_SHA256 = "4e85bcf169fd7af571eccf0ff2d5c3f63369d0dccb0ae264f61949c662bbbdc4"
TOOLS_SHA256 = "4af446d64ea6a910a36e69ba901f30e7bdca161df458010de12becfd09e5fc0c"
EDIT = {"path": "answer.txt", "oldString": "wrong", "newString": "right"}


def exact(actual: object, expected: object) -> None:
    # JSON equality also distinguishes true from 1, and 1.0 from 1.
    assert json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)


def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    assert len(fields) == len(pairs), "Duplicate JSON field"
    return fields


def load_trace() -> dict[str, Any]:
    return json.loads(TRACE.read_text(), object_pairs_hook=unique_fields)


def frames(stream: str, *, cancelled: bool = False) -> list[dict[str, Any]]:
    assert "\r" not in stream
    *events, end = stream.split("\n\n")
    assert end == ""
    if cancelled:
        assert len(events) == 1
    else:
        assert len(events) == 3 and events.pop() == "data: [DONE]"
    for event in events:
        assert event.startswith("data: ") and "\n" not in event
    return [json.loads(event[6:], object_pairs_hook=unique_fields) for event in events]


def check_stream(stream: str, i: int, usage: list[dict[str, int]]) -> dict[str, Any]:
    chunks = frames(stream, cancelled=i == 3)
    header = {
        "id": f"chatcmpl-{i}",
        "model": "synthetic",
        "object": "chat.completion.chunk",
        "created": 1,
    }
    delta = chunks[0]["choices"][0]["delta"]
    exact(
        chunks[0],
        header | {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
    )
    if i == 3:
        return delta
    finish = "tool_calls" if i < 2 else "stop"
    exact(
        chunks[1],
        header
        | {
            "choices": [
                {"index": 0, "delta": dict[str, object](), "finish_reason": finish}
            ],
            "usage": {
                "prompt_tokens": 100 + i,
                "completion_tokens": 10,
                "total_tokens": 110 + i,
            },
        },
    )
    counts = chunks[1]["usage"]
    usage.append(
        {"input": counts["prompt_tokens"], "output": counts["completion_tokens"]}
    )
    return delta


def replay(trace: dict[str, Any]) -> None:
    assert set(trace) == {"version", "tools", "calls", "result", "interrupt"}
    assert trace["version"] == "2.4.6"
    # The complete advertised definitions (including unused tools) are input.
    tools = json.dumps(trace["tools"], sort_keys=True).encode()
    assert hashlib.sha256(tools).hexdigest() == TOOLS_SHA256
    calls = trace["calls"]
    assert len(calls) == 4
    system = calls[0]["request"]["messages"][0]
    assert set(system) == {"role", "content"} and system["role"] == "system"
    assert isinstance(system["content"], str)
    assert hashlib.sha256(system["content"].encode()).hexdigest() == SYSTEM_SHA256
    history = [
        system,
        {"role": "user", "content": "Fix answer.txt and run sh test.sh."},
    ]
    answer = "wrong\n"
    usage: list[dict[str, int]] = []
    for i, call in enumerate(calls):
        assert set(call) == {"request", "response"}
        if i == 3:
            history = [system, {"role": "user", "content": "Cancel me."}]
        exact(
            call["request"],
            {
                "model": "synthetic",
                "messages": history,
                "stream": True,
                "stream_options": {"include_usage": True},
                "max_completion_tokens": 1024,
            },
        )
        delta = check_stream(call["response"], i, usage)
        if i < 2:
            tool = delta["tool_calls"][0]
            args = json.loads(tool["function"]["arguments"])
            exact(args, EDIT if i == 0 else {"command": "sh test.sh"})
            function = {
                "name": "edit" if i == 0 else "shell",
                "arguments": json.dumps(args, separators=(",", ":")),
            }
            invocation = {"id": f"call_{i}", "type": "function", "function": function}
            exact(
                delta, {"role": "assistant", "tool_calls": [invocation | {"index": 0}]}
            )
            if i == 0:
                answer = answer.replace(args["oldString"], args["newString"])
                result = "Edited answer.txt (1 replacement)"
            else:
                assert answer == "right\n"
                result = "PASS"
            history.extend(
                [
                    {"role": "assistant", "content": None, "tool_calls": [invocation]},
                    {
                        "role": "tool",
                        "tool_call_id": invocation["id"],
                        "content": result,
                    },
                ]
            )
        else:
            exact(
                delta,
                {
                    "role": "assistant",
                    "content": "Test passed." if i == 2 else "Partial",
                },
            )
    exact(
        trace["result"],
        {
            "answer": answer,
            "exit": 0,
            "outcome": "succeeded",
            "text": "Test passed.",
            "usage": usage,
        },
    )
    exact(
        trace["interrupt"],
        {
            "response": {"interrupted": True},
            "outcome": "interrupted",
            "error": "aborted",
            "provider_eof": True,
        },
    )


def test_edit_and_test_round_trip() -> None:
    replay(load_trace())


@pytest.mark.parametrize("change", ["override", "tool", "id", "truncated", "cancel"])
def test_reject_changed_exchange(change: str) -> None:
    trace = load_trace()
    edit, test, complete, _ = trace["calls"]
    if change == "override":
        edit["request"]["provider"] = "other"
    elif change == "tool":
        trace["tools"][0]["function"]["parameters"]["extra"] = True
    elif change == "id":
        test["request"]["messages"][-1]["tool_call_id"] = "unrelated"
    elif change == "truncated":
        complete["request"]["messages"][-1]["content"] = "PAS"
    else:
        trace["interrupt"]["provider_eof"] = False
    with pytest.raises(AssertionError):
        replay(trace)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('"delta":', '"extra":0,"delta":'),
        ("data: ", "event: "),
        ("data: {", "data: {\r"),
        ('"model":', '"model":"other","model":'),
        ('"completion_tokens":10', '"completion_tokens":11'),
        ("data: {", "data: !"),
        ("data: [DONE]\n\n", ""),
        ("[DONE]\n\n", "[DONE]\n"),
    ],
)
def test_reject_bad_frame(old: str, new: str) -> None:
    trace = load_trace()
    call = trace["calls"][2]
    assert old in call["response"]
    call["response"] = call["response"].replace(old, new, 1)
    with pytest.raises((AssertionError, json.JSONDecodeError)):
        replay(trace)


@pytest.mark.parametrize(
    "content",
    [
        "Working directory: /fixture",
        {"Working directory: /fixture": 0, "unexpected": 42},
    ],
)
def test_reject_changed_context(content: object) -> None:
    trace = load_trace()
    for call in trace["calls"]:
        call["request"]["messages"][0]["content"] = content
    with pytest.raises(AssertionError):
        replay(trace)


def test_capture_duplicate(tmp_path: Path) -> None:
    script = TRACE.parents[3] / "scripts/record_opencode.py"
    exchange = runpy.run_path(str(script))["exchange"]
    trace = load_trace()
    request = trace["calls"][0]["request"] | {"tools": trace["tools"]}
    body = b'{"model":"unexpected",' + json.dumps(request).encode()[1:]
    client, server = socket.socketpair()
    with client, server:
        client.settimeout(3)
        client.sendall(
            b"POST /v1/chat/completions HTTP/1.0\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        provider = SimpleNamespace(get_request=lambda: (server, ("localhost", 0)))
        capture: dict[str, object] = {"calls": []}
        with pytest.raises(ValueError, match="Duplicate JSON field"):
            exchange(provider, capture, tmp_path)
        assert capture == {"calls": []}
