# Local OpenCode worker

The core gives [run](../../src/outpost/worker/main.py) a request function
bound to one session, a container lease and a separate activity callback.
It boots the repository devcontainer and drives OpenCode inside it over
exec streams. The container has no network and never receives the token.
Only the core validates the bundle and accepts work.

The core starts the worker as a separate process through
[LocalCompute](../../src/outpost/features/local.py). A worker that finishes
removes its own container. The core confirms removal in every case.

| ID | Behavior | Verification |
| --- | --- | --- |
| WORKER-1 | Verify the SHA-256 of the pinned executable, then start it inside the devcontainer. Require one completed edit to an allowed file, successful foreground test with PASS and successful idle outcome. Kill the agent on exit. Keep its system prompt equal to the [recorded](../architecture/opencode.md) one. | [test_server, test_checksum, test_pin_required, test_requires_tool_success and test_system_prompt_matches_recording](../../tests/test_worker_opencode.py) |
| WORKER-2 | Report ready after setup. Send contact every five seconds while running, including blocked model calls. Report agent requests separately. Stop contact once the agent exits, even during a model call. Kill the agent on denied contact. Tolerate failed transport for three minutes after the last answered heartbeat was sent, so a core can be away for two minutes and start again ([CLOUD-10](cloud.md)). Then kill the agent and open no further container, even if the core answers later. A check that already runs may finish within its own limit. | [test_session, test_contact_stops_with_agent, test_contact_survives_a_short_outage_only and test_lost_contact_is_noticed_during_a_blocked_heartbeat](../../tests/test_worker.py), [test_lost_worker_opens_no_further_container and test_agent_does_not_start_after_contact_is_lost](../../tests/test_owner_checks.py), [slow model call](../../scripts/check_worker.py) |
| WORKER-3 | Import only the assigned base. Without a live model, accept only the regular fixture files. Reject setup hooks. Commit only the edited file of at most 4096 bytes as a direct child of that base. Bound both bundles by the core byte limit. | [test_assigned_checkout, test_wrong_base and test_unsafe_tree](../../tests/test_worker_repository.py), [test_read_answer](../../tests/test_worker.py) |
| WORKER-4 | Require the repository's `sh test.sh` to exit 1 before the edit. A [continued](tasks.md) base may already pass, so accept 0 or 1 there. Ignore what it prints then. Require it to pass in the devcontainer on a fresh copy of the committed files. Submit the same bundle for checkpoint and result in that order. Stop on refusal. | [test_session and test_requires_failing_test](../../tests/test_worker.py), [test_failing_test_may_print, test_continuation_may_start_passing, test_continue_from_accepted_result](../../tests/test_live_worker.py), [test_continuation_launch](../../tests/test_local.py), [test_continuation_reaches_cloud_worker](../../tests/test_reconciliation.py) |
| WORKER-5 | Accept one bounded, anonymous chat request at a time from the agent. Reject malformed requests and oversized or failed server replies. While waiting for the agent, allow 15 seconds for each request or reply and stop when it exits. Send the response head at once, because the core can be slow and OpenCode repeats a request that gets none for five minutes. Keep the last reply open until the agent is idle. | [test_model_request, test_the_response_starts_before_the_reply, test_bad_model_request, test_bad_reply, test_trickle and test_agent_death](../../tests/test_worker_opencode.py) |
| WORKER-6 | Start one process per session. Pass the address, certificate pin, token, assignment and prompt on standard input, never in arguments or the environment. Pass only the variables needed to find Git and Docker. Call the core over the pinned worker listener. A refusal ends the worker. So does a lost reply, except to a heartbeat, progress update or [file transfer](files.md). Never repeat a model request, which could bill twice. On failure print only the error type. | [test_private_launch, test_worker_requests and test_worker_entry](../../tests/test_local.py) |
| WORKER-7 | On delete, kill the session's process group, then remove its container by session label and its private temporary directory. Allow for a container that appears late unless the worker exited cleanly. On close, attempt every session before reporting a failure. Retry only failed sessions. A restarted core can remove the container and temporary directory by session ID but lacks the process handle to kill a hung worker. The local canary retains that handle and kills its own hung worker. | [test_delete, test_close_retries_only_failed_sessions, test_stuck_worker_is_retried and test_remove_only_this_session](../../tests/test_local.py) |
| WORKER-8 | With a live model, accept at most 40 plain UTF-8 files with ASCII names and UTF-8 contents without control characters except tabs and line endings, each at most 4096 bytes and with names and contents within 24 KiB total. Require `.devcontainer.json`, `test.sh` and a file to edit. Reject links, other hidden files, agent instruction files and names with spaces or wildcards. Show the model every file within the core's 64 KiB request and refuse a larger prompt or request. Offer it only an exact edit and `sh test.sh`, and let it edit neither required file. Require the first model turn to be one edit whose old text occurs exactly once, ignoring the kind of line ending. Otherwise stop before OpenCode applies it or asks for another turn. Keep the file's line endings. Commit only a result of that edit, even when the test rewrites the checkout, and keep the file's mode. Refuse a changed OpenCode tool list. | [test_repository_task, test_line_endings, test_commit_keeps_line_endings, test_inexact_edit, test_inexact_edit_stops_early, test_test_side_overwrite, test_long_names_count_toward_limit, test_instructions_and_request_are_bounded](../../tests/test_live_worker.py), [test_live_model_launch](../../tests/test_local.py), [repository task](../../scripts/check_worker.py) |

Run the [integration check](../../scripts/check_worker.py) with local Docker,
the validation images and the [pinned OpenCode image](../architecture/opencode.md).

```sh
uv run --locked --extra core python scripts/check_worker.py
```

The check uses the core HTTP apps in process and a scripted upstream. It
inspects the container for the running pinned executable and absence of a
network, and matches the edit to the agent's own tool result. It checks
the accepted parent and tip in SHIPPING, one edit in an ordinary small
repository through the narrowed tools, agent death during a model call
followed by 60 seconds of simulated silence (LOST), budget refusal (EXPIRED)
and cancellation during final upload (CANCELLED). Every case requires denied
token reuse and container removal. It does not publish.
