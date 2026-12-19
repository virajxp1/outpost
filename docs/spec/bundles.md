# Offline repository handoff

The [core](../../src/outpost/features/bundles.py) uses installed Git and
temporary bare repositories to exchange history with disposable test workers.
It never checks out received files or publishes a branch. Invalid input and
Git failures raise `BundleError`. Local filesystem errors can raise `OSError`.

| ID | Behavior | Verification |
| --- | --- | --- |
| BUNDLE-1 | Given a trusted local repository and a full lowercase SHA-1 commit ID, export a self-contained v2 bundle with only `refs/heads/base` at that commit. Leave the source untouched. Reject missing or invalid commits. | [test_round_trip](../../tests/test_bundles.py), [test_bad_export](../../tests/test_bundles.py) |
| BUNDLE-2 | Accept only a complete v2 bundle with one `refs/heads/result` commit strictly descended from the assigned base. Require strict Git pack validation. Reject extra data, new roots, invalid limits and too many new commits. | [test_refusals](../../tests/test_bundles.py), [test_limits](../../tests/test_bundles.py) |
| BUNDLE-3 | Compare every new commit with each parent. Reject changes to root `.github` or any `.gitmodules` path component, ignoring ASCII case. Include directories, deletions, renames, reversions and merged history. | [test_empty_protected_tree](../../tests/test_bundles.py), [test_removed_path](../../tests/test_bundles.py), [test_reverted_change](../../tests/test_bundles.py), [test_merge](../../tests/test_bundles.py) |
| BUNDLE-4 | Rebuild accepted history from the result tip under the core-assigned `refs/heads/outpost/<number>`. Drop unreachable objects. | [test_round_trip](../../tests/test_bundles.py), [test_discard_extra_objects](../../tests/test_bundles.py) |

The caller supplies the task number, maximum bundle bytes (input and output)
and maximum proposed commits. Each is an integer from 1 through 2,147,483,646.
Each Git call has a 30-second timeout. Compressed size does not bound expanded
objects, memory, disk or total time. Isolate resource use before accepting
live worker input. Task authorization and Docker transport remain separate.
