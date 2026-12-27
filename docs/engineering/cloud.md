# Set up and test a cloud deployment

[check_cloud.py](../../scripts/check_cloud.py) creates a dedicated Google Cloud
project, runs the [cloud canary](../spec/cloud.md#cloud-canary) on temporary
VMs and removes everything. It is the only supported setup. A permanent
deployment waits for [roadmap phase 4](../product/roadmap.md#4-make-installation-repeatable).
Never commit project IDs, keys, pins or disk snapshots.

## Run the canary

You need the `gcloud` CLI, a login and an approved open billing account. The
operator needs project creation and billing association permission, permission
to enable APIs and manage Compute Engine and project IAM, and IAP access. The
script uses the operator login and accepts only a dedicated project it created.
The owner must approve billable resources and, if selected, whole-project
shutdown. A full private access check also needs the owner's tailnet approval.

The offline plan estimates about **USD 0.80 per run** at Iowa on-demand list
rates. It assumes 10 aggregate T2A VM-hours at the provider deadlines, 20 GiB
boot disks, a 10 GiB data disk, one 20 GiB image, four hours of NAT, 5 GiB NAT
processing and 1 GiB internet egress. The fake provider incurs zero model
charges. Traffic, cleanup delays, taxes and additional runs can raise the
actual bill. If cleanup never runs, the retained image, stopped builder disk
and NAT address alone are estimated at **USD 6.65 per 730 hours**. See
[VM pricing](https://cloud.google.com/products/compute/pricing/general-purpose),
[disk and image pricing](https://cloud.google.com/compute/disks-image-pricing)
and [network pricing](https://cloud.google.com/vpc/network-pricing).

1. Choose a new, globally unique project ID. Print the resources and the
   estimated cost. This contacts nothing:

   ```sh
   uv run --locked --extra core python scripts/check_cloud.py \
     --plan --project YOUR_NEW_PROJECT_ID
   ```

2. Create the project, link billing and wait until Google has settled both.
   This takes a few minutes and creates nothing billable:

   ```sh
   uv run --locked --extra core python scripts/check_cloud.py \
     --prepare --project YOUR_NEW_PROJECT_ID
   ```

   Continue only if the last line starts with `PASS project`. The one exception
   is missing quota. Then the project stays, so request the quota and continue
   once you have it.

3. Approve the cost by running with `--live`. It repeats the check and stops if
   the project is not new, billed and empty. Allow about 90 minutes and keep the
   computer awake. On macOS, put `caffeinate -i` before the command:

   ```sh
   uv run --locked --extra core python scripts/check_cloud.py \
     --live --project YOUR_NEW_PROJECT_ID --skip-tailnet \
     --delete-project
   ```

4. Expect a last line that starts with `PASS cloud canary`. Each run needs a new
   project ID, even after a failure. Never restore a deleted project, because
   its old resources come back with it.

`--skip-tailnet` leaves the Tailscale route unproven, and the last line says so.
To include it, enable HTTPS certificates in your tailnet, connect this computer
and create a one-time, ephemeral auth key. Save the key in a private file and
replace `--skip-tailnet` with
`--tailnet-key-file FILE --owner-login YOUR_TAILNET_LOGIN`.

With several open billing accounts, add `--billing-account` to `--prepare`. A new project can
lack quota for T2A CPUs. The script then stops before it creates a VM and names
the region to request quota in. If a zone has no free capacity, prepare another
project and add `--zone us-central1-b` or `--zone us-central1-f` to `--live`. After a failure, the script
prints the last console lines of each VM before it deletes them. The scenarios
use one connection, so losing the network for over a minute ends the run.

## Clean up

The script cleans up after success, failure, Ctrl-C and termination. Google
deletes each VM at its own deadline even if this computer is off. If the
computer stopped, or the script reports an incomplete cleanup, run:

```sh
uv run --locked --extra core python scripts/check_cloud.py \
  --teardown --project YOUR_PROJECT_ID --delete-project
```

Run teardown only after the active canary has stopped. The run reserves an
empty VPC by name to bar a second live run. Teardown checks pending Compute
Engine operations and removes a stale reservation along with owned resources.
Without `--delete-project`, cleanup only removes installation-marked resources
and IAM grants and keeps the project. With `--delete-project`, the operator
authorizes shutdown of the entire dedicated project, including any resources
added separately. Keep the project exclusive to the canary.

## Network and identity

The defaults are in `NetworkPlan` in [registry.py](../../src/outpost/features/registry.py).
One custom VPC has two subnets in one region. `outpost-core` holds the core and
its persistent disk. `outpost-workers` holds one short-lived VM per session.

| Rule | Effect |
| --- | --- |
| `outpost-deny-worker-egress`, `outpost-deny-worker-ingress`, `outpost-deny-core-ingress` | Refuse everything not listed below |
| `outpost-allow-worker-core`, `outpost-allow-core-worker` | A worker may reach the core's gateway on TCP 8443 |
| `outpost-allow-core-jump` | The core may reach a worker's SSH port, for the job and owner access |
| `outpost-allow-operator-iap` | Identity-Aware Proxy may reach the core's SSH port |

No VM has a public address. Cloud NAT serves only the core subnet. Worker VMs
have no service account. The core's service account has a custom role that can
create, inspect and delete VMs in this project, and nothing else.

## Persistent core storage

The core's only durable data is on a dedicated disk mounted at
`/var/lib/outpost`, never on the boot disk. At first boot the guest service
formats the blank disk attached as `outpost-core-data`, mounts it and gives it to the unprivileged `outpost`
user with mode `0700`. No worker mounts it. The canary deletes this disk with
the core.

After reboot, verify `/var/lib/outpost` is still the mounted data disk before
starting the core. Run the core and `CoreStorage.open` as the same unprivileged
core user, never as root. `CoreStorage.open` requires `/var/lib/outpost` to
be owned by the process user. Start a cloud core with
`CoreStorage.open(Path("/var/lib/outpost"), require_mount=True)`; it refuses a
path that is not a mount point, so a missing disk cannot silently create a new
database and gateway identity on the boot disk. It also refuses symlinked or
shared directories, a non-private or linked `tasks.db` and artifact work
directories, a missing database beside existing mirror or artifact data, and
incomplete or damaged identity files. It retains these files across restart:

| Path | Contents |
| --- | --- |
| `tasks.db` | SQLite task state, events, credentials, reservations and spend |
| `tasks.db.work-<store>/` | Validated handoff bundles and accepted work |
| `mirrors/` | Private repository mirrors and bundle bases |
| `gateway/cert`, `gateway/key` | Persistent TLS identity, mode `0600` |

The first `CoreStorage.open` creates the gateway identity with OpenSSL and
returns its SHA-256 DER pin. Pass that pin to `CloudSetup`. Workers check the
certificate digest directly and carry no core private key. Restarting the core reuses the same
files and pin. If the identity is incomplete, damaged, missing beside existing
task data, or its key does not match the certificate, startup refuses instead
of silently rotating the pin. Rotating it later requires updating every
worker's pinned value: while the core is stopped, call
`CoreStorage.rotate(Path("/var/lib/outpost"), require_mount=True)` explicitly
(also when the old identity is expired or damaged, when `CoreStorage.open`
refuses), record the new pin from the returned storage, and distribute that pin
before workers reconnect. Startup never rotates an expired or invalid identity
automatically. If rotation is interrupted with `gateway/` missing and a
`.gateway-backup-*` directory present, restore that backup to `gateway/` or
retry rotation explicitly; a later successful open removes stale temporary and
backup copies. Do not copy `gateway/key` off the core.

## Owner access

The core's owner listener stays on loopback. Expose it only through Tailscale
Serve on a tailnet restricted to the owner. Never enable Tailscale Funnel or
bind the owner listener to a public interface.

On a phone signed in to the same tailnet as the owner, open the HTTPS address
that `tailscale serve status` prints. It shows the
[control panel](../spec/mobile.md). Sign in once with the owner token. Save the
token in the phone's password manager instead of a note or a message.

Serve injects `Tailscale-User-Login` and `Tailscale-Headers-Info` after
removing any client-supplied copies. The cloud launcher must construct
`PrivateAccess(owner_login, JumpHost(...))` with that same owner login, enable
its Serve route for the loopback owner port through an injected Serve
transport, and pass the object as `access=` to [run_core](../../src/outpost/service.py);
`run_core` closes active jump channels and disables the Serve route on stop.
The owner boundary accepts identity only from loopback for the configured
login, rejects Funnel and untrusted identity headers, and keeps the owner
bearer secret as a second check. Existing task routes keep working for the
local loopback CLI with its bearer secret when no identity headers are sent;
all private access routes and any request claiming identity headers require
the Serve-injected owner identity. The owner can discover an active session
with `GET /tasks/<number>/access/session` before opening a channel; a session
ID alone grants no access. Live agent, shell and single-port forwarding
requests go through the core jump host to the session's private RFC 1918
worker address and are torn down when the session closes. The local
`outpost serve --live` path does not enable `PrivateAccess`. Do not expose the
worker listener through Serve or allow non-owner tailnet access.

## Residual risk

- **Permitted registries.** The allowlist permits GET/HEAD by host, not by
  path. A worker can still encode data in a URL path or query string sent to an
  approved registry or its CDN host, and a compromised registry, redirect
  target, DNS answer or trusted certificate can serve unwanted code or observe
  requests. Image and devcontainer feature content remains untrusted even when
  downloaded through the core; pin image digests and review feature sources.
  Never log registry URLs or authorization tokens.
- **CI and build tooling.** Workflows and networked build/test tools inside the
  devcontainer can still reach allowed endpoints or any CI service the owner
  configures. Outpost keeps GitHub, model and cloud credentials off workers and
  limits destinations, but it cannot prevent code or test output from leaving
  through an allowed request, a dependency download or a pushed branch's CI
  run. Use a disposable repository with protected branches and least-privilege
  workflows.
- **Model traffic.** Approved prompt and answer content crosses the core to the
  zero-retention provider selected by the gateway policy. Network rules limit
  the destination and model, not the content inside an approved request.
- **Unproven until it runs.** Offline tests use doubles for `gcloud`, the
  Compute Engine API and SSH. Only a passing `--live` run is evidence of VM
  isolation, and only for that commit and project.
- **Guest metadata and DNS path.** GCP firewall rules do not filter the
  link-local metadata and DNS address `169.254.169.254`. The guest drops that
  traffic itself, so root on a worker VM could restore it. Session code runs
  in a container with no network and no such right. A worker VM has no service
  account, so its metadata server holds no credential.
- **Core identity.** The core can create and delete any VM in its project.
  Use a project that holds nothing else.
- **Secure Boot.** The canary asks for Shielded VM settings. Google states that
  not every Arm image supports Secure Boot. An image that does not would stop
  the run, not weaken it.
