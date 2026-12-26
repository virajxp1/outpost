import json
from concurrent.futures import Future, ThreadPoolExecutor
from functools import partial
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest
from pydantic import SecretStr
from support import Clock, accept
from support import core as support_core
from support_live import script
from test_core_api import wired
from test_listeners import identity
from test_private_access import private_access
from test_publication import Remote
from test_repositories import POLICY, REPO, Fixture
from test_runner import Fake

from outpost.features.tasks import TaskEngine, TaskNotFound
from outpost.kernel.tasks import Signal, State, TaskConflict, TaskRequest
from outpost.service import run_core
from outpost.surfaces import discord
from outpost.surfaces.discord import Discord


class Feed:
    """The bound channel. Replies stay in its history, as they do in Discord."""

    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []
        self.sent: list[tuple[str, str, dict[str, object]]] = []
        self.replies: list[dict[str, object]] = []
        self.fail = False
        self.lose = False

    def call(self, method: str, path: str, body: dict[str, object]) -> object:
        if path == "/users/@me":
            return {"id": "9"}
        assert path.startswith("/channels/22/messages")
        if method == "GET":
            return self.messages + self.replies
        allowed: dict[str, object] = {"parse": []}
        if "message_reference" in body:
            allowed["users"] = ["11"]
            assert str(body["content"]).startswith("<@11> ") and body["flags"] == 4
        assert body["allowed_mentions"] == allowed
        assert "@" not in str(body["content"]).removeprefix("<@11>")
        self.sent.append((method, path, body))
        if self.fail:
            raise OSError
        if "message_reference" not in body:
            return {"id": "55", "channel_id": "22", "content": body["content"]}
        mid = str(60 + len(self.replies))
        reply = event(str(body["content"]), "9", mid=mid)
        self.replies.append(reply)
        if self.lose:
            raise OSError("lost response")
        return reply


def event(
    content: str = "!start test",
    author: str = "11",
    channel: str = "22",
    mid: str = "33",
) -> dict[str, object]:
    return dict(
        id=mid,
        channel_id=channel,
        author={"id": author},
        type=0,
        content=content,
        edited_timestamp=None,
    )


# DISCORD-1 DISCORD-2
def test_controls(tmp_path: Path) -> None:
    engine = TaskEngine(tmp_path / "db")
    feed = Feed()
    bot = Discord(engine, "11", "22", REPO, feed.call)
    feed.messages = [
        event(author="12"),
        event(channel="23", mid="34"),
        event("!start " + "x" * 1501, mid="35"),
        dict(event(mid="36"), webhook_id="1"),
        dict(event(mid="38"), author={"id": "11", "bot": True}),
        dict(event(mid="37"), edited_timestamp="now"),
        dict(event(mid="39"), type=19, message_reference={"message_id": "1"}),
        dict(event(mid="40"), type=19),
        dict(event(mid="41"), message_reference={"type": 1}),
    ]
    bot.poll(30)
    with pytest.raises(TaskNotFound):
        engine.get(1)
    feed.messages = [event(), event()]
    bot.poll(30)
    bot.poll(30)
    assert len(feed.sent) == 1
    assert engine.get(1).request.budget_cents == 10
    with pytest.raises(TaskNotFound):
        engine.get(2)
    cancel = event("!cancel 33", mid="44")
    feed.messages = [
        dict(cancel, channel_id="23"),
        dict(cancel, id="46", author={"id": "12"}),
        event("!cancel 34", mid="45"),
        event("!cancel 33", mid="32"),
        event("!cancel 33", mid="33"),
    ]
    bot.poll(31)
    assert engine.get(1).state == State.QUEUED
    feed.messages = [cancel, cancel]
    bot.poll(33)
    assert engine.get(1).state == State.CANCELLED
    assert len(engine.history(1)) == 2
    bot.deliver()
    assert feed.replies[0]["content"] == "<@11> Request 33 · cancelled"


# DISCORD-2
def test_configured_limits(tmp_path: Path) -> None:
    engine = TaskEngine(tmp_path / "db")
    feed = Feed()
    feed.messages = [event()]
    Discord(
        engine,
        "11",
        "22",
        REPO,
        feed.call,
        time_limit_seconds=1800,
        budget_cents=250,
    ).poll(30)
    request = engine.get(1).request
    assert (request.time_limit_seconds, request.budget_cents) == (1800, 250)
    with pytest.raises(ValueError):
        Discord(engine, "11", "22", REPO, feed.call, budget_cents=0)


# DISCORD-3
@pytest.mark.usefixtures("validation_cli")
def test_result(tmp_path: Path) -> None:
    path = tmp_path / "db"
    core, backend, owner = wired(path, Remote())
    engine = core.runner.engine
    feed = Feed()
    feed.messages = [event("!start @everyone <@11> route=23")]
    Discord(engine, "11", "22", REPO, feed.call).poll(30)
    core.runner.tick()
    accept(engine, 1, *backend.ready(engine))
    core.runner.tick()
    assert owner.get("/tasks/1/delivery").status_code == 404
    assert engine.get(1).draft_url
    Discord(engine, "11", "23", REPO, feed.call).deliver()
    Discord(engine, "12", "22", REPO, feed.call).deliver()
    assert not engine.get(1).delivered

    for change in ({"content": "unchanged"}, {"channel_id": "23"}):

        def stale(
            method: str,
            path: str,
            body: dict[str, object],
            change: dict[str, str] = change,
        ) -> object:
            if method == "GET":
                return feed.call(method, path, body)
            return {"id": "60", "channel_id": "22", "content": body["content"]} | change

        with pytest.raises(OSError):
            Discord(engine, "11", "22", REPO, stale).deliver()
        assert not engine.get(1).delivered
    feed.fail = True
    with pytest.raises(OSError):
        Discord(engine, "11", "22", REPO, feed.call).deliver()
    feed.fail = False
    bot = Discord(TaskEngine(path, create=False), "11", "22", REPO, feed.call)
    bot.deliver()
    bot.deliver()
    assert engine.get(1).delivered
    assert len(feed.sent) == 3 and len(feed.replies) == 1
    assert feed.sent[-1] == feed.sent[-2]
    method, route, data = feed.sent[-1]
    assert (method, route) == ("POST", "/channels/22/messages")
    assert data["message_reference"] == {
        "message_id": "55",
        "fail_if_not_exists": False,
    }
    url = engine.get(1).draft_url
    assert data["content"] == f"<@11> Request 33 · draft ready: {url}"
    assert data["enforce_nonce"] and data["nonce"] == bot_nonce(engine, 1)


def bot_nonce(engine: TaskEngine, number: int) -> str:
    return str(engine.get(number).delivery_id)[:25]


def finished(path: Path, feed: Feed) -> TaskEngine:
    """One started task that published its draft."""
    engine = support_core(path, 1, clock=Clock())
    feed.messages = [event()]
    Discord(engine, "11", "22", REPO, feed.call).poll(30)
    task = engine.claim()
    assert task and task.session_id
    engine.signal(1, task.session_id, Signal.READY)
    accept(engine, 1, task.session_id)
    engine.finish_publication(1, f"https://github.com/{REPO}/pull/1")
    return engine


# DISCORD-3
@pytest.mark.usefixtures("validation_cli")
def test_lost_reply_response_is_not_repeated(tmp_path: Path) -> None:
    """Discord forgets nonces within minutes, so a restart reads the history."""
    feed = Feed()
    engine = finished(tmp_path / "db", feed)
    feed.lose = True
    with pytest.raises(OSError):
        Discord(engine, "11", "22", REPO, feed.call).deliver()
    assert not engine.get(1).delivered
    feed.lose = False
    engine = TaskEngine(tmp_path / "db", create=False)
    Discord(engine, "11", "22", REPO, feed.call).deliver()
    assert engine.get(1).delivered and len(feed.replies) == 1


def history_page(
    path: str, history: list[dict[str, object]]
) -> list[dict[str, object]]:
    before = int(path.partition("before=")[2] or 10**20)
    return [m for m in reversed(history) if int(str(m["id"])) < before][:100]


# DISCORD-3
@pytest.mark.usefixtures("validation_cli")
def test_history_search(tmp_path: Path) -> None:
    """Read past the first page, and trust only this bot's own messages."""
    feed = Feed()
    engine = finished(tmp_path / "db", feed)
    text = f"<@11> Request 33 · draft ready: https://github.com/{REPO}/pull/1"
    copies = [event(text, "12", mid="57")]
    noise = [event("chat", "12", mid=str(mid)) for mid in range(58, 200)]
    history = [*copies, *noise]

    def call(method: str, path: str, body: dict[str, object]) -> object:
        if method != "GET" or "?" not in path:
            return feed.call(method, path, body)
        return history_page(path, history)

    history.insert(0, event(text, "9", mid="56"))
    Discord(engine, "11", "22", REPO, call).deliver()
    assert engine.get(1).delivered and not feed.replies


# DISCORD-3
@pytest.mark.usefixtures("validation_cli")
def test_history_search_resumes(tmp_path: Path) -> None:
    """A rate limit must not send every attempt back to the first page."""
    feed = Feed()
    engine = finished(tmp_path / "db", feed)
    history = [event("chat", "12", mid=str(mid)) for mid in range(56, 656)]
    reads = [0]

    def call(method: str, path: str, body: dict[str, object]) -> object:
        if method != "GET" or "?" not in path:
            return feed.call(method, path, body)
        reads[0] += 1
        if reads[0] % 3 == 0:
            raise OSError("Discord rate limit in effect")
        return history_page(path, history)

    bot = Discord(engine, "11", "22", REPO, call)
    for _ in range(3):
        with pytest.raises(OSError):
            bot.deliver()
    bot.deliver()
    assert engine.get(1).delivered and len(feed.replies) == 1


# DISCORD-3
@pytest.mark.usefixtures("validation_cli")
@pytest.mark.parametrize(
    "copy",
    [
        {"author": {"id": "12"}},
        {"channel_id": "23"},
        {"webhook_id": "8"},
        {"id": "54"},
    ],
)
def test_copied_reply_does_not_count(tmp_path: Path, copy: dict[str, object]) -> None:
    feed = Feed()
    engine = finished(tmp_path / "db", feed)
    text = f"<@11> Request 33 · draft ready: https://github.com/{REPO}/pull/1"
    feed.messages = [event(text, "9", mid="56") | copy]
    Discord(engine, "11", "22", REPO, feed.call).deliver()
    assert engine.get(1).delivered and len(feed.replies) == 1


# DISCORD-3 DISCORD-4
def test_no_result_post_when_history_access_is_lost(tmp_path: Path) -> None:
    engine = TaskEngine(tmp_path / "db")
    feed = Feed()
    can_read = True

    def call(method: str, path: str, body: dict[str, object]) -> object:
        if not can_read and method == "GET" and "messages" in path:
            if "?" in path:
                return []
            raise discord.Denied("history access denied")
        return feed.call(method, path, body)

    bot = Discord(engine, "11", "22", REPO, call)
    bot.listen()
    feed.messages = [event(mid="56")]
    bot.poll(55)
    engine.cancel(1)
    can_read = False
    with pytest.raises(discord.Denied, match="history access denied"):
        bot.deliver()
    assert not feed.replies and not engine.get(1).delivered


# DISCORD-3 DISCORD-4
@pytest.mark.parametrize("receipt_deleted", [False, True])
def test_deleted_marker_does_not_block_result(
    tmp_path: Path, receipt_deleted: bool
) -> None:
    engine = TaskEngine(tmp_path / "db")
    feed = Feed()
    marker_deleted = False

    def call(method: str, path: str, body: dict[str, object]) -> object:
        if (
            method == "GET"
            and marker_deleted
            and (path.endswith("/31") or (receipt_deleted and path.endswith("/55")))
        ):
            raise discord.Missing("message not found")
        if method == "POST" and str(body["content"]).startswith("Outpost listening"):
            return event(str(body["content"]), "9", mid="31")
        if method == "POST" and body["content"] == "Outpost · checking message history":
            assert body["allowed_mentions"] == {"parse": []}
            return event(str(body["content"]), "9", mid="57")
        return feed.call(method, path, body)

    bot = Discord(engine, "11", "22", REPO, call)
    bot.listen()
    feed.messages = [event()]
    bot.poll(31)
    engine.cancel(1)
    marker_deleted = True
    feed.messages.clear()
    bot.deliver()
    assert len(feed.replies) == 1 and engine.get(1).delivered


# DISCORD-6
@pytest.mark.usefixtures("validation_cli")
@pytest.mark.parametrize(
    ("state", "reason"),
    [
        (State.FAILED, "failed without a verified draft"),
        (State.EXPIRED, "stopped at its time or spending limit"),
        (State.LOST, "stopped after the core lost contact with its worker"),
        (State.CANCELLED, "cancelled"),
    ],
)
def test_other_outcomes(tmp_path: Path, state: State, reason: str) -> None:
    now = [1000.0]
    engine = support_core(tmp_path / "db", 1, clock=lambda: now[0])
    feed = Feed()
    feed.messages = [event("!start @everyone secret prompt")]
    bot = Discord(engine, "11", "22", REPO, feed.call)
    bot.poll(30)
    bot.deliver()
    task = engine.claim()
    assert task and task.session_id and not feed.replies
    engine.signal(1, task.session_id, Signal.READY)
    match state:
        case State.FAILED:
            engine.signal(1, task.session_id, Signal.FAILURE)
        case State.CANCELLED:
            engine.cancel(1)  # As the CLI does.
        case _:
            now[0] += 60 if state == State.LOST else 120
            engine.sweep()
    assert engine.get(1).state == state
    # A failure never appears as a draft in the owner API.
    assert engine.inbox.pending(1, str(engine.get(1).origin)) is None
    bot.deliver()
    bot.deliver()
    assert [reply["content"] for reply in feed.replies] == [
        f"<@11> Request 33 · {reason}"
    ]
    assert engine.get(1).delivered


# DISCORD-6
def test_refused_task_says_why(
    tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("outpost.app.TaskEngine", partial(TaskEngine, clock=clock))
    core, _, _ = wired(tmp_path / "db", Remote())
    feed = Feed()
    # The task was queued before the core was set to another repository.
    bot = Discord(core.runner.engine, "11", "22", "tester/other", feed.call)
    feed.messages = [event("!start secret prompt")]
    bot.poll(30)
    for _ in range(20):
        core.runner.tick()
        bot.deliver()
        clock.now += 1
    assert [reply["content"] for reply in feed.replies] == [
        "<@11> Request 33 · could not start: Repository is not the one this core serves"
    ]
    assert core.runner.engine.get(1).delivered


# DISCORD-6
def test_outcome_waits_for_the_next_start(tmp_path: Path) -> None:
    feed = Feed()
    feed.messages = [event()]
    engine = TaskEngine(tmp_path / "db")
    Discord(engine, "11", "22", REPO, feed.call).poll(30)
    engine.cancel(1)
    engine = TaskEngine(tmp_path / "db", create=False)
    Discord(engine, "11", "22", REPO, feed.call).deliver()
    assert engine.get(1).delivered and len(feed.replies) == 1


class Wire:
    """Replace the HTTPS connection and count the requests that reach it."""

    def __init__(self, status: int, **headers: str) -> None:
        self.status, self.headers = status, headers
        self.requests = 0

    def __call__(self, host: str, timeout: int) -> "Wire":
        assert host == "discord.com"
        return self

    def request(
        self, method: str, path: str, data: bytes | None, headers: dict[str, str]
    ) -> None:
        assert headers["Authorization"] == "Bot synthetic"
        assert path.startswith("/api/v10/channels/22/messages")
        self.requests += 1

    def getresponse(self) -> "Wire":
        return self

    def getheader(self, name: str, default: str) -> str:
        return self.headers.get(name.replace("-", "_"), default)

    def read(self) -> bytes:
        return b"[]"

    def close(self) -> None:
        pass


# DISCORD-1
@pytest.mark.parametrize("status", [401, 403])
def test_auth(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int) -> None:
    monkeypatch.setattr(discord, "HTTPSConnection", Wire(status))
    engine = TaskEngine(tmp_path / "db")
    with pytest.raises(discord.Denied):
        Discord(engine, "11", "22", REPO, discord.transport("synthetic")).poll(30)
    with pytest.raises(TaskNotFound):
        engine.get(1)


# DISCORD-1
@pytest.mark.parametrize("status", [302, 500])
def test_unexpected_status(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    wire = Wire(status)
    monkeypatch.setattr(discord, "HTTPSConnection", wire)
    with pytest.raises(OSError, match=str(status)):
        discord.transport("synthetic")("GET", "/channels/22/messages", {})
    assert wire.requests == 1


# DISCORD-4
def test_refused_connection_is_an_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    """The operating system may refuse a connection with PermissionError."""
    wire = Mock(return_value=Mock(request=Mock(side_effect=PermissionError)))
    monkeypatch.setattr(discord, "HTTPSConnection", wire)
    with pytest.raises(OSError) as refused:
        discord.transport("synthetic")("GET", "/channels/22/messages", {})
    assert not isinstance(refused.value, discord.Denied)


# DISCORD-4
def test_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    wire = Wire(429, Retry_After="65")
    monkeypatch.setattr(discord, "HTTPSConnection", wire)
    monkeypatch.setattr(discord, "monotonic", lambda: now[0])
    call = discord.transport("synthetic")
    # Neither call sleeps, so the core can still shut down.
    for _ in range(2):
        with pytest.raises(OSError, match="rate limit"):
            call("GET", "/channels/22/messages", {})
    assert wire.requests == 1
    wire.status = 200
    now[0] += 65
    assert call("GET", "/channels/22/messages", {}) == []


class Ticks(Event):
    """Stop after a fixed number of waits, without waiting."""

    def __init__(self, count: int) -> None:
        super().__init__()
        self.left = count

    def wait(self, timeout: float | None = None) -> bool:
        self.left -= 1
        if self.left <= 0 or timeout is None:
            self.set()
        return self.is_set()


# DISCORD-4
def test_start_during_outage(tmp_path: Path) -> None:
    engine = TaskEngine(tmp_path / "db")
    feed = Feed()
    feed.fail = True

    class Recovering(Ticks):
        def wait(self, timeout: float | None = None) -> bool:
            feed.fail = False
            feed.messages = [event(mid="56")]
            return super().wait(timeout)

    Discord(engine, "11", "22", REPO, feed.call).run(Recovering(2))
    assert engine.get(1).origin == "discord:11:22:56:55"


# DISCORD-2
def test_lost_marker_response(tmp_path: Path) -> None:
    """Commands sent after the marker the owner sees must still count."""
    engine = TaskEngine(tmp_path / "db")
    feed = Feed()
    markers: dict[object, str] = {}
    lost = [True]

    def call(method: str, path: str, body: dict[str, object]) -> object:
        if path.endswith("/messages/55"):
            return {}
        if method == "GET":
            after = int(path.split("after=")[1].split("&")[0])
            return [event(mid="56")] if after < 56 else []
        if "listening" not in str(body["content"]):
            return feed.call(method, path, body)
        assert body["enforce_nonce"] and 0 < len(str(body["nonce"])) <= 25
        mid = markers.setdefault(body["nonce"], "57" if markers else "55")
        if lost:
            lost.pop()
            raise OSError
        return {"id": mid, "channel_id": "22", "content": body["content"]}

    Discord(engine, "11", "22", REPO, call).run(Ticks(2))
    assert engine.get(1).origin == "discord:11:22:56:55"


# DISCORD-4
def test_unreadable_history_is_a_denial(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Discord returns an empty page, not an error, without that permission."""
    feed = Feed()

    def call(method: str, path: str, body: dict[str, object]) -> object:
        if path.endswith("/messages/55"):
            raise discord.Denied
        return feed.call(method, path, body)

    stop = Ticks(100)
    Discord(TaskEngine(tmp_path / "db"), "11", "22", REPO, call).run(stop)
    assert "Discord control is off" in caplog.text and stop.left == 99


# DISCORD-4
@pytest.mark.parametrize("token", ["", " ", "two words", "t\u00f6ken", "a\nb"])
def test_malformed_token(monkeypatch: pytest.MonkeyPatch, token: str) -> None:
    with pytest.raises(ValueError, match="bot token"):
        discord.transport(token)
    monkeypatch.setattr(discord, "HTTPSConnection", Wire(200))
    call = discord.transport("synthetic\n")  # Files often end in a newline.
    assert call("GET", "/channels/22/messages", {}) == []


# DISCORD-2
def test_confirmed_marker_is_not_repeated(tmp_path: Path) -> None:
    """An outage can outlast the few minutes in which Discord checks nonces."""
    feed = Feed()
    reads = Mock(side_effect=[OSError, {}])

    def call(method: str, path: str, body: dict[str, object]) -> object:
        return reads() if path.endswith("/55") else feed.call(method, path, body)

    Discord(TaskEngine(tmp_path / "db"), "11", "22", REPO, call).run(Ticks(2))
    assert reads.call_count == 2 and len(feed.sent) == 1


# DISCORD-4
def test_stop_between_commands(tmp_path: Path) -> None:
    feed, stop = Feed(), Event()
    feed.messages = [event(mid=str(mid)) for mid in range(56, 60)]

    def call(method: str, path: str, body: dict[str, object]) -> object:
        if "Request" in str(body):
            stop.set()
        return feed.call(method, path, body)

    engine = TaskEngine(tmp_path / "db")
    Discord(engine, "11", "22", REPO, call).run(stop)
    assert engine.last_number() == 1


# DISCORD-2
def test_ignored_commands_are_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    feed = Feed()
    feed.messages = [
        event("", mid="33"),
        event("!start " + "secret" * 300, mid="34"),
        dict(event(mid="35"), edited_timestamp="now"),
        event("!start other", author="12", mid="36"),
        event("!start \ud83d", mid="37"),
    ]
    engine = TaskEngine(tmp_path / "db")
    assert Discord(engine, "11", "22", REPO, feed.call).poll(30) == 37
    assert not feed.sent and "37 is not a valid" in caplog.text
    assert "33 has no text. Send commands as text, not files" in caplog.text
    assert "34 is not a valid" in caplog.text and "35 is not a valid" in caplog.text
    assert "message 36" not in caplog.text and "secret" not in caplog.text


# DISCORD-2
def test_refused_cancellations_are_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    engine = TaskEngine(tmp_path / "db")
    feed = Feed()

    def refuse(number: int) -> None:
        raise TaskConflict

    feed.messages = [
        event(),
        event("!cancel 33", mid="44"),
        event("!cancel 34", mid="45"),
        event("!cancel 99", mid="46"),
    ]
    bot = Discord(engine, "11", "22", REPO, feed.call, refuse)
    assert bot.poll(30) == 46
    assert "44 cannot cancel task 1" in caplog.text
    assert "45 names no earlier request" in caplog.text
    assert "46 names no earlier request" in caplog.text
    assert engine.get(1).state == State.QUEUED


# DISCORD-4
@pytest.mark.parametrize("failure", [discord.Denied, discord.Missing])
def test_denial_keeps_core_running(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, failure: type[OSError]
) -> None:
    """Returning would stop the core, which shares its stop event."""
    calls: list[str] = []

    def denied(method: str, path: str, body: dict[str, object]) -> object:
        calls.append(method)
        raise failure

    stop = Ticks(100)
    Discord(TaskEngine(tmp_path / "db"), "11", "22", REPO, denied).run(stop)
    assert calls == ["POST"] and stop.left == 99
    assert "Discord control is off" in caplog.text


# DISCORD-4
@pytest.mark.parametrize("failure", [discord.Denied, discord.Missing])
def test_denied_reply_stops_calls_and_keeps_result(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, failure: type[OSError]
) -> None:
    """Commands still work, but the first result is refused."""
    engine = TaskEngine(tmp_path / "db")
    for start in ("33", "34"):
        request = TaskRequest(
            repository=REPO, prompt="test", time_limit_seconds=60, budget_cents=1
        )
        engine.cancel(engine.submit(request, origin=f"discord:11:22:{start}:40").number)
    feed = Feed()
    replies: list[str] = []

    def call(method: str, path: str, body: dict[str, object]) -> object:
        if "message_reference" in body:
            replies.append(str(body["content"]))
            raise failure("reply refused")
        return feed.call(method, path, body)

    stop = Ticks(100)
    Discord(engine, "11", "22", REPO, call).run(stop)
    assert len(replies) == 1 and stop.left == 99
    assert "Discord control is off until core restart: reply refused" in caplog.text
    assert not engine.get(1).delivered and not engine.get(2).delivered


# DISCORD-4
@pytest.mark.usefixtures("validation_cli")
def test_core_serves_discord(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    support_core(tmp_path / "db", 1)
    cert, key, _ = identity(tmp_path)
    feed, cancelled, stop = Feed(), Event(), Event()
    feed.messages = [event(mid="56"), event("!cancel 56", mid="57")]
    access, _ = private_access()
    revoke = Mock()
    monkeypatch.setattr(access, "revoke_task", revoke)

    def call(method: str, path: str, body: dict[str, object]) -> object:
        if "cancelled" in str(body):
            cancelled.set()
        return feed.call(method, path, body)

    def connect(token: str) -> discord.Call:
        assert token == "synthetic"
        return call

    monkeypatch.setattr("outpost.service.transport", connect)
    started = Future[tuple[int, int]]()
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(
            run_core,
            tmp_path / "db",
            SecretStr("synthetic-owner-secret-" + "x" * 32),
            POLICY,
            Fixture().app(),
            Fake(),
            {},
            address="127.0.0.1",
            cert=cert,
            key=key,
            stop=stop,
            owner_port=0,
            worker_port=0,
            started=started,
            access=access,
            discord=discord.DiscordConfig(
                "11", "22", SecretStr("synthetic"), budget_cents=25
            ),
        )
        try:
            started.result(timeout=10)
            assert cancelled.wait(10)
        finally:
            stop.set()
            future.result(timeout=20)
    task = TaskEngine(tmp_path / "db", create=False).get(1)
    assert task.origin == "discord:11:22:56:55" and task.request.budget_cents == 25
    assert task.state == State.CANCELLED
    revoke.assert_called_once_with(1)


# DISCORD-2
def test_session(tmp_path: Path) -> None:
    engine = TaskEngine(tmp_path / "db")
    feed = Feed()

    def call(method: str, path: str, body: dict[str, object]) -> object:
        if path.endswith("/messages/55"):
            return {}
        if method == "GET":
            assert "after=55" in path
            return [event(mid="56"), event()]
        return feed.call(method, path, body)

    Discord(engine, "11", "22", REPO, call).run(Ticks(1))
    assert engine.get(1).origin == "discord:11:22:56:55"
    with pytest.raises(TaskNotFound):
        engine.get(2)


# DISCORD-2
def test_racing_receipts(tmp_path: Path) -> None:
    engine = TaskEngine(tmp_path / "db")
    feed = Feed()
    feed.messages = [event()]

    def race(method: str, path: str, body: dict[str, object]) -> object:
        if method == "GET":
            return feed.messages
        Discord(engine, "11", "22", REPO, feed.call).poll(30)
        return {"id": "66", "channel_id": "22", "content": body["content"]}

    Discord(engine, "11", "22", REPO, race).poll(30)
    assert engine.get(1).origin == "discord:11:22:33:55"
    with pytest.raises(TaskNotFound):
        engine.get(2)


# DISCORD-2
def test_lost_receipt_response(tmp_path: Path) -> None:
    engine = TaskEngine(tmp_path / "db")
    feed = Feed()
    feed.messages = [event()]
    bot = Discord(engine, "11", "22", REPO, feed.call)
    feed.fail = True
    with pytest.raises(OSError):
        bot.poll(30)
    feed.fail = False
    bot.poll(30)
    # Discord returns the first receipt again for a repeated enforced nonce.
    assert [(s[2]["nonce"], s[2]["enforce_nonce"]) for s in feed.sent] == [
        ("33", True),
        ("33", True),
    ]
    assert engine.last_number() == 1


# DISCORD-2
def test_cancel_during_outage(tmp_path: Path) -> None:
    engine = TaskEngine(tmp_path / "db")
    feed = Feed()
    bot = Discord(engine, "11", "22", REPO, feed.call)
    feed.messages = [event()]
    bot.poll(30)
    feed.messages = [
        event(mid="34"),
        event("!cancel 33", mid="35"),
        event("!cancel 34", mid="36"),
    ]
    feed.fail = True
    with pytest.raises(OSError):
        bot.poll(33)
    assert engine.get(1).state == State.CANCELLED
    feed.fail = False
    assert bot.poll(33) == 36
    assert engine.get(2).state == State.CANCELLED


# DISCORD-2 DISCORD-4
def test_cancel_after_denied_start(tmp_path: Path) -> None:
    engine = TaskEngine(tmp_path / "db")
    feed = Feed()
    bot = Discord(engine, "11", "22", REPO, feed.call)
    feed.messages = [event()]
    bot.poll(30)
    feed.messages = [
        event(mid="34"),
        event("!cancel 33", mid="35"),
        event(mid="36"),
    ]
    writes: list[str] = []

    def denied(method: str, path: str, body: dict[str, object]) -> object:
        if method == "GET":
            return feed.messages
        writes.append(method)
        raise discord.Denied

    bot.call = denied
    with pytest.raises(discord.Denied):
        bot.poll(33)
    assert engine.get(1).state == State.CANCELLED
    assert writes == ["POST"]


# DISCORD-2
def test_failed_receipt_repeats_nothing_else(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    engine = TaskEngine(tmp_path / "db")
    feed = Feed()
    bot = Discord(engine, "11", "22", REPO, feed.call)
    feed.messages = [event()]
    bot.poll(30)
    feed.messages = [
        event(mid="34"),
        event("!cancel 33", mid="35"),
        event("hello", mid="36"),
    ]

    def call(method: str, path: str, body: dict[str, object]) -> object:
        if method == "POST":
            raise OSError
        return feed.call(method, path, body)

    bot.call = call
    for _ in range(3):
        with pytest.raises(OSError):
            bot.poll(33)
    assert len(feed.sent) == 1 and engine.get(1).state == State.CANCELLED
    assert caplog.text.count("36 is not a valid") == 1


# DISCORD-3
@pytest.mark.usefixtures("validation_cli")
@pytest.mark.parametrize("malformed", [False, True])
def test_independent_replies(tmp_path: Path, malformed: bool) -> None:
    engine = support_core(tmp_path / "db", 1)
    feed = Feed()

    def call(method: str, path: str, body: dict[str, object]) -> object:
        if "Request 33 · draft" in str(body):
            if malformed:
                return {}
            raise OSError("HTTP 400")
        return feed.call(method, path, body)

    feed.messages = [event(), event(mid="34")]
    bot = Discord(engine, "11", "22", REPO, call)
    bot.poll(30)
    for number in (1, 2):
        task = engine.claim()
        assert task and task.session_id
        engine.signal(number, task.session_id, Signal.READY)
        accept(engine, number, task.session_id)
        engine.finish_publication(number, f"https://github.com/{REPO}/pull/{number}")
    bot.stop.set()
    bot.deliver()  # The core is stopping, so leave both for the next start.
    assert not engine.get(2).delivered
    bot.stop.clear()
    with pytest.raises(OSError):
        bot.deliver()
    assert not engine.get(1).delivered
    assert engine.get(2).delivered


class Server:
    """A private channel whose owner answers each prompt of the live check."""

    def __init__(self) -> None:
        self.app: dict[str, object] = {"id": "9", "owner": {"id": "11"}, "flags": 1}
        self.hidden = {"id": "7", "type": 0, "allow": "0", "deny": "1024"}
        self.channel: dict[str, object] = {
            "id": "22",
            "type": 0,
            "guild_id": "7",
            "permission_overwrites": [self.hidden],
        }
        # An earlier run left its draft behind.
        self.log = [event("https://github.com/org/repo/pull/1", "9", mid="1")]
        self.commands = ["!start first", "!cancel {}", "!start second"]
        self.started = ""
        self.blips = {"GET": 1, "POST": 1}

    def call(self, method: str, path: str, body: dict[str, object]) -> object:
        if path == "/applications/@me":
            self.app |= body
            return self.app
        if path == "/channels/22":
            return self.channel
        if path == "/users/@me":
            return {"id": "9"}
        # Fail once while waiting for commands and once while delivering.
        if self.blips.get(method) and not (method == "POST" and self.commands):
            self.blips[method] -= 1
            raise OSError("HTTP 503")
        if method == "GET" and "?" not in path:
            return next(m for m in self.log if m["id"] == path.rpartition("/")[2])
        mid = str(len(self.log) + 1)
        if method == "POST":
            message = event(str(body["content"]), "9", mid=mid)
            if "message_reference" in body:
                message["message_reference"] = body["message_reference"]
            self.log.append(message)
            return message
        if "after=" not in path:
            return history_page(path, self.log)
        if self.commands:
            text = self.commands.pop(0).format(self.started)
            self.started = mid
            self.log.append(event(text, mid=mid))
        after = int(path.split("after=")[1].split("&")[0])
        return [m for m in reversed(self.log) if int(str(m["id"])) > after]


BOT_TOKEN = "synthetic-bot-token." + "x" * 40


def secret_folder(root: Path) -> Path:
    folder = root / "private"
    folder.mkdir(mode=0o700)
    (folder / "discord-token").touch(mode=0o600)
    (folder / "discord-token").write_text(BOT_TOKEN + "\n")
    return folder


# DISCORD-5
@pytest.mark.usefixtures("validation_cli")
@pytest.mark.parametrize("notified", ["y", "n"])
def test_live_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    notified: str,
) -> None:
    check, server = script("check_discord"), Server()
    connect = Mock(return_value=server.call)
    answers = iter(["y", "22", "", notified])

    def ask(prompt: str) -> str:
        # Discord shows no notification while its app is open.
        if "Lock" in prompt:
            assert not any("draft ready" in str(m["content"]) for m in server.log)
        return next(answers)

    monkeypatch.setattr(check, "transport", connect)
    monkeypatch.setattr("builtins.input", ask)
    monkeypatch.setattr(check, "sleep", Mock())
    folder = secret_folder(tmp_path)
    if notified == "n":
        with pytest.raises(SystemExit, match="notification settings"):
            check.main([str(folder), "--live"])
        return
    check.main([str(folder), "--live"])
    connect.assert_called_once_with(BOT_TOKEN)
    contents = [str(message["content"]) for message in server.log]
    assert sum("cancelled" in text for text in contents) == 1
    assert sum("draft ready" in text for text in contents) == 1
    assert server.app["flags"] == 1 | 1 << 19
    printed = capsys.readouterr().out
    assert "client_id=9&scope=bot&permissions=68608" in printed
    assert "PASS" in printed and not any(server.blips.values())
    assert printed.count("Simulated lost response") == 2
    assert BOT_TOKEN not in printed
    settings = json.loads(printed[printed.index("{") : printed.rindex("}") + 1])
    assert settings["owner"] == "11" and settings["channel"] == "22"


# DISCORD-5
def test_live_check_needs_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    check, connect = script("check_discord"), Mock()
    monkeypatch.setattr(check, "transport", connect)
    with pytest.raises(SystemExit) as stopped:
        check.main([str(secret_folder(tmp_path))])
    assert stopped.value.code == 2 and "--live" in capsys.readouterr().err
    connect.assert_not_called()


# DISCORD-5
def test_live_check_refuses_shared_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    check, connect = script("check_discord"), Mock()
    monkeypatch.setattr(check, "transport", connect)
    folder = secret_folder(tmp_path)
    (folder / "discord-token").chmod(0o640)
    with pytest.raises(SystemExit, match="chmod 600") as stopped:
        check.main([str(folder), "--live"])
    assert BOT_TOKEN not in str(stopped.value)
    connect.assert_not_called()


# DISCORD-5
@pytest.mark.parametrize("change", [{"deny": "0"}, {"id": "8"}])
def test_live_check_refuses_public_channel(change: dict[str, str]) -> None:
    server = Server()
    server.hidden |= change
    with pytest.raises(SystemExit, match="private"):
        script("check_discord").require_private(server.call, "22", ("9", "11"))


# DISCORD-5
def test_live_check_confirms_other_viewers(monkeypatch: pytest.MonkeyPatch) -> None:
    check, server = script("check_discord"), Server()
    bot = {"id": "9", "type": 1, "allow": "1024", "deny": "0"}
    server.channel["permission_overwrites"] = [server.hidden, bot]
    ask = Mock(return_value="n")
    monkeypatch.setattr("builtins.input", ask)
    check.require_private(server.call, "22", ("9", "11"))
    ask.assert_not_called()
    server.channel["permission_overwrites"] = [server.hidden, dict(bot, id="8")]
    with pytest.raises(SystemExit, match="everyone else"):
        check.require_private(server.call, "22", ("9", "11"))


# DISCORD-5
def test_live_check_refuses_mistyped_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    check, server = script("check_discord"), Server()
    server.app |= {"team": {}, "owner": {}, "flags": 1 << 18}
    monkeypatch.setattr(check, "transport", Mock(return_value=server.call))
    monkeypatch.setattr("builtins.input", Mock(return_value="my name"))
    with pytest.raises(SystemExit, match="FAIL Use the numeric"):
        check.main([str(secret_folder(tmp_path)), "--live"])


# DISCORD-5
def test_live_check_names_manual_step(monkeypatch: pytest.MonkeyPatch) -> None:
    def call(method: str, path: str, body: dict[str, object]) -> object:
        if method == "PATCH":
            raise OSError("Discord HTTP 400")
        return {"id": "9", "owner": {"id": "11"}, "flags": 1}

    monkeypatch.setattr("builtins.input", Mock(return_value="y"))
    with pytest.raises(SystemExit, match="HTTP 400.*portal's Bot page"):
        script("check_discord").require_content(call)
