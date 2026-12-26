import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from support_chat import request
from support_live import repository_turn
from support_worker import AUTHOR, FILES, FIXED, commit, replies

from outpost.adapters.git import BundleError, git
from outpost.kernel.chat import parse_chat
from outpost.worker import main, opencode
from outpost.worker.opencode import approved_edit
from outpost.worker.repository import (
    MAX_REQUEST,
    MAX_TEXT,
    checkout,
    editable,
)
from outpost.worker.tools import TOOLS, instructions, live_chat

EDIT = "".join(repository_turn(0, "vendor/model"))


def edit_turn(old: str, new: str) -> str:
    """The recorded edit turn with other arguments, aimed at README.md."""
    first, rest = EDIT.split("\n", 1)
    chunk = json.loads(first.removeprefix("data: "))
    call = chunk["choices"][0]["delta"]["tool_calls"][0]["function"]
    call["arguments"] = json.dumps(
        {"path": "README.md", "oldString": old, "newString": new}
    )
    return f"data: {json.dumps(chunk)}\n{rest}"


type Send = Callable[[str, bytes], bytes]


def execute(
    send: Send,
    base: str,
    edited: str,
    answer: bytes,
    continued: bool = False,
    edit: str = EDIT,
) -> tuple[Any, Any]:
    launch = MagicMock()
    worker = launch.return_value.__enter__.return_value
    worker.run.side_effect = [b"RAN" if continued else b"RED", answer, b"PASS\n0"]
    worker.freeze_outputs.return_value = b""
    with patch.object(main, "server") as server:
        agent = server.return_value.__enter__.return_value
        agent.exited.return_value = False
        agent.api.return_value = replies(edited)

        def drive(text: str, turns: int, model: Callable[[bytes], bytes]) -> str:
            assert model(json.dumps(request(0)).encode()) == edit.encode()
            return "session"

        agent.exchange.side_effect = drive
        main.run(
            send,
            base,
            "Fix the sum.",
            launch=launch,
            activity=lambda: None,
            live_model="vendor/model",
            continued=continued,
        )
    server.assert_called_once_with(worker, ("README.md", "lib/add.sh"))
    return agent, worker


# WORKER-8
@pytest.mark.parametrize(
    ("original", "old", "new", "answer"),
    # Edits and results recorded from the pinned OpenCode in its container.
    [
        ("a\nb\n", "a", "x\ny", "x\ny\nb\n"),
        ("a\r\nb\r\nc\r\n", "a\nb", "x\ny", "x\r\ny\r\nc\r\n"),
        ("a\r\nb\r\n", "a", "x\ny", "x\r\ny\r\nb\r\n"),
        ("a\r\nb\r\nc\r\n", "a\r\nb", "x\r\ny", "x\r\ny\r\nc\r\n"),
        ("a\nb\nc\n", "a\r\nb", "x\r\ny", "x\ny\nc\n"),
        ("a\nb\n", "a", "x\r\ny", "x\ny\nb\n"),
        ("a\r\nb\nc\nd\n", "b\nc", "x\ny", "a\r\nx\ny\nd\n"),
        ("a\nb\r\nc\r\nd\n", "b\nc", "x\ny", "a\nx\r\ny\r\nd\n"),
        ("a\nb\r\nc\n", "c", "x\ny", "a\nb\r\nx\ny\n"),
        ("a\r\nb\r\n", "a\r\nb", "a\nb", "a\nb\r\n"),
    ],
)
def test_line_endings(original: str, old: str, new: str, answer: str) -> None:
    name, results = approved_edit(
        edit_turn(old, new).encode(), {"README.md": original.encode()}
    )
    assert name == "README.md" and answer.encode() in results
    # A test must not pick the endings, or it could smuggle data into Git.
    mixed = "\n" in original.replace("\r\n", "") and "\r\n" in original
    assert len(results) <= (2 if mixed else 1)


# WORKER-8
@pytest.mark.parametrize("swap", [False, True])
def test_commit_keeps_line_endings(tmp_path: Path, swap: bool) -> None:
    files = FILES | {"README.md": "a\r\nb\r\nc\r\n"}
    base, bundle = commit(tmp_path / "source", files)
    edit = edit_turn("a\nb", "x\ny")
    answer = b"x\ny\nc\n" if swap else b"x\r\ny\r\nc\r\n"

    def send(action: str, body: bytes) -> bytes:
        return json.dumps({"text": edit}).encode() if action == "model" else bundle

    if swap:
        with pytest.raises(OSError, match="approved edit"):
            execute(send, base, "README.md", answer, edit=edit)
    else:
        execute(send, base, "README.md", answer, edit=edit)


# WORKER-8
@pytest.mark.parametrize("old", ["a\nb", "missing", "c", ""])
def test_inexact_edit(old: str) -> None:
    with pytest.raises(OSError, match="exact"):
        approved_edit(edit_turn(old, "x").encode(), {"README.md": b"a  \nb\nc\nc\n"})


# WORKER-8
def test_inexact_edit_stops_early(tmp_path: Path) -> None:
    base, bundle = commit(tmp_path / "source", FILES)
    edit = edit_turn("missing", "x")
    actions: list[str] = []

    def send(action: str, body: bytes) -> bytes:
        actions.append(action)
        return json.dumps({"text": edit}).encode() if action == "model" else bundle

    with pytest.raises(OSError, match="exact"):
        execute(send, base, "README.md", b"x\n", edit=edit)
    # OpenCode never sees the reply, so it cannot ask for a second one.
    assert actions[-1] == "model"


# FILE-7 WORKER-8
@pytest.mark.parametrize("root", ["", "./", "/workspace/"])
def test_repository_task(tmp_path: Path, root: str) -> None:
    source = tmp_path / "source"
    base, bundle = commit(source, FILES)
    uploads: dict[str, bytes] = {}
    chats: list[Any] = []

    def send(action: str, body: bytes) -> bytes:
        if action == "model":
            chats.append(json.loads(body))
            return json.dumps({"text": EDIT}).encode()
        if action in {"checkpoint", "result"}:
            uploads[action] = body
        return bundle

    agent, worker = execute(send, base, root + "lib/add.sh", FIXED)
    text, turns, _ = agent.exchange.call_args.args
    assert "/inbox" in text and "/outbox" in text and ".ready" in text
    assert turns == 3 and text.startswith("Fix the sum.\n")
    assert all(f"--- {name}\n{body}" in text for name, body in FILES.items())
    assert len(chats) == 1
    # The core's gateway accepts exactly this request.
    assert parse_chat(chats[0], TOOLS)[0] == "vendor/model"
    assert uploads["checkpoint"] == uploads["result"]
    git(source, "bundle", "unbundle", "-", data=uploads["result"])
    tip = uploads["result"].splitlines()[1].split()[0].decode()
    changed = git(source, "diff", "--raw", "--no-abbrev", base, tip).decode()
    assert changed.startswith(":100755 100755") and changed.endswith("lib/add.sh\n")
    assert changed.count("\n") == 1
    assert git(source, "show", f"{tip}:lib/add.sh") == FIXED
    assert FIXED in worker.run.call_args.kwargs["data"]


# WORKER-8
@pytest.mark.parametrize(
    ("edited", "answer"),
    [
        ("lib/add.sh", FILES["lib/add.sh"].encode()),
        ("lib/add.sh", b"x" * 4097),
        ("lib/add.sh", b"\0"),
        ("lib/add.sh", b"\xff"),
        ("test.sh", FIXED),
        ("new.sh", FIXED),
        ("/etc/passwd", FIXED),
        ("/workspace/test.sh", FIXED),
        ("../lib/add.sh", FIXED),
    ],
)
def test_refuse_edit(tmp_path: Path, edited: str, answer: bytes) -> None:
    base, bundle = commit(tmp_path / "source", FILES)

    def send(action: str, body: bytes) -> bytes:
        if action == "model":
            return json.dumps({"text": EDIT}).encode()
        assert action not in {"checkpoint", "result"}
        return bundle

    with pytest.raises((BundleError, OSError)):
        execute(send, base, edited, answer)


# WORKER-8
@pytest.mark.parametrize(
    "change",
    [
        {"test.sh": None},
        {".devcontainer.json": None},
        {"README.md": None, "lib/add.sh": None},
        {"AGENTS.md": "x"},
        {"lib/opencode.json": "{}"},
        {".opencode/plugin.js": "x"},
        {".env": "x"},
        {"a b.sh": "x"},
        {"*.sh": "x"},
        {"-f": "x"},
        {"image.bin": b"\0"},
        {"latin.txt": b"\xff"},
        {"ctrl.txt": "x\x01y"},
        {"del.txt": "x\x7fy"},
        {"nel.txt": "x\u0085y"},
        {"csi.txt": "x\u009by"},
        {"large.txt": "x" * 4097},
        {".devcontainer.json": "not json"},
        {f"{n}.txt": "x" * 4096 for n in range(6)},
        {f"{n}.txt": "x" for n in range(37)},
    ],
    ids=str,
)
def test_unsupported_repository(
    tmp_path: Path, change: dict[str, str | bytes | None]
) -> None:
    files = {k: v for k, v in (FILES | change).items() if v is not None}
    base, bundle = commit(tmp_path / "source", files)
    with pytest.raises(BundleError):
        checkout(tmp_path / "objects.git", bundle, base, live=True)


# WORKER-8
def test_long_names_count_toward_limit(tmp_path: Path) -> None:
    long = "/".join(["a" * 240] * 3) + "/f.txt"
    extra: dict[str, str | bytes] = {f"{n}/{long}": "x" for n in range(35)}
    base, bundle = commit(tmp_path / "source", FILES | extra)
    with pytest.raises(BundleError, match="too large"):
        checkout(tmp_path / "objects.git", bundle, base, live=True)


# WORKER-8
def test_symlink(tmp_path: Path) -> None:
    source = tmp_path / "source"
    commit(source, FILES)
    (source / "link").symlink_to("test.sh")
    git(source, "add", "link")
    git(source, *AUTHOR, "commit", "-m", "link")
    base = git(source, "rev-parse", "HEAD").decode().strip()
    bundle = git(source, "bundle", "create", "--version=2", "-", "refs/heads/base")
    with pytest.raises(BundleError):
        checkout(tmp_path / "objects.git", bundle, base, live=True)


# WORKER-8
def test_agent_may_edit_only_listed_files(tmp_path: Path) -> None:
    base, bundle = commit(tmp_path / "source", FILES)
    snapshot = checkout(tmp_path / "objects.git", bundle, base, live=True)
    rules: Any = opencode.config(editable(snapshot))["permissions"]
    allowed = [rule["resource"] for rule in rules if rule["effect"] == "allow"]
    assert rules[0] == {"action": "*", "resource": "*", "effect": "deny"}
    assert allowed == ["README.md", "lib/add.sh", "sh test.sh"]


# WORKER-8
@pytest.mark.parametrize("change", [{"tools": []}, {"model": "other"}])
def test_unexpected_agent_request(change: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        live_chat(json.dumps(request(0) | change).encode(), "vendor/model")


# WORKER-8
@pytest.mark.parametrize(
    "body", ['{"tools": []}', '{"model": "synthetic"}', "[]", '{"model": 1}']
)
def test_malformed_agent_request(body: str) -> None:
    with pytest.raises(ValueError):
        live_chat(body.encode(), "vendor/model")


# WORKER-4
@pytest.mark.parametrize(("code", "red"), [(1, b"RED"), (0, b""), (2, b"")])
def test_failing_test_may_print(tmp_path: Path, code: int, red: bytes) -> None:
    (tmp_path / "test.sh").write_text(f"echo expected 4, got 2\nexit {code}\n")
    result = subprocess.run(
        ["sh", "-c", main.FAILS], cwd=tmp_path, capture_output=True, check=False
    )
    assert result.returncode == 0 and result.stdout == red


# WORKER-4
@pytest.mark.parametrize(("code", "ran"), [(1, b"RAN"), (0, b"RAN"), (2, b"")])
def test_continuation_may_start_passing(tmp_path: Path, code: int, ran: bytes) -> None:
    (tmp_path / "test.sh").write_text(f"echo expected 4, got 2\nexit {code}\n")
    result = subprocess.run(
        ["sh", "-c", main.RUNS], cwd=tmp_path, capture_output=True, check=False
    )
    assert result.returncode == 0 and result.stdout == ran


# WORKER-4 CONT-1
def test_continue_from_accepted_result(tmp_path: Path) -> None:
    source = tmp_path / "source"
    base, bundle = commit(source, FILES)
    uploads: dict[str, bytes] = {}
    edit = EDIT

    def send(action: str, body: bytes) -> bytes:
        uploads[action] = body
        return json.dumps({"text": edit}).encode() if action == "model" else bundle

    def tip() -> str:
        git(source, "bundle", "unbundle", "-", data=uploads["result"])
        return uploads["result"].splitlines()[1].split()[0].decode()

    execute(send, base, "lib/add.sh", FIXED)
    first = tip()
    git(source, "update-ref", "refs/heads/base", first)
    bundle = git(source, "bundle", "create", "--version=2", "-", "refs/heads/base")
    edit = edit_turn("Adds two numbers.", "Adds.")
    execute(send, first, "README.md", b"Adds.\n", continued=True, edit=edit)
    second = tip()
    assert git(source, "rev-parse", f"{second}^").decode().strip() == first
    assert git(source, "show", f"{second}:lib/add.sh") == FIXED


# WORKER-8
def test_instructions_separate_files() -> None:
    text = instructions("Fix it.", {"a.sh": b"first", "b.sh": b"second"})
    assert "--- a.sh\nfirst\n--- b.sh\nsecond\n" in text


# WORKER-8
def test_admitted_text_fits_one_request() -> None:
    body = request(0)
    body["messages"][-1]["content"] = "ж" * (MAX_TEXT // 2)
    assert len(live_chat(json.dumps(body).encode(), "vendor/model")) < MAX_REQUEST


# WORKER-8
def test_instructions_and_request_are_bounded() -> None:
    with pytest.raises(ValueError, match="too large"):
        instructions("x" * MAX_REQUEST, {})
    body = request(0)
    body["messages"][-1]["content"] = "x" * MAX_REQUEST
    with pytest.raises(ValueError, match="too large"):
        live_chat(json.dumps(body).encode(), "vendor/model")


# WORKER-8
def test_live_event_maps_the_recorded_edit() -> None:
    text = "".join(repository_turn(0, "vendor/live-model"))
    assert "$1 - $2" in text and "$1 + $2" in text
    assert "wrong" not in text and "right" not in text
    assert "/workspace/lib/add.sh" in text and "vendor/live-model" in text


# WORKER-8
def test_read_file_quotes_name() -> None:
    assert "'a b.txt'" in main.read_file("a b.txt")


# FILE-7
def test_test_side_overwrite(tmp_path: Path) -> None:
    base, bundle = commit(tmp_path / "source", FILES)

    def send(action: str, body: bytes) -> bytes:
        if action == "model":
            return json.dumps({"text": EDIT}).encode()
        assert action not in {"checkpoint", "result"}
        if action == "files":
            return b'[{"name":"input","size":10}]'
        if action == "files/input":
            return b"probe-data"
        return bundle

    with pytest.raises(OSError, match="edit"):
        execute(send, base, "lib/add.sh", b"probe-data")


# FILE-7
def test_shell_output_private() -> None:
    body = request(2)
    body["messages"][-1]["content"] = "probe-data"
    with pytest.raises(ValueError):
        live_chat(json.dumps(body).encode(), "vendor/model")
