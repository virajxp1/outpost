# Behavior specs

A [change spec](../engineering/workflow.md) describes a proposal in an issue
and PR. A **living spec** describes the behavior that ships. Keep one file
per product area in `docs/spec/`. Update it in the same PR as the behavior
and its tests.

## What to include

1. State the purpose of the area and who uses it.
2. Give each observable requirement a stable ID. For event-driven behavior,
   use the trigger and expected response, following the
   [EARS pattern](https://alistairmavin.com/ears/).
3. Include the relevant limits, invalid inputs and failure cases.
4. Link each ID to its tracked test file with a relative Markdown link.
   Give the test name and put the ID in the test name or a comment.
   A moved file will then break the link check. Review the assertion too.

Keep the ID when you refine the same requirement. Delete obsolete requirements
without renumbering the rest or reusing their IDs.

## Example

This fictional example shows how to connect a requirement to a test:

```markdown
| ID | Behavior | Verification |
| --- | --- | --- |
| SEARCH-1 | When a search has no matches, the page displays “No results”. | [test_empty_result](../../tests/test_search.py) |
| SEARCH-2 | When a search times out, the page offers a retry. | [test_timeout_retry](../../tests/test_search.py) |
```
