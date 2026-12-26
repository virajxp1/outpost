#!/bin/sh
# Turn a fresh Ubuntu 24.04 arm64 VM into the Outpost image. check_cloud.py
# runs this as root on the image builder, after copying the source archive.
set -eu

UV_VERSION=0.11.33
UV_SHA256=9ed88a9a42de3102f9704d021ab186fdf8a69a7ad9a1d3f3486ac6b1e55d6141
TAILSCALE_VERSION=1.106.6
TAILSCALE_SHA256=76acc25127c51ea02241030e996e986144d8b9e1097140bba84bd37853ed0c28
SOURCE=/tmp/outpost.tar
ROOT=/opt/outpost

test "$(id -u)" = 0
test "$(uname -m)" = aarch64
export DEBIAN_FRONTEND=noninteractive
# First-boot tasks hold apt's list lock, which has no wait option.
cloud-init status --wait > /dev/null || true
systemctl stop apt-daily.timer apt-daily-upgrade.timer \
    apt-daily.service apt-daily-upgrade.service

fetch() { # URL SHA256 TARGET
    curl -fsSL --retry 3 --proto '=https' -o "$3" "$1"
    echo "$2  $3" | sha256sum --check --quiet
}

apt-get -q -o DPkg::Lock::Timeout=300 update
apt-get -q -y -o DPkg::Lock::Timeout=300 install --no-install-recommends \
    ca-certificates curl docker.io git nftables openssh-server openssl \
    python3.12 python3.12-venv sudo

work=$(mktemp -d)
fetch "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-aarch64-unknown-linux-gnu.tar.gz" \
    "$UV_SHA256" "$work/uv.tar.gz"
tar -xzf "$work/uv.tar.gz" -C "$work"
fetch "https://pkgs.tailscale.com/stable/tailscale_${TAILSCALE_VERSION}_arm64.tgz" \
    "$TAILSCALE_SHA256" "$work/tailscale.tgz"
tar -xzf "$work/tailscale.tgz" -C "$work"
install -m 755 "$work/tailscale_${TAILSCALE_VERSION}_arm64/tailscale" /usr/bin/
install -m 755 "$work/tailscale_${TAILSCALE_VERSION}_arm64/tailscaled" /usr/sbin/
install -m 644 "$work/tailscale_${TAILSCALE_VERSION}_arm64/systemd/tailscaled.service" \
    /etc/systemd/system/
install -m 644 "$work/tailscale_${TAILSCALE_VERSION}_arm64/systemd/tailscaled.defaults" \
    /etc/default/tailscaled

# Root owns the code. The Outpost user can only read and run it.
mkdir "$ROOT"
tar -xf "$SOURCE" -C "$ROOT" --no-same-owner
(
    cd "$ROOT"
    UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy UV_CACHE_DIR="$work/cache" \
        "$work/uv-aarch64-unknown-linux-gnu/uv" sync --locked --extra core \
        --python /usr/bin/python3.12 --compile-bytecode
)
chmod -R go-w "$ROOT"
useradd --system --create-home --shell /bin/sh --groups docker outpost

systemctl start docker
"$ROOT/.venv/bin/python" - > "$work/images" <<'PYTHON'
from outpost.adapters.compute.docker import ALPINE, CODE_IMAGE, OPENCODE_IMAGE

print(ALPINE, CODE_IMAGE, OPENCODE_IMAGE)
PYTHON
read -r alpine code opencode < "$work/images"
for image in "$alpine" "$code" "$opencode"; do
    docker pull --quiet "$image"
done
# Fail here, not on a worker, if image mounts or the pinned agent do not work.
/opt/outpost/.venv/bin/python - <<'PYTHON'
import subprocess

from outpost.adapters.compute.docker import Docker
from outpost.worker.opencode import EXECUTABLE, SHA256

with Docker().devcontainer(opencode=True) as (host, container):
    command = ["docker", "--host", host, "exec", container, "sha256sum", EXECUTABLE]
    found = subprocess.run(command, check=True, capture_output=True, text=True).stdout
assert found.split()[0] == SHA256, "wrong agent"
PYTHON
# The core cannot serve any task if the validator does not run in its container.
git init --quiet "$work/repo"
git -C "$work/repo" -c user.name=build -c user.email=build@example.invalid \
    commit --quiet --allow-empty --message=check
/opt/outpost/.venv/bin/python - "$work/repo" <<'PYTHON'
import sys
from pathlib import Path

from outpost.adapters.git import git
from outpost.features.bundles import export_base

repo = Path(sys.argv[1])
export_base(repo, git(repo, "rev-parse", "HEAD").decode().strip(), max_bytes=1 << 20)
PYTHON

cat > /etc/systemd/system/outpost-guest.service <<'UNIT'
[Unit]
Description=Prepare this Outpost VM before SSH starts
Wants=network-online.target
After=network-online.target
Before=ssh.service docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/opt/outpost/.venv/bin/python -m outpost.worker.guest
StandardOutput=journal+console
StandardError=journal+console

[Install]
WantedBy=multi-user.target
UNIT
for unit in ssh docker; do
    mkdir -p "/etc/systemd/system/$unit.service.d"
    printf '[Unit]\nRequires=outpost-guest.service\nAfter=outpost-guest.service\n' \
        > "/etc/systemd/system/$unit.service.d/outpost.conf"
done
# A job can arrive as soon as SSH answers, and it needs Docker at once.
printf 'After=docker.service\n' >> /etc/systemd/system/ssh.service.d/outpost.conf
rm -f /etc/ssh/sshd_config.d/*
cat > /etc/ssh/sshd_config.d/outpost.conf <<'SSHD'
AllowUsers outpost
AuthenticationMethods publickey
AuthorizedKeysFile /etc/ssh/outpost_authorized_keys
HostKey /etc/ssh/ssh_host_ed25519_key
DisableForwarding yes
PermitRootLogin no
SSHD

# A VM from this image takes its network from DHCP on any gVNIC interface. The
# builder's file names the builder's own MAC address.
rm -f /etc/netplan/*
cat > /etc/netplan/50-outpost.yaml <<'NETPLAN'
network:
  version: 2
  ethernets:
    primary:
      match: {name: "en*"}
      dhcp4: true
      dhcp6: false
NETPLAN
chmod 600 /etc/netplan/50-outpost.yaml
netplan generate

# These would act on instance metadata, add users or use the network later.
touch /etc/cloud/cloud-init.disabled
systemctl disable ssh.socket  # Also drops what ties ssh.service to it.
systemctl mask ssh.socket google-guest-agent.service google-guest-agent-manager.service \
    google-startup-scripts.service google-shutdown-scripts.service \
    google-osconfig-agent.service snapd.service snapd.socket \
    apt-daily.timer apt-daily-upgrade.timer unattended-upgrades.service
systemctl enable ssh.service docker.service outpost-guest.service

rm -rf "$work" "$SOURCE" /var/lib/apt/lists/* /etc/ssh/ssh_host_*
truncate -s 0 /etc/machine-id
sync
# New SSH connections fail from here on, so this script must stop the VM.
systemd-run --quiet --on-active=5 systemctl poweroff
echo "PASS image prepared"
