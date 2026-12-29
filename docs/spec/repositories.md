# Repository eligibility

The [core](../../src/outpost/features/repositories.py) checks the one
configured disposable repository before it admits a task, transfers history
or starts compute. It then resolves the protected default branch tip, or the
verified tip of a [continued](tasks.md) branch, into a private bare mirror.
[Publication](publication.md) rechecks the same gates
with the assigned task ref verified separately.
The [GitHub App adapter](../../src/outpost/adapters/github.py)
holds no credential and calls a separate authenticated
transport. The [GitHub.com transport](../../src/outpost/adapters/github_live.py)
creates [short tokens](#short-tokens) for each operation. The
[live core](live.md#live-core) starts it. Tests use synthetic fixtures. Every
refusal raises `RepositoryDenied` without retaining transport or evidence validation exceptions as context.

| ID | Behavior | Verification |
| --- | --- | --- |
| REPO-1 | Configure exactly one `OWNER/REPO` whose account is the owner. When a request names any other owner or repository, refuse it before contacting GitHub. | [test_allowlist](../../tests/test_repositories.py), [test_invalid_policy](../../tests/test_repositories.py) |
| REPO-2 | Recheck the [disposable repository gate](../engineering/test-repository.md) (GATE-1 to GATE-6) from complete, strictly typed evidence for the current tip on every check. When any field is missing, unknown, stale or unsafe, refuse before transfer. This covers an unlisted repository, missing or bypassable protection, a default branch that needs no approval or keeps one after a push, write or unknown workflow scopes, risky or unknown triggers, excess installation scope, a non-installation credential and exposed secrets. Reject default branch names Git would not accept, including the reserved name `HEAD`. | [test_refuse_before_fetch](../../tests/test_repositories.py), [test_missing_evidence](../../tests/test_repositories.py), [test_invalid_branch](../../tests/test_repositories.py) |
| REPO-3 | Accept only a self-contained v2 bundle of at most 16 MiB with exactly the reviewed default branch at the reviewed tip or the [CONT-3](tasks.md) root branch at its assigned tip. Apply the [BUNDLE-6](bundles.md) object count and expanded size limits. Index it with strict Git checks into a new bare repository with only that branch and no remote. A missing object, unreachable object, trailing data, other ref or moved tip leaves no mirror. A repository over a limit refuses only the task, because its size says nothing about the safeguards. | [test_a_large_repository_refuses_only_the_task](../../tests/test_repositories.py), [test_private_base](../../tests/test_repositories.py), [test_wrong_base](../../tests/test_repositories.py), [test_bad_transfer](../../tests/test_repositories.py), [test_incomplete_history](../../tests/test_repositories.py), [test_unreachable_object](../../tests/test_repositories.py), [test_pack_limits](../../tests/test_repositories.py), [test_transfer_limit](../../tests/test_repositories.py) |
| REPO-4 | Keep the installation credential inside the adapter. It never appears in representations, logs, exceptions, the mirror or the base bundle sent to a worker. | [test_private_base](../../tests/test_repositories.py), [test_private_evidence](../../tests/test_repositories.py), [test_private_failure](../../tests/test_repositories.py) |
| REPO-5 | Before installation, require all safeguards and the exact requested scope. Compare recorded settings, access and the complete branch and tag inventory immediately before installation and again at handoff. Reject any added, deleted or moved ref except those PUB-2 and [PUB-4](publication.md) allow, missing workflow review, settings or access drift, or installation mismatch. Before installation leave the App uninstalled. After installation withhold credentials and immediately suspend or uninstall the App. | [test_inventory_drift](../../tests/test_repositories.py), [test_preflight](../../tests/test_repositories.py), [test_settings_drift](../../tests/test_repositories.py), [test_private_failure](../../tests/test_repositories.py), [test_wrong_base](../../tests/test_repositories.py) |
| REPO-6 | The owner's [check](../../scripts/check_gates.py) reads GATE-1 and GATE-3 to GATE-6 settings with their own GitHub login, using GET requests only. Save evidence only if REPO-2 accepts it and, with `--same-as`, if nothing changed. Stop on a private or forked repository, an organization, another branch, any tag, `.github` or `.gitmodules` file, invitation, deploy key, secret or environment, and on a setting it cannot read. Require `--disposable` and `--synthetic` as the owner's confirmations. | [test_records_evidence, test_unsafe_setting, test_slow_answer, test_needs_confirmation, test_needs_synthetic_confirmation, test_rows_paginates_exactly_full_page, test_failed_output_write_leaves_no_file](../../tests/test_check_gates.py) |
| REPO-7 | The live transport accepts only one reviewed branch without workflows, no tags and exactly the agreed App permissions: Contents write, Pull requests write and read access to Metadata, Checks, Commit statuses and Deployments. On each inspection reread the installation, its repositories, the default branch, its protection flag and every branch and tag. Refuse a malformed reply or a reply with more than one page. Retry later after a rate limit, a server error, an incomplete reply or a local Git outage. A failed safeguard stops the installation, also during publication, and names its gate. So does any other permission set, except one that REPO-9 describes. | [test_publish, test_drift, test_live_limits, test_request, test_bad_reply, test_stop_survives_publication, test_inspect_stop_latches, test_policy_stop_names_gate_once, test_malformed_inventory, test_malformed_installation_reply, test_malformed_token_reply, test_malformed_pull_reply, test_network_missing_git, test_git_unavailable_is_retryable](../../tests/test_github_live.py), [test_other_installation_stops, test_policy_accepts_the_shared_permissions](../../tests/test_github_tokens.py) |
| REPO-8 | Create new tokens for each operation and revoke them when it ends, also after an error or an interruption. Hold none in between. Limit each to the configured repository and the access below, and stop the installation if GitHub issues any other. Create a write token before the last check, so that no token request separates the check from the write. GitHub can refuse a new token for a few seconds, so repeat a read that gets HTTP 401 up to three times and a failed base transfer once. Sign an App request again once if GitHub refuses the signature. After that retry the operation later with new tokens, also when they expired while the computer slept: a dead token says nothing about the safeguards. Ask for a revocation up to four times over six seconds. Count the token as gone if GitHub confirms it or still answers HTTP 401 at the end. Otherwise log it and retry the operation later. If the reply to a creation is lost, log it and retry later. When the core ends, let a running operation finish for up to a minute and start no other. Never write a token to a log, an error or a file. | [test_least_access, test_each_request_is_scoped, test_runs_past_an_hour, test_sleep_during_an_operation, test_token_not_known_yet, test_base_transfer_waits_for_git, test_sleep_before_an_app_request, test_early_refusal_is_no_revocation, test_lost_creation, test_lost_revocation, test_failed_revocation, test_interrupted_operation_revokes, test_crash_before_revoking, test_token_with_other_access, test_tokens_stay_private, test_write_token_before_the_last_check, test_change_after_the_write_token, test_end_waits_for_the_operation](../../tests/test_github_tokens.py) |
| REPO-9 | If the App lacks only read access to Checks, Commit statuses or Deployments, and reaches no other repository, name the fix and create no token but the one that lists the repositories. At the start, exit. During a run, log it, keep queued and accepted work and retry under PUB-5. A worker that needs its base at that moment fails. Never leave the persistent stop, because less access is no danger. | [test_missing_read_waits, test_start_with_the_old_permissions](../../tests/test_github_tokens.py), [test_app_with_the_old_permissions, test_records_with_the_old_permissions](../../tests/test_live_core.py) |

## Short tokens

| Operation | Tokens |
| --- | --- |
| Read the settings or transfer the base | Contents read |
| List the task's branch and pulls | Contents read and Pull requests read |
| Push a task branch | The listing tokens, then Contents write |
| Open a draft | The listing tokens, then Pull requests write and Contents read |

Each also holds the mandatory Metadata read. Every operation first creates one
more token with Metadata read alone and no repository limit. A token limited
to one repository cannot show that the App reaches others, so only this one
can prove that it does not. No token reads Checks, Commit statuses or
Deployments yet.

A killed core cannot revoke its tokens, and nobody can revoke a token whose
reply was lost. GitHub ends each after at most one hour. The core stores no
trace of them, so it cannot name them after a restart. Uninstall the App to
end them sooner.

## Live evidence

The App cannot read protection details, access, Actions or secret settings.
The transport combines the owner's [recorded evidence](../engineering/test-repository.md)
for those with fresh reads of everything the App can see. Do not change the
settings during a run. The reviewed base has no workflows, and the
[validator](bundles.md) refuses [changes](changes.md) under `.github`, so no published
branch can add one.

## Calling the policy

Call `RepositoryPolicy.preflight(recorded, before_install)` without a credential.
Complete GATE-1 and GATE-3 through GATE-6 before approving the GATE-2 request.
Each snapshot maps every full branch and tag ref to its commit ID and all
workflow and job reviews at that tip. An empty workflow list means the operator
confirmed there were none. The fixture transport supplies the recorded and
pre-install snapshots and a fresh handoff snapshot. It accounts for the
expected installation separately through the actual scope and installation ID.

An installation stop tells the operator to withhold credentials and immediately
suspend or uninstall the App. Record the affected gates and reason, resolve
the cause and repeat with fresh evidence before retrying. The fixture cannot
change GitHub settings or verify an operator took these actions.


Call `RepositoryPolicy.check` before admitting a task and
`RepositoryPolicy.prepare` before exporting a base with `export_base`.
Pass both the refs from `TaskEngine.published`. Without them, any added ref
is drift.
Pass `prepare` a trusted, owner-only core directory. The caller owns and
removes the returned mirror. The mirror directory is mode `0700`; a real
Docker export needs it shared with the validator, as
[BUNDLE-1](bundles.md) describes.

The offline Git helper stays file-only. The authenticated transport is the
only component that contacts GitHub, and it alone sees the App's tokens.
Task admission, workers and publication never receive one.
