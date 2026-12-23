# Set up the first cloud deployment

This guide prepares the dedicated GCP project network, private worker listener
and persistent core storage defined by the
[cloud policy](../spec/cloud.md). It is manual on purpose: full provisioning
automation is reserved for [roadmap phase 4](../product/roadmap.md#4-make-installation-repeatable).
The policy checks run offline and make no GCP, GitHub or model calls; the
[phase 2 cloud canary](../product/roadmap.md#2-isolate-each-cloud-session)
records the real network and restart evidence after owner approval of
infrastructure and cost controls. Run every command from an owner-controlled
shell with the intended project selected. Never commit project IDs, keys, pins
or disk snapshots.

## Network and listener

Use one dedicated project, one custom VPC and two subnets in the same region:
`outpost-core` holds the core and its persistent disk; `outpost-workers` holds
one short-lived worker VM per session. The policy defaults are in
`NetworkPlan` in [registry.py](../../src/outpost/features/registry.py). Keep
the default names and addresses or change both the plan and this setup
together.

```sh
project=YOUR_DEDICATED_PROJECT
region=us-central1
zone=us-central1-a
core_ip=10.42.0.2

gcloud config set project "$project"
gcloud compute networks create outpost --subnet-mode=custom
gcloud compute networks subnets create outpost-core \
  --network=outpost --region="$region" --range=10.42.0.0/24
gcloud compute networks subnets create outpost-workers \
  --network=outpost --region="$region" --range=10.42.1.0/24 \
  --no-enable-private-ip-google-access

gcloud compute routers create outpost-core-router \
  --network=outpost --region="$region"
gcloud compute routers nats create outpost-core-nat \
  --router=outpost-core-router --region="$region" \
  --nat-custom-subnet-ip-ranges=outpost-core \
  --auto-allocate-nat-external-ips
```

Create explicit firewall rules. Use `outpost-worker` and `outpost-core` tags
on the machines, leave no path to the default network or the public internet
for workers, and keep core egress through NAT only:

```sh
gcloud compute firewall-rules create outpost-deny-worker-egress \
  --network=outpost --direction=EGRESS --priority=1000 \
  --target-tags=outpost-worker --destination-ranges=0.0.0.0/0 \
  --action=DENY --rules=all
gcloud compute firewall-rules create outpost-allow-worker-core \
  --network=outpost --direction=EGRESS --priority=900 \
  --target-tags=outpost-worker --destination-ranges="$core_ip/32" \
  --action=ALLOW --rules=tcp:8443,udp:53,tcp:53
gcloud compute firewall-rules create outpost-deny-worker-ingress \
  --network=outpost --direction=INGRESS --priority=1000 \
  --target-tags=outpost-worker --source-ranges=0.0.0.0/0 \
  --action=DENY --rules=all
gcloud compute firewall-rules create outpost-deny-core-ingress \
  --network=outpost --direction=INGRESS --priority=1000 \
  --target-tags=outpost-core --source-ranges=0.0.0.0/0 \
  --action=DENY --rules=all
gcloud compute firewall-rules create outpost-allow-core-worker \
  --network=outpost --direction=INGRESS --priority=900 \
  --target-tags=outpost-core --source-ranges=10.42.1.0/24 \
  --action=ALLOW --rules=tcp:8443,udp:53,tcp:53
gcloud compute firewall-rules create outpost-allow-operator-iap \
  --network=outpost --direction=INGRESS --priority=900 \
  --target-tags=outpost-core --source-ranges=35.235.240.0/20 \
  --action=ALLOW --rules=tcp:22
```

The core has no public address. Reach it for the disk commands with an
Identity-Aware Proxy tunnel from an account you authorize for the project:
`gcloud compute ssh outpost-core --zone="$zone" --tunnel-through-iap`. The
operator rule allows SSH only from Google's IAP range on the core tag; remove
it when you use startup scripts instead and do not widen it to the internet.

Each worker's guest image must point `/etc/resolv.conf` at `core_ip`, not
GCP's default metadata resolver at `169.254.169.254`. VPC firewall rules do not
filter that link-local traffic, so the guest image must also block metadata and
link-local traffic (for example a blackhole route/reject rule for
`169.254.169.254` or metadata concealment) before the worker runs. Worker
bootstrap owns this guest configuration and the phase 2 cloud canary verifies
that metadata access and default-resolver lookups fail.

The policy's `DEFAULT_REGISTRIES` lists the initial approved download hosts.
The worker must send DNS lookups only to the core resolver at `core_ip` and
registry/model traffic only through the core. A cloud core deployment must call
`CloudPolicy.resolve`, `CloudPolicy.registry_request`/`download` and
`CloudPolicy.authorize_model`, including redirect, size and pin checks, before
fetching or forwarding anything. This repository provides the policy and
storage primitives and their offline tests; wiring those calls into the live
core and proving them on a real VM belong to the phase 2 cloud canary. Do not
describe this manual guide as proof that direct DNS, public ingress or direct
outbound connections already fail.

## Persistent core storage

Keep the core's only durable data on a dedicated persistent disk, never on the
boot disk. Attach it to the core VM at `/var/lib/outpost` and mount it by
filesystem UUID in `/etc/fstab`. Create a dedicated unprivileged core service
user; the mounted directory is owned by that user with mode `0700`, and the
core runs as that user, never as root. No worker mounts it.

```sh
gcloud compute disks create outpost-core-data \
  --zone="$zone" --type=pd-balanced --size=20GB
gcloud compute instances create outpost-core \
  --zone="$zone" --network=outpost --subnet=outpost-core \
  --private-network-ip="$core_ip" --no-address \
  --no-service-account --no-scopes --tags=outpost-core \
  --disk=name=outpost-core-data,device-name=outpost-core-data,mode=rw,boot=no,auto-delete=no
```

On the empty data disk (formatting destroys its contents), run the privileged
disk commands with `sudo`, then give the mounted directory to the core user:

```sh
core_user=outpost
sudo useradd --system --home-dir /var/lib/outpost --no-create-home \
  --shell /usr/sbin/nologin "$core_user"
device=/dev/disk/by-id/google-outpost-core-data
sudo mkfs.ext4 -m 0 "$device"
uuid=$(sudo blkid -s UUID -o value "$device")
sudo mkdir -m 700 /var/lib/outpost
printf 'UUID=%s /var/lib/outpost ext4 defaults 0 2\n' "$uuid" | sudo tee -a /etc/fstab
sudo findmnt --verify
sudo mount -a
sudo chown "$core_user:$core_user" /var/lib/outpost
sudo chmod 700 /var/lib/outpost
```

After reboot, verify `/var/lib/outpost` is still the mounted data disk before
starting the core. Run the core and `CoreStorage.open` as the same unprivileged
core user, with `HOME=/var/lib/outpost` and a writable cache/venv on that disk;
do not run the core as root. `CoreStorage.open` requires `/var/lib/outpost` to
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
returns its SHA-256 DER pin. Put that pin in the worker bootstrap configuration
for the worker compute layer in phase 2; workers check the certificate digest
directly and carry no core private key. Restarting the core reuses the same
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

Print the pin from an Outpost checkout the core user can read, using the
absolute `uv` path and a writable home, cache and virtual environment on the
data disk (run the core with the same environment):

```sh
uv_bin=$(command -v uv)
sudo -u "$core_user" env HOME=/var/lib/outpost \
  UV_CACHE_DIR=/var/lib/outpost/.cache \
  UV_PROJECT_ENVIRONMENT=/var/lib/outpost/.venv \
  "$uv_bin" run --locked --extra core python -c \
  'from pathlib import Path; from outpost.features.registry import CoreStorage; print(CoreStorage.open(Path("/var/lib/outpost"), require_mount=True).identity.pin)'
```

The core's owner listener stays on loopback. Expose it only through Tailscale
Serve on a tailnet restricted to the owner; never enable Tailscale Funnel or
bind the owner listener to a public interface. On the core VM, configure the
private route to the owner port printed or chosen at startup:

```sh
owner_port=8080
tailscale serve --bg --https=443 "http://127.0.0.1:${owner_port}"
tailscale serve status
```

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
`outpost serve --live` path does not enable `PrivateAccess`. This repository
keeps the Serve and jump-host transports injected and fake until the phase 2
cloud canary supplies and verifies real ones; do not treat these checks as a
live route. Do not expose the worker listener through Serve or allow non-owner
tailnet access. Offline checks are in [the access spec](../spec/access.md); the
phase 2 cloud canary must still prove the actual private route and refusals on
a real VM.

Worker VMs belong to `outpost-workers`, have tag `outpost-worker`, no external
IP and no service account. Launch them with the core's private address and
persisted pin; phase 2 worker compute owns their lifecycle and reconciliation
of interrupted launches.

## Teardown

Stop the core before touching its disk. Delete only resources named for this
installation; do not delete a disk, snapshot or project you have not checked.

1. Revoke the GitHub App installation/key, OpenRouter key and any Tailscale
   access configured for this deployment; remove worker VMs through the phase 2
   worker compute and reconciliation paths.
2. Delete the core VM, then its data disk. Deleting the disk destroys the
   database, mirrors, handoff artifacts and gateway identity. Keep a snapshot
   only if you need a private backup, and protect or delete it with the data.

   ```sh
   gcloud compute instances delete outpost-core --zone="$zone"
   gcloud compute disks delete outpost-core-data --zone="$zone"
   ```

3. Delete the firewall rules, router/NAT, subnets and VPC. Delete each rule
   you created; omit `outpost-allow-operator-iap` if you already removed it for
   startup scripts:

   ```sh
   gcloud compute firewall-rules delete \
     outpost-deny-worker-egress outpost-allow-worker-core \
     outpost-deny-worker-ingress outpost-deny-core-ingress \
     outpost-allow-core-worker outpost-allow-operator-iap
   gcloud compute routers nats delete outpost-core-nat \
     --router=outpost-core-router --region="$region"
   gcloud compute routers delete outpost-core-router --region="$region"
   gcloud compute networks subnets delete outpost-workers outpost-core \
     --region="$region"
   gcloud compute networks delete outpost
   ```

4. If the project exists only for Outpost, delete it. Never run these commands
   against a shared project or a resource you did not create for this
   installation.

Provisioning automation in [roadmap phase 4](../product/roadmap.md#4-make-installation-repeatable)
replaces these steps with previewed, idempotent provisioning and scoped
teardown. Until then, verify the inventory by hand after teardown.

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
- **Manual configuration drift.** Until roadmap phase 4 automates setup,
  firewall, DNS, mount and pin mistakes are possible. The phase 2 cloud canary
  must repeat the live refusal and restart checks after every manual change;
  this repository's offline tests do not prove real VM isolation or live
  wiring.
- **Guest metadata and DNS path.** GCP firewall rules do not filter the
  link-local metadata/DNS address `169.254.169.254`, which is also the default
  resolver on the guest image. Unless the guest configuration points DNS only
  at the core and blocks metadata/link-local traffic, a worker can resolve
  names or read metadata outside the core policy; the phase 2 canary must
  prove this is closed on a real VM.
