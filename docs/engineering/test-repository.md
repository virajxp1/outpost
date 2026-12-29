# Disposable test repository

The core connects to one throwaway repository first, so a mistake cannot
reach a real project. It holds synthetic content only: no credentials, no
private code, nothing anyone would miss if the repository were deleted. The
core serves only `virajxp1/outpost-sandbox` ([LIVE-9](../spec/live.md#live-core)).

## What you confirm yourself

No program can check these. A row that is unknown is a stop, not a pass.

| ID | Safeguard | Pass when |
| --- | --- | --- |
| GATE-1 | Throwaway repository | The repository was created only for this test. A look through the full history shows only synthetic commits. Only the owner has access, and no other GitHub App is installed on it. Nothing is lost if the repository is deleted. |
| GATE-2 | App limited to one repository | Before you click **Install**, the screen names the correct account, **Only select repositories** and exactly this repository. It requests Contents and Pull requests write, and read-only Metadata, Checks, Commit statuses and Deployments, and nothing else. [Installation grants access immediately](https://docs.github.com/en/apps/using-github-apps/reviewing-and-modifying-installed-github-apps). If anything differs afterwards, uninstall the App at once. |

## What Outpost checks

The [repository check](../spec/repo-check.md) reads every other setting with
your own GitHub login: both rulesets and who they exempt, workflows, secrets,
environments and runners. Its result counts for 24 hours. The core reads what
the App can see again [before each task and each write](../spec/live-rules.md).
The [setup steps](live-setup.md#prepare-the-sandbox) say what to run.

[Contents write also permits merging](https://docs.github.com/en/rest/authentication/permissions-required-for-github-apps),
and a pull request's author
[cannot approve it](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/reviewing-changes-in-pull-requests/approving-a-pull-request-with-required-reviews).
The rulesets therefore keep the App out of every branch but `outpost/*`.

## Isolated ruleset experiment

Use [sandbox_rules.py](../../scripts/sandbox_rules.py) only with separate
owner authorization for the public, synthetic `virajxp1/outpost-sandbox`.
This does not qualify a repository for the runner. Keep the runner stopped.
Reserve exclusive use through cleanup. Verify GATE-1 and GATE-2 above and that
Actions hold no secrets. The starting state has only `main`, one
classic rule named by that exact pattern, no rulesets and no open PRs. The
[live core](live-setup.md#prepare-the-sandbox) needs both rulesets, so delete
them for this run and create them again afterwards.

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
