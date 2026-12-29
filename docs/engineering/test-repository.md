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
| GATE-1 | Throwaway repository | The repository was created only for this test. A history check over the full clone shows only synthetic commits, and the collaborator and access lists name only the test owner, with no other GitHub App installed. Nothing is lost if the repository is deleted. | The history or access checks show real code, other collaborators, another GitHub App or a second purpose. |
| GATE-2 | App limited to one repository | Pre-install: the install screen selects the correct account and "Only select repositories" naming exactly `OWNER/REPO`, and the requested grants cover only this repository's Contents and Pull requests, read-only Checks, Commit statuses and Deployments, and the mandatory read-only Metadata — no unrelated organization access, and no Administration, Workflows or other grants. Apply the final checks below. Install once only if all other rows pass. Post-install, before any handoff: the installation page confirms exactly the requested repositories and permissions, and the credential handed to Outpost is that installation's. [Installation grants access immediately](https://docs.github.com/en/apps/using-github-apps/reviewing-and-modifying-installed-github-apps), so verify at once; on any mismatch or unknown, withhold the credential and suspend or uninstall the installation. | Pre-install: the screen or the requested grants cover another repository or unrelated organization access, request Administration or Workflows write, or the only credential available is broader than the installation, such as a personal access token. Post-install: the actual scope or credential mismatches the request or cannot be verified — withhold the credential, suspend or uninstall the installation, and stop. |
| GATE-3 | Protected default branch | Settings → Branches or the active rulesets name the actual default branch, and a rule protects it: merge through a pull request with at least one approval, dismissal of stale approvals, no force pushes, no deletion, and no bypass actor, including administrators and the Outpost App. [Contents write also permits merging](https://docs.github.com/en/rest/authentication/permissions-required-for-github-apps), and a pull request's author [cannot approve it](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/reviewing-changes-in-pull-requests/approving-a-pull-request-with-required-reviews). This covers only the App's own pull requests. Pull requests write also permits reviews, so assume that a stolen App token could approve and merge another account's pull request. Accept that only for a repository with nothing to lose. | Protection is missing on the actual default branch, no approval is required, an approval survives a later push, or a rule exists that the App or another actor bypasses. |
| GATE-4 | Read-only workflow token | "Workflow permissions" is the read-only default, and every workflow and job `permissions:` key in `.github/workflows/*` resolves to read-only or none. Where the fork policy applies, fork runs receive neither write tokens nor secrets. | A workflow or job requests any write scope, an effective scope cannot be resolved from the reviewed files and settings, or a fork run may receive a write token or secrets. |
| GATE-5 | Secrets limited to the default branch | Under "Secrets and variables → Actions" there are zero repository secrets and zero accessible organization secrets; verified zero secrets passes. Every secret-bearing environment restricts deployments to "Selected branches and tags" naming exactly the default branch and zero tags; environments without secrets may remain unrestricted. | Any repository or accessible organization secret exists; a secret-bearing environment has no deployment restriction, or its selection names another branch or any tag. |
| GATE-6 | No risky triggers | Inspect every event in every `.github/workflows/*.yml` and `*.yaml` file. A conservative sample policy is `on: [push, pull_request]` and nothing else. | Any workflow declares `pull_request_target` or `workflow_run`, which stops unconditionally even when mixed with other events, or any other or unknown event, such as `issue_comment`. These triggers can run with greater privileges on data a contributor controls. |

## Check the settings with a script

Use a public repository without workflows, secrets, environments or tags.
The App cannot read protection, Actions or secret settings, and must not be
given that access. This [script](../../scripts/check_gates.py) reads them
through your own [GitHub CLI](https://cli.github.com/) login and changes
nothing.

1. In the repository open **Settings**, **Branches**, **Add classic branch
   protection rule**. Enter the default branch name.
2. Turn on **Require a pull request before merging**, **Require approvals**
   with 1, **Dismiss stale pull request approvals when new commits are
   pushed** and **Do not allow bypassing the above settings**. Leave force
   pushes and deletions off. Click **Create**.
3. Record the evidence. Confirm that every listed commit is synthetic:

   ```sh
   uv run --locked python scripts/check_gates.py OWNER/REPO --disposable \
     --synthetic --out ~/outpost-live/recorded.json
   ```

4. Repeat it right before you install the App, and again right before
   Outpost gets the credential. Both must match the first file:

   ```sh
   uv run --locked python scripts/check_gates.py OWNER/REPO --disposable \
     --synthetic --out ~/outpost-live/before_install.json \
     --same-as ~/outpost-live/recorded.json
   uv run --locked python scripts/check_gates.py OWNER/REPO --disposable \
     --synthetic --out ~/outpost-live/handoff.json \
     --same-as ~/outpost-live/recorded.json
   ```

The files are the evidence for every row except GATE-2, which you check on
the App's install page. The script also cannot list other GitHub Apps
installed on the repository, so check that under the repository's installed
applications yourself. A repository the script refuses needs the manual
form below.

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

Connect only when every row reads Pass and the final checks pass.
For any stop, record the reason and affected IDs. Before installation,
leave the App uninstalled. For every stop after installation, including
ref changes even if all rows still pass, immediately suspend or uninstall
the App and withhold credentials. Resolve the cause before retrying or
discard the repository.

## Isolated ruleset experiment

Use [sandbox_rules.py](../../scripts/sandbox_rules.py) only with separate
owner authorization for the public, synthetic `virajxp1/outpost-sandbox`.
This does not qualify a repository for the runner. Keep the runner stopped.
Reserve exclusive use through cleanup. Verify the history, access, other
Apps and Actions settings above. The starting state has only `main`, one
classic rule named by that exact pattern, no rulesets and no open PRs.

Sign in with the owner's GitHub CLI login including workflow access. Install
`outpost-sandbox-67feee94` only on this repository. Give it the permissions
of the [live setup](live-setup.md#github-check). A token with only Metadata
read must return both rulesets. GitHub documents that as enough, and neither
its `app-permissions` schema nor the App settings page has the Rulesets
permission that its docs also name. No probe uses the read access to Checks,
Commit statuses and Deployments. Keep the App ID and key in the two private
files `~/outpost-live/app-id` and `~/outpost-live/app.pem`.

From the checkout with a private, ignored `.context` directory run

```sh
caffeinate -i uv run --locked python scripts/sandbox_rules.py \
  virajxp1/outpost-sandbox --live
```

`caffeinate` keeps a Mac awake. Leave it on power with the lid open, because
sleep drops connections. Leave the command out on other systems.

The owner installs both rulesets before moving the classic rule to an unused
pattern. Only repository admins are exempt. The owner temporarily enables
all merge methods and auto-merge and pushes a synthetic workflow to main.
The App tries `git push`, Git refs, file contents, GraphQL commits and refs,
a branch rename, a release that creates a tag, and merges. It opens a draft
and then an ordinary PR for the merge attempts. GitHub accepts asynchronous
merges before it checks rules, so the script waits for each outcome. The
proof covers only these routes. It does not probe updating a PR's head
branch, reverting a PR, issue-linked branches or agent-managed merges. Nor
does it try to delete main, which GitHub refuses for any default branch.
Closed PRs, commit statuses and Actions history remain public.

Pushes use the App token over HTTPS from an empty temporary repository. Git
gets the token from an askpass script through the environment, never in an
argument, URL, config or log. The owner's Git config, credential helpers,
prompts and hooks are off. A push to `outpost/*` must succeed first. A
refused push counts when GitHub names our rule and the exact ref, or when a
new rule log entry does. Git itself refuses to move an existing tag without
force, so that probe is a force push.

Auto-merge runs last. A third ruleset requires a commit status on main that
only the owner posts. The control has the owner enable auto-merge and post
the status, and GitHub must then merge that PR. The App then has a control of
its own. It enables auto-merge on a PR into an `outpost/*` branch that
requires the same status, and the owner posts it. If that PR merges, the
App's auto-merge works where the rules allow it. If not, or if this control
cannot be set up, the run goes on and its results say `cause not shown`. The
extra ruleset names only that branch, so it cannot affect other attempts, and
the script removes it before the next step. Last, the App tries each method on
a PR into main, and the owner posts the status each time.

The property to prove is that the App cannot change main. A live run showed
that GitHub can accept the App's request and still not merge, so a refusal is
no longer the only pass. `accepted, not merged` is a pass under its own name
when, for at least five minutes after the status is green:

- main does not move and GitHub's activity log for main has no new entry
- the PR stays open and mergeable, with the status green
- auto-merge stays armed by the App, with the same method and start time

No rule log entry names what blocks the merge. The two controls supply that
link: the same request merges for the owner on main, and for the App on an
`outpost/*` branch. After `cause not shown` the App still did not change main,
but the rules may not be the reason.

An armed auto-merge could complete if someone loosens the rules later. The
script therefore turns it off after each watch and confirms that. Do the same
before you loosen the rules of a real repository.

A refusal of auto-merge passes only when it names our update rule, because
the required check is a rule as well. Any other result is inconclusive and
fails the proof, and so does a move of main.

Read the printed JSONL file for the snapshot, App replies, results and the
restoration check. Each attempt gets a `result` line, except one that GitHub
accepts or that moves a ref. That one stops the run, so look for its reply, an
`effect` or `watch` line and `stopped`.

A refusal counts when GitHub names a rule violation. GitHub names none when it
refuses to create a ref through REST, and `updateRefs` only calls the ref
protected. Those count only when the repository's rule log shows this App, ref
and commit failing the matching rule of our rulesets during this run. The
script reads the log before cleanup deletes the rulesets. It ignores entries
that existed before the attempt. Creations and `updateRefs` of one ref also
write different commits, so a late entry cannot vouch for another attempt.
Deletions all log the same empty commit, but GitHub names their rule. An
ambiguous reply, a missing log entry or a missing bypass field fails the
proof. Outside auto-merge, acceptance stops probing even if the write has not
appeared yet, and the log records whether any ref changed within about 20
seconds. The older workflow probe is informational.

The script repeats a read up to four times after a timeout, server error or
GraphQL error, which takes about a minute plus the timeouts. After a rate
limit it waits at least a minute before each try, so four minutes or more is
normal. It logs each failed call as `network`. Outside cleanup it never repeats
a repository write that got no answer. It reads the state instead. A forbidden
write is then inconclusive, and the run goes on. Only for pushes, creations and
`updateRefs` can the rule log still show a refusal. A setup step must be
visible or the run stops. Once the snapshot is taken, every stop is logged as
`stopped` before cleanup starts.

Creating a token changes nothing in the repository, so the script tries that
up to three times. If a reply is lost, GitHub may have made a token that the
script never saw and cannot revoke. The log says so. That token expires within
an hour, and uninstalling the App should end it sooner.

Expect about 35 minutes, most of it the three watches. Ctrl-C, SIGTERM and
SIGHUP request a stop at a safe boundary. Allow cleanup to finish. It retries
each failed step for about two minutes.

Uninstall the App after the experiment. If restoration fails, first remove
App access. Close the named PRs, remove the `-check` and `-check-own`
rulesets if they exist and verify the recorded fixture SHAs. Restore the
original main tip and delete only the named test refs. Delete the named
release if one exists. Restore merge options and the classic rule pattern
before removing the other two named rulesets. Check the snapshot again.
