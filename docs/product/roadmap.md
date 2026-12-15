# Roadmap

## Decide whether to build

Try ten real coding tasks on Claude Code on the web. Record any concrete
blocker in the tracking issue. Proceed only if a task needs the repository's
devcontainer, model and budget control, or a way into the live session.
If all ten work without those gaps, stop here.

## 1. Return a draft from the CLI

Before implementation, prepare a disposable repository with a GitHub App,
a protected default branch and a read-only workflow token. Restrict Actions
secrets to the default branch. Exclude repositories using
`pull_request_target` or `workflow_run`.

Run one task locally with Docker, OpenCode and the repository's devcontainer.
The core owns the lifecycle, worker gateway, spending ledger and Git relay.

**Pass when** the CLI returns a GitHub draft, queued cancellation starts
nothing, a budget refusal expires the task and worker loss produces `LOST`.
The local canary must reject invalid session access, model requests and bundles.

## 2. Isolate each cloud session

Run one temporary Compute Engine VM per task in a dedicated project. Limit
network access through the core, enforce a provider deletion deadline and
reconcile orphaned machines. Give the owner private access through Tailscale
and a jump host.

**Pass when** the cloud canary also rejects unauthorized network access,
a core crash during creation leaves no orphan after recovery, and a two-minute
core restart alone causes no task to become `LOST`.

## 3. Work from a phone

Add the mobile control panel, Discord commands, file exchange and follow-up
tasks on the same branch.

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
