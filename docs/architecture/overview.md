# Outpost architecture

## Runnable surface

The [local worker check](../spec/worker.md) runs the pinned agent inside
the repository devcontainer, connects it to the core over exec streams and
tests the proposed fixture answer there.

The [CLI](../../src/outpost/surfaces/cli/__init__.py) reads its version from
installed package metadata. [Contract tests](../../tests/test_cli.py) exercise
the console script. The [offline task engine](../spec/tasks.md)
stores tasks and events locally. The [Docker check](../spec/docker.md)
starts one short-lived container for a synthetic task.
The [offline Git handoff](../spec/bundles.md) checks
proposals in separate bare repositories. The
[repository check](../spec/repositories.md) admits only the gated test
repository and privately mirrors its default branch or a continued task
branch. The
[validator](../../src/outpost/adapters/validation.py) spools a bounded upload
privately and runs Git in a disposable, resource-limited container with no
host mounts. Base export uses a separate container with read-only access
to the trusted object directory. The optional scripted repair
connects these checks. The [service](../../src/outpost/service.py) runs one
core that starts local workers and returns drafts to the CLI. The
[live core](../spec/live.md#live-core) connects it to GitHub and OpenRouter
for one sandbox repository. It, the owner-run smoke checks and the
read-only [setup check](../spec/repo-check.md) are the only code that calls
either service. No cloud deployment runs yet. The
[cloud boundary](#cloud-deployment-boundary) defines its first network and
persistent storage policy. Installing and testing the command requires no
GitHub App, cloud project or paid model access. The
[roadmap](../product/roadmap.md) describes the path from local execution to
phone controls.

## Cloud deployment boundary

The [cloud policy](../../src/outpost/features/registry.py) defines the
dedicated project network, private worker listener and persistent core storage
layout for a cloud deployment. The intended deployment gives workers no public
address or service account; DNS and outbound traffic go only through core
services. A cloud core must pin its gateway TLS identity on the persistent
disk, allow only approved model routes and allowlisted registry downloads, and
retain the task database, mirrors, handoff artifacts and gateway identity
across restart. DNS and registry downloads are offline policy only: workers
start from an image that holds their containers, and all their lookups fail.
The [cloud canary](../spec/cloud.md#cloud-canary) tests the network and restart
rules on real VMs. The [cloud setup guide](../engineering/cloud.md) covers how
to run it, teardown and the residual risk of permitted registries and CI.

## Design for the first task

One owner hands off a task and reviews the draft later. Exercise lifecycle
decisions offline, starting with cancellation before a worker starts. Use
Docker for local execution. Before the core connects to GitHub, limit its
App installation to a protected test repository. Local tests can verify
the protocol, budgets and repository transfer. They cannot establish VM network
isolation. The cloud design uses a dedicated GCP project and one short-lived
Compute Engine VM per session.

Use Python 3.12 so the CLI, core and worker share one set of typed messages.
Keep server dependencies out of the installed CLI. The following paths are
the intended boundaries under `src/outpost/` as capabilities are added.

| Boundary | Responsibility |
| --- | --- |
| `kernel/` | Shared Pydantic models, event types, worker messages, validation patterns, route shapes, the transition table and compute contract. No I/O or feature imports. |
| `surfaces/cli/` | Owner commands. Use Typer when commands need dispatch. Leave decisions to the core. The client for a running core imports only `kernel/` and the stdlib-only [private helper](../../src/outpost/private.py). |
| `surfaces/discord.py` | Optional outbound poller. Turn the configured owner's [Discord commands](../spec/discord.md) into task submissions and cancellations, and reply to receipts with outcomes. |
| `surfaces/mobile/` | The owner's [control panel](../spec/mobile.md): static files and a cookie-to-token adapter on the owner listener. It calls the owner API in process and adds no task rules. |
| `app.py` and `features/` | One FastAPI process wires the owner API, task queue, sessions, gateway, files, events and spending ledger. The owner listener binds to loopback. The worker listener uses a separate private address. |
| `db/` | SQLModel with SQLite and Alembic. One core owns persistent writes. Atomically reserve budget and compare task states so simultaneous requests cannot claim the same capacity. |
| `adapters/compute/` | Docker and Compute Engine implement create, delete and list operations. Both run the same contract tests. |
| `worker/main.py` | Separate process. Fetch the base bundle, start the repository devcontainer and drive a pinned OpenCode server over HTTP. Treat the entire environment, including hooks, as untrusted. |

Keep orchestration in named steps beside each feature's tests. Owner commands
call tasks, tasks call sessions, and sessions use the gateway, spending and
file APIs. Import other features through their public API. Return events
instead of importing the caller. Add a shared interface when two implementations
need the same contract.

## Local queue

Install the optional core with `uv sync --locked --extra core`. The
[queue](../../src/outpost/db/queue.py) runs Alembic operations under the same
SQLite writer lock as initialization. SQLite application and schema IDs
identify the file. Each mutation takes `BEGIN IMMEDIATE` before reading state,
capacity or queue order. The conditional update, logical session (one ID on
the task) and event commit together. No worker or network I/O runs inside
the transaction. A lock timeout surfaces as a storage error, never as a
successful claim. Keep the database on a local disk in an owner-only directory.
Prompts are stored in plaintext. Session IDs correlate requests and confer no
authentication.

### Queue driver

Construct one [runner](../../src/outpost/features/runner.py) before serving.
Its constructor runs restart recovery, then any supplied cloud boot
reconciler before queued dispatch. Each tick sweeps, retries exits and pending
publication, then reconciles owned cloud machines before attempting one launch;
an inventory outage defers only new dispatch while deletion failures retry
later without blocking dispatch. Boot
checkpoint selection precedes reconciliation, and both the post-restart silence
window and STARTING fairness begin when the boot reconciliation attempt
completes and the core starts serving, even if inventory was unavailable and
new dispatch stays deferred. The loop waits one second between ticks. In the CLI only `serve` starts it. While a
core serves the queue, an operating system lock beside the database refuses
local commands and a second core. Adapters must bound their calls
because slow operations delay subsequent ticks.

A managed claim records ownership before compute can start. The session ID
identifies the resource even if creation never returns. Never relaunch an
interrupted claim. Let contact and expiry checks decide its outcome.
Use idempotent effects keyed by session, including deletion of absent compute
and scheduling recovery. An effect can repeat after a crash before its
acknowledgement. Cleanup retains a physical slot until acknowledged.
The backend reports confirmed costs only. Unknown charges remain reserved.
Persisted core liveness measures verified outage time from explicit core ticks
and completed provider calls. Thread-safe reentrant blocking scopes around
admission, publication, recovery, launch and compute calls run a background
heartbeat, so a hard kill uses the last persisted heartbeat: verified outage
survives and a long blocked interval stays bounded. Boot-completion fairness
credits outage plus unserved boot time only to managed STARTING deadlines and
the post-restart RUNNING silence window, never to actual task expiry or normal
running silence.
[LocalCompute](../../src/outpost/features/local.py) runs each worker as a
host process that owns one devcontainer. Stopping the core leaves it running,
but only heartbeats survive lost contact, for up to three minutes. A model call or upload during a
restart ends it, and the task becomes LOST. The core
sends publication and checkpoint delivery to its
[publisher](../spec/publication.md). It checks
the branch against the gated ref inventory and the committed bundle.
The core gives admission, base transfer and publication the same
[installation](../../src/outpost/features/installation.py), so a stop in one
blocks all three. The task database supplies the refs Outpost may have pushed.
The transport must condition each write on unchanged safeguards, default
branch, task head and absence of a pull. The runner records the outcome
after the publisher reads back the remote state.

### Assignment and accepted files

Admission and [Git validation](../spec/bundles.md) run outside SQLite
transactions. The claim commits the base beside the requested repository and
session ID. The task number determines the root and ref for each new task.
The [handoff](../../src/outpost/features/handoff.py) flushes a unique private
file under `<database>.work-<store ID>` beside the resolved database. A row
in SQLite selects each task's latest checkpoint and final result separately.
The core verifies the staged bytes when committing the row. A restart
removes only unreferenced files in that queue's store before serving traffic.
Readers check the file size, digest, tip and ref and use those exact bytes.
See the [handoff rules](../spec/tasks.md) for access and recovery.

Schema 6 leaves existing sessions under their original owner's control.
Schema 7 pins the verified checkpoint digest before scheduling recovery.
Schema 8 adds durable creation intent for cloud sessions, core liveness and
startup outage grace without altering existing work, sessions or charges.
Retries can deliver that same work after the collection deadline.
Schema 9 adds origin and delivery fields to tasks and optional worker log
labels to events. Legacy tasks have no destination. The successful task row
is the inbox item. Its stable ID lets consumers deduplicate retries before
acknowledging. External sends require an idempotent recipient.
Schema 11 adds a table of [task files](../spec/files.md). The names are row
keys, so no upload can reach a filesystem path. Keeping the bytes in SQLite
lets one transaction check access, quota and cancellation with the write.
Small caps keep the database and its backups bounded.
Schema 14 adds the [check commands](../spec/owner-checks.md) that a task had at its
claim. Older tasks have none, so their drafts get no text.
Schema 15 adds the one commit that the worker reported as checked. Existing
tasks have no such report. Those without checks keep working, and saved work of
a task with checks is not published. If its recovery was already chosen, it
also keeps its branch, so submit a new task instead of continuing. The previous
engine refuses this schema, so only the backup below can roll it back.
Stop writers before upgrading. Use SQLite backup to save the database,
restore it to a separate path and check integrity and balances there before
rollout. To roll back before serving new work, restore that backup with the
previous engine. Keep the upgraded copy. Never restore over newer work or
spend. For queues with artifacts, back up and restore the matching private
directory alongside the database under the same names while stopped.

## Local compute

The [Docker adapter](../../src/outpost/adapters/compute/docker.py) owns
the container from launch through removal. Each probe has a separate
run label and session label. Its fixed process exits after 120 seconds.
The [probe](../../src/outpost/features/probe.py) owns the task transitions.
The core issues a token before launch and checks the response through
the worker entry point. The probe never forwards prompts or service
credentials. In `--code` mode the core streams a generated repository
through Docker exec. The worker tests a fixed change on temporary storage.
The [repair check](../../src/outpost/features/repair.py) validates the
bundle and compares the result tree to the expected tree. After cleanup
the core checks session access and signals acceptance in the private queue.
No publisher consumes this queue.

## Cloud compute

The shared [compute contract](../../src/outpost/kernel/compute.py) defines
idempotent create, list and delete for one machine per session, with durable
installation and session labels, deterministic naming and deletion of absent
machines as a safe no-op. It also owns the shared private-address rules and
the single L11 worker job schema used by the worker process. The
[Docker adapter](../../src/outpost/adapters/compute/docker.py) and the
[GCE adapter](../../src/outpost/adapters/compute/gce.py) both run the same
contract tests.

The GCE adapter requires an explicit policy for a dedicated project with
project-scoped private network, subnet and pinned image, plus a
provider-enforced deletion deadline. It requests no public address and no
attached service account. The [live transport](../../src/outpost/adapters/compute/gce_live.py)
uses the core VM's own service account, whose role covers only worker VMs in
that project. Workers use the Arm T2A series because the pinned OpenCode build
is Arm only. One image serves the core and the workers. A
[guest service](../../src/outpost/worker/guest.py) picks the role at boot and
closes metadata and DNS on a worker before SSH starts. Bootstrap delivers the L11 job, including its one-session token and
pinned core identity, only through the private transport channel. A failed
bootstrap revokes access and removes the instance, even after an ambiguous
create or a public-address violation. The
[reconciliation path](../../src/outpost/features/reconciliation.py) persists
creation intent before a provider request, removes owned machines for terminal
or unknown sessions on every reconcile pass, and leaves active sessions to
liveness checks. A core given a `CloudSetup` composes cloud compute with its
reconciler. Only the cloud canary does so today. See the
[compute spec](../spec/compute.md).

## Dependencies

A worker's containers have no network. After the worker starts, it asks the core
for the packages. The core downloads them, and the worker
[installs](../spec/install.md) them in each container. The owner selects this path
with the [real worker](../spec/live.md#live-core), which builds the core's cache and
the worker's folders from one setting.
The [package cache](../spec/packages.md) accepts only files that the base's
lockfile pins by SHA-512 and gives a task only the files on its own list. The
[registry policy](../../src/outpost/features/registry.py) for container images
allows redirects between hosts and does not apply here. The addresses come from
the lockfile's package names, never from an address in the lockfile. Files are
keyed by hash, so tasks can share the cache without trusting each other. A lock
that ends with its process marks files in use, so a crash needs no repair.

## Worker contact

The [session canary](../spec/sessions.md) exercises the in-process boundary
that a future gateway will call. Use `worker_contact` for worker reports and the
[model gateway](../spec/gateway.md) for model requests. Task signals, token issuance, budget reservations and publication
remain trusted core operations. The local probe uses Docker exec streams. The [core HTTP surfaces](../spec/sessions.md#core-http-surfaces) share one queue and use separate sockets.

The [credential store](../../src/outpost/features/sessions.py) generates
32 random bytes with Python's secrets module and keeps the SHA-256 digest
of the encoded token in a separate SQLite table. One row per task matches
the one-session rule. Verify the digest with a constant-time comparison
under the same write lock as contact and revocation. Delete the row when
the task leaves the active states. Machine cleanup is a separate operation.

## Data and authority

1. **Owner to core.** Admit only the configured owner and repositories. On
   GCP, expose the owner listener through Tailscale Serve and reject missing
   or mismatched identity. The core chooses the task number, base SHA and
   branch. Only the owner decides whether to merge. Optional
   [Discord control](../engineering/discord.md) uses outbound HTTPS inside
   the same core lock. It binds a single Discord owner and channel to the
   configured repository without exposing the owner listener.
2. **Core to worker.** Keep task state, events, token hashes, reservations and
   settlements in SQLite. Store repository mirrors, bundles, file transfers,
   session exports and gateway identity on the core's persistent disk. The
   worker gets a repository snapshot and a revocable token for one session.
   It gets no GitHub, model or cloud credentials.
3. **Worker to gateway.** Use private HTTPS with the core certificate pinned.
   Reject requests outside the session. Proxy only approved model requests
   and registry downloads. Keep real keys in the core. In GCE, use no public
   address or service account on the VM and restrict outbound traffic and
   DNS to core services. Registry uploads and networked CI remain exposure
   risks even with this policy.
4. **Core to GitHub.** Accept one fast-forward ref descended from the assigned
   base. Validate objects, size and every commit. Reject changes to
   [protected files](../spec/changes.md). Only the core's GitHub App pushes `outpost/<root task>`
   and opens a draft. Treat agent text as untrusted and keep it inert in the
   description. Check target repository safeguards before accepting work.

## Time and spending

The workload tolerates cold starts. A cached boot estimate of 90–180 seconds
is a planning assumption. Use separate deadlines for worker contact and
devcontainer startup. Example policy values are three concurrent tasks,
oldest first, a two-hour task limit, 15 minutes without agent activity and an
eight-hour VM ceiling enforced by the cloud provider.

The [offline gateway](../spec/gateway.md) accepts normalized text requests and the [OpenCode chat subset](opencode.md).
The core supplies the approved routes, token counters and prices. It verifies
session access before estimation, when reserving and before releasing a result.
The reservation commit authorizes one send. Revocation after that point
prevents further authorizations and delivery of the response. A live adapter
must also handle stopping in-flight calls. No transport runs in the canary.

Reserve estimated input and maximum output cost before forwarding a model
request. Charge against both the task and the UTC day. The proposed examples
are USD 5 and USD 25 respectively. Require approved models and zero-retention
routing. Refuse a reservation that does not fit, then expire the task. Settle
to reported cost or keep the reservation for an interrupted stream or a
[refused call](../spec/gateway.md). The
estimate cannot guarantee the final invoice. Use a provider credit limit as
a backstop. Infrastructure costs are separate.

## Failure and recovery

- Claim queued tasks with a conditional state update. A losing caller stops.
  Queued cancellation allocates no compute. Cancellation during shipping
  returns a conflict to avoid racing publication.
- Expect a first heartbeat within six minutes and an agent start within 30.
  Once running, expect contact every five seconds. Mark the task lost after
  60 seconds of silence. Measure silence from the later of last contact and
  core restart. Heartbeats alone do not count as agent activity.
- On a terminal exit, revoke access immediately. Allow up to 60 seconds for
  recovery of work already held by the core. Never reopen worker access.
  Stop in-flight calls, settle reservations and delete compute even on failure.
  For expired or lost tasks, preserve the latest valid work on the task branch
  when available. A rejected bundle must never be published.
- On restart, retry publication for tasks still shipping without duplicating
  results. Reconcile only machines labelled for this installation whose tasks
  are terminal or unknown. Liveness checks own the lost state.
