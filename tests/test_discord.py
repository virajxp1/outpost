from pathlib import Path

import pytest
from support import accept
from test_core_api import wired
from test_publication import Remote
from test_repositories import REPO

from outpost.features.tasks import TaskEngine, TaskNotFound
from outpost.kernel.tasks import State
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
    ]
    bot.poll(33)
    assert engine.get(1).state == State.QUEUED
    feed.messages = [cancel, cancel]
    bot.poll(33)
    assert engine.get(1).state == State.CANCELLED
    assert len(engine.history(1)) == 2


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

    def missing(method: str, path: str, body: dict[str, object]) -> object:
        raise FileNotFoundError

    Discord(engine, "11", "22", REPO, missing).deliver()
    assert not engine.get(1).delivered

    def stale(method: str, path: str, body: dict[str, object]) -> object:
        return {"id": "55", "channel_id": "22", "content": "unchanged"}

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


# DISCORD-1
def test_auth(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from outpost.surfaces import discord

    class Denied:
        status = 401

    class Connection:
        def __init__(self, host: str, timeout: int) -> None:
            assert host == "discord.com"

        def request(
            self, method: str, path: str, data: bytes | None, headers: dict[str, str]
        ) -> None:
            assert headers["Authorization"] == "Bot synthetic"

        def getresponse(self) -> Denied:
            return Denied()

        def close(self) -> None:
            pass

    monkeypatch.setattr(discord, "HTTPSConnection", Connection)
    engine = TaskEngine(tmp_path / "db")
    with pytest.raises(PermissionError):
        Discord(engine, "11", "22", REPO, discord.transport("synthetic")).poll(30)
    with pytest.raises(TaskNotFound):
        engine.get(1)


# DISCORD-2
def test_session(tmp_path: Path) -> None:
    from threading import Event

    engine = TaskEngine(tmp_path / "db")
    feed = Feed()
    stop = Event()

    def call(method: str, path: str, body: dict[str, object]) -> object:
        if method == "GET":
            assert "after=55" in path
            stop.set()
            return [event(mid="56"), event()]
        return feed.call(method, path, body)

    Discord(engine, "11", "22", REPO, call).run(stop)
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


# DISCORD-3
@pytest.mark.usefixtures("validation_cli")
@pytest.mark.parametrize("malformed", [False, True])
def test_independent_edits(tmp_path: Path, malformed: bool) -> None:
    from support import core

    from outpost.kernel.tasks import Signal

    engine = core(tmp_path / "db", 1)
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
    with pytest.raises(OSError):
        bot.deliver()
    assert not engine.get(1).delivered
    assert engine.get(2).delivered
