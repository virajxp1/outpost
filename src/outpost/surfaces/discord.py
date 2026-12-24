"""Outbound-only Discord bot. No owner or worker HTTP routes."""

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPException, HTTPSConnection
from threading import Event
from time import sleep
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, SecretStr, TypeAdapter

from outpost.features.tasks import TaskEngine
from outpost.kernel.tasks import TaskConflict, TaskRequest

Call = Callable[[str, str, dict[str, object]], object]
ID = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,19}$")]


class Receipt(BaseModel):
    model_config = ConfigDict(strict=True)
    id: ID
    channel_id: ID


class Written(Receipt):
    content: str


class Author(BaseModel):
    model_config = ConfigDict(strict=True)
    id: ID
    bot: bool = False


class Message(Receipt):
    author: Author
    content: str
    type: int
    webhook_id: str | None = None
    edited_timestamp: str | None
    message_reference: object = None


def transport(token: str) -> Call:
    def call(method: str, path: str, body: dict[str, object]) -> object:
        connection = HTTPSConnection("discord.com", timeout=10)
        try:
            connection.request(
                method,
                "/api/v10" + path,
                json.dumps(body).encode() if body else None,
                {
                    "Authorization": "Bot " + token,
                    "Content-Type": "application/json",
                    "User-Agent": "DiscordBot (https://github.com/virajxp1/outpost, 1)",
                },
            )
            response = connection.getresponse()
            if response.status in (401, 403):
                raise PermissionError("Discord authorization denied")
            if response.status == 404:
                raise FileNotFoundError("Discord message unavailable")
            if response.status == 429:
                sleep(max(1, float(response.getheader("Retry-After", "5"))))
            if response.status != 200:
                raise OSError(f"Discord HTTP {response.status}")
            return json.loads(response.read())
        except (HTTPException, ValueError, OverflowError, RecursionError):
            raise OSError("Discord connection failed") from None
        finally:
            connection.close()

    return call


@dataclass(frozen=True)
class DiscordConfig:
    owner: str
    channel: str
    token: SecretStr


class Discord:
    def __init__(
        self,
        engine: TaskEngine,
        owner: str,
        channel: str,
        repository: str,
        call: Call,
        revoke: Callable[[int], None] | None = None,
    ) -> None:
        self.engine = engine
        self.owner = TypeAdapter(ID).validate_python(owner)
        self.channel = TypeAdapter(ID).validate_python(channel)
        self.repository = repository
        self.call = call
        self.revoke = revoke
        self.prefix = f"discord:{owner}:{channel}:"
        self.path = f"/channels/{channel}/messages"

    def run(self, stop: Event) -> None:
        after = int(
            self._write(
                "POST",
                self.path,
                content="Outpost listening · 120 seconds / 10 cents per task",
            )
        )
        while not stop.is_set():
            for operation in ("poll", "deliver"):
                try:
                    if operation == "poll":
                        after = self.poll(after)
                    else:
                        self.deliver()
                except PermissionError:
                    raise
                except OSError:
                    logging.warning("Discord %s failed, retrying", operation)
            stop.wait(5)

    def poll(self, after: int) -> int:
        # On a failed write the caller retains its cursor. Still scan for
        # cancellations, including those beyond the first page of retries.
        failure = None
        while True:
            try:
                page = TypeAdapter(list[Message]).validate_python(
                    self.call("GET", f"{self.path}?after={after}&limit=100", {})
                )
            except ValueError:
                raise OSError("invalid Discord message page") from None
            before = after
            for message in sorted(page, key=lambda m: int(m.id)):
                if int(message.id) <= after or message.channel_id != self.channel:
                    continue
                try:
                    self._handle(message)
                except PermissionError:
                    raise
                except OSError as error:
                    failure = error
                after = int(message.id)
            if failure is None:
                return after
            if len(page) < 100 or before == after:
                raise failure

    def _handle(self, m: Message) -> None:
        if (
            m.author.id != self.owner
            or m.author.bot
            or m.webhook_id is not None
            or m.type != 0
            or m.edited_timestamp is not None
            or m.message_reference is not None
        ):
            return
        cancel = re.fullmatch(r"!cancel ([1-9][0-9]{0,19})", m.content)
        if cancel:
            self._cancel(cancel[1], int(m.id))
        elif m.content.startswith("!start "):
            prompt = m.content[7:].strip()
            if 0 < len(prompt) <= 1500:
                self._start(m.id, prompt)

    def _cancel(self, start: str, event: int) -> None:
        if int(start) >= event:
            return
        for number, _ in self.engine.inbox.routes(f"{self.prefix}{start}:"):
            try:
                self.engine.cancel(number)
            except TaskConflict:
                return
            if self.revoke:
                self.revoke(number)

    def _write(self, method: str, path: str, **body: object) -> str:
        body["allowed_mentions"] = {"parse": []}
        try:
            receipt = Written.model_validate(self.call(method, path, body))
        except ValueError:
            raise OSError("invalid Discord receipt") from None
        if receipt.content != body["content"]:
            raise OSError("unexpected Discord response")
        if receipt.channel_id != self.channel:
            raise OSError("unexpected Discord channel")
        return receipt.id

    def _start(self, start: str, prompt: str) -> None:
        prefix = f"{self.prefix}{start}:"
        if self.engine.inbox.routes(prefix):
            return
        request = TaskRequest(
            repository=self.repository,
            prompt=prompt,
            time_limit_seconds=120,
            budget_cents=10,
        )
        receipt = self._write(
            "POST",
            self.path,
            content=f"Request {start} · !cancel {start}",
            nonce=start,
            enforce_nonce=True,
        )
        self.engine.submit(request, origin=prefix + receipt, unique_prefix=prefix)

    def deliver(self) -> None:
        failure = None
        inbox = self.engine.inbox
        for number, origin in inbox.routes(self.prefix, pending_only=True):
            item = inbox.pending(number, origin)
            if item:
                receipt = TypeAdapter(ID).validate_python(origin.split(":")[-1])
                # Each immutable delivery ID owns exactly one editable message.
                try:
                    result = self._write(
                        "PATCH", f"{self.path}/{receipt}", content=item["draft_url"]
                    )
                except PermissionError:
                    raise
                except FileNotFoundError:
                    logging.warning("Missing Discord receipt for task %d", number)
                    continue
                except OSError as error:
                    failure = error
                    continue
                if result == receipt:
                    inbox.ack(number, origin, item["id"])
        if failure:
            raise failure
