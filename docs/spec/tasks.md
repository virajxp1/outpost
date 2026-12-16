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

## Queue and session ownership

Use [TaskEngine](../../src/outpost/features/tasks.py) with a private SQLite
file. Opening an empty file initializes the queue. Supply a capacity on the
core that claims work. Owner operations need only the path. Each call returns
a snapshot. The core must use the result of a successful claim to start work.

| ID | Behavior | Verification |
| --- | --- | --- |
| TASK-3 | On submit, revalidate the request and assign a positive task number. Persist the request, state and ordered transition history across reopen. An unknown number raises TaskNotFound. A failed transaction leaves no partial changes. Create owner-only files even through a symbolic link. Reject foreign schemas including views. | [test_reopen](../../tests/test_task_queue.py), [test_revalidate_before_enqueue](../../tests/test_task_queue.py), [test_failed_event_rolls_back_claim](../../tests/test_task_queue.py), [test_reject_foreign_database](../../tests/test_task_queue.py), [test_private_database](../../tests/test_task_queue.py) |
| TASK-4 | The first configured capacity (1 through 2,147,483,647) applies to the file. Refuse mismatches and unconfigured claims. Claim the lowest queued number and set STARTING with a unique session ID and claim time. Return None if empty or at capacity. Only STARTING and RUNNING hold slots. | [test_claim_order_and_capacity](../../tests/test_task_queue.py) |
| TASK-5 | Cancelling a queued task prevents any session. Active cancellation releases the slot and retains the closed session ID for audit. Cancelling again returns CANCELLED without another event. | [test_cancel_before_claim](../../tests/test_task_queue.py), [test_cancel_after_claim_keeps_session_across_reopen](../../tests/test_task_races.py) |
| TASK-6 | Competing claims cannot take the same task or exceed capacity. A claim racing cancellation either loses and returns None, or commits first and the subsequent cancellation closes that session. | [test_competing_connections_claim_capacity_once](../../tests/test_task_races.py), [test_cancel_claim_race_has_one_serialized_outcome](../../tests/test_task_races.py) |
