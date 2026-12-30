# Live checks

The owner runs these checks before Outpost handles a real task. Follow the
[setup steps](../engineering/live-setup.md) first. Tests use in-memory
stand-ins and make no external call.

## Smoke checks

The [script](../../scripts/live_smoke.py) has two commands. Each needs only
its own credential and runs alone.

| ID | Behavior | Verification |
| --- | --- | --- |
| SMOKE-1 | Without `--live`, exit 2 before any connection. | [test_needs_approval](../../tests/test_live_smoke.py) |
| SMOKE-2 | `model` sends one streamed tool request and saves the reply to a new file. Keep the framing, field names, numbers and known text. Replace identifiers, unknown strings and unknown lines. Refuse an existing file before any request. Pass only with a completed `edit` call whose arguments match the tool schema, a reported cost and an end marker. Leave no file if nothing arrived. | [test_model_saves_sanitized_stream, test_unknown_lines_are_redacted, test_unusable_reply_fails, test_edit_arguments_must_match_schema, test_malformed_choices_fail_cleanly, test_rejected_request_can_be_repeated](../../tests/test_live_smoke.py) |
| SMOKE-3 | Before paying, read the key's own settings. Require a credit limit of at most $1 that never resets and an expiry within a day. With `--accept-key-limits` accept any limit above $0 or none, any reset, and any future expiry or none. Print them as a warning. Still refuse a key that OpenRouter rejects, that has expired or whose limits are unknown. Every other check stays. In both cases require OpenRouter's public list to show the provider as zero retention for this model, without safety retention. | [test_uncapped_key, test_accepted_key_limits, test_accepted_limits_need_a_working_key, test_accepted_limits_keep_the_route_check, test_route_that_may_keep_prompts, test_shared_key_file](../../tests/test_live_smoke.py) |
| SMOKE-4 | Send each model request once over HTTPS (only GATE-12 repeats it) to one provider with zero retention, denied data collection, no fallback, the price ceiling and reasoning off. Refuse redirects, error statuses and replies that are cut short, not UTF-8 or over 1 MiB or 300 seconds. Closing the socket on cancellation ends a blocked read. Errors never quote a reply. | [test_request_policy, test_bad_reply, test_cancel_unblocks_read](../../tests/test_live_smoke.py) |
| SMOKE-5 | `github` commits one new text file to a random `outpost/` branch and opens a draft. It then closes the draft, deletes the branch and revokes the token, also after a failure, a lost reply or Ctrl-C. Act on known names first, then require three empty listings after a confirmed delete, because GitHub can list changes late. If cleanup fails, name the branch, even if the token cannot be revoked either. A token that cannot be revoked is reported. | [test_github_draft, test_ctrl_c_finishes_cleanup, test_interrupted_token_mint_warns, test_interrupted_revocation_warns, test_failed_revocation_keeps_the_branch_name, test_failed_delete_with_stale_listing, test_normal_revocation_failure_warns, test_truncated_listing_names_branch, test_lost_write_is_cleaned_up, test_cleanup_survives_stale_listing, test_failed_cleanup_names_the_branch](../../tests/test_live_smoke.py) |
| SMOKE-6 | Before writing, require an installation on exactly this repository with the agreed permissions (REPO-7), and a protected default branch. Write with a token for this repository that holds only Contents write, Pull requests write and Metadata read. Never target Outpost itself. Given the expected commit, the cleanup helper spares a branch that holds another one. | [test_unsafe_installation, test_smoke_token_scope, test_smoke_names_missing_permissions, test_never_targets_outpost, test_retire_spares_other_commits](../../tests/test_live_smoke.py) |
| SMOKE-7 | Sign App tokens with OpenSSL from a key file that only the owner can access. Report a GitHub status without the reply text. Treat a cut-off reply as temporary. | [test_app_jwt, test_github_status, test_truncated_github_reply](../../tests/test_live_smoke.py) |

`model` prints the cost that OpenRouter reported. OpenRouter charges when a
request finishes, so a key limit can be crossed by the last request. The
prepaid balance is the outer cap.
A killed process cannot clean up. Look for an `outpost/` branch afterwards.

## Live core

`outpost serve DIRECTORY --live` runs one [core](../../src/outpost/live.py)
for the disposable test repository. The core holds both credentials and runs
[repository tasks](worker.md) in local Docker workers. The owner submits tasks
with the [CLI](cli.md) and reviews the drafts.

| ID | Behavior | Verification |
| --- | --- | --- |
| LIVE-1 | Without `--live`, the command and the check exit 2 before any connection. | [test_needs_approval](../../tests/test_live_core.py) |
| LIVE-2 | Before contacting a service, require a private folder with valid settings, both keys, an [owner's check](live-rules.md#the-owners-check) that still counts, an arm64 Docker server with the pinned images and a free queue held for the run. If the App has the old permissions without the three later reads, name the fix. Refuse Outpost itself and a queue whose GitHub access was stopped. Then apply SMOKE-3, including its flag, to the key and route before any GitHub access. Name the cause and exit 1. Never print a secret. | [test_unsafe_setup, test_missing_file, test_missing_images, test_images_need_arm64_and_a_pull, test_one_core, test_lock_before_services, test_failed_task_is_removed, test_uncapped_key, test_accepted_key_limits, test_folder_must_be_real_directory, test_check_must_be_recent, test_repository_id_is_required, test_router_key_symlink_is_refused, test_app_with_the_old_permissions](../../tests/test_live_core.py) |
| LIVE-3 | Set the daily limit from the settings, serve on loopback and print the options for the CLI. Hold no GitHub token between operations (REPO-8). Stop after 23 hours of clock time, before the worker certificate expires, on Ctrl-C or on SIGTERM. Then remove running workers and end GitHub access. Queued tasks wait for the next run. | [test_serve_command, test_stops_before_the_certificate_expires, test_serves_past_an_hour, test_sleep_counts_towards_the_limit, test_owner_token_recovers_empty, test_owner_token_recovers_garbage, test_one_draft_then_nothing](../../tests/test_live_core.py) |
| LIVE-4 | The [check](../../scripts/check_live_cli.py) holds the queue lock, refuses to start beside an unfinished or unrecovered task or when the daily limit cannot cover another check, and submits one with the installed command. Pass only if the open draft holds the tested commit, the default branch is unchanged, the worker is gone and the spend is settled within 10 cents. | [test_one_draft_then_nothing, test_refuses_unfinished_task, test_refuses_unrecovered_task, test_no_pass_without_a_verified_draft, test_daily_limit_below_budget, test_daily_limit_exhausted, test_check_holds_queue_lock](../../tests/test_live_core.py) |
| LIVE-5 | On success, failure, Ctrl-C or SIGTERM the check stops the core, ends its task, closes its draft and deletes its branch. It leaves a branch with anyone else's commit alone. If removal fails, it names the branch and the first error. | [test_one_draft_then_nothing, test_failed_task_is_removed, test_failed_removal_names_branch, test_unreachable_cleanup_names_branch_and_cause, test_cleanup_runs_when_abandon_fails, test_signal_cleanup_completes, test_verify_failure_removes_branch, test_cleanup_spares_absent_ref](../../tests/test_live_core.py) |
| LIVE-6 | Without a `discord` setting, never read a bot token or contact Discord. With it, validate the numeric IDs, positive limits and a task budget within the daily limit, and require the token in `discord-token`, readable only by the owner, before contacting a service. Name the wrong field or file and exit 1. Never print the token. Every LIVE-2 check still applies. Then take [Discord commands](discord.md) while the core runs. The check validates these settings but takes no commands. | [test_discord_setting_starts_control, test_discord_is_off_by_default, test_wrong_discord_setting, test_unsafe_discord_token, test_discord_keeps_other_checks, test_check_leaves_discord_off](../../tests/test_live_core.py) |
| LIVE-7 | Every hour repeat the SMOKE-3 check that the provider keeps no prompts. Stop at once if it may. Without an answer, retry every minute and stop after ten. | [test_route_is_checked_every_hour](../../tests/test_live_core.py) |
| LIVE-8 | Tell the owner at the start until when the repository check counts, again two hours before that ends, and when it no longer counts. Notice a clock that was set back between runs (OCHECK-6). | [test_owner_hears_before_and_when_the_check_ends, test_clock_set_back_between_runs](../../tests/test_live_core.py) |
| LIVE-9 | Serve only `virajxp1/outpost-sandbox` with GitHub's ID 1507786477. Match both. This fixed entry selects the strict disposable [worker rules](worker.md), never those for [real repositories](real-repositories.md). Refuse every other repository before contacting a service. | [test_only_the_sandbox_is_served_with_the_strict_rules, test_only_the_disposable_repository, test_repository_id_is_required](../../tests/test_live_core.py) |
| LIVE-10 | On macOS keep one `/usr/bin/caffeinate -i -w CORE_PID` running while at least one task runs. Start it with the first task. Stop it after the last, however that ends, and when the core stops. Replace one that ends early or fails to start, at most once a minute. Log one warning per run for any such problem and never fail the task. Use no shell, task data or environment variables. On other systems do nothing. The Mac may still sleep between two tasks or before it publishes a draft, and continues once awake. This stops idle sleep only: a closed lid or an empty battery still stops the work. | [test_starts_once_and_stops_after_last_task, test_next_task_starts_a_new_process_at_once, test_stops_when_cleanup_raises, test_stops_on_core_shutdown_even_when_close_raises, test_closed_guard_never_starts_again, test_failed_task_start_does_not_leave_a_process, test_replaces_a_process_that_ended_early, test_start_failure_does_not_affect_task, test_missing_caffeinate_warns_once, test_stop_failure_does_not_affect_cleanup, test_command_is_fixed_without_secrets, test_linux_is_a_silent_noop](../../tests/test_keep_awake.py), [test_core_keeps_the_mac_awake, test_core_checks_the_process_regularly](../../tests/test_live_core.py) |

A change to a setting that the App can see pauses the repository at the next
task, push or draft. For the others the [owner's check](live-rules.md#the-owners-check)
counts for at most 24 hours.

The [rehearsal](../../scripts/rehearse_live.py) runs the same check with real
Docker workers and OpenCode. Both services are in memory; a connection that
bypasses the stand-in fails before reaching the network
([test_rehearsal_refuses_real_connections](../../tests/test_live_core.py)).
Run it after a change to this path:

```sh
uv run --locked --extra core python scripts/rehearse_live.py
```
