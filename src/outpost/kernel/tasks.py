"""Task inputs and state rules shared by the core and owner surfaces."""

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Limits stored in SQLite stay within a signed 32-bit integer.
MAX_INT32 = 2**31 - 1
# Task numbers and reservation IDs are positive SQLite rowids.
MAX_ROWID = 2**63 - 1


class TaskRequest(BaseModel):
    model_config = ConfigDict(
        strict=True,
        revalidate_instances="always",
        frozen=True,
        extra="forbid",
        str_strip_whitespace=True,
    )

    repository: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
    prompt: str = Field(min_length=1)
    time_limit_seconds: int = Field(gt=0, le=MAX_INT32)
    budget_cents: int = Field(gt=0, le=MAX_INT32)

    @field_validator("repository")
    @classmethod
    def reject_dot_segments(cls, value: str) -> str:
        if any(part in {".", ".."} for part in value.split("/")):
            raise ValueError("repository names cannot be dot segments")
        return value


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


def within(value: object, low: int, high: int) -> bool:
    """Accept only a real int (not bool) in the inclusive range."""
    return type(value) is int and low <= value <= high


_ACTIVE_EXITS = {State.FAILED, State.LOST, State.CANCELLED, State.EXPIRED}
_NEXT = {
    State.QUEUED: {State.STARTING, State.CANCELLED},
    State.STARTING: {State.RUNNING} | _ACTIVE_EXITS,
    State.RUNNING: {State.SHIPPING} | _ACTIVE_EXITS,
    State.SHIPPING: {State.SUCCEEDED, State.FAILED},
}


def check_transition(current: State, target: State) -> None:
    if target not in _NEXT.get(current, set()):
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
) -> State | None:
    elapsed = now - claimed_at
    if elapsed >= limit:
        return State.EXPIRED
    if state == State.STARTING:
        if elapsed >= 1800 or (last_contact is None and elapsed >= 360):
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
