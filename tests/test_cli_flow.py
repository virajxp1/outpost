"""Drive the installed command against a scripted service and a real local core."""

import json
import os
import subprocess
from collections.abc import Generator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from unittest.mock import patch

import pytest
from pydantic import SecretStr
from support import example_bundle
from test_listeners import LOCAL, identity
from test_publication import Remote
from test_repositories import POLICY, REPO
from test_repositories import TOKEN as INSTALLATION_TOKEN
from test_runner import Fake
from typer.testing import CliRunner

from outpost.db.lock import CoreRunning, core_lock, owner_lock
from outpost.features.tasks import TaskEngine, TaskNotFound
from outpost.kernel.tasks import State, TaskView
from outpost.listeners import pinned_request
from outpost.service import run_core
from outpost.surfaces.cli import app, client

SECRET = "synthetic-owner-secret-0123456789"
PROMPT = "private prompt sentinel"
LIMITS = ("--seconds", "600", "--budget-cents", "50")
SUBMIT = ("submit", REPO, *LIMITS)
URL = f"https://github.com/{REPO}/pull/8"


def token_file(root: Path) -> Path:
    path = root / "owner-token"
    path.write_text(SECRET + "\n")
    path.chmod(0o600)
    return path


@pytest.fixture
def token(tmp_path: Path) -> Path:
    return token_file(tmp_path)


def start(core: str, token: Path, *args: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        ["outpost", *args, "--core", core, "--token-file", str(token)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        # A proxy must never see the owner secret.
        env=os.environ | {"http_proxy": "http://127.0.0.1:1", "all_proxy": "x"},
    )


def finish(process: subprocess.Popen[str], prompt: str = "") -> tuple[int, str, str]:
    out, err = process.communicate(prompt, timeout=30)
    for private in (SECRET, PROMPT, INSTALLATION_TOKEN, "Traceback"):
        assert private not in out + err
    return process.returncode, out, err


def outpost(
    core: str, token: Path, *args: str, prompt: str = ""
) -> tuple[int, str, str]:
    return finish(start(core, token, *args), prompt)


def run_app(*args: str, prompt: str = "") -> tuple[int, str, str]:
    """Run without a new process. The installed command has its own tests."""
    result = CliRunner().invoke(app, args, input=prompt)
    assert result.exception is None or isinstance(result.exception, SystemExit)
    for private in (SECRET, PROMPT):
        assert private not in result.output
    return result.exit_code, result.stdout, result.stderr


def invoke(
    core: str, token: Path, *args: str, prompt: str = ""
) -> tuple[int, str, str]:
    return run_app(*args, "--core", core, "--token-file", str(token), prompt=prompt)


def view(state: str = "SUCCEEDED", **changes: object) -> dict[str, object]:
    url = URL if state == "SUCCEEDED" else None
    return dict(number=1, state=state, repository=REPO, draft_url=url) | changes


class Service:
    """Reply from a script and repeat the last entry. None drops the connection."""

    def __init__(self, *replies: tuple[int, object] | None) -> None:
        self.replies = list(replies)
        self.requests: list[tuple[str, str, str | None, bytes]] = []


@contextmanager
def serving(service: Service, *, truncate: bool = False) -> Generator[str]:
    class Handler(BaseHTTPRequestHandler):
        def reply(self) -> None:
            size = int(self.headers.get("content-length", 0))
            service.requests.append(
                (
                    self.command,
                    self.path,
                    self.headers["authorization"],
                    self.rfile.read(size),
                )
            )
            replies = service.replies
            answer = replies.pop(0) if len(replies) > 1 else replies[0]
            if answer is None:
                return
            status, body = answer
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Location", "http://127.0.0.1:1/")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data[:-1] if truncate else data)

        do_GET = do_POST = do_PUT = reply

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer((LOCAL, 0), Handler)
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"http://{LOCAL}:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


# CLI-18
@pytest.mark.parametrize(
    ("changes", "code", "shown"),
    [
        ({}, 0, f"READY {REPO}. The repository check counts until 2027-01-15."),
        ({"paused": "Rule A1: x"}, 1, f"PAUSED {REPO}. Rule A1: x"),
        ({"paused": "x", "stopped": True}, 1, f"STOPPED {REPO}. See the setup steps."),
    ],
)
def test_repository_status(
    token: Path, changes: dict[str, object], code: int, shown: str
) -> None:
    standing = dict(
        repository=REPO, stopped=False, paused=None, checked_until="2027-01-15"
    )
    with serving(Service((200, standing | changes))) as core:
        assert invoke(core, token, "repo", "status") == (code, shown + "\n", "")


# CLI-18
def test_paused_submission(token: Path) -> None:
    with serving(Service((409, {"reason": "Rule A1: x"}))) as core:
        code, out, err = invoke(core, token, *SUBMIT, prompt=PROMPT)
    assert code == 1 and not out and "outpost repo status" in err


# CLI-10 CLI-11
def test_submit_and_wait(token: Path) -> None:
    service = Service(
        (201, {"number": 1}),
        (200, view("QUEUED")),
        None,  # One lost poll must not lose the task.
        (503, b""),
        (200, view("SHIPPING")),
        (200, view()),
    )
    with serving(service) as core:
        code, out, err = outpost(core, token, *SUBMIT, "--wait", prompt=PROMPT)
    assert (code, out) == (0, f"1 SUCCEEDED {REPO} {URL}\n")
    assert f"1 QUEUED {REPO}" in err and "github.com" not in err
    method, path, auth, body = service.requests[0]
    assert (method, path, auth) == ("POST", "/tasks", f"Bearer {SECRET}")
    assert json.loads(body) == dict(
        repository=REPO, prompt=PROMPT, time_limit_seconds=600, budget_cents=50
    )
    polls = service.requests[1:]
    assert len(polls) == 5
    assert {(m, p, a) for m, p, a, _ in polls} == {("GET", "/tasks/1", auth)}


# CLI-10
def test_service_commands(token: Path) -> None:
    for args, reply, sent in (
        (SUBMIT, (201, {"number": 1}), ("POST", "/tasks")),
        (("status", "1"), (200, view("QUEUED")), ("GET", "/tasks/1")),
        (("cancel", "1"), (200, view("CANCELLED")), ("POST", "/tasks/1/cancel")),
    ):
        service = Service(reply)
        with serving(service) as core:
            code, out, err = outpost(core, token, *args, prompt=PROMPT)
        state = "CANCELLED" if args[0] == "cancel" else "QUEUED"
        assert (code, out, err) == (0, f"1 {state} {REPO}\n", "")
        assert [r[:2] for r in service.requests] == [sent]


# CLI-11
@pytest.mark.parametrize("state", ["FAILED", "CANCELLED", "LOST", "EXPIRED"])
def test_no_draft(token: Path, state: str) -> None:
    with serving(Service((200, view(state)))) as core:
        code, out, err = invoke(core, token, "status", "1", "--wait")
        assert (code, out) == (1, f"1 {state} {REPO}\n") and "without a draft" in err
        assert invoke(core, token, "status", "1")[0] == 0


# CLI-12
@pytest.mark.parametrize(
    "reply",
    [
        view(draft_url="https://github.com/other/repo/pull/8"),
        view(draft_url="https://example.org/" + REPO),
        view(draft_url=URL + "\n" + URL),
        view(draft_url=None),
        view("RUNNING", draft_url=URL),
        view(number=2),
        view("UNKNOWN"),
        view(extra=PROMPT),
        view(repository="bad\x1b[2Jname"),
        {"number": 1},
        PROMPT.encode(),
        b"[" * 60000,
        b" " * 70000 + b"{}",
    ],
)
def test_untrusted_reply(token: Path, reply: object) -> None:
    with serving(Service((200, reply))) as core:
        for args in (("status", "1"), ("status", "1", "--wait")):
            code, out, err = invoke(core, token, *args)
            assert (code, out) == (1, "")
            assert "Unexpected reply" in err and "github.com" not in err


# CLI-12
def test_wait_checks_submitted_repository(token: Path) -> None:
    other = view(
        repository="other/repo", draft_url="https://github.com/other/repo/pull/8"
    )
    with serving(Service((201, {"number": 1}), (200, other))) as core:
        code, out, err = invoke(core, token, *SUBMIT, "--wait", prompt=PROMPT)
    assert (code, out) == (1, "") and "Unexpected reply" in err


# CLI-12
@pytest.mark.parametrize(
    ("status", "message"),
    [
        (302, "Unexpected reply"),
        (401, "owner token"),
        (403, "denied"),
        (404, "not found"),
        (413, "too large"),
        (422, "rejected"),
        (503, "unavailable"),
    ],
)
def test_error_status(token: Path, status: int, message: str) -> None:
    service = Service((status, PROMPT.encode()))
    with serving(service) as core:
        for args in (SUBMIT, ("cancel", "1")):
            code, out, err = invoke(core, token, *args, prompt=PROMPT)
            assert (code, out) == (1, "") and message in err
    assert len(service.requests) == 2  # No redirect and no repeated submission.


# CLI-12
def test_lost_submission(token: Path) -> None:
    service = Service(None)
    with serving(service) as core:
        code, out, err = invoke(core, token, *SUBMIT, "--wait", prompt=PROMPT)
    assert (code, out) == (1, "") and "may have been queued" in err
    assert len(service.requests) == 1
    assert invoke(core, token, "status", "1")[0] == 1


# CLI-11
def test_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 0.0

    def rest(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(client, "sleep", rest)
    monkeypatch.setattr(client, "monotonic", lambda: now)
    ended = TaskView.model_validate(view("LOST") | {"state": State.LOST})
    lost: list[object] = [client.Unavailable("down")] * 59
    running = ended.model_copy(update={"state": State.RUNNING})
    remote = client.Client(f"http://{LOCAL}:1", SecretStr(SECRET))
    with patch.object(remote, "status", side_effect=[*lost, running, *lost, ended]):
        assert remote.wait(1) == ended
    start = now
    with (
        patch.object(remote, "status", side_effect=client.Unavailable("down")),
        pytest.raises(client.Unavailable),
    ):
        remote.wait(1)
    assert now - start == 60


# CLI-13
def test_service_options(tmp_path: Path, token: Path) -> None:
    core = f"http://{LOCAL}:1"
    db = ("--db", str(tmp_path / "db"))
    remote = ("--core", core, "--token-file", str(token))
    for args in (
        (*SUBMIT,),
        (*SUBMIT, *db, *remote),
        (*SUBMIT, *db, "--wait"),
        (*SUBMIT, *db, "--token-file", str(token)),
        (*SUBMIT, "--core", core),
        ("submit", REPO, "--seconds", "0", "--budget-cents", "50", *remote),
        ("submit", REPO, "--budget-cents", "50", *remote),
        ("submit", REPO, "--seconds", "600", *remote),
        ("status", "1", "--core", core),
        ("cancel", "1"),
        ("cancel", "1", *db, *remote),
    ):
        assert run_app(*args, prompt=PROMPT)[0] == 2, args
    for url in (
        "http://example.org:80",
        "http://localhost:80",
        "https://127.0.0.1:80",
        "http://user:pass@127.0.0.1:80",
        "http://127.0.0.1:80/path",
        "http://127.0.0.1:99999",
        "http://127.0.0.1",
    ):
        assert invoke(url, token, "status", "1")[0] == 2
    assert not (tmp_path / "db").exists()


# CLI-13
def test_token_file(tmp_path: Path, token: Path) -> None:
    service = Service((200, view("QUEUED")))
    with serving(service) as core:
        token.chmod(0o640)
        assert invoke(core, token, "status", "1")[0] == 2
        token.chmod(0o600)
        token.write_text("short")
        assert invoke(core, token, "status", "1")[0] == 2
        token.write_bytes(b"\xff" * 40)
        assert invoke(core, token, "status", "1")[0] == 2
        token.write_bytes(b"a" * 4097)
        assert invoke(core, token, "status", "1")[0] == 2
        for path in (tmp_path / "missing", tmp_path):
            assert invoke(core, path, "status", "1")[0] == 2
    assert not service.requests


# CLI-4
def test_prompt_encoding(tmp_path: Path) -> None:
    result = subprocess.run(
        ["outpost", *SUBMIT, "--db", str(tmp_path / "db")],
        input=b"\xff",
        capture_output=True,
        env=os.environ | {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8:strict"},
    )
    assert result.returncode == 2 and b"Traceback" not in result.stderr
    assert not (tmp_path / "db").exists()


class Running:
    def __init__(self, tmp_path: Path, token: Path) -> None:
        self.path = tmp_path / "queue.db"
        self.token = token
        self.remote = Remote()
        self.compute = Fake()
        self.engine = TaskEngine(self.path)
        self.engine.set_daily_budget(100)
        self.cert, self.key, self.pin = identity(tmp_path)

    @contextmanager
    def serve(self) -> Generator[str]:
        started = Future[tuple[int, int]]()
        stop = Event()
        with ThreadPoolExecutor(1) as pool:
            job = pool.submit(
                run_core,
                self.path,
                SecretStr(SECRET),
                POLICY,
                self.remote.app(),
                self.compute,
                {},
                address=LOCAL,
                cert=self.cert,
                key=self.key,
                stop=stop,
                owner_port=0,
                worker_port=0,
                started=started,
            )
            try:
                owner, self.worker = started.result(timeout=10)
                yield f"http://{LOCAL}:{owner}"
            finally:
                stop.set()
                job.result(timeout=20)

    def until(self, number: int, state: State) -> None:
        deadline = monotonic() + 15
        while True:
            try:
                if self.engine.get(number).state == state:
                    return
            except TaskNotFound:
                pass  # The command has not submitted yet.
            assert monotonic() < deadline
            sleep(0.05)

    def work(self, *actions: str) -> None:
        """Act as the worker over its own pinned listener."""
        deadline = monotonic() + 15
        while not self.compute.launches:  # STARTING is saved before the launch.
            assert monotonic() < deadline
            sleep(0.05)
        job, secret = self.compute.launches[-1]
        for action in actions:
            status, _ = pinned_request(
                LOCAL,
                self.worker,
                self.pin,
                "POST",
                f"/tasks/{job.number}/{job.session_id}/{action}",
                secret.get_secret_value(),
                example_bundle()[2] if action == "result" else b"",
            )
            assert status == 200


@pytest.fixture
def running(tmp_path: Path, token: Path) -> Running:
    return Running(tmp_path, token)


# CLI-11 API-5 API-6
@pytest.mark.usefixtures("validation_cli")
def test_draft_from_local_core(
    running: Running, caplog: pytest.LogCaptureFixture
) -> None:
    with running.serve() as core:
        waiting = start(core, running.token, *SUBMIT, "--wait")
        assert waiting.stdin
        waiting.stdin.write(PROMPT)
        waiting.stdin.close()
        waiting.stdin = None
        running.until(1, State.STARTING)
        running.work("ready", "result")
        code, out, _ = finish(waiting)
        assert code == 0
        saved = running.engine.get(1)
        assert saved.state == State.SUCCEEDED and saved.draft_url == URL
        assert out == f"1 SUCCEEDED {REPO} {URL}\n"
        assert len(running.remote.pulls) == 1
        assert running.remote.writes == ["push", "draft"]
        assert not running.compute.published
        assert outpost(core, running.token, "status", "1")[:2] == (0, out)
    # The saved outcome survives the core.
    local = subprocess.run(
        ["outpost", "status", "1", "--db", str(running.path)],
        capture_output=True,
        text=True,
    )
    assert local.stdout == out
    assert SECRET not in caplog.text and PROMPT not in caplog.text


# CLI-10 API-5 TASK-19
@pytest.mark.usefixtures("validation_cli")
def test_cancel_before_claim_and_while_shipping(running: Running) -> None:
    with running.serve() as core:

        def run(*args: str) -> tuple[int, str, str]:
            return outpost(core, running.token, *args, prompt=PROMPT)

        assert run(*SUBMIT)[0] == 0
        running.until(1, State.STARTING)
        assert run("extend", "1", "--seconds", "20")[:2] == (0, f"1 STARTING {REPO}\n")
        assert run(*SUBMIT)[1] == f"2 QUEUED {REPO}\n"  # Task 1 holds the only slot.
        for _ in range(2):
            assert run("cancel", "2")[:2] == (0, f"2 CANCELLED {REPO}\n")
        running.remote.fault = TimeoutError()
        running.work("ready", "result")
        code, out, err = run("cancel", "1")
        assert (code, out) == (1, "") and "1 is SHIPPING" in err
        assert running.engine.get(1).state == State.SHIPPING
        running.remote.fault = None
        assert run("status", "1", "--wait")[:2] == (0, f"1 SUCCEEDED {REPO} {URL}\n")
        assert run("cancel", "1")[0] == 1
        assert run("status", "99")[0] == run("cancel", "99")[0] == 1
        assert [job.number for job, _ in running.compute.launches] == [1]
        assert running.engine.get(2).session_id is None


# CLI-10 API-5
def test_cancel_running(running: Running) -> None:
    with running.serve() as core:
        assert outpost(core, running.token, *SUBMIT, prompt=PROMPT)[0] == 0
        running.until(1, State.STARTING)
        waiting = start(core, running.token, "status", "1", "--wait")
        assert outpost(core, running.token, "cancel", "1")[0] == 0
        code, out, _ = finish(waiting)
        assert (code, out) == (1, f"1 CANCELLED {REPO}\n")


# API-6
def test_core_is_only_writer(running: Running, token: Path) -> None:
    db = ("--db", str(running.path))
    commands = (
        (*SUBMIT, *db),
        ("status", "1", *db),
        ("cancel", "1", *db),
        ("budget", *db),
        ("budget", "--set-cents", "9", *db),
    )

    def local(args: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["outpost", *args], input=PROMPT, capture_output=True, text=True
        )

    with running.serve() as core:
        assert outpost(core, token, *SUBMIT, prompt=PROMPT)[0] == 0
        for args in commands:
            refused = local(args)
            assert refused.returncode == 1 and "--core" in refused.stderr
        started = Future[tuple[int, int]]()
        with pytest.raises(CoreRunning):
            run_core(
                running.path,
                SecretStr(SECRET),
                POLICY,
                running.remote.app(),
                Fake(),
                {},
                address=LOCAL,
                cert=running.cert,
                key=running.key,
                stop=Event(),
                owner_port=0,
                worker_port=0,
                started=started,
            )
        with pytest.raises(CoreRunning):
            started.result(timeout=0)
        assert running.engine.daily_budget() == 100
        with pytest.raises(TaskNotFound):
            running.engine.get(2)
    assert [local(args).returncode for args in commands] == [0] * 5


# API-6
def test_lock_follows_links(tmp_path: Path) -> None:
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path / "db")
    with core_lock(tmp_path / "db"), pytest.raises(CoreRunning), core_lock(alias):
        pass
    with core_lock(alias):
        pass


# API-6
def test_core_waits_for_local_command(tmp_path: Path) -> None:
    path = tmp_path / "db"
    with owner_lock(path), owner_lock(path):
        with pytest.raises(CoreRunning), core_lock(path):
            pass
    with core_lock(path):
        pass


# CLI-10
def test_service_mode_needs_no_core_extra(token: Path, tmp_path: Path) -> None:
    for name in ("sqlalchemy", "fastapi"):
        (tmp_path / f"{name}.py").write_text("raise ModuleNotFoundError")
    with serving(Service((200, view()))) as core:
        result = subprocess.run(
            ["outpost", "status", "1", "--core", core, "--token-file", str(token)],
            capture_output=True,
            text=True,
            env=os.environ | {"PYTHONPATH": str(tmp_path)},
        )
    assert result.stdout == f"1 SUCCEEDED {REPO} {URL}\n"


# CLI-15
def test_file_commands(token: Path, tmp_path: Path) -> None:
    source = tmp_path.resolve() / "sample.bin"
    target = source.with_name("copy")
    data = bytes(range(256)) * 4096
    source.write_bytes(data)
    service = Service(
        (201, b""), (200, [{"name": source.name, "size": len(data)}]), (200, data)
    )
    with serving(service) as core:
        assert invoke(core, token, "send", "1", str(source)) == (0, "", "")
        assert service.requests == [
            ("PUT", "/tasks/1/files/sample.bin", f"Bearer {SECRET}", data)
        ]
        assert invoke(core, token, "files", "1") == (0, "sample.bin 1048576\n", "")
        assert invoke(core, token, "fetch", "1", source.name, str(target)) == (
            0,
            "",
            "",
        )
        assert target.read_bytes() == data and target.stat().st_mode & 0o077 == 0
        target.write_bytes(b"original")
        assert invoke(core, token, "fetch", "1", source.name, str(target))[0] == 1
        assert target.read_bytes() == b"original"
        assert not list(target.parent.glob(".outpost-*"))


# CLI-16
def test_file_refusal(token: Path, tmp_path: Path) -> None:
    path = tmp_path.resolve() / "original"
    path.write_bytes(b"x" * (1 + (1 << 20)))
    link = path.with_name("link")
    small = path.with_name("small")
    small.write_bytes(b"x")
    link.symlink_to(small)
    hard = path.with_name("hard")
    hard.hardlink_to(small)
    clean = path.with_name("clean")
    clean.write_bytes(b"safe")
    parent = path.with_name("alias")
    parent.symlink_to(path.parent)
    service = Service(
        (200, [{"name": "bad\x1b[6n", "size": 1}]),
        None,
        (200, path.read_bytes()),
        (200, b"bad"),
    )
    with serving(service) as core:
        for source in (path, link, hard, parent / clean.name):
            assert invoke(core, token, "send", "1", str(source))[0] == 1
        assert invoke(core, token, "fetch", "1", "../x", str(path))[0] != 0
        assert not service.requests
        code, out, err = invoke(core, token, "files", "1")
        assert code == 1 and not out and "bad" not in err
        for target in (
            path.with_name("lost"),
            path.with_name("huge"),
            link,
            parent / "unsafe",
        ):
            assert invoke(core, token, "fetch", "1", "x", str(target))[0] == 1
            assert target.is_symlink() or not target.exists()
        assert path.stat().st_size == 1 + (1 << 20)
        assert small.read_bytes() == b"x"


# CLI-16
def test_send_failure(token: Path, tmp_path: Path) -> None:
    source = tmp_path.resolve() / "sample"
    source.write_bytes(b"")
    service = Service(None, (409, b""), (507, b""))
    with serving(service) as core:
        for message in ("unknown", "exists", "quota"):
            code, out, err = invoke(core, token, "send", "1", str(source))
            assert code == 1 and not out and message in err
    assert len(service.requests) == 3


# CLI-16
def test_interrupted_fetch(token: Path, tmp_path: Path) -> None:
    target = tmp_path.resolve() / "missing"
    with serving(Service((200, b"abc")), truncate=True) as core:
        code, out, err = invoke(core, token, "fetch", "1", "x", str(target))
        assert code == 1 and not out and "Incomplete" in err
        assert not target.exists()


# CLI-16
def test_send_owner_token(token: Path) -> None:
    service = Service((201, b""))
    with serving(service) as core:
        code, out, err = invoke(core, token, "send", "1", str(token))
        assert code == 1 and not out and "owner token" in err
    assert not service.requests


# CLI-16
def test_token_names(token: Path, tmp_path: Path) -> None:
    source = tmp_path.resolve() / SECRET
    source.write_bytes(b"safe")
    with serving(Service((201, b""))) as core:
        assert invoke(core, token, "send", "1", str(source))[0] == 1
    with serving(Service((200, [{"name": SECRET, "size": 1}]))) as core:
        code, out, err = invoke(core, token, "files", "1")
        assert code == 1 and SECRET not in out + err


# CLI-16
def test_download_swap(tmp_path: Path) -> None:
    from outpost.surfaces.cli.files import save

    target = tmp_path / "download"

    def swap(fd: int) -> None:
        for item in tmp_path.iterdir():
            if item.is_file():
                item.unlink()
                item.symlink_to("substitute")

    with patch.object(os, "fsync", side_effect=swap):
        try:
            save(target, b"data")
        except client.ServiceError:
            assert not target.is_symlink() and not target.exists()
        else:
            assert not target.is_symlink() and target.read_bytes() == b"data"
