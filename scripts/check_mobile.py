"""Drive the owner panel in a phone-sized browser against a synthetic core.

Everything stays on this computer: the core, its fake GitHub and the browser.
TLS stands in for the private Tailscale route, because the sign-in cookie needs
HTTPS. Add --shots DIRECTORY to keep screenshots, or --browser webkit to use
the engine of an iPhone.
"""

import argparse
import json
import logging
import os
import re
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from socket import SO_REUSEADDR, SOL_SOCKET, socket
from tempfile import TemporaryDirectory
from threading import Lock, Thread
from time import monotonic, sleep, time

from fastapi.testclient import TestClient
from playwright.sync_api import Error, expect, sync_playwright
from pydantic import SecretStr
from uvicorn import Config, Server

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))

from support import Clock, accept, core_clock, example_bundle
from support_validation import _CLI
from test_continuation import Review
from test_listeners import identity
from test_repositories import POLICY, REPO
from test_runner import Fake

from outpost.app import Core
from outpost.features.owner_check import Status
from outpost.kernel.tasks import State

STARTING = Lock()
KEY = "synthetic-owner-token-0123456789"
PHONE = {"width": 390, "height": 844}
DESKTOP = {"width": 1280, "height": 740}
DIFF = """--- a/src/billing/checkout.py
+++ b/src/billing/checkout.py
@@ -41,7 +41,8 @@
 def charge(cart, client):
-    reply = client.post("/charge", cart)
-    sleep(1)
+    reply = client.post("/charge", cart, timeout=30)
+    wait_until(reply.settled, seconds=5)
+    log.info("charged %s", cart.id)
     return reply.total
--- old comment
"""
EDIT = {
    "kind": "edit",
    "path": "src/billing/checkout.py",
    "added": 3,
    "removed": 3,
    "diff": DIFF,
    "truncated": False,
}
TEST = {
    "kind": "test",
    "command": "sh test.sh",
    "passed": True,
    "output": "PASS",
    "truncated": False,
}
ATTACK = "<img src=/x onerror=window.hacked=1><script>window.hacked=1</script>"
LINK = "https://evil.example/ [x](javascript:window.hacked=1)"
LABELS = {state: state.capitalize() for state in State} | {State.RUNNING: "Working"}
BUTTONS = {
    "cancel": "Cancel",
    "extend": "Extend time",
    "continue": "Continue",
    "open_draft": "Open draft",
}


class Site:
    """One synthetic core on a fixed port that can stop and start again."""

    def __init__(self, root, port=0):
        root.mkdir()
        self.path = root / "db"
        self.cert, self.key, _ = identity(root)
        self.remote = Review()
        self.backend = Fake()
        self.status = Status(None, None)
        self.clock = Clock(time())
        self.port = port
        self.start()

    def start(self):
        app = self.remote.app()
        # core_clock patches a module, and the two groups start in parallel.
        with STARTING, core_clock(self.clock):
            self.core = Core(
                self.path,
                SecretStr(KEY),
                POLICY,
                app,
                self.backend,
                {},
                owner_check=lambda: self.status,
            )
        self.engine = self.core.runner.engine
        self.engine.set_daily_budget(1500)
        self.socket = socket()
        self.socket.setsockopt(SOL_SOCKET, SO_REUSEADDR, 1)
        self.socket.bind(("127.0.0.1", self.port))
        self.port = self.socket.getsockname()[1]
        self.url = f"https://127.0.0.1:{self.port}"
        self.server = Server(
            Config(
                self.core.owner,
                log_config=None,
                access_log=False,
                ssl_certfile=self.cert,
                ssl_keyfile=self.key,
                timeout_graceful_shutdown=1,
            )
        )
        self.thread = Thread(target=self.server.run, args=([self.socket],))
        self.thread.start()
        end = monotonic() + 10
        while not self.server.started:
            assert monotonic() < end and self.thread.is_alive(), "Core did not start"
            sleep(0.01)

    def stop(self):
        self.server.should_exit = True
        self.thread.join(10)
        self.socket.close()

    def sql(self, statement, *values):
        with sqlite3.connect(self.path) as db:
            db.execute(statement, values)

    def worker(self, method, action, content=b""):
        job, secret = self.backend.launches[-1]
        client = TestClient(self.core.worker)
        client.headers["Authorization"] = "Bearer " + secret.get_secret_value()
        path = f"/tasks/{job.number}/{job.session_id}/{action}"
        reply = client.request(method, path, content=content)
        assert reply.is_success, (action, reply.status_code)


def launch(playwright, name):
    engine = getattr(playwright, name)
    try:
        return engine.launch()
    except Error:
        if name != "chromium":
            raise
        return engine.launch(channel="chrome")


@contextmanager
def visit(browser, site, viewport, signed=True):
    """Open the panel. Fail on foreign requests, script errors or an injection."""
    phone = viewport["width"] < 960
    context = browser.new_context(
        ignore_https_errors=True,
        viewport=viewport,
        device_scale_factor=2,
        is_mobile=phone,
        has_touch=phone,
    )
    context.set_default_timeout(8000)
    problems = []
    context.on(
        "request",
        lambda r: r.url.startswith(site.url) or problems.append(f"Request {r.url}"),
    )
    page = context.new_page()
    page.on("pageerror", lambda error: problems.append(f"Script error {error}"))
    page.on("dialog", lambda dialog: problems.append(f"Dialog {dialog.message}"))
    page.on(
        "console",
        lambda m: "Security Policy" in m.text and problems.append(m.text),
    )
    page.goto(site.url)
    if signed:
        page.get_by_label("Owner token").fill(KEY)
        tap(page.get_by_role("button", name="Sign in"))
        expect(page.locator("#link-text")).to_have_text("Core connected")
    try:
        yield page
        inert(page)
        assert not problems, problems
    finally:
        context.close()


def inert(page):
    assert page.evaluate("window.hacked") is None, "Task text ran as code"
    assert page.locator("img:not(.logo)").count() == 0
    assert page.locator("body script").count() == 0


def tap(target):
    """Touch on a phone. WebKit's mouse clicks miss even a bare button here."""
    if target.page.viewport_size["width"] < 960:
        target.tap()
    elif target.page.context.browser.browser_type.name == "webkit":
        target.press("Enter")
    else:
        target.click()


def step(text):
    print(f"ok  {text}", flush=True)


def fits(page):
    """Nothing scrolls sideways and every control is easy to tap."""
    width = page.evaluate("[document.documentElement.scrollWidth, innerWidth]")
    assert width[0] <= width[1], width
    small = page.evaluate(
        """[...document.querySelectorAll('button,a,input,textarea,select')]
        .filter(e => e.checkVisibility() && e.offsetHeight < 44)
        .map(e => e.id || e.textContent)"""
    )
    assert not small, small


def sign_in(browser, site):
    with visit(browser, site, PHONE, signed=False) as page:
        expect(page).to_have_url(site.url + "/panel/sign-in")
        page.get_by_label("Owner token").fill("b" * 32)
        tap(page.get_by_role("button", name="Sign in"))
        expect(page.get_by_role("alert")).to_have_text("That is not the owner token.")
        page.get_by_label("Owner token").fill(KEY)
        tap(page.get_by_role("button", name="Sign in"))
        expect(page.get_by_text("No tasks yet")).to_be_visible()
        expect(page.locator("#today")).to_have_text("Today UTC · $0.00 / $15")
        stores = "document.cookie + JSON.stringify([localStorage, sessionStorage])"
        assert page.evaluate(stores) == "[{},{}]"
        assert KEY not in page.content() + page.url
        tap(page.get_by_role("button", name="Sign out"))
        expect(page.get_by_label("Owner token")).to_be_visible()
        page.goto(site.url + "/panel/")
        expect(page).to_have_url(site.url + "/panel/sign-in")
    step("sign in, refused token, empty list, nothing in script storage, sign out")


def fill_task(page, prompt, minutes="2", dollars="0.10"):
    page.get_by_label("Prompt").fill(prompt)
    page.get_by_label("Time (min)").fill(minutes)
    page.get_by_label("Spend (USD)").fill(dollars)


def lifecycle(browser, site):
    """Real actions from an empty queue to a draft and its continuation."""
    with visit(browser, site, PHONE) as page:
        tap(page.get_by_role("button", name="New task"))
        tap(page.get_by_role("button", name="Start task"))
        expect(page.get_by_role("alert")).to_have_text("Prompt cannot be empty.")
        for minutes, dollars in (("0", "1"), ("1.5", "1"), ("1", "0"), ("1", "1.999")):
            fill_task(page, ATTACK, minutes, dollars)
            tap(page.get_by_role("button", name="Start task"))
            expect(page.get_by_role("alert")).to_contain_text("must be")
        fits(page)
        fill_task(page, f"{ATTACK[:30]}\n{ATTACK}")
        tap(page.get_by_role("button", name="Close"))
        tap(page.get_by_role("button", name="New task"))
        assert page.get_by_label("Prompt").input_value().endswith(ATTACK)
        tap(page.get_by_role("button", name="Start task"))
        expect(page.locator("#name")).to_have_text(ATTACK[:30])
        expect(page.locator("#state")).to_have_text("Queued")
        assert site.engine.get(1).request.budget_cents == 10
        step("start a task, invalid limits refused, input kept after closing")

        site.core.runner.tick()
        expect(page.locator("#state")).to_have_text("Starting")
        site.worker("POST", "ready")
        site.worker("POST", "log", b"checkout")
        site.worker("POST", "log", ATTACK.encode())
        site.worker("POST", "log", b"editing")
        site.worker("POST", "activity", json.dumps(EDIT).encode())
        expect(page.locator("#state")).to_have_text("Working")
        expect(page.locator(".event[data-kind=log]").nth(1)).to_have_text(
            re.compile(re.escape("[redacted]"))
        )
        expect(page.locator("#feed summary")).to_contain_text(EDIT["path"])
        expect(page.locator("#feed .review")).to_have_text("No GitHub draft yet.")

        tap(page.get_by_role("button", name="Extend time"))
        page.get_by_label("Minutes").fill("99")
        tap(page.get_by_role("button", name="Extend", exact=True))
        expect(page.get_by_role("alert")).to_contain_text("Choose from 1 second")
        page.get_by_label("Minutes").fill("1")
        page.get_by_label("Seconds").fill("30")
        tap(page.get_by_role("button", name="Extend", exact=True))
        expect(page.locator(".event").last).to_contain_text("+01:30")
        expect(page.locator("#time-limit")).to_have_text("/ 03:30")
        step("progress, redacted log and extension")

        files(page, site)
        finish(page, site)


def answer(status, body, route):
    route.fulfill(status=status, body=body)


def files(page, site):
    site.worker("PUT", "files/page.html", ATTACK.encode())
    site.worker("PUT", "files/data.bin", b"\0\1")
    tap(page.get_by_role("button", name="Files"))
    tap(page.get_by_role("button", name="page.html"))
    expect(page.locator("dialog pre")).to_have_text(ATTACK)
    link = page.get_by_role("link", name="Download")
    if page.context.browser.browser_type.name == "webkit":
        # Its download process rejects the synthetic certificate.
        reply = page.request.get(site.url + link.get_attribute("href"))
        assert reply.body() == ATTACK.encode()
    else:
        with page.expect_download() as download:
            tap(link)
        assert Path(download.value.path()).read_bytes() == ATTACK.encode()
    tap(page.get_by_role("button", name="Close"))
    tap(page.get_by_role("button", name="data.bin"))
    expect(page.locator("dialog pre")).to_contain_text("not a text file")
    tap(page.get_by_role("button", name="Close"))

    def upload():
        tap(page.get_by_role("button", name="Upload", exact=True))

    tap(page.get_by_role("button", name="Upload file"))
    upload()
    expect(page.get_by_role("alert")).to_have_text("Choose a file.")
    chosen = page.locator("input[type=file]")
    big = {"name": "big", "mimeType": "", "buffer": b"x" * ((1 << 20) + 1)}
    chosen.set_input_files(big)
    upload()
    expect(page.get_by_role("alert")).to_contain_text("over 1 MiB")
    chosen.set_input_files({"name": "my data.csv", "mimeType": "", "buffer": b"1,2"})
    expect(page.get_by_label("Name for the agent")).to_have_value("my_data.csv")
    upload()
    expect(page.locator("#sent")).to_have_text("Sent my_data.csv")
    tap(page.get_by_role("button", name="Upload file"))
    chosen.set_input_files({"name": "my data.csv", "mimeType": "", "buffer": b"3"})
    upload()
    expect(page.get_by_role("alert")).to_contain_text("already sent")
    sending, writes = "**/files/my_data.csv", "**/api/writes/*"
    for status, words in ((408, "too slow"), (503, "The core failed")):
        record = json.dumps({"status": status, "body": None})
        page.route(sending, partial(answer, status, ""))
        page.route(writes, partial(answer, 200, record))
        upload()
        expect(page.get_by_role("alert")).to_contain_text(words)
        expect(page.get_by_role("alert")).not_to_contain_text("no effect was found")
        page.unroute(sending)
        page.unroute(writes)
    # Empty the form, or the page would warn before the reload.
    chosen.set_input_files([])
    page.get_by_label("Name for the agent").fill("")
    tap(page.get_by_role("button", name="Close"))
    page.reload()
    expect(page.get_by_role("button", name="page.html")).to_be_visible()
    inert(page)
    tap(page.get_by_role("button", name="Activity"))
    step("inert file preview, download, upload and refused duplicate")


def finish(page, site):
    engine = site.engine
    job, secret = site.backend.launches[-1]
    accept(engine, 1, job.session_id, secret.get_secret_value())
    expect(page.locator("#state")).to_have_text("Shipping")
    expect(page.locator("#actions button")).to_have_count(0)
    site.core.runner.tick()
    link = page.get_by_role("link", name="Open draft")
    expect(link).to_have_attribute("href", engine.get(1).draft_url)
    expect(link).to_have_attribute("rel", "noopener noreferrer")

    # The branch moved on GitHub, so the core refuses with its reason.
    ref = "refs/heads/outpost/1"
    site.remote.move("d" * 40)
    tap(page.get_by_role("button", name="Continue"))
    page.get_by_label("Context").fill("Earlier work")
    fill_task(page, "Second round")
    tap(page.locator("#dialog").get_by_role("button", name="Continue"))
    alert = page.get_by_role("alert")
    expect(alert).to_contain_text("ranch")
    expect(alert).to_contain_text("No task was created.")
    assert page.get_by_label("Context").input_value() == "Earlier work"
    assert engine.last_number() == 1
    site.remote.move(example_bundle()[1], ref)
    tap(page.locator("#dialog").get_by_role("button", name="Continue"))
    expect(page.locator("#name")).to_have_text("Second round")
    expect(page.locator("#branch")).to_contain_text("outpost/1 · from #1")
    step("shipping, draft link, refused then accepted continuation")

    tap(page.locator("#cancel"))
    tap(page.get_by_role("button", name="Cancel task"))
    expect(page.locator("#state")).to_have_text("Cancelled")
    expect(page.locator("#actions button")).to_have_count(0)
    assert engine.get(2).state == State.CANCELLED
    page.go_back()
    tap(page.locator("#row-1"))
    tap(page.get_by_role("button", name="Back to tasks"))
    expect(page.locator("#row-1")).to_be_focused()
    step("cancel and Back")
    refused_start(page, site)


def refused_start(page, site):
    """The branch moves after the request, so the core refuses at claim."""
    owner = TestClient(site.core.owner)
    owner.headers["Authorization"] = "Bearer " + KEY
    follow = {
        "repository": REPO,
        "prompt": "Third round",
        "context": "Notes",
        "time_limit_seconds": 60,
        "budget_cents": 10,
    }
    assert owner.post("/tasks/1/continue", json=follow).json() == {"number": 3}
    site.remote.move("d" * 40)
    for _ in range(60):
        site.clock.now += 1
        site.core.runner.tick()
        if site.engine.get(3).state != State.QUEUED:
            break
    reason = owner.get("/tasks/3").json()["reason"]
    assert reason
    expect(page.locator("#row-3")).to_contain_text("Failed")
    expect(page.locator("#row-3")).to_contain_text(reason)
    tap(page.locator("#row-3"))
    expect(page.locator("#reason")).to_have_text(reason)
    expect(page.locator(".event").last).to_contain_text(reason)
    tap(page.get_by_role("button", name="Back to tasks"))
    site.remote.move(example_bundle()[1])
    step("a refused start shows the core's reason in the list, task and activity")


def lost_replies(browser, site):
    """Lose requests and replies around a real write. Count the effects."""
    engine = site.engine
    with visit(browser, site, PHONE) as page:
        tasks, writes = "**/panel/api/tasks", "**/panel/api/writes/*"
        first = engine.last_number()

        def lose_reply(route):
            route.fetch()
            route.abort()

        def begin(prompt):
            if page.locator("#back").is_visible():
                tap(page.get_by_role("button", name="Back to tasks"))
            tap(page.get_by_role("button", name="New task"))
            fill_task(page, prompt)
            tap(page.get_by_role("button", name="Start task"))

        page.route(tasks, lose_reply)
        begin("Lost reply")
        expect(page.locator("#name")).to_have_text("Lost reply")
        assert engine.last_number() == first + 1
        page.unroute(tasks)

        page.route(
            tasks, lambda route: route.fulfill(response=route.fetch(), body='{"num')
        )
        begin("Cut off")
        expect(page.locator("#name")).to_have_text("Cut off")
        first += 1
        assert engine.last_number() == first + 1
        page.unroute(tasks)

        page.route(tasks, lambda route: route.abort())
        begin("Never arrived")
        alert = page.get_by_role("alert")
        expect(alert).to_contain_text("no record of this")
        assert page.get_by_label("Prompt").input_value() == "Never arrived"
        assert engine.last_number() == first + 1
        page.unroute(tasks)
        tap(page.get_by_role("button", name="Start task"))
        expect(page.locator("#name")).to_have_text("Never arrived")
        assert engine.last_number() == first + 2
        step("a lost reply is found, a lost request is sent once")

        page.route(tasks, lose_reply)
        # A refused lookup says nothing about the write it asks about.
        page.route(writes, lambda route: route.fulfill(status=403))
        begin("Lookup refused")
        expect(alert).to_contain_text("Check the result before you send it again")
        expect(page.get_by_role("button", name="Start task")).to_have_count(0)
        page.unroute(writes)
        tap(page.get_by_role("button", name="Check result"))
        expect(page.locator("#name")).to_have_text("Lookup refused")
        first += 1
        assert engine.last_number() == first + 2
        page.unroute(tasks)

        # The core reports a failure, and the first look for an effect fails too.
        failure = "Cannot check the branch now."
        page.route(
            tasks, lambda route: route.fulfill(status=503, json={"detail": failure})
        )
        record = {"status": 503, "body": {"detail": failure}}
        page.route(writes, lambda route: route.fulfill(json=record))
        page.route("**/panel/api/tasks?limit=100", lambda route: route.abort())
        begin("Failed twice")
        expect(alert).to_contain_text("Could not check the result")
        page.unroute("**/panel/api/tasks?limit=100")
        tap(page.get_by_role("button", name="Check result"))
        expect(alert).to_contain_text(failure)
        page.unroute(tasks)
        page.unroute(writes)
        page.get_by_label("Prompt").fill("")
        tap(page.get_by_role("button", name="Close"))
        page.route("**/panel/api/session", lambda route: route.fulfill(status=403))
        begin("Refused before sending")
        expect(alert).to_contain_text("Nothing was sent")
        assert engine.last_number() == first + 2
        page.unroute("**/panel/api/session")
        page.get_by_label("Prompt").fill("")
        tap(page.get_by_role("button", name="Close"))
        step("a refused lookup never counts as a refused write")

        page.route(tasks, lose_reply)
        page.route(writes, lambda route: route.abort())
        begin("Both lost")
        expect(alert).to_contain_text("Check the result before you send it again")
        expect(page.get_by_label("Prompt")).to_be_disabled()
        expect(page.get_by_role("button", name="Start task")).to_have_count(0)
        tap(page.get_by_role("button", name="Close"))
        tap(page.get_by_role("button", name="New task"))
        expect(page.get_by_role("button", name="Check result")).to_be_visible()
        # The core restarts, so only the task list can tell.
        site.stop()
        site.start()
        engine = site.engine
        page.unroute(writes)
        page.unroute(tasks)
        tap(page.get_by_role("button", name="Check result"))
        expect(alert).to_contain_text("“Both lost” looks like this request")
        tap(page.get_by_role("button", name="That is it"))
        expect(page.locator("#name")).to_have_text("Both lost")
        assert engine.last_number() == first + 3
        step("an unknown result locks the form, also across a core restart")

        lost_extension(page, site, lose_reply)


def lost_extension(page, site, lose_reply):
    engine = site.engine
    number = engine.last_number()
    for item in range(1, number):
        if engine.get(item).state == State.QUEUED:
            engine.cancel(item)
    site.core.runner.tick()
    tap(page.get_by_role("button", name="Extend time"))
    page.route("**/extend", lose_reply)
    page.route("**/panel/api/writes/*", lambda route: route.fulfill(status=404))
    tap(page.get_by_role("button", name="Extend", exact=True))
    expect(page.get_by_role("alert")).to_contain_text("already gained 05:00")
    page.unroute("**/panel/api/writes/*")
    tap(page.get_by_role("button", name="That is it"))
    expect(page.locator("#time-limit")).to_have_text("/ 7 min")
    assert engine.get(number).extra_seconds == 300
    step("a lost extension adds time once")


def interrupted(browser, site):
    """Close a form too early. Neither its input nor its result may vanish."""
    with visit(browser, site, PHONE) as page:
        tap(page.locator(f"#row-{site.engine.last_number()}"))
        held = []
        page.route("**/cancel", held.append)
        tap(page.locator("#cancel"))
        tap(page.get_by_role("button", name="Cancel task"))
        tap(page.get_by_role("button", name="Close"))
        while not held:
            page.wait_for_timeout(20)
        held[0].fulfill(status=409)
        expect(page.get_by_role("alert")).to_contain_text("Not cancelled")
        tap(page.get_by_role("button", name="Close"))

        # Two results arrive while a third form is open. None may replace another.
        held.clear()
        page.route("**/extend", held.append)
        for start, confirm in (("#cancel", "Cancel task"), ("#extend", "Extend")):
            tap(page.locator(start))
            tap(page.get_by_role("button", name=confirm, exact=True))
            tap(page.get_by_role("button", name="Close"))
        tap(page.get_by_role("button", name="Back to tasks"))
        tap(page.get_by_role("button", name="New task"))
        while len(held) < 2:
            page.wait_for_timeout(20)
        for route in held:
            route.fulfill(status=409)
        page.wait_for_timeout(300)
        expect(page.get_by_label("Prompt")).to_be_visible()
        for result in ("Not cancelled", "Not extended"):
            tap(page.get_by_role("button", name="Close"))
            expect(page.get_by_role("alert")).to_contain_text(result)
        tap(page.get_by_role("button", name="Close"))
        tap(page.locator(f"#row-{site.engine.last_number()}"))

        tap(page.get_by_role("button", name="Back to tasks"))
        tap(page.get_by_role("button", name="New task"))
        fill_task(page, "Typed before the session ended")
        tap(page.get_by_role("button", name="Close"))
        leave = "dispatchEvent(new Event('beforeunload', {cancelable: true}))"
        assert not page.evaluate(leave), "Leaving must warn about the form"
        page.context.clear_cookies()
        expect(page.get_by_text("Signed out", exact=True)).to_be_visible()
        with page.expect_popup() as popup:
            tap(page.get_by_role("link", name="Sign in again"))
        popup.value.get_by_label("Owner token").fill(KEY)
        popup.value.get_by_label("Owner token").press("Enter")
        expect(popup.value.locator("#link-text")).to_have_text("Core connected")
        popup.value.close()
        tap(page.get_by_role("button", name="Retry"))
        tap(page.get_by_role("button", name="New task"))
        value = page.get_by_label("Prompt").input_value()
        assert value == "Typed before the session ended"
        tap(page.get_by_role("button", name="Close"))
        page.context.clear_cookies()
        tap(page.get_by_role("button", name="Discard it"))
        expect(page).to_have_url(site.url + "/panel/sign-in")
    step("a closed form reports its refusal and survives the end of a session")


def unreachable(browser, site):
    with visit(browser, site, PHONE) as page:
        tap(page.get_by_role("button", name="New task"))
        fill_task(page, "Typed before the outage")
        site.stop()
        expect(page.get_by_text("Core unreachable", exact=True)).to_be_visible(
            timeout=15000
        )
        tap(page.get_by_role("button", name="Start task"))
        expect(page.get_by_role("alert")).to_contain_text("Nothing was sent")
        tap(page.get_by_role("button", name="Close"))
        for hidden in ("#new", "#today", "#actions", ".row"):
            expect(page.locator(hidden).first).to_be_hidden()
        expect(page.get_by_role("button", name="Retry")).to_be_visible()
        site.start()
        tap(page.get_by_role("button", name="Retry"))
        tap(page.get_by_role("button", name="New task"))
        assert page.get_by_label("Prompt").input_value() == "Typed before the outage"
        page.get_by_label("Prompt").fill("")
        page.get_by_label("Time (min)").fill("30")
        page.get_by_label("Spend (USD)").fill("2")
        tap(page.get_by_role("button", name="Close"))
        page.context.clear_cookies()
        expect(page).to_have_url(site.url + "/panel/sign-in")
    step("unreachable core hides state, keeps input and recovers")


def every_state(browser, site):
    """Compare the panel with the core's own hints in each state."""
    draft = f"https://github.com/{REPO}/pull/8"
    site.clock.now = time()
    with visit(browser, site, PHONE) as page:
        tap(page.locator("#row-1"))
        for state in State:
            site.sql(
                "update task set state=?,draft_url=?,last_contact=claimed_at,"
                "claimed_at=? where number=1",
                state,
                draft if state == State.SUCCEEDED else None,
                site.clock.now - 60,
            )
            owner = TestClient(site.core.owner)
            owner.headers["Authorization"] = "Bearer " + KEY
            row = owner.get("/tasks?limit=1&before=2").json()["tasks"][0]
            expected = {BUTTONS[a] for a in row["actions"] if a in BUTTONS}
            if state == State.CANCELLED:
                expected.discard("Cancel")
            expect(page.locator("#state")).to_have_text(LABELS[state])
            for name in BUTTONS.values():
                shown = page.locator("#actions").get_by_text(name, exact=True)
                expect(shown).to_have_count(int(name in expected))
            uploads = page.locator("#upload:not([hidden])")
            expect(uploads).to_have_count(int("upload" in row["actions"]))
    step("label and actions in all nine states")


def hostile(browser, site):
    """A core that returns markup everywhere still yields text and no bad link."""

    def tamper(route):
        reply = route.fetch()
        body = reply.json()
        if "/tasks?" in route.request.url:
            for task in body["tasks"]:
                task.update(
                    name=ATTACK,
                    activity=ATTACK,
                    root_branch=ATTACK,
                    reason=ATTACK,
                    draft_url="javascript:window.hacked=1",
                    actions=["open_draft"],
                )
                if task["number"] == 1:
                    task["repository"] = ATTACK
        elif "/events" in route.request.url:
            for event in body["events"]:
                event["log"] = ATTACK
        elif route.request.url.endswith("/activity"):
            attack = {"path": ATTACK, "diff": f"@@\n+{ATTACK}\n-{ATTACK}\n{ATTACK}"}
            attack |= {"command": ATTACK, "output": ATTACK, "truncated": True}
            extra = {"kind": ATTACK, "added": ATTACK, "removed": ATTACK}
            body["entries"] = [
                EDIT | attack | {"added": ATTACK, "removed": ATTACK},
                TEST | attack | {"passed": ATTACK},
                extra | attack,
            ]
        elif route.request.url.endswith("/files"):
            body = [{"name": ATTACK, "size": 1}]
        route.fulfill(response=reply, body=json.dumps(body))

    # Also store it for real, past the core's own redaction.
    site.sql("update event set log=? where log is not null", ATTACK)
    site.sql("delete from activity where number=1")
    for entry in (
        EDIT | {"path": ATTACK, "diff": f"@@ -1 +1 @@\n+{ATTACK}\n-{LINK}"},
        TEST | {"command": ATTACK, "output": f"{ATTACK}\n{LINK}", "passed": False},
    ):
        site.sql(
            "insert into activity(number,kind,data) values(1,?,?)",
            entry["kind"],
            json.dumps(entry).encode(),
        )
    for viewport in (PHONE, DESKTOP):
        with visit(browser, site, viewport) as page:
            for tampered in (False, True):
                if tampered:
                    page.route("**/panel/api/tasks**", tamper)
                    page.route("**/panel/api/tasks/**", tamper)
                page.goto(site.url + "/panel/#1")
                for _ in range(2):
                    page.reload()
                    expect(page.locator("#feed")).to_contain_text(ATTACK)
                    expect(page.locator("#feed details")).to_have_count(2)
                    if viewport is PHONE:
                        for summary in page.locator("#feed summary").all():
                            tap(summary)
                    for report in page.locator("#feed details").all():
                        expect(report.locator("summary")).to_contain_text(ATTACK)
                        expect(report.locator("pre")).to_contain_text(ATTACK)
                    fits(page)
                    inert(page)
                    assert page.locator("#task a[href*=evil]").count() == 0
            expect(page.locator("#reason")).to_have_text(ATTACK)
            expect(page.locator("#name")).to_have_text(ATTACK)
            expect(page.locator("#received")).to_contain_text(ATTACK)
            assert page.locator("#task a").count() == 0
            assert page.locator("a[href^=javascript]").count() == 0
            # Even a future mistake in the page could not insert markup.
            probe = page.context.new_page()
            probe.goto(site.url + "/panel/")
            assert probe.evaluate(
                """() => { try { document.body.innerHTML = '<b>x</b>'; return false }
                catch { return true } }"""
            )
    step("names, logs, reports, files, reasons and links stay text after refresh")


# Number, repository, state, active seconds, cents, latest log, name.
SAMPLE = (
    (42, 1, "CANCELLED", 0, 0, None, "Try the new linter"),
    (43, 1, "LOST", 302, 27, "editing", "Drop Python 3.11 support"),
    (44, 1, "EXPIRED", 1800, 172, "testing", "Speed up the nightly import"),
    (45, 0, "FAILED", 194, 21, "editing", "Pin the base image"),
    (46, 0, "SUCCEEDED", 1025, 111, "testing", "Retry webhook deliveries"),
    (47, 0, "SHIPPING", 502, 52, "testing", "Document the export format"),
    (48, 0, "RUNNING", 754, 86, "testing", "Fix the flaky checkout test"),
    (49, 0, "QUEUED", 0, 0, None, "Rename the billing helpers"),
)


def seed(_, site):
    """Store the mockup's tasks directly."""
    now = site.clock.now
    day = site.engine.today()[0]
    with sqlite3.connect(site.path) as db:
        for number, older, state, seconds, cents, log, name in SAMPLE:
            request = dict(
                repository="tester/older" if older else REPO,
                prompt=name,
                time_limit_seconds=1800,
                budget_cents=200,
            )
            draft = f"https://github.com/{REPO}/pull/126"
            began = now - seconds if state == "RUNNING" else now - 9000 + number * 100
            db.execute(
                """insert into task(number,request_json,state,claimed_at,last_contact,
                deadline_seconds,draft_url,extra_seconds,probe,managed,cleaned,
                recovered,delivered,startup_grace) values(?,?,?,?,?,3600,?,0,0,0,0,
                0,0,0)""",
                (
                    number,
                    json.dumps(request),
                    state,
                    began if seconds else None,
                    now,
                    draft if state == "SUCCEEDED" else None,
                ),
            )
            steps = [("QUEUED", -60, None)]
            if seconds:
                steps += [("STARTING", 0, None), ("RUNNING", 36, None)]
                logs = ("checkout", "editing", "testing")
                for at, word in zip((39, 78, 424), logs, strict=True):
                    if log and logs.index(word) <= logs.index(log) and at < seconds:
                        steps.append(("RUNNING", at, word))
            if state == "SUCCEEDED":
                steps.append(("SHIPPING", seconds, None))
            if state not in ("QUEUED", "RUNNING"):
                steps.append((state, seconds + (state == "SUCCEEDED") * 7, None))
            for step_state, at, word in steps:
                db.execute(
                    "insert into event(number,state,at,log) values(?,?,?,?)",
                    (number, step_state, began + at, word),
                )
            db.execute(
                "insert into reservation(number,cents,day) values(?,?,?)",
                (number, cents, day),
            )
        db.execute(
            "insert into transfer(number,outbox,name,data) values(48,1,?,?)",
            ("results.txt", b"Passed 18 tests <unit>\n"),
        )
        db.execute(
            "insert into transfer(number,outbox,name,data) values(42,1,?,?)",
            ("results.txt", b"Failed 18 tests <unit>\n"),
        )
        for entry in (EDIT, TEST):
            db.execute(
                "insert into activity(number,kind,data) values(48,?,?)",
                (entry["kind"], json.dumps(entry).encode()),
            )


def looks(browser, site, shots):
    def shot(page, name):
        if shots:
            page.screenshot(path=shots / f"{name}.png", animations="disabled")

    for width, height in ((320, 568), (360, 740), (390, 844), (959, 700), (1280, 740)):
        with visit(browser, site, {"width": width, "height": height}) as page:
            name = {390: "phone", 1280: "desktop"}.get(width)
            fits(page)
            expect(page.locator(".row")).to_have_count(len(SAMPLE))
            order = page.locator(".row .id").all_text_contents()
            assert order[:3] == ["#48", "#49", "#47"], order
            if width == 390:
                shot(page, "phone-list")
            tap(page.locator("#row-48"))
            expect(page.locator(".event")).to_have_count(8)
            # Each report follows the step it belongs to.
            kinds = page.locator(".event > small").all_text_contents()
            assert kinds == ["STATE"] * 3 + ["LOG", "LOG", "EDIT", "LOG", "TEST"]
            box = page.locator("#activity")
            gap = "b => b.scrollHeight - b.clientHeight - b.scrollTop"
            assert abs(box.evaluate(gap)) < 9, "Open at the newest entry"
            opened = page.locator("#feed details[open]")
            expect(opened).to_have_count(0 if width < 960 else 2)
            fits(page)
            if name:
                shot(page, f"{name}-task")
            if width == 390:
                for summary in page.locator("#feed summary").all():
                    tap(summary)
                page.locator("#feed summary").first.scroll_into_view_if_needed()
                shot(page, "phone-report")
            fits(page)
            if width < 960:
                expect(page.locator("#files")).to_be_hidden()
                tap(page.get_by_role("button", name="Files"))
                fits(page)
            expect(page.get_by_role("button", name="results.txt")).to_be_visible()
            if width == 390:
                shot(page, "phone-files")
                tap(page.get_by_role("button", name="Activity"))
                tap(page.get_by_role("button", name="Extend time"))
                shot(page, "phone-extend")
                tap(page.get_by_role("button", name="Close"))
                tap(page.get_by_role("button", name="Back to tasks"))
            if name:
                tap(page.get_by_role("button", name="New task"))
                fits(page)
                shot(page, f"{name}-new")
                tap(page.get_by_role("button", name="Close"))
    step("phone, tablet and desktop layouts without sideways scrolling")


def reports(browser, site):
    """Read reports on a phone. Say what is missing and where to review."""
    with visit(browser, site, PHONE) as page:
        page.goto(site.url + "/panel/#48")
        first = page.locator("#feed details").first
        expect(first.locator("summary")).to_contain_text("+3")
        expect(first.locator("summary")).to_contain_text("−3")
        expect(first.locator("summary")).to_contain_text("Reported by worker")
        tap(first.locator("summary"))
        assert first.locator("pre").text_content() == DIFF
        added = first.locator("pre .added")
        removed = first.locator("pre .removed")
        assert all(t.startswith("+") for t in added.all_text_contents())
        # A removed line that starts with dashes is not a file heading.
        assert removed.all_text_contents()[-1] == "--- old comment\n"
        assert (added.count(), removed.count()) == (3, 3)
        expect(first).to_contain_text("no GitHub draft to review")
        # Polling must neither close the report nor scroll away from it.
        page.locator("#activity").evaluate("box => { box.scrollTop = 40 }")
        page.evaluate("document.querySelector('#feed details').dataset.kept = 1")
        sleep(3.5)
        expect(page.locator("#feed details[data-kept][open]")).to_have_count(1)
        assert page.locator("#activity").evaluate("box => box.scrollTop") == 40

        def store(number, entry):
            site.sql(
                "insert or replace into activity(number,kind,data) values(?,?,?)",
                number,
                entry["kind"],
                json.dumps(entry).encode(),
            )

        # A draft that arrives must not disturb the report being read.
        pre = page.locator("#feed details[data-kept] pre")
        pre.evaluate("p => { p.style.maxHeight = '80px'; p.scrollTop = 30 }")
        site.sql(
            "update task set state='SUCCEEDED',draft_url=? where number=48",
            f"https://github.com/{REPO}/pull/127",
        )
        expect(first.get_by_role("link", name="GitHub draft")).to_be_visible()
        assert pre.evaluate("p => p.scrollTop") == 30
        fits(page)

        store(46, EDIT | {"truncated": True})
        store(46, TEST | {"passed": False, "output": "", "truncated": False})
        page.goto(site.url + "/panel/#46")
        expect(page.locator("#where")).to_contain_text("#46 ")
        expect(page.locator("#feed details")).to_have_count(2)
        cut, failed = page.locator("#feed details").all()
        expect(cut.locator("summary")).to_contain_text("Cut off")
        tap(cut.locator("summary"))
        expect(cut).to_contain_text("Part of this report was cut off")
        link = cut.get_by_role("link", name="GitHub draft")
        expect(link).to_have_attribute("href", f"https://github.com/{REPO}/pull/126")
        expect(failed.locator("summary")).to_contain_text("Failed")
        expect(failed.locator("summary")).not_to_contain_text("Cut off")
        expect(page.locator("#report-note")).to_be_hidden()
        site.sql("update task set activity_limited=1 where number=46")
        note = page.locator("#report-note:visible")
        expect(note).to_contain_text("not kept")
        expect(note.get_by_role("link", name="GitHub draft")).to_be_visible()
        # Without its step a report stays last, also when more events arrive.
        store(45, TEST)
        page.goto(site.url + "/panel/#45")
        last = page.locator(".event").last
        expect(last).to_have_attribute("data-kind", "test")
        count = page.locator(".event").count()
        site.sql("insert into event(number,state,at,log) values(45,'RUNNING',1,'x')")
        expect(page.locator(".event")).to_have_count(count + 1)
        expect(last).to_have_attribute("data-kind", "test")
        page.goto(site.url + "/panel/#46")
        expect(page.locator("#where")).to_contain_text("#46 ")
        # Eight days later the core deletes them, also while the page is open.
        site.clock.now += 8 * 86400
        expect(note).to_contain_text("expired")
        expect(page.locator("#feed details")).to_have_count(0)
        site.clock.now -= 8 * 86400

        text = "**/files/results.txt/text"
        page.goto(site.url + "/panel/#48/files")
        for status, words in ((403, "Could not load"), (404, "has expired")):
            page.route(text, partial(answer, status, ""))
            tap(page.get_by_role("button", name="results.txt"))
            expect(page.locator("dialog pre")).to_contain_text(words)
            tap(page.get_by_role("button", name="Close"))
            page.unroute(text)

        guard = "**/panel/api/tasks?*"
        page.route(guard, lambda route: route.fulfill(status=403))
        expect(page.locator("#gate-title")).to_have_text("Not the owner’s device")
        page.unroute(guard)
        tap(page.get_by_role("button", name="Retry"))
        expect(page.locator("#link-text")).to_have_text("Core connected")
    step("reports open, stay open, show what is cut off or expired, and cite the draft")


def paging(browser, site):
    site.sql("update task set state='CANCELLED' where state!='SUCCEEDED'")
    for _ in range(30):
        site.sql(
            """insert into task(request_json,state,extra_seconds,probe,managed,cleaned,
            recovered,delivered,startup_grace) select request_json,'CANCELLED',0,0,0,0,
            0,0,0 from task where number=49"""
        )
    site.sql(
        """insert into event(number,state,at) select number,'CANCELLED',1 from task
        where number not in (select number from event)"""
    )
    with visit(browser, site, PHONE) as page:
        expect(page.locator(".row")).to_have_count(25)
        tap(page.get_by_role("button", name="Load older tasks"))
        expect(page.locator(".row")).to_have_count(38)
        expect(page.get_by_role("button", name="Load older tasks")).to_be_hidden()
        tap(page.locator("#row-42"))
        tap(page.get_by_role("button", name="Back to tasks"))
        # Back returns to the same place, and polling keeps it.
        offset = page.evaluate("document.getElementById('list').scrollTop")
        assert offset > 500, offset
        sleep(3.5)
        assert page.evaluate("document.getElementById('list').scrollTop") == offset
        # Two tasks with files that look the same. Neither is in the loaded list.
        page.goto(site.url + "/panel/#48/files")
        page.reload()
        for number, word in ((48, "Passed"), (42, "Failed")):
            page.evaluate(f"location.hash = '#{number}/files'")
            expect(page.locator("#where")).to_contain_text(f"#{number} ")
            tap(page.get_by_role("button", name="results.txt"))
            expect(page.locator("dialog pre")).to_contain_text(word)
            tap(page.get_by_role("button", name="Close"))
        page.goto(site.url + "/panel/#9999")
        expect(page.locator(".row").first).to_be_visible()
    step("older tasks load, Back keeps the place, unknown numbers show the list")


def standing(browser, site):
    """Say above the tasks whether the core may use the repository."""
    with visit(browser, site, PHONE) as page:
        line = page.locator("#standing")
        expect(line).to_be_hidden()
        site.status = Status(1_800_000_000.0, None)
        expect(line).to_have_text(
            "Repository check counts until 2027-01-15 08:00 UTC", timeout=15_000
        )
        site.status = Status(None, ATTACK)
        expect(line).to_contain_text("Paused: ", timeout=15_000)
        assert line.locator("*").count() == 0  # Only text, never markup.
        site.status = Status(None, None)
        expect(line).to_be_hidden(timeout=15_000)
    step("the repository's check, pause and return show above the tasks")


LIVE = (
    sign_in,
    standing,
    lifecycle,
    lost_replies,
    interrupted,
    unreachable,
    every_state,
    hostile,
)


def run(folder, engine, checks):
    """Run checks in order against one core. Each group has its own browser."""
    with sync_playwright() as playwright:
        browser = launch(playwright, engine)
        site = Site(folder)
        try:
            for check in checks:
                check(browser, site)
        finally:
            browser.close()
            site.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shots", type=Path)
    parser.add_argument("--browser", choices=("chromium", "webkit"), default="chromium")
    options = parser.parse_args()
    if options.shots and options.browser == "webkit":
        parser.error("Playwright's WebKit screenshots add a style the panel refuses")
    if options.shots:
        options.shots.mkdir(parents=True, exist_ok=True)
    logging.disable(logging.ERROR)
    with TemporaryDirectory() as folder, ThreadPoolExecutor(2) as pool:
        root = Path(folder)
        docker = root / "bin" / "docker"
        docker.parent.mkdir()
        docker.write_text(f"#!{sys.executable}\n{_CLI}")
        docker.chmod(0o700)
        os.environ["PATH"] = f"{docker.parent}:{os.environ['PATH']}"
        os.environ["DOCKER_HOST"] = "unix:///fake"
        jobs = [
            pool.submit(run, root / "live", options.browser, LIVE),
            pool.submit(
                run,
                root / "sample",
                options.browser,
                (seed, partial(looks, shots=options.shots), paging, reports),
            ),
        ]
        for job in jobs:
            job.result()
    print(f"Panel check passed in {options.browser}")


if __name__ == "__main__":
    main()
