"""Offline worker model requests. The core supplies routes and pricing."""

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from math import inf
from threading import Event
from time import monotonic
from typing import cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from outpost.adapters.openrouter import Busy, OpenRouter, Withheld
from outpost.features.tasks import TaskEngine
from outpost.kernel.chat import parse_chat
from outpost.kernel.routes import JSON_LIMIT
from outpost.kernel.spending import SpendingLimits
from outpost.kernel.tasks import MAX_INT32, within

_MILLION = 1_000_000
# OpenRouter limits some calls per minute, so these add up to just over one.
_DELAYS = (5, 15, 45)
# From the start of the call. The worker gives up after ten minutes, and the last
# attempt can take eight if every step of the connection is slow.
_RETRY_SECONDS = 90
_POLL_SECONDS = 0.25
_log = logging.getLogger(__name__)
UNAVAILABLE = "The model service was unavailable. Try again later"
type Gate = Callable[[int, str, str, Callable[[], Exception]], None]


class ModelRefused(Exception):
    """Do not forward this request."""


class ModelRequest(BaseModel):
    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
        revalidate_instances="always",
    )
    model: str = Field(min_length=1)
    prompt: str = Field(min_length=1, repr=False)
    max_output_tokens: int = Field(gt=0, le=MAX_INT32)


class _Completion(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    text: str = Field(repr=False)
    cost_cents: int = Field(ge=0, le=MAX_INT32)


@dataclass(frozen=True)
class Route:
    """A trusted local counter and a sender pinned to one provider and model."""

    zero_retention: bool
    max_output_tokens: int
    input_cents_per_million: int
    output_cents_per_million: int
    count_input: Callable[[str], int]
    send: Callable[[ModelRequest], object]
    limits: SpendingLimits | None = None

    def estimate(self, request: ModelRequest) -> int:
        limits = (
            self.max_output_tokens,
            self.input_cents_per_million,
            self.output_cents_per_million,
        )
        if self.zero_retention is not True or not all(
            within(value, 1, MAX_INT32) for value in limits
        ):
            raise ModelRefused
        if request.max_output_tokens > self.max_output_tokens:
            raise ModelRefused
        count = self.count_input(request.prompt)
        if not within(count, 1, MAX_INT32):
            raise ModelRefused
        factor = 1
        if self.limits is not None:
            size = len(request.prompt.encode())
            if (
                size > self.limits.request_bytes
                or request.max_output_tokens > self.limits.output_tokens
            ):
                raise ModelRefused
            # Never trust a lower count: the reservation must cover the real price.
            count = max(count, size)
            factor = self.limits.price_factor(size)
        cost = factor * (
            count * self.input_cents_per_million
            + request.max_output_tokens * self.output_cents_per_million
        )
        cents = (cost + _MILLION - 1) // _MILLION
        if cents > MAX_INT32:
            raise ModelRefused
        return cents


class Gateway:
    def __init__(
        self,
        engine: TaskEngine,
        routes: Mapping[str, Route],
        *,
        chat_routes: Mapping[str, OpenRouter] | None = None,
        gate: Gate | None = None,
        stop: Event | None = None,
    ) -> None:
        """Ask the gate before each call reserves money. It raises to refuse.

        Set `stop` to end calls that wait for OpenRouter when the core stops.
        """
        self._stop = stop or Event()
        self._gate = gate
        self._engine = engine
        self._routes = dict(routes)
        self._chat_routes = dict(chat_routes or {})

    @property
    def request_bytes(self) -> int:
        """The HTTP limit for a model request: the largest that any route needs."""
        limits = [route.limits for route in self._chat_routes.values()]
        return max([JSON_LIMIT, *(item.request_bytes for item in limits if item)])

    def _prepare(
        self, payload: object, check: Callable[[], None]
    ) -> tuple[Route, ModelRequest]:
        if isinstance(payload, dict) and "messages" in payload:
            body = cast(dict[str, object], payload)
            name = body.get("model")
            router = self._chat_routes.get(name) if isinstance(name, str) else None
            if router is None or not router.provider.strip():
                raise ModelRefused
            try:
                model, limit, encoded = parse_chat(body, router.approved_tools)
            except ValueError:
                raise ModelRefused from None
            if model != name:
                raise ModelRefused
            return Route(
                router.zero_retention,
                router.max_output_tokens,
                router.input_cents_per_million,
                router.output_cents_per_million,
                router.count_input,
                lambda request: router.send(request.prompt, check),
                router.limits,
            ), ModelRequest(model=model, prompt=encoded, max_output_tokens=limit)
        try:
            request = ModelRequest.model_validate(payload)
        except ValidationError:
            raise ModelRefused from None
        route = self._routes.get(request.model)
        if route is None or not request.prompt.strip():
            raise ModelRefused
        return route, request

    def complete(
        self, number: int, session_id: str, token: str, payload: object
    ) -> str:
        def check() -> None:
            self._engine.check_worker(number, session_id, token)

        started, delays = monotonic(), iter(_DELAYS)
        check()
        route, request = self._prepare(payload, check)
        cents = route.estimate(request)
        while True:
            if self._gate is not None:
                self._gate(number, session_id, token, ModelRefused)
            reservation = self._engine.reserve_for_worker(
                number, session_id, token, cents, route.limits
            )
            if reservation is None:
                raise ModelRefused
            # No writer lock during delivery. Interrupted or invalid results leave
            # the original reservation outstanding for reconciliation.
            try:
                reply = route.send(request)
                break
            except Busy as error:
                # Keep this reservation too. OpenRouter reports that some refused
                # calls did cost money.
                wait = max(next(delays, inf), error.wait)
                if monotonic() - started + wait > _RETRY_SECONDS:
                    self._engine.refuse_active(number, session_id, token, UNAVAILABLE)
                    raise ModelRefused from None
                _log.warning("Task %d waits %d seconds. %s", number, wait, error)
            self._pause(wait, check)

        if isinstance(reply, Withheld):
            self._engine.settle(reservation, reply.cost_cents)
            raise ModelRefused
        result = _Completion.model_validate(reply)
        self._engine.settle(reservation, result.cost_cents)
        # Settle even if the task ended in flight, but withhold the result.
        check()
        return result.text

    def _pause(self, seconds: float, check: Callable[[], None]) -> None:
        """Wait, but end at once if the core stops or the session loses access."""
        end = monotonic() + seconds
        while (left := end - monotonic()) > 0:
            if self._stop.wait(min(left, _POLL_SECONDS)):
                raise OSError("The core is stopping")
            check()
