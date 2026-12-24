# Task files

Use the owner listener at `/tasks/{number}/files` and the worker listener at
`/tasks/{number}/{session}/files`. Each side can send files to the other.
The core stores bytes in the private queue database. Backups include these
files. Expiry frees SQLite space for reuse and does not erase backups.

| ID | Behavior | Verification |
| --- | --- | --- |
| FILE-1 | PUT /{name} creates an immutable file (201). GET lists incoming names and byte counts in insertion order for replay after restart. GET /{name} returns the original bytes. Keep files out of event logs. | [test_exchange](../../tests/test_files.py) |
| FILE-2 | Serve downloads as octet-stream attachments with a fixed .bin name. GET /{name}/text serves plain UTF-8 text. Both prohibit sniffing, caching, scripts and framing with nosniff, no-store and a sandboxed default-deny CSP. | [test_exchange](../../tests/test_files.py) |
| FILE-3 | Authenticate the owner or verify the active worker token, task and session on each operation and again at upload commit. Reject revoked workers. Close private forwards before returning a session denial that ends the task. Accept only 1–96 ASCII letters, digits, dots, underscores and hyphens starting with a letter or digit. Never resolve names as paths. | [test_scope](../../tests/test_files.py), [test_file_denial_closes_forward](../../tests/test_private_access.py) |
| FILE-4 | Require one Content-Length, at most 1 MiB, and a complete body within the core receive deadline. Reject partial uploads, excess bytes and duplicate names per direction without replacing a file. | [test_atomic](../../tests/test_files.py) |
| FILE-5 | Reject writes after a terminal transition. Delete both directions on the first sweep or file access at least seven days after that transition by default. Cap all tasks together at 64 MiB of payload and 4096 files. The owner can set nonnegative integer files.retention_days and files.total_bytes in live.json and restart. Zero days expires files immediately at cleanup. | [test_default_week, test_retention](../../tests/test_files.py), [test_file_limits](../../tests/test_live_core.py) |
