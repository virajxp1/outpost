"""Rehearse the cloud image and its first boots in one Ubuntu container.

Runs cloud_image.sh as the builder does, then starts the result as a core and as
a worker. A fake metadata server and a loop device replace Google's. It costs
nothing. It does not cover:

- Google's kernel, network card, DHCP or Secure Boot.
- cloud-init and its first-boot apt jobs, or waiting for the network. Both are off.
- The real disk type. lsblk is told to call a loop device a disk.
- AppArmor profiles.
- The package versions in Google's own image. These come from Ubuntu's archive.
"""

import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from time import monotonic, sleep

ROOT = Path(__file__).resolve().parents[1]
# What Google's Ubuntu image has and Docker's lacks.
PACKAGES = (
    "systemd systemd-sysv systemd-resolved udev dbus netplan.io cloud-init "
    "openssh-server google-guest-agent google-compute-engine google-osconfig-agent "
    "snapd unattended-upgrades iproute2 curl sudo"
)
# At shutdown these would clear the Docker host's own table of emulators.
BINFMT = (
    "systemd-binfmt.service proc-sys-fs-binfmt_misc.automount "
    "proc-sys-fs-binfmt_misc.mount"
)
DOCKERFILE = f"""
FROM ubuntu:24.04
RUN apt-get -q update && DEBIAN_FRONTEND=noninteractive apt-get -q -y install \\
    --no-install-recommends {PACKAGES} && touch /etc/cloud/cloud-init.disabled \\
    && systemctl mask systemd-networkd-wait-online.service {BINFMT}
COPY fake.py fake.sh /fake/
COPY fake.service /etc/systemd/system/
COPY lsblk /usr/local/bin/
RUN systemctl enable fake.service
CMD ["/sbin/init"]
"""
UNIT = """
[Unit]
Before=outpost-guest.service
DefaultDependencies=no
After=local-fs.target systemd-udevd.service
[Service]
Type=notify
NotifyAccess=all
ExecStart=/bin/sh /fake/fake.sh
[Install]
WantedBy=multi-user.target
"""
# Docker mounts its own resolv.conf, which the guest could not replace.
SETUP = """
set -e
cp /etc/resolv.conf /fake/resolv.conf
if umount /etc/resolv.conf; then cp /fake/resolv.conf /etc/resolv.conf; fi
ip address add 169.254.169.254/32 dev lo
if [ "$(cat /fake/role)" = core ]; then
    [ -e /fake/disk ] || truncate -s 1G /fake/disk
    mkdir -p /dev/disk/by-id
    disk=$(losetup --find --show /fake/disk)
    ln -sf "$disk" /dev/disk/by-id/google-outpost-core-data
fi
exec python3 /fake/fake.py
"""
# Loop devices have their own type. Google's disk is a plain one.
LSBLK = """#!/bin/sh
/usr/bin/lsblk "$@" | sed 's/"type": *"loop"/"type":"disk"/'
"""
SERVER = """
import subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

VALUES = {
    "outpost-role": Path("/fake/role"),
    "outpost-ssh-key": Path("/fake/key.pub"),
    "outpost-core-address": Path("/fake/core"),
}

class Metadata(BaseHTTPRequestHandler):
    def reply(self, status, body=b""):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        value = VALUES.get(self.path.rsplit("/", 1)[-1])
        found = value and value.exists()
        self.reply(200, value.read_bytes()) if found else self.reply(404)

    def do_PUT(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        Path("/fake/host-key").write_bytes(body)
        self.reply(200)

server = HTTPServer(("169.254.169.254", 80), Metadata)
subprocess.run(["systemd-notify", "--ready"], check=True)
server.serve_forever()
"""
VERSIONS = "docker.io containerd runc openssh-server nftables systemd util-linux"
LOGIN = (
    "ssh -T -F /dev/null -i /fake/key -o BatchMode=yes -o IdentitiesOnly=yes "
    "-o UserKnownHostsFile=/fake/known -o StrictHostKeyChecking=yes "
)
METADATA = (
    "curl -fsm3 http://169.254.169.254/computeMetadata/v1/instance/attributes/"
    "outpost-role"
)
# With several units, is-active passes once any of them is active.
ACTIVE = "for unit in ssh docker outpost-guest; do systemctl is-active $unit; done"
# The same container and image mount that every task uses.
CONTAINER = (
    "/opt/outpost/.venv/bin/python -c 'from outpost.adapters.compute.docker import "
    "Docker\nwith Docker().devcontainer(opencode=True): pass'"
)


def run(*command, data=None, timeout=60, check=True):
    done = subprocess.run(
        command, input=data, capture_output=True, text=True, timeout=timeout
    )
    if check and done.returncode:
        raise AssertionError(
            f"{command[:4]}: {done.stdout[-3000:]}{done.stderr[-3000:]}"
        )
    return done.stdout.strip() if check else done.returncode


class Box:
    def __init__(self, name):
        self.name = name

    def sh(self, script, **options):
        return run("docker", "exec", "-i", self.name, "sh", "-ec", script, **options)

    def wait(self, what, script, seconds):
        deadline = monotonic() + seconds
        while self.sh(script, check=False):
            if monotonic() > deadline:
                log = self.sh("systemctl --failed; journalctl -b --no-pager | tail -60")
                raise AssertionError(f"{what} did not happen\n{log}")
            sleep(1)

    def detach(self):
        """Free the loop device, which outlives its container. Needs a running one."""
        script = "losetup -nO NAME -j /fake/disk | xargs -r losetup -d"
        return self.sh(script, check=False)

    def boot(self, role):
        self.sh(f"echo {role} > /fake/role; rm -f /fake/host-key")
        self.detach()
        run("docker", "stop", "--time=150", self.name, timeout=180)
        run("docker", "start", self.name)
        self.wait(f"{role} boot", ACTIVE, 120)
        self.sh('echo "localhost ssh-ed25519 $(cat /fake/host-key)" > /fake/known')
        assert self.sh(f"{LOGIN} outpost@localhost id -un") == "outpost"
        assert self.sh(f"{LOGIN} root@localhost true", check=False), "root can log in"
        self.sh(f'{LOGIN} outpost@localhost "$(cat)"', data=CONTAINER, timeout=120)
        print(f"PASS {role} boot: SSH as outpost only, Docker mounts work", flush=True)


def committed(*args):
    command = ["git", "-C", str(ROOT), *args]
    return subprocess.run(command, check=True, capture_output=True).stdout


def build(box, folder):
    for name, text in (
        ("Dockerfile", DOCKERFILE),
        ("fake.service", UNIT),
        ("fake.sh", SETUP),
        ("lsblk", LSBLK),
        ("fake.py", SERVER),
    ):
        (folder / name).write_text(text)
        (folder / name).chmod(0o755 if name == "lsblk" else 0o644)
    run(
        "docker",
        "build",
        "-q",
        "--pull",
        "--no-cache",
        "-t",
        box.name,
        str(folder),
        timeout=600,
    )
    run(
        *("docker", "run", "-d", "--name", box.name, "--privileged"),
        "--stop-signal=SIGRTMIN+3",  # An orderly shutdown for systemd.
        *("--cgroupns=private", "--tmpfs", "/run", "--tmpfs", "/run/lock"),
        *("-v", "/var/lib/docker", "-v", "/var/lib/containerd", box.name),
    )
    box.wait("systemd", "systemctl is-active dbus", 60)
    box.sh(
        "ssh-keygen -q -t ed25519 -N '' -C '' -f /fake/key; "
        "echo core > /fake/role; echo 10.42.0.2 > /fake/core"
    )
    box.sh("cat /fake/key.pub | cut -d' ' -f1,2 > /fake/k; mv /fake/k /fake/key.pub")
    for path, data in (
        ("/tmp/outpost.tar", committed("archive", "HEAD")),
        ("/tmp/cloud_image.sh", committed("show", "HEAD:scripts/cloud_image.sh")),
    ):
        command = ["docker", "exec", "-i", box.name, "sh", "-c", f"cat > {path}"]
        subprocess.run(command, input=data, check=True)
    out = box.sh("sh /tmp/cloud_image.sh", timeout=900)
    assert out.endswith("PASS image prepared"), out[-2000:]
    print(box.sh(f"dpkg-query -W {VERSIONS}"), flush=True)
    # The script powers the machine off. The canary waits 300 seconds for that.
    began = monotonic()
    run("docker", "wait", box.name, timeout=300)
    took = f"{monotonic() - began:.0f} seconds"
    run("docker", "start", box.name)
    box.wait("restart", "systemctl is-active outpost-guest", 120)
    print(f"PASS image built, powered off in {took}", flush=True)


def core(box):
    box.boot("core")
    assert box.sh(METADATA) == "core"  # So a refusal on the worker means something.
    data = "findmnt -no FSTYPE /var/lib/outpost; stat -c '%U %a' /var/lib/outpost"
    assert box.sh(data) == "ext4\noutpost 700"
    box.sh("echo kept > /var/lib/outpost/file")
    box.boot("core")
    assert box.sh("cat /var/lib/outpost/file") == "kept", "the data disk was erased"
    print("PASS core data disk: formatted once, kept across a restart", flush=True)


def worker(box):
    # A worker starts from the image, without what the core's boots added.
    sudoers = "/etc/sudoers.d/outpost-tailscale"
    box.sh(f"rm /etc/ssh/ssh_host_* {sudoers}")
    box.boot("worker")
    assert box.sh(f"test -e {sudoers}", check=False), "a worker has core rights"
    assert not box.sh("losetup -nO NAME -j /fake/disk"), "a loop device is left"
    assert box.sh(METADATA, check=False), "metadata is reachable"
    assert box.sh("systemctl is-active systemd-resolved", check=False)
    assert "nameserver 10.42.0.2" in box.sh("cat /etc/resolv.conf")
    assert box.sh("findmnt /var/lib/outpost", check=False), "a worker has core data"
    print(
        "PASS worker: no metadata from the VM itself, no DNS but the core's", flush=True
    )


def main():
    box = Box(f"outpost-image-{token_hex(4)}")
    try:
        with TemporaryDirectory() as folder:
            build(box, Path(folder))
        core(box)
        worker(box)
    except (AssertionError, subprocess.SubprocessError) as error:
        sys.exit(f"FAIL {error}")
    finally:
        with suppress(subprocess.SubprocessError):
            box.detach()
        try:
            run("docker", "rm", "-fv", box.name, check=False)
        finally:
            run("docker", "rmi", "-f", box.name, check=False)


if __name__ == "__main__":
    main()
