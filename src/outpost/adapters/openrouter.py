"""Core-owned OpenRouter policy. Transport supplies complete SSE events."""

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from threading import Event, Thread

from pydantic import BaseModel, ConfigDict, Field

from outpost.kernel.chat import unique_fields


class _Usage(BaseModel):
    cost: object


class _Choice(BaseModel):
    model_config = ConfigDict(strict=True)
    index: int = Field(ge=0, le=0)
    delta: dict[str, object]
    finish_reason: str | None


class _Chunk(BaseModel):
    choices: list[_Choice] = Field(min_length=1, max_length=1)
    usage: _Usage | None = None


def reported_cents(usd: object) -> int:
    if type(usd) is not int and not isinstance(usd, Decimal):
        raise ValueError("missing or invalid cost")
    amount = Decimal(usd)
    if not amount.is_finite() or not 0 <= amount <= Decimal("21474836.47"):
        raise ValueError("invalid cost")
    # Quantize directly so intermediate arithmetic cannot lose a fractional cent.
    return int(amount.quantize(Decimal(".01"), rounding=ROUND_CEILING) * 100)


def _completion(events: Iterable[str]) -> dict[str, object]:
    parts: list[str] = []
    cost = None
    for event in events:
        parts.append(event)
        if event == "data: [DONE]\n\n" and cost is not None:
            return {"text": "".join(parts), "cost_cents": cost}
        if (
            cost is not None
            or not event.startswith("data: ")
            or not event.endswith("\n\n")
        ):
            raise ValueError("invalid stream")
        chunk = _Chunk.model_validate(
            json.loads(event[6:], parse_float=Decimal, object_pairs_hook=unique_fields)
        )
        if chunk.usage is not None:
            if chunk.choices[0].finish_reason not in ("stop", "tool_calls"):
                raise ValueError("invalid finish")
            cost = reported_cents(chunk.usage.cost)
    raise ValueError("incomplete stream")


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

    def send(self, encoded: str, check: Callable[[], None]) -> dict[str, object]:
        body = json.loads(encoded)
        body["provider"] = {
            "only": [self.provider],
            "allow_fallbacks": False,
            "data_collection": "deny",
            "zdr": True,
        }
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
            return _completion(self.transport(json.dumps(body), abort))
        finally:
            finished.set()
            watcher.join()
