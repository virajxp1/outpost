# Roadmap

The [goal](vision.md) is to hand off a coding task from a phone and receive a
GitHub draft for review. Build the same flow locally first so each step can
be tested before adding cloud infrastructure.

## 1. Return a draft from the command line

**Run the first live trial.** The local flow is built and tested against
stand-ins. The owner prepares a [disposable repository](../engineering/test-repository.md)
so a mistake cannot affect a real project, then follows the
[live setup](../engineering/live-setup.md). Correct any difference between
the real services and their stand-ins.

**Pass when** the command returns a GitHub draft link, cancelling queued work
starts no session, a budget refusal expires the task and worker loss produces
`LOST`.
Run the [local canary](../spec/docker.md#local-end-to-end-canary) and the
[rehearsal](../spec/live.md#live-core) before the trial.

## 2. Isolate each cloud session

Run one temporary Compute Engine VM per task in a dedicated project. Limit
network access through the core, enforce a provider deletion deadline and
reconcile orphaned machines. Give the owner private access through Tailscale
and a jump host.

**Pass when** the cloud canary also rejects unauthorized network access,
a core crash during creation leaves no orphan after recovery, and a two-minute
core restart alone causes no task to become `LOST`.

## 3. Work from a phone

The [control panel](../spec/mobile.md) covers tasks, limits, files and
continuation, checked in a phone-sized browser with synthetic data. Prove it on
a real phone against the cloud core. Start a task, close the laptop, receive
the draft, continue on its branch and cancel separate work.

**Pass when** the owner can get a draft with the laptop closed, untrusted
outbox text cannot execute in the browser and another Discord user cannot
start work.

## 4. Make installation repeatable

Automate repository checks and provisioning, cache devcontainer builds and
publish setup instructions for an MIT release.

**Pass when** a fresh project completes the full task flow and canary suite,
and setup refuses a repository that exposes secrets to arbitrary branches.

## 5. Support a second agent

Add Claude Code with an Anthropic API key. Introduce the shared agent interface
and extend gateway validation for the second request format.

**Pass when** the same isolation tests pass for both agents, including the
cases that must be refused.

## Optional comparison

To learn where self-hosting helps most, try ten real coding tasks on Claude
Code on the web. Note where the repository environment, model controls or
live access change the outcome. This comparison can run alongside development.
