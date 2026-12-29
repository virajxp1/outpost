"""Replay a long recorded session through the worker's own translation."""

import json
from pathlib import Path
from typing import Any

import pytest
from support_chat import TRACE
from support_long import FakeOpenCode, sent_calls, steps, turn, used

from outpost.kernel.chat import parse_chat
from outpost.kernel.stops import Stop
from outpost.worker import real
from outpost.worker.opencode import VERSION

LONG: dict[str, Any] = json.loads(
    (Path(__file__).parent / "fixtures/opencode/long.json").read_text()
)
# The recorded command ran past OpenCode's own two minutes.
SCRIPT = steps("sleep 130")


def bodies() -> list[bytes]:
    """Each request repeats the whole history. The recorder checks that."""
    fixed = LONG["request"] | {"tools": TRACE["tools"]}
    return [
        json.dumps(fixed | {"messages": LONG["messages"][:length]}).encode()
        for length in LONG["lengths"]
    ]


# REAL-1 REAL-3
def test_recorded_session() -> None:
    assert LONG["version"] == VERSION and len(LONG["lengths"]) == 13
    chat = real.Conversation("vendor/model")
    sent: dict[str, Any] = {}
    for index, body in enumerate(bodies()):
        encoded = chat.request(body)
        sent = json.loads(encoded)
        assert parse_chat(sent, real.TOOLS)[2].encode() == encoded
        response = turn(index, SCRIPT[index], used=used(index))
        assert LONG["responses"][index] == response
        chat.reply(response)
    calls = [call for row in sent["messages"] for call in row.get("tool_calls", [])]
    assert [call["function"]["arguments"] for call in calls] == sent_calls(SCRIPT)
    results = [row["content"] for row in sent["messages"] if row["role"] == "tool"]
    assert results[3] == "partial\n\nExit code: 3" and results[10] == "waited\n"
    assert "Could not find oldString" in results[6]
    assert len(results[9].encode()) < 17 << 10 and " cut (" in results[9]


def test_stand_in_matches_the_recording() -> None:
    """Other tests use a fake agent. Its requests must have the recorded shape."""
    agent, chat = FakeOpenCode(), real.Conversation("synthetic")
    results = [row["content"] for row in LONG["messages"] if row["role"] == "tool"]
    for step, result in zip(enumerate(SCRIPT), [*results, ""], strict=True):
        chat.request(agent.body())
        agent.receive(chat.reply(turn(*step)), result)
    assert agent.messages[2:] == LONG["messages"][2:]


# REAL-4
def test_rewritten_history_is_refused() -> None:
    chat = real.Conversation("vendor/model")
    first, second, *_ = bodies()
    chat.request(first)
    chat.reply(LONG["responses"][0])
    changed = second.replace(b"ls -a", b"ls -b")
    assert changed != second
    with pytest.raises(OSError, match=Stop.REQUEST.value):
        chat.request(changed)
