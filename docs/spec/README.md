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

This example shows how to connect a requirement to a test.

| ID | Behavior | Verification |
| --- | --- | --- |
| CLI-5 | With no arguments or with --help, show commands and exit successfully. | [test_help](../../tests/test_cli.py) |
| CLI-2 | When given an unknown command, the CLI names the unexpected argument on standard error and exits with status 2. | [test_rejects_unknown_commands](../../tests/test_cli.py) |
