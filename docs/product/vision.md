# Outpost vision

Outpost is a self-hosted way for one developer to hand off a coding task and
review a draft pull request later. The owner should be able to start work from
a phone with the laptop closed and keep the final merge decision on GitHub.

## When to build it

A hosted coding session may already solve the problem. Self-hosting is worth
the effort when real work stalls because the developer needs at least one of
these capabilities.

- Run the repository's devcontainer, including its Docker services.
- Choose a model through OpenRouter and limit spend per task and per day.
- Join an active session to inspect the agent, open a shell or forward a port.

Use the [ten-task trial](roadmap.md) to decide whether to proceed.

## Smallest valuable task

The owner picks a repository, describes one change and sets a time and spending
limit from the CLI. A worker starts OpenCode in the repository's devcontainer.
The agent edits and tests the code. The core validates the result, pushes one
task branch and returns a draft link to the owner. The first milestone runs
locally with Docker. Cloud isolation and phone controls come later.

## What success looks like

| Signal | Observable result |
| --- | --- |
| Handoff | A successful task returns a draft link where it started. The default branch stays unchanged until the owner merges. |
| Spend | A model call that cannot fit its reservation is refused. The task expires and its ledger records the settlement. |
| Cleanup | Cancelling queued work starts no compute. A lost worker leaves no running session after cleanup. |
| Isolation | The scripted checks for the selected environment reject every disallowed operation they exercise. |
| Mobility | The owner can submit work on a phone and review the draft without opening a laptop. |

## Trade-offs and limits

- Favor unattended work over instant replies. Starting a fresh environment
  takes time. Live access is a way to intervene.
- Treat the worker, agent and repository hooks as one untrusted unit. Keep
  reusable credentials in the core. Limit where requests and code can go.
  Allowed registries and CI still carry data exposure risk.
- Use only model providers that meet the zero-retention requirement even when
  that narrows the model choice. Budget checks may stop work early.
- Keep review on GitHub. Live laptop sync, a built-in preview service and a
  generated schema for hypothetical clients are outside the plan.

## Vocabulary

| Term | Meaning |
| --- | --- |
| Task | One numbered request with a time limit, budget and outcome. |
| Session | A task's temporary execution environment and scoped access token. |
| Core | The trusted service that stores task state, controls compute and publishes drafts. |
| Gateway | The core's entry point for worker requests, including repository transfer and model calls. |
| Bundle | A Git file that carries the repository or proposed commits between core and worker. |
| Continue | Start a new task with its own budget on the original task's branch, using saved context. |
| Canary | A repeatable test that simulates an untrusted worker without calling a model. |

## Open questions

- Which task in the trial was blocked, and which missing capability caused it?
- Which disposable repository, model and spending limits should the owner
  approve for the first live run?
- If a task ends before a branch exists, should a follow-up start at the
  original base or be unavailable?
