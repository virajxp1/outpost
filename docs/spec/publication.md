# Publication

The [publisher](../../src/outpost/features/publication.py) implements the
[runner](../../src/outpost/features/runner.py) hooks for an offline GitHub
App transport. The transport must reject stale writes atomically and use
fixed draft text. Read safeguards, refs and pulls as one consistent view. No worker text enters the draft request.
Publication requires Contents write access and, for final work, Pull
requests write access. Preserve the original review evidence. Only the
assigned task ref can differ from the reviewed inventory, subject to
PUB-2. Admission and base transfer still require exact inventory equality.

| ID | Behavior | Verification |
| --- | --- | --- |
| PUB-1 | On each SHIPPING attempt, reconcile the assigned branch and all its pulls. Confirm the exact tip and one open draft from that repository and ref to its protected default branch before returning its URL for TASK-10. Reuse completed effects after a crash. | [test_restart](../../tests/test_publication.py) |
| PUB-2 | Recheck REPO-2 and require the assigned default tip. Create only the assigned non-default ref or fast-forward it from the assigned base or a descendant to the verified artifact tip. Refuse conflicts, unsafe evidence and mismatched drafts. Keep transient failures pending, fail definitive refusals, log their reason (critical for an installation stop) and quarantine corrupt files under TASK-12. | [test_publication_ancestry](../../tests/test_ancestry.py), [test_refusal](../../tests/test_publication.py), [test_conflicting_pull](../../tests/test_publication.py), [test_retry](../../tests/test_publication.py), [test_head_race](../../tests/test_publication.py), [test_read_only](../../tests/test_publication.py), [test_git_unavailable](../../tests/test_publication.py), [test_inconsistent_read](../../tests/test_publication.py) |
| PUB-3 | On LOST or EXPIRED, deliver only the checkpoint pinned by TASK-17. Apply the same branch checks and retry until its exact tip is confirmed. Log each refusal. Never open a draft or change the outcome. | [test_checkpoint](../../tests/test_publication.py), [test_checkpoint_refusal](../../tests/test_publication.py) |
