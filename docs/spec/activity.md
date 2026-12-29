# Worker-reported activity

The private [owner panel](mobile.md) polls `GET /tasks/{number}/activity` on
the owner listener. Replace the feed with each response. Entries appear in
receipt order. A missing entry means no report is available. `expired` means
the retention interval has passed, so any reports are gone. `dropped` means a
report or a conflicting update was not kept. `limited` also covers truncated
entries. Keep polling the existing events route separately for task state.

| ID | Behavior | Verification |
| --- | --- | --- |
| ACT-1 | Only the authenticated owner reads reports. Accept strict, bounded JSON from the active task session only. Remove terminal controls and redact recognized tokens. Leave events unchanged. | [test_activity, test_reject, test_controls, test_marker](../../tests/test_activity.py) |
| ACT-2 | Keep one edit and one test per task. Retries are idempotent. Flag clipped entries or dropped reports. Expire reports with the file retention interval, then set `expired`. Losing reports cannot block submission. | [test_activity, test_full, test_truncated](../../tests/test_activity.py), [test_session](../../tests/test_worker.py) |

Example response after one edit and the clean snapshot test

```json
{
  "source": "worker",
  "limited": false,
  "dropped": false,
  "expired": false,
  "entries": [
    {
      "kind": "edit", "path": "answer.txt", "added": 1, "removed": 1,
      "diff": "--- a/answer.txt\n+++ b/answer.txt\n@@ -1 +1 @@\n-wrong\n+right\n",
      "truncated": false
    },
    {
      "kind": "test", "command": "sh test.sh", "passed": true,
      "output": "PASS", "truncated": false
    }
  ]
}
```

Label the feed **Reported by worker**. Render every value as text, including
paths, output and unified diff. Tabs appear as literal `\t`. Never interpret links, markup or commands.
Redaction covers the current session token and the live core's recognized
token patterns. Reports can still contain sensitive code. Only the GitHub
draft is authoritative for review. Reports never authorize actions, renew
a lease, affect billing or feed notifications.

## Worker contract

POST one entry as UTF-8 JSON to `/tasks/{number}/{session}/activity` on
the worker listener with the session bearer. All shown fields are required.
Unknown or duplicate fields, other commands, wrong types and invalid values
return 400. Invalid sessions return 401. Bodies over 16 KiB return 413.
Each stored entry also fits 16 KiB. Paths take 1–256 characters, diffs
1–4096, stdout 0–2048. Counts are integers from 0 through 65536 before
clipping. The worker's test passes only on successful exit with exact
stdout `PASS`.

The worker for a small repository edits one file and runs one clean verification.
The worker for a [real repository](real-repositories.md) reports its whole change
as one entry. With several files, `path` is a count such as `3 files` and the
diff names each file.
The first entry of each kind wins. Return 200 for accepted reports, retries
and quota drops. Set `limited` for conflicting updates, truncated fields or
storage drops. Never retry to replace an entry. The global cap is 2048
entries (32 MiB of payload), with at most 32 KiB per task. The next sweep
or activity read removes entries after the configured file retention
interval from final state (seven days by default).

Schema 13 adds an activity table and a task flag for dropped reports.
Back up the stopped queue before upgrading. To roll back, stop the core
and restore the pre-upgrade backup to a separate database for the old
binary. Keep the upgraded copy for any later writes.
