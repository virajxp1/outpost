# Offline repository handoff

The [core](../../src/outpost/features/bundles.py) uses Git in disposable
Docker containers with fresh bare repositories to exchange history with disposable test workers.
It never checks out received files or publishes a branch. Invalid input and
Git failures raise `BundleError`. Local filesystem errors can raise `OSError`.

| ID | Behavior | Verification |
| --- | --- | --- |
| BUNDLE-1 | Given a trusted local repository and a full lowercase SHA-1 commit ID, export a self-contained v2 bundle with only `refs/heads/base` at that commit. Leave the source untouched. Reject missing or invalid commits. | [test_round_trip](../../tests/test_bundles.py), [test_bad_export](../../tests/test_bundles.py) |
| BUNDLE-2 | Accept only a complete v2 bundle with one `refs/heads/result` commit strictly descended from the assigned base. Require strict Git pack validation. Reject extra data, new roots, invalid limits and too many new commits. | [test_refusals](../../tests/test_bundles.py), [test_limits](../../tests/test_bundles.py) |
| BUNDLE-3 | Compare every new commit with each parent. Reject changes to root `.github` or any `.gitmodules` path component, ignoring ASCII case. Include directories, deletions, renames, reversions and merged history. | [test_empty_protected_tree](../../tests/test_bundles.py), [test_removed_path](../../tests/test_bundles.py), [test_reverted_change](../../tests/test_bundles.py), [test_merge](../../tests/test_bundles.py) |
| BUNDLE-4 | Rebuild accepted history from the result tip under the core-assigned `refs/heads/outpost/<number>`. Return only the rebuilt bundle and verified tip. Drop unreachable objects. | [test_round_trip](../../tests/test_bundles.py), [test_discard_extra_objects](../../tests/test_bundles.py) |
| BUNDLE-5 | Accept valid upload descriptors even above 1023. Read up to 64 KiB at a time into a private temporary file. Stop at the first excess byte. Enforce the inclusive caller limit independently on input and rebuilt output. Reject limits outside 1 through 16 MiB in bytes or 1 through 64 new commits. | [test_upload_descriptor](../../tests/test_bundle_limits.py), [test_exact_limits](../../tests/test_bundle_limits.py), [test_stream_stops_at_first_excess_byte](../../tests/test_bundle_limits.py), [test_hard_limits](../../tests/test_bundle_limits.py) |
| BUNDLE-6 | Isolate each export and validation. Refuse over 50,000 objects or 64 MiB of resolved object contents. Count all packed objects on intake, including unreachable data. Count only the assigned history on export. | [test_container_limits](../../tests/test_bundle_limits.py), [test_expansion](../../tests/test_bundle_limits.py), [test_pack_count](../../tests/test_bundle_limits.py) |
| BUNDLE-7 | Apply one 30-second acceptance deadline across intake, execution, output and cleanup. A stall, incomplete output, nonzero exit or unconfirmed cleanup releases no artifact. | [test_stalled_input](../../tests/test_bundle_limits.py), [test_no_artifact_on_failure](../../tests/test_bundle_limits.py), [test_cleanup_after_timeout](../../tests/test_bundle_limits.py) |

## Calling the handoff

Use `export_base` with a trusted, self-contained bare or ordinary repository.
Only its object directory is mounted read-only. It must be readable by UID
65534 and shareable with local Docker. Linked worktrees, external alternates
and mount paths containing commas, quotes or line breaks are unsupported.

Pass `validate_result` an exclusively owned unbuffered `io.FileIO` for one
upload ending at EOF. The caller closes it, including on refusal. Reserve
`io.BytesIO` for generated fixtures. The core sets the base, byte and commit
limits and task number (1 through 2,147,483,646). The returned
`ValidatedResult` contains `bundle` and `tip`. Authorization, transport
and publication are separate.

## Resource boundary

The [adapter](../../src/outpost/adapters/validation.py) requires the local
Docker Unix socket and cached [coding image](../../README.md). It never pulls
or falls back to host Git. Results get no host mounts. Each container runs
without network, capabilities, privilege escalation or a writable root.
Allow one CPU, 16 processes, 256 MiB of memory with no additional swap and
96 MiB of temporary storage at `/tmp`. Set 10 CPU seconds per process and
10 seconds elapsed per Git command. The container exits independently after
30 seconds. Pack indexing runs under these physical limits before the
resolved-size check. A proposal within the byte limits can still exhaust
another limit.

Cleanup can outlast the acceptance deadline. Each Docker cleanup call gets
three seconds. After an interrupted launch, retry empty listings three times.
A stalled daemon can finish a launch later. Automatic removal and the
container deadline limit its lifetime while Docker is healthy.

The default tests run the validator with native Git and a simulated Docker
CLI on synthetic data. To exercise the pinned runtime, use the following
command. Fault injection still uses the simulated CLI.

```sh
OUTPOST_REAL_DOCKER=1 uv run --locked --extra core pytest -q tests/test_bundles.py tests/test_bundle_limits.py
```
