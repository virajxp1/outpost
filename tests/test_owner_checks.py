"""The owner's checks: fresh containers, the untouched base, fixed reasons."""

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError
from support_long import FILES, PAGE
from test_real_worker import Workspace, edit, execute, note, put

from outpost.adapters.compute import devcontainer
from outpost.adapters.compute.devcontainer import Snapshot, Worker
from outpost.adapters.compute.docker import (
    CommandFailed,
    CommandTimeout,
    DockerError,
    TooMuchOutput,
)
from outpost.features import events
from outpost.kernel.images import RUN_SECONDS, Environment
from outpost.kernel.stops import CHECK_TEXTS, Fault, Stop, Stopped, check_text
from outpost.worker import checks, main, packages

PRICE = f"grep -q 'price = 1' '{PAGE}'"


def owner(*lines: str, **fields: Any) -> Environment:
    return Environment(image="node-22-alpine", checks=lines, **fields)


# CHECK-1
def test_nothing_the_agent_left_can_pass_a_check(tmp_path: Path) -> None:
    """The change breaks the check, and every trick in the folder would hide that."""

    def fake(root: Path) -> None:
        edit(root)  # The price is 2 now, so the check must fail.
        put(root, "node_modules/.bin/tool", "#!/bin/sh\nexit 0\n")
        (root / "node_modules/.bin/tool").chmod(0o755)
        put(root, "node_modules/passed")

    line = f"test -e node_modules/passed || {PRICE}"
    seen = execute(tmp_path, fake, environment=owner(line))
    assert str(seen.failure) == check_text(1, Fault.FAILED, base=False)
    assert seen.logs[-1] == str(seen.failure) and not seen.uploads
    assert seen.stops == [str(seen.failure)]
    # The same check in the agent's own folder passes, so only a fresh one tells.
    agent = Workspace(seen.folders[1])
    agent.run(("sh", "-c", line))


# CHECK-1
def test_each_command_gets_its_own_container(tmp_path: Path) -> None:
    """The first command replaces what the second one reads."""
    lines = ("rm run.sh; touch passed", "test -e run.sh && test ! -e passed")
    seen = execute(tmp_path, edit, environment=owner(*lines))
    assert seen.failure is None and "result" in seen.uploads
    assert len(seen.folders) == 5  # Two for the base, the agent, two for the change.


# CHECK-1
def test_checks_run_on_the_committed_files(tmp_path: Path) -> None:
    def work(root: Path) -> None:
        put(root, "new.ts")
        (root / "README.md").unlink()
        put(root, "node_modules/x")  # The base ignores it.

    line = "if [ -e new.ts ]; then test ! -e README.md && test ! -e node_modules; fi"
    seen = execute(tmp_path, work, environment=owner(line))
    assert seen.failure is None
    final = seen.folders[-1]
    assert (final / "run.sh").stat().st_mode & 0o100 and not (
        final / "current"
    ).exists()


# CHECK-2
def test_failure_on_the_base_refuses_the_task(tmp_path: Path) -> None:
    seen = execute(tmp_path, edit, environment=owner("true", "exit 3"))
    text = check_text(2, Fault.FAILED, base=True)
    assert str(seen.failure) == text and "fix that first" in text
    assert seen.logs == ["checkout", "checking the base", text]
    assert seen.stops == [text]
    # No model call and no agent, and the worker never said that it was ready.
    assert not seen.chats and len(seen.folders) == 2 and not seen.ready


# CHECK-3
def test_no_checkpoint_before_the_checks_pass(tmp_path: Path) -> None:
    seen = execute(tmp_path, edit, environment=owner(PRICE))
    assert not seen.uploads and seen.logs[-1].startswith("check 1 failed")


# CHECK-3
def test_contact_survives_the_end_of_the_agent() -> None:
    """The agent can be stopped while the heartbeat asks whether it has exited."""
    current = main._Current()  # pyright: ignore[reportPrivateUsage]
    agent = current.agent = MagicMock()

    def stopped() -> bool:
        current.agent = None
        return True

    agent.exited.side_effect = stopped
    assert not current.exited()
    current.agent = MagicMock()
    assert current.exited()


# WORKER-2
@pytest.mark.parametrize(
    ("during", "containers"), [("check", 1), ("ready", 2), ("agent", 3)]
)
def test_lost_worker_opens_no_further_container(
    tmp_path: Path, during: str, containers: int
) -> None:
    clock, run = Clock(), Workspace.run

    def lose() -> None:
        clock.now += main.CONTACT_SECONDS  # No heartbeat was answered meanwhile.

    def check(space: Workspace, command: tuple[str, ...], **options: Any) -> bytes:
        if during == "check" and command[-1] == "true":
            lose()
        return run(space, command, **options)

    def answer(seen: SimpleNamespace, action: str, body: bytes) -> None:
        note(seen, action, body)
        if during == action == "ready":  # The core is back just in time for it.
            lose()

    def work(root: Path) -> None:
        edit(root)
        if during == "agent":
            lose()

    with (
        patch("test_real_worker.note", answer),
        patch.object(main, "monotonic", clock),
        patch.object(Workspace, "run", check),
    ):
        seen = execute(tmp_path, work, environment=owner("true", "true"))
    assert "lost contact" in str(seen.failure) and not seen.uploads
    assert len(seen.folders) == containers


# WORKER-2
def test_agent_does_not_start_after_contact_is_lost(tmp_path: Path) -> None:
    """The heartbeat has already ended, so nothing would stop this agent later."""
    clock, installs = Clock(), list[int]()

    def install(*_: object, **__: object) -> None:
        installs.append(1)
        if len(installs) == 2:  # The first one is for the check of the base.
            clock.now += main.CONTACT_SECONDS

    with (
        patch.dict(FILES, {"package.json": b"{}"}),
        patch.object(main, "monotonic", clock),
        patch.object(packages, "listed", return_value={}),
        patch.object(packages, "install", side_effect=install),
    ):
        seen = execute(tmp_path, edit, environment=owner("true", folders=(".",)))
    assert "lost contact" in str(seen.failure)
    assert len(installs) == 2 and not seen.chats


class Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


class Scripted:
    """A container whose commands take time and end as told."""

    def __init__(self, clock: Clock, takes: float, error: Exception | None) -> None:
        self.clock, self.takes, self.error = clock, takes, error
        self.asked: list[dict[str, Any]] = []
        self.gone = False
        self.open = 0

    def run(self, command: tuple[str, ...], **options: Any) -> bytes:
        if command == ("true",):
            if self.gone:
                raise CommandFailed("no such container")
            return b""
        assert self.open == 1  # Never two containers at once.
        self.asked.append(options)
        self.clock.now += min(self.takes, options["seconds"])
        if self.takes > options["seconds"]:
            raise CommandTimeout("late")
        if self.error:
            raise self.error
        return b""


def scripted(
    takes: float,
    error: Exception | None,
    environment: Environment,
    *,
    gone: bool = False,
    installs: float = 0,
) -> tuple[Scripted, Exception | None]:
    clock, nothing = Clock(), dict[str, str]()
    space = Scripted(clock, takes, error)
    space.gone = gone

    @contextmanager
    def launch(snapshot: Snapshot) -> Generator[Worker]:
        space.open += 1
        try:
            yield cast(Worker, cast(Any, space))
        finally:
            space.open -= 1

    def install(*_: object, **__: object) -> None:
        clock.now += installs

    with (
        patch.object(checks, "monotonic", clock),
        patch.object(packages, "install", side_effect=install),
    ):
        try:
            checks.run(
                *(launch, MagicMock(), nothing, environment, Snapshot.of(FILES)),
                base=False,
                contact=lambda: None,
            )
        except (OSError, DockerError) as failure:
            return space, failure
    return space, None


# CHECK-4
@pytest.mark.parametrize(
    ("takes", "error", "fault"),
    [
        (1, None, None),
        (1, CommandFailed("exit 1"), Fault.FAILED),
        (301, None, Fault.SLOW),
        (1, TooMuchOutput("much"), Fault.NOISY),
    ],
)
def test_fault_has_a_fixed_reason(
    takes: float, error: Exception | None, fault: Fault | None
) -> None:
    space, failure = scripted(takes, error, owner("npm test"))
    if fault is None:
        assert failure is None
    else:
        assert isinstance(failure, Stopped)
        assert str(failure) == check_text(1, fault, base=False)
        # The core shows only texts that it knows.
        assert str(failure).encode() in events._LABELS  # pyright: ignore[reportPrivateUsage]
    assert space.asked == [{"seconds": 300, "most": 1 << 20}] and space.open == 0


# CHECK-4
def test_lost_container_is_not_a_failed_check() -> None:
    _, failure = scripted(1, CommandFailed("exit 137"), owner("npm test"), gone=True)
    assert isinstance(failure, DockerError)
    _, failure = scripted(1, DockerError("transport"), owner("npm test"))
    assert isinstance(failure, DockerError)


# CHECK-5
def test_a_run_never_passes_its_budget() -> None:
    lines = ("a", "b", "c")
    slow = owner(*lines, folders=(".",), check_seconds=180)
    space, failure = scripted(170, None, slow, installs=120)
    assert failure is None and len(space.asked) == 3 and space.clock.now <= RUN_SECONDS
    # A slow computer uses up the time of the later checks.
    space, failure = scripted(100, None, slow, installs=400)
    assert str(failure) == Stop.CHECKS.value and len(space.asked) == 1
    # The last command gets only what is left.
    space, failure = scripted(500, None, slow, installs=800)
    assert str(failure) == Stop.CHECKS.value
    assert space.asked[0]["seconds"] == 100 and space.clock.now == RUN_SECONDS


# CHECK-5
@pytest.mark.parametrize(
    ("count", "folders", "seconds", "fits"),
    [
        (2, 1, 300, True),  # Lint and types, as in a small web project.
        (1, 1, 600, True),
        (2, 1, 331, False),
        (3, 1, 300, False),
        (3, 1, 180, True),
        (5, 5, 60, False),
        (5, 0, 150, True),
    ],
)
def test_settings_that_cannot_fit_are_refused_at_the_start(
    count: int, folders: int, seconds: int, fits: bool
) -> None:
    lines = tuple(f"check {n}" for n in range(count))
    places = tuple(f"app{n}" for n in range(folders))
    if fits:
        owner(*lines, folders=places, check_seconds=seconds)
        return
    with pytest.raises(ValidationError, match="over the 15 minutes for one run"):
        owner(*lines, folders=places, check_seconds=seconds)


# CHECK-4
def test_every_reason_is_known() -> None:
    assert len(CHECK_TEXTS) == len(set(CHECK_TEXTS)) == 5 * 3 * 2


# CHECK-4
def test_command_results_differ() -> None:
    def run(script: str, seconds: float = 10, most: int = 100) -> bytes:
        execute = devcontainer._exec  # pyright: ignore[reportPrivateUsage]
        return execute(["sh", "-c", script], b"", most, seconds)

    assert run("echo x") == b"x\n"
    with pytest.raises(CommandFailed):
        run("echo x; exit 1")
    for script in ("sleep 5", "exec >&-; sleep 5"):
        with pytest.raises(CommandTimeout):
            run(script, seconds=0.3)
    with pytest.raises(TooMuchOutput):
        run("seq 1000")


# CHECK-4
def test_both_streams_count_as_output(tmp_path: Path) -> None:
    space = Workspace(tmp_path)
    worker = cast(Worker, cast(Any, space))
    with (
        patch.object(checks, "MAX_OUTPUT", 100),
        patch.object(space, "run", wraps=space.run) as run,
    ):
        checks.passes(worker, "echo out; echo err >&2; echo $HOME $CI", 5)
        command = run.call_args.args[0]
    assert space.run(command) == b"out\nerr\n/tmp true\n"
