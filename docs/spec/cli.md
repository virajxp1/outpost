# Command-line entry point

The installed `outpost` command lets a contributor verify the local package
without configuring an account or running a task.

| ID | Behavior | Verification |
| --- | --- | --- |
| CLI-1 | When invoked with `--version`, the command prints `outpost` and the installed distribution version, then exits with status 0. | [test_installed_version](../../tests/test_cli.py) |
| CLI-2 | When given an unknown command, the CLI names the unexpected argument on standard error and exits with status 2. | [test_rejects_unknown_commands](../../tests/test_cli.py) |
