# Command-line entry point

The installed `outpost` command lets the owner manage [local tasks](tasks.md)
without an account. Task commands require the optional `core` extra and an
explicit `--db` path. See the [example](../../README.md).

| ID | Behavior | Verification |
| --- | --- | --- |
| CLI-1 | When invoked with `--version`, the command prints `outpost` and the installed distribution version, then exits with status 0. | [test_installed_version](../../tests/test_cli.py) |
| CLI-2 | When given an unknown command, the CLI names the unexpected argument on standard error and exits with status 2. | [test_rejects_unknown_commands](../../tests/test_cli.py) |
| CLI-3 | Read the prompt from stdin on submit. Create new database files with owner-only access. On submit, status or cancel, print the number, state, repository and draft URL if available. Keep prompts out of output. | [test_owner_commands](../../tests/test_cli.py), [test_shipping_status](../../tests/test_cli.py) |
| CLI-4 | Reject invalid task input with status 2 before opening storage. Report missing tasks, storage errors and conflicts on stderr with status 1. A lookup of a missing file creates no database. Status and cancel never initialize an existing file that is not an Outpost database. | [test_task_errors](../../tests/test_cli.py), [test_shipping_status](../../tests/test_cli.py) |
| CLI-5 | With no arguments or with --help, show commands and exit successfully. | [test_help](../../tests/test_cli.py) |
| CLI-6 | `budget --db PATH` shows the shared daily limit or unset and today's UTC usage in USD cents, including unsettled reservations. Adding `--set-cents N` initializes a private database if needed, sets the limit for every process and retains charges. | [test_daily_budget](../../tests/test_cli.py), [test_budget_errors](../../tests/test_cli.py) |
| CLI-7 | Reject limits outside the [spending rules](spending.md) with exit 2 before opening storage. Reading a missing or foreign database exits 1 without initializing it. | [test_budget_errors](../../tests/test_cli.py) |
| CLI-8 | `docker-check` uses the core extra and a private temporary database. Report success only after the [worker probe](docker.md) and cleanup. On Docker failure exit 1 with a diagnostic and no token or traceback. | [test_probe_command](../../tests/test_probe.py), [test_missing_docker](../../tests/test_probe.py) |
| CLI-9 | With `docker-check --code`, report the [scripted repair](docker.md) only after verification and cleanup. Exit 1 on invalid results without printing worker output. | [test_code_option](../../tests/test_probe.py) |
