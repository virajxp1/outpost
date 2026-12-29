# Local Docker worker probe

The core uses a [fixed Docker adapter](../../src/outpost/adapters/compute/docker.py)
to test local compute without mounting a repository or starting an agent.
It needs a trusted local Unix socket and the selected pinned image in Docker's
local cache. Each Docker call has a 15-second timeout.

| ID | Behavior | Verification |
| --- | --- | --- |
| DOCKER-1 | Refuse non-Unix Docker endpoints. Start a pinned image without pulling, host mounts, network access, capabilities, writable root or logging. Run as UID 65534 with no new privileges and limits of 16 processes, 32 MiB, 0.25 CPU and 120 seconds. | [test_launch_and_cleanup](../../tests/test_docker.py), [test_remote_refused](../../tests/test_docker.py) |
| DOCKER-2 | Permit contact only for a live container started by this adapter. Exchange the token over stdin and stdout. On exit, even after an ambiguous launch error, list by both run and session labels, remove matching full IDs and verify absence. Raise DockerError when cleanup cannot be confirmed. | [test_launch_and_cleanup](../../tests/test_docker.py), [test_timeout](../../tests/test_docker.py), [test_late_launch](../../tests/test_docker.py), [test_contact_requires_live_owned_id](../../tests/test_docker.py) |

The fixed readiness command checks the UID, read-only root mount, dropped
effective capabilities, no-new-privileges flag, absence of a Docker socket
and absence of active non-loopback interfaces. Inactive tunnel devices may
still appear on Docker Desktop. These checks do not establish VM isolation.
After an ambiguous launch, retry empty listings three times. The launch
still fails. A daemon may finish creation after these retries.
If the client dies, the container's sleep deadline and automatic removal
limit its lifetime while the daemon remains healthy.

## Task lifecycle

Run `uv run --locked --extra core outpost docker-check` with the
[image in the local cache](../../README.md). The [probe](../../src/outpost/features/probe.py)
uses a new queue for every invocation. It does not accept a database path.
The fixed command returns the session token over Docker exec only after its
environment checks pass. This verifies the contact path with a synthetic
worker. It does not exercise OpenCode, a devcontainer or live transport.

| ID | Behavior | Verification |
| --- | --- | --- |
| PROBE-1 | Claim before launch. A cancelled queued task starts nothing. Verify READY and HEARTBEAT, cancel, and reject another contact with the original token before reporting success. | [test_cancelled_queued_task_does_not_start_docker](../../tests/test_probe.py), [test_probe_authenticates_cancels_denies_and_cleans_container](../../tests/test_probe.py) |
| PROBE-2 | A launch failure or invalid worker reply fails the active task. Always attempt cleanup. Cleanup failure prevents a success report. | [test_bad_worker_token_fails_probe_and_cleans_container](../../tests/test_probe.py), [test_docker_launch_failure_fails_task_and_cleans_up](../../tests/test_probe.py), [test_probe_command](../../tests/test_probe.py) |

## Scripted coding check

With `docker-check --code`, the core generates a one-file Python repository
and sends only a [base bundle](bundles.md). The pinned Playwright image
provides Git and Python. The script expects exit 1 before the edit and 0
after replacing subtraction with addition. It returns a v2 result bundle.
The check accepts no user input. Docker output is buffered before validation.
Only use the fixed fixture. The separate [bundle validator](bundles.md)
isolates Git processing. The probe's buffered transport accepts no live input.

| ID | Behavior | Verification |
| --- | --- | --- |
| DOCKER-3 | Use the same isolation with an 8 MiB temporary filesystem at /tmp. Stream bytes only to an active coding worker. Clean up after a timeout. | [test_coding_worker](../../tests/test_docker.py), [test_repair_requires_coding_worker](../../tests/test_docker.py), [test_repair_timeout](../../tests/test_docker.py) |
| PROBE-3 | After authenticated contact require one commit on the assigned base, a 64 KiB bundle limit and the exact expected tree. Never run returned code on the host. Require cleanup and session access before entering SHIPPING. Reject failures and preserve cancellation. Discard the queue without publishing. | [test_repair_reaches_shipping](../../tests/test_probe.py), [test_repair_failure](../../tests/test_probe.py), [test_cancel_during_repair](../../tests/test_probe.py) |

## Repository devcontainers

The [launcher](../../src/outpost/adapters/compute/devcontainer.py) takes a
regular-file snapshot from the caller. The directory loader is for trusted
fixtures only. Run `uv run --locked --extra core python scripts/check_devcontainer.py`
with the same cached Alpine digest as the readiness probe.

| ID | Behavior | Verification |
| --- | --- | --- |
| DEV-1 | Reject invalid UTF-8 commands, unsafe paths, unknown settings, unapproved images and unsupported build instructions before launch. | [test_invalid_command_encoding, test_snapshot_paths, test_reject_options, test_only_approved_base, test_build_policy](../../tests/test_devcontainer.py) |
| DEV-2 | Isolate each session, restrict contact to core-initiated exec streams, invalidate the handle and reconcile both labels on exit including uncertain creation. | [test_session](../../tests/test_devcontainer.py), [check](../../scripts/check_devcontainer.py) |
| DEV-3 | On request, add the digest-pinned OpenCode image as a read-only mount at /opt/opencode and no-exec memory mounts at /inbox and /outbox for [task files](files.md). Change no other setting. Only the fixed file staging and outbox lock commands run as container UID 0. Hold an exec stream open in both directions until the caller leaves. Refuse streams after exit. For a [real repository](real-repositories.md), also ignore its own container settings, use an [image and limits](install.md) for real repositories, and add executable memory at /tmp for OpenCode's files. | [test_real_launch, test_opencode_mount, test_stream, test_session](../../tests/test_devcontainer.py) |

Accept exactly one of `.devcontainer.json` and `.devcontainer/devcontainer.json`
(JSON with comments, unique keys). Use either the exact cached Alpine
`image` in the [fixture Dockerfile](../../tests/fixtures/devcontainer/Dockerfile)
or `"build": {"dockerfile": "Dockerfile"}` beside the config. The first line
must be that pinned FROM. Each subsequent line is a shell RUN in the
populated workspace. Commands share the same container until teardown.
Files, shared memory and background processes can persist between commands.
This subset creates no image layers and never invokes a Docker builder.
Ignore the optional name field. Accept a postCreateCommand string or argv.
No variable substitution, mounts, privileges, environment forwarding or
additional settings. Config and Dockerfile each have a 64 KiB limit.

Stream at most 2,000 files (32 MiB total content) into a fresh 128 MiB
executable /workspace tmpfs. After local socket discovery, run Docker with
an empty client configuration to prevent automatic proxy credential injection.
Use UID and GID 65534, read-only root, no capabilities,
no new privileges, no network, one CPU, 512 MiB memory with no extra swap,
128 processes and a 1,800 second sleep deadline. Each exec permits 60 seconds
of host waiting and 1 MiB stdout. Exit the context to cancel the session.
The core chooses the command and reply bytes. The fixture exchanges a
synthetic request and response over stdout and stdin. No listener runs.
The optional OpenCode mount needs Docker 28 or later, which labels image mounts
experimental. It exposes image content only, never a host path.
The probe's late-creation and shared-kernel limitations also apply here.

## Local end-to-end canary

With the [three demo images](../../README.md#return-a-draft-from-a-local-core)
cached, run `uv run --locked --extra core python scripts/check_local.py`.
This check uses disposable queues, loopback listeners, real Git and
local Docker. It advances the runner one tick at a time. The provider and
GitHub are fixtures. No live credentials are needed. Each check prints its
result and a failed assertion stops the run.

| ID | Behavior | Verification |
| --- | --- | --- |
| CANARY-1 | Approve an exact two-cent reservation. Refuse an active overrun of either limit with EXPIRED and zero forwards. An exhausted day leaves the next task QUEUED. Cancelling it starts no session and creates no ref. | [test_budget](../../tests/test_local_canary.py), [budget](../../scripts/check_local.py) |
| CANARY-2 | Reject mismatched session and task access, model overrides and malformed or protected results. Require the expected refusal code and no forward or push. | [test_missing_or_wrong_refusal](../../tests/test_local_canary.py), [attack](../../scripts/check_local.py) |
| CANARY-3 | Return one mock draft for the tested OpenCode edit. After restart keep a silent session running at 59 seconds, then mark it LOST at 60. Push only its verified checkpoint without a draft and retain the unknown charge. Check credential denial and removal of the process, container and scratch directory for each session. See [WORKER-7](worker.md) for process ownership. | [normal and cleanup](../../scripts/local_fixture.py), [restart](../../scripts/check_local.py), [test_restart_grace](../../tests/test_task_lifecycle.py), [test_close_retries_only_failed_sessions](../../tests/test_local.py) |
