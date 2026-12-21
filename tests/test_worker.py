import json
from collections.abc import Callable
from threading import Event
from time import sleep
from unittest.mock import MagicMock, patch

import pytest

from outpost.adapters.compute.devcontainer import Snapshot
from outpost.worker import main


# WORKER-2 WORKER-4
@pytest.mark.parametrize("failure", ["none", "heartbeat", "checkpoint", "test"])
def test_session(failure: str) -> None:
    calls: list[str] = []
    progress: list[str] = []
    pulse = Event()
    killed = Event()
    base = Snapshot.of({"answer.txt": b"wrong\n", "test.sh": b"test"})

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
            return json.dumps({"text": "stream"}).encode()
        if action in ("checkpoint", "result"):
            assert body == b"bundle"
        return b"base"

    with (
        patch.object(main, "checkout", return_value=base) as checkout,
        patch.object(main, "server") as server,
        patch.object(main, "repair") as repair,
        patch.object(main, "proposal", return_value=b"bundle") as proposal,
        patch.object(main, "INTERVAL", 0.02),
    ):
        launch = MagicMock()

        def drive(agent: object, prompt: str, model: Callable[[bytes], bytes]) -> None:
            assert prompt == "repair"
            assert calls[-1] == "ready" and not progress
            assert model(b"chat") == b"stream"
            if failure == "heartbeat":
                assert killed.wait(2)
                raise PermissionError

        repair.side_effect = drive
        agent = server.return_value.__enter__.return_value
        agent.configure_mock(
            **{"kill.side_effect": killed.set, "exited.return_value": False}
        )
        worker = launch.return_value.__enter__.return_value
        worker.run.side_effect = [
            b"RED",
            b"right\n",
            b"FAIL" if failure == "test" else b"PASS",
        ]

        def execute() -> None:
            main.run(
                request,
                "sha",
                "repair",
                launch=launch,
                activity=lambda: progress.append("request"),
            )

        if failure == "none":
            execute()
            assert "result" in calls
            assert calls.index("checkpoint") < calls.index("result")
            assert proposal.call_args.args[2] == b"right\n"
            # The tested tree holds the committed answer and the base test.
            tested = Snapshot.of({"answer.txt": b"right\n", "test.sh": b"test"})
            assert worker.run.call_args.kwargs["data"] == tested.tar()
            server.assert_called_once_with(worker)
        else:
            with pytest.raises(OSError):
                execute()
            assert "result" not in calls
        assert calls[:2] == ["base", "ready"]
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
