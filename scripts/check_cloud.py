"""Owner-run check: prove isolation and restart recovery on real VMs.

--plan      Print resources, limits and cost. Contacts nothing.
--prepare   Create a new project, link billing and check it. Costs nothing.
--live      Check that project again, run the canary, then remove everything.
--teardown  Remove everything a stopped run left. Safe to repeat.

It uses your own gcloud login and creates billable resources only with --live.
"""

import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
from contextlib import contextmanager, suppress
from http.client import HTTPException, HTTPSConnection
from io import BytesIO
from pathlib import Path
from secrets import token_hex
from tarfile import open as open_tar
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from outpost.adapters.compute.gce_live import published_key
from outpost.adapters.compute.ssh import PYTHON, Ssh, SshError
from outpost.features.canary import (
    CAPS,
    abandoned_month,
    assert_private_interface,
    check_core_vm,
    check_inventory,
    check_provider_deletion,
    check_worker_vm,
    console_tail,
    worst_case,
)
from outpost.features.registry import CloudDenied, NetworkPlan
from outpost.kernel.compute import (
    CORE_TAG,
    INSTALLATION_LABEL,
    SESSION_LABEL,
    WORKER_TAG,
    ComputeError,
)
from outpost.kernel.retry import persist

ROOT = Path(__file__).resolve().parents[1]
CORE, BUILDER, DATA = "outpost-core", "outpost-builder", "outpost-core-data"
ACCOUNT, ROLE = "outpost-core", "outpostCore"
# A project's display name survives its deletion and restoration.
READY, USED = "Outpost canary ready", "Outpost canary used"
LOCK_NETWORK = "outpost-canary-lock"
TUNNEL = "roles/iap.tunnelResourceAccessor"
ZONES = ("us-central1-a", "us-central1-b", "us-central1-f")  # Those with T2A.
IAP_RANGE = "35.235.240.0/20"
SERVICES = ("compute", "iam", "iap", "cloudresourcemanager")
# What the core needs to create, inspect and delete worker VMs in this project.
PERMISSIONS = (
    "compute.disks.create",
    "compute.disks.setLabels",
    "compute.images.useReadOnly",
    "compute.instances.create",
    "compute.instances.delete",
    "compute.instances.get",
    "compute.instances.getGuestAttributes",
    "compute.instances.getSerialPortOutput",
    "compute.instances.list",
    "compute.instances.setLabels",
    "compute.instances.setMetadata",
    "compute.instances.setTags",
    "compute.networks.use",
    "compute.subnetworks.use",
    "compute.zoneOperations.get",
)
# An email address or a billing account ID.
_ACCOUNT = re.compile(
    r"[^\s'\"<>\[\]:]+@[^\s'\"<>\[\]]+|\b[0-9A-F]{6}(?:-[0-9A-F]{6}){2}\b"
)


class CloudError(ComputeError):
    """A fixed message, or gcloud's own error without account names."""


class InUse(CloudError):
    """Another run may still be using the project."""


class Interrupted(BaseException):
    """The owner stopped the check."""


def installation(project):
    """The same project always gives the same owner label, so cleanup can resume."""
    return f"canary-{hashlib.sha256(project.encode()).hexdigest()[:10]}"


class Gcloud:
    """Run gcloud for one explicit project. Never use its configured default."""

    def __init__(self, project, run=subprocess.run, pause=sleep, clock=monotonic):
        self.project = project
        self.pause = pause
        self.clock = clock
        self._run = run

    def __call__(self, *args, scoped=True, timeout=600):
        scope = (f"--project={self.project}",) if scoped else ()
        environment = os.environ | {
            "CLOUDSDK_CORE_DISABLE_PROMPTS": "1",
            "CLOUDSDK_CORE_SHOULD_PROMPT_TO_ENABLE_API": "false",
            # By default a list leaves out an unreachable zone and still succeeds.
            "CLOUDSDK_COMPUTE_ALLOW_PARTIAL_ERROR": "false",
        }
        try:
            done = self._run(
                ["gcloud", *args, *scope, "--quiet"],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=environment,
                # Ctrl-C reaches this script, which then cleans up in order.
                start_new_session=True,
            )
        except FileNotFoundError:
            raise CloudError("Install the gcloud CLI") from None
        except subprocess.TimeoutExpired:
            raise CloudError(f"gcloud {' '.join(args[:3])} timed out") from None
        if done.returncode:
            lines = [line for line in done.stderr.splitlines() if line.strip()]
            reason = _ACCOUNT.sub("<account>", " ".join(lines[-3:]))[:400]
            raise CloudError(f"gcloud {' '.join(args[:3])} failed: {reason}")
        return done.stdout

    def read(self, *args, **options):
        return json.loads(self(*args, "--format=json", **options) or "null")

    def retry(self, action, seconds=120):
        """New APIs, accounts and permissions take a while to become visible."""
        return persist(
            action,
            seconds=seconds,
            every=10,
            passing=lambda error: isinstance(error, CloudError),
            clock=self.clock,
            pause=self.pause,
        )


def _base(value):
    return str(value).rsplit("/", 1)[-1]


_RULE_FIELDS = (
    *("network", "direction", "priority", "targetTags", "disabled"),
    *("sourceRanges", "destinationRanges", "allowed", "denied"),
    *("sourceTags", "sourceServiceAccounts", "targetServiceAccounts"),
)


def _rule(options):
    """What the API should return for a rule made with these gcloud options."""
    flags = dict(option.removeprefix("--").split("=", 1) for option in options)
    protocol, _, port = flags["rules"].partition(":")
    traffic = [{"IPProtocol": protocol} | ({"ports": [port]} if port else {})]
    sources, targets = flags.get("source-ranges"), flags.get("destination-ranges")
    return {
        "network": flags["network"],
        "sourceTags": None,
        "sourceServiceAccounts": None,
        "targetServiceAccounts": None,
        "direction": flags["direction"],
        "priority": int(flags["priority"]),
        "targetTags": [flags["target-tags"]],
        "disabled": False,
        "sourceRanges": [sources] if sources else None,
        "destinationRanges": [targets] if targets else None,
        "allowed": traffic if flags["action"] == "ALLOW" else None,
        "denied": traffic if flags["action"] == "DENY" else None,
    }


class Kind:
    """One resource type: how to list it, identify it and delete it."""

    def __init__(self, name, command, *, where="", listing=()):
        self.name = name
        self.command = tuple(command.split())
        self.where = where
        self.listing = listing

    def rows(self, cloud):
        return cloud.read(*self.command, "list", *self.listing) or []

    def key(self, row):
        return row["email"] if self.name == "service account" else _base(row["name"])

    def delete(self, cloud, row):
        place = (f"--{self.where}={_base(row[self.where])}",) if self.where else ()
        cloud(*self.command, "delete", self.key(row), *place)


# In deletion order. Each entry can be deleted once the ones above are gone.
KINDS = (
    Kind("instance", "compute instances", where="zone"),
    Kind("disk", "compute disks", where="zone"),
    Kind("image", "compute images", listing=("--no-standard-images",)),
    Kind("firewall rule", "compute firewall-rules"),
    Kind("router", "compute routers", where="region"),
    Kind("subnet", "compute networks subnets", where="region"),
    Kind("network", "compute networks"),
    Kind("service account", "iam service-accounts"),
    Kind("role", "iam roles"),
)
# Nothing here creates these, so any new one is a failure.
WATCHED = (
    Kind("snapshot", "compute snapshots"),
    Kind("address", "compute addresses"),
    Kind("forwarding rule", "compute forwarding-rules"),
)
KIND = {kind.name: kind for kind in (*KINDS, *WATCHED)}


class Site:
    """Everything this script may create or delete in one project."""

    def __init__(self, cloud, plan):
        self.cloud = cloud
        self.plan = plan
        self.id = installation(plan.project)
        self.mark = f"{INSTALLATION_LABEL}={self.id}"
        self.account = f"{ACCOUNT}@{plan.project}.iam.gserviceaccount.com"
        self.zone = f"--zone={plan.zone}"
        self.made = self.gone = False
        self.run = token_hex(16)  # Tells this run's project and lock from others.
        self.creating = self.reserving = self.has_lock = False
        self.role = None  # Known once it exists.

    def owned(self, row, *, by_description=False):
        """Networks, rules, routers and IAM have no labels, only a description."""
        labels = row.get("labels") or {}
        if by_description:
            return (row.get("description") or "").partition(" run=")[0] == self.mark
        return labels.get(INSTALLATION_LABEL) == self.id

    def owns_resource(self, kind, row):
        return self.owned(
            row, by_description=kind.name not in ("instance", "disk", "image")
        )

    def inventory(self):
        return {
            kind.name: {kind.key(row) for row in kind.rows(self.cloud)}
            for kind in (*KINDS, *WATCHED)
        }

    def acquire(self):
        """GCE allows only one network with this name per project."""
        self.reserving = True
        try:
            self.cloud(
                *("compute", "networks", "create", LOCK_NETWORK),
                *("--subnet-mode=custom", f"--description={self._lock_mark}"),
            )
        except CloudError as error:
            if "already exists" not in str(error):
                raise
            raise InUse(
                f"Network {LOCK_NETWORK} already exists, so another run is active or "
                "was killed. If none is active, use --teardown"
            ) from error
        self.has_lock = True

    @property
    def _lock_mark(self):
        return f"{self.mark} run={self.run}"

    def _lock(self):
        """Return the lock network, whichever run holds it."""
        kind = KIND["network"]
        rows = kind.rows(self.cloud)
        return next((row for row in rows if kind.key(row) == LOCK_NETWORK), None)

    def withdraw(self):
        """A stopped reservation can still complete. Remove it, but only our own."""
        if not self.reserving:
            return
        idle = 0
        for _ in range(12):
            pending = self.pending()  # Before the lookup, which then sees its result.
            if (row := self._lock()) is not None:
                if row.get("description") == self._lock_mark:
                    KIND["network"].delete(self.cloud, row)
                return
            idle = 0 if pending else idle + 1
            if idle == 2:
                return
            self.cloud.pause(5)
        raise CloudError("Google is still creating the lock network")

    def pending(self):
        """Operations that can still create something."""
        found = self.cloud.read(
            "compute", "operations", "list", "--filter=status!=DONE"
        )
        return len(found or [])

    def release(self):
        if self.has_lock:
            lock = self.find("network", LOCK_NETWORK)
            if lock is not None:
                KIND["network"].delete(self.cloud, lock)
            self.has_lock = False

    def find(self, name, key):
        """Return our own resource, or None. Refuse a foreign one with its name."""
        kind = KIND[name]
        for row in self.cloud.retry(lambda: kind.rows(self.cloud), 60):
            if kind.key(row) == key:
                if not self.owns_resource(kind, row):
                    raise CloudError(f"{name} {key} exists but is not Outpost's")
                return row
        return None

    # Setup

    def create(self, billing):
        """Make the project and wait until it is ready to launch in."""
        cloud, project = self.cloud, self.plan.project
        if self._project() is not None:
            raise CloudError(f"Project {project} already exists. Choose a new ID")
        billing = billing or self._only_billing_account()
        self.creating = True
        cloud(
            *("projects", "create", project, f"--name={project}"),
            f"--labels={self.mark},outpost-create-attempt={self.run}",
            scoped=False,
        )
        self.made = True
        print(f"Created project {project}", flush=True)
        link = ("billing", "projects", "link", project, f"--billing-account={billing}")
        cloud.retry(lambda: cloud(*link, scoped=False))
        apis = [f"{name}.googleapis.com" for name in SERVICES]
        cloud.retry(lambda: cloud("services", "enable", *apis))

        # A new project refuses or forgets things at first. One good reply can be luck.
        def settled():
            for _ in range(3):
                self.ready(name=project)
                cloud.pause(10)

        cloud.retry(settled, 600)
        cloud.retry(lambda: self.rename(READY))
        cloud.retry(self.ready)  # The new name can take a while to be listed.

    def ready(self, name=READY):
        """Change nothing. Refuse any project but a new, billed and empty one."""
        project = self.plan.project
        row = self._project()
        if row is None:
            raise CloudError(f"Project {project} is not visible. Run --prepare first")
        if not self.owned(row):
            raise CloudError(
                f"Project {project} lacks the label {self.mark}. This check only uses "
                "a project that it created"
            )
        if row["name"] != name:
            raise CloudError(
                f"Project {project} is not fresh from --prepare. Prepare a new one"
            )
        state = self.cloud.read(
            "billing", "projects", "describe", project, scoped=False
        )
        if not state.get("billingEnabled"):
            raise CloudError(f"Billing is not active for {project}")
        if self.pending():
            raise CloudError(f"Google is still changing {project}")
        inventory = not_default(self.inventory())
        if found := [f"{kind} {n}" for kind in inventory for n in inventory[kind]]:
            raise CloudError(
                f"Project {project} is not empty: {', '.join(sorted(found))}. Another "
                "run may be active. If none is, use --teardown, then prepare a new one"
            )
        return inventory

    def rename(self, name):
        """Mark what may still happen in this project."""
        project = self.plan.project
        self.cloud("projects", "update", project, f"--name={name}", scoped=False)

    def _project(self):
        rows = self.cloud.read(
            *("projects", "list", f"--filter=projectId={self.plan.project}"),
            scoped=False,
        )
        return rows[0] if rows else None

    def abandon_project(self):
        """Setup failed. Remove the project if it exists and is ours."""
        if not self.creating:
            return
        try:
            row = self._describe()
        except CloudError:
            if self.made:
                raise
            return  # The project was never created, or belongs to someone else.
        if self._reserved():
            print(f"Another run uses {self.plan.project}, so it stays", flush=True)
            return
        if (
            self.owned(row)
            and (row.get("labels") or {}).get("outpost-create-attempt") == self.run
        ):
            self.delete_project()

    def _reserved(self):
        """Say whether another run holds the lock."""
        try:
            row = self._lock()
        except CloudError:
            return False  # Without a working network API there is no lock.
        return row is not None and row.get("description") != self._lock_mark

    def _describe(self):
        project = self.plan.project
        return self.cloud.retry(
            lambda: self.cloud.read("projects", "describe", project, scoped=False), 60
        )

    def shut_down(self):
        """Refuse a foreign project. Return whether ours is already deleted."""
        row = self._describe()
        if not self.owned(row):
            raise CloudError(f"Project {self.plan.project} is not Outpost's")
        return row.get("lifecycleState") == "DELETE_REQUESTED"

    def _only_billing_account(self):
        found = self.cloud.read(
            "billing", "accounts", "list", "--filter=open=true", scoped=False
        )
        if len(found) != 1:
            raise CloudError(
                f"Found {len(found)} open billing accounts. Pass --billing-account"
            )
        return _base(found[0]["name"])

    def quota(self):
        region = self.cloud.read("compute", "regions", "describe", self.plan.region)
        quotas = {q["metric"]: q["limit"] - q["usage"] for q in region["quotas"]}
        free = quotas.get("T2A_CPUS", quotas.get("CPUS", 0))
        if free < CAPS.alive:
            raise CloudError(
                f"The project needs {CAPS.alive} free T2A CPUs in {self.plan.region} "
                f"and has {free:.0f}. Request more quota for it in the console"
            )

    def network(self):
        """Create what is missing, in dependency order."""
        plan, about = self.plan, f"--description={self.mark}"
        net, region = f"--network={plan.network}", f"--region={plan.region}"
        router = f"{plan.network}-core-router"
        wanted = [
            (
                "network",
                plan.network,
                ("compute", "networks", "create"),
                ("--subnet-mode=custom", about),
            )
        ]
        for name, cidr, google in (
            (plan.core_subnet, plan.core_cidr, "--enable-private-ip-google-access"),
            (
                plan.worker_subnet,
                plan.worker_cidr,
                "--no-enable-private-ip-google-access",
            ),
        ):
            wanted.append(
                (
                    "subnet",
                    name,
                    ("compute", "networks", "subnets", "create"),
                    (net, region, f"--range={cidr}", google, about),
                )
            )
        wanted += [
            ("firewall rule", name, ("compute", "firewall-rules", "create"), rule)
            for name, rule in self.rules()
        ]
        wanted.append(
            ("router", router, ("compute", "routers", "create"), (net, region, about))
        )
        for kind, name, command, options in wanted:
            if self.find(kind, name) is None:
                self.cloud(*command, name, *options)
        found = self.find("router", router)
        if not found.get("nats"):
            self.cloud(
                *("compute", "routers", "nats", "create", f"{plan.network}-core-nat"),
                *(f"--router={router}", region, "--auto-allocate-nat-external-ips"),
                f"--nat-custom-subnet-ip-ranges={plan.core_subnet}",
            )

    def rules(self):
        plan = self.plan
        core, gateway = f"{plan.core_address}/32", f"tcp:{plan.gateway_port}"

        def rule(name, direction, action, tag, peer, ports, priority):
            side = "destination" if direction == "EGRESS" else "source"
            return (
                f"{plan.network}-{name}",
                (
                    f"--network={plan.network}",
                    f"--direction={direction}",
                    f"--action={action}",
                    f"--target-tags={tag}",
                    f"--{side}-ranges={peer}",
                    f"--rules={ports}",
                    f"--priority={priority}",
                    f"--description={self.mark}",
                ),
            )

        everywhere, workers = "0.0.0.0/0", plan.worker_cidr
        # Refusals first, so that no VM ever runs with only the allowances.
        return (
            rule(
                "deny-worker-egress",
                "EGRESS",
                "DENY",
                WORKER_TAG,
                everywhere,
                "all",
                1000,
            ),
            rule(
                "deny-worker-ingress",
                "INGRESS",
                "DENY",
                WORKER_TAG,
                everywhere,
                "all",
                1000,
            ),
            rule(
                "deny-core-ingress",
                "INGRESS",
                "DENY",
                CORE_TAG,
                everywhere,
                "all",
                1000,
            ),
            rule(
                "allow-worker-core", "EGRESS", "ALLOW", WORKER_TAG, core, gateway, 900
            ),
            rule(
                "allow-core-worker", "INGRESS", "ALLOW", CORE_TAG, workers, gateway, 900
            ),
            rule(
                "allow-core-jump", "INGRESS", "ALLOW", WORKER_TAG, core, "tcp:22", 900
            ),
            rule(
                "allow-operator-iap",
                "INGRESS",
                "ALLOW",
                CORE_TAG,
                IAP_RANGE,
                "tcp:22",
                900,
            ),
        )

    def check_rules(self):
        """A refused probe does not show which rule refused it, so compare them."""
        expected = {name: _rule(options) for name, options in self.rules()}
        actual = {}
        for row in KIND["firewall rule"].rows(self.cloud):
            name = _base(row["name"])
            if name in expected or _base(row["network"]) == self.plan.network:
                actual[name] = {key: row.get(key) for key in _RULE_FIELDS}
                actual[name]["network"] = _base(row["network"])
                actual[name]["disabled"] = bool(row.get("disabled"))
        for name in sorted(expected.keys() | actual.keys()):
            assert actual.get(name) == expected.get(name), (
                f"firewall rule {name} is not as planned"
            )
        print("PASS firewall rules are as planned", flush=True)

    def identity(self):
        """Give the core a role that covers worker VMs and nothing else."""
        cloud, about = self.cloud, f"--description={self.mark}"
        if self.find("service account", self.account) is None:
            cloud("iam", "service-accounts", "create", ACCOUNT, about)
        # Google blocks the ID of a deleted role for weeks, so never reuse one.
        roles = [
            row
            for row in KIND["role"].rows(cloud)
            if self.owned(row, by_description=True)
        ]
        verb, role = "create", f"{ROLE}_{token_hex(4)}"
        if roles:
            verb, role = "update", _base(roles[0]["name"])
        cloud(
            *("iam", "roles", verb, role, "--title=Outpost core", about),
            *(f"--permissions={','.join(PERMISSIONS)}", "--stage=GA"),
        )
        self.role = f"projects/{self.plan.project}/roles/{role}"
        for member, role in self.bindings():
            cloud.retry(
                lambda member=member, role=role: self._bind("add", member, role)
            )

    def bindings(self):
        owner = self.cloud("config", "get-value", "account", scoped=False).strip()
        if not owner:
            raise CloudError("Run gcloud auth login")
        return (
            (f"serviceAccount:{self.account}", self.role),
            (f"user:{owner}", TUNNEL),
        )

    def _tunnel_condition(self):
        return {"title": self.id, "expression": "destination.port == 22"}

    def _bind(self, verb, member, role):
        condition = "None"
        if role == TUNNEL:
            condition = ",".join(
                f"{key}={value}" for key, value in self._tunnel_condition().items()
            )
        self.cloud(
            *("projects", f"{verb}-iam-policy-binding", self.plan.project),
            *(f"--member={member}", f"--role={role}", f"--condition={condition}"),
            scoped=False,
        )

    # Machines

    def machine(self, name, key, seconds, *, user, image, options, metadata=""):
        """Create one capped VM without a public address."""
        rows = KIND["instance"].rows(self.cloud)
        if len(rows) >= CAPS.alive:
            raise CloudError("The canary's VM cap is reached")
        self.cloud(
            *("compute", "instances", "create", name, self.zone),
            f"--machine-type={CAPS.machine_type}",
            *(f"--subnet={self.plan.core_subnet}", "--no-address"),
            *(f"--tags={CORE_TAG}", f"--labels={self.mark}"),
            *(f"--max-run-duration={seconds}s", "--instance-termination-action=DELETE"),
            *("--maintenance-policy=TERMINATE", "--no-restart-on-failure"),
            *(f"--boot-disk-size={CAPS.disk_gb}GB", "--boot-disk-type=pd-balanced"),
            *("--shielded-secure-boot", "--shielded-vtpm"),
            "--shielded-integrity-monitoring",
            "--metadata=enable-guest-attributes=TRUE,enable-oslogin=FALSE,"
            f"block-project-ssh-keys=TRUE,{user}={key}{metadata}",
            *(*image, *options),
        )
        self.cloud(
            *("compute", "disks", "add-labels", name, self.zone),
            f"--labels={self.mark}",
        )

    def build(self, name, key, prepare):
        """Make the shared VM image once per commit."""
        if self.find("image", name) is not None:
            print(f"Using image {name}", flush=True)
            return
        self.machine(
            BUILDER,
            f"build:{key} build",
            CAPS.builder_seconds,
            user="ssh-keys",
            image=(
                "--image-family=ubuntu-2404-lts-arm64",
                "--image-project=ubuntu-os-cloud",
            ),
            options=("--no-service-account", "--no-scopes"),
        )
        prepare()
        deadline = self.cloud.clock() + 300
        while (row := self.find("instance", BUILDER)) is None or (
            row["status"] != "TERMINATED"
        ):
            if row is None or self.cloud.clock() >= deadline:
                raise CloudError("The image builder did not stop")
            self.cloud.pause(5)
        self.cloud(
            *("compute", "images", "create", name, f"--source-disk={BUILDER}"),
            *(f"--source-disk-zone={self.plan.zone}", f"--labels={self.mark}"),
        )
        self.cloud("compute", "instances", "delete", BUILDER, self.zone)

    def core(self, image, key):
        self.cloud(
            *("compute", "disks", "create", DATA, self.zone),
            *(f"--size={CAPS.data_gb}GB", "--type=pd-balanced"),
            f"--labels={self.mark}",
        )
        self.machine(
            CORE,
            key,
            CAPS.core_seconds,
            user="outpost-ssh-key",
            metadata=",outpost-role=core",
            image=(f"--image={image}",),
            options=(
                f"--private-network-ip={self.plan.core_address}",
                f"--disk=name={DATA},device-name={DATA},mode=rw,boot=no,auto-delete=yes",
                f"--service-account={self.account}",
                "--scopes=https://www.googleapis.com/auth/compute",
            ),
        )
        check_core_vm(self.find("instance", CORE))
        print("PASS core VM: private, provider deadline", flush=True)

    def host_key(self, name):
        return published_key(
            self.cloud.read(
                *("compute", "instances", "get-guest-attributes", name, self.zone),
                "--query-path=hostkeys/",
            )
            or []
        )

    def public_checks(self):
        """No address outside the project's own ranges may lead to a VM."""
        vms, addresses, forwards = (
            self.cloud.retry(lambda kind=kind: kind.rows(self.cloud), 60)
            for kind in (*(KIND["instance"], KIND["address"], KIND["forwarding rule"]),)
        )
        for row in vms:
            for interface in row["networkInterfaces"]:
                assert_private_interface(interface)
        assert not forwards, "a forwarding rule exists"
        for row in addresses:
            assert row.get("purpose") == "NAT_AUTO", "a public address is reserved"
        print("PASS no public address or forwarding rule leads to a VM", flush=True)

    def consoles(self):
        """Show why a VM did not start. Cleanup must follow whatever happens here."""
        try:
            rows = KIND["instance"].rows(self.cloud)
        except CloudError as error:
            print(f"No console output: {error}")
            return
        for row in rows:
            if not self.owned(row):
                continue
            name = _base(row["name"])
            try:
                text = self.cloud(
                    *("compute", "instances", "get-serial-port-output", name),
                    f"--zone={_base(row['zone'])}",
                    timeout=60,
                )
                print(_ACCOUNT.sub("<account>", console_tail(name, text)))
            except CloudError as error:
                print(f"No console output for {name}: {error}")

    def provider_deletion(self, name, seconds):
        """Remove the core, then wait for the provider's own deadline."""
        row = self.find("instance", name)
        assert row is not None, "the worker VM is already gone"
        check_worker_vm(row, seconds)
        self.cloud("compute", "instances", "delete", CORE, self.zone)
        assert self.find("instance", CORE) is None
        row = self.find("instance", name)
        assert row is not None and row["status"] == "RUNNING", (
            "the worker VM ended before the core was gone"
        )
        print("Core deleted. Waiting for the provider to delete the worker", flush=True)
        deadline = self.cloud.clock() + seconds + 300
        while self.find("instance", name) is not None:
            assert self.cloud.clock() < deadline, "the provider deadline did not work"
            self.cloud.pause(10)
        operations = self.cloud.retry(
            lambda: self.cloud.read(
                *("compute", "operations", "list", f"--filter=targetLink~/{name}$")
            )
        )
        check_provider_deletion([row["operationType"] for row in operations])

    # Teardown

    def teardown(self):
        """Delete only marked resources, again until two listings stay empty."""
        failures, empty = [], 0
        for _ in range(12):
            found = 0
            bindings_left = True
            for kind in KINDS:
                try:
                    if kind.name == "service account":
                        pending = self._unbind(failures)
                        found += pending
                        bindings_left = bool(pending)
                    if kind.name in ("service account", "role") and bindings_left:
                        continue
                    found += self._delete_owned(kind, failures)
                except CloudError as error:
                    # An unread list may hide something, so this round is not empty.
                    found += 1
                    failures.append(str(error))
            try:
                found += self.pending()
            except CloudError as error:
                found += 1
                failures.append(str(error))
            empty = 0 if found else empty + 1
            if empty == 2:
                return
            self.cloud.pause(10)
        raise CloudError(f"Cleanup is incomplete. {'. '.join(failures[-3:])}")

    def check_empty(self, before):
        """A released address can stay listed for a short time."""
        deadline = self.cloud.clock() + 120
        while True:
            after = not_default(self.cloud.retry(self.inventory))
            if self.has_lock:
                after.get("network", set()).discard(LOCK_NETWORK)
                if not after.get("network"):
                    after.pop("network", None)
            try:
                check_inventory(before, after)
                return
            except AssertionError:
                if self.cloud.clock() >= deadline:
                    raise
                self.cloud.pause(10)

    def _delete_owned(self, kind, failures):
        rows = [
            row
            for row in kind.rows(self.cloud)
            if self.owns_resource(kind, row)
            and not (
                self.has_lock
                and kind.name == "network"
                and kind.key(row) == LOCK_NETWORK
            )
        ]
        # The core goes first, since it can still create workers.
        rows.sort(key=lambda row: SESSION_LABEL in (row.get("labels") or {}))
        for row in rows:
            print(f"Deleting {kind.name} {kind.key(row)}", flush=True)
            try:
                kind.delete(self.cloud, row)
            except CloudError as error:
                failures.append(str(error))
        return len(rows)

    def _unbind(self, failures):
        policy = self.cloud.read(
            "projects", "get-iam-policy", self.plan.project, scoped=False
        )
        roles = {
            row["name"]
            for row in KIND["role"].rows(self.cloud)
            if self.owned(row, by_description=True)
        }
        # Setup may have run under another login than this cleanup.
        ours = set()
        for binding in policy.get("bindings", []):
            role, condition = binding["role"], binding.get("condition")
            for member in binding["members"]:
                if (
                    role == TUNNEL
                    and member.startswith("user:")
                    and condition == self._tunnel_condition()
                ):
                    ours.add((member, role))
                if (
                    role in roles
                    and member == f"serviceAccount:{self.account}"
                    and condition is None
                ):
                    ours.add((member, role))
        for member, role in sorted(ours):
            try:
                self._bind("remove", member, role)
            except CloudError as error:
                failures.append(str(error))
        return len(ours)

    def delete_project(self):
        project = self.plan.project

        def delete():
            # The reply to an earlier attempt can be lost.
            if not self.shut_down():
                with suppress(CloudError):  # The deletion matters more than the mark.
                    self.rename(USED)
                self.cloud("projects", "delete", project, scoped=False)

        self.shut_down()  # Refuse a foreign project at once.
        self.cloud.retry(delete, 60)
        self.gone = True
        print(f"PASS project {project} shut down. Google keeps it for 30 days")


def not_default(inventory):
    """Google adds a default network and accounts to a new project by itself."""

    def ours(name):
        return (
            name != "default"
            and not name.startswith("default-")
            and not name.endswith("-compute@developer.gserviceaccount.com")
        )

    return {kind: {n for n in names if ours(n)} for kind, names in inventory.items()}


class Shell:
    """SSH to the builder and core through Identity-Aware Proxy."""

    def __init__(self, site, folder, run=subprocess.run, popen=subprocess.Popen):
        self._site = site
        self._folder = folder
        self._run = run
        self._popen = popen

    def key(self):
        path = self._folder / "id"
        command = ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)]
        self._run(command, check=True)
        return " ".join(path.with_suffix(".pub").read_text().split()[:2])

    def _ssh(self, user):
        plan = self._site.plan
        proxy = (
            "ProxyCommand=gcloud compute start-iap-tunnel %h 22 --listen-on-stdin "
            f"--project={plan.project} --zone={plan.zone} --verbosity=error"
        )
        return Ssh(
            self._folder / "id",
            self._folder / "hosts",
            self._site.host_key,
            user=user,
            options=(proxy,),
        )

    def prepare(self, archive):
        """Copy the committed source and build the image from it."""
        ssh = self._ssh("build")
        ssh.connect(BUILDER, BUILDER, seconds=420)

        def copy(data, target):  # Each call opens a new tunnel, which can be slow.
            persist(
                lambda: ssh.run(
                    BUILDER, BUILDER, f"cat > {target}", data=data, timeout=300
                ),
                seconds=60,
                every=5,
                passing=lambda error: isinstance(error, SshError),
                clock=self._site.cloud.clock,
                pause=self._site.cloud.pause,
            )

        copy(archive, "/tmp/outpost.tar")
        with open_tar(fileobj=BytesIO(archive), mode="r:") as source_tar:
            with source_tar.extractfile("scripts/cloud_image.sh") as script_file:
                script = script_file.read()
        # The build must not share its script's stdin with apt and docker.
        copy(script, "/tmp/cloud_image.sh")
        done = self._run(
            ssh.command(BUILDER, BUILDER, "sudo sh /tmp/cloud_image.sh"),
            stdin=subprocess.DEVNULL,
            timeout=2400,
            start_new_session=True,
        )
        if done.returncode:
            raise CloudError("The image build failed. See its output above")

    def host(self, config, events):
        """Run the scenarios on the core VM and answer its events."""
        ssh = self._ssh("outpost")
        ssh.connect(CORE, CORE, seconds=420)
        script = "/opt/outpost/scripts/cloud_host.py"
        last = None
        with self._popen(
            ssh.command(CORE, CORE, PYTHON, "-u", script),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        ) as process:
            try:
                process.stdin.write(json.dumps(config) + "\n")
                process.stdin.flush()
                for line in process.stdout:
                    if not line.startswith("@"):
                        print(line, end="", flush=True)
                        continue
                    last = json.loads(line[1:])
                    if "tailnet" in last:
                        process.stdin.write(json.dumps(events(last)) + "\n")
                        process.stdin.flush()
            except BaseException:
                process.kill()
                raise
        if process.returncode or last is None or "deadline" not in last:
            raise CloudError(
                "The scenarios on the core VM failed. See the output above"
            )
        return last["deadline"], last["seconds"]


def tailnet(event, connect=HTTPSConnection, pause=sleep):
    """Use the owner's own tailnet login, which this script never sees."""

    def status(path, bearer):
        client = connect(event["tailnet"], timeout=60)
        headers = {"Authorization": f"Bearer {event['owner']}"} if bearer else {}
        try:
            client.request("GET", path, headers=headers)
            reply = client.getresponse()
            body = reply.read()
        finally:
            client.close()
        if reply.status == 200 and path.endswith("/access/session"):
            assert json.loads(body) == {"session": event["session"]}
        return reply.status

    for _ in range(12):  # The first request waits for a certificate.
        try:
            status("/tasks/1", False)
            break
        except (OSError, HTTPException):
            pause(5)
    try:
        return {
            "tailnet_owner": status("/tasks/1", True),
            "tailnet_identity": status("/tasks/1/access/session", True),
            "tailnet_no_bearer": status("/tasks/1", False),
        }
    except (OSError, HTTPException) as error:
        print(f"This computer cannot reach the tailnet: {type(error).__name__}")
        return {}


def source():
    """Only committed files reach the image, so the result names one commit."""

    def git(*args):
        command = ["git", "-C", str(ROOT), *args]
        return subprocess.run(command, check=True, capture_output=True).stdout

    if git("status", "--porcelain"):
        raise CloudError("Commit your changes first. The image is built from HEAD")
    commit = git("rev-parse", "HEAD").decode().strip()
    return commit, git("archive", "--format=tar", "HEAD")


def show_plan(site, out=print):
    out(f"Project {site.plan.project}, region {site.plan.region}, label {site.mark}")
    out(
        f"Limits: {CAPS.alive} VMs at once, {CAPS.workers + 2} in total, all "
        f"{CAPS.machine_type}. Google deletes the core after "
        f"{CAPS.core_seconds // 60} minutes, the builder after "
        f"{CAPS.builder_seconds // 60} and each worker after "
        f"{CAPS.worker_seconds // 60}"
    )
    out("Creates: APIs " + ", ".join(SERVICES))
    out("  network outpost, 2 subnets, 1 router with NAT, 7 firewall rules")
    out("  empty network outpost-canary-lock, which bars a second run")
    out(f"  service account {ACCOUNT}, custom role {ROLE}, 2 project role bindings")
    out("  1 image, 1 data disk, the builder, the core and one VM per session")
    out("Traffic and cleanup time can raise the actual cost.")
    for title, costs in (
        ("Estimated cost for one run", worst_case()),
        ("Per month if nothing is ever cleaned up", abandoned_month()),
    ):
        out(f"\n{title}, USD:")
        for cost in costs:
            out(
                f"  {cost.dollars:6.2f}  {cost.item}: {cost.quantity:g} {cost.unit} "
                f"at {cost.price:g} ({cost.source})"
            )
        out(f"  {sum(cost.dollars for cost in costs):6.2f}  Total")


def prepare(site, billing):
    """Make a project to launch in. Remove it again if it does not become ready."""
    try:
        site.create(billing)
    except BaseException:
        with uninterrupted():
            site.abandon_project()
        raise
    site.cloud.retry(site.quota)  # Keep the project, so that quota can be requested.


def live(site, args, shell, packed, notify=print):
    """Set up, run and always clean up. Return only if every check passed."""
    commit, archive = packed
    before = site.ready()  # A refusal leaves the project as it was.
    site.quota()
    try:
        site.acquire()
    except InUse:  # The project belongs to a competing run. Leave it alone.
        raise
    except BaseException:
        with uninterrupted():
            try:
                site.withdraw()
            except CloudError as error:
                notify(f"{error}. Run --teardown for {site.plan.project}")
        raise
    failure = None
    try:
        site.rename(USED)
        notify("Creating the network and the core's identity")
        site.network()
        site.check_rules()
        site.identity()
        key = shell.key()
        image = f"outpost-{commit[:12]}"
        notify("Building the image. This takes about ten minutes")
        site.build(image, key, lambda: shell.prepare(archive))
        site.core(image, key)
        site.public_checks()
        config = {
            "installation": site.id,
            "project": site.plan.project,
            "zone": site.plan.zone,
            "image": image,
            "owner_login": args.owner_login or "owner@example.org",
            "tailnet_key": args.tailnet_key,
        }
        name, seconds = shell.host(config, tailnet)
        site.public_checks()
        site.provider_deletion(name, seconds)
    except BaseException as error:
        failure = error
        with uninterrupted():
            notify(f"Stopped: {explain(error)}")
            if not isinstance(error, Interrupted):
                site.consoles()
    finally:
        finish(site, before, args.delete_project, failure)
    if failure is not None:
        raise failure


def finish(site, before, delete_project, failure=None):
    """Clean up completely, then compare the inventories."""
    try:
        with uninterrupted():
            try:
                site.teardown()
                if before is not None:
                    site.check_empty(before)
                if not delete_project:
                    site.release()
            finally:
                # This also ends the bill for anything that could not be deleted.
                if delete_project:
                    site.delete_project()
    except (CloudError, AssertionError) as error:
        if before is None and delete_project and site.gone:
            return  # A half-made project can refuse the listings above.
        raise CloudError(
            f"{explain(error)}. Run --teardown for {site.plan.project} again"
        ) from failure


class Quiet:
    """Write to a stream that may be gone, as after a closed pipe."""

    def __init__(self, stream):
        self._stream = stream

    def write(self, text):
        with suppress(OSError, ValueError):
            self._stream.write(text)

    def flush(self):
        with suppress(OSError, ValueError):
            self._stream.flush()


@contextmanager
def uninterrupted():
    """Neither a signal nor a closed terminal may cut a cleanup short."""
    handlers = {number: signal.signal(number, _busy) for number in SIGNALS}
    streams = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = map(Quiet, streams)
    try:
        yield
    finally:
        sys.stdout, sys.stderr = streams
        for number, handler in handlers.items():
            signal.signal(number, handler)


SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


def _busy(number, frame):
    print("Cleanup is running. Please wait", file=Quiet(sys.stderr), flush=True)


def _interrupt(number, frame):
    for each in SIGNALS:  # A second Ctrl-C must not skip the cleanup.
        signal.signal(each, _busy)
    raise Interrupted("Stopped by signal")


def explain(error):
    if isinstance(error, (ComputeError, AssertionError, Interrupted, CloudDenied)):
        return _ACCOUNT.sub("<account>", str(error)) or type(error).__name__
    return type(error).__name__


def options(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true", help="print cost and resources")
    mode.add_argument("--prepare", action="store_true", help="make a new project")
    mode.add_argument("--live", action="store_true", help="approve billable resources")
    mode.add_argument("--teardown", action="store_true", help="remove what is left")
    parser.add_argument("--project", required=True, help="dedicated project ID")
    parser.add_argument(
        *("--zone",), choices=ZONES, default=ZONES[0], help="if one has no capacity"
    )
    parser.add_argument("--billing-account", help="needed if you have several")
    parser.add_argument(
        "--delete-project", action="store_true", help="shut the project down at the end"
    )
    parser.add_argument("--owner-login", help="your Tailscale login name")
    parser.add_argument("--tailnet-key-file", type=Path, help="a one-time auth key")
    parser.add_argument(
        "--skip-tailnet", action="store_true", help="leave the Tailscale route unproven"
    )
    args = parser.parse_args(argv)
    if args.billing_account and not args.prepare:
        parser.error("--billing-account needs --prepare")
    if args.delete_project and not (args.live or args.teardown):
        parser.error("--delete-project needs --live or --teardown")
    args.tailnet_key = ""
    if args.live:
        if args.skip_tailnet == bool(args.tailnet_key_file):
            parser.error("choose --tailnet-key-file or --skip-tailnet")
        if args.tailnet_key_file:
            if not args.owner_login:
                parser.error("--tailnet-key-file needs --owner-login")
            args.tailnet_key = args.tailnet_key_file.read_text().strip()
            if not args.tailnet_key:
                parser.error("--tailnet-key-file is empty")
    return args


def main(argv=None):
    if not __debug__:
        sys.exit("FAIL the canary requires Python assertions")
    args = options(argv)
    try:
        site = Site(Gcloud(args.project), NetworkPlan(args.project, zone=args.zone))
        if args.plan:
            show_plan(site)
            return
        for number in SIGNALS:
            signal.signal(number, _interrupt)
        if args.prepare:
            prepare(site, args.billing_account)
            print(f"PASS project {args.project} is new, billed, empty and has quota")
            return
        if args.teardown:
            if site.shut_down():
                print(f"PASS project {args.project} is already shut down")
                return
            finish(site, None, args.delete_project)
            print("PASS nothing of this installation is left")
            return
        packed = source()
        show_plan(site)
        with TemporaryDirectory() as folder:
            live(site, args, Shell(site, Path(folder)), packed)
    except (Exception, KeyboardInterrupt, Interrupted) as error:
        sys.exit(f"FAIL {explain(error)}")
    gap = (
        " The Tailscale route was skipped and is unproven" if args.skip_tailnet else ""
    )
    print(f"PASS cloud canary at {packed[0]}.{gap}")


if __name__ == "__main__":
    main()
