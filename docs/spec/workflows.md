# Offline workflow safety

`check_workflows` accepts a complete mapping of repository-relative workflow
paths to bytes at one public repository commit. Any problem blocks. This
function reads no files, runs no steps and makes no requests. Setup and live
publication do not call it yet. Callers must establish snapshot completeness,
check both candidate and default revisions and verify repository settings.
There is no approval or environment exception in this function.

| ID | Behavior | Verification |
| --- | --- | --- |
| FLOW-1 | List every job once except for workflows triggered only by schedule, issues, workflow_call or push confined to tags or simple literal branches outside outpost/. Ignore conditions and path filters. Block unknown events, pull_request_target and workflow_run. Check manual, release and repository dispatch like pushes. | [test_events, test_excluded, test_defaults](../../tests/test_workflows.py) |
| FLOW-2 | Report file, job, line and fixed guidance for each violation without quoting values. Require explicit job or inherited permissions of {} or contents read/none. Require a single [listed runner](../../src/outpost/features/workflows.py) for execution. Refuse environments, secret passing and secrets references except secrets.GITHUB_TOKEN, including in workflow fields. Literal text mentioning secrets may also block. | [test_reasons, test_policy, test_defaults](../../tests/test_workflows.py) |
| FLOW-3 | Follow local calls from reachable jobs. Require workflow_call and refuse missing, external and cyclic calls. | [test_calls, test_policy](../../tests/test_workflows.py) |
| FLOW-4 | Refuse unreadable or ambiguous YAML at file level. Require one UTF-8 document without explicit tags, anchors, aliases, merge keys or case-insensitive duplicate keys. Limit depth to 40 below root, 256 KiB per file, 500 jobs and 100 shared findings per file, 100 files and 2 MiB total. | [test_invalid, test_bad_escape, test_limits, test_long_directive](../../tests/test_workflows.py) |

This checks safety properties, not general Actions syntax. GitHub references
used for the policy include [events](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows),
[filters, permissions and calls](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax),
[expressions](https://docs.github.com/en/actions/reference/workflows-and-actions/expressions)
and [hosted runners](https://docs.github.com/en/actions/reference/runners/github-hosted-runners).
