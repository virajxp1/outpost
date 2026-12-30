"""The live core for a real repository, as `live.run` builds it.

Only GitHub, OpenRouter, the npm registry, Docker and OpenCode are replaced. The core,
its HTTPS listeners, its queue and the worker process are the real ones.
"""

import json
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from typing import Any
from unittest.mock import Mock, patch

import pytest
from pydantic import SecretStr
from support_live import REAL_MODEL, GitHub, Reply, key_info, live_folder, rehearsal
from support_long import Step, turn
from support_packages import Standin, certificate, entry, lockfile, package
from test_live_core import CHECK, enable_discord
from test_repositories import NUMBER, REPO

from outpost import live
from outpost.adapters.compute import docker
from outpost.adapters.compute.docker import DockerError
from outpost.features.dependencies import Dependencies
from outpost.features.keep_awake import KeepAwake
from outpost.features.local import LocalCompute
from outpost.kernel.images import IMAGES, Environment
from outpost.kernel.stops import Fault, check_text
from outpost.kernel.tasks import FINAL, State, TaskRequest, TaskView
from outpost.surfaces.cli.client import Client, read_token
from outpost.surfaces.discord import DiscordConfig

PAGE = "page.ts"
WORKFLOW = """on: [push, pull_request]
permissions:
  contents: read
jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - run: npm ci
"""
FILES = {
    ".github/workflows/check.yml": WORKFLOW,
    ".gitignore": "node_modules\n",
    "package.json": '{"name": "web", "version": "1.0.0"}\n',
    "package-lock.json": lockfile({"node_modules/left-pad": entry()}),
    PAGE: "export const price = 1\n",
}
INSTALLED = "grep -q tarball node_modules/left-pad/file"
KNOWN = f"! grep -q broken {PAGE}"
OWNER = {"image": "node-22-alpine", "folders": ["."], "checks": [INSTALLED, KNOWN]}
REAL_KEY = {"limit": 2, "limit_reset": "daily"}
WORKER = str(Path(__file__).with_name("standin_worker.py"))


@pytest.fixture
def remote() -> GitHub:
    return GitHub()


@pytest.fixture
def folder(
    tmp_path: Path, remote: GitHub, fake_validation_cli: Path
) -> Generator[Path]:
    settings = {
        "worker": "real",
        "model": REAL_MODEL,
        "daily_cents": 200,
        "environment": OWNER,
    }
    root = live_folder(tmp_path, remote, FILES, **settings)
    with (
        patch.object(live, "SERVED", {(REPO, NUMBER): live.WORKERS}),
        # Never start the real caffeinate.
        patch.object(live, "KeepAwake", partial(KeepAwake, platform="linux")),
    ):
        yield root


def change(folder: Path, **fields: object) -> None:
    path = folder / "live.json"
    settings = json.loads(path.read_text()) | fields
    kept = {name: value for name, value in settings.items() if value is not None}
    path.write_text(json.dumps(kept))


def script(text: str) -> list[str]:
    steps: list[Step] = [
        ("shell", {"command": "ls"}),
        ("write", {"path": PAGE, "content": text}),
        "Done.",
    ]
    return [turn(index, step, REAL_MODEL) for index, step in enumerate(steps)]


@contextmanager
def registry(folder: Path) -> Generator[Standin]:
    server = Standin(certificate(folder))
    server.serve((package(), b"tarball"))
    replaced = partial(Dependencies, registry=server.registry())
    with server.running(), patch.object(live, "Dependencies", replaced):
        yield server


def finish(folder: Path, url: str) -> TaskView:
    """Submit one task as the owner would and wait for its end."""
    owner = Client(url, read_token(folder / live.OWNER_TOKEN))
    number = owner.submit(
        TaskRequest(
            repository=REPO,
            prompt="Change the price.",
            budget_cents=50,
            time_limit_seconds=2700,
        )
    ).number
    deadline = monotonic() + 50  # Less than the 60 seconds of the silence rule.
    while (task := owner.status(number)).state not in FINAL:
        assert monotonic() < deadline, task
        sleep(0.1)
    return task


def serve(folder: Path) -> TaskView:
    stop, ended = Event(), list[TaskView]()

    def work(url: str) -> None:
        try:
            ended.append(finish(folder, url))
        finally:
            stop.set()

    command = (sys.executable, WORKER)
    with patch.object(live, "LocalCompute", partial(LocalCompute, command=command)):
        live.run(folder, stop, lambda url: Thread(target=work, args=(url,)).start())
    (task,) = ended
    return task


# LIVE-11 CHECK-6 INSTALL-1
def test_real_task_returns_a_draft(
    folder: Path, remote: GitHub, fake_validation_cli: Path
) -> None:
    base = dict(remote.refs)
    text = script("export const price = 2\n")
    with registry(folder.parent) as npm, rehearsal(remote, text, **REAL_KEY) as model:
        task = serve(folder)
    assert (task.state, task.reason) == (State.SUCCEEDED, None)
    assert task.draft_url == f"https://github.com/{REPO}/pull/1" and not model.replies
    (pull,) = remote.pulls
    assert pull["draft"] and pull["head"]["ref"] == "outpost/1"
    # The core wrote this from the owner's settings.
    assert INSTALLED in pull["body"] and KNOWN in pull["body"]
    assert remote.refs == base | {"outpost/1": pull["head"]["sha"]}
    assert not remote.tokens
    # Every container got the file that the core had downloaded once.
    assert npm.paths == [package().path]
    assert (folder / "packages/files" / package().digest).read_bytes() == b"tarball"
    # The model got the tools and limits for real repositories.
    chats = [body for _, _, body, _ in model.requests if body]
    assert len(chats) == 3
    for body in chats:
        names = [tool["function"]["name"] for tool in body["tools"]]
        assert names == ["edit", "write", "shell"] and body["max_tokens"] == 4096
        assert body["provider"]["zdr"] is True
        prompt = json.dumps(body["messages"])
        assert all(json.dumps(check)[1:-1] in prompt for check in (INSTALLED, KNOWN))
    log = fake_validation_cli.read_text()
    assert '"ps"' in log  # The core confirmed that no container is left.


# LIVE-11 TASK-21
@pytest.mark.parametrize("base", [True, False])
def test_failed_check_ends_a_real_task_with_its_reason(
    folder: Path, remote: GitHub, base: bool
) -> None:
    if base:
        change(folder, environment=OWNER | {"checks": [INSTALLED, "exit 1"]})
    text = script("broken\n")
    with registry(folder.parent), rehearsal(remote, text, **REAL_KEY) as model:
        task = serve(folder)
    assert task.state == State.FAILED
    assert task.reason == check_text(2, Fault.FAILED, base=base)
    assert not remote.pulls and list(remote.refs) == [remote.default]
    assert len(model.replies) == (3 if base else 0)  # The base costs no model call.


# LIVE-9 LIVE-11
@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"worker": None}, 'Set worker in live.json to "disposable" or "real"'),
        ({"worker": "Real"}, "worker (Input should be 'disposable' or 'real')"),
        ({"worker": "disposable"}, "worker is disposable, so remove environment"),
        ({"environment": None}, "worker is real, so add environment"),
        ({"worker": None, "environment": None}, "Set worker in live.json"),
        ({"environment": {}}, "environment.checks, environment.image"),
        ({"environment": OWNER | {"image": "node"}}, "use node-22-alpine"),
        ({"environment": OWNER | {"folders": ["../x"]}}, "invalid install folder"),
        ({"environment": OWNER | {"checks": []}}, "environment.checks"),
        ({"environment": OWNER | {"checks": ["a\nb"]}}, "one line of up to 200"),
        ({"environment": OWNER | {"check_seconds": 600}}, "over the 15 minutes"),
        ({"environment": OWNER | {"network": "on"}}, "environment.network"),
        ({"model": "vendor/live-model"}, f"model must be {REAL_MODEL}"),
        ({"input_price": 50}, "input_price must be 10 and output_price 50"),
        ({"output_price": 40}, "input_price must be 10 and output_price 50"),
        ({"daily_cents": 201}, "daily_cents must be at most 200"),
    ],
)
def test_unclear_settings_stop_the_start(
    folder: Path, remote: GitHub, fields: dict[str, object], message: str
) -> None:
    change(folder, **fields)
    refuse_start(folder, remote, message)
    assert not (folder / live.QUEUE).exists()


def refuse_start(folder: Path, remote: GitHub, message: str) -> None:
    with rehearsal(remote, **REAL_KEY) as model, pytest.raises(Exception) as error:
        live.run(folder, Event(), lambda _: None)
    assert message in live.explain(error.value)
    assert not remote.calls and not model.requests


# LIVE-2 LIVE-11
def test_missing_image_stops_the_start(folder: Path, remote: GitHub) -> None:
    reference = IMAGES["node-22-alpine"].reference

    def call(*args: str) -> str:
        if args[-1] == reference:
            raise DockerError("no such image")
        return "arm64"

    with patch.object(docker, "_call", call):
        refuse_start(folder, remote, f"Start Docker and pull {reference}")


# LIVE-11 REAL-9
@pytest.mark.parametrize(
    ("key", "message"),
    [({}, "reset daily"), ({"limit": 5, "limit_reset": "daily"}, r"to \$2")],
)
def test_real_worker_needs_its_own_key(
    folder: Path, remote: GitHub, key: dict[str, Any], message: str
) -> None:
    with rehearsal(remote, **key) as model, pytest.raises(ValueError, match=message):
        live.run(folder, Event(), lambda _: None)
    assert not remote.calls and len(model.requests) == 1


# LIVE-12
@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (lambda: Reply(key_info(limit=5, limit_reset="daily")), "limit to $2"),
        (lambda: Reply(key_info(limit=2, limit_reset=None)), "reset daily"),
        (lambda: Reply(b"", 401), "OpenRouter rejected the key"),
    ],
)
def test_key_is_checked_again_before_each_task(
    folder: Path, remote: GitHub, reply: Callable[[], Reply], reason: str
) -> None:
    """The owner can widen or delete the key while the core runs."""
    with rehearsal(remote, **REAL_KEY) as model:
        model.key = reply
        task = serve(folder)
    assert task.state == State.FAILED and reason in (task.reason or "")
    assert not remote.pulls and not any(body for _, _, body, _ in model.requests)


# LIVE-12
def test_task_waits_while_the_key_cannot_be_checked(
    folder: Path, remote: GitHub
) -> None:
    text = script("export const price = 2\n")
    with registry(folder.parent), rehearsal(remote, text, **REAL_KEY) as model:
        answers = [Reply(b"", 503), Reply(b"{"), Reply(b"{}")]
        good = model.key
        assert good
        model.key = lambda: answers.pop(0) if answers else good()
        task = serve(folder)
    assert task.state == State.SUCCEEDED and not answers


# LIVE-12
def test_stop_does_not_wait_for_a_stalled_key_check(
    folder: Path, remote: GitHub
) -> None:
    """The core must end before its workers and GitHub access do."""
    stop, stalled, release = Event(), Event(), Event()

    def stall() -> None:
        stalled.set()
        release.wait(40)  # Longer than the core may take to stop.

    def work(url: str) -> None:
        model.on_connect = stall
        owner = Client(url, read_token(folder / live.OWNER_TOKEN))
        task = TaskRequest(
            repository=REPO, prompt="Test", budget_cents=50, time_limit_seconds=2700
        )
        owner.submit(task)
        assert stalled.wait(20)
        stop.set()

    with rehearsal(remote, **REAL_KEY) as model:
        try:
            live.run(folder, stop, lambda url: Thread(target=work, args=(url,)).start())
            assert stalled.is_set() and not release.is_set()
        finally:
            release.set()
    assert not remote.tokens


# LIVE-12
@pytest.mark.parametrize("stopped", [True, False])
def test_key_check_gives_up_and_closes_its_call(stopped: bool) -> None:
    stop, closed = Event(), Event()

    def ask(*_: object, abort: Event, **__: object) -> None:
        if stopped:
            stop.set()
        assert abort.wait(10)
        closed.set()

    check = live._key_check(  # pyright: ignore[reportPrivateUsage]
        SecretStr("key"), None, accepted=False, stop=stop
    )
    seconds = 10 if stopped else 0.1
    with (
        patch.object(live, "check_key", ask),
        patch.object(live, "_KEY_SECONDS", seconds),
        pytest.raises(OSError, match="could not confirm"),
    ):
        check()
    assert closed.wait(5)


# LIVE-11
def test_shared_package_folder_stops_the_start(folder: Path, remote: GitHub) -> None:
    (folder / live.PACKAGES).mkdir()
    (folder / live.PACKAGES).chmod(0o755)
    refuse_start(folder, remote, "Only you may have access to packages")
    assert not (folder / live.QUEUE).exists()


# LIVE-11 REAL-9
def test_real_worker_accepts_no_other_key_limits(folder: Path, remote: GitHub) -> None:
    with rehearsal(remote) as model, pytest.raises(live.SetupError, match="limits"):
        live.run(folder, Event(), lambda _: None, accept_limits=lambda _: None)
    assert not remote.calls and not model.requests


# LIVE-6 LIVE-11
def test_discord_defaults_follow_the_worker(folder: Path, remote: GitHub) -> None:
    def limits(profile: live.Profile) -> tuple[int, int]:
        found = live._discord(folder, live.load(folder), profile)  # pyright: ignore[reportPrivateUsage]
        assert isinstance(found, DiscordConfig)
        return found.time_limit_seconds, found.budget_cents

    enable_discord(folder)
    change(folder, discord={"owner": "11", "channel": "22"})
    assert limits(live.REAL) == (45 * 60, 50)
    assert limits(live.DISPOSABLE) == (120, 10)
    enable_discord(folder, budget_cents=51)
    refuse_start(folder, remote, "discord.budget_cents must be at most 50")
    # The container ends after 60 minutes, whatever the task may use.
    enable_discord(folder, budget_cents=50, time_limit_seconds=3601)
    refuse_start(folder, remote, "discord.time_limit_seconds must be at most 3600")
    enable_discord(folder, budget_cents=50, time_limit_seconds=3600)
    assert limits(live.REAL) == (3600, 50)


# LIVE-4
def test_disposable_check_refuses_the_real_worker(folder: Path, remote: GitHub) -> None:
    with rehearsal(remote) as model, patch("signal.signal"):
        with pytest.raises(SystemExit, match='needs "worker": "disposable"'):
            CHECK.main([str(folder), "--live"])
    assert not remote.calls and not model.requests


# LIVE-9
def test_real_worker_serves_no_other_repository(folder: Path, remote: GitHub) -> None:
    with patch.object(live, "SERVED", {(REPO, NUMBER + 1): live.WORKERS}):
        refuse_start(folder, remote, "works only on")


# LIVE-11
def test_one_environment_reaches_every_part(folder: Path, remote: GitHub) -> None:
    change(folder, environment=OWNER | {"folders": ["web"], "check_seconds": 77})
    wanted = Environment(
        image="node-22-alpine",
        folders=("web",),
        checks=(INSTALLED, KNOWN),
        check_seconds=77,
    )
    compute, packages = Mock(side_effect=live.SetupError("Halt")), Mock()
    with (
        patch.object(live, "LocalCompute", compute),
        patch.object(live, "Dependencies", packages),
        rehearsal(remote, **REAL_KEY),
        pytest.raises(live.SetupError, match="Halt"),
    ):
        live.run(folder, Event(), lambda _: None)
    assert compute.call_args.kwargs["environment"] == wanted
    assert compute.call_args.kwargs["real_repository"] is True
    assert packages.call_args.args[1] == wanted.folders
