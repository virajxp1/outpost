# Disposable test repository

The [roadmap](../product/roadmap.md) gates the first GitHub connection on one
throwaway repository, so a mistake cannot reach a real project. An operator
fills this checklist and evidence form before installing the Outpost GitHub
App on the repository or handing Outpost a token for it. Synthetic content
only: no credentials, no private code, nothing anyone would miss if the
repository were deleted.

## Operator checklist

Verify each safeguard in the repository's GitHub settings and record where
you saw it. A setting that is unknown or cannot be verified is a stop, not
a pass.

| ID | Safeguard | Pass when | Stop when |
| --- | --- | --- | --- |
| GATE-1 | Throwaway repository | The repository was created only for this test, holds synthetic files and can be deleted at any time without loss. | The repository carries real code, history or collaborators. |
| GATE-2 | App limited to one repository | The Outpost App's repository access lists exactly this repository. | The list names another repository or selects all repositories. |
| GATE-3 | Protected default branch | A branch rule protects the default branch: merge through a pull request, no force pushes, no deletion. | No rule protects the default branch. |
| GATE-4 | Read-only workflow token | Default workflow permissions grant read-only access to repository contents. | Read-and-write permissions are selected, or the setting cannot be read. |
| GATE-5 | Secrets limited to the default branch | Every Actions secret is an environment secret in an environment whose deployment branches name only the default branch, and no repository-level secret exists. | A repository-level secret exists, an environment has no branch restriction, or the restriction names another branch. |
| GATE-6 | No risky triggers | Every workflow file triggers on `push` or `pull_request`. | Any workflow declares `pull_request_target` or `workflow_run`, which run with wider permissions on data a contributor controls. |

## Evidence form

Copy this table into the PR or run record that documents the connection.
Fill one row per safeguard with the observed value and the settings page
where you saw it. A Result other than Pass stops the connection.

| ID | Observed value | Evidence (where seen) | Result |
| --- | --- | --- | --- |
| GATE-1 | | | |
| GATE-2 | | | |
| GATE-3 | | | |
| GATE-4 | | | |
| GATE-5 | | | |
| GATE-6 | | | |

## Stop before connecting

Connect only when every row reads Pass. Decline the connection when a
setting is unknown, unverifiable or contradicts a row above: record the
failed ID and the reason, leave the repository unconnected, and either fix
the setting and restart the checklist or discard the repository. Connecting
with any stop outstanding is out of policy.