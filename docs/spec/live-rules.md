# Live repository rules

The core works only while GitHub shows that the repository is safe. It reads
the settings again before each task, each push and each draft, with a
[short token](repositories.md#short-tokens). It compares nothing with a
recorded copy of the branches, so other people can keep working in the
repository. The [rules](../../src/outpost/features/live_policy.py) are those of
the owner's [repository check](repo-check.md), which also covers what the App
cannot see.

## Outcomes

Every refusal has exactly one of four outcomes:

| Outcome | When | Effect |
| --- | --- | --- |
| Refuse the task | The task's branch or draft changed, its history is gone, or its repository is too large | The task ends with a plain reason. Other tasks go on. |
| Pause the repository | A rule failed, or GitHub's answer does not show that it holds | Refuse new, continued and queued tasks with the reason. End a running task at its next base transfer. A model call checks only RULES-1, so it ends the task only if that rule fails, and then unfinished work is not delivered. Hold finished work and pinned checkpoints until a fresh check passes. |
| Stop everything | The App or its token has more access than agreed, or a reply about that access is malformed | Leave a persistent stop. Nothing uses the App until the owner acts. |
| Retry | GitHub or Git gave no answer | Keep the work and ask again later (PUB-5). |

An unknown state never counts as safe. A pause leaves no lasting mark: the
next check that passes ends it. If a start finds the App with more access, the
core exits instead of leaving a stop, and looks again at the next start.

## Rules

| ID | Behavior | Verification |
| --- | --- | --- |
| RULES-1 | A0: require the same name and numeric ID, public, not archived, disabled or a fork, and owned by the owner's personal account. Any other state pauses. Apply this and RULES-2 and RULES-3 before each task, base transfer, push and draft. | [test_each_rule_alone_pauses, test_released_after_a_fresh_check](../../tests/test_live_policy.py) |
| RULES-2 | A1: require both rulesets in the form of RCHECK-4, with the App's own bypass state `never`, and no rule over the task's branch. Require the App's view of both to be the one that the owner's check saw. Otherwise pause. | [test_each_rule_alone_pauses](../../tests/test_live_policy.py) |
| RULES-3 | A2: before each task apply the [workflow policy](workflows.md) to the default branch's tip. Before each push and draft also apply it to the tested commit and to the merge of both, because two safe versions can merge into an unsafe one. Read the files of the exact commits from Git. A fault pauses, also one in the tested commit alone, because the owner can still accept that workflow. | [test_each_rule_alone_pauses, test_unsafe_candidate, test_unsafe_merge_result](../../tests/test_live_policy.py) |
| RULES-4 | Repeat RULES-1, RULES-2 and the owner's check directly before each write, after the write token exists. List the task's pull requests again there too. A setting that changed since the first check stops the write. | [test_change_between_check_and_write](../../tests/test_live_policy.py), [test_change_after_the_write_token](../../tests/test_github_tokens.py) |
| RULES-5 | For a model call apply RULES-1 alone, with three requests: create a token, read the repository, revoke the token. | [test_public_uses_three_requests, test_public_applies_rule_a0](../../tests/test_live_policy.py) |
| RULES-6 | When GitHub or Git does not answer any one of the requests, write nothing further, keep the work and retry. This never counts as a pause or a stop. | [test_outage_at_every_request, test_wider_access_still_stops_everything](../../tests/test_live_policy.py) |
| RULES-7 | The workflow check of hostile files can take over a minute. When the core stops, leave an unfinished check behind within a second, write nothing and keep the work, as after RULES-6. So a slow check never delays a stop. | [test_stop_does_not_wait_for_a_slow_workflow_check, test_stop_keeps_a_finished_workflow_check, test_error_in_the_workflow_check_is_not_lost](../../tests/test_live_policy.py), [test_stops_during_a_slow_workflow_check](../../tests/test_live_core.py) |

## When the default branch moves

| ID | What happened | Outcome |
| --- | --- | --- |
| MOVE-1 | New commits on top | Go on. The draft shows GitHub's normal merge state. [test_new_commits_on_top](../../tests/test_live_policy.py) |
| MOVE-2 | New commits that change workflows | Go on if RULES-3 passes. Otherwise pause and hold. [test_unsafe_workflow_on_the_default_branch, test_new_commits_on_top](../../tests/test_live_policy.py) |
| MOVE-3 | It moved between the claim and the transfer | Transfer the commit pinned at the claim. [test_moved_between_claim_and_transfer](../../tests/test_live_policy.py) |
| MOVE-4 | It moved before the owner continued a draft | Go on from the draft's branch. [test_continue_after_the_default_moved](../../tests/test_live_policy.py) |
| MOVE-5 | Its history was rewritten and no longer holds the first task's base | Refuse the task, because a push could bring removed commits back. New tasks work at once. [test_rewritten_history_refuses_the_task, test_base_that_github_no_longer_has, test_rewritten_history_refuses_a_continuation](../../tests/test_live_policy.py) |
| MOVE-6 | Another branch became the default, or it was renamed | Pause until the owner runs the check again. [test_switched_default_waits_for_the_owner](../../tests/test_live_policy.py) |
| MOVE-7 | Someone pushed to the task's branch, merged the branch before its draft existed, merged or closed the draft, or turned on auto-merge for it | Refuse the push, draft or continuation of that task only. Do not compare other branches and tags. [test_auto_merge_refuses_the_draft, test_branch_merged_before_its_draft, test_other_branches_are_not_compared](../../tests/test_live_policy.py), [test_changed_branch_backs_off](../../tests/test_continuation.py), [test_merged_draft_refuses_its_continuation](../../tests/test_continuation_refusals.py) |

An armed auto-merge does not merge while the rules hold, but it could complete
after someone loosens them. So a draft that has it on is refused.

## The owner's check

The App cannot see self-hosted runners, webhooks, secrets, environments,
collaborators, invitations, deploy keys or who else the rulesets exempt. The owner's login can. The check
refuses runners, unsafe secrets and environments and wrong exemptions. It only
lists people with access, open invitations, deploy keys with write access and
webhooks, so the owner judges those each time.
`outpost repo check` [saves](../../src/outpost/features/owner_check.py) its
result as `repo-check.json` in the core's private folder.

| ID | Behavior | Verification |
| --- | --- | --- |
| OCHECK-1 | A pass counts for 24 hours from the moment the check began, for every setting that the App cannot see. Read the file again before each task, push and draft. After that, pause. | [test_counts_for_24_hours, test_age_runs_from_the_start_of_the_check](../../tests/test_owner_check.py) |
| OCHECK-2 | A pass counts only for the same repository ID, App, installation, `repo_check` settings and default branch, and while the App sees the same two rulesets. | [test_other_settings_do_not_count](../../tests/test_owner_check.py), [test_switched_default_waits_for_the_owner, test_each_rule_alone_pauses](../../tests/test_live_policy.py) |
| OCHECK-3 | A missing or damaged file counts as no check, so it pauses. | [test_missing, test_damaged](../../tests/test_owner_check.py) |
| OCHECK-4 | Trust the file only if it and its folder belong to the owner's account and nobody else has access. The agent's container has no folder of this computer. | [test_others_may_not_reach_it](../../tests/test_owner_check.py), [test_opencode_mount](../../tests/test_devcontainer.py) |
| OCHECK-5 | Replace the file atomically. A check that finds a fault saves `refused` at once, before it reads on. A check that ends without a result, for example after a crash, a kill or Ctrl-C, voids any earlier pass too. While a check runs without a fault, the earlier pass still counts. Only one check runs at a time. | [test_refused_result_replaces_a_pass, test_pass_without_its_facts_does_not_count, test_crash_during_a_check, test_killed_check, test_dead_check_then_a_running_one, test_one_check_at_a_time](../../tests/test_owner_check.py) |
| OCHECK-6 | Refuse a date in the future. The age of one result never falls: take the larger of the wall clock and the steady clock, and save it as `repo-check.age` at least once a minute, so a restart does not forget it. An unreadable age pauses until the next check. | [test_future_date, test_clock_set_back_while_the_core_runs, test_wall_clock_counts_sleep, test_clock_set_back_between_runs, test_unreadable_age](../../tests/test_owner_check.py) |

**Who can write the file.** Any process that runs under the owner's account can,
so it is no protection against malware there. That includes the core, the
command and the local worker process. The worker process never gets the
folder's path from the core. The agent runs in a container without a mount of
the folder and without a network. A worker in the cloud runs on another
machine.

**Limits.** A setting that the App cannot see can be wrong for up to 24 hours
before the core notices. The App does see the time of a ruleset's last update,
and the core compares it. Whether GitHub changes that time when only the list
of exempt actors is edited is not proven. Between the last check and the write
some milliseconds remain, because GitHub offers no transaction across both.
