"""Task inputs and state rules shared by the core and owner surfaces."""

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator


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
    time_limit_seconds: int = Field(gt=0, le=2**31 - 1)
    budget_cents: int = Field(gt=0, le=2**31 - 1)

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
