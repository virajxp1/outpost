"""HTTPS access to OpenRouter. Errors never quote a reply or the key."""

import json
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.client import HTTPException, HTTPResponse, HTTPSConnection
from socket import SHUT_RDWR
from threading import Event, Thread
from time import monotonic
from typing import Any

from pydantic import SecretStr

from outpost.adapters.openrouter import Busy, max_price

_REPLY_BYTES = 1 << 20
_LIST_BYTES = 16 << 20
_REPLY_SECONDS = 300
MAX_KEY_USD = 1
_RESETS = (None, "daily", "weekly", "monthly")


@dataclass(frozen=True)
class KeyRule:
    """The widest limits a key may have, so a leaked key can lose no more."""

    usd: int
    reset: str | None
    days: int

    @property
    def expiry(self) -> str:
        return "in one day" if self.days == 1 else f"within {self.days} days"


REAL_KEY = KeyRule(usd=2, reset="daily", days=90)


class KeyRejected(ConnectionError):
    """The key has expired, was deleted or is wrong. Trying again cannot help."""


def _raise_if_busy(reply: HTTPResponse) -> None:
    """Raise Busy for a refusal that passes and came before the model could run.

    OpenRouter answers 200 as soon as a provider accepts a call. A 502 can also
    follow an unusable reply from a provider, so it does not count. A 402 with a
    time means that other calls hold the credit, and without one that it is spent.
    https://openrouter.ai/docs/api_reference/errors-and-debugging
    """
    try:
        wait = float(reply.getheader("Retry-After") or 0)
    except ValueError:
        wait = 0
    wait = wait if wait > 0 else 0
    passing = reply.status in (429, 503) or (reply.status == 402 and wait)
    if passing and reply.getheader("X-Should-Retry") != "false":
        raise Busy(reply.status, wait)


@contextmanager
def _reply(
    key: SecretStr, method: str, path: str, body: bytes | None, abort: Event
) -> Generator[HTTPResponse]:
    """Send once. Setting abort closes the socket, even during a blocked read."""
    client = HTTPSConnection("openrouter.ai", timeout=60)
    finished = Event()
    try:
        client.connect()
        sock = client.sock
        if sock is None or abort.is_set():
            raise ConnectionError("OpenRouter request stopped")

        def cancel() -> None:
            while not finished.wait(0.05):
                if abort.is_set():
                    with suppress(OSError):
                        sock.shutdown(SHUT_RDWR)
                    return

        watcher = Thread(target=cancel)
        watcher.start()
        try:
            headers = {
                "Authorization": "Bearer " + key.get_secret_value(),
                "Content-Type": "application/json",
            }
            client.request(method, "/api/v1/" + path, body, headers)
            reply = client.getresponse()
            if reply.status != 200:
                _raise_if_busy(reply)
                if reply.status == 401:
                    raise KeyRejected("OpenRouter rejected the key (HTTP 401)")
                raise ConnectionError(f"OpenRouter answered HTTP {reply.status}")
            yield reply
        finally:
            finished.set()
            watcher.join()
    except HTTPException:
        raise ConnectionError("OpenRouter connection failed") from None
    finally:
        client.close()


def _expiry(value: object, within: str = "in one day") -> datetime:
    """Raise ValueError unless this is a time in the future with a zone."""
    try:
        when = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        when = None
    if when is None or when.tzinfo is None:
        raise ValueError(f"Set the key to expire {within}")
    if when <= datetime.now(UTC):
        raise ValueError(f"The key has expired. Set the key to expire {within}")
    return when


def check_key(
    key: SecretStr,
    accept_limits: Callable[[str], None] | None = None,
    *,
    rule: KeyRule | None = None,
    abort: Event | None = None,
) -> None:
    """Free check that the key itself caps any loss. Raise ValueError if not.

    With accept_limits, the owner takes on a larger loss: pass it the key's
    actual limits instead. A key that does not work or has expired still fails.
    Without a rule, apply the strict one for the disposable repository.
    """
    rule = rule or KeyRule(MAX_KEY_USD, None, 1)
    with _reply(key, "GET", "key", None, abort or Event()) as reply:
        info: Any = json.loads(reply.read(_REPLY_BYTES))["data"]
    limit, reset, expires = info["limit"], info["limit_reset"], info["expires_at"]
    capped = type(limit) in (int, float) and limit > 0
    if accept_limits is not None:
        if limit == 0 and type(limit) in (int, float):
            raise ValueError("The key's credit limit is 0, so it cannot pay")
        # Name only known values, so a reply is never quoted.
        if not (capped or limit is None) or reset not in _RESETS:
            raise ValueError("OpenRouter reported unknown limits for the key")
        accept_limits(
            f"WARNING: accepted key limits: "
            f"credit limit {'none' if limit is None else f'{limit} USD'}, "
            f"reset {reset or 'none'}, "
            f"expiry {'none' if expires is None else _expiry(expires).isoformat()}"
        )
        return
    if not capped or limit > rule.usd:
        raise ValueError(f"Set the key's credit limit to ${rule.usd}")
    if reset != rule.reset:
        want = f"reset {rule.reset}" if rule.reset else "never reset"
        raise ValueError(f"Set the key's credit limit to {want}")
    if _expiry(expires, rule.expiry) - datetime.now(UTC) > timedelta(days=rule.days):
        raise ValueError(f"Set the key to expire {rule.expiry}")


def check_route(
    key: SecretStr, model: str, provider: str, abort: Event | None = None
) -> None:
    """Free check that the provider keeps nothing for this model.

    By default an account lets a zero-retention request reach a provider that
    keeps prompts for safety. The request itself cannot rule that out.
    """
    with _reply(key, "GET", "endpoints/zdr", None, abort or Event()) as reply:
        rows: list[Any] = json.loads(reply.read(_LIST_BYTES))["data"]
    routes = [
        row
        for row in rows
        if row["model_id"] == model and f"{row['tag']}/".startswith(f"{provider}/")
    ]
    if not routes or any(row["safety_retention"] is not False for row in routes):
        raise ValueError(f"{provider} is not listed as zero retention for {model}")


@dataclass(frozen=True)
class LiveRouter:
    """Send one streamed chat request and yield its server-sent events."""

    api_key: SecretStr = field(repr=False)
    input_cents_per_million: int
    output_cents_per_million: int

    def __call__(self, encoded: str, abort: Event) -> Iterator[str]:
        body = json.loads(encoded)
        # OpenRouter always streams usage. Its providers list max_tokens.
        body.pop("stream_options")
        body["max_tokens"] = body.pop("max_completion_tokens")
        # Reasoning would spend the small output cap and has no replay support.
        body["reasoning"] = {"effort": "none"}
        ceiling = max_price(self.input_cents_per_million, self.output_cents_per_million)
        body["provider"] = {
            "require_parameters": True,
            "max_price": ceiling,
        } | body["provider"]
        data = json.dumps(body).encode()
        with _reply(self.api_key, "POST", "chat/completions", data, abort) as reply:
            yield from _events(reply, abort)


def _events(reply: HTTPResponse, abort: Event) -> Iterator[str]:
    """Split on blank lines. An event keeps its lines, each ending in LF."""
    deadline = monotonic() + _REPLY_SECONDS
    left, event, done = _REPLY_BYTES, "", False
    while line := reply.readline(left + 1):
        left -= len(line)
        if left < 0 or monotonic() > deadline:
            raise ConnectionError("OpenRouter reply exceeded its limits")
        try:
            text = line.decode().removesuffix("\n").removesuffix("\r")
        except UnicodeDecodeError:
            raise ConnectionError("OpenRouter reply is not UTF-8") from None
        event += text + "\n"
        if not text:
            yield event
            if event == "data: [DONE]\n\n":
                done = True
            event = ""
    if event:
        raise ConnectionError("OpenRouter reply ended early")
    if abort.is_set():
        raise ConnectionError("OpenRouter request stopped")
    if not done:
        raise ConnectionError("OpenRouter reply ended early")
