# Repository check

`outpost repo check OWNER/REPO --settings DIRECTORY` tells the owner whether
one public repository is safe for Outpost, before any task runs. It reads
GitHub and the core's settings and prints `READY` or `REFUSED`. It changes
nothing on GitHub. For the repository in the settings it also saves the
result, which `outpost serve` [requires](live-rules.md#the-owners-check). The
core still serves only the [disposable repository](live.md#live-core) (LIVE-9).

| ID | Behavior | Verification |
| --- | --- | --- |
| RCHECK-1 | Print one verdict with the default branch and the commit checked. Exit 0 only when ready, otherwise 1. Name every failed rule with its fix. Warn in a fix that would stop `outpost serve`. Unchanged settings give the same output, except that a saved pass also prints until when the core accepts it. | [test_ready_twice, test_each_fault_refuses, test_names_every_failed_rule, test_fixes_protect_the_live_core](../../tests/test_repo_check.py) |
| RCHECK-2 | Send only GET requests as the owner. As the App, also create one token and revoke it. Write no file but the saved result. Never print a key, a token, a webhook address or GitHub's error text. | [test_ready_twice, test_lists_what_the_owner_must_judge, test_system_error_is_not_quoted](../../tests/test_repo_check.py) |
| RCHECK-3 | A0: require a public repository that is not archived, disabled or a fork, belongs to the personal account signed in to the GitHub CLI and is listed in the settings by name and numeric ID. Refuse Outpost itself and an unlisted name without contacting GitHub. | [test_each_fault_refuses, test_settings_must_name_the_repository, test_outpost_is_refused_without_contact](../../tests/test_repo_check.py) |
| RCHECK-4 | A1: require the active rulesets `outpost-branches` and `outpost-tags` with exactly the printed conditions and at least the printed rules. No rule may cover `outpost/1`. If one is missing or wrong, print the command that creates or replaces it. Refuse a default branch under `outpost/`. | [test_each_fault_refuses, test_fix_holds_the_exact_ruleset, test_update_rule_without_parameters, test_default_branch_under_outpost](../../tests/test_repo_check.py) |
| RCHECK-5 | A1: read the rulesets and the App's own bypass state only with an App token limited to Metadata read on this repository. Refuse any state but `never`, a missing one included. Read the list of exempt actors only with the owner's login. It must hold the admin role and otherwise only other apps, each as `exempt`. Require the installation to be active, on selected repositories including this one and to hold exactly the agreed permissions. | [test_each_fault_refuses, test_views_stay_separate, test_app_view_has_the_live_shape, test_exempt_bot_is_allowed, test_wider_token_is_revoked_unused, test_unrevoked_token_refuses, test_app_not_installed_on_the_repository, test_bypass_fix_links_to_the_ruleset, test_fixes_protect_the_live_core, test_duplicate_ruleset_hides_no_other_fault](../../tests/test_repo_check.py) |
| RCHECK-6 | A2: apply the [workflow policy](workflows.md) to every workflow file at the default branch's tip. Verify each file against its Git ID. Refuse a truncated listing, a link, a subfolder or a file that did not arrive whole. Accept an absent folder only when a complete listing shows it. Read each Git object once. | [test_partial_workflows_refuse, test_no_workflows_is_safe, test_too_many_files_refuse, test_same_folder_twice_refuses, test_repository_with_sha256_ids, test_shared_files_are_read_once, test_each_fault_refuses](../../tests/test_repo_check.py) |
| RCHECK-7 | A2: refuse repository-level secrets, and environments that hold secrets but admit anything except the default branch. Refuse a FLOW-5 warning until the settings list the file's path and SHA-256. A path can list several versions. A changed file asks again. Offer to accept a file only once its other problems need no edit. If limiting the environment that a job names would settle its fault, say that first. If the environments cannot be read, leave out each fault that depends on them, because the failed read already refuses. Say when a stolen token could also start the job. Nothing else can be accepted, except at a tag (RCHECK-13). | [test_each_fault_refuses, test_manual_pages_warning, test_acceptance_covers_only_the_warning, test_acceptance_waits_for_the_other_problems, test_manual_secret_in_limited_environment, test_acceptance_says_who_can_start_it, test_warning_says_what_is_unsafe, test_unread_environment_accuses_no_workflow, test_open_environment_is_the_first_fix, test_release_job_is_not_told_to_limit_its_environment, test_one_file_is_offered_once, test_tag_environment_advice_keeps_releases, test_environment_names_ignore_case, test_only_actions_secrets_fit_an_environment](../../tests/test_repo_check.py) |
| RCHECK-8 | A4: refuse any self-hosted runner. Refuse each app seen in the last 100 deployments, or in checks and statuses on the last ten commits and pull requests, until the settings confirm it. Name a person who set a status or deployment as `@login`. GitHub Actions needs no confirmation, nor do deployments and checks by the Outpost App. An unreadable commit or a nameless entry refuses without hiding the other apps. List people with access, open invitations, deploy keys with write access, apps that a ruleset exempts, webhooks and workflows that differ on other branches for the owner to judge. | [test_each_fault_refuses, test_confirmed_apps, test_every_app_fault_shows_at_once, test_own_checks_need_no_confirmation, test_apps_on_pull_requests, test_lists_what_the_owner_must_judge, test_lists_write_keys_and_open_invitations](../../tests/test_repo_check.py) |
| RCHECK-9 | Refuse when an answer is missing, malformed, of another length than it states or 500 entries or longer, or over 100 in the App's view. If reading again cannot help, say what to change on GitHub. | [test_unreadable_owner_answer_refuses, test_unreadable_app_answer_refuses, test_short_list_refuses, test_reads_past_the_first_page, test_too_many_rulesets_for_the_app, test_longer_list_than_stated_refuses, test_default_branch_must_be_listed, test_empty_repository_gets_a_fix_that_works, test_owner_login_unavailable, test_unreadable_answers_get_a_fix_that_works](../../tests/test_repo_check.py) |
| RCHECK-10 | Report unusable settings by field or file name without their values and exit 1. Exit 2 for a malformed repository name. | [test_unusable_settings](../../tests/test_repo_check.py) |
| RCHECK-11 | `check_change` applies RCHECK-6 and RCHECK-7 to the default tip, the candidate and their merge result, because two safe versions can merge into an unsafe one. A missing revision refuses. It can take over a minute for hostile files, so never call it on an event loop. The [live rules](live-rules.md) call it (RULES-3). | [test_change_checks_all_three_revisions, test_safe_sides_can_merge_into_an_unsafe_result, test_change_asks_again_for_a_changed_file, test_change_can_accept_both_versions](../../tests/test_repo_check.py) |
| RCHECK-12 | A2: apply RCHECK-6 and RCHECK-7 to every other branch, because a stolen token could point an `outpost/` branch at its commit. Refuse an unsafe or unreadable workflow folder, name every such branch and the file, and advise deleting the branch or correcting the file. After a failed read that could work later, advise only reading again. | [test_unsafe_workflow_on_another_branch, test_default_and_branch_are_both_named, test_accepted_file_counts_on_every_branch, test_broken_branch_is_named, test_failed_read_never_advises_deletion, test_broken_default_does_not_hide_a_branch](../../tests/test_repo_check.py) |
| RCHECK-13 | A2: apply RCHECK-6 and RCHECK-7 at every tag to the jobs that a release can start, in any capitals, because a stolen token could publish a release at an existing tag. Skip entries without a .yml or .yaml name, because GitHub does not read them as workflows. Nobody can correct a file at a tag, so name the tag and advise either deleting it or accepting the exact file, whatever its problem. For a link, a folder or anything past a FLOW-4 total, only deletion helps. Other events at a tag are [not covered](#limits). | [test_release_workflow_only_at_a_tag, test_only_releases_count_at_a_tag, test_any_file_at_a_tag_can_be_accepted, test_too_much_at_a_tag_cannot_be_accepted, test_same_unsafe_file_is_named_everywhere, test_broken_tag_is_named, test_folder_at_a_tag, test_failed_read_never_advises_deletion](../../tests/test_repo_check.py) |
| RCHECK-14 | Save the result only for the repository in the settings, never for another one. Without a `repo_check` setting for it, delete an earlier result. | [test_only_the_cores_repository_is_saved, test_unconfirmed_repository_drops_the_saved_pass](../../tests/test_repo_check.py) |

## Two views

The owner's login can read settings that the App must never reach. Only the
App can report what the App may bypass: for the same ruleset GitHub tells an
exempt owner `exempt`. The [adapter](../../src/outpost/adapters/github_reads.py)
gives each view its own type, so a function cannot take the wrong one. The
App's bypass state passes through `bypass_fault` alone. In a live sandbox run
an App with Metadata read received both rulesets in full with its own bypass
state, but without `bypass_actors`. GitHub leaves that list out for a caller
who may not edit the ruleset, so a missing list is unknown, never empty.

## Settings

The check and `outpost serve` accept the same App permissions, so for one
repository they can share an App and a settings folder. To check another
repository, use a separate App and folder. `outpost serve` stops if its App
reaches a second repository.

The check reads `repo_check` in [live.json](../engineering/live-setup.md):

```json
{
  "repo_check": {
    "repository_id": 123,
    "accepted_workflows": {".github/workflows/pages.yml": ["SHA-256 of the file"]},
    "confirmed_apps": {"render": "builds-off", "buildkite": "no-secrets"}
  }
}
```

A refusal prints the value to add. Confirm an app only after you have turned
off its builds for `outpost/*` branches (`builds-off`) or made sure that they
hold no real secret (`no-secrets`). The core stops if the file is invalid.

## Limits

GitHub does not list a repository's installed apps to its owner through this
API, so an app without recent activity stays unseen. A classic branch
protection rule that covers `outpost/*` is not detected. It can only block a
push.

The check reads branch tips, and tags for releases only. A stolen token could
try to point a new `outpost/` branch at a tagged or older commit, whose push
workflows it does not check. Whether GitHub refuses that to an App without the
Workflows permission is not proven.

A [live sandbox run](../engineering/test-repository.md#isolated-ruleset-experiment)
saw GitHub refuse the App's direct merges, updates, deletions, tag moves and
new branches and tags under these rules. GitHub accepts the App's request for
auto-merge into the default branch, but did not merge in six minutes with any
of the three methods. No log names what blocks it. That it is these rules is
inferred from two controls, which used the merge method only: the exempt
owner's auto-merge into the default branch merged, and so did the App's into
an `outpost/` branch. A waiting auto-merge could complete if someone loosens
the rules later, so turn it off first.

Settings can change after the check, so the core reads again what it can see
and limits the [age](live-rules.md#the-owners-check) of the rest. Output hides text that looks like a
token, so a branch named like one shows as `<redacted>`. The
[stand-ins](../../tests/support_repo.py) are compared with a reduced copy of
[GitHub's published schemas](../../tests/fixtures/github/schemas.json), not
with live replies.
