# Task files

Use the owner listener at `/tasks/{number}/files` and the worker listener at
`/tasks/{number}/{session}/files`. Each side can send files to the other.
The core stores bytes in the private queue database. Backups include these
files. Expiry frees SQLite space for reuse and does not erase backups.
Use [send, files and fetch](cli.md) with the owner listener. The worker
uses separate no-exec memory mounts outside the checkout. Only the launcher's
fixed staging and directory lock commands run as container UID 0. The agent
and repository commands keep their unprivileged UID. The three-turn agent
can use these paths through code exercised by its test. It has no general
file reader or arbitrary shell. Outpost does not add attachments to model
requests or Git snapshots. Reject a shell result other than PASS before
forwarding live chat. Verify the proposed bytes against the first model edit
applied to the untouched source, even when the test rewrites the checkout.
Repository code and OpenCode run in the same container. The mounts
protect input integrity and keep files outside the checkout. They do not
provide confidentiality from repository code or prevent data it can read
from reaching the model through the agent. Send only data approved for
the repository and its configured model.

| ID | Behavior | Verification |
| --- | --- | --- |
| FILE-1 | PUT /{name} creates an immutable file (201). GET lists incoming names and byte counts in insertion order for replay after restart. GET /{name} returns the original bytes, or 404 when that task has no such incoming file. Keep files out of event logs. | [test_exchange](../../tests/test_files.py) |
| FILE-2 | Serve downloads as octet-stream attachments with a fixed .bin name. GET /{name}/text serves plain UTF-8 text. These and the list prohibit sniffing, caching, scripts and framing with nosniff, no-store and a sandboxed default-deny CSP. | [test_exchange](../../tests/test_files.py) |
| FILE-3 | Authenticate the owner or verify the active worker token, task and session on each operation and again at upload commit. Reject revoked workers. Close private forwards before returning a session denial that ends the task. Accept only 1–96 ASCII letters, digits, dots, underscores and hyphens starting with a letter or digit. Never resolve names as paths. | [test_scope, test_interrupted](../../tests/test_files.py), [test_file_denial_closes_forward](../../tests/test_private_access.py) |
| FILE-4 | Require one Content-Length, at most 1 MiB (else 413), and a complete body within the core receive deadline. Reject partial uploads and excess bytes with 400 or 413, a stalled upload with 408 and duplicate names per direction with 409. Store nothing and never replace a file. | [test_atomic, test_interrupted](../../tests/test_files.py) |
| FILE-5 | Accept uploads only while queued, starting or running. Reject owner uploads during shipping or after termination with 409. Delete both directions on the first sweep or file access at least seven days after that transition by default. Cap all tasks together at 64 MiB of payload and 4096 files. Refuse an upload over a cap with 507 instead of deleting other files early. The owner can set nonnegative integer files.retention_days and files.total_bytes in live.json and restart. Lowering the byte cap deletes nothing. Zero days expires files at the first cleanup after the task ends. | [test_shipping_rejects_upload, test_default_week, test_retention](../../tests/test_files.py), [test_file_limits](../../tests/test_live_core.py) |
| FILE-6 | Limit each direction of one task separately to 16 MiB and 256 files. Both directions share the global caps, so exhausting either global cap can block uploads in both directions. Refuse more with 507. | [test_task_share](../../tests/test_files.py) |
| FILE-7 | After the failing baseline test, refresh the read-only /inbox before starting OpenCode. Refresh again after each model response before forwarding it to OpenCode. On successful transfer an upload committed before a list request is visible by the end of that refresh if transferred within its budget. There is no refresh after the last reply. Stage complete bytes atomically once per name. Share a 30-second transfer budget across the list, downloads and staging. A later refresh skips successfully staged names and can retry the rest. | [test_session, test_overlapping_stage and test_inbox_deadline](../../tests/test_worker.py), [test_file_instructions](../../tests/test_worker_opencode.py), [test_repository_task, test_test_side_overwrite, test_shell_output_private](../../tests/test_live_worker.py), [worker check](../../scripts/check_worker.py) |
| FILE-8 | Close an output and rename it to /outbox/NAME.ready. After checkpoint and before result, lock the directory and collect at most 256 entries once. Upload only single-link regular files under NAME. Verify length and SHA-256 before and after reading against the collected bytes. Report rejected entries or transfer errors as a fixed worker log notice and continue to result. Stop collection on a timeout. Share a 30-second budget across Docker operations and PUTs, limiting socket timeouts to the remaining budget. Never retry uncertain PUTs. Session denial still stops work. | [test_completed_output, test_output_changed, test_files_independent, test_output_deadline and test_session](../../tests/test_worker.py), [test_worker_transport](../../tests/test_files.py), [worker check](../../scripts/check_worker.py) |
| FILE-9 | A [continued task](tasks.md) starts with no files. Its worker cannot list, read or write files of the earlier task, and names used there are free again. The owner still reads each task's files under its own number until they expire. Send an input again if the new task needs it. | [test_files_stay_with_their_task](../../tests/test_continuation.py) |
