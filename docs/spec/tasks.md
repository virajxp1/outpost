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
file. Opening an empty file initializes the queue. Supply a capacity and set the [daily budget](spending.md)
before claiming work. Owner operations need only the path. Each call returns
a snapshot. The core must use the result of a successful claim to start work.

| ID | Behavior | Verification |
| --- | --- | --- |
| TASK-3 | On submit, revalidate the request and assign a positive task number. Persist the request, state and ordered transition history across reopen. An unknown number raises TaskNotFound. A failed transaction leaves no partial changes. Create owner-only files even through a symbolic link. Reject foreign schemas including views. | [test_reopen](../../tests/test_task_queue.py), [test_revalidate_before_enqueue](../../tests/test_task_queue.py), [test_failed_event_rolls_back_claim](../../tests/test_task_queue.py), [test_reject_foreign_database](../../tests/test_task_queue.py), [test_private_database](../../tests/test_task_queue.py) |
| TASK-4 | The first configured capacity (1 through 2,147,483,647) applies to the file. Refuse mismatches and claims without a capacity or [daily budget](spending.md). Claim the lowest queued number and set STARTING with a unique session ID and claim time. Return None if empty, at capacity or out of daily budget (SPEND-2). Only STARTING and RUNNING hold slots. | [test_claim_order_and_capacity](../../tests/test_task_queue.py), [test_claim_waits_while_daily_budget_is_spent](../../tests/test_spending.py), [test_reserve_rejects_bad_input](../../tests/test_spending.py) |
| TASK-5 | Cancelling a queued task prevents any session. Active cancellation releases the slot and retains the closed session ID for audit. Cancelling again returns CANCELLED without another event. | [test_cancel_before_claim](../../tests/test_task_queue.py), [test_cancel_after_claim_keeps_session_across_reopen](../../tests/test_task_races.py) |
| TASK-6 | Competing claims cannot take the same task or exceed capacity. A claim racing cancellation either loses and returns None, or commits first and the subsequent cancellation closes that session. | [test_competing_connections_claim_capacity_once](../../tests/test_task_races.py), [test_cancel_claim_race_has_one_serialized_outcome](../../tests/test_task_races.py) |

## Driving a session

Worker contact follows the [session access rules](sessions.md).
The trusted core calls `restart()` once at boot before accepting traffic.
It calls `sweep()` periodically and submits [signals](../../src/outpost/kernel/tasks.py)
as they arrive. The engine runs no timer in the background. Reads never
advance time. The first committed change wins a race with cancellation.

| ID | Behavior | Verification |
| --- | --- | --- |
| TASK-7 | Only the matching STARTING or RUNNING session can report. HEARTBEAT records contact without advancing state. READY records contact and moves STARTING to RUNNING. A repeated READY while RUNNING records contact only. At 360 seconds from claim without first contact, or 1,800 seconds without READY, mark LOST. | [test_startup](../../tests/test_task_lifecycle.py), [test_session_guard](../../tests/test_task_lifecycle.py), [test_repeated_ready](../../tests/test_task_lifecycle.py) |
| TASK-8 | At 60 seconds of running silence from the later of last contact and core restart, mark LOST. Opening the database grants no grace. Reject a report observed by the core before claim or restart, or in the future. Also reject HEARTBEAT or READY observed before the last contact. Without `observed_at`, read the receipt time after acquiring the writer lock. | [test_silence](../../tests/test_task_lifecycle.py), [test_restart_grace](../../tests/test_task_lifecycle.py), [test_delayed_contact](../../tests/test_task_lifecycle.py), [test_report_waiting_for_lock](../../tests/test_task_lifecycle.py), [test_buffered_exit_after_later_contact](../../tests/test_task_lifecycle.py) |
| TASK-9 | On a sweep or valid signal, check the limit from claim before checking loss or applying the signal. At the limit, close as EXPIRED. Budget refusal is SPEND-2. FAILURE closes as FAILED. Return any slot immediately. | [test_time_limit](../../tests/test_task_lifecycle.py), [test_exit](../../tests/test_task_lifecycle.py) |
| TASK-10 | WORK_ACCEPTED moves RUNNING to SHIPPING, releases the slot and blocks cancellation. List pending publications across restarts. Commit SUCCEEDED with an HTTPS GitHub draft URL for the task's repository, ignoring ASCII case only, and a positive pull number, or FAILED on definitive publication failure. Replaying the same success, or a failure after shipping, is harmless. Reject a different result. | [test_recover_publication](../../tests/test_task_lifecycle.py), [test_publication_failure](../../tests/test_task_lifecycle.py), [test_draft_url_ignores_repository_case](../../tests/test_task_lifecycle.py), [test_repeated_publication_failure](../../tests/test_task_lifecycle.py) |

Use the core's Unix clock in seconds. When dispatching a buffered signal,
pass the original core receipt time as `observed_at`. Never trust a worker's
clock. The core sends WORK_ACCEPTED only after validating the result.
The publisher must reconcile by task number before retrying a pending item.
On a transient error, leave it pending. Use `finish_publication(number, None)`
only for a definitive failure. SQLite cannot make an external publication
atomic with its local acknowledgement.
