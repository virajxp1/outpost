import json
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock, patch

import pytest

from outpost.worker import main


# WORKER-2 WORKER-4
@pytest.mark.parametrize("failure", ["none", "heartbeat", "checkpoint", "test"])
def test_session(failure: str) -> None:
    calls: list[str] = []
    progress: list[str] = []
    pulse = Event()
    killed = Event()

    def request(action: str, body: bytes) -> bytes:
        calls.append(action)
        if action == "heartbeat":
            pulse.set()
        if action == failure:
            raise PermissionError
        if action == "model":
            assert body == b"chat"
            assert pulse.wait(2)
            assert not progress
            return json.dumps({"text": "stream"}).encode()
        if action in ("checkpoint", "result"):
            assert body == b"bundle"
        return b"base"

    with (
        patch.object(main, "checkout") as checkout,
        patch.object(main, "server") as server,
        patch.object(main, "proposal", return_value=(b"bundle", b"right\n")),
        patch.object(main, "INTERVAL", 0.02),
    ):
        launch = MagicMock()

        def drive(prompt: str) -> None:
            assert prompt == "repair"
            root, model, activity = server.call_args.args
            Path(root).mkdir()
            assert model(b"chat") == b"stream"
            if failure == "heartbeat":
                assert killed.wait(2)
                raise PermissionError
            activity()
            Path(root, "answer.txt").write_bytes(b"right\n")

        agent = server.return_value.__enter__.return_value
        agent.run.side_effect = drive
        agent.kill.side_effect = killed.set
        worker = launch.return_value.__enter__.return_value
        worker.run.side_effect = [
            b"RED",
            b"",
            b"FAIL" if failure == "test" else b"PASS",
        ]

        def execute() -> None:
            main.run(
                request,
                "sha",
                "repair",
                launch=launch,
                activity=lambda: progress.append("tool"),
            )

        if failure == "none":
            execute()
            assert "result" in calls
            assert calls.index("checkpoint") < calls.index("result")
            assert progress == ["tool"]
        else:
            with pytest.raises(OSError):
                execute()
            assert "result" not in calls
        assert calls[:2] == ["base", "ready"]
        assert "heartbeat" in calls
        checkout.assert_called_once()
        launch.return_value.__exit__.assert_called_once()
