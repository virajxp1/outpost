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
file. Opening an empty file initializes the queue. Before claiming work, set
the capacity, [daily budget](spending.md) and admission policy (TASK-11).
Owner operations need only the path. Each call returns a snapshot.

| ID | Behavior | Verification |
| --- | --- | --- |
| TASK-3 | On submit, revalidate the request and assign a positive task number. Persist the request, state and ordered transition history across reopen. An unknown number raises TaskNotFound. A failed transaction leaves no partial changes. Create owner-only files even through a symbolic link. Reject foreign schemas including views. | [test_reopen](../../tests/test_task_queue.py), [test_revalidate_before_enqueue](../../tests/test_task_queue.py), [test_failed_event_rolls_back_claim](../../tests/test_task_queue.py), [test_reject_foreign_database](../../tests/test_task_queue.py), [test_private_database](../../tests/test_task_queue.py) |
| TASK-4 | The first configured capacity (1 through 2,147,483,647) applies to the file. Refuse mismatches and claims without a capacity or [daily budget](spending.md). After admission, claim the lowest queued number and set STARTING with a unique session ID and claim time. Return None if empty, at capacity or out of daily budget (SPEND-2). Count STARTING, RUNNING and managed exits awaiting cleanup (TASK-16) against capacity. | [test_claim_order_and_capacity](../../tests/test_task_queue.py), [test_claim_waits_while_daily_budget_is_spent](../../tests/test_spending.py), [test_reserve_rejects_bad_input](../../tests/test_spending.py) |
| TASK-5 | Cancelling a queued task prevents any session. Active cancellation follows TASK-4 for capacity and retains the closed session ID for audit. Cancelling again returns CANCELLED without another event. | [test_cancel_before_claim](../../tests/test_task_queue.py), [test_cancel_after_claim_keeps_session_across_reopen](../../tests/test_task_races.py) |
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
| TASK-9 | On a sweep or valid signal, or before creation intent, launch acknowledgement or worker delivery, check the limit from claim before checking loss or applying the signal. At the limit, close as EXPIRED. Budget refusal is SPEND-2. FAILURE closes as FAILED. Release capacity per TASK-4. | [test_time_limit](../../tests/test_task_lifecycle.py), [test_exit](../../tests/test_task_lifecycle.py), [test_create_past_deadline_not_bootstrapped](../../tests/test_reconciliation.py), [test_creation_intent_past_deadline_issues_no_provider](../../tests/test_reconciliation.py) |
| TASK-10 | Final acceptance moves RUNNING to SHIPPING, blocks cancellation and follows TASK-4 for capacity. List pending publications across restarts, omitting those that [PUB-5](publication.md) delays. Commit SUCCEEDED with an HTTPS GitHub draft URL for the task's repository, ignoring ASCII case only, and a positive pull number, or FAILED on definitive publication failure. Replaying the same success, or a failure after shipping, is harmless. Reject a different result. | [test_recover_publication](../../tests/test_task_lifecycle.py), [test_publication_failure](../../tests/test_task_lifecycle.py), [test_draft_url_ignores_repository_case](../../tests/test_task_lifecycle.py), [test_repeated_publication_failure](../../tests/test_task_lifecycle.py) |

Use the core's Unix clock in seconds. When dispatching a buffered signal,
pass the original core receipt time as `observed_at`. Never trust a worker's
clock. Only the [disposable probe](docker.md) can send a bare WORK_ACCEPTED.
The publisher must reconcile by task number before retrying a pending item.
On a transient error, leave it pending. Use `finish_publication(number, None)`
only for a definitive failure. SQLite cannot make an external publication
atomic with its local acknowledgement.

## Assignment and durable handoff

The trusted core passes `admit` to the engine. This callback checks the
validated request against the owner's policy and returns the approved base
commit or None. It may run more than once under contention. Launch compute
only from a successful claim. Read the binding with `assignment(number)`.

| ID | Behavior | Verification |
| --- | --- | --- |
| TASK-11 | Leave the head queued unless its number fits the [bundle limits](bundles.md) and fresh admission returns a full lowercase SHA-1. Resolve the base outside the writer lock. Recheck the same request, queue position, capacity and budget at claim. Bind the repository, base, root (the first task number) and `refs/heads/outpost/<root>` to one immutable session. A continuation's parent, root and expected draft never change. Keep probe claims separate. | [test_claim_requires_fresh_admission](../../tests/test_handoff.py), [test_only_supported_roots_can_start](../../tests/test_handoff.py), [test_admission_cannot_transfer_to_next_task](../../tests/test_handoff.py), [test_assignment_cannot_be_rewritten](../../tests/test_handoff.py), [test_fixture_never_enters_normal_dispatch](../../tests/test_handoff.py) |
| TASK-12 | For a RUNNING session, validate against the assigned base and stage only the rebuilt bundle. Recheck token, assignment, deadlines and file at commit. Reject a clock reading before claim, restart or last contact. Commit tip, SHA-256, size, file key, SHIPPING and revocation together. On restart discard unreferenced regular bundle files in this store. Withhold missing, unreadable, corrupt or mismatched work from publication and both acknowledgements. | [test_reopen_after_commit](../../tests/test_handoff.py), [test_wrong_base](../../tests/test_handoff.py), [test_commit_rechecks](../../tests/test_handoff.py), [test_stage_must_match_at_commit](../../tests/test_handoff.py), [test_quarantine](../../tests/test_handoff.py), [test_process_death](../../tests/test_handoff.py), [test_restart_respects_queue_ownership](../../tests/test_handoff.py), [test_cleanup_leaves_unexpected_directories](../../tests/test_handoff.py) |
| TASK-13 | Upgrade queues from versions 1 through 11 without losing assignments, requests, events, sessions, credentials, files or charges. Apply TASK-11 to queued work. Unassigned active sessions keep their slots and cannot be claimed again. Preserve legacy SHIPPING rows without dispatching them. | [test_upgrade_and_restore, test_upgrade_keeps_files](../../tests/test_upgrades.py), [test_upgrade_requires_fresh_admission](../../tests/test_upgrades.py), [test_upgrade_withholds_legacy_shipping](../../tests/test_upgrades.py) |
| TASK-14 | Under the same authorization and validation rules, replace the checkpoint without advancing state or extending contact. After revocation the core can read previously committed work only. A checkpoint never authorizes publication or changes a terminal outcome. | [test_commit_rechecks](../../tests/test_handoff.py), [test_abort_before_commit](../../tests/test_handoff.py), [test_replace_checkpoint](../../tests/test_handoff.py), [test_read_during_replacement](../../tests/test_handoff.py), [test_checkpoint_only_recovery](../../tests/test_handoff.py) |

Call `save_checkpoint` or `accept_work` with the number, session ID, token,
[unbuffered upload stream](bundles.md) and core-selected limits. The caller
closes the stream, including on refusal. The core retrieves
verified bytes with `checkpoint(number)` or `accepted_work(number)`. Use
`pending_publications()` for discovery and check the returned work again at
use. A missing result means stop. Never substitute a checkpoint. These
operations use offline fixtures. They do not push to a remote.

## Queue driver

| ID | Behavior | Verification |
| --- | --- | --- |
| TASK-15 | Start one runner before serving. Restart once, then sweep each tick using TASK-7 through TASK-9. Apply TASK-4 through TASK-6 to dispatch. On admission I/O failure leave the task queued, pace its retries with the [PUB-5](publication.md) schedule and continue sweeping on every tick. Deliver a private token only for a fresh managed claim. Never relaunch an active session on reopen. | [test_dispatch](../../tests/test_runner.py), [test_admission_outage](../../tests/test_runner.py), [test_admission_outage_backs_off](../../tests/test_core_api.py), [test_start_deadline](../../tests/test_runner.py), [test_restart_cleanup](../../tests/test_runner.py) |
| TASK-16 | On launch error, or when a worker is known to have exited before READY, close the matching active session even after clock rollback. A running session that exits stays under TASK-8. Preserve timeouts and concurrent exits. On every managed exit including SHIPPING revoke access, stop calls and delete compute by session ID. Retry interrupted cleanup across restart before reusing its slot. Settle only confirmed costs belonging to this task and preserve unknown charges. | [test_failed_launch](../../tests/test_runner.py), [test_worker_exit](../../tests/test_runner.py), [test_restart_cleanup](../../tests/test_runner.py), [test_cleanup_retry](../../tests/test_runner.py), [test_foreign_settlement](../../tests/test_runner.py) |
| TASK-17 | Retry pending accepted publication after I/O failure, paced by [PUB-5](publication.md). A rejected acknowledgement must not block other tasks. Separately, for managed LOST or EXPIRED exits, collect only the last verified core checkpoint before 60 seconds from recorded exit, retrying unavailable files within that window. Defer selection while the clock precedes the recorded exit. Persist all selected digests before scheduling or deleting compute. Retry delivery of that verified selection across restart even after the window closes. Never accept further worker input, change the outcome or request a draft for partial work. | [test_retry_shipping](../../tests/test_runner.py), [test_publication_quarantine](../../tests/test_runner.py), [test_retry_checkpoint](../../tests/test_runner.py), [test_select_before_cleanup](../../tests/test_runner.py), [test_recovery_delivery_after_cutoff](../../tests/test_runner.py), [test_recovery_window](../../tests/test_runner.py), [test_recovery_selection_precedes_boot_reconciliation](../../tests/test_reconciliation.py) |
| TASK-18 | Persist the core's last liveness tick and measure a verified outage from it across restart. Advance liveness on explicit core ticks, completed provider work, and a background heartbeat inside thread-safe reentrant blocking scopes around admission, publication, recovery, launch and compute calls; opening a database without a persisted tick grants no grace, an uncompleted provider call uses its last persisted heartbeat so verified outage survives while a long blocked interval stays bounded by heartbeats, and a backward clock rollback resets the future timestamp, accumulated startup grace, future restart and boot-start baselines and future last-contact stamps while a small backstep within tolerance preserves grace. Grant measured outage time and boot-before-serving time (including an earlier boot that crashed before serving) as startup grace to managed STARTING sessions so first-contact and READY deadlines are fair while actual task expiry remains independent. Start the RUNNING 60-second silence window and startup fairness once when the boot reconciliation attempt completes and the core begins serving, even if inventory was unavailable and new dispatch stays deferred; repeat calls are idempotent. Keep measuring from the later of last contact and restart. | [test_starting_deadline_grace_is_verified_outage_only](../../tests/test_reconciliation.py), [test_running_session_survives_120s_outage_and_post_restart_silence](../../tests/test_reconciliation.py), [test_running_session_real_post_restart_silence_still_lost](../../tests/test_reconciliation.py), [test_real_task_expiry_is_not_extended_by_restart_grace](../../tests/test_reconciliation.py), [test_owner_command_does_not_advance_core_liveness](../../tests/test_reconciliation.py), [test_clock_rollback_resets_future_liveness_before_next_outage](../../tests/test_reconciliation.py), [test_clock_rollback_clamps_future_last_contact](../../tests/test_reconciliation.py), [test_accumulated_grace_resets_on_clock_rollback](../../tests/test_reconciliation.py), [test_clock_rollback_during_boot_resets_restarted_baseline](../../tests/test_reconciliation.py), [test_small_clock_backstep_preserves_startup_grace](../../tests/test_reconciliation.py), [test_boot_rollback_clamps_future_boot_start](../../tests/test_reconciliation.py), [test_repeated_mark_serving_is_idempotent](../../tests/test_reconciliation.py), [test_provider_blocked_tick_heartbeat_limits_outage](../../tests/test_reconciliation.py), [test_hard_kill_during_blocked_call_preserves_verified_outage](../../tests/test_reconciliation.py), [test_hard_kill_during_long_blocked_call_uses_last_heartbeat](../../tests/test_reconciliation.py), [test_slow_boot_reconciliation_preserves_running_silence_window](../../tests/test_reconciliation.py), [test_slow_boot_reconciliation_preserves_starting_deadline](../../tests/test_reconciliation.py), [test_boot_crash_before_serving_credits_boot_and_outage](../../tests/test_reconciliation.py), [test_blocking_scope_is_reentrant](../../tests/test_reconciliation.py), [test_blocking_scope_supports_concurrent_threads](../../tests/test_reconciliation.py), [test_blocking_setup_failure_clears_depth](../../tests/test_reconciliation.py), [test_admission_runs_inside_blocking_marker](../../tests/test_reconciliation.py), [test_publish_runs_inside_blocking_marker](../../tests/test_reconciliation.py), [test_delivery_runs_inside_blocking_marker](../../tests/test_reconciliation.py) |

## Owner updates

| ID | Behavior | Verification |
| --- | --- | --- |
| OWNER-1 | Only the authenticated owner can GET `/tasks/{number}/events?after=0`. Replay events in increasing global sequence strictly after the supplied cursor, including after restart. Return spent_cents from the same ledger snapshot, including outstanding reservations. | [test_replay](../../tests/test_owner_events.py) |
| OWNER-2 | Accept session-authenticated worker log posts up to 1024 bytes. Store only the first 32 per task. The worker reports checkout, editing and testing in order, and `file transfer incomplete` after a failed [file transfer](files.md). Preserve exact labels checkout, installing, editing, building, testing and file transfer incomplete. Replace everything else with [redacted]. Treat labels as untrusted reports without lifecycle or routing authority. | [test_replay](../../tests/test_owner_events.py), [test_session](../../tests/test_worker.py) |
| OWNER-3 | Bind origin at submission (owner API, local or Discord). Never infer a legacy destination. Every final state creates one durable item for that origin. The owner API returns only drafts, and [Discord](discord.md) reports every outcome. Owner GET `/tasks/{number}/delivery` returns the same draft and ID until POST `/tasks/{number}/delivery/{id}` acknowledges it. Consumers must deduplicate by ID across retries before acknowledging. | [test_delivery_restart](../../tests/test_owner_events.py), [test_upgrade_and_restore](../../tests/test_upgrades.py) |
| TASK-19 | Owner POST `/tasks/{number}/extend` accepts only `{"seconds": 30}` with a positive signed 32-bit integer (422 otherwise). Return the task view on success. Under the writer lock check TASK-7 through TASK-9 first. Refuse inactive tasks, clock rollback before contact, unknown machine limits and cumulative time beyond the provider lifetime measured from claim (409). Pin that lifetime at claim. Atomically add seconds and append an event with added_seconds. Keep transition history, worker log quota, contact times, original request and spending unchanged. | [test_extend](../../tests/test_extension.py), [test_api](../../tests/test_extension.py), [test_race](../../tests/test_extension.py), [test_atomic](../../tests/test_extension.py), [test_provider_bound](../../tests/test_extension.py), [test_budget_expiry](../../tests/test_extension.py), [test_cancel_before_claim_and_while_shipping](../../tests/test_cli_flow.py) |

Use `outpost extend NUMBER --seconds 30` with the same connection options as
`cancel`. Each accepted request adds time. Check events before retrying after
a lost reply. Existing sessions without a recorded provider limit cannot be extended.

## Continue finished work

| ID | Behavior | Verification |
| --- | --- | --- |
| CONT-1 | Owner POST `/tasks/{number}/continue` takes TASK-1 fields for the same repository plus nonblank `context`. Store this owner-approved summary in the private prompt for the new worker. Return 201 with a new number. Give it a fresh time limit with zero inherited extensions, a new budget, credentials and OWNER-3 delivery. Preserve previous charges and apply the same UTC-day limit. | [test_owner, test_chain](../../tests/test_continuation.py) |
| CONT-2 | Require the branch to sit exactly at the parent's accepted result, even if its delivery later FAILED, or at its confirmed pinned checkpoint. Reject a missing or moved branch, a default branch that moved since the original task, a draft other than the one the parent recorded, an unfinished parent, an exhausted day or a later attempt on the branch that is unfinished or published with 409, the reason and no new task. An attempt that ended without publishing does not block a retry from its parent. Reuse a valid draft that a failed delivery opened without recording. Recheck the branch and draft at claim. If refused, log why, leave the task at the head of the queue and pace rechecks with the [PUB-5](publication.md) schedule until the branch is restored or the owner cancels. | [test_chain, test_owner, test_retry_after_unpublished_attempt, test_lost_attempt_blocks_until_recovered, test_changed_branch_backs_off, test_refusal_reasons, test_continue_pushed_failure, test_unfinished_parent_asks_to_wait, test_continue_root_with_unrecorded_draft](../../tests/test_continuation.py) |
| CONT-3 | Recheck the original task branch before transferring the assigned parent tip. Refuse drift, including a move during the transfer, without stopping the installation. Keep the worker endpoint separate from owner submission. | [test_owner, test_move_during_transfer_is_no_stop](../../tests/test_continuation.py) |

Send only context approved for the worker and model. Outpost copies no transcript
or credentials. If there is no published branch, submit a normal new task.
Without a live model the [worker](worker.md) accepts only its unrepaired
fixture, so a continuation there ends as FAILED. A [live run](../engineering/live-setup.md)
can be continued only until the owner deletes its branch or merges any draft.

## Owner overview

| ID | Behavior | Verification |
| --- | --- | --- |
| INDEX-1 | Only the authenticated owner can GET `/tasks`, `/spend/today` and `/repositories`. Return configured repository slugs from local policy. Exclude prompts, names, context, sessions and credentials. Treat activity as untrusted text, using the latest event's redacted label or state. | [test_private_index](../../tests/test_owner_index.py) |
| INDEX-2 | Return tasks by descending number in one query. Default to 25. Reject limits outside 1–100 or cursors outside positive signed rowids with 422. Pass `next_before` as exclusive `before` until null. New tasks appear on refresh. | [test_pages, test_deep_page](../../tests/test_owner_index.py) |
| INDEX-3 | Include TaskView, Unix creation and nullable end times, active seconds from claim until shipping or termination, lifetime spend including holds, budget, extended time limit, available extension seconds, root branch and parent number. Today's ledger reports UTC date, usage including holds and nullable daily limit in cents. | [test_private_index, test_lineage](../../tests/test_owner_index.py) |
| INDEX-4 | Return local action hints for cancel (including idempotent retry), extend, upload, continue and open_draft. Writes recheck eligibility, input and file quotas. Continue requires recorded work, available daily budget and no blocking successor. `continue_requires_live_check` is always true. Only the write verifies bundle contents and live GitHub state. | [test_actions, test_lineage](../../tests/test_owner_index.py) |
