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

## Core HTTP surfaces

Install the core extra. Construct [Core](../../src/outpost/app.py) with a
private queue path, random owner bearer secret (at least 32 printable ASCII
characters without spaces), repository policy, installation adapter, compute
adapter and approved routes. Set the daily budget, then start it with
[run_core](../../src/outpost/service.py), a private IPv4 address, certificate,
key, stop event and two ports. Deliver the SHA-256 digest of the DER leaf privately
with launch configuration. The fixture uses loopback and synthetic credentials.

| ID | Behavior | Verification |
| --- | --- | --- |
| API-1 | Bind owner HTTP to loopback and worker HTTPS to RFC 1918 or test loopback. Start one queue loop after both listeners start. Suppress access logs. The worker checks the leaf pin before sending credentials. | [test_listeners](../../tests/test_listeners.py), [test_private_only](../../tests/test_listeners.py), [test_tls_required](../../tests/test_listeners.py), [test_queue_listeners](../../tests/test_core_api.py) |
| API-2 | Only the owner submits a TaskRequest, through POST /tasks or [continue](tasks.md) (CONT-1 and CONT-2, which refuse with 409). Apply the [live rules](live-rules.md) before enqueue and again at claim. While the repository is paused, answer 409 with the reason and create no task. Return 201 and the number. Reject invalid bearer credentials with 401, denied policy with 403, invalid input with 422 and oversized JSON above 64 KiB with 413. | [test_private_failure](../../tests/test_core_api.py), [test_scoped_exchange](../../tests/test_core_api.py) |
| API-3 | Require the matching active bearer token under /tasks/{number}/{session}/. GET base exports only the assigned reviewed history. POST ready and heartbeat take empty bodies. POST model accepts up to 64 KiB through the gateway. POST checkpoint and result accept raw bundles up to 16 MiB and 64 commits through TASK-12. Close the private upload on disconnect (400) or a 30 second receive timeout (408). Only a committed final result returns SHIPPING. POST stop takes a fixed reason (TASK-21) and POST checked a commit ID ([CHECK-10](owner-checks.md)). Other bodies get 422, longer ones 413, and a report that does not fit the task 409. Deny revoked credentials with 401, model refusal with 403 and invalid bundles with 422. Return 503 without provider diagnostics on unexpected failure. | [test_interrupted_upload](../../tests/test_core_api.py), [test_provider_failure](../../tests/test_core_api.py), [test_scoped_exchange](../../tests/test_core_api.py) |
| API-4 | Serialize admission, base transfer and [publication](publication.md) through one installation. When any of them hits an installation stop (REPO-7), block all further installation access for this queue, including on restart. Keep other accepted work and pinned checkpoints pending meanwhile. A temporary inspection or base transfer failure (OSError from the transport) denies an owner or worker request without a stop. A continue request returns 503 with a fixed message (CONT-2). At claim it leaves the task queued under TASK-15. | [test_publisher_stop_blocks_core](../../tests/test_core_api.py), [test_core_stop_blocks_publisher](../../tests/test_core_api.py), [test_outage_is_not_a_stop](../../tests/test_core_api.py), [test_admission_outage_backs_off](../../tests/test_core_api.py), [test_base_transfer_failure](../../tests/test_core_api.py) |
| API-5 | Owner GET /tasks/{number} returns only the number, state, repository, draft URL and the reason of a FAILED task if it has one ([TASK-20, TASK-21](tasks.md), [CHANGE-8](changes.md), [live rules](live-rules.md#outcomes)), otherwise null. POST /tasks/{number}/cancel applies TASK-5 and returns the same fields. Require the owner token for both. Return 404 for an unknown task and 409 when the state forbids cancellation, including SHIPPING. | [test_owner_view](../../tests/test_core_api.py), [test_cancel_before_claim_and_while_shipping](../../tests/test_cli_flow.py) |
| API-6 | While `run_core` serves a queue, it is the only writer. It takes an exclusive lock on the adjacent `.core-lock` file before restart recovery and holds it until both listeners close. Refuse a second core and every local `--db` command meanwhile, and refuse to start during a local command. Report any startup failure through `started`. The lock ends with the process. The file stays. | [test_core_is_only_writer, test_core_waits_for_local_command and test_lock_follows_links](../../tests/test_cli_flow.py) |
| API-7 | Owner GET `/repositories/status` returns the repository, whether GitHub access is stopped, why the last use of GitHub paused it or null, and until when the [owner's check](live-rules.md#the-owners-check) counts in UTC. A newer check that passed ends the shown pause. | [test_repository_status, test_a_fresh_check_ends_the_shown_pause](../../tests/test_core_api.py) |
| API-8 | Limit the worker calls that make the core download files or start a container: GET base, GET packages before the core has the list, and POST checkpoint and result. Run one of them at a time for each session and answer another with 503, which is not counted. Accept 12 in total, also ones that fail, then answer 429. A worker sends four such calls, each once. The rest leaves room to send each three times after lost replies. Other calls go on. Model calls also ask GitHub, and the [spending limits](spending.md) bound those. The count is in memory, so it starts again when the core restarts. | [test_costly_calls_run_one_at_a_time, test_costly_calls_have_a_fixed_total, test_total_leaves_room_for_lost_replies, test_a_call_without_the_token_uses_nothing_up](../../tests/test_worker_calls.py) |

The core sends every accepted result and pinned checkpoint through its own
[publisher](publication.md). A compute adapter never delivers work.
On an installation stop, immediately suspend or uninstall the App. Keep the adjacent `.installation-stop` marker until the operator
has stopped the core and installed the App again with the agreed access.
