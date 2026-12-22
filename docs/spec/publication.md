# Publication

The [publisher](../../src/outpost/features/publication.py) implements the
[runner](../../src/outpost/features/runner.py) hooks for a GitHub App
transport. The transport must refuse stale writes and use
fixed draft text. Read safeguards, refs and pulls as one consistent view. No worker text enters the draft request.
Publication requires Contents write access and, for final work, Pull
requests write access. Preserve the original review evidence. Only
the assigned task ref (PUB-2) and refs Outpost published itself (PUB-4) can
differ from the reviewed inventory. Construct the publisher with the
queue's shared [installation](../../src/outpost/features/installation.py).
[Core](sessions.md#core-http-surfaces) wires its own to the queue driver.

| ID | Behavior | Verification |
| --- | --- | --- |
| PUB-1 | On each SHIPPING attempt, reconcile the assigned branch and all its pulls. Confirm the exact tip and one open draft from that repository and ref to its protected default branch before returning its URL for TASK-10. Reuse completed effects after a crash. | [test_restart](../../tests/test_publication.py) |
| PUB-2 | Recheck REPO-2 and require the assigned default tip. Create only the assigned non-default ref or fast-forward it from the assigned base or a descendant to the verified artifact tip. Refuse conflicts, unsafe evidence and mismatched drafts. Keep transient failures pending under PUB-5, fail definitive refusals, log their reason (critical for an installation stop) and quarantine corrupt files under TASK-12. | [test_publication_ancestry](../../tests/test_ancestry.py), [test_refusal](../../tests/test_publication.py), [test_conflicting_pull](../../tests/test_publication.py), [test_retry](../../tests/test_publication.py), [test_head_race](../../tests/test_publication.py), [test_read_only](../../tests/test_publication.py), [test_git_unavailable](../../tests/test_publication.py), [test_inconsistent_read](../../tests/test_publication.py) |
| PUB-3 | On LOST or EXPIRED, deliver only the checkpoint pinned by TASK-17. Apply the same branch checks and retry under PUB-5 until its exact tip is confirmed. Log each refusal. Never open a draft or change the outcome. | [test_checkpoint](../../tests/test_publication.py), [test_checkpoint_refusal](../../tests/test_publication.py) |
| PUB-4 | When the current inventory contains the branch of another task in this repository at the exact tip of that task's accepted result, or of its checkpoint pinned by TASK-17, treat it as published by Outpost and continue. Apply this to admission, base transfer and publication. Still require its workflow review, unchanged if the original review already lists that commit. Refuse the branch at any other commit and every other added, deleted or moved ref under REPO-5. | [test_two_pending](../../tests/test_publication.py), [test_real_drift](../../tests/test_publication.py), [test_published_ledger](../../tests/test_publication.py), [test_admit_after_publication](../../tests/test_core_api.py), [test_base_after_publication](../../tests/test_core_api.py), [test_published_ref_keeps_its_review](../../tests/test_repositories.py) |
| PUB-5 | After a failed delivery attempt that stays pending, retry on the next tick, then wait 2, 4, 8 and so on up to 300 seconds between attempts. Contact GitHub only when an attempt is due. Once cleanup is done, also log only then. Cleanup and other tasks do not wait. A core restart or clock rollback makes the work due at once. | [test_blocked_checkpoint_backs_off](../../tests/test_publication.py), [test_backoff_survives_clock_rollback](../../tests/test_publication.py), [test_long_outage_stays_pending](../../tests/test_publication.py) |
| PUB-6 | When the publication transport raises anything other than OSError or RepositoryDenied, log the error type and task number without the message or traceback. Retry under PUB-5. On the tenth such error for an accepted result since the core started, mark the task FAILED. Keep a checkpoint pending. | [test_unexpected_transport_failure](../../tests/test_publication.py), [test_unexpected_checkpoint_failure](../../tests/test_publication.py) |
| PUB-7 | On GitHub.com, read the repository before and after listing pulls and require both reads to match. Repeat this before each write and refuse any change. Push only a descendant of the current head or base, with a lease on the assigned ref. Open a draft with fixed text only at the confirmed head and require the created draft to report that head. | [test_publish, test_no_write_after_change, test_refuse_unrelated_history, test_push_keeps_other_commits, test_inconsistent_reads, test_only_the_confirmed_tip, test_closed_pull_is_seen, test_draft_reply_must_match_head, test_snapshot_must_match_apply_ref](../../tests/test_github_live.py) |

GitHub offers no transaction across settings, branch updates and
[draft creation](https://docs.github.com/en/rest/pulls/pulls). The lease
guards only the pushed ref. A settings change at the same moment can leave a
branch or draft that the next check refuses. Use the disposable repository
for nothing else, and inspect it after a failure.
