"""The worker for real repositories: many turns, bigger limits, one result."""

import json
import os
import re
import subprocess
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from string import ascii_letters, digits
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, call, patch

import pytest
from support_long import (
    FILES,
    LINK,
    NEW,
    PAGE,
    FakeOpenCode,
    commit,
    sent_calls,
    steps,
    turn,
)
from support_worker import AUTHOR

from outpost.adapters import git as git_adapter
from outpost.adapters.compute.devcontainer import (
    MAX_BYTES,
    MAX_FILES,
    Snapshot,
    Worker,
)
from outpost.adapters.compute.docker import (
    REAL,
    CommandFailed,
    DockerError,
    ImageMissing,
)
from outpost.adapters.git import (
    MAX_CHANGE_BYTES,
    MAX_CHANGED_FILES,
    RULES,
    BundleError,
    ChangeRefused,
    git,
)
from outpost.features import events
from outpost.kernel.chat import parse_chat
from outpost.kernel.images import IMAGES, Environment
from outpost.kernel.spending import REAL_REPOSITORY
from outpost.kernel.stops import NAME_RULE, Stop, Stopped
from outpost.kernel.tasks import owner_reason
from outpost.worker import main, opencode, packages, real, repository
from outpost.worker.opencode import COMMAND_SECONDS, Agent
from outpost.worker.repository import (
    Base,
    checkout_real,
    commit_files,
    committed,
    valid_path,
)

MODEL = "vendor/model"
MOST = 192 << 10
CHECK = "echo npm run lint"
NODE = Environment(image="node-22-alpine", checks=(CHECK,))


def stopped(reason: Stop) -> Any:
    return pytest.raises(Stopped, match=f"^{re.escape(reason.value)}$")


class Workspace:
    """Run the worker's container commands in a local folder."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def load(self, snapshot: Snapshot) -> None:
        for name, data, executable in snapshot.files:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o755 if executable else 0o644)

    def run(
        self,
        command: tuple[str, ...],
        *,
        data: bytes = b"",
        most: int = 1 << 20,
        seconds: float = 60,
    ) -> bytes:
        if command == real.STOP_ALL:
            return b""
        # Keep macOS from adding its own files to an archive.
        env = os.environ | {"COPYFILE_DISABLE": "1"}
        done = subprocess.run(
            command, cwd=self.root, input=data, capture_output=True, env=env
        )
        assert len(done.stdout) <= most
        if done.returncode:
            raise CommandFailed("command failed")
        return done.stdout

    def freeze_outputs(self) -> bytes:
        return b""


PASSED = ["checkout", "checking the base", "editing", "checking the change"]

type Work = Callable[[Path], object]


def note(seen: SimpleNamespace, action: str, body: bytes) -> None:
    match action:
        case "log":
            seen.logs.append(body.decode())
        case "stop":
            seen.logs.append(body.decode())
            seen.stops.append(body.decode())
        case "activity":
            seen.reports.append(json.loads(body))
        case "checkpoint" | "result" | "checked":
            seen.uploads[action] = body
        case "ready":
            seen.ready = True
        case _:
            pass


def execute(
    tmp_path: Path,
    work: Work,
    *,
    deny: str = "",
    lost: str = "",
    script: list[Any] | None = None,
    prompt: str = "Fix the price.",
    files: bytes = b"[]",
    environment: Environment = NODE,
) -> SimpleNamespace:
    """Run one session. `work` changes the container's files after the last turn."""
    base, bundle = commit(tmp_path / "source")
    folders: list[Path] = []  # One for each container, in order.
    script = script or steps()
    seen = SimpleNamespace(
        folders=folders,
        base=base,
        source=tmp_path / "source",
        chats=[],
        logs=[],
        stops=[],
        reports=[],
        uploads={},
        text="",
        ready=False,
        failure=None,
    )

    def send(action: str, body: bytes) -> bytes:
        if action == deny:
            raise PermissionError(action)
        if action == lost:
            raise OSError(action)
        note(seen, action, body)
        if action == "model":
            seen.chats.append(json.loads(body))
            index = len(seen.chats) - 1
            return json.dumps({"text": turn(index, script[index], MODEL)}).encode()
        return files if action == "files" else bundle

    @contextmanager
    def launch(snapshot: Snapshot) -> Generator[Worker]:
        folder = tmp_path / f"container-{len(folders)}"
        folder.mkdir()
        folders.append(folder)
        space = Workspace(folder)
        space.load(snapshot)
        yield cast(Worker, cast(Any, space))

    with patch.object(main, "server") as server:
        agent = server.return_value.__enter__.return_value
        agent.exited.return_value = False

        def drive(text: str, model: Callable[[bytes], bytes], calls: int) -> None:
            seen.text = text
            assert calls == 40
            seen.agent = FakeOpenCode(text)
            seen.agent.converse(model)
            work(folders[-1])

        agent.converse.side_effect = drive
        try:
            main.run_real(
                send,
                base,
                prompt,
                launch=launch,
                live_model=MODEL,
                environment=environment,
                activity=lambda: None,
            )
        except Exception as error:
            seen.failure = error
    return seen


# INSTALL-6
def test_packages_come_before_the_agent(tmp_path: Path) -> None:
    folders = Environment(image="node-22-alpine", folders=(".", "web"), checks=(CHECK,))
    order: list[str] = []
    listed = {"/a/-/a-1.0.0.tgz": "0" * 128}

    def note(name: str, result: object = None) -> Callable[..., object]:
        return lambda *_: order.append(name) or result

    projects = {"package.json": b"{}", "web/package.json": b"{}"}
    with (
        patch.dict(FILES, projects),
        patch.object(packages, "listed", side_effect=note("listed", listed)),
        patch.object(packages, "install", side_effect=note("install")) as install,
    ):
        seen = execute(tmp_path, edit, environment=folders)
    assert seen.failure is None and order == ["listed", *["install"] * 3]
    assert install.call_args.args[2:4] == (listed, (".", "web"))
    assert seen.logs == [
        *("checkout", "checking the base", "installing", "editing"),
        "checking the change",
    ]
    assert "Node 22 and npm are available." in seen.text
    assert "already installed in: the root folder, web." in seen.text


# INSTALL-7
def test_tracked_packages_stop_before_any_download(tmp_path: Path) -> None:
    folders = Environment(image="node-22-alpine", folders=(".",), checks=(CHECK,))
    names = {"node_modules/own/a.js": b"x", ".gitignore": b"dist\n"}
    with (
        patch.dict(FILES, names),
        patch.object(packages, "listed") as listed,
    ):
        seen = execute(tmp_path, edit, environment=folders)
    assert seen.logs[-1] == Stop.TRACKED.value and not listed.called


# INSTALL-9
def test_owner_reads_the_command_for_a_missing_image() -> None:
    logs: list[bytes] = []
    reference = IMAGES["node-22-alpine"].reference
    with (
        patch.object(main, "_run_real", side_effect=ImageMissing(reference)),
        pytest.raises(ImageMissing),
    ):
        main.run_real(
            lambda _, body: logs.append(body) or b"",
            "a" * 40,
            "Fix it.",
            launch=MagicMock(),
            environment=NODE,
            live_model=MODEL,
            activity=lambda: None,
        )
    (reason,) = logs
    text = events.stop_reason(reason)
    assert text and text.endswith(f"Run: docker pull {reference}")
    assert owner_reason(text) == text  # Not cut.


# TASK-21
@pytest.mark.parametrize(
    ("answers", "sent"),
    [
        ([None], 1),
        ([OSError(), None], 2),
        ([PermissionError()], 1),  # The session is closed.
        ([OSError()] * 3, 3),
    ],
)
def test_lost_answer_does_not_lose_the_reason(
    answers: list[Exception | None], sent: int
) -> None:
    request = MagicMock(side_effect=answers)
    with (
        patch.object(main, "_run_real", side_effect=Stopped(Stop.CALLS)),
        patch.object(main, "sleep"),
        pytest.raises(Stopped),
    ):
        main.run_real(
            request,
            "a" * 40,
            "Fix it.",
            launch=MagicMock(),
            environment=NODE,
            live_model=MODEL,
            activity=lambda: None,
        )
    assert request.call_args_list == [call("stop", Stop.CALLS.value.encode())] * sent


def edit(folder: Path) -> None:
    (folder / PAGE).write_text(NEW)


# REAL-1 REAL-6
def test_long_session(tmp_path: Path) -> None:
    script = steps()
    seen = execute(tmp_path, edit, script=script)
    assert seen.failure is None and len(seen.chats) == len(script) == 15
    # The core sees exactly the calls that the model made.
    history = seen.chats[-1]["messages"]
    calls = [m["tool_calls"][0]["function"] for m in history if "tool_calls" in m]
    assert [call["arguments"] for call in calls] == sent_calls(script)
    for chat in seen.chats:
        assert parse_chat(chat, real.TOOLS)[0] == MODEL
    source, tip = seen.source, seen.uploads["result"].splitlines()[1].split()[0]
    assert seen.uploads["checkpoint"] == seen.uploads["result"]
    assert list(seen.uploads) == ["checked", "checkpoint", "result"]
    assert seen.uploads["checked"] == tip
    git(source, "bundle", "unbundle", "-", data=seen.uploads["result"])
    tip = tip.decode()
    assert git(source, "rev-parse", f"{tip}^").decode().strip() == seen.base
    changed = git(source, "diff", "--name-only", "-z", seen.base, tip).decode()
    assert changed == PAGE + "\0"
    # The link stays in the commit although the container never had it.
    assert git(source, "ls-tree", tip, LINK).startswith(b"120000 ")
    assert seen.logs == PASSED


# REAL-2
def test_prompt_lists_names_only(tmp_path: Path) -> None:
    text = execute(tmp_path, edit).text
    assert text.startswith("Fix the price.\n") and "Keep prices whole." in text
    assert all(f"\n{name}\n" in text for name in FILES)
    assert "A shop." not in text and "price = 1" not in text
    assert "refuses a change to dependencies" in text
    assert "npm run lint" in text and "40 model calls" in text
    assert f"\n{LINK} (symbolic link, left out)\n" in text
    assert "Your commands can read /inbox/NAME" in text


# REAL-2
def test_prompt_is_bounded() -> None:
    names = {f"{n:04}/{'a' * 40}.txt": b"" for n in range(2000)}
    text = real.instructions("Do it.", Base(Snapshot.of(names)), NODE)
    listed = [line for line in text.splitlines() if line.endswith("a.txt")]
    assert sum(len(line) + 1 for line in listed) <= 16 << 10
    assert f"{2000 - len(listed)} more" in text
    with stopped(Stop.PROMPT):
        real.instructions("x" * MOST, Base(Snapshot.of({})), NODE)


def replace(root: Path, name: str) -> None:
    (root / name).unlink()
    (root / name).symlink_to("/x")


REFUSED: dict[str, tuple[Work, Stop]] = {
    "none": (lambda _: None, Stop.UNCHANGED),
    "only-ignored": (lambda r: put(r, "node_modules/x/a.js"), Stop.UNCHANGED),
    "link-for-file": (lambda r: replace(r, PAGE), Stop.LINK),
    "new-link": (lambda r: (r / "new").symlink_to(PAGE), Stop.LINK),
    "file-for-link": (lambda r: put(r, LINK), Stop.LINK),
    "folder-for-link": (lambda r: put(r, f"{LINK}/new.ts"), Stop.LINK),
    "pipe": (lambda r: os.mkfifo(r / "pipe"), Stop.LINK),
    "space": (lambda r: put(r, "a b"), Stop.NAME),
    "git": (lambda r: put(r, "x/.GIT/config"), Stop.NAME),
    "build": (lambda r: [put(r, f"dist/{n}.js") for n in range(21)], Stop.FILES),
    "total": (
        lambda r: [put(r, f"{n}.txt", "x" * 210_000) for n in range(5)],
        Stop.TOTAL,
    ),
}


def put(root: Path, name: str, text: str = "x\n") -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


# REAL-5
@pytest.mark.parametrize("kind", REFUSED)
def test_result_refused(tmp_path: Path, kind: str) -> None:
    work, reason = REFUSED[kind]
    seen = execute(tmp_path, work)
    assert isinstance(seen.failure, Stopped) and str(seen.failure) == reason.value
    assert seen.logs[-1] == reason.value and not seen.uploads
    assert seen.stops == [reason.value]  # The core ends the task at once.


# REAL-12
@pytest.mark.parametrize(
    ("name", "text", "rule"),
    [
        ("api/package-lock.json", "{}", "dependencies"),
        (".github/workflows/check.yml", "x", "ci"),
        ("AGENTS.md", "x", "instructions"),
        ("api/.hidden", "x", "hidden"),
        ("logo.png", "\0", "text"),
        ("large.txt", "y" * 262_145, "size"),
        ("package.json", '{"dependencies": {"x": "1"}}', "package"),
        ("api/package.json", "{", "json"),
        ("new.sh", "x", "executable"),
    ],
)
def test_change_rules_apply_early(
    tmp_path: Path, name: str, text: str, rule: str
) -> None:
    """Say why at once, and never send work whose checks did not run."""

    def work(root: Path) -> None:
        put(root, name, text)
        if rule == "executable":
            (root / name).chmod(0o755)

    seen = execute(tmp_path, work)
    assert isinstance(seen.failure, ChangeRefused) and seen.failure.rule == rule
    assert seen.stops == [f"Change refused: {RULES[rule]}"]
    assert f'"{name}"' not in str(seen.logs)
    # The core could accept what the worker refused, and would then publish it.
    assert not seen.uploads
    # A worker without these rules changes nothing: the core has the same ones.
    (tmp_path / "again").mkdir()
    with patch.object(repository, "check_changes"):
        seen = execute(tmp_path / "again", work)
    assert "checkpoint" in seen.uploads
    with pytest.raises(ChangeRefused, match=re.escape(RULES[rule])):
        _validate(tmp_path / "check", seen)


def _validate(folder: Path, seen: SimpleNamespace) -> None:
    folder.mkdir()
    git(folder, "init", "--bare", "--template=", "--object-format=sha1")
    validate = cast(Any, git_adapter)._validate
    validate(folder, seen.uploads["checkpoint"], seen.base, 1)


# REAL-5
def test_edit_add_and_delete_together(tmp_path: Path) -> None:
    def work(root: Path) -> None:
        edit(root)
        put(root, "app/new[1].ts")
        put(root, "readme.md/now a folder".replace(" ", "-"))
        (root / "large.txt").unlink()
        put(root, "node_modules/left/pad.js")
        put(root, ".venv/bin/python")

    seen = execute(tmp_path, lambda r: ((r / "README.md").unlink(), work(r)))
    assert seen.failure is None and seen.logs == PASSED
    _validate(tmp_path / "check", seen)
    git(seen.source, "bundle", "unbundle", "-", data=seen.uploads["result"])
    tip = seen.uploads["result"].splitlines()[1].split()[0].decode()
    raw = git(seen.source, "diff", "--raw", "--no-renames", seen.base, tip).decode()
    rows = [(line.split()[1], line.split()[4:]) for line in raw.splitlines()]
    assert rows == [
        ("000000", ["D", "README.md"]),
        ("100644", ["M", PAGE]),
        ("100644", ["A", "app/new[1].ts"]),
        ("000000", ["D", "large.txt"]),
        ("100644", ["A", "readme.md/now-a-folder"]),
    ]
    (report,) = seen.reports
    assert report["path"] == "5 files" and report["truncated"]
    assert "+++ b/app/new[1].ts\n@@ -0,0 +1 @@\n+x\n--- a/large.txt\n" in report["diff"]


# REAL-5
def test_twenty_files_are_accepted(tmp_path: Path) -> None:
    seen = execute(tmp_path, lambda r: [put(r, f"new/{n}.ts") for n in range(20)])
    assert seen.failure is None and "result" in seen.uploads
    _validate(tmp_path / "check", seen)


# REAL-4
def test_core_refusal(tmp_path: Path) -> None:
    seen = execute(tmp_path, edit, deny="model")
    assert str(seen.failure) == Stop.REFUSED.value and not seen.uploads
    assert seen.logs[-1] == Stop.REFUSED.value
    # The core gives one answer for each reply that it withholds.
    assert f"{REAL_REPOSITORY.output_tokens:,} tokens" in Stop.REFUSED


# REAL-4
@pytest.mark.parametrize(
    ("deny", "reason"),
    [("base", Stop.BASE), ("checkpoint", Stop.FAILED), ("result", Stop.FAILED)],
)
def test_core_refuses_a_transfer(tmp_path: Path, deny: str, reason: Stop) -> None:
    assert execute(tmp_path, edit, deny=deny).logs[-1] == reason.value


# REAL-4
def test_provider_failure(tmp_path: Path) -> None:
    seen = execute(tmp_path, edit, lost="model")
    assert seen.logs[-1] == Stop.PROVIDER.value and not seen.uploads


# REAL-8
def test_history_leaves_no_room(tmp_path: Path) -> None:
    with patch.object(repository, "MAX_BASE_BYTES", 2 << 20):
        seen = execute(tmp_path, edit)
    assert seen.logs[-1] == Stop.HISTORY.value
    assert not seen.chats and not seen.uploads


# REAL-3
def test_shell_limit_is_hidden_and_fixed() -> None:
    agent, chat = FakeOpenCode(), real.Conversation(MODEL)
    chat.request(agent.body())
    agent.receive(chat.reply(turn(0, ("shell", {"command": "sleep 299"}))))
    # Longer than the worker's own wait, so OpenCode never moves it aside.
    assert agent.ran == [{"command": "sleep 299", "timeout": 360_000}]
    assert opencode.COMMAND_SECONDS == 300
    sent = json.loads(chat.request(agent.body()))
    assert "timeout" not in json.dumps(sent["messages"])


# REAL-3
@pytest.mark.parametrize(
    "extra", [{"timeout": 1}, {"background": True}, {"workdir": "/"}], ids=str
)
def test_model_cannot_set_shell_options(extra: dict[str, Any]) -> None:
    chat = real.Conversation(MODEL)
    chat.request(FakeOpenCode().body())
    with stopped(Stop.REPLY):
        chat.reply(turn(0, ("shell", {"command": "x"} | extra)))


def one_call() -> tuple[FakeOpenCode, real.Conversation]:
    agent, chat = FakeOpenCode(), real.Conversation(MODEL)
    chat.request(agent.body())
    agent.receive(chat.reply(turn(0, ("shell", {"command": "ls"}))))
    return agent, chat


# REAL-4
@pytest.mark.parametrize(
    "kind",
    ["summary", "notice", "date", "dropped", "changed", "tools", "model", "field"],
)
def test_unknown_request(kind: str) -> None:
    agent, chat = one_call()
    change: dict[str, object] = {}
    match kind:
        case "summary":
            agent.messages.append({"role": "user", "content": "Summarize."})
        case "notice":
            text = "<background-result>done</background-result>"
            agent.messages.append({"role": "user", "content": text})
        case "date":
            agent.messages.append({"role": "user", "content": "Today's date is now:"})
        case "dropped":
            del agent.messages[2:]
        case "changed":
            call = agent.messages[2]["tool_calls"][0]["function"]
            call["arguments"] = '{"command":"other","timeout":360000}'
        case "tools":
            change = {"tools": []}
        case "model":
            change = {"model": "other"}
        case _:
            change = {"temperature": 1}
    with stopped(Stop.REQUEST):
        chat.request(agent.body(**change))


# REAL-4
def test_request_size_counts_escapes() -> None:
    agent, chat = one_call()
    # Two bytes for UTF-8, but six in the JSON that the core measures.
    agent.messages[-1]["content"] = "ж" * 30_000
    assert len(chat.request(agent.body())) <= MOST
    agent.messages[-1]["content"] = "ж" * 33_000
    body = agent.body()
    assert len(body) < MOST
    with stopped(Stop.SIZE):
        chat.request(body)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Time moves only when the worker looks at the session."""
    fake = SimpleNamespace(now=0.0)
    time = SimpleNamespace(monotonic=lambda: fake.now)
    monkeypatch.setattr(opencode, "time", time)
    return fake


class Session:
    """An agent whose requests arrive after the given silences, in seconds."""

    def __init__(self, clock: SimpleNamespace, silences: list[float]) -> None:
        self.clock, self.silences = clock, silences
        self.sent: list[bytes] = []
        self.outcome = "succeeded"
        self.open = 0
        self.polls: list[str] = []
        self.broken: range = range(0)  # Polls that get no answer.
        process = MagicMock()
        process.poll.return_value = None
        self.agent = Agent(MagicMock(), "42", process, "secret")

    def api(self, path: str, data: object = None, *, most: int = 0) -> dict[str, Any]:
        if path == "session":
            return {"data": {"id": "s"}}
        if path.endswith("/prompt"):
            self.due = self.silences[0]
            return {}
        assert (
            most == 4 << 20
        )  # See test_largest_edit_fits_and_a_larger_reply_is_not_parsed.
        self.polls.append(path)
        self.clock.now += 1
        if len(self.polls) in self.broken:
            raise OSError("Invalid OpenCode reply")
        done = self.clock.now >= self.due and len(self.silences) == 1
        kind: dict[str, Any] = {"type": "assistant"}
        if done:
            kind = {"type": "idle", "outcome": self.outcome}
        return {"data": [kind]}

    def ready(self, *_: object) -> tuple[list[int], list[int], list[int]]:
        waiting = self.clock.now >= self.due and len(self.silences) > 1
        return ([1] if waiting else []), [], []

    @contextmanager
    def listen(self) -> Generator[MagicMock]:
        self.open += 1
        try:
            yield MagicMock()
        finally:
            self.open -= 1

    def receive(self, connection: object, limit: int) -> bytes:
        self.silences.pop(0)
        self.due = self.clock.now + self.silences[0]
        return b"request"

    def converse(self, calls: int = 40) -> None:
        def model(body: bytes) -> bytes:
            assert body == b"request"
            self.sent.append(body)
            return b"reply"

        with (
            patch.object(self.agent, "api", self.api),
            patch.object(self.agent, "_listen", self.listen),
            patch.object(self.agent, "_receive", self.receive),
            patch.object(opencode.select, "select", self.ready),
        ):
            self.agent.converse("prompt", model, calls)


# REAL-1
def test_five_minute_command(clock: SimpleNamespace) -> None:
    session = Session(clock, [0, 299, 299, 0])
    session.converse()
    assert len(session.sent) == 3 and session.open == 0
    assert all(path.endswith("/message?limit=1") for path in session.polls)


# REAL-4
def test_command_over_the_limit(clock: SimpleNamespace) -> None:
    session = Session(clock, [0, 302, 0])
    with stopped(Stop.COMMAND):
        session.converse()
    assert session.open == 0


# REAL-4
def test_stop_at_forty_calls(clock: SimpleNamespace) -> None:
    session = Session(clock, [0.0] * 41)
    session.converse()
    assert len(session.sent) == 40
    session = Session(clock, [0.0] * 42)
    with stopped(Stop.CALLS):
        session.converse()
    assert len(session.sent) == 40


# REAL-1
def test_failed_polls_do_not_end_the_session(clock: SimpleNamespace) -> None:
    """A command that uses every process leaves none for a poll."""
    session = Session(clock, [0, 200, 0])
    session.broken = range(3, 190)
    session.converse()
    assert len(session.sent) == 2


# REAL-4
def test_polls_that_never_recover(clock: SimpleNamespace) -> None:
    session = Session(clock, [0, 10_000, 0])
    session.broken = range(3, 10_000)
    with stopped(Stop.COMMAND):
        session.converse()
    assert 300 <= clock.now < 310


# REAL-4
def test_agent_failure(clock: SimpleNamespace) -> None:
    session = Session(clock, [0, 0])
    session.outcome = "failed"
    with stopped(Stop.AGENT):
        session.converse()


# REAL-3
def test_settings() -> None:
    settings: Any = real.config()
    assert settings["compaction"] == {"auto": False}
    rules = settings["permissions"]
    assert rules[0] == {"action": "*", "resource": "*", "effect": "deny"}
    assert [r["action"] for r in rules[1:]] == ["edit", "shell", "external_directory"]
    (model,) = settings["providers"]["fixture"]["models"].values()
    assert model["limit"] == {"context": MOST + 4096, "output": 4096}
    # The disposable repository keeps its own.
    (old,) = cast(Any, opencode.config())["providers"]["fixture"]["models"].values()
    assert old["limit"] == {"context": 65536, "output": 1024}


# REAL-7
@pytest.mark.parametrize("left", [1, 3600, 4199, 4200, 4201, 86_400])
def test_no_midnight(left: int) -> None:
    now = 20_001 * 86_400 - left
    zone = real.steady_zone(now, REAL.seconds)
    assert zone == ("Etc/GMT+12" if left <= 4200 else None)
    local = now - (12 * 3600 if zone else 0)
    # The same local day lasts for the container's whole life.
    assert local // 86_400 == (local + REAL.seconds) // 86_400


# REAL-7
def test_zone_reaches_only_the_agent() -> None:
    with patch.object(main, "time", return_value=20_001 * 86_400 - 60):
        assert main.real_environment().endswith(" TZ=Etc/GMT+12")


# REAL-8
def test_intake(tmp_path: Path) -> None:
    base, bundle = commit(tmp_path / "source")
    found = checkout_real(tmp_path / "objects.git", bundle, base)
    assert {name: data for name, data, _ in found.snapshot.files} == FILES
    assert found.links == {LINK} and found.rules == FILES["AGENTS.md"]


def grown(tmp_path: Path, files: dict[str, bytes]) -> tuple[Path, bytes, str]:
    source = tmp_path / "source"
    commit(source)
    for name, data in files.items():
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_bytes(data)
    git(source, "add", "-A")
    git(source, *AUTHOR, "commit", "-m", "more")
    base = git(source, "rev-parse", "HEAD").decode().strip()
    bundle = git(source, "bundle", "create", "--version=2", "-", "refs/heads/base")
    return tmp_path / "objects.git", bundle, base


# REAL-8
@pytest.mark.parametrize("count", [1993, 1994])
def test_file_count(tmp_path: Path, count: int) -> None:
    args = grown(tmp_path, {f"many/{n}": b"" for n in range(count)})
    if count + len(FILES) <= 2000:
        assert len(checkout_real(*args).snapshot.files) == 2000
    else:
        with stopped(Stop.INTAKE):
            checkout_real(*args)


# REAL-8
@pytest.mark.parametrize(
    ("files", "reason"),
    [
        ({f"{n}.bin": bytes(8 << 20) for n in range(4)}, Stop.INTAKE),
        ({"a b.txt": b""}, Stop.NAME),
        ({"line\nbreak": b""}, Stop.NAME),
        ({"-f": b""}, Stop.NAME),
    ],
    ids=["size", "space", "line", "option"],
)
def test_intake_refused(tmp_path: Path, files: dict[str, bytes], reason: Stop) -> None:
    with stopped(reason):
        checkout_real(*grown(tmp_path, files))


def linked(tmp_path: Path, links: dict[str, str]) -> tuple[Path, bytes, str]:
    source = tmp_path / "source"
    commit(source)
    for name, target in links.items():
        (source / name).unlink(missing_ok=True)
        (source / name).parent.mkdir(exist_ok=True)
        (source / name).symlink_to(target)
    git(source, "add", "-A")
    git(source, *AUTHOR, "commit", "-m", "links")
    base = git(source, "rev-parse", "HEAD").decode().strip()
    bundle = git(source, "bundle", "create", "--version=2", "-", "refs/heads/base")
    return tmp_path / "objects.git", bundle, base


# REAL-2
@pytest.mark.parametrize(
    "links",
    [
        {"AGENTS.md": "README.md"},
        {"AGENTS.md": "docs/../README.md"},
        {"AGENTS.md": "docs/rules", "docs/rules": "../README.md"},
    ],
    ids=["file", "dots", "chain"],
)
def test_linked_rules_reach_the_prompt(tmp_path: Path, links: dict[str, str]) -> None:
    found = checkout_real(*linked(tmp_path, links))
    text = real.instructions("Do it.", found, NODE)
    assert "The repository's AGENTS.md:\nA shop.\n" in text


# REAL-2
@pytest.mark.parametrize(
    "links",
    [
        {"AGENTS.md": "missing.md"},
        {"AGENTS.md": "app"},
        {"AGENTS.md": "../README.md"},
        {"AGENTS.md": "/etc/hosts"},
        {"AGENTS.md": "logo.png"},
        {"AGENTS.md": "other", "other": "AGENTS.md"},
    ],
    ids=["missing", "folder", "outside", "absolute", "binary", "loop"],
)
def test_linked_rules_refused(tmp_path: Path, links: dict[str, str]) -> None:
    with stopped(Stop.RULES):
        checkout_real(*linked(tmp_path, links))


# CHECK-3
def test_change_may_remove_what_a_linked_agents_file_names(tmp_path: Path) -> None:
    """The final files need no rules for an agent, so finished work must not stop."""
    repo, bundle, base = linked(tmp_path, {"AGENTS.md": "README.md"})
    checkout_real(repo, bundle, base)
    commit_files(repo, base, {"README.md": None})
    final = committed(repo)
    assert final.snapshot.get("README.md") is None and "AGENTS.md" in final.links


# REAL-8
def test_submodule_refused(tmp_path: Path) -> None:
    source = tmp_path / "source"
    base, _ = commit(source)
    git(source, "update-index", "--add", "--cacheinfo", f"160000,{base},module")
    git(source, *AUTHOR, "commit", "-m", "module")
    base = git(source, "rev-parse", "HEAD").decode().strip()
    bundle = git(source, "bundle", "create", "--version=2", "-", "refs/heads/base")
    with stopped(Stop.MODULE):
        checkout_real(tmp_path / "objects.git", bundle, base)


# REAL-8
def test_only_the_assigned_base(tmp_path: Path) -> None:
    _, bundle = commit(tmp_path / "source")
    with pytest.raises(BundleError):
        checkout_real(tmp_path / "objects.git", bundle, "a" * 40)


# REAL-4
@pytest.mark.parametrize(
    ("error", "elapsed", "reason"),
    [
        (OSError("OpenCode stopped"), 3599, Stop.FAILED),
        (DockerError("private"), 3599, Stop.FAILED),
        (OSError("OpenCode stopped"), 3600, Stop.TIME),
        (DockerError("private"), 3600, Stop.TIME),
        (PermissionError("checkpoint"), 10, Stop.FAILED),
    ],
)
def test_any_other_failure_has_a_reason(
    error: Exception, elapsed: int, reason: Stop
) -> None:
    logs: list[bytes] = []

    def send(action: str, body: bytes) -> bytes:
        assert action == "stop"
        logs.append(body)
        return b""

    clock = [50.0]

    def fail(*args: Any) -> None:
        """The time to download the packages comes before the container's own."""
        clock[0] += 10_000
        with args[3](MagicMock()):
            clock[0] += elapsed
            raise error

    with (
        patch.object(main, "_run_real", side_effect=fail),
        patch.object(main, "monotonic", lambda: clock[0]),
        pytest.raises(type(error)) as caught,
    ):
        main.run_real(
            send,
            "a" * 40,
            "Fix it.",
            launch=MagicMock(),
            environment=NODE,
            live_model=MODEL,
            activity=lambda: None,
        )
    assert caught.value is error
    assert logs == [reason.value.encode()]


# REAL-4
def test_repeated_notices_leave_room_for_the_reason(tmp_path: Path) -> None:
    """The core keeps only the first 32 log lines of a task."""
    script: list[Any] = [("shell", {"command": "ls"})] * 40
    seen = execute(tmp_path, lambda _: None, script=[*script, "Done."], files=b"x")
    notice = "file transfer incomplete"
    assert seen.logs == [
        *("checkout", "checking the base", notice, "editing"),
        Stop.UNCHANGED.value,
    ]


# REAL-8
def test_name_rule_matches_the_check(tmp_path: Path) -> None:
    """The prompt and the reason both give the rule that the worker applies."""
    listed = set("_ . @ + ( ) [ ] -".split())
    assert NAME_RULE == (
        "only A-Z, a-z, 0-9 and _ . @ + ( ) [ ] - in each part, "
        "without a - at the start of a part and without a part named .git"
    )
    allowed = listed | set(ascii_letters + digits)
    assert {chr(n) for n in range(0x250) if valid_path(f"a{chr(n)}b")} == allowed | {
        "/"
    }
    assert not valid_path("-a") and not valid_path("a/-b")
    assert not valid_path("a/.git/b") and valid_path("a/.github/b")
    assert NAME_RULE in Stop.NAME
    found = checkout_real(*grown(tmp_path, {"x": b""}))
    assert f"may have {NAME_RULE}." in real.instructions("Do it.", found, NODE)


# REAL-11
def test_prompt_explains_package_folders(tmp_path: Path) -> None:
    text = real.instructions(
        "Do it.", checkout_real(*grown(tmp_path, {"x": b""})), NODE
    )
    assert "New files that the repository ignores are left out of the change" in text
    assert "so are installed packages in node_modules, .venv and venv" in text
    assert "any other change to a package folder that has files in Git" in text


def test_limits_match_the_core() -> None:
    assert "2,000 files or 32 MiB" in Stop.INTAKE
    assert (MAX_FILES, MAX_BYTES) == (2000, 32 << 20)
    assert f"all {REAL_REPOSITORY.calls} " in Stop.CALLS
    assert f"{REAL_REPOSITORY.request_bytes >> 10} KiB" in Stop.SIZE
    assert f"over {MAX_CHANGED_FILES} files" in Stop.FILES
    assert f"over {MAX_CHANGE_BYTES >> 20} MiB" in Stop.TOTAL
    assert "five minutes" in Stop.COMMAND and COMMAND_SECONDS == 300
    assert f"{REAL.seconds // 60} minutes" in Stop.TIME
    assert REAL_REPOSITORY.request_bytes == MOST and REAL_REPOSITORY.calls == 40
