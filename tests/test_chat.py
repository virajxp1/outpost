import json
from pathlib import Path
from typing import Any

import pytest

from outpost.kernel.chat import parse_chat

TRACE = Path(__file__).parent / "fixtures/opencode/trace.json"


def request(index: int) -> tuple[dict[str, Any], str]:
    trace = json.loads(TRACE.read_text())
    body = trace["calls"][index]["request"] | {"tools": trace["tools"]}
    return body, json.dumps(trace["tools"], sort_keys=True)


# GATE-5
@pytest.mark.parametrize("index", range(4))
def test_chat_trace(index: int) -> None:
    body, tools = request(index)
    body["messages"][1]["content"] = " Δ\n "
    model, limit, encoded = parse_chat(body, tools)
    assert (model, limit) == ("synthetic", 1024)
    assert encoded == json.dumps(body, sort_keys=True)


# GATE-5
def test_chat_refuses_changes() -> None:
    body, tools = request(2)
    for override in (
        {"provider": {"order": "fake"}},
        {"stream": 1},
        {"stream_options": {"include_usage": 1}},
        {"max_completion_tokens": True},
        {"tools": [{"type": "other"}]},
        {"messages": body["messages"][:-1]},
        {"messages": body["messages"][1:]},
    ):
        with pytest.raises(ValueError):
            parse_chat(body | override, tools)
    for index, change in (
        (0, {"cache_control": {"type": "ephemeral"}}),
        (1, {"content": [{"type": "image_url"}]}),
        (1, {"content": " "}),
        (3, {"tool_call_id": "wrong"}),
        (5, {"content": None}),
    ):
        body, tools = request(2)
        body["messages"][index].update(change)
        with pytest.raises(ValueError):
            parse_chat(body, tools)
    for change in (
        {"name": "write"},
        {"arguments": "invalid"},
        {"arguments": '{"command":"x","command":"y"}'},
        {"arguments": '{"command":"x","extra":true}'},
    ):
        body, tools = request(2)
        body["messages"][4]["tool_calls"][0]["function"].update(change)
        with pytest.raises(ValueError):
            parse_chat(body, tools)
