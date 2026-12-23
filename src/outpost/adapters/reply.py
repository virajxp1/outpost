"""Reduce one streamed OpenRouter reply to the three events the agent replays."""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from outpost.kernel.chat import check_delta, unique_fields

_DATE = r"-(\d{8}|\d{4}-\d{2}-\d{2})"
_OBJECT = "chat.completion.chunk"


class _Wire(BaseModel):
    """Ignore new fields around the reply. Check the ones that affect it."""

    model_config = ConfigDict(strict=True, hide_input_in_errors=True)


class _Function(_Wire):
    name: str | None = None
    arguments: str = ""


class _Call(_Wire):
    index: int = Field(ge=0, le=0)
    id: str | None = None
    type: Literal["function"] | None = None
    function: _Function


class _Delta(_Wire):
    model_config = ConfigDict(extra="allow")
    role: str | None = None
    content: str | None = None
    tool_calls: list[_Call] | None = Field(default=None, max_length=1)


class _Choice(_Wire):
    index: int = Field(ge=0, le=0)
    delta: _Delta
    finish_reason: str | None = None
    error: None = None


class _Usage(_Wire):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class _Cost(_Wire):
    cost: object = None


class _Chunk(_Wire):
    id: str
    object: str
    created: int
    model: str
    choices: list[_Choice] = Field(max_length=1)
    usage: _Usage | None = None
    error: None = None


def reported_cents(usd: object) -> int:
    if type(usd) is not int and not isinstance(usd, Decimal):
        raise ValueError("missing or invalid cost")
    amount = Decimal(usd)
    if not amount.is_finite() or not 0 <= amount <= Decimal("21474836.47"):
        raise ValueError("invalid cost")
    # Quantize directly so intermediate arithmetic cannot lose a fractional cent.
    return int(amount.quantize(Decimal(".01"), rounding=ROUND_CEILING) * 100)


def _data(event: str) -> str | None:
    """Apply the SSE line rules. Return None for a comment."""
    # str.splitlines would also split on characters that JSON allows in text.
    lines = [line for line in re.split(r"\r\n|\r|\n", event) if line]
    lines = [line for line in lines if not line.startswith(":")]
    if not all(line.startswith("data:") for line in lines):
        raise ValueError("unexpected event field")
    parts = [line.removeprefix("data:").removeprefix(" ") for line in lines]
    return "\n".join(parts) if parts else None


@dataclass
class _Reply:
    """Join the parts of one text reply or one tool call."""

    model: str
    first: _Chunk | None = None
    content: str = ""
    call_id: str = ""
    name: str = ""
    arguments: str = ""
    finish: str | None = None
    usage: _Usage = field(default_factory=_Usage)

    def add(self, data: object) -> None:
        chunk = _Chunk.model_validate(data)
        self.first = self.first or chunk
        if (
            chunk.id != self.first.id
            or chunk.model != self.first.model
            or chunk.object != _OBJECT
            or not re.fullmatch(re.escape(self.model) + f"({_DATE})?", chunk.model)
        ):
            raise ValueError("unexpected reply identity")
        if chunk.usage is not None:
            self.usage = chunk.usage
        elif not chunk.choices:
            raise ValueError("missing choice")
        for choice in chunk.choices:
            self._extend(choice)

    def _extend(self, choice: _Choice) -> None:
        delta = choice.delta
        calls = delta.tool_calls or []
        if delta.role not in (None, "assistant") or any(
            value not in (None, "", []) for value in (delta.model_extra or {}).values()
        ):
            raise ValueError("unsupported delta")
        if self.finish is not None and (
            delta.content or calls or choice.finish_reason not in (None, self.finish)
        ):
            raise ValueError("reply continues after its end")
        self.content += delta.content or ""
        for call in calls:
            if not (call.function.name or call.function.arguments or call.id):
                if self.name or self.call_id:
                    continue  # A started call may have an empty part.
                raise ValueError("empty tool call")
            if call.id:
                if self.call_id and call.id != self.call_id:
                    raise ValueError("second tool call")
                self.call_id = self.call_id or call.id
            if call.function.name:
                if self.name:
                    raise ValueError("second tool call")
                self.name = call.function.name
            self.arguments += call.function.arguments
        self.finish = choice.finish_reason or self.finish

    def render(self, cost: object, allowed: set[str]) -> str:
        """Check the joined reply, then write it in the recorded format."""
        if self.first is None:
            raise ValueError("empty reply")
        delta: dict[str, object] = {"role": "assistant"}
        if self.call_id or self.name or self.arguments:
            # The replayed history has no place for text beside a tool call.
            function = {"name": self.name, "arguments": self.arguments}
            call = {"index": 0, "id": self.call_id, "type": "function"}
            delta["tool_calls"] = [call | {"function": function}]
        else:
            delta["content"] = self.content
        check_delta(delta, self.finish, allowed)
        head = {
            "id": self.first.id,
            "object": _OBJECT,
            "created": self.first.created,
            "model": self.model,
        }
        start = {"index": 0, "delta": delta, "finish_reason": None}
        nothing: dict[str, object] = {}
        final = {"index": 0, "delta": nothing, "finish_reason": self.finish}
        usage = {"cost": cost} | self.usage.model_dump()
        return (
            event(head | {"choices": [start]})
            + event(head | {"choices": [final], "usage": usage})
            + "data: [DONE]\n\n"
        )


def _json_value(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("Non-finite number")
        return str(value)
    if isinstance(value, float):
        return json.dumps(value, allow_nan=False)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, list):
        items = cast(list[object], value)
        return "[" + ",".join(_json_value(item) for item in items) + "]"
    if isinstance(value, dict):
        mapping = cast(dict[object, object], value)
        fields = (
            json.dumps(str(key)) + ":" + _json_value(item)
            for key, item in mapping.items()
        )
        return "{" + ",".join(fields) + "}"
    raise TypeError(f"Unsupported value {type(value).__name__}")


def event(value: object) -> str:
    return f"data: {_json_value(value)}\n\n"


def _parse(data: str, invalid: list[str]) -> dict[str, object]:
    value: object = json.loads(
        data,
        parse_float=Decimal,
        parse_constant=invalid.append,
        object_pairs_hook=unique_fields,
    )
    if not isinstance(value, dict):
        raise ValueError("expected an object")
    return cast(dict[str, object], value)


def _consume(reply: "_Reply", data: str) -> tuple[bool, object, int | None]:
    invalid: list[str] = []
    try:
        chunk = _parse(data, invalid)
    except (ValueError, RecursionError):
        return False, None, None
    usage = chunk.get("usage")
    cost: object = None
    cents: int | None = None
    if usage is not None:
        cost = _Cost.model_validate(usage).cost
        cents = reported_cents(cost)
    safe = not invalid
    if safe:
        try:
            reply.add(chunk)
        except (ValueError, RecursionError):
            safe = False
    return safe, cost, cents


def read_reply(
    events: Iterable[str], model: str, allowed: set[str]
) -> tuple[str | None, int]:
    """Return the reply, or None if it is unsafe, and its cost in cents.

    Raise ValueError when the cost is unknown or the stream is incomplete.
    """
    reply, safe = _Reply(model), True
    cost: object = None
    cents: int | None = None
    for event_text in events:
        try:
            data = _data(event_text)
        except (ValueError, RecursionError):
            if cents is not None:
                raise ValueError("stream continues after its usage") from None
            safe = False  # Keep reading, since the cost comes last.
            continue
        if data == "[DONE]":
            break
        if data is None:
            continue
        if cents is not None:
            raise ValueError("stream continues after its usage")
        current_safe, found_cost, found_cents = _consume(reply, data)
        safe = safe and current_safe
        if found_cents is not None:
            cost, cents = found_cost, found_cents
    else:
        raise ValueError("incomplete stream")
    if cents is None:
        raise ValueError("missing cost")
    try:
        return (reply.render(cost, allowed) if safe else None), cents
    except (ValueError, RecursionError):
        return None, cents


def completed_edit(events: Iterable[str], model: str) -> bool:
    """Whether a stream is one safe, complete edit tool call."""
    try:
        text, _ = read_reply(events, model, {"edit"})
    except (ValueError, RecursionError):
        return False
    if text is None:
        return False
    parts = text.split("\n\n")
    if len(parts) != 4 or parts[2] != "data: [DONE]" or parts[3] != "":
        return False
    try:
        start = _parse(parts[0].removeprefix("data: "), [])
        last = _parse(parts[1].removeprefix("data: "), [])
        first_choice = cast(list[dict[str, object]], start["choices"])[0]
        final_choice = cast(list[dict[str, object]], last["choices"])[0]
        delta = cast(dict[str, object], first_choice["delta"])
        calls = cast(list[dict[str, object]], delta.get("tool_calls") or [])
        if len(calls) != 1:
            return False
        function = cast(dict[str, object], calls[0]["function"])
        return (
            function.get("name") == "edit"
            and final_choice.get("finish_reason") == "tool_calls"
        )
    except (KeyError, IndexError, TypeError, ValueError, RecursionError):
        return False
