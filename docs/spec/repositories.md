# Repository eligibility

The [core](../../src/outpost/features/repositories.py) checks the one
configured disposable repository before it admits a task, transfers history
or starts compute. It then resolves the protected default branch tip into a
private bare mirror. The [GitHub App adapter](../../src/outpost/adapters/github.py)
holds the installation credential and calls a separate authenticated
transport. No live transport ships yet; tests use synthetic fixtures. Every
refusal raises `RepositoryDenied` without retaining transport or evidence validation exceptions as context.

| ID | Behavior | Verification |
| --- | --- | --- |
| REPO-1 | Configure exactly one `OWNER/REPO` whose account is the owner. When a request names any other owner or repository, refuse it before contacting GitHub. | [test_allowlist](../../tests/test_repositories.py), [test_invalid_policy](../../tests/test_repositories.py) |
| REPO-2 | Recheck the [disposable repository gate](../engineering/test-repository.md) (GATE-1 to GATE-6) from complete, strictly typed evidence for the current tip on every check. When any field is missing, unknown, stale or unsafe, refuse before transfer. This covers an unlisted repository, missing or bypassable protection, write or unknown workflow scopes, risky or unknown triggers, excess installation scope, a non-installation credential and exposed secrets. Reject default branch names Git would not accept, including the reserved name `HEAD`. | [test_refuse_before_fetch](../../tests/test_repositories.py), [test_missing_evidence](../../tests/test_repositories.py), [test_invalid_branch](../../tests/test_repositories.py) |
| REPO-3 | Accept only a self-contained v2 bundle of at most 16 MiB with exactly the reviewed default branch at the reviewed tip. Apply the [BUNDLE-6](bundles.md) object count and expanded size limits. Index it with strict Git checks into a new bare repository with only that branch and no remote. A missing object, unreachable object, trailing data, other ref or moved tip leaves no mirror. | [test_private_base](../../tests/test_repositories.py), [test_wrong_base](../../tests/test_repositories.py), [test_bad_transfer](../../tests/test_repositories.py), [test_incomplete_history](../../tests/test_repositories.py), [test_unreachable_object](../../tests/test_repositories.py), [test_pack_limits](../../tests/test_repositories.py), [test_transfer_limit](../../tests/test_repositories.py) |
| REPO-4 | Keep the installation credential inside the adapter. It never appears in representations, logs, exceptions, the mirror or the base bundle sent to a worker. | [test_private_base](../../tests/test_repositories.py), [test_private_evidence](../../tests/test_repositories.py), [test_private_failure](../../tests/test_repositories.py) |

## Calling the policy

Call `RepositoryPolicy.check` before admitting a task and
`RepositoryPolicy.prepare` before exporting a base with `export_base`.
Pass `prepare` a trusted, owner-only core directory. The caller owns and
removes the returned mirror. The mirror directory is mode `0700`; a real
Docker export needs it shared with the validator, as
[BUNDLE-1](bundles.md) describes.

The offline Git helper stays file-only. The authenticated transport is the
only component that contacts GitHub, and it uses the same installation
credential for inspection and transfer. Task admission, workers and
publication never receive that credential.
