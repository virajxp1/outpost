# Local worker access

The trusted core uses [TaskEngine](../../src/outpost/features/tasks.py) to
give a worker access to one [claimed task](tasks.md). Run the offline
session canary from the repository root with
`uv run --locked --extra core pytest -q tests/test_sessions.py tests/test_session_races.py`.
It uses temporary databases and no worker process or external service.

| ID | Behavior | Verification |
| --- | --- | --- |
| SESSION-1 | Only the core may call `issue_token(number, session_id)` for a live session. Return a fresh masked secret. Reissue replaces the prior token atomically. Persist only its digest across reopen. Keep credentials off task records and events. Upgrading a v3 queue preserves active work and spend without granting access. | [test_issue_rotate_and_reopen](../../tests/test_sessions.py), [test_failed_rotation](../../tests/test_sessions.py), [test_upgrade_without_grant](../../tests/test_sessions.py) |
| SESSION-2 | `worker_contact(number, session_id, token, signal)` accepts only HEARTBEAT and READY from the matching active session. Return its state. Unknown, malformed, cross-session and revoked credentials or other actions raise SessionDenied without changing contact, events, state or spend. The core may call `revoke_token` repeatedly on an active session without closing the task. | [test_worker_scope](../../tests/test_sessions.py) |
| SESSION-3 | Check [timeouts](tasks.md) under the writer lock. At a deadline, a valid contact records the due outcome and denies access. A request to issue a new token records the same outcome and raises TaskConflict. Invalid credentials cannot close a task. | [test_late_contact](../../tests/test_sessions.py), [test_cannot_issue_after_deadline](../../tests/test_sessions.py) |
| SESSION-4 | Leaving STARTING or RUNNING for any inactive state removes access in the state transaction. Preserve reservations for settlement. Contact racing cancellation, rotation or revocation either commits first or is denied. A failed cancellation preserves the original token. | [test_exit_clears_credential](../../tests/test_sessions.py), [test_contact_races_revocation](../../tests/test_session_races.py), [test_cancel_event_abort_rolls_back_token_revocation](../../tests/test_session_races.py) |

Model requests use the [model gateway](gateway.md) with the same token.
The core must deliver the value of the returned `SecretStr` privately.
If delivery fails, issue a replacement. Keep tokens out of logs, commands
and task prompts. A session ID by itself grants no access.
