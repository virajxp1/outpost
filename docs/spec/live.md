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
| SMOKE-3 | Before paying, read the key's own settings. Require a credit limit of at most $1 that never resets and an expiry within a day. Then require OpenRouter's public list to show the provider as zero retention for this model, without safety retention. | [test_uncapped_key, test_route_that_may_keep_prompts, test_shared_key_file](../../tests/test_live_smoke.py) |
| SMOKE-4 | Send each model request once over HTTPS to one provider with zero retention, denied data collection, no fallback, the price ceiling and reasoning off. Refuse redirects, error statuses and replies that are cut short, not UTF-8 or over 1 MiB or 300 seconds. Closing the socket on cancellation ends a blocked read. Errors never quote a reply. | [test_request_policy, test_bad_reply, test_cancel_unblocks_read](../../tests/test_live_smoke.py) |
| SMOKE-5 | `github` commits one new text file to a random `outpost/` branch and opens a draft. It then closes the draft, deletes the branch and revokes the token, also after a failure, a lost reply or Ctrl-C. Act on known names first, then require three empty listings after a confirmed delete, because GitHub can list changes late. If cleanup fails, name the branch, even if the token cannot be revoked either. A token that cannot be revoked is reported. | [test_github_draft, test_ctrl_c_finishes_cleanup, test_interrupted_token_mint_warns, test_failed_revocation_keeps_the_branch_name, test_failed_delete_with_stale_listing, test_normal_revocation_failure_warns, test_truncated_listing_names_branch, test_lost_write_is_cleaned_up, test_cleanup_survives_stale_listing, test_failed_cleanup_names_the_branch](../../tests/test_live_smoke.py) |
| SMOKE-6 | Before writing, require an installation on exactly this repository with Contents write, Pull requests write and Metadata read, and a protected default branch. Never target Outpost itself. Given the expected commit, the cleanup helper spares a branch that holds another one. | [test_unsafe_installation, test_never_targets_outpost, test_retire_spares_other_commits](../../tests/test_live_smoke.py) |
| SMOKE-7 | Sign App tokens with OpenSSL from a key file that only the owner can access. Report a GitHub status without the reply text. Treat a cut-off reply as temporary. | [test_app_jwt, test_github_status, test_truncated_github_reply](../../tests/test_live_smoke.py) |

`model` prints the cost that OpenRouter reported. OpenRouter charges when a
request finishes, so a key limit can be crossed by the last request. The
prepaid balance is the outer cap.
A killed process cannot clean up. Look for an `outpost/` branch afterwards.
