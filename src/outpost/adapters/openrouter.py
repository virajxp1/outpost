"""Core-owned OpenRouter policy. Transport supplies complete SSE events."""

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from threading import Event, Thread

from pydantic import BaseModel, ConfigDict, Field

from outpost.kernel.chat import check_delta, tool_names, unique_fields


class _Usage(BaseModel):
    cost: object


class _Choice(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    index: int = Field(ge=0, le=0)
    delta: dict[str, object]
    finish_reason: str | None


class _Chunk(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    id: str
    object: str
    created: int
    model: str
    choices: list[_Choice] = Field(min_length=1, max_length=1)
    usage: _Usage | None = None


class _Billing(BaseModel):
    usage: _Usage | None = None


@dataclass(frozen=True)
class Withheld:
    cost_cents: int


def _safe(chunks: list[object], model: str, allowed: set[str]) -> bool:
    try:
        first, last = map(_Chunk.model_validate, chunks)
        start, end = first.choices[0], last.choices[0]
        check_delta(start.delta, end.finish_reason, allowed)
        return (
            first.id == last.id
            and first.model == last.model == model
            and first.object == last.object == "chat.completion.chunk"
            and start.finish_reason is None
            and not end.delta
        )
    except (ValueError, RecursionError):
        return False


def reported_cents(usd: object) -> int:
    if type(usd) is not int and not isinstance(usd, Decimal):
        raise ValueError("missing or invalid cost")
    amount = Decimal(usd)
    if not amount.is_finite() or not 0 <= amount <= Decimal("21474836.47"):
        raise ValueError("invalid cost")
    # Quantize directly so intermediate arithmetic cannot lose a fractional cent.
    return int(amount.quantize(Decimal(".01"), rounding=ROUND_CEILING) * 100)


def _completion(
    events: Iterable[str], model: str, allowed: set[str]
) -> dict[str, object] | Withheld:
    chunks: list[object] = []
    parts: list[str] = []
    invalid_constants: list[str] = []
    cost = None
    for event in events:
        parts.append(event)
        if event == "data: [DONE]\n\n" and cost is not None:
            # JSON permits literal line breaks between fields. SSE does not.
            multiline = any("\r" in part or "\n" in part[:-2] for part in parts)
            if multiline or invalid_constants or not _safe(chunks, model, allowed):
                return Withheld(cost)
            return {"text": "".join(parts), "cost_cents": cost}
        if (
            cost is not None
            or not event.startswith("data: ")
            or not event.endswith("\n\n")
        ):
            raise ValueError("invalid stream")
        chunk = json.loads(
            event[6:],
            parse_float=Decimal,
            parse_constant=invalid_constants.append,
            object_pairs_hook=unique_fields,
        )
        chunks.append(chunk)
        usage = _Billing.model_validate(chunk).usage
        if usage is not None:
            cost = reported_cents(usage.cost)
    raise ValueError("incomplete stream")


def pinned(provider: str) -> dict[str, object]:
    """Allow one provider that keeps nothing, and no fallback."""
    return {
        "only": [provider],
        "allow_fallbacks": False,
        "data_collection": "deny",
        "zdr": True,
    }


@dataclass(frozen=True)
class OpenRouter:
    provider: str
    zero_retention: bool
    approved_tools: str
    max_output_tokens: int
    input_cents_per_million: int
    output_cents_per_million: int
    count_input: Callable[[str], int]
    transport: Callable[[str, Event], Iterable[str]]

    def send(
        self, encoded: str, check: Callable[[], None]
    ) -> dict[str, object] | Withheld:
        body = json.loads(encoded)
        body["provider"] = pinned(self.provider)
        abort = Event()
        finished = Event()

        def watch() -> None:
            while not finished.wait(0.05):
                try:
                    check()
                except Exception:
                    abort.set()
                    return

        check()
        watcher = Thread(target=watch)
        watcher.start()
        try:
            return _completion(
                self.transport(json.dumps(body), abort),
                body["model"],
                tool_names(body["tools"]),
            )
        finally:
            finished.set()
            watcher.join()
