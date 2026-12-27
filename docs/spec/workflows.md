# Offline workflow safety

`check_workflows` accepts a complete mapping of repository-relative workflow
paths to bytes at one public repository commit. Any problem blocks. This
function reads no files, runs no steps and makes no requests. Setup and live
publication do not call it yet. Callers must establish snapshot completeness,
check the candidate, the default revision and their merge result, and verify repository settings.
A hostile snapshot within the limits can take about 20 seconds of CPU time, so
callers must run this off the event loop.
There is no approval or environment exception in this function.

| ID | Behavior | Verification |
| --- | --- | --- |
| FLOW-1 | List every job once except for workflows triggered only by schedule, workflow_call or push confined to well-formed tag filters or simple literal branches. A branch filter that contains outpost/ in any case or starts with refs/ is never excluded. Ignore conditions and path filters. Block unknown events, pull_request_target and workflow_run. Check issues, manual, release and repository dispatch like pushes. Linking a draft pull request can [change an issue status](https://docs.github.com/en/issues/tracking-your-work-with-issues/using-issues/issue-status-webhooks-and-workflows), which starts issues workflows. | [test_events, test_excluded, test_reasons, test_defaults, test_true_is_not_on, test_event_list_must_be_text](../../tests/test_workflows.py) |
| FLOW-2 | Report file, job, line and fixed guidance once for each violation on a line, without quoting values. Require permissions of {} or contents read/none on the job or its own file. A called workflow does not inherit them from its caller. Require a single [listed runner](../../src/outpost/features/workflows.py) for execution. Refuse environments, secret passing and secrets references except secrets.GITHUB_TOKEN in capitals, including in workflow fields. Refuse workflow and job fields it does not know, including cache-mode and snapshot. Do not validate fields nested below a job, but scan them for secrets. Literal text mentioning secrets may also block. | [test_reasons, test_policy, test_job_shape, test_step_secrets, test_supported_fields, test_blames_only_the_unsafe_job, test_call_permissions, test_defaults, test_standard_runners, test_workflow_secrets, test_unknown_fields, test_lines, test_same_line, test_repeats_do_not_hide_other_jobs](../../tests/test_workflows.py) |
| FLOW-3 | Follow local calls written as ./ or $/ from reachable jobs. Require workflow_call and refuse missing, external and cyclic calls. | [test_calls, test_call_target, test_call_syntax, test_shared_target_is_listed_once, test_self_reference, test_policy](../../tests/test_workflows.py) |
| FLOW-4 | Refuse unreadable or ambiguous YAML at file level. Require one UTF-8 document without explicit tags, anchors, aliases, merge keys, lone carriage returns or case-insensitive duplicate keys. Limit depth to 40 below root, 256 KiB per file, 500 jobs per file, 100 files, 2 MiB and 1000 findings in total. Refuse job IDs over 100 characters. Refuse paths over 250 characters and any but printable .yml and .yaml names directly in .github/workflows. Never repeat an unprintable or long path. | [test_invalid, test_invalid_line, test_refused_text_line, test_directive_line, test_lone_carriage_return, test_byte_order_mark, test_depth, test_bad_escape, test_limits, test_no_jobs, test_long_directive, test_paths, test_longest_path, test_job_names, test_total_size, test_problem_limit, test_shared_work_is_not_repeated_per_job](../../tests/test_workflows.py) |

This checks safety properties, not general Actions syntax. GitHub references
used for the policy include [events](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows),
[filters, permissions and calls](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax),
[expressions](https://docs.github.com/en/actions/reference/workflows-and-actions/expressions)
and [hosted runners](https://docs.github.com/en/actions/reference/runners/github-hosted-runners).
