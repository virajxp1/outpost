"""Reply shapes that OpenRouter documents, plus ones a provider may add."""

import json
from collections.abc import Iterable
from decimal import Decimal
from threading import Event
from typing import Any

import pytest
from support_chat import TRACE, request

from outpost.adapters.openrouter import OpenRouter, Withheld

ID = "vendor/model"
EDIT = '{"path":"answer.txt","oldString":"wrong","newString":"right"}'
type Delta = dict[str, Any]


def chunk(delta: Delta, finish: str | None = None, **extra: object) -> str:
    choice = {
        "index": 0,
        "delta": delta,
        "finish_reason": finish,
        "native_finish_reason": finish,
        "logprobs": None,
    }
    body = {
        "id": "gen-1",
        "provider": "Amazon Bedrock",
        "model": ID,
        "object": "chat.completion.chunk",
        "created": 1,
        "choices": [choice],
    }
    return f"data: {json.dumps(body | extra)}\n\n"


def tool(index: int = 0, **function: str) -> Delta:
    call: Delta = {"index": index, "type": "function", "function": function}
    if "name" in function:
        call["id"] = "toolu_1"
    return {"role": "assistant", "content": None, "tool_calls": [call]}


USAGE = {
    "prompt_tokens": 9,
    "completion_tokens": 3,
    "total_tokens": 12,
    "cost": 0.0123,
    "is_byok": False,
    "cost_details": {"upstream_inference_cost": None},
}
EMPTY: Delta = {"role": "assistant", "content": ""}
DONE = "data: [DONE]\n\n"


def end(finish: str) -> list[str]:
    """OpenRouter repeats the finish reason on a separate usage chunk."""
    return [chunk(EMPTY, finish), chunk(EMPTY, finish, usage=USAGE), DONE]


def send(events: Iterable[str]) -> dict[str, object] | Withheld:
    def transport(body: str, abort: Event) -> Iterable[str]:
        return events

    tools = json.dumps(TRACE["tools"], sort_keys=True)
    route = OpenRouter("approved", True, tools, 1024, 1, 1, len, transport)
    return route.send(json.dumps(request(0) | {"model": ID}), lambda: None)


def parsed(events: list[str]) -> list[Any]:
    """Require the exact three events that the worker's agent replays."""
    reply = send(events)
    assert isinstance(reply, dict) and reply["cost_cents"] == 2
    text = reply["text"]
    assert isinstance(text, str)
    *data, done, rest = text.split("\n\n")
    assert (len(data), done, rest) == (2, "data: [DONE]", "")
    first, last = (json.loads(part.removeprefix("data: ")) for part in data)
    assert first["model"] == last["model"] == ID and last["usage"]["total_tokens"] == 12
    assert last["choices"][0]["delta"] == {}
    return [first["choices"][0]["delta"], last["choices"][0]["finish_reason"]]


CALL = {
    "role": "assistant",
    "tool_calls": [
        {
            "index": 0,
            "id": "toolu_1",
            "type": "function",
            "function": {"name": "edit", "arguments": EDIT},
        }
    ],
}
SPLIT = [
    chunk(tool(name="edit", arguments="")),
    *(chunk(tool(arguments=EDIT[i : i + 9])) for i in range(0, len(EDIT), 9)),
]


# GATE-7
@pytest.mark.parametrize(
    "events",
    [
        [chunk(tool(name="edit", arguments=EDIT)), *end("tool_calls")],
        [*SPLIT, *end("tool_calls")],
        # Claude starts the arguments of every call with an empty part.
        [SPLIT[0], chunk(tool(arguments="")), *SPLIT[1:], *end("tool_calls")],
        [": OPENROUTER PROCESSING\n\n", *SPLIT, ": x\n\n", *end("tool_calls")],
        [chunk({"content": "I will edit it."}), *SPLIT, *end("tool_calls")],
        [chunk(EMPTY | {"reasoning": None, "refusal": None}), *SPLIT]
        + end("tool_calls"),
        [chunk(EMPTY | {"reasoning": "", "reasoning_details": []}), *SPLIT]
        + end("tool_calls"),
        [part.replace(ID, ID + "-20261007") for part in [*SPLIT, *end("tool_calls")]],
        [part.replace(ID, ID + "-2026-10-07") for part in [*SPLIT, *end("tool_calls")]],
        [*SPLIT, chunk(EMPTY, "tool_calls"), chunk({}, usage=USAGE, choices=[]), DONE],
        [*SPLIT, chunk(EMPTY, "tool_calls"), chunk(EMPTY, usage=USAGE), DONE],
        [SPLIT[0], *(p.replace('"type"', '"id": "toolu_1", "type"') for p in SPLIT[1:])]
        + end("tool_calls"),
        [part.replace("\n", "\r\n") for part in [*SPLIT, *end("tool_calls")]],
        [part.replace("\n", "\r") for part in [*SPLIT, *end("tool_calls")]],
        [
            chunk(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "toolu_1",
                            "type": "function",
                            "function": {},
                        }
                    ],
                }
            ),
            chunk(
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "type": "function",
                            "function": {"name": "edit", "arguments": EDIT},
                        }
                    ],
                }
            ),
            *end("tool_calls"),
        ],
        [
            chunk(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "index": 0,
                            "type": "function",
                            "function": {"name": "edit", "arguments": ""},
                        }
                    ],
                }
            ),
            chunk(
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "toolu_1",
                            "type": "function",
                            "function": {"arguments": EDIT},
                        }
                    ],
                }
            ),
            *end("tool_calls"),
        ],
    ],
    ids=(
        "whole split empty-part comment text nulls empties dated dashed openai "
        "null-end repeated-id crlf cr deferred-name name-before-id"
    ).split(),
)
def test_tool_call_shapes(events: list[str]) -> None:
    assert parsed(events) == [CALL, "tool_calls"]


# GATE-7
def test_split_text() -> None:
    events = [
        chunk({"role": "assistant", "content": part}) for part in ("a\u2028", "b")
    ]
    assert parsed([*events, *end("stop")]) == [
        {"role": "assistant", "content": "a\u2028b"},
        "stop",
    ]


# GATE-7
@pytest.mark.parametrize(
    "events",
    [
        [*SPLIT[:-1], *end("tool_calls")],
        [*SPLIT, chunk(tool(1, name="edit", arguments=EDIT)), *end("tool_calls")],
        [*SPLIT, chunk(tool(name="edit", arguments="")), *end("tool_calls")],
        [*SPLIT, chunk(EMPTY, "stop"), *end("tool_calls")],
        [*SPLIT, chunk(EMPTY, "tool_calls"), *SPLIT[1:2], *end("tool_calls")],
        [*SPLIT, *end("stop")],
        [*SPLIT, *end("length")],
        [chunk(EMPTY | {"reasoning": "hidden"}), *SPLIT, *end("tool_calls")],
        [chunk(EMPTY | {"reasoning_details": [{}]}), *SPLIT, *end("tool_calls")],
        [chunk(EMPTY | {"foo": False}), *SPLIT, *end("tool_calls")],
        [chunk({"audio": {"data": "x"}}), *SPLIT, *end("tool_calls")],
        [
            chunk(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {"index": 0, "id": "call_a", "type": "function", "function": {}}
                    ],
                }
            ),
            chunk(tool(name="edit", arguments=EDIT)).replace("toolu_1", "call_b"),
            *end("tool_calls"),
        ],
        [chunk(EMPTY, error={"code": 502}), *SPLIT, *end("tool_calls")],
        [SPLIT[0].replace('"logprobs"', '"error": {"code": 502}, "logprobs"')]
        + [*SPLIT[1:], *end("tool_calls")],
        [SPLIT[0].replace('"function", "f', '"custom", "f'), *SPLIT[1:]]
        + end("tool_calls"),
        [*SPLIT, chunk(EMPTY, id="gen-2"), *end("tool_calls")],
        [part.replace(ID, ID + "-other") for part in [*SPLIT, *end("tool_calls")]],
        [chunk({}, choices=[]), *SPLIT, *end("tool_calls")],
        ["data: {broken\n\n", *SPLIT, *end("tool_calls")],
        ["data: [1]\n\n", *SPLIT, *end("tool_calls")],
        ["event: x\ndata: {}\n\n", *SPLIT, *end("tool_calls")],
        end("stop"),
        [chunk(EMPTY).replace('"content": ""', '"content": NaN'), *SPLIT]
        + end("tool_calls"),
        [SPLIT[0].replace('"toolu_1"', "NaN"), *SPLIT[1:], *end("tool_calls")],
        [
            chunk(tool(name="edit", arguments=EDIT)).replace('"gen-1"', "NaN"),
            *end("tool_calls"),
        ],
        [
            chunk(
                {
                    "role": "assistant",
                    "content": "hi",
                    "tool_calls": [{"index": 0, "type": "function", "function": {}}],
                }
            ),
            *end("stop"),
        ],
    ],
)
def test_charged_but_withheld(events: list[str]) -> None:
    assert send(events) == Withheld(2)


# GATE-7
def test_decimal_cost_is_preserved() -> None:
    raw = "0.010000000000000000000000000001"
    events = [
        event.replace("0.0123", raw)
        for event in [
            *SPLIT,
            chunk(EMPTY, "tool_calls"),
            chunk(EMPTY, "tool_calls", usage=USAGE),
            DONE,
        ]
    ]
    reply = send(events)
    assert isinstance(reply, dict) and reply["cost_cents"] == 2
    text = reply["text"]
    assert isinstance(text, str)
    last = json.loads(text.split("\n\n")[1][6:], parse_float=Decimal)
    assert last["usage"]["cost"] == Decimal(raw)


# GATE-7
def test_decimal_cost_keeps_a_short_exponent() -> None:
    raw = "1e-10000"
    events = [
        event.replace("0.0123", raw)
        for event in [
            *SPLIT,
            chunk(EMPTY, "tool_calls"),
            chunk(EMPTY, "tool_calls", usage=USAGE),
            DONE,
        ]
    ]
    reply = send(events)
    assert isinstance(reply, dict) and reply["cost_cents"] == 1
    text = reply["text"]
    assert isinstance(text, str) and len(text) < 1000
    last = json.loads(text.split("\n\n")[1][6:], parse_float=Decimal)
    assert last["usage"]["cost"] == Decimal(raw)


# GATE-7
@pytest.mark.parametrize(
    "events",
    [
        [*SPLIT, *end("tool_calls")[:-1]],
        [*SPLIT, chunk(EMPTY, "tool_calls"), DONE],
        [*SPLIT, *end("tool_calls")[:-1], *end("tool_calls")],
        [*SPLIT, *end("tool_calls")[:-1], "data: {broken\n\n", DONE],
        [*SPLIT, chunk(EMPTY, "tool_calls", usage={"cost": None}), DONE],
        [*SPLIT, chunk(EMPTY, "tool_calls", usage=[1]), DONE],
        [],
    ],
    ids=[
        "no end",
        "no usage",
        "two usages",
        "trailing malformed",
        "no cost",
        "bad usage",
        "empty",
    ],
)
def test_unknown_charge(events: list[str]) -> None:
    with pytest.raises(ValueError):
        send(events)
