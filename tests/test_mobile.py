"""PANEL-1 to PANEL-7 and INDEX-5 over real routes with a synthetic core."""

import asyncio
import re
from collections.abc import MutableMapping
from html.parser import HTMLParser
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Headers, Response
from pydantic import SecretStr
from support import Clock
from test_continuation import Review
from test_core_api import TASK, wired
from test_repositories import POLICY, REPO, Fixture
from test_runner import Fake

from outpost.app import Core
from outpost.features.access import (
    SERVE_HEADERS_INFO,
    JumpHost,
    JumpTarget,
    PrivateAccess,
)
from outpost.kernel.files import FILE_NAME, MAX_BYTES
from outpost.kernel.text import continuation_prompt, task_name
from outpost.surfaces import mobile
from outpost.surfaces.mobile import COOKIE, SESSION_SECONDS, STATIC

KEY = "a" * 32
ORIGIN = "https://core.example.ts.net"
FORM = {"Origin": ORIGIN, "Content-Type": "application/x-www-form-urlencoded"}
ID = "0123abcd-0000-4000-8000-00000000000{}"


def browser(core: Core) -> TestClient:
    return TestClient(core.owner, base_url=ORIGIN, follow_redirects=False)


def sign_in(client: TestClient, token: str = KEY, **headers: str) -> Response:
    return client.post(
        "/panel/sign-in", content="token=" + token, headers=FORM | headers
    )


def signed(core: Core) -> TestClient:
    client = browser(core)
    assert sign_in(client).status_code == 303
    client.headers["X-Outpost-CSRF"] = client.get("/panel/api/session").json()["csrf"]
    client.headers["Origin"] = ORIGIN
    return client


def write(n: int) -> dict[str, str]:
    return {"X-Outpost-Write": ID.format(n)}


@pytest.fixture
def core(tmp_path: Path) -> Core:
    return wired(tmp_path / "db", Review())[0]


# PANEL-1
def test_page_needs_session(core: Core) -> None:
    client = browser(core)
    for path in ("/", "/panel"):
        assert client.get(path).headers["location"] == "/panel/"
    assert client.get("/panel/").headers["location"] == "/panel/sign-in"
    assert client.get("/panel/sign-in").status_code == 200
    assert sign_in(client).headers["location"] == "/panel/"
    page = client.get("/panel/")
    assert page.status_code == 200 and "app.js" in page.text
    assert KEY not in page.text and client.cookies[COOKIE] not in page.text
    worker = TestClient(core.worker, headers={"Authorization": "Bearer " + KEY})
    for path in (
        "/",
        "/panel",
        "/panel/",
        "/panel/sign-in",
        "/panel/app.js",
        "/panel/api/tasks",
    ):
        assert worker.get(path).status_code == 404


# PANEL-2
def test_strict_policy(core: Core) -> None:
    client = signed(core)
    assets = [f"/panel/{path.name}" for path in STATIC.glob("*.[!h]*")]
    missing = ("/panel/none", "/panel/api/none", "/panel/api/writes/none")
    pages = ("/panel/", "/panel/sign-in", "/panel/api/tasks")
    for path in (*pages, *missing, *assets):
        headers = client.get(path).headers
        policy = headers["content-security-policy"]
        assert "default-src 'none'" in policy and "frame-ancestors 'none'" in policy
        assert "unsafe" not in policy and "http" not in policy and "*" not in policy
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["cache-control"] == "no-store"
        assert headers["cross-origin-resource-policy"] == "same-origin"
    refused = browser(core).get("/panel/api/tasks")
    assert refused.status_code == 401
    assert refused.headers["cache-control"] == "no-store"
    policy = client.get("/panel/").headers["content-security-policy"]
    assert "script-src 'self'" in policy
    assert "require-trusted-types-for 'script'" in policy
    assert "trusted-types 'none'" in policy
    assert client.get("/panel/secret.txt").status_code == 404


class Page(HTMLParser):
    """Refuse inline code and styles, and anything from another place."""

    script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.script = tag == "script"
        assert tag != "style"
        for name, value in attrs:
            assert name != "style" and not name.startswith("on")
            if name in ("src", "href", "action"):
                assert value and value.startswith("/panel/")
        assert not self.script or "src" in dict(attrs)

    def handle_endtag(self, tag: str) -> None:
        self.script = False

    def handle_data(self, data: str) -> None:
        assert not self.script


# PANEL-2 PANEL-8
def test_assets_are_local_and_inert() -> None:
    for path in STATIC.iterdir():
        text = path.read_text()
        for url in re.findall(r"https?://[^\s\"'`)]+", text):
            # The SVG namespace is a name, and draft links are checked against
            # GitHub's address. Neither is fetched.
            assert url.split("/")[2] in ("www.w3.org", "github.com"), url
        if path.suffix == ".html":
            Page().feed(text)
        if path.suffix == ".js":
            assert not re.search(
                r"innerHTML|outerHTML|insertAdjacent|document\.write|eval\(|"
                r"Function\(|srcdoc|localStorage|sessionStorage|indexedDB|"
                r"document\.cookie",
                text,
            )


# PANEL-9
def test_page_repeats_core_file_rules() -> None:
    script = (STATIC / "actions.js").read_text()
    assert f"const MAX_FILE = {MAX_BYTES}\n" in script
    assert f"/^{FILE_NAME}$/" in script


# PANEL-3 PANEL-11
def test_sign_in_cookie(core: Core) -> None:
    client = browser(core)
    reply = sign_in(client)
    cookie = reply.headers["set-cookie"]
    assert COOKIE.startswith("__Host-") and cookie.startswith(COOKIE + "=")
    assert {part.strip().lower() for part in cookie.split(";")[1:]} == {
        "secure",
        "httponly",
        "samesite=strict",
        "path=/",
        f"max-age={SESSION_SECONDS}",
    }
    assert KEY not in cookie and KEY not in reply.text
    assert client.get("/panel/api/tasks").status_code == 200


@pytest.mark.parametrize(
    ("token", "headers", "status"),
    [
        ("b" * 32, {}, 401),
        ("", {}, 401),
        ("%C3%A9" * 32, {}, 401),
        ("%FF", {}, 401),
        (f"{KEY}&token={KEY}", {}, 401),
        ("a" * 9000, {}, 413),
        (KEY, {"Origin": "https://evil.example"}, 403),
        (KEY, {"Origin": "null"}, 403),
        (KEY, {"Origin": ""}, 403),
        (KEY, {"Origin": "http://["}, 403),
    ],
)
def test_sign_in_refused(
    core: Core, token: str, headers: dict[str, str], status: int
) -> None:
    client = browser(core)
    reply = sign_in(client, token, **headers)
    assert reply.status_code == status and "set-cookie" not in reply.headers
    assert "b" * 32 not in reply.text
    assert client.get("/panel/api/tasks").status_code == 401


# PANEL-3 PANEL-11
def test_session_lifetime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock(1000)
    monkeypatch.setattr(mobile, "time", clock)
    remote = Fixture()

    def opened(key: str) -> Core:
        return Core(tmp_path / "db", SecretStr(key), POLICY, remote.app(), Fake(), {})

    client = signed(opened(KEY))
    session = client.cookies[COOKIE]

    def status(core: Core, value: str) -> int:
        headers = Headers({"Cookie": f"{COOKIE}={value}"}, encoding="utf-8")
        return browser(core).get("/panel/api/session", headers=headers).status_code

    restarted = opened(KEY)
    assert status(restarted, session) == 200
    assert status(opened("b" * 32), session) == 401
    expires, nonce, mark = session.split(".")
    for value in (
        "",
        "x",
        f"{int(expires) + 1}.{nonce}.{mark}",
        f"{expires}.{nonce}.{'0' * 64}",
        f"{expires}.{nonce}.é",
        f"{nonce}.{expires}.{mark}",
    ):
        assert status(restarted, value) == 401
    clock.now += SESSION_SECONDS - 1
    assert status(restarted, session) == 200
    clock.now += 1
    assert status(restarted, session) == 401


# PANEL-3 PANEL-11
def test_sign_out(core: Core) -> None:
    client = signed(core)
    foreign = {"Origin": "https://evil.example"}
    assert client.post("/panel/sign-out", headers=foreign).status_code == 403
    assert client.get("/panel/api/session").status_code == 200
    reply = client.post("/panel/sign-out")
    assert reply.status_code == 303 and "Max-Age=0" in reply.headers["set-cookie"]
    assert client.get("/panel/api/session").status_code == 401


class NoTransport:
    def open(self, target: JumpTarget) -> str:
        raise AssertionError(target)

    def close(self, connection: str) -> None:
        raise AssertionError(connection)

    def reclaim(self) -> None: ...


# PANEL-4
def test_private_access_needs_identity(tmp_path: Path) -> None:
    access = PrivateAccess("owner@example.org", JumpHost(lambda _: None, NoTransport()))
    core = Core(
        tmp_path / "db",
        SecretStr(KEY),
        POLICY,
        Fixture().app(),
        Fake(),
        {},
        access=access,
    )
    owner = {
        "Tailscale-User-Login": "owner@example.org",
        "Tailscale-Headers-Info": SERVE_HEADERS_INFO,
    }
    paths = ("/", "/panel/", "/panel/sign-in", "/panel/app.js", "/panel/api/tasks")

    def client(headers: dict[str, str]) -> TestClient:
        return TestClient(
            core.owner,
            base_url=ORIGIN,
            headers=headers,
            follow_redirects=False,
            client=("127.0.0.1", 1),
        )

    for headers in (
        {},
        owner | {"Tailscale-User-Login": "guest@example.org"},
        owner | {"Tailscale-Funnel-Request": "?1"},
    ):
        for path in paths:
            assert client(headers).get(path).status_code == 403
        assert sign_in(client(headers)).status_code == 403
    known = client(owner)
    assert known.get("/panel/api/tasks").status_code == 401
    assert sign_in(known).status_code == 303
    assert known.get("/panel/api/tasks").status_code == 200


# PANEL-5 PANEL-13
def test_adapter_routes(core: Core) -> None:
    client = signed(core)
    assert client.get("/panel/api/repositories").json() == {"repositories": [REPO]}
    assert client.get("/panel/api/spend/today").json()["limit_cents"] == 100
    standing = client.get("/panel/api/repositories/status").json()
    assert standing["paused"] is None and standing["stopped"] is False
    reply = client.post("/panel/api/tasks", json=TASK, headers=write(1))
    assert reply.status_code == 201 and reply.json() == {"number": 1}
    base = "/panel/api/tasks/1"
    assert client.get("/panel/api/tasks?before=2&limit=1").json()["tasks"][0]["number"]
    assert client.get(base + "/events?after=0").json()["events"][0]["state"] == "QUEUED"
    assert (
        client.put(base + "/files/a.csv", content=b"1", headers=write(2)).status_code
        == 201
    )
    assert client.get(base + "/files").json() == []
    assert client.get(base + "/activity").json()["entries"] == []
    assert client.get("/panel/api/tasks?limit=0").status_code == 422
    assert client.post(base + "/cancel", headers=write(3)).json()["state"] == (
        "CANCELLED"
    )
    for path in (
        "tasks/1",
        "tasks/1/delivery",
        "tasks/1/access/session",
        "tasks/1/sessions/x/access/y",
        "panel/",
        "panel/api/tasks",
        "tasks/01/events",
        "tasks/1/files/.x",
        "tasks/1/files/..%2F..%2Fevents",
        "/tasks",
    ):
        assert client.get("/panel/api/" + path).status_code == 404, path
    assert client.post(base + "/access", headers=write(4)).status_code == 404
    # A cookie never authorizes the bearer API, and a bearer never the panel.
    assert client.get("/tasks").status_code == 401
    bearer = {"Authorization": "Bearer " + KEY}
    assert browser(core).get("/panel/api/tasks", headers=bearer).status_code == 401


# PANEL-5
def test_worker_file_is_attachment(tmp_path: Path) -> None:
    core, backend, owner = wired(tmp_path / "db", Review())
    owner.post("/tasks", json=TASK)
    core.runner.tick()
    job, secret = backend.launches[0]
    worker = TestClient(core.worker)
    worker.headers["Authorization"] = "Bearer " + secret.get_secret_value()
    page = b"<script>alert(1)</script>"
    path = f"/tasks/1/{job.session_id}/files/page.html"
    assert worker.put(path, content=page).status_code == 201
    client = signed(core)
    assert client.get("/panel/api/tasks/1/files").json() == [
        {"name": "page.html", "size": len(page)}
    ]
    reply = client.get("/panel/api/tasks/1/files/page.html")
    assert reply.content == page
    assert reply.headers["content-type"] == "application/octet-stream"
    assert reply.headers["content-disposition"].startswith("attachment")
    assert "sandbox" in reply.headers["content-security-policy"]
    text = client.get("/panel/api/tasks/1/files/page.html/text")
    assert text.headers["content-type"].startswith("text/plain")
    assert "sandbox" in text.headers["content-security-policy"]


# PANEL-6
@pytest.mark.parametrize(
    "change",
    [
        {"X-Outpost-CSRF": ""},
        {"X-Outpost-CSRF": "0" * 64},
        {"X-Outpost-CSRF": "é"},
        {"Origin": "https://evil.example"},
        {"Origin": "https://core.example.ts.net:8443"},
        {"Origin": "https://core.example.ts.net.evil.example"},
        {"Origin": "null"},
        {"Origin": "http://["},
    ],
)
def test_forged_write_refused(core: Core, change: dict[str, str]) -> None:
    client = signed(core)
    headers = Headers(write(1) | change, encoding="utf-8")
    calls: list[tuple[str, dict[str, Any]]] = [
        ("tasks", {"json": TASK}),
        ("tasks/1/cancel", {}),
        ("tasks/1/extend", {"json": {"seconds": 1}}),
        ("tasks/1/continue", {"json": TASK | {"context": "x"}}),
    ]
    for path, body in calls:
        reply = client.post("/panel/api/" + path, headers=headers, **body)
        assert reply.status_code == 403
    reply = client.put("/panel/api/tasks/1/files/x", content=b"x", headers=headers)
    assert reply.status_code == 403
    assert core.runner.engine.last_number() == 0


# PANEL-6
def test_csrf_belongs_to_session(core: Core) -> None:
    first, second = signed(core), signed(core)
    second.headers["X-Outpost-CSRF"] = first.headers["X-Outpost-CSRF"]
    reply = second.post("/panel/api/tasks", json=TASK, headers=write(1))
    assert reply.status_code == 403
    del first.headers["Origin"]
    reply = first.post("/panel/api/tasks", json=TASK, headers=write(1))
    assert reply.status_code == 403


# PANEL-7 PANEL-10
def test_write_runs_once(core: Core) -> None:
    client = signed(core)
    assert client.get("/panel/api/writes/" + ID.format(1)).status_code == 404
    for _ in range(3):
        reply = client.post("/panel/api/tasks", json=TASK, headers=write(1))
        assert reply.status_code == 201 and reply.json() == {"number": 1}
    assert client.get("/panel/api/writes/" + ID.format(1)).json() == {
        "status": 201,
        "body": {"number": 1},
    }
    assert core.runner.engine.last_number() == 1
    other = TASK | {"prompt": "edited"}
    for path, body in (("tasks", other), ("tasks/1/continue", TASK)):
        reply = client.post("/panel/api/" + path, json=body, headers=write(1))
        assert reply.status_code == 409 and reply.json() == {"earlier": True}
    refused = client.post("/panel/api/tasks/9/cancel", headers=write(2))
    assert refused.status_code == 404
    assert client.get("/panel/api/writes/" + ID.format(2)).json()["status"] == 404
    for bad in ({}, {"X-Outpost-Write": "x"}):
        reply = client.post("/panel/api/tasks", json=TASK, headers=bad)
        assert reply.status_code == 400
    assert core.runner.engine.last_number() == 1


# PANEL-7 PANEL-10
def test_finished_writes_are_bounded(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mobile, "MAX_WRITES", 2)
    client = signed(core)
    for n in range(4):
        client.post("/panel/api/tasks/9/cancel", headers=write(n))
    known = [
        client.get("/panel/api/writes/" + ID.format(n)).status_code for n in range(4)
    ]
    assert known == [404, 404, 200, 200]


# PANEL-7 PANEL-10
def test_lost_reply_still_finishes(core: Core, monkeypatch: pytest.MonkeyPatch) -> None:
    """The phone leaves while the core still checks the repository."""
    engine = core.runner.engine
    client = signed(core)
    entered, release = Event(), Event()
    submit = engine.submit

    def slow(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        assert release.wait(10)
        return submit(*args, **kwargs)

    monkeypatch.setattr(engine, "submit", slow)
    body = core_request(client, TASK)

    async def scenario() -> None:
        gone = asyncio.Event()
        first = True

        async def receive() -> MutableMapping[str, Any]:
            nonlocal first
            if first:
                first = False
                return {"type": "http.request", "body": body[1], "more_body": False}
            await gone.wait()
            return {"type": "http.disconnect"}

        async def send(message: MutableMapping[str, Any]) -> None:
            raise OSError("The phone is gone")

        call = asyncio.create_task(core.owner(body[0], receive, send))
        assert await asyncio.to_thread(entered.wait, 10)
        gone.set()
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)
        state = await asyncio.to_thread(check, client, 1)
        assert state.status_code == 202
        # The same request joins the running one instead of starting another.
        again = await asyncio.to_thread(
            lambda: client.post("/panel/api/tasks", json=TASK, headers=write(1))
        )
        assert again.status_code == 202
        release.set()
        for _ in range(200):
            state = await asyncio.to_thread(check, client, 1)
            if state.status_code == 200:
                break
            await asyncio.sleep(0.02)
        assert state.json() == {"status": 201, "body": {"number": 1}}

    asyncio.run(scenario())
    assert engine.last_number() == 1


def check(client: TestClient, n: int) -> Response:
    return client.get("/panel/api/writes/" + ID.format(n))


def core_request(
    client: TestClient, task: dict[str, Any]
) -> tuple[dict[str, Any], bytes]:
    request = client.build_request(
        "POST", "/panel/api/tasks", json=task, headers=write(1)
    )
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": "/panel/api/tasks",
        "raw_path": b"/panel/api/tasks",
        "query_string": b"",
        "root_path": "",
        "headers": [(k.lower(), v) for k, v in request.headers.raw],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 1),
    }
    return scope, request.content


# INDEX-5
@pytest.mark.parametrize(
    ("prompt", "name"),
    [
        ("Fix the flaky test", "Fix the flaky test"),
        ("Fix it\nwith private detail", "Fix it"),
        ("  Fix\tthe \x1b[31mtest\x00  ", "Fix the test"),
        ("\x1b[31msk-abcdefgh12345\x1b[0m go", "<redacted> go"),
        ("KEY\x1b[31msk-abcdefgh12345", "KEY<redacted>"),
        ("KEY\x1b[31msk-ab\x1b[0mcdefgh12345", "KEY<redacted>"),
        ("KEY=\x1b[1msk-or-v1-abc\x1b[0mdef0123456789", "KEY=<redacted>"),
        ("KEY\u200bsk-ab\u200bcdefgh12345", "KEY<redacted>"),
        ("Update the risk-assessment page", "Update the risk-assessment page"),
        ("Fix \U0001f469\u200d\U0001f4bb risk-assessment", "Fix 👩💻 risk-assessment"),
        ("\U0001f469\u200dsk-ab\u200dcdefgh12345", "👩<redacted>"),
        ("\x1b[1mKEY\x1b[0msk-abcdefgh12345", "KEY<redacted>"),
        ("Fix\u202e the\u200b test\u2028hidden", "Fix the test"),
        ("Use sk-abcdefgh12345 now", "Use <redacted> now"),
        ("Use sk-abcd\u200befgh12345 now", "Use <redacted> now"),
        ("x\u200bghp_abcdefgh12345", "x<redacted>"),
        ("<img src=x onerror=alert(1)>", "<img src=x onerror=alert(1)>"),
        ("a" * 60, "a" * 60),
        ("a" * 61, "a" * 59 + "…"),
        ("word " * 30, ("word " * 11 + "word…")),
        ("\u200b\u202e", None),
        ("---\nFix it", None),
    ],
)
def test_task_name(prompt: str, name: str | None) -> None:
    assert task_name(prompt) == name
    for context in (
        "Earlier\nnotes",
        "a\n\nNew request:\nold",
        "a\n\nNew request:",
        "\nNew request:\nold",
    ):
        combined = continuation_prompt(context, prompt)
        assert task_name(combined, continued=True) == name


# INDEX-5
def test_name_stays_with_owner(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    core, backend, owner = wired(tmp_path / "db", Review())
    prompt = "Rename the walrus helper\nand keep the rest"
    assert owner.post("/tasks", json=TASK | {"prompt": prompt}).status_code == 201
    row = owner.get("/tasks").json()["tasks"][0]
    assert row["name"] == "Rename the walrus helper"
    core.runner.tick()
    job, secret = backend.launches[0]
    worker = TestClient(core.worker)
    worker.headers["Authorization"] = "Bearer " + secret.get_secret_value()
    replies = [
        owner.get("/tasks/1"),
        owner.get("/tasks/1/events"),
        worker.post(f"/tasks/1/{job.session_id}/ready"),
        worker.post(f"/tasks/1/{job.session_id}/log", content=b"walrus"),
        owner.get("/tasks/1/events"),
    ]
    assert all(reply.is_success for reply in replies)
    for text in (*(reply.text for reply in replies), repr(job), caplog.text):
        assert "walrus" not in text
    assert "rest" not in owner.get("/tasks").text
