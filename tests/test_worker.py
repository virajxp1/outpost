import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from threading import Event
from time import sleep
from unittest.mock import MagicMock, call, patch

import pytest
from support_chat import TRACE

from outpost.adapters.compute.devcontainer import Snapshot
from outpost.adapters.compute.docker import DockerError
from outpost.worker import main
from outpost.worker.exchange import Exchange


def _capture_logs(
    request: main.Request, labels: list[bytes], reports: list[bytes]
) -> main.Request:
    def capture(action: str, body: bytes) -> bytes:
        if action == "activity":
            reports.append(body)
            raise OSError
        if action == "log":
            labels.append(body)
            return b""
        return request(action, body)

    return capture


def _verify_result(
    calls: list[str],
    labels: list[bytes],
    proposal: MagicMock,
    worker: MagicMock,
    server: MagicMock,
) -> None:
    assert "result" in calls
    worker.stage.assert_called_once_with("late", b"\xff\x00")
    assert calls.count("put/report") == 1
    assert calls.index("put/report") < calls.index("result")

    assert labels == [b"checkout", b"editing", b"testing", b"file transfer incomplete"]
    assert calls.index("checkpoint") < calls.index("result")
    assert proposal.call_args.args[2] == b"right\n"
    # The tested tree holds the committed answer and the base test.
    tested = Snapshot.of({"answer.txt": b"right\n", "test.sh": b"test"})
    assert worker.run.call_args.kwargs["data"] == tested.tar()
    server.assert_called_once_with(worker, ("answer.txt",))


def _file_reply(action: str, body: bytes, calls: list[str]) -> bytes:
    if action == "files":
        return b"[]" if calls.count("files") == 1 else b'[{"name":"late","size":2}]'
    if action == "files/late":
        return b"\xff\x00"
    if action == "put/report":
        assert body == b"binary"
        raise OSError("ambiguous")
    return b"base"


def _verify_reports(failure: str, reports: list[bytes]) -> None:
    if failure in ("none", "test"):
        assert len(reports) == 2
        assert "-wrong" in json.loads(reports[0])["diff"]
        assert json.loads(reports[1])["passed"] == (failure == "none")


# ACT-2 FILE-7 WORKER-2 WORKER-4 OWNER-2
@pytest.mark.parametrize("failure", ["none", "heartbeat", "checkpoint", "test"])
def test_session(failure: str) -> None:
    calls: list[str] = []
    labels: list[bytes] = []
    progress: list[str] = []
    pulse = Event()
    killed = Event()
    base = Snapshot.of({"answer.txt": b"wrong\n", "test.sh": b"test"})

    reports: list[bytes] = []

    def request(action: str, body: bytes) -> bytes:
        calls.append(action)
        if action == "heartbeat":
            pulse.set()
        if action == failure:
            raise PermissionError
        if action == "model":
            assert body == b"chat"
            assert progress == ["request"]
            pulse.clear()
            assert pulse.wait(2) and progress == ["request"]
            return json.dumps({"text": TRACE["calls"][0]["response"]}).encode()
        if action in ("checkpoint", "result"):
            assert body == b"bundle"
        return _file_reply(action, body, calls)

    with (
        patch.object(main, "checkout", return_value=base) as checkout,
        patch.object(main, "server") as server,
        patch.object(main, "repair") as repair,
        patch.object(main, "proposal", return_value=b"bundle") as proposal,
        patch(
            "outpost.worker.activity.git",
            return_value=b"diff --git a/answer.txt b/answer.txt\nindex 1..2 100644\n"
            b"--- a/answer.txt\n+++ b/answer.txt\n@@ -1 +1 @@\n-wrong\n+right\n",
        ),
        patch.object(main, "INTERVAL", 0.02),
    ):
        launch = MagicMock()

        def drive(
            agent: object,
            prompt: str,
            model: Callable[[bytes], bytes],
            sources: tuple[str, ...],
        ) -> str:
            assert (prompt, sources) == ("repair", ("answer.txt",))
            assert calls[-1] == "ready" and not progress
            assert model(b"chat") == TRACE["calls"][0]["response"].encode()
            if failure == "heartbeat":
                assert killed.wait(2)
                raise PermissionError
            return "answer.txt"

        repair.side_effect = drive
        agent = server.return_value.__enter__.return_value
        agent.configure_mock(
            **{"kill.side_effect": killed.set, "exited.return_value": False}
        )
        worker = launch.return_value.__enter__.return_value
        worker.freeze_outputs.return_value = b"report.ready\0"
        worker.output.return_value = b"binary"
        worker.run.side_effect = [
            b"RED",
            b"right\n",
            b"FAIL\n1" if failure == "test" else b"PASS\n0",
        ]

        def execute() -> None:
            main.run(
                _capture_logs(request, labels, reports),
                "sha",
                "repair",
                launch=launch,
                activity=lambda: progress.append("request"),
            )

        if failure == "none":
            execute()
            _verify_result(calls, labels, proposal, worker, server)
        else:
            with pytest.raises(OSError):
                execute()
            assert "result" not in calls
        assert calls[:3] == ["base", "files", "ready"]
        _verify_reports(failure, reports)
        assert "heartbeat" in calls
        checkout.assert_called_once()
        launch.return_value.__exit__.assert_called_once()


# WORKER-2
def test_contact_stops_with_agent() -> None:
    beats: list[str] = []
    beat = Event()
    agent = MagicMock()
    agent.exited.return_value = False

    def request(action: str, body: bytes) -> bytes:
        beats.append(action)
        beat.set()
        if len(beats) == 1:
            raise OSError("temporary transport failure")
        return b""

    assert main.INTERVAL == 5
    with patch.object(main, "INTERVAL", 0.02), main.contact(request, agent) as check:
        for _ in range(2):  # A transport failure alone does not end contact.
            assert beat.wait(2)
            beat.clear()
        agent.exited.return_value = True
        sleep(0.1)  # Allow one heartbeat already past the check.
        count = len(beats)
        sleep(0.2)
        assert len(beats) == count
        check()
    agent.kill.assert_not_called()


# WORKER-2
def test_contact_survives_a_short_outage_only() -> None:
    """The cloud canary keeps a session through a core outage of two minutes."""
    now, core = [1000.0], [True]
    beat = Event()
    agent = MagicMock()
    agent.exited.return_value = False

    def request(action: str, body: bytes) -> bytes:
        beat.set()
        if not core[0]:
            raise ConnectionRefusedError
        return b""

    def beats(count: int = 2) -> None:
        for _ in range(count):  # The second one starts after the change.
            beat.clear()
            assert beat.wait(2)

    with (
        patch.object(main, "INTERVAL", 0.02),
        patch.object(main, "monotonic", lambda: now[0]),
        main.contact(request, agent) as check,
    ):
        for _ in range(2):  # Each contact starts the time again.
            core[0] = False
            now[0] += 150
            beats()
            check()
            core[0] = True
            beats()
        agent.kill.assert_not_called()
        core[0] = False
        beats()
        now[0] += 180
        with pytest.raises(OSError, match="lost contact"):
            check()
        for _ in range(100):
            if agent.kill.called:
                break
            sleep(0.02)
        agent.kill.assert_called_once()
        core[0] = True  # A late answer does not bring the session back.
        sleep(0.1)
        with pytest.raises(OSError, match="lost contact"):
            check()


# WORKER-2
def test_lost_contact_is_noticed_during_a_blocked_heartbeat() -> None:
    now = [1000.0]
    asked, finish = Event(), Event()

    def request(action: str, body: bytes) -> bytes:
        asked.set()
        assert finish.wait(5)
        raise TimeoutError

    agent = MagicMock()
    agent.exited.return_value = False
    with (
        patch.object(main, "INTERVAL", 0.02),
        patch.object(main, "monotonic", lambda: now[0]),
        main.contact(request, agent) as check,
    ):
        try:
            assert asked.wait(2)
            now[0] += 179
            check()
            now[0] += 1
            with pytest.raises(OSError, match="lost contact"):
                check()
        finally:
            finish.set()


# WORKER-4
def test_requires_failing_test() -> None:
    calls: list[str] = []
    labels: list[bytes] = []

    reports: list[bytes] = []

    def request(action: str, body: bytes) -> bytes:
        calls.append(action)
        return b""

    launch = MagicMock()
    launch.return_value.__enter__.return_value.run.return_value = b""
    with (
        patch.object(main, "checkout"),
        patch.object(main, "server") as server,
        pytest.raises(OSError, match="failing"),
    ):
        main.run(
            _capture_logs(request, labels, reports),
            "sha",
            "repair",
            launch=launch,
            activity=lambda: None,
        )
    assert calls == ["base"]
    assert labels == [b"checkout"]
    server.assert_not_called()


# WORKER-3
@pytest.mark.parametrize("kind", ["file", "large", "symlink", "missing"])
def test_read_answer(tmp_path: Path, kind: str) -> None:
    answer = tmp_path / "answer.txt"
    if kind == "symlink":
        (tmp_path / "other").write_text("right\n")
        answer.symlink_to("other")
    elif kind != "missing":
        answer.write_bytes(b"x" * (5000 if kind == "large" else 5))
    result = subprocess.run(
        ["sh", "-c", main.read_file("answer.txt")],
        cwd=tmp_path,
        capture_output=True,
        check=False,
    )
    assert (result.returncode == 0) == (kind in ("file", "large"))
    assert len(result.stdout) == {"file": 5, "large": 4097}.get(kind, 0)


# FILE-8
@pytest.mark.parametrize("kind", ["regular", "linked", "hardlink", "oversize", "fifo"])
def test_completed_output(tmp_path: Path, kind: str) -> None:
    import os

    from outpost.adapters.compute.devcontainer import Worker

    path = tmp_path / "report.ready"
    other = tmp_path / "other"
    other.write_bytes(b"private")
    if kind == "linked":
        path.symlink_to(other)
    elif kind == "hardlink":
        path.hardlink_to(other)
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        path.write_bytes(b"x" * ((1 << 20) + 1) if kind == "oversize" else b"\xff\0")
    worker = Worker("host", "id")

    def execute(args: tuple[str, ...]) -> bytes:
        result = subprocess.run(
            [arg.replace("/outbox", str(tmp_path)) for arg in args],
            capture_output=True,
            timeout=2,
        )
        if result.returncode:
            raise DockerError("invalid output")
        return result.stdout

    with patch.object(Worker, "run", side_effect=execute):
        if kind == "regular":
            assert worker.output("report") == b"\xff\0"
        else:
            with pytest.raises(DockerError):
                worker.output("report")


# FILE-7 FILE-8
def test_files_independent() -> None:
    worker = MagicMock()
    worker.freeze_outputs.return_value = b"./unfinished\0./../bad.ready\0./ok.ready\0"
    worker.output.return_value = b"\xff"
    request = MagicMock()
    request.side_effect = [
        b'[{"name":"short","size":2},{"name":"ok","size":1}]',
        b"x",
        b"\xff",
        b"",
    ]
    labels: list[bytes] = []
    exchange = Exchange(worker, request, labels.append)
    exchange.refresh()
    worker.stage.assert_called_once_with("ok", b"\xff")
    exchange.collect()
    worker.output.assert_called_once_with("ok")
    request.assert_called_with("put/ok", b"\xff")
    assert labels == [b"file transfer incomplete"] * 2


# FILE-7
@pytest.mark.parametrize("timed_out", [True, False])
def test_inbox_deadline(timed_out: bool) -> None:
    labels: list[bytes] = []
    worker = MagicMock()
    clock = MagicMock(return_value=0)
    entries = b'[{"name":"a","size":1},{"name":"b","size":1}]'

    def receive(action: str, data: bytes) -> bytes:
        if action == "files":
            return entries
        if action == "files/a" and clock.return_value == 0:
            clock.return_value = 31
            if timed_out:
                raise TimeoutError
        return b"x"

    request = MagicMock(side_effect=receive)
    exchange = Exchange(worker, request, labels.append)
    with patch("outpost.worker.exchange.monotonic", clock):
        exchange.refresh()
        assert request.call_args_list == [call("files", b""), call("files/a", b"")]
        exchange.refresh()
    assert worker.stage.call_args_list == [call("a", b"x"), call("b", b"x")]
    assert labels == [b"file transfer incomplete"]


# FILE-7 FILE-8
def test_exchange_mounts(tmp_path: Path) -> None:
    from outpost.adapters.compute import devcontainer

    inbox = tmp_path / "inbox"
    outbox = tmp_path / "outbox"
    inbox.mkdir()
    outbox.mkdir()
    payload = bytes(range(256)) * 4096
    worker = devcontainer.Worker("host", "container")

    def execute(
        command: list[str], data: bytes, most: int = 1 << 20, seconds: float = 60
    ) -> bytes:
        args = command[command.index("container") + 1 :]
        if "--user=0:0" in command:
            assert command[command.index("-w") + 1] == "/"
        else:
            assert not data
        args = [
            arg.replace("/inbox", str(inbox)).replace("/outbox", str(outbox))
            for arg in args
        ]
        return subprocess.run(args, input=data, check=True, capture_output=True).stdout

    with patch.object(devcontainer, "_exec", side_effect=execute):
        worker.stage("input", payload)
        assert (inbox / "input").stat().st_mode & 0o777 == 0o444
        (outbox / "output.ready").write_bytes((inbox / "input").read_bytes())
        assert worker.freeze_outputs() == b"./output.ready\0"
        assert worker.output("output") == payload


# FILE-8
def test_output_changed(tmp_path: Path) -> None:
    from outpost.adapters.compute import devcontainer

    path = tmp_path / "output.ready"
    path.write_bytes(b"first")

    def execute(
        command: list[str], data: bytes, most: int = 1 << 20, seconds: float = 60
    ) -> bytes:
        args = command[command.index("container") + 1 :]
        args = [arg.replace("/outbox", str(tmp_path)) for arg in args]
        result = subprocess.run(args, input=data, check=True, capture_output=True)
        path.write_bytes(b"other")
        return result.stdout

    with (
        patch.object(devcontainer, "_exec", side_effect=execute),
        pytest.raises(DockerError),
    ):
        devcontainer.Worker("host", "container").output("output")


# FILE-8
@pytest.mark.parametrize("timeout", [True, False])
def test_output_deadline(timeout: bool) -> None:
    worker = MagicMock()
    worker.freeze_outputs.return_value = b"./a.ready\0./b.ready\0"
    worker.output.return_value = b"x"
    request = MagicMock()
    labels: list[bytes] = []
    clock = MagicMock(return_value=0)

    def send(action: str, data: bytes) -> bytes:
        if timeout:
            raise TimeoutError
        clock.return_value = 31
        return b""

    request.side_effect = send
    with patch("outpost.worker.exchange.monotonic", clock, create=True):
        Exchange(worker, request, labels.append).collect()
    request.assert_called_once_with("put/a", b"x")
    assert labels == [b"file transfer incomplete"]


# FILE-7
def test_ambiguous_listing() -> None:
    from outpost.kernel.files import listing

    with pytest.raises(ValueError):
        listing(b'[{"name":"../x","name":"safe","size":1}]')


# FILE-7
def test_overlapping_stage(tmp_path: Path) -> None:
    from outpost.adapters.compute import devcontainer

    worker = devcontainer.Worker("host", "container")

    def execute(
        command: list[str], data: bytes, most: int = 1 << 20, seconds: float = 60
    ) -> bytes:
        args = command[command.index("container") + 1 :]
        args = [arg.replace("/inbox", str(tmp_path)) for arg in args]
        if args[-2] == "first":
            # Simulate a second exec while the first is stopped at chmod.
            args.append(args[2])
            args[2] = args[2].replace(
                "chmod 444", 'printf other | sh -c "$3" stage second 5 && chmod 444'
            )
        return subprocess.run(args, input=data, check=True, capture_output=True).stdout

    with patch.object(devcontainer, "_exec", side_effect=execute):
        worker.stage("first", b"hello")
        assert (tmp_path / "first").read_bytes() == b"hello"
        assert (tmp_path / "second").read_bytes() == b"other"
