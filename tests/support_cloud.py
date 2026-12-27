"""An in-memory gcloud with the resources and refusals the cloud canary meets."""

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from support import Clock

OWNER = "person@example.com"
BILLING = "billingAccounts/AAAAAA-BBBBBB-CCCCCC"
GROUPS: dict[tuple[str, ...], str] = {
    ("compute", "instances"): "instance",
    ("compute", "disks"): "disk",
    ("compute", "images"): "image",
    ("compute", "firewall-rules"): "firewall rule",
    ("compute", "routers"): "router",
    ("compute", "networks"): "network",
    ("compute", "snapshots"): "snapshot",
    ("compute", "addresses"): "address",
    ("compute", "forwarding-rules"): "forwarding rule",
    ("compute", "networks", "subnets"): "subnet",
    ("compute", "routers", "nats"): "nat",
    ("iam", "service-accounts"): "service account",
    ("iam", "roles"): "role",
    ("projects",): "project",
    ("billing", "projects"): "billing",
    ("billing", "accounts"): "account",
    ("services",): "service",
    ("compute", "regions"): "region",
    ("compute", "operations"): "operation",
    ("config",): "config",
}

type Row = dict[str, Any]


class Refused(Exception):
    """gcloud exits with this message on stderr."""


def labels(text: str) -> dict[str, str]:
    return dict(part.split("=", 1) for part in text.split(",") if part)


def network(row: Row) -> str:
    named = row.get("network") or row.get("flags", {}).get("network", "")
    return str(named).rsplit("/", 1)[-1]


@dataclass
class CloudDouble:
    project: str
    clock: Clock = field(default_factory=Clock)
    rows: dict[str, dict[str, Row]] = field(
        default_factory=lambda: {kind: {} for kind in GROUPS.values()}
    )
    bindings: set[tuple[str, str, str]] = field(
        default_factory=set[tuple[str, str, str]]
    )
    billed: bool = False
    unbilled: tuple[tuple[float, float], ...] = ()  # When a link is not visible.
    enabled: bool = False
    t2a: int = 8
    calls: list[list[str]] = field(default_factory=list[list[str]])
    fail: dict[str, str] = field(default_factory=dict[str, str])
    unreachable: set[str] = field(default_factory=set[str])  # Kinds in a zone outage.
    recover: float = float("inf")  # When the failures above end.
    released: float = float("inf")  # When the router's address disappears.
    hook: Callable[[str], None] = lambda _: None
    late_lock: tuple[float, Row] | None = None  # A creation that Google still runs.
    late: list[tuple[float, str, Row]] = field(
        default_factory=list[tuple[float, str, Row]]
    )

    def pause(self, seconds: float) -> None:
        self.clock.now += seconds

    def __call__(
        self, command: list[str], **options: Any
    ) -> subprocess.CompletedProcess[str]:
        assert command[0] == "gcloud" and command[-1] == "--quiet"
        assert options["env"]["CLOUDSDK_CORE_DISABLE_PROMPTS"] == "1"
        self.calls.append(command)
        words = [word for word in command[1:] if not word.startswith("--")]
        flags = {
            name: value
            for name, _, value in (
                word[2:].partition("=") for word in command[1:] if word.startswith("--")
            )
        }
        size = next(n for n in (3, 2, 1) if tuple(words[:n]) in GROUPS)
        kind, verb = GROUPS[tuple(words[:size])], words[size]
        self.expire()
        if self.clock.now >= self.recover:
            self.fail.clear()
        try:
            for pattern, message in self.fail.items():
                if pattern in " ".join(words):
                    raise Refused(message)
            if kind not in ("project", "billing", "account", "config"):
                assert flags["project"] == self.project
                if kind != "service" and not (self.enabled and self.active()):
                    raise Refused("API has not been used in project before")
            if verb == "list" and kind in self.unreachable:
                # By default gcloud leaves these out, warns and still exits with 0.
                if (
                    options["env"].get("CLOUDSDK_COMPUTE_ALLOW_PARTIAL_ERROR")
                    == "false"
                ):
                    raise Refused("zone unreachable")
                return subprocess.CompletedProcess(command, 0, "[]", "WARNING: partial")
            value = self.act(kind, verb, words[size + 1 :], flags)
            self.hook(" ".join(words))
        except Refused as error:
            return subprocess.CompletedProcess(command, 1, "", f"ERROR: {error}")
        text = value if isinstance(value, str) else json.dumps(value)
        return subprocess.CompletedProcess(command, 0, text, "")

    def active(self) -> bool:
        row = self.rows["project"].get(self.project)
        return row is not None and row.get("lifecycleState") != "DELETE_REQUESTED"

    def expire(self) -> None:
        """Google removes a VM at its own deadline."""
        if self.clock.now >= self.released:
            self.rows["address"].clear()
        if self.late_lock is not None and self.clock.now >= self.late_lock[0]:
            self.rows["network"]["outpost-canary-lock"] = self.late_lock[1]
            self.late_lock = None
        for due, name, row in list(self.late):
            if self.clock.now >= due:
                self.late.remove((due, name, row))
                self.rows["instance"][name] = row
        for name, row in list(self.rows["instance"].items()):
            if self.clock.now >= row["due"]:
                self.remove("instance", name)
                self.operate("compute.instances.deferredDelete", name)

    def operate(self, kind: str, name: str) -> None:
        number = str(len(self.rows["operation"]))
        self.rows["operation"][number] = {"operationType": kind, "target": name}

    def remove(self, kind: str, name: str) -> None:
        row = self.rows[kind].pop(name)
        for disk in row.get("disks", ()):
            self.rows["disk"].pop(disk, None)

    def act(self, kind: str, verb: str, names: list[str], flags: dict[str, str]) -> Any:
        method: Callable[..., Any] | None = getattr(
            self, f"_{kind}_{verb}".replace(" ", "_").replace("-", "_"), None
        )
        if method is not None:
            return method(names, flags)
        if verb == "list":
            return [row for row in self.rows[kind].values() if not row.get("deleted")]
        if verb == "create":
            return self.create(kind, names[0], flags)
        assert verb == "delete", (kind, verb)
        return self.delete(kind, names[0])

    def create(self, kind: str, name: str, flags: dict[str, str], **more: Any) -> str:
        if name in self.rows[kind]:
            raise Refused(f"{name} already exists")
        self.rows[kind][name] = {
            "name": f"projects/p/{name}",
            "labels": labels(flags.get("labels", "")),
            "description": flags.get("description", ""),
            "flags": flags,
            "region": f"https://google/regions/{flags.get('region')}",
            "zone": f"https://google/zones/{flags.get('zone')}",
        } | more
        return ""

    def delete(self, kind: str, name: str) -> str:
        if name not in self.rows[kind]:
            raise Refused(f"{name} was not found")
        blockers = {
            "network": ("subnet", "router", "firewall rule"),
            "subnet": ("instance", "router"),
        }
        for blocker in blockers.get(kind, ()):
            users = self.rows[blocker].values()
            if kind == "network":  # An empty network can go while others are used.
                users = [row for row in users if network(row) == name]
            if users:
                raise Refused(f"{name} is used by a {blocker}")
        self.remove(kind, name)
        if kind == "instance":
            self.operate("delete", name)
        return ""

    def _firewall_rule_create(self, names: list[str], flags: dict[str, str]) -> str:
        protocol, _, port = flags["rules"].partition(":")
        rule: Row = {"IPProtocol": protocol} | ({"ports": [port]} if port else {})
        side = "destination" if flags["direction"] == "EGRESS" else "source"
        return self.create(
            "firewall rule",
            names[0],
            flags,
            network=f"https://google/networks/{flags['network']}",
            direction=flags["direction"],
            priority=int(flags["priority"]),
            targetTags=[flags["target-tags"]],
            **{
                f"{side}Ranges": [flags[f"{side}-ranges"]],
                "allowed" if flags["action"] == "ALLOW" else "denied": [rule],
            },
        )

    # Exceptions to the plain list, create and delete above

    def _config_get_value(self, names: list[str], flags: dict[str, str]) -> str:
        return f"{OWNER}\n"

    def _project_list(self, names: list[str], flags: dict[str, str]) -> list[Row]:
        wanted = flags["filter"].removeprefix("projectId=")
        assert wanted == self.project
        return [self.rows["project"][wanted]] if self.active() else []

    def _project_create(self, names: list[str], flags: dict[str, str]) -> str:
        self.create("project", names[0], flags)
        return self._project_update(names, flags)

    def _project_update(self, names: list[str], flags: dict[str, str]) -> str:
        self.rows["project"][names[0]]["name"] = flags["name"]
        return ""

    def _project_delete(self, names: list[str], flags: dict[str, str]) -> str:
        if not self.active():
            raise Refused("project is not active")
        self.rows["project"][names[0]]["lifecycleState"] = "DELETE_REQUESTED"
        return ""

    def _project_describe(self, names: list[str], flags: dict[str, str]) -> Row:
        if names[0] not in self.rows["project"]:
            raise Refused("project not found")
        return self.rows["project"][names[0]]

    def _project_get_iam_policy(self, names: list[str], flags: dict[str, str]) -> Row:
        return {
            "bindings": [
                {"members": [member], "role": role}
                | (
                    {
                        "condition": dict(
                            entry.split("=", 1) for entry in condition.split(",")
                        )
                    }
                    if condition != "None"
                    else {}
                )
                for member, role, condition in self.bindings
            ]
        }

    def _project_add_iam_policy_binding(
        self, names: list[str], flags: dict[str, str]
    ) -> str:
        self.bindings.add((flags["member"], flags["role"], flags["condition"]))
        return ""

    def _project_remove_iam_policy_binding(
        self, names: list[str], flags: dict[str, str]
    ) -> str:
        self.bindings.remove((flags["member"], flags["role"], flags["condition"]))
        return ""

    def _account_list(self, names: list[str], flags: dict[str, str]) -> list[Row]:
        assert flags["filter"] == "open=true"
        return list(self.rows["account"].values())

    def _billing_describe(self, names: list[str], flags: dict[str, str]) -> Row:
        hidden = any(start <= self.clock.now < end for start, end in self.unbilled)
        return {"billingEnabled": self.billed and not hidden}

    def _billing_link(self, names: list[str], flags: dict[str, str]) -> str:
        self.billed = True
        return ""

    def _service_enable(self, names: list[str], flags: dict[str, str]) -> str:
        self.enabled = True
        self.rows["network"].setdefault("default", {"name": "default"})
        return ""

    def _region_describe(self, names: list[str], flags: dict[str, str]) -> Row:
        return {"quotas": [{"metric": "T2A_CPUS", "limit": self.t2a, "usage": 0}]}

    def _instance_get_serial_port_output(
        self, names: list[str], flags: dict[str, str]
    ) -> str:
        return f"boot\nGuest setup failed on {names[0]} for {OWNER}\n"

    def _operation_list(self, names: list[str], flags: dict[str, str]) -> list[Row]:
        if flags["filter"] == "status!=DONE":
            running = len(self.late) + (self.late_lock is not None)
            return [{"status": "RUNNING", "operationType": "insert"}] * running
        name = flags["filter"].rsplit("/", 1)[1].removesuffix("$")
        rows = self.rows["operation"].values()
        return [row for row in rows if row["target"] == name]

    def _service_account_create(self, names: list[str], flags: dict[str, str]) -> str:
        email = f"{names[0]}@{self.project}.iam.gserviceaccount.com"
        return self.create("service account", email, flags, email=email)

    def _role_create(self, names: list[str], flags: dict[str, str]) -> str:
        self.create("role", names[0], flags)
        self.rows["role"][names[0]]["name"] = (
            f"projects/{self.project}/roles/{names[0]}"
        )
        return ""

    def _role_list(self, names: list[str], flags: dict[str, str]) -> list[Row]:
        rows = self.rows["role"].values()
        return [r for r in rows if "show-deleted" in flags or not r.get("deleted")]

    def _role_delete(self, names: list[str], flags: dict[str, str]) -> str:
        self.rows["role"][names[0]]["deleted"] = True
        return ""

    def _role_update(self, names: list[str], flags: dict[str, str]) -> str:
        assert not self.rows["role"][names[0]].get("deleted")
        return ""

    def _nat_create(self, names: list[str], flags: dict[str, str]) -> str:
        self.rows["router"][flags["router"]]["nats"] = [{"name": names[0]}]
        return ""

    def _disk_add_labels(self, names: list[str], flags: dict[str, str]) -> str:
        self.rows["disk"][names[0]]["labels"] |= labels(flags["labels"])
        return ""

    def _instance_create(self, names: list[str], flags: dict[str, str]) -> str:
        (name,) = names
        seconds = flags["max-run-duration"].removesuffix("s")
        interface = {"networkIP": "10.42.0.2"}
        if "no-address" not in flags:
            interface["accessConfigs"] = "public"
        attached = labels(flags.get("disk", "")).get("name")
        self.create("disk", name, {"zone": flags["zone"]})
        return self.create(
            "instance",
            name,
            flags,
            due=self.clock.now + int(seconds),
            status="RUNNING",
            disks=[name, *([attached] if attached else [])],
            scheduling={
                "maxRunDuration": {"seconds": seconds},
                "instanceTerminationAction": flags["instance-termination-action"],
                "automaticRestart": "no-restart-on-failure" not in flags,
            },
            machineType=f"zones/z/machineTypes/{flags['machine-type']}",
            tags={"items": [flags["tags"]]},
            serviceAccounts=[flags["service-account"]]
            if "service-account" in flags
            else [],
            networkInterfaces=[interface],
        )
