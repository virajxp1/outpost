"""Core-owned OpenRouter policy. The transport yields complete SSE events."""

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from threading import Event, Thread

from outpost.adapters.reply import read_reply
from outpost.kernel.chat import tool_names
from outpost.kernel.spending import SpendingLimits


@dataclass(frozen=True)
class Withheld:
    cost_cents: int


class Busy(ConnectionError):
    """OpenRouter refused a call before any provider accepted it.

    Raise it only then, since the gateway sends the same call again. `wait` is
    the least number of seconds that OpenRouter asked for.
    """

    def __init__(self, status: int, wait: float) -> None:
        super().__init__(f"OpenRouter answered HTTP {status}")
        self.wait = wait


def pinned(provider: str) -> dict[str, object]:
    """Allow one provider that keeps nothing, and no fallback."""
    return {
        "only": [provider],
        "allow_fallbacks": False,
        "data_collection": "deny",
        "zdr": True,
    }


def max_price(input_cents: int, output_cents: int) -> dict[str, float]:
    """The provider's price ceiling, in USD per million tokens."""
    return {"prompt": input_cents / 100, "completion": output_cents / 100, "request": 0}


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
    limits: SpendingLimits | None = None

    def send(
        self, encoded: str, check: Callable[[], None]
    ) -> dict[str, object] | Withheld:
        body = json.loads(encoded)
        provider = pinned(self.provider)
        if self.limits is not None:
            # Allow exactly the price that the gateway reserved for this text.
            factor = self.limits.price_factor(len(encoded.encode()))
            provider["max_price"] = max_price(
                factor * self.input_cents_per_million,
                factor * self.output_cents_per_million,
            )
        body["provider"] = provider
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
            text, cents = read_reply(
                self.transport(json.dumps(body), abort),
                body["model"],
                tool_names(body["tools"]),
            )
        finally:
            finished.set()
            watcher.join()
        if text is None:
            return Withheld(cents)
        return {"text": text, "cost_cents": cents}
