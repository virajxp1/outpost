"""Bound the OpenCode chat format to the recorded single-tool protocol."""

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool

from outpost.kernel.tasks import MAX_INT32


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class _Options(_Strict):
    include_usage: StrictBool


class _Text(_Strict):
    role: Literal["system", "user"]
    content: str


class _Function(_Strict):
    name: Literal["edit", "shell", "write"]
    arguments: str


class _Call(_Strict):
    id: str = Field(min_length=1)
    type: Literal["function"]
    function: _Function


class _Assistant(_Strict):
    role: Literal["assistant"]
    content: None
    tool_calls: list[_Call] = Field(min_length=1, max_length=1)


class _Result(_Strict):
    role: Literal["tool"]
    tool_call_id: str
    content: str


class _Chat(_Strict):
    model: str = Field(min_length=1)
    max_completion_tokens: int = Field(gt=0, le=MAX_INT32)
    stream: StrictBool
    stream_options: _Options
    messages: list[_Text | _Assistant | _Result] = Field(min_length=2)
    tools: list[dict[str, JsonValue]] = Field(min_length=1)


def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return fields


class _Definition(BaseModel):
    name: Literal["edit", "shell", "opencode_worktree_remove", "write"]


class _Tool(BaseModel):
    type: Literal["function"]
    function: _Definition


def tool_names(tools: list[dict[str, JsonValue]]) -> set[str]:
    names = {_Tool.model_validate(tool).function.name for tool in tools}
    if len(names) != len(tools):
        raise ValueError
    return names


_FIELDS = {
    "edit": {"path", "oldString", "newString"},
    "shell": {"command"},
    "write": {"path", "content"},
}


def _check_arguments(function: _Function, allowed: set[str]) -> None:
    if function.name not in allowed:
        raise ValueError
    fields = _FIELDS[function.name]
    args = json.loads(function.arguments, object_pairs_hook=unique_fields)
    if type(args) is not dict or args.keys() != fields:
        raise ValueError
    if not all(isinstance(args[key], str) for key in fields):
        raise ValueError


def _check_history(
    messages: list[_Text | _Assistant | _Result], allowed: set[str]
) -> None:
    for message, role in zip(messages[:2], ("system", "user"), strict=True):
        if (
            not isinstance(message, _Text)
            or message.role != role
            or not message.content.strip()
        ):
            raise ValueError
    seen: set[str] = set()
    for assistant, result in zip(messages[2::2], messages[3::2], strict=True):
        if not isinstance(assistant, _Assistant) or not isinstance(result, _Result):
            raise ValueError
        call = assistant.tool_calls[0]
        if call.id in seen or call.id != result.tool_call_id:
            raise ValueError
        seen.add(call.id)
        _check_arguments(call.function, allowed)


def parse_chat(payload: object, approved_tools: str) -> tuple[str, int, str]:
    """Return the requested route, output cap and immutable full counter input."""
    try:
        chat = _Chat.model_validate(payload)
        if not chat.stream or not chat.stream_options.include_usage:
            raise ValueError
        if json.dumps(chat.tools, sort_keys=True, allow_nan=False) != approved_tools:
            raise ValueError
        _check_history(chat.messages, tool_names(chat.tools))
        return (
            chat.model,
            chat.max_completion_tokens,
            json.dumps(chat.model_dump(), sort_keys=True),
        )
    except (ValueError, RecursionError):
        raise ValueError("Unsupported chat request") from None


class _StreamCall(_Call):
    index: int = Field(ge=0, le=0)


class _ToolDelta(_Strict):
    role: Literal["assistant"]
    tool_calls: list[_StreamCall] = Field(min_length=1, max_length=1)


class _TextDelta(_Strict):
    role: Literal["assistant"]
    content: str = Field(min_length=1)


def check_delta(delta: object, finish: str | None, allowed: set[str]) -> None:
    if finish == "stop":
        _TextDelta.model_validate(delta)
    elif finish == "tool_calls":
        tool = _ToolDelta.model_validate(delta)
        _check_arguments(tool.tool_calls[0].function, allowed)
    else:
        raise ValueError
