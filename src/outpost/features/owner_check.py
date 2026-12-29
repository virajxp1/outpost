"""The owner's saved repository check. The core trusts it for a limited time.

The App cannot see runners, secrets, environments, webhooks, collaborators or
who else a ruleset exempts. The owner's own login can. `outpost repo check`
saves what it found, and the core requires a recent pass before each write.
"""

import fcntl
import json
import os
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from outpost.adapters.github import CheckNeeded
from outpost.features.repo_check import Approvals, Facts, Result
from outpost.private import private_directory, private_read, replace_private_file

# How long the owner's check counts for every setting that the App cannot see.
OWNER_CHECK_SECONDS = 24 * 3600
FILE = "repo-check.json"
AGE = "repo-check.age"
_AGE_STEP = 60  # Save the age this often, in seconds.
_LOCK = "repo-check.lock"
_MAX_BYTES = 256 << 10
_LOCK_TRIES = 20


@dataclass(frozen=True)
class Subject:
    """What a check is about. A result for anything else does not count."""

    repository: str
    repository_id: int
    app_id: int
    installation_id: int
    approvals: Approvals

    @property
    def digest(self) -> str:
        settings = self.approvals.model_dump(mode="json")
        names = [self.repository, self.repository_id, self.app_id]
        text = json.dumps([*names, self.installation_id, settings], sort_keys=True)
        return sha256(text.encode()).hexdigest()


class Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    subject: str
    checked_at: float  # When the check began, since it reads settings from then on.
    outcome: Literal["ready", "refused"]
    # A later check has begun. If it ended without a result, this one is void.
    checking: bool = False
    branch: str | None = None
    environments: list[str] = []
    rulesets: dict[str, str] = {}


class _Age(BaseModel):
    """The most that a core has seen of one result, so no restart forgets it."""

    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    checked_at: float
    age: float


@dataclass(frozen=True)
class Status:
    """What the owner sees. Times are Unix seconds."""

    until: float | None
    problem: str | None
    checked_at: float | None = None


class CheckRunning(Exception):
    """Another check of the same folder has not finished."""


def when(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%d %H:%M UTC")


@contextmanager
def _lock(folder: Path, mode: int, tries: int) -> Generator[bool]:
    """The operating system drops the lock if its holder dies."""
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
    fd = os.open(folder / _LOCK, flags, 0o600)
    try:
        held = False
        for attempt in range(tries):
            try:
                fcntl.flock(fd, mode | fcntl.LOCK_NB)
                held = True
                break
            except BlockingIOError:
                if attempt + 1 < tries:
                    time.sleep(0.05)
        yield held
    finally:
        os.close(fd)


def _read(folder: Path) -> Record | None:
    """Return None for a missing or damaged file, which counts as no check."""
    try:
        if not private_directory(folder):
            return None
        return Record.model_validate_json(private_read(folder / FILE, _MAX_BYTES))
    except (OSError, ValidationError):
        return None


class Recorder:
    """Save one check. A fault counts from the moment it is found."""

    def __init__(self, folder: Path, subject: str, started: float) -> None:
        self._folder = folder
        self._subject = subject
        self._started = started
        self._refused = False

    def _save(self, record: Record) -> None:
        data = record.model_dump_json(indent=2).encode() + b"\n"
        replace_private_file(self._folder / FILE, data)

    def begin(self) -> None:
        """Keep an earlier result only while this check is alive."""
        earlier = _read(self._folder)
        if earlier is None or earlier.checking:
            earlier = self._record("refused")
        self._save(earlier.model_copy(update={"checking": True}))

    def fault(self) -> None:
        if not self._refused:
            self._refused = True
            self._save(self._record("refused"))

    def finish(self, facts: Facts | None) -> float | None:
        """Save the result. Return the time until which it counts."""
        if self._refused or facts is None:
            self._refused = False  # Write again, in case the file was replaced.
            self.fault()
            return None
        self._save(
            self._record("ready").model_copy(
                update={
                    "branch": facts.branch,
                    "environments": sorted(facts.environments),
                    "rulesets": dict(facts.rulesets),
                }
            )
        )
        (self._folder / AGE).unlink(missing_ok=True)  # It is about an older result.
        return self._started + OWNER_CHECK_SECONDS

    def _record(self, outcome: Literal["ready", "refused"]) -> Record:
        return Record(subject=self._subject, checked_at=self._started, outcome=outcome)


def record_check(
    folder: Path,
    subject: Subject,
    check: Callable[[Callable[[], None]], Result],
    *,
    clock: Callable[[], float] = time.time,
) -> tuple[Result, float | None]:
    """Run a check and save it. Pass `check` what to call at its first fault."""
    with _lock(folder, fcntl.LOCK_EX, _LOCK_TRIES) as held:
        if not held:
            raise CheckRunning("Another repository check is still running")
        recorder = Recorder(folder, subject.digest, clock())
        recorder.begin()
        result = check(recorder.fault)
        facts = result.facts if result.ready else None
        return result, recorder.finish(facts)


def discard_check(folder: Path) -> None:
    """Drop a saved result that no longer has matching settings."""
    with _lock(folder, fcntl.LOCK_EX, _LOCK_TRIES) as held:
        if not held:
            raise CheckRunning("Another repository check is still running")
        (folder / FILE).unlink(missing_ok=True)


class OwnerCheck:
    """Read the saved result again at every use."""

    def __init__(
        self,
        folder: Path,
        subject: Subject,
        *,
        clock: Callable[[], float] = time.time,
        steady: Callable[[], float] = time.monotonic,
    ) -> None:
        self._folder = folder
        self._subject = subject.digest
        self._command = (
            f"Run outpost repo check {subject.repository} --settings with the "
            "folder of this core"
        )
        self._clock = clock
        self._steady = steady
        self._guard = Lock()
        self._checked: float | None = None
        self._first = self._age = self._saved = 0.0
        if (record := _read(folder)) is not None:
            with suppress(OSError):  # Every use looks again and pauses.
                self._observe(record)

    def _observe(self, record: Record) -> float:
        """Return the age. It never falls for one result, whatever the clock does.

        Raise OSError if the folder cannot keep it.
        """
        with self._guard:
            age = self._clock() - record.checked_at
            steady = self._steady()
            if record.checked_at != self._checked:
                self._saved = self._earlier(record)
                self._age = max(self._saved, age)
                self._first = steady - self._age
                self._checked = record.checked_at
            self._age = max(self._age, age, steady - self._first)
            if self._age - self._saved >= _AGE_STEP:
                seen = _Age(checked_at=record.checked_at, age=self._age)
                data = seen.model_dump_json().encode()
                replace_private_file(self._folder / AGE, data)
                self._saved = self._age
            return self._age

    def _earlier(self, record: Record) -> float:
        try:
            seen = _Age.model_validate_json(private_read(self._folder / AGE, 1024))
        except FileNotFoundError:
            return 0.0
        except ValidationError:
            raise OSError("Damaged age") from None
        return seen.age if seen.checked_at == record.checked_at else 0.0

    def _settled(self) -> Record | None:
        """Drop a result if a later check ended without one."""
        record = _read(self._folder)
        if record is None or not record.checking:
            return record
        with _lock(self._folder, fcntl.LOCK_SH, 1) as free:
            record = _read(self._folder)
            if free and record is not None and record.checking:
                return record.model_copy(update={"outcome": "refused"})
            return record

    def _judge(self) -> tuple[Record | None, float | None, str | None]:
        try:
            record = self._settled()
        except OSError:
            record = None
        if record is None:
            return None, None, "The owner's repository check is missing or unreadable"
        if self._clock() < record.checked_at:
            return None, None, "The owner's repository check is dated in the future"
        try:
            age = self._observe(record)
        except OSError:
            return None, None, "The repository check's saved age is unreadable"
        if record.checking and record.outcome == "refused":
            return None, None, "The owner's last repository check did not finish"
        if record.outcome != "ready" or record.branch is None:
            return None, None, "The owner's last repository check found a fault"
        if record.subject != self._subject:
            problem = (
                "The owner's repository check is for other settings. Restart the core "
                "if you changed live.json"
            )
            return None, None, problem
        if age >= OWNER_CHECK_SECONDS:
            hours = OWNER_CHECK_SECONDS // 3600
            problem = f"The owner's repository check is over {hours} hours old"
            return None, None, problem
        return record, self._clock() + OWNER_CHECK_SECONDS - age, None

    def current(self) -> Record:
        record, _, problem = self._judge()
        if record is None:
            raise CheckNeeded(f"{problem}. {self._command}")
        return record

    def status(self) -> Status:
        record, until, problem = self._judge()
        checked = record.checked_at if record else None
        return Status(until, problem and f"{problem}. {self._command}", checked)
