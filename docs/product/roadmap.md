# Roadmap

The [goal](vision.md) is to hand off a coding task from a phone and receive a
GitHub draft for review. Build the same flow locally first so each step can
be tested before adding cloud infrastructure.

## 1. Return a draft from the command line

**Start offline.** Let the owner cancel a queued task before a worker
starts. When cancellation wins a race with a worker claiming the task,
the task must stay cancelled and create no session. Test this locally
without GitHub access, a cloud machine or a paid model call.

**Before connecting to GitHub**, use a disposable test repository so a
mistake cannot affect a real project. Install a GitHub App for Outpost with
access limited to that repository. Protect the default branch, keep the
workflow token read-only and restrict Actions secrets to the default branch.
Exclude repositories using `pull_request_target` or `workflow_run`.

**Complete the local flow.** Run OpenCode in the repository's devcontainer
using Docker. The core manages the worker, applies model and spending limits,
checks the proposed commits and publishes one branch for review.

**Pass when** the command returns a GitHub draft link, cancelling queued work
starts no session, a budget refusal expires the task and worker loss produces
`LOST`.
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

Show startup progress, logs and spend on the mobile control panel. Let the
owner extend or cancel work, exchange files and continue on the same branch
with a fresh budget. Support starting and cancelling tasks from Discord.
Send the review link back to the originating channel.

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
