# Disposable test repository

The [roadmap](../product/roadmap.md) gates the first GitHub connection on one
throwaway repository, so a mistake cannot reach a real project. An operator
starts this checklist and evidence form before installing the Outpost GitHub
App on the repository, and hands Outpost a credential only after every row
reads Pass. Installing the App grants the requested access immediately, so
complete GATE-1 and GATE-3 through GATE-6 before starting GATE-2.
Verify the requested grants before installing, then verify the actual
installation before marking GATE-2 Pass. Synthetic content only: no
credentials, no private code, nothing anyone would miss if the repository
were deleted.

## Operator checklist

Verify each safeguard in the repository's GitHub settings and record where
you saw it. A setting that is unknown or cannot be verified is a stop, not
a pass.

| ID | Safeguard | Pass when | Stop when |
| --- | --- | --- | --- |
| GATE-1 | Throwaway repository | The repository was created only for this test. A history check over the full clone shows only synthetic commits, and the collaborator and access lists name only the test owner. Nothing is lost if the repository is deleted. | The history or access checks show real code, other collaborators or a second purpose. |
| GATE-2 | App limited to one repository | Pre-install: the install screen selects the correct account and "Only select repositories" naming exactly `OWNER/REPO`, and the requested grants cover only this repository's Contents, Pull requests and the mandatory read-only Metadata — no unrelated organization access, and no Administration, Workflows or other grants. Apply the final checks below. Install once only if all other rows pass. Post-install, before any handoff: the installation page confirms exactly the requested repositories and permissions, and the credential handed to Outpost is that installation's. [Installation grants access immediately](https://docs.github.com/en/apps/using-github-apps/reviewing-and-modifying-installed-github-apps), so verify at once; on any mismatch or unknown, withhold the credential and suspend or uninstall the installation. | Pre-install: the screen or the requested grants cover another repository or unrelated organization access, request Administration or Workflows write, or the only credential available is broader than the installation, such as a personal access token. Post-install: the actual scope or credential mismatches the request or cannot be verified — withhold the credential, suspend or uninstall the installation, and stop. |
| GATE-3 | Protected default branch | Settings → Branches or the active rulesets name the actual default branch, and a rule protects it: merge through a pull request, no force pushes, no deletion, and no bypass actor, including the Outpost App. | Protection is missing on the actual default branch, or a rule exists that the App or another actor bypasses. |
| GATE-4 | Read-only workflow token | "Workflow permissions" is the read-only default, and every workflow and job `permissions:` key in `.github/workflows/*` resolves to read-only or none. Where the fork policy applies, fork runs receive neither write tokens nor secrets. | A workflow or job requests any write scope, an effective scope cannot be resolved from the reviewed files and settings, or a fork run may receive a write token or secrets. |
| GATE-5 | Secrets limited to the default branch | Under "Secrets and variables → Actions" there are zero repository secrets and zero accessible organization secrets; verified zero secrets passes. Every secret-bearing environment restricts deployments to "Selected branches and tags" naming exactly the default branch and zero tags; environments without secrets may remain unrestricted. | Any repository or accessible organization secret exists; a secret-bearing environment has no deployment restriction, or its selection names another branch or any tag. |
| GATE-6 | No risky triggers | Inspect every event in every `.github/workflows/*.yml` and `*.yaml` file. A conservative sample policy is `on: [push, pull_request]` and nothing else. | Any workflow declares `pull_request_target` or `workflow_run`, which stops unconditionally even when mixed with other events, or any other or unknown event, such as `issue_comment`. These triggers can run with greater privileges on data a contributor controls. |

Resolve effective `GITHUB_TOKEN` permissions with
[how permissions are calculated for a workflow job](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#how-permissions-are-calculated-for-a-workflow-job),
and check the repository options with
[managing GitHub Actions settings for a repository](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/enabling-features-for-your-repository/managing-github-actions-settings-for-a-repository).

## Evidence form

Copy this form into the PR or run record that documents the connection.
Label the evidence “Disposable test repository” to distinguish these IDs
from gateway requirements. For GATE-4 and GATE-6 inspect workflows at every
branch and tag tip. Record each ref and commit ID, then
fill one row per safeguard with the observed value and the settings page
where you saw it. For GATE-1, history and access checks prove the
repository is throwaway; a file list or creation date does not. For
GATE-4, resolve and record the effective permissions. Never record secret
values.

| Field | Value |
| --- | --- |
| Repository | |
| Default branch | |
| Reviewed branches, tags and commit IDs | |
| History and access checks | |

| ID | Observed value | Evidence (where seen) | Result |
| --- | --- | --- | --- |
| GATE-1 | | | |
| GATE-2 | | | |
| GATE-3 | | | |
| GATE-4 | | | |
| GATE-5 | | | |
| GATE-6 | | | |

## Stop before connecting

Immediately before installation and again immediately before credential
handoff, recheck settings and access against the evidence. Account for the
expected GATE-2 installation at handoff. Compare the complete current list
of branches and tags and their commit IDs with the recorded list. Stop on
any addition, deletion, moved tip, unexpected settings or access change,
or incomplete verification. Repeat the checklist with fresh evidence
before retrying.

Connect only when every row reads Pass. Decline the connection when a
setting is unknown, unverifiable or contradicts a row above: record the
failed ID and the reason and leave the repository unconnected. A stop found
before installing leaves the App uninstalled; fix the setting and restart
the checklist or discard the repository. If any row fails or becomes unknown
after installation, suspend or uninstall the App and withhold credentials.
