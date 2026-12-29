# Repository eligibility

The [core](../../src/outpost/features/repositories.py) checks the one
configured repository before it admits a task, transfers history
or starts compute. It then resolves the commit pinned at the claim, on the
default branch or on a [continued](tasks.md) branch, into a private bare mirror.
[Publication](publication.md) applies the same [live rules](live-rules.md)
with the assigned task ref verified separately.
The [GitHub App adapter](../../src/outpost/adapters/github.py)
holds no credential and calls a separate authenticated
transport. The [GitHub.com transport](../../src/outpost/adapters/github_live.py)
creates [short tokens](#short-tokens) for each operation. The
[live core](live.md#live-core) starts it. Tests use synthetic fixtures. Every
refusal raises `RepositoryDenied` or one of its [outcomes](live-rules.md#outcomes),
with fixed text and no transport exception as context.

| ID | Behavior | Verification |
| --- | --- | --- |
| REPO-1 | Configure exactly one `OWNER/REPO` whose account is the owner. When a request names any other owner or repository, refuse it before contacting GitHub. | [test_allowlist](../../tests/test_repositories.py), [test_invalid_policy](../../tests/test_repositories.py) |
| REPO-2 | Apply the [live rules](live-rules.md) on every check, before any transfer. Never act on a reply about another repository name or ID, a missing or malformed tip, or a default branch that is the task ref: pause instead. | [test_failed_rule_transfers_nothing, test_reply_about_another_repository](../../tests/test_repositories.py) |
| REPO-3 | Accept only a self-contained v2 bundle of at most 16 MiB with exactly one branch, the default branch or the [CONT-3](tasks.md) root branch, at the commit pinned at the claim. Require the default branch to still hold the first task's base (MOVE-5). Apply the [BUNDLE-6](bundles.md) object count and expanded size limits. Index it with strict Git checks into a new bare repository with only that branch and no remote. A missing object, unreachable object, trailing data, other ref or moved tip leaves no mirror. A repository over a limit refuses only the task, because its size says nothing about the safeguards. | [test_pinned_base_after_the_default_moved, test_a_large_repository_refuses_only_the_task](../../tests/test_repositories.py), [test_private_base](../../tests/test_repositories.py), [test_wrong_base](../../tests/test_repositories.py), [test_bad_transfer](../../tests/test_repositories.py), [test_incomplete_history](../../tests/test_repositories.py), [test_unreachable_object](../../tests/test_repositories.py), [test_pack_limits](../../tests/test_repositories.py), [test_transfer_limit](../../tests/test_repositories.py) |
| REPO-4 | Keep the installation credential inside the adapter. It never appears in representations, logs, exceptions, the mirror or the base bundle sent to a worker. | [test_private_base](../../tests/test_repositories.py), [test_private_failure](../../tests/test_repositories.py) |
| REPO-7 | Accept only an installation of the agreed App on this one repository with exactly the agreed permissions: Contents write, Pull requests write and read access to Metadata, Checks, Commit statuses and Deployments. Reread it and its repository list on each operation and again right before each write. Stop on any wider permission, another account or repository, all repositories, a list too long for one reply, a token with other access or a malformed reply about any of these. Less access, a suspended or removed installation, a missing key and a repository that was renamed or taken out of the App reach nothing new, so pause. Pause also on any other refused, malformed or longer reply. Retry after a rate limit, a server error, an incomplete reply or a local Git outage. | [test_publish, test_request, test_bad_reply, test_malformed_inventory, test_malformed_installation_reply, test_malformed_token_reply, test_malformed_pull_reply, test_access_to_other_repositories_stops, test_a_lost_or_renamed_repository_only_pauses, test_network_missing_git, test_git_unavailable_is_retryable](../../tests/test_github_live.py), [test_other_installation_stops, test_policy_accepts_the_shared_permissions](../../tests/test_github_tokens.py) |
| REPO-8 | Create new tokens for each operation and revoke them when it ends, also after an error or an interruption. Hold none in between. Limit each to the configured repository and the access below, and stop the installation if GitHub issues any other. Create a write token before the last check, so that no token request separates the check from the write. GitHub can refuse a new token for a few seconds, so repeat a read that gets HTTP 401 up to three times and a failed base transfer once. Sign an App request again once if GitHub refuses the signature. After that retry the operation later with new tokens, also when they expired while the computer slept: a dead token says nothing about the safeguards. Ask for a revocation up to four times over six seconds. Count the token as gone if GitHub confirms it or still answers HTTP 401 at the end. Otherwise log it and retry the operation later. If the reply to a creation is lost, log it and retry later. When the core ends, let a running operation finish for up to a minute and start no other. Never write a token to a log, an error or a file. | [test_least_access, test_each_request_is_scoped, test_runs_past_an_hour, test_sleep_during_an_operation, test_token_not_known_yet, test_base_transfer_waits_for_git, test_sleep_before_an_app_request, test_early_refusal_is_no_revocation, test_lost_creation, test_lost_revocation, test_failed_revocation, test_interrupted_operation_revokes, test_crash_before_revoking, test_token_with_other_access, test_tokens_stay_private, test_write_token_before_the_last_check, test_change_after_the_write_token, test_end_waits_for_the_operation](../../tests/test_github_tokens.py) |
| REPO-9 | If the App lacks only read access to Checks, Commit statuses or Deployments, and reaches no other repository, name the fix and create no token but the one that lists the repositories. At the start, exit. During a run, pause the repository. Never leave the persistent stop, because less access is no danger. | [test_less_access_pauses, test_missing_read_waits, test_start_with_the_old_permissions](../../tests/test_github_tokens.py), [test_app_with_the_old_permissions](../../tests/test_live_core.py) |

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
Deployments yet. Before each model call one Metadata token for this repository
is enough (RULES-5).

A killed core cannot revoke its tokens, and nobody can revoke a token whose
reply was lost. GitHub ends each after at most one hour. The core stores no
trace of them, so it cannot name them after a restart. Uninstall the App to
end them sooner.

## Calling the policy

Call `RepositoryPolicy.check` before admitting a task and
`RepositoryPolicy.prepare` before exporting a base with `export_base`.
Pass `prepare` the commit pinned at the claim and a trusted, owner-only core
directory. The caller owns and removes the returned mirror. The mirror
directory is mode `0700`; a real Docker export needs it shared with the
validator, as [BUNDLE-1](bundles.md) describes.

After a stop, uninstall or suspend the App at once, because it reaches more
than you agreed to. The core cannot do that for you.

The offline Git helper stays file-only. The authenticated transport is the
only component that contacts GitHub, and it alone sees the App's tokens.
Task admission, workers and publication never receive one.
