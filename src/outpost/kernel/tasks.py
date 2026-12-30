"""Task inputs and state rules shared by the core and owner surfaces."""

import re
from enum import StrEnum
from typing import Annotated, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)

from outpost.kernel.validation import TASK_NUMBER_PATTERN, slug_text

# Limits stored in SQLite stay within a signed 32-bit integer.
MAX_INT32 = 2**31 - 1
# Task numbers and reservation IDs are positive SQLite rowids.
MAX_ROWID = 2**63 - 1


def _repository_slug(value: str) -> str:
    if any(part in {".", ".."} for part in value.split("/")):
        raise ValueError("repository names cannot be dot segments")
    parsed = slug_text(value, segments=2)
    if parsed is None:
        raise ValueError("invalid repository name")
    return parsed


Repository = Annotated[
    str,
    AfterValidator(_repository_slug),
]


class TaskRequest(BaseModel):
    model_config = ConfigDict(
        strict=True,
        revalidate_instances="always",
        frozen=True,
        extra="forbid",
        str_strip_whitespace=True,
    )

    repository: Repository
    prompt: str = Field(min_length=1)
    time_limit_seconds: int = Field(gt=0, le=MAX_INT32)
    budget_cents: int = Field(gt=0, le=MAX_INT32)


class Extension(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    seconds: int = Field(gt=0, le=MAX_INT32)


class State(StrEnum):
    QUEUED = "QUEUED"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    SHIPPING = "SHIPPING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    LOST = "LOST"
    EXPIRED = "EXPIRED"


class TaskConflict(Exception):
    """The requested operation is incompatible with the current task."""


class TaskRefused(TaskConflict):
    """Waiting cannot help this task. Carries fixed core text for the owner."""


def within(value: object, low: int, high: int) -> bool:
    """Accept only a real int (not bool) in the inclusive range."""
    return type(value) is int and low <= value <= high


_ACTIVE_EXITS = {State.FAILED, State.LOST, State.CANCELLED, State.EXPIRED}
_NEXT = {
    State.QUEUED: {State.STARTING, State.CANCELLED, State.FAILED},
    State.STARTING: {State.RUNNING} | _ACTIVE_EXITS,
    State.RUNNING: {State.SHIPPING} | _ACTIVE_EXITS,
    State.SHIPPING: {State.SUCCEEDED, State.FAILED},
}
ACTIVE_STATES = frozenset({State.STARTING, State.RUNNING})


FINAL = frozenset(State) - _NEXT.keys()


def is_draft_url(repository: str, url: str) -> bool:
    """GitHub ignores ASCII case in the repository name."""
    repo = re.escape(repository)
    pattern = rf"https://github\.com/(?ai:{repo})/pull/{TASK_NUMBER_PATTERN}"
    return re.fullmatch(pattern, url) is not None


_REASON = 200


def owner_reason(text: str) -> str:
    """Fit a refusal into TaskView. Names on GitHub can hold any character."""
    plain = text.encode("ascii", "backslashreplace").decode()
    plain = "".join(c if c.isprintable() else " " for c in plain)
    return plain if len(plain) <= _REASON else plain[: _REASON - 3] + "..."


class TaskView(BaseModel):
    """What the owner may see of a task. Never add the prompt or session."""

    model_config = ConfigDict(
        strict=True, frozen=True, extra="forbid", hide_input_in_errors=True
    )

    number: int = Field(ge=1, le=MAX_ROWID)
    state: State
    repository: Repository
    draft_url: str | None
    # Why it failed, in fixed text or the core's own. Printable, as it reaches a terminal.
    reason: str | None = Field(default=None, pattern=rf"^[ -~]{{1,{_REASON}}}$")

    @model_validator(mode="after")
    def match_draft(self) -> Self:
        """Only a success has a draft, and it belongs to the task's repository."""
        if self.draft_url is None:
            valid = self.state != State.SUCCEEDED
        else:
            valid = self.state == State.SUCCEEDED and is_draft_url(
                self.repository, self.draft_url
            )
        if not valid:
            raise ValueError("draft URL does not match the task")
        if self.reason is not None and self.state != State.FAILED:
            raise ValueError("only a failed task has a reason")
        return self


def accepts_files(state: State) -> bool:
    return state == State.QUEUED or state in ACTIVE_STATES


def can_transition(current: State, target: State) -> bool:
    return target in _NEXT.get(current, set())


def check_transition(current: State, target: State) -> None:
    if not can_transition(current, target):
        raise TaskConflict(f"cannot change {current} to {target}")


class Signal(StrEnum):
    """Facts reported by the trusted core for a specific session."""

    HEARTBEAT = "HEARTBEAT"
    READY = "READY"
    WORK_ACCEPTED = "WORK_ACCEPTED"
    FAILURE = "FAILURE"


def timeout(
    state: State,
    now: float,
    claimed_at: float,
    limit: int,
    last_contact: float | None,
    restarted_at: float | None,
    startup_grace: float = 0.0,
) -> State | None:
    elapsed = now - claimed_at
    if elapsed >= limit:
        return State.EXPIRED
    if state == State.STARTING:
        # Only a verified core outage extends startup deadlines, never the
        # task's actual expiry above.
        online = elapsed - max(0.0, startup_grace)
        if online >= 1800 or (last_contact is None and online >= 360):
            return State.LOST
    elif state == State.RUNNING:
        assert last_contact is not None
        baseline = (
            max(last_contact, restarted_at)
            if restarted_at is not None
            else last_contact
        )
        if now - baseline >= 60:
            return State.LOST
    return None
