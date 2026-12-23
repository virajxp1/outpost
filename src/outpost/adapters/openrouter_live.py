"""HTTPS access to OpenRouter. Errors never quote a reply or the key."""

import json
from collections.abc import Generator, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.client import HTTPException, HTTPResponse, HTTPSConnection
from socket import SHUT_RDWR
from threading import Event, Thread
from time import monotonic
from typing import Any, cast

from pydantic import SecretStr

from outpost.kernel.chat import check_delta

_REPLY_BYTES = 1 << 20
_LIST_BYTES = 16 << 20
_REPLY_SECONDS = 300
MAX_KEY_USD = 1
# One day of remaining life, matching the documented key setup.
_MAX_KEY_AGE = timedelta(days=1)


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
                raise ConnectionError(f"OpenRouter answered HTTP {reply.status}")
            yield reply
        finally:
            finished.set()
            watcher.join()
    except HTTPException:
        raise ConnectionError("OpenRouter connection failed") from None
    finally:
        client.close()


def check_key(key: SecretStr) -> None:
    """Free check that the key itself caps any loss. Raise ValueError if not."""
    with _reply(key, "GET", "key", None, Event()) as reply:
        info: Any = json.loads(reply.read(_REPLY_BYTES))["data"]
    limit, expires = info["limit"], info["expires_at"]
    if type(limit) not in (int, float) or not 0 < limit <= MAX_KEY_USD:
        raise ValueError("Set the key's credit limit to $1")
    if info["limit_reset"] is not None:
        raise ValueError("Set the key's credit limit to never reset")
    if expires is None:
        raise ValueError("Set the key to expire in one day")
    try:
        when = datetime.fromisoformat(expires)
    except (TypeError, ValueError):
        raise ValueError("Set the key to expire in one day") from None
    if (
        when.tzinfo is None
        or not timedelta(0) < when - datetime.now(UTC) <= _MAX_KEY_AGE
    ):
        raise ValueError("Set the key to expire in one day")


def check_route(key: SecretStr, model: str, provider: str) -> None:
    """Free check that the provider keeps nothing for this model.

    By default an account lets a zero-retention request reach a provider that
    keeps prompts for safety. The request itself cannot rule that out.
    """
    with _reply(key, "GET", "endpoints/zdr", None, Event()) as reply:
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
        body["provider"] |= {
            "require_parameters": True,
            "max_price": {
                "prompt": self.input_cents_per_million / 100,
                "completion": self.output_cents_per_million / 100,
                "request": 0,
            },
        }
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


@dataclass
class _EditState:
    name: str = ""
    call_id: str = ""
    arguments: str = ""
    finish: str | None = None

    def feed(self, chunk: object) -> bool:
        if not isinstance(chunk, dict):
            return False
        data = cast(dict[str, Any], chunk)
        if "error" in data:
            return False
        choices = data.get("choices", [])
        if not isinstance(choices, list):
            return False
        return all(self._choice(raw) for raw in cast(list[Any], choices))

    def _choice(self, raw: object) -> bool:
        if not isinstance(raw, dict):
            return False
        choice = cast(dict[str, Any], raw)
        if "error" in choice:
            return False
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            return False
        raw_calls = cast(dict[str, Any], delta).get("tool_calls")
        if raw_calls is None:
            raw_calls = []
        if not isinstance(raw_calls, list):
            return False
        if not all(self._call(call) for call in cast(list[Any], raw_calls)):
            return False
        reason = choice.get("finish_reason")
        if reason is None:
            return True
        if not isinstance(reason, str) or (self.finish and reason != self.finish):
            return False
        self.finish = reason
        return True

    def _call(self, call: object) -> bool:
        if not isinstance(call, dict):
            return False
        entry = cast(dict[str, Any], call)
        function = entry.get("function")
        if not isinstance(function, dict):
            return False
        fields = cast(dict[str, Any], function)
        name = fields.get("name")
        if name:
            if not isinstance(name, str) or (self.name and name != self.name):
                return False
            self.name = name
        call_id = entry.get("id")
        if call_id:
            if not isinstance(call_id, str):
                return False
            if not self.call_id:
                self.call_id = call_id
        part = fields.get("arguments")
        if part is not None:
            if not isinstance(part, str):
                return False
            self.arguments += part
        return True


def completed_edit(chunks: list[object]) -> bool:
    """Whether parsed chunks carry one complete, schema-valid edit call."""
    state = _EditState()
    if not all(state.feed(chunk) for chunk in chunks):
        return False
    if state.name != "edit" or state.finish != "tool_calls" or not state.call_id:
        return False
    try:
        check_delta(
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": state.call_id,
                        "type": "function",
                        "function": {
                            "name": state.name,
                            "arguments": state.arguments,
                        },
                    }
                ],
            },
            state.finish,
            {"edit"},
        )
    except (ValueError, RecursionError):
        return False
    return True
