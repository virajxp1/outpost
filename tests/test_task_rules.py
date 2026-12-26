import pytest
from pydantic import ValidationError

from outpost.kernel.tasks import State, TaskConflict, TaskRequest, check_transition


# TASK-1
def test_request() -> None:
    request = TaskRequest(
        repository=" org-1/project_2.git ",
        prompt=" fix checkout ",
        time_limit_seconds=1,
        budget_cents=2**31 - 1,
    )
    assert request.repository == "org-1/project_2.git"
    assert request.prompt == "fix checkout"
    with pytest.raises(ValidationError):
        request.budget_cents = 0


# TASK-1
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("repository", bad)
        for bad in ("", "repo", "/repo", "a/..", "./b", "a/b/c", "a/b c", "a/☃")
    ]
    + [
        (field, bad)
        for field in ("time_limit_seconds", "budget_cents")
        for bad in (False, True, "1", -1, 0, 1.5, 2**31)
    ]
    + [("prompt", " \n"), ("branch", "main")],
)
def test_invalid_request(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        TaskRequest.model_validate(
            {
                "repository": "org/repo",
                "prompt": "test",
                "time_limit_seconds": 1,
                "budget_cents": 1,
                field: value,
            }
        )


# TASK-2
def test_transition_matrix() -> None:
    active_exits = {"FAILED", "LOST", "CANCELLED", "EXPIRED"}
    expected = {
        "QUEUED": {"STARTING", "CANCELLED", "FAILED"},
        "STARTING": {"RUNNING"} | active_exits,
        "RUNNING": {"SHIPPING"} | active_exits,
        "SHIPPING": {"SUCCEEDED", "FAILED"},
    }
    assert set(State) == set(expected) | active_exits | {"SUCCEEDED"}
    for current in State:
        for target in State:
            if target in expected.get(current, set()):
                check_transition(current, target)
            else:
                with pytest.raises(TaskConflict):
                    check_transition(current, target)
