# Local Docker worker probe

The core uses a [fixed Docker adapter](../../src/outpost/adapters/compute/docker.py)
to test local compute without mounting a repository or starting an agent.
It needs a trusted local Unix socket and the pinned Alpine image in Docker's
local cache. Each Docker call has a 15-second timeout.

| ID | Behavior | Verification |
| --- | --- | --- |
| DOCKER-1 | Refuse non-Unix Docker endpoints. Start a pinned image without pulling, mounts, network access, capabilities, writable root or logging. Run as UID 65534 with no new privileges and limits of 16 processes, 32 MiB, 0.25 CPU and 120 seconds. | [test_launch_and_cleanup](../../tests/test_docker.py), [test_remote_refused](../../tests/test_docker.py) |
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
