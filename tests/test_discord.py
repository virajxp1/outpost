from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest
from pydantic import SecretStr
from support import accept
from support import core as support_core
from support_live import script
from test_core_api import wired
from test_listeners import identity
from test_private_access import private_access
from test_publication import Remote
from test_repositories import POLICY, REPO, Fixture
from test_runner import Fake

from outpost.features.tasks import TaskEngine, TaskNotFound
from outpost.kernel.tasks import Signal, State, TaskConflict
from outpost.service import run_core
from outpost.surfaces import discord
from outpost.surfaces.discord import Discord


class Feed:
    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []
        self.sent: list[tuple[str, str, dict[str, object]]] = []
        self.fail = False

    def call(self, method: str, path: str, body: dict[str, object]) -> object:
        assert path.startswith("/channels/22/messages")
        if method == "GET":
            return self.messages
        assert body["allowed_mentions"] == {"parse": []}
        assert "@" not in str(body)
        self.sent.append((method, path, body))
        if self.fail:
            raise OSError
        return {"id": "55", "channel_id": "22", "content": body["content"]}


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
    # The owner sees the outcome on the receipt that offered the command.
    assert feed.sent[-1][:2] == ("PATCH", "/channels/22/messages/55")
    assert feed.sent[-1][2]["content"] == "Request 33 · cancelled"


# DISCORD-2
def test_cancel_without_receipt(tmp_path: Path) -> None:
    """A deleted receipt must not hold back the commands after it."""
    engine = TaskEngine(tmp_path / "db")
    feed = Feed()
    feed.messages = [event(), event("!cancel 33", mid="44")]

    def call(method: str, path: str, body: dict[str, object]) -> object:
        if method == "PATCH":
            raise discord.Missing
        return feed.call(method, path, body)

    assert Discord(engine, "11", "22", REPO, call).poll(30) == 44
    assert engine.get(1).state == State.CANCELLED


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

    # A deleted message never comes back. Another bot cannot edit it.
    for refusal in (discord.Missing, discord.Denied):
        missing = Mock(side_effect=refusal)
        orphan = Discord(engine, "11", "22", REPO, missing)
        orphan.deliver()
        orphan.deliver()
        assert missing.call_count == 1
        assert not engine.get(1).delivered

    for change in ({"content": "unchanged"}, {"id": "56"}, {"channel_id": "23"}):

        def stale(
            method: str,
            path: str,
            body: dict[str, object],
            change: dict[str, str] = change,
        ) -> object:
            reply = {"id": "55", "channel_id": "22", "content": body["content"]}
            return reply | change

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
    assert len(feed.sent) == 3
    assert feed.sent[-1] == feed.sent[-2]
    method, route, data = feed.sent[-1]
    assert (method, route) == ("PATCH", "/channels/22/messages/55")
    assert data["content"] == engine.get(1).draft_url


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
    assert [sent[0] for sent in feed.sent] == ["POST", "PATCH"]
    assert caplog.text.count("36 is not a valid") == 1


# DISCORD-3
@pytest.mark.usefixtures("validation_cli")
@pytest.mark.parametrize("malformed", [False, True])
def test_independent_edits(tmp_path: Path, malformed: bool) -> None:
    engine = support_core(tmp_path / "db", 1)
    feed = Feed()

    def call(method: str, path: str, body: dict[str, object]) -> object:
        if path.endswith("/55"):
            if malformed:
                return {}
            raise OSError("HTTP 400")
        if method == "POST" and body["nonce"] == "33":
            return feed.call(method, path, body)
        if method == "GET":
            return [event(), event(mid="34")]
        return {"id": "56", "channel_id": "22", "content": body["content"]}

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
        self.blips = {"GET": 1, "PATCH": 1}

    def call(self, method: str, path: str, body: dict[str, object]) -> object:
        if path == "/applications/@me":
            self.app |= body
            return self.app
        if path == "/channels/22":
            return self.channel
        # Fail once while waiting for commands and once while delivering.
        if self.blips.get(method) and not (method == "PATCH" and self.commands):
            self.blips[method] -= 1
            raise OSError("HTTP 503")
        if method == "GET" and "after=" not in path:
            assert path == f"/channels/22/messages/{self.log[-1]['id']}"
            return self.log[-1]
        mid = str(len(self.log) + 1)
        if method == "POST":
            self.log.append(event(str(body["content"]), "9", mid=mid))
            return self.log[-1]
        if method == "PATCH":
            message = next(m for m in self.log if path.endswith(f"/{m['id']}"))
            message["content"] = body["content"]
            return message
        if self.commands:
            text = self.commands.pop(0).format(self.started)
            self.started = mid
            self.log.append(event(text, mid=mid))
        after = int(path.split("after=")[1].split("&")[0])
        return [m for m in self.log if int(str(m["id"])) > after]


# DISCORD-5
@pytest.mark.usefixtures("validation_cli")
def test_live_check(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    check, server = script("check_discord"), Server()
    answers = iter(["y", "22"])
    monkeypatch.setattr(check, "transport", Mock(return_value=server.call))
    monkeypatch.setattr(check, "getpass", Mock(return_value="synthetic"))
    monkeypatch.setattr("builtins.input", Mock(side_effect=answers))
    monkeypatch.setattr(check, "sleep", Mock())
    check.main(["--live"])
    assert server.app["flags"] == 1 | 1 << 19
    printed = capsys.readouterr().out
    assert "client_id=9&scope=bot&permissions=68608" in printed
    assert "PASS" in printed and not any(server.blips.values())


# DISCORD-5
def test_live_check_needs_approval(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    check = script("check_discord")
    asked = Mock()
    monkeypatch.setattr(check, "getpass", asked)
    with pytest.raises(SystemExit) as stopped:
        check.main([])
    assert stopped.value.code == 2 and "--live" in capsys.readouterr().err
    asked.assert_not_called()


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
def test_live_check_refuses_mistyped_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    check, server = script("check_discord"), Server()
    server.app |= {"team": {}, "owner": {}, "flags": 1 << 18}
    monkeypatch.setattr(check, "transport", Mock(return_value=server.call))
    monkeypatch.setattr(check, "getpass", Mock(return_value="synthetic"))
    monkeypatch.setattr("builtins.input", Mock(return_value="my name"))
    with pytest.raises(SystemExit, match="FAIL Use the numeric"):
        check.main(["--live"])


# DISCORD-5
def test_live_check_names_manual_step(monkeypatch: pytest.MonkeyPatch) -> None:
    def call(method: str, path: str, body: dict[str, object]) -> object:
        if method == "PATCH":
            raise OSError("Discord HTTP 400")
        return {"id": "9", "owner": {"id": "11"}, "flags": 1}

    monkeypatch.setattr("builtins.input", Mock(return_value="y"))
    with pytest.raises(SystemExit, match="HTTP 400.*portal's Bot page"):
        script("check_discord").require_content(call)
