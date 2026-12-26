"""Outbound-only Discord bot. No owner or worker HTTP routes."""

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPException, HTTPSConnection
from threading import Event
from time import monotonic
from typing import Annotated
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, SecretStr, TypeAdapter

from outpost.features.delivery import Outcome
from outpost.features.tasks import TaskEngine
from outpost.kernel.tasks import State, TaskConflict, TaskRequest

Call = Callable[[str, str, dict[str, object]], object]
DEFAULT_SECONDS = 120
DEFAULT_CENTS = 10
SUPPRESS_EMBEDS = 1 << 2
REASONS = {
    State.FAILED: "failed without a verified draft",
    State.EXPIRED: "stopped at its time or spending limit",
    State.LOST: "stopped after the core lost contact with its worker",
    State.CANCELLED: "cancelled",
}
ID = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,19}$")]


class Denied(OSError):
    """Discord refused the bot. A local PermissionError is only an outage."""


class Missing(OSError):
    """The channel or message does not exist."""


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
    token = token.strip()
    if not re.fullmatch(r"[!-~]+", token):
        raise ValueError("invalid Discord bot token")
    ready = 0.0

    def call(method: str, path: str, body: dict[str, object]) -> object:
        nonlocal ready
        # Refuse locally instead of sleeping, so the core can still shut down.
        if monotonic() < ready:
            raise OSError("Discord rate limit in effect")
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
            if response.status == 401:
                raise Denied("Discord rejected the bot token")
            if response.status == 403:
                raise Denied("Discord denied the bot access to the channel")
            if response.status == 404:
                raise Missing("Discord channel or message not found")
            if response.status == 429:
                delay = max(1, float(response.getheader("Retry-After", "5")))
                ready = monotonic() + delay
                raise OSError("Discord rate limit in effect")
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
    time_limit_seconds: int = DEFAULT_SECONDS
    budget_cents: int = DEFAULT_CENTS


class Discord:
    def __init__(
        self,
        engine: TaskEngine,
        owner: str,
        channel: str,
        repository: str,
        call: Call,
        cancel: Callable[[int], object] | None = None,
        *,
        time_limit_seconds: int = DEFAULT_SECONDS,
        budget_cents: int = DEFAULT_CENTS,
    ) -> None:
        self.engine = engine
        self.owner = TypeAdapter(ID).validate_python(owner)
        self.channel = TypeAdapter(ID).validate_python(channel)
        # Validate the limits at startup, before any command arrives.
        self.template = TaskRequest(
            repository=repository,
            prompt="template",
            time_limit_seconds=time_limit_seconds,
            budget_cents=budget_cents,
        )
        self.call = call
        self.cancel = cancel or engine.cancel
        self.prefix = f"discord:{owner}:{channel}:"
        self.path = f"/channels/{channel}/messages"
        self.bot = ""
        self.searched: dict[str, int] = {}
        self.nonce = uuid4().hex[:25]  # Discord's limit.
        self.marker = ""
        self.stop = Event()
        self.denied = False
        self.finished: set[str] = set()

    def run(self, stop: Event) -> None:
        self.stop = stop
        after = 0
        try:
            while not stop.is_set():
                try:
                    after = after or self.listen()
                    after = self.poll(after)
                except (Denied, Missing):
                    raise
                except OSError as error:
                    logging.warning("Discord poll failed, retrying: %s", error)
                if after:
                    try:
                        self.deliver()
                    except (Denied, Missing):
                        raise
                    except OSError as error:
                        logging.warning("Discord delivery failed, retrying: %s", error)
                stop.wait(5)
        except (Denied, Missing) as error:
            # Returning would stop the core and its running tasks with it.
            logging.error("Discord control is off until core restart: %s", error)
            stop.wait()

    def listen(self, note: str = "") -> int:
        """Only messages after this marker are commands."""
        limits = self.template
        text = (
            f"Outpost listening · {limits.time_limit_seconds} seconds"
            f" / {limits.budget_cents} cents per task{note}"
        )
        # If the first response is lost, a retry must return the marker the owner
        # already sees. A second one would skip commands sent between them.
        self.marker = self.marker or self._post(text, nonce=self.nonce)
        # Without Read Message History a page is empty, but one message is denied.
        self.call("GET", f"{self.path}/{self.marker}", {})
        return int(self.marker)

    def _page(self, cursor: str) -> list[Message]:
        try:
            page = TypeAdapter(list[Message]).validate_python(
                self.call("GET", f"{self.path}?limit=100{cursor}", {})
            )
        except ValueError:
            raise OSError("invalid Discord message page") from None
        return sorted(page, key=lambda m: int(m.id))

    def poll(self, after: int) -> int:
        # On a failed write the caller retains its cursor. Still scan for
        # cancellations, including those beyond the first page of retries. Do not
        # repeat messages that a previous attempt finished.
        failure = None
        while True:
            page = self._page(f"&after={after}")
            before = after
            for message in page:
                if self.stop.is_set():
                    return after
                if int(message.id) <= after or message.channel_id != self.channel:
                    continue
                try:
                    if message.id not in self.finished and self._handle(message):
                        self.finished.add(message.id)
                except OSError as error:
                    # Cancellations need no Discord access, so finish them first.
                    self.denied = isinstance(error, Denied)
                    failure = error
                after = int(message.id)
            if failure is None:
                self.finished.clear()
                return after
            if len(page) < 100 or before == after:
                raise failure

    def _handle(self, m: Message) -> bool:
        """Return False when an earlier start may still be waiting for a retry."""
        if m.author.id != self.owner or m.author.bot or m.webhook_id is not None:
            return True
        cancel = re.fullmatch(r"!cancel ([1-9][0-9]{0,19})", m.content)
        prompt = m.content[7:].strip() if m.content.startswith("!start ") else ""
        original = (
            m.type == 0 and m.edited_timestamp is None and m.message_reference is None
        )
        if original and cancel:
            return self._cancel(cancel[1], m.id)
        elif original and 0 < len(prompt) <= 1500:
            self._start(m.id, prompt)
        elif not m.content:
            logging.warning(
                "Discord message %s has no text. Send commands as text, not files,"
                " or check Message Content Intent",
                m.id,
            )
        else:
            logging.warning("Discord message %s is not a valid command", m.id)
        return True

    def _cancel(self, start: str, event: str) -> bool:
        routes = self.engine.inbox.routes(f"{self.prefix}{start}:")
        if not routes or int(start) >= int(event):
            logging.warning("Discord message %s names no earlier request", event)
            return False
        for number, _ in routes:
            try:
                self.cancel(number)
            except TaskConflict:
                logging.warning(
                    "Discord message %s cannot cancel task %d", event, number
                )
        return True

    def _post(self, content: str, *, notify: bool = False, **body: object) -> str:
        if self.denied:
            raise Denied("Discord denied the bot access to the channel")
        body |= {"content": content, "enforce_nonce": True}
        # Only the configured owner can ever be mentioned.
        users = {"users": [self.owner]} if notify else {}
        body["allowed_mentions"] = {"parse": [], **users}
        try:
            receipt = Written.model_validate(self.call("POST", self.path, body))
        except ValueError:
            raise OSError("invalid Discord receipt") from None
        if receipt.content != content:
            raise OSError("unexpected Discord response")
        if receipt.channel_id != self.channel:
            raise OSError("unexpected Discord channel")
        return receipt.id

    def _start(self, start: str, prompt: str) -> None:
        prefix = f"{self.prefix}{start}:"
        if self.engine.inbox.routes(prefix):
            return
        try:
            request = TaskRequest.model_validate(
                self.template.model_copy(update={"prompt": prompt})
            )
        except ValueError:
            logging.warning("Discord message %s is not a valid command", start)
            return
        receipt = self._post(f"Request {start} · !cancel {start}", nonce=start)
        self.engine.submit(request, origin=prefix + receipt, unique_prefix=prefix)

    def _posted(self, item: str, receipt: str, content: str) -> bool:
        """Search the channel for this reply. Discord forgets nonces in minutes."""
        if not self.bot:
            try:
                self.bot = Author.model_validate(self.call("GET", "/users/@me", {})).id
            except ValueError:
                raise OSError("invalid Discord bot user") from None
        before = self.searched.get(item)
        readable = False
        while not self.stop.is_set():
            cursor = f"&before={before}" if before is not None else ""
            page = self._page(cursor)
            if not page:
                break
            readable |= any(m.channel_id == self.channel for m in page)
            if any(
                int(m.id) > int(receipt)
                and m.channel_id == self.channel
                and m.webhook_id is None
                and m.author.id == self.bot
                and m.content == content
                for m in page
            ):
                return True
            oldest = int(page[0].id)
            if len(page) < 100 or oldest <= int(receipt):
                break
            if before is not None and oldest >= before:
                raise OSError("Discord history cursor did not advance")
            # Walk backward so newer messages cannot hide an older result.
            before = self.searched[item] = oldest
        if not readable and self.marker and not self.stop.is_set():
            self._check_history(receipt)
        return False

    def _check_history(self, receipt: str) -> None:
        # A list can be empty when Read Message History was revoked.
        try:
            self.call("GET", f"{self.path}/{self.marker}", {})
        except Missing:
            if self.stop.is_set():
                return
            try:
                self.call("GET", f"{self.path}/{receipt}", {})
            except Missing:
                if self.stop.is_set():
                    return
                # Both messages may have been deleted. A quiet probe separates
                # an empty readable channel from lost access before notifying.
                nonce = ("read-" + self.marker)[:25]
                self.marker = self._post(
                    "Outpost · checking message history", nonce=nonce
                )
                if not self.stop.is_set():
                    self.call("GET", f"{self.path}/{self.marker}", {})

    def _reply(self, origin: str, item: Outcome) -> bool:
        """Send one new message, because Discord documents no alert for edits."""
        start, receipt = origin.split(":")[-2:]
        if item.state == State.SUCCEEDED:
            reason = f"draft ready: {item.draft_url}"
        elif item.refusal:
            reason = f"could not start: {item.refusal}"
        else:
            reason = REASONS[item.state]
        content = f"<@{self.owner}> Request {start} · {reason}"
        if self._posted(item.id, receipt, content):
            return True
        if self.stop.is_set():
            return False
        # An ambiguous POST may insert a newer result. Start the next scan fresh.
        self.searched.pop(item.id, None)
        self._post(
            content,
            notify=True,
            nonce=item.id[:25],
            # The result still arrives if the owner deleted the receipt.
            message_reference={"message_id": receipt, "fail_if_not_exists": False},
            flags=SUPPRESS_EMBEDS,  # A preview would show text from the worker.
        )
        return True

    def deliver(self) -> None:
        failure = None
        inbox = self.engine.inbox
        for number, origin in inbox.routes(self.prefix, pending_only=True):
            item = inbox.outcome(number, origin)
            if self.stop.is_set():
                return
            if not item:
                continue
            try:
                if not self._reply(origin, item):
                    return
            except (Denied, Missing):
                raise
            except OSError as error:
                failure = error
            else:
                inbox.ack(number, origin, item.id)
                self.searched.pop(item.id, None)
        if failure:
            raise failure
