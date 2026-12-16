# Local task engine

The trusted core uses [task rules](../../src/outpost/kernel/tasks.py) to
validate a request from the owner and decide whether a state change is legal.

| ID | Behavior | Verification |
| --- | --- | --- |
| TASK-1 | Require a repository slug (two slash-separated names of ASCII letters, digits, dot, underscore or hyphen, excluding dot segments), a nonblank prompt and positive integer seconds and USD cents up to 2,147,483,647. Trim outer whitespace, reject extra fields and preserve the validated request. | [test_request](../../tests/test_task_rules.py), [test_invalid_request](../../tests/test_task_rules.py) |
| TASK-2 | Allow only the edges below. Reject all others, including repeats and changes to terminal outcomes. | [test_transition_matrix](../../tests/test_task_rules.py) |

| From | Allowed next states |
| --- | --- |
| QUEUED | STARTING, CANCELLED |
| STARTING | RUNNING, CANCELLED, FAILED, LOST, EXPIRED |
| RUNNING | SHIPPING, CANCELLED, FAILED, LOST, EXPIRED |
| SHIPPING | SUCCEEDED, FAILED |
| CANCELLED, FAILED, LOST, EXPIRED, SUCCEEDED | None |
