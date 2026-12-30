from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path

import pytest
from pydantic import SecretStr
from support import Clock, Publisher, accept, core, example_bundle, report

from outpost.features.handoff import Assignment, Work
from outpost.features.runner import Runner
from outpost.features.sessions import SessionDenied
from outpost.features.tasks import TaskEngine
from outpost.kernel.stops import Stop
from outpost.kernel.tasks import Signal, State, TaskRequest

pytestmark = pytest.mark.usefixtures("validation_cli")


class Fake:
    deadline_seconds = 1800
    checks: tuple[str, ...] = ()

    def __init__(self) -> None:
        self.launches: list[tuple[Assignment, SecretStr]] = []
        self.deleted: list[str] = []
        self.publisher = Publisher()
        self.costs: dict[int, int] = {}
        self.gone: set[str] = set()
        self.crash = False

    @property
    def recovered(self) -> list[Work]:
        return self.publisher.recovered

    @property
    def published(self) -> list[Work]:
        return self.publisher.published

    @property
    def retry(self) -> bool:
        return self.publisher.retry

    @retry.setter
    def retry(self, value: bool) -> None:
        self.publisher.retry = value

    def launch(
        self, assignment: Assignment, request: TaskRequest, token: SecretStr
    ) -> None:
        self.launches.append((assignment, token))

    def exited(self, session_id: str) -> bool:
        return session_id in self.gone

    def stop_calls(self, session_id: str) -> dict[int, int]:
        return self.costs

    def delete(self, session_id: str) -> None:
        self.deleted.append(session_id)
        if self.crash:
            raise SystemExit

    def recover(self, work: Work) -> None:
        self.publisher.recover(work)

    def publish(self, work: Work) -> str | None:
        return self.publisher.publish(work)

    def ready(self, engine: TaskEngine) -> tuple[str, str]:
        job, secret = self.launches[0]
        token = secret.get_secret_value()
        assert token not in repr(self.launches)
        engine.worker_contact(1, job.session_id, token, Signal.READY)
        return job.session_id, token


def save_checkpoint(engine: TaskEngine, number: int, sid: str, token: str) -> None:
    report(engine, number, sid, token, example_bundle()[2])
    engine.save_checkpoint(
        number, sid, token, BytesIO(example_bundle()[2]), max_bytes=65536, max_commits=1
    )


def submit(engine: TaskEngine, limit: int = 3600) -> None:
    engine.submit(
        TaskRequest(
            repository="org/repo",
            prompt="test",
            budget_cents=10,
            time_limit_seconds=limit,
        )
    )


# TASK-21 TASK-17
def test_checked_work_survives_a_worker_that_gives_up(
    tmp_path: Path, clock: Clock
) -> None:
    """Only the reply to the result was lost, so deliver the checkpoint as before."""
    engine = core(tmp_path / "q", 1, clock=clock)
    fake = Fake()
    runner = Runner(engine, fake)
    submit(engine)
    runner.tick()
    sid, token = fake.ready(engine)
    save_checkpoint(engine, 1, sid, token)
    text = Stop.FAILED.value
    assert engine.worker_stopped(1, sid, token, text.encode()) == State.RUNNING
    fake.gone.add(sid)
    clock.now = 59
    runner.tick()
    assert engine.get(1).state == State.RUNNING
    clock.now = 60
    runner.tick()
    assert engine.get(1).state == State.LOST and len(fake.recovered) == 1
    assert text in [event.log for event in engine.updates(1, 0)[0]]


# TASK-16
@pytest.mark.parametrize("ready", [True, False])
def test_worker_exit(tmp_path: Path, clock: Clock, ready: bool) -> None:
    engine = core(tmp_path / "q", 1, clock=clock)
    fake = Fake()
    runner = Runner(engine, fake)
    submit(engine)
    submit(engine)
    runner.tick()
    sid = fake.launches[0][0].session_id
    if ready:
        fake.ready(engine)
    runner.tick()
    assert engine.get(1).state == (State.RUNNING if ready else State.STARTING)
    fake.gone.add(sid)
    runner.tick()
    # Silence, not a process handle, decides the loss of a running session.
    assert engine.get(1).state == (State.RUNNING if ready else State.FAILED)
    assert fake.deleted == ([] if ready else [sid])
    assert len(fake.launches) == (1 if ready else 2)


# TASK-15
def test_dispatch(tmp_path: Path, clock: Clock) -> None:
    engine = TaskEngine(
        tmp_path / "q", capacity=1, clock=clock, admit=lambda _: example_bundle()[0]
    )
    fake = Fake()
    runner = Runner(engine, fake)
    submit(engine)
    with pytest.raises(ValueError, match="daily budget"):
        runner.tick()
    engine.set_daily_budget(2)
    engine.cancel(1)
    runner.tick()
    assert not fake.launches
    submit(engine)
    submit(engine)
    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(runner.tick) for _ in range(2)]
        for future in futures:
            future.result()
    ((job, _),) = fake.launches
    assert job.number == 2
    engine.reserve(2, job.session_id, 2)
    engine.cancel(2)
    runner.tick()
    assert len(fake.launches) == 1 and engine.get(3).state == State.QUEUED


# TASK-15
@pytest.mark.parametrize("deadline", [360, 1800])
def test_start_deadline(tmp_path: Path, clock: Clock, deadline: int) -> None:
    engine = core(tmp_path / "q", 1, clock=clock)
    submit(engine)
    fake = Fake()
    runner = Runner(engine, fake)
    runner.tick()
    job, secret = fake.launches[0]
    token = secret.get_secret_value()
    if deadline == 1800:
        engine.worker_contact(1, job.session_id, token, Signal.HEARTBEAT)
    clock.now = deadline - 1
    runner.tick()
    assert not fake.deleted
    clock.now = deadline
    runner.tick()
    assert engine.get(1).state == State.LOST
    assert fake.deleted == [job.session_id]


# TASK-16
def test_restart_cleanup(tmp_path: Path, clock: Clock) -> None:
    path = tmp_path / "q"
    engine = core(path, 1, clock=clock)
    submit(engine)
    fake = Fake()
    Runner(engine, fake).tick()
    sid, token = fake.ready(engine)
    known = engine.reserve(1, sid, 4)
    assert known
    fake.costs[known] = 1
    engine.reserve(1, sid, 3)
    clock.now = 100
    runner = Runner(core(path, 1, clock=clock), fake)
    runner.tick()
    clock.now = 159
    runner.tick()
    assert engine.get(1).state == State.RUNNING
    clock.now = 160
    fake.crash = True
    with pytest.raises(SystemExit):
        runner.tick()
    with pytest.raises(SessionDenied):
        engine.check_worker(1, sid, token)
    fake.crash = False
    Runner(core(path, 1, clock=clock), fake).tick()
    Runner(core(path, 1, clock=clock), fake).tick()
    assert fake.deleted == [sid, sid] and len(fake.launches) == 1
    assert engine.spent(1) == 4


# TASK-17
@pytest.mark.parametrize("delay", [-1, 0, 59, 60])
def test_recovery_window(tmp_path: Path, clock: Clock, delay: int) -> None:
    path = tmp_path / "q"
    engine = core(path, 1, clock=clock)
    submit(engine, 60)
    fake = Fake()
    Runner(engine, fake).tick()
    sid, token = fake.ready(engine)

    save_checkpoint(engine, 1, sid, token)
    clock.now = 60
    assert engine.sweep()[0].state == State.EXPIRED
    with pytest.raises(SessionDenied):
        save_checkpoint(engine, 1, sid, token)
    clock.now += delay
    runner = Runner(core(path, 1, clock=clock), fake)
    runner.tick()
    if delay < 0:
        assert not fake.recovered and fake.deleted == [sid]
        clock.now = 60
    runner.tick()
    assert fake.recovered == ([engine.checkpoint(1)] if delay < 60 else [])
    assert not fake.published and engine.get(1).state == State.EXPIRED


# TASK-16
@pytest.mark.parametrize(
    ("elapsed", "expected"),
    [
        (0, State.FAILED),
        (-1, State.FAILED),
        (360, State.LOST),
        (3600, State.EXPIRED),
        (1, State.CANCELLED),
    ],
)
def test_failed_launch(
    tmp_path: Path, clock: Clock, elapsed: int, expected: State
) -> None:
    class Failed(Fake):
        def launch(
            self, assignment: Assignment, request: TaskRequest, token: SecretStr
        ) -> None:
            super().launch(assignment, request, token)
            clock.now += elapsed
            if expected == State.CANCELLED:
                engine.cancel(assignment.number)
            raise OSError

    clock.now = 100
    engine = core(tmp_path / "q", 1, clock=clock)
    submit(engine)
    fake = Failed()
    Runner(engine, fake).tick()
    job, secret = fake.launches[0]
    assert fake.deleted == [job.session_id]
    assert engine.get(1).state == expected
    with pytest.raises(SessionDenied):
        engine.check_worker(1, job.session_id, secret.get_secret_value())


# TASK-17
def test_retry_shipping(tmp_path: Path, clock: Clock) -> None:
    path = tmp_path / "q"
    engine = core(path, 1, clock=clock)
    submit(engine)
    fake = Fake()
    runner = Runner(engine, fake)
    runner.tick()
    accept(engine, 1, *fake.ready(engine))
    fake.retry = True
    runner.tick()
    assert engine.get(1).state == State.SHIPPING
    fake.retry = False
    Runner(core(path, 1, clock=clock), fake).tick()
    runner.tick()
    assert len(fake.deleted) == 1 and len(fake.published) == 2
    assert fake.published[0] == fake.published[1]
    assert engine.get(1).state == State.SUCCEEDED


# TASK-16
def test_cleanup_retry(tmp_path: Path, clock: Clock) -> None:
    class Interrupted(Fake):
        def stop_calls(self, session_id: str) -> dict[int, int]:
            if not self.deleted:
                raise OSError
            return self.costs

    engine = core(tmp_path / "q", 1, clock=clock)
    submit(engine)
    submit(engine)
    fake = Interrupted()
    runner = Runner(engine, fake)
    runner.tick()
    sid, _ = fake.ready(engine)
    engine.reserve(1, sid, 4)
    engine.cancel(1)
    runner.tick()
    assert fake.deleted == [sid] and len(fake.launches) == 1
    assert engine.claim() is None
    runner.tick()
    assert fake.deleted == [sid, sid] and len(fake.launches) == 2
    assert engine.spent(1) == 4


# TASK-16
def test_foreign_settlement(tmp_path: Path, clock: Clock) -> None:
    engine = core(tmp_path / "q", 2, clock=clock)
    submit(engine)
    submit(engine)
    fake = Fake()
    runner = Runner(engine, fake)
    runner.tick()
    runner.tick()
    second = fake.launches[1][0]
    reservation = engine.reserve(2, second.session_id, 4)
    assert reservation
    fake.costs[reservation] = 0
    engine.cancel(1)
    runner.tick()
    assert engine.spent(2) == 4
    assert fake.deleted == [fake.launches[0][0].session_id]


# TASK-17
def test_retry_checkpoint(tmp_path: Path, clock: Clock) -> None:
    engine = core(tmp_path / "q", 1, clock=clock)
    submit(engine)
    fake = Fake()
    runner = Runner(engine, fake)
    runner.tick()
    sid, token = fake.ready(engine)
    save_checkpoint(engine, 1, sid, token)
    (file,) = tmp_path.rglob("*.bundle")
    file.chmod(0)
    clock.now = 60
    runner.tick()
    assert fake.deleted == [sid] and not fake.recovered
    file.chmod(0o600)
    clock.now += 1
    runner.tick()
    assert fake.recovered == [engine.checkpoint(1)]
    assert engine.get(1).state == State.LOST


# TASK-17
def test_publication_quarantine(tmp_path: Path, clock: Clock) -> None:
    class Interrupted(Fake):
        def publish(self, work: Work) -> str | None:
            (file,) = tmp_path.rglob("*.bundle")
            file.chmod(0)
            return super().publish(work)

    engine = core(tmp_path / "q", 1, clock=clock)
    submit(engine)
    submit(engine)
    fake = Interrupted()
    runner = Runner(engine, fake)
    runner.tick()
    accept(engine, 1, *fake.ready(engine))
    runner.tick()
    runner.tick()
    assert engine.get(1).state == State.SHIPPING
    assert len(fake.published) == 1 and len(fake.launches) == 2


# TASK-15
def test_admission_outage(tmp_path: Path, clock: Clock) -> None:
    def admit(request: TaskRequest) -> str:
        if request.prompt == "offline":
            raise OSError
        return example_bundle()[0]

    engine = TaskEngine(tmp_path / "q", capacity=2, clock=clock, admit=admit)
    engine.set_daily_budget(100)
    submit(engine)
    engine.submit(engine.get(1).request.model_copy(update={"prompt": "offline"}))
    fake = Fake()
    runner = Runner(engine, fake)
    runner.tick()
    sid, _ = fake.ready(engine)
    runner.tick()
    clock.now = 60
    runner.tick()
    assert fake.deleted == [sid] and len(fake.launches) == 1
    assert engine.get(1).state == State.LOST
    assert engine.get(2).state == State.QUEUED


# TASK-17
def test_recovery_delivery_after_cutoff(tmp_path: Path, clock: Clock) -> None:
    class Interrupted(Fake):
        def recover(self, work: Work) -> None:
            if self.retry:
                raise OSError
            super().recover(work)

    path = tmp_path / "q"
    engine = core(path, 1, clock=clock)
    submit(engine)
    fake = Interrupted()
    runner = Runner(engine, fake)
    runner.tick()
    sid, token = fake.ready(engine)
    save_checkpoint(engine, 1, sid, token)
    expected = engine.checkpoint(1)
    assert expected
    clock.now = 60
    assert engine.sweep()[0].state == State.LOST
    clock.now += 59
    fake.retry = True
    runner.tick()
    assert not fake.recovered and fake.deleted == [sid]
    clock.now += 1
    fake.retry = False
    reopened = Runner(core(path, 1, clock=clock), fake)
    reopened.tick()
    reopened.tick()
    assert fake.recovered == [expected]
    assert engine.get(1).state == State.LOST


# TASK-17
def test_select_before_cleanup(tmp_path: Path, clock: Clock) -> None:
    class SlowDelete(Fake):
        def delete(self, session_id: str) -> None:
            super().delete(session_id)
            clock.now += 1

    engine = core(tmp_path / "q", 2, clock=clock)
    fake = SlowDelete()
    runner = Runner(engine, fake)
    for number in (1, 2):
        submit(engine)
        runner.tick()
        job, secret = fake.launches[-1]
        token = secret.get_secret_value()
        engine.worker_contact(number, job.session_id, token, Signal.READY)
        save_checkpoint(engine, number, job.session_id, token)
    clock.now = 60
    assert len(engine.sweep()) == 2
    clock.now = 119
    runner.tick()
    assert [work.assignment.number for work in fake.recovered] == [1, 2]
