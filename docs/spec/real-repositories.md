# Working in a real repository

How the [worker](../../src/outpost/worker/real.py) lets the agent read files
on demand over many turns, instead of putting every file in one prompt.
Nothing selects this path yet. The disposable repository keeps the rules in
[the worker spec](worker.md).

Everything in the container is untrusted, including what the agent says it did.
The core judges only the commit, under the [change rules](changes.md) and the
[spending limits](spending.md#limits-for-real-repositories). The worker's own
checks below give an early and clear reason. They are not a security boundary.

| ID | Behavior | Verification |
| --- | --- | --- |
| REAL-1 | Offer the model `edit`, `write` and `shell`. Answer one request at a time until the agent finishes, with one tool call in each reply. Wait up to five minutes for its next request, so one command can run that long. Send a heartbeat every five seconds throughout. | [test_long_session, test_five_minute_command](../../tests/test_real_worker.py), [test_a_large_edit_fits_one_reply](../../tests/test_worker_opencode.py), [test_recorded_session](../../tests/test_long_recording.py), [real Docker](../../scripts/check_worker.py) |
| REAL-2 | Prompt with the task, the limits, the kinds of [protected file](changes.md#protected-files), the checks, the root `AGENTS.md` and the names of the files, never their contents. Mark a symbolic link as left out. The core sends no checks yet. List at most 16 KiB of names and say how many are missing. Refuse a task whose prompt would fill over half of a request. | [test_prompt_lists_names_only, test_prompt_is_bounded](../../tests/test_real_worker.py) |
| REAL-3 | Allow 192 KiB for each model request on its own route and 4,096 output tokens. Show the model at most 16 KiB of a command's output. Let it set only a command's text. The worker adds a longer timeout for OpenCode, so OpenCode never moves a command to the background, and removes it from the history that the core sees. Turn off OpenCode's own summaries. | [test_shell_limit_is_hidden_and_fixed, test_model_cannot_set_shell_options, test_settings, test_limits_match_the_core](../../tests/test_real_worker.py), [test_request_size_on_its_own_route, test_disposable_route_keeps_its_size](../../tests/test_real_core.py), [real Docker](../../scripts/check_worker.py) |
| REAL-4 | Stop with a [fixed reason](../../src/outpost/kernel/stops.py) that the owner can read at the 41st call, a command over five minutes, a conversation over 192 KiB as the core counts it, a request of an unknown shape, a refused call, a provider that does not answer or an agent that fails. Name the 30-minute limit of the container too, and give any other failure a general reason. Send each notice once, so the reason still fits in the [log](tasks.md). A spent budget expires the task. | [test_stop_at_forty_calls, test_command_over_the_limit, test_request_size_counts_escapes, test_unknown_request, test_core_refusal, test_provider_failure, test_agent_failure, test_container_ends_before_the_result, test_any_other_failure_has_a_reason, test_repeated_notices_leave_room_for_the_reason](../../tests/test_real_worker.py), [test_forty_calls_through_the_core, test_budget_ends_a_long_session, test_owner_sees_the_reason](../../tests/test_real_core.py), [test_unknown_http_request_has_a_reason, test_dead_container_is_not_an_unknown_request](../../tests/test_worker_opencode.py) |
| REAL-5 | After the agent finishes, kill every process it left, then find what changed. Accept exactly one changed or new plain-text file of at most 256 KiB. Commit it on the assigned base with its mode unchanged. Refuse no change, several files, a deleted file and a file or folder in place of a link. A build output that the agent leaves behind counts as a file. | [test_result_refused, test_too_many_files_to_list, test_new_file](../../tests/test_real_worker.py) |
| REAL-6 | Send no checkpoint before the agent finishes. A worker lost in the middle ends the task as LOST, keeps its charges and accepts no work. | [test_long_session](../../tests/test_real_worker.py), [test_lost_in_the_middle](../../tests/test_real_core.py) |
| REAL-7 | OpenCode adds a message when the date changes, and that is an unknown request. When UTC midnight could fall within the container's life, run the agent in a time zone 12 hours behind, where the date stays the same. Its commands get the same `TZ` variable. | [test_no_midnight, test_zone_reaches_only_the_agent](../../tests/test_real_worker.py) |
| REAL-8 | Import only the assigned base, with at most 2,000 files and 32 MiB. Accept binary files and names with brackets, parentheses, `@` and `+`. Leave a symbolic link out of the container but keep it in the commit. Refuse a submodule and names with other characters, including spaces. Git takes every path literally. | [test_intake, test_file_count, test_intake_refused, test_submodule_refused, test_history_leaves_no_room, test_only_the_assigned_base](../../tests/test_real_worker.py) |
| REAL-9 | Require a live model, the spending limits and the key rule together. A missing one is an error, never a fallback to the smaller path. Do not accept a key with other limits. | [test_profile_needs_both_limits, test_real_route, test_real_repository_needs_a_model](../../tests/test_real_core.py) |

The container ignores the repository's own container settings and uses the
approved Alpine image, without a network. It lives for at most 30 minutes. The
base's full history must still fit the [bundle limits](bundles.md) with 1 MiB
to spare for the change (REAL-8).
