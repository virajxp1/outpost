"""Prepare an Outpost VM at boot, before its SSH server starts.

The image orders the SSH server after this unit, so a failure here leaves the
VM unreachable and the core deletes it. A worker VM loses DNS and the metadata
server before anything from a session runs. VPC firewall rules cannot block
either one.
"""

import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from shutil import chown

from outpost.adapters import metadata
from outpost.adapters.metadata import patient
from outpost.kernel.compute import is_private_address
from outpost.kernel.validation import SSH_KEY
from outpost.worker.start import RUN

USER = "outpost"
DATA = Path("/var/lib/outpost")
# Keep only the DHCP lease renewal, without which the VM loses its address.
LOCKDOWN = f"""
table inet outpost
delete table inet outpost
table inet outpost {{
  chain output {{
    type filter hook output priority -10; policy accept;
    meta skuid "systemd-network" ip daddr {metadata.ADDRESS} udp dport 67 accept
    ip daddr 169.254.0.0/16 drop
    meta nfproto ipv6 oifname != "lo" drop
  }}
  chain forward {{
    type filter hook forward priority -10; policy accept;
    ip daddr 169.254.0.0/16 drop
  }}
}}
"""
type Run = Callable[..., str]


def run(*command: str, data: str = "") -> str:
    return subprocess.run(
        command, input=data, capture_output=True, check=True, text=True, timeout=120
    ).stdout


def attribute(name: str) -> str:
    return patient()(f"attributes/{name}").decode().strip()


def accept_core(key: str, etc: Path = Path("/etc/ssh")) -> None:
    """Let only the configured key in, for the one Outpost user."""
    if SSH_KEY.fullmatch(key) is None:
        raise ValueError("invalid core SSH key")
    path = etc / "outpost_authorized_keys"
    path.write_text(f"restrict {key}\n")
    path.chmod(0o644)


def publish_host_key(
    execute: Run = run,
    etc: Path = Path("/etc/ssh"),
    put: Callable[..., bytes] = patient(),  # noqa: B008
) -> None:
    """Create this VM's own host key. The image contains none."""
    path = etc / "ssh_host_ed25519_key"
    if not path.exists():
        execute("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path))
    kind, encoded = path.with_name(f"{path.name}.pub").read_text().split()[:2]
    put(f"guest-attributes/hostkeys/{kind}", method="PUT", body=encoded.encode())


def lock_down(core: str, execute: Run = run, etc: Path = Path("/etc")) -> None:
    if not is_private_address(core, allow_loopback=False):
        raise ValueError("invalid core address")
    execute("systemctl", "disable", "--now", "systemd-resolved.service")
    resolver = etc / "resolv.conf"
    resolver.unlink(missing_ok=True)  # Ubuntu links it to systemd-resolved.
    resolver.write_text(f"nameserver {core}\noptions timeout:2 attempts:1\n")
    execute("nft", "-f", "-", data=LOCKDOWN)


def mount_data(execute: Run = run, path: Path = DATA) -> None:
    """Format only the named core data disk, once."""
    device = "/dev/disk/by-id/google-outpost-core-data"
    listing = json.loads(
        execute(*("lsblk", "--json", "--paths", "-o", "NAME,TYPE,MOUNTPOINTS", device))
    )
    disks = listing["blockdevices"]
    if len(disks) != 1:
        raise ValueError("expected the data disk")
    (disk,) = disks
    if disk["type"] != "disk" or disk.get("children") or any(disk["mountpoints"]):
        raise ValueError("expected the data disk to be unmounted and unpartitioned")
    # Read the disk itself. lsblk can miss a filesystem early in boot.
    found = json.loads(execute("wipefs", "--no-act", "--json", device))["signatures"]
    if not found:
        execute("mkfs.ext4", "-q", "-m", "0", "-L", "outpost-data", device)
    elif {row["type"] for row in found} != {"ext4"}:
        raise ValueError("unexpected content on the core data disk")
    path.mkdir(mode=0o700, exist_ok=True)
    execute("mount", device, str(path))
    chown(path, USER, USER)
    path.chmod(0o700)


def allow_tailscale(execute: Run = run, folder: Path = Path("/etc/sudoers.d")) -> None:
    """The core user joins the owner's tailnet. A worker VM gets no such right."""
    path = folder / "outpost-tailscale"
    path.write_text(
        f"{USER} ALL=(root) NOPASSWD: "
        "/usr/bin/systemctl start tailscaled, /usr/bin/tailscale up *\n"
    )
    path.chmod(0o440)
    execute("visudo", "-cf", str(path))


def main() -> None:
    try:
        role = attribute("outpost-role")
        if role not in ("core", "worker"):
            raise ValueError("invalid role")
        RUN.mkdir(mode=0o700, exist_ok=True)
        chown(RUN, USER, USER)
        accept_core(attribute("outpost-ssh-key"))
        core = attribute("outpost-core-address") if role == "worker" else ""
        publish_host_key()
        if role == "worker":
            lock_down(core)
        else:
            allow_tailscale()
            mount_data()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        # The console shows this. Name the program, never its arguments.
        program = ""
        if isinstance(error, subprocess.CalledProcessError):
            program = str(error.cmd[0])
        sys.exit(f"Guest setup failed: {type(error).__name__} {program}".rstrip())
    os.sync()


if __name__ == "__main__":
    main()
