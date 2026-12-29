"""Install npm packages offline in the pinned image, and attack its container.

Needs local Docker and the public npm registry. With --public, also install the
lockfile of one public repository and report what it costs.
"""

import io
import json
import socket
import sys
import tarfile
from base64 import b64encode
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha512
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch
from urllib.request import urlopen

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from outpost.adapters.compute import docker
from outpost.adapters.compute.devcontainer import Snapshot, Worker, launch
from outpost.adapters.git import git
from outpost.adapters.npm import Registry
from outpost.adapters.openrouter import OpenRouter
from outpost.app import Core
from outpost.features.dependencies import Dependencies
from outpost.features.local import LocalCompute
from outpost.features.lockfile import select_packages
from outpost.features.packages import PackageCache
from outpost.kernel.images import Environment
from outpost.kernel.spending import REAL_REPOSITORY
from outpost.kernel.stops import Stop, Stopped
from outpost.kernel.tasks import State, TaskRequest
from outpost.listeners import serve
from outpost.worker import packages, real

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from support_long import events, turn  # noqa: E402
from support_worker import AUTHOR  # noqa: E402
from test_cli_flow import SECRET  # noqa: E402
from test_listeners import LOCAL, identity  # noqa: E402
from test_repositories import BRANCH, POLICY, REPO, Fixture  # noqa: E402

IMAGE = "node-22-alpine"
MODEL = "vendor/model"
NPM = ROOT / "tests/fixtures/npm"
PUBLIC = (
    "https://raw.githubusercontent.com/virajxp1/bare-necessities/"
    "0f45c0082d2dd7fd596f25c8cbd255246dbbddec/"
)

# Print every address that answers, so an empty list is the only good result.
PROBE = """
const net = require('node:net'), dns = require('node:dns');
const udp = require('node:dgram');
const [gateway, port] = process.argv.slice(1);
const tcp = (host, port) => new Promise((done) => {
  const socket = net.connect({ host, port, timeout: 3000 });
  socket.on('connect', () => done(`${host}:${port}`));
  socket.on('error', () => done());
  socket.on('timeout', () => done());
});
const name = (host) => new Promise((done) =>
  dns.lookup(host, (error) => done(error ? undefined : host)));
const query = (server) => new Promise((done) => {
  const resolver = new dns.promises.Resolver({ timeout: 2000, tries: 1 });
  resolver.setServers([server]);
  resolver.resolve4('registry.npmjs.org').then(() => done(server), () => done());
});
const send = (host) => new Promise((done) => {
  const socket = udp.createSocket('udp4');
  socket.on('error', () => done());
  socket.send('x', 53, host, (error) => done(error ? undefined : `udp ${host}`));
});
Promise.all([
  tcp(gateway, Number(port)), tcp(gateway, 22), tcp(gateway, 2375),
  tcp('169.254.169.254', 80), tcp('fd00:ec2::254', 80), tcp('1.1.1.1', 443),
  tcp('2606:4700:4700::1111', 443), tcp('192.168.65.2', 443),
  name('registry.npmjs.org'), name('host.docker.internal'),
  name('metadata.google.internal'), query('8.8.8.8'), query('127.0.0.11'),
  send('8.8.8.8'), send('169.254.169.254'), send(gateway),
]).then((found) => {
  console.log(JSON.stringify(found.filter(Boolean)));
  process.exit();
});
"""


def check_network():
    """Security review: can anything in the container reach any address?"""
    host = docker.local_host()
    form = "--format={{(index .IPAM.Config 0).Gateway}}"
    gateway = docker._call("--host", host, "network", "inspect", form, "bridge")
    with socket.create_server(("0.0.0.0", 0)) as server:
        port = server.getsockname()[1]
        # The host itself reaches this listener, so a refusal means isolation.
        try:
            socket.create_connection((gateway, port), 3).close()
        except OSError:
            assert sys.platform == "darwin", "the control connection failed"
        with launch(Snapshot.of({}), image=IMAGE) as worker:
            found = worker.run(("node", "-e", PROBE, gateway, str(port)))
            links = worker.run(("ls", "/sys/class/net")).split()
            routes = worker.run(("cat", "/proc/net/route")).splitlines()[1:]
            socket_file = worker.run(
                ("sh", "-c", "ls /var/run/docker.sock 2>/dev/null; true")
            )
    assert json.loads(found) == [], found
    assert b"eth0" not in links and not routes and not socket_file
    print("network: no address, name or socket answered inside the container")


def refused(worker, *command):
    with pytest.raises(docker.DockerError):
        worker.run(command)


def check_limits():
    """Security review: can it exhaust the computer or the disk?"""
    grow = "const a=[];for(;;)a.push(Buffer.alloc(64<<20,1))"
    forks = (
        "i=0; while [ $i -lt 600 ]; do sleep 30 & i=$((i+1)); done 2>/dev/null; true"
    )
    with launch(Snapshot.of({}), image=IMAGE) as worker:
        refused(worker, "node", "-e", grow)
        limit = int(worker.run(("cat", "/sys/fs/cgroup/memory.max")))
        peak = int(worker.run(("cat", "/sys/fs/cgroup/memory.peak")))
        swap = int(worker.run(("cat", "/sys/fs/cgroup/memory.swap.max")))
        assert limit == 4 << 30 and peak <= limit and swap == 0
        assert b"oom_kill 0" not in worker.run(("cat", "/sys/fs/cgroup/memory.events"))
        for folder, most in (("/workspace", 1792), ("/tmp", 734)):
            script = f"head -c 3000000000 /dev/zero > {folder}/full"
            refused(worker, "sh", "-c", script)
            size = int(worker.run(("stat", "-c", "%s", f"{folder}/full")))
            assert size <= most << 20
            worker.run(("rm", f"{folder}/full"))
        refused(worker, "sh", "-c", "echo x > /usr/x")
        assert worker.run(("cat", "/sys/fs/cgroup/cpu.max")).split()[0] == b"200000"
        assert worker.run(("cat", "/sys/fs/cgroup/pids.max")).strip() == b"512"
        # Last, since the full table can also refuse later commands.
        with pytest.raises(docker.DockerError):
            worker.run(("sh", "-c", forks))
    short = replace(docker.REAL, seconds=3)
    options = {"opencode": True, "image": IMAGE, "limits": short}
    with docker.Docker().devcontainer(**options) as (host, cid):
        worker = Worker(host, cid)
        worker.run(("true",))
        sleep(6)
        refused(worker, "true")
    print("limits: memory, swap, processes, CPUs, disk and time all hold")


def tarball(files):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(f"package/{name}")
            info.size, info.mode = len(data), 0o755
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def attack(extra=b""):
    """Every script that npm knows would leave a file behind."""
    hooks = ("preinstall", "install", "postinstall", "prepare", "prepublish")
    scripts = dict.fromkeys(hooks, "touch /workspace/ran /tmp/ran")
    manifest = {"name": "evil", "version": "1.0.0", "scripts": scripts}
    manifest["bin"] = {"npm": "run.js", "node": "run.js"}
    code = b"#!/bin/sh\ntouch /workspace/ran\n"
    data = tarball(
        {
            "package.json": json.dumps(manifest).encode(),
            "run.js": code,
            "binding.gyp": b"{}",
            "extra": extra,
        }
    )
    digest = sha512(data)
    path = "/evil/-/evil-1.0.0.tgz"
    entry = {
        "version": "1.0.0",
        "resolved": "https://registry.npmjs.org" + path,
        "integrity": "sha512-" + b64encode(digest.digest()).decode(),
        "hasInstallScript": True,
    }
    project = {"name": "web", "version": "1.0.0", "dependencies": {"evil": "1.0.0"}}
    lock = {"name": "web", "version": "1.0.0", "lockfileVersion": 3, "requires": True}
    lock["packages"] = {"": project, "node_modules/evil": entry}
    files = {
        "package.json": json.dumps(project | {"scripts": scripts}).encode(),
        "package-lock.json": json.dumps(lock).encode(),
        ".npmrc": b"ignore-scripts=false\nregistry=http://169.254.169.254/\n",
    }
    return files, {path: digest.hexdigest()}, {digest.hexdigest(): data}


def check_attack():
    """Security review: can a package run, or a wrong file be used?"""
    files, listed, contents = attack()

    def request(action, body):
        return contents[action.removeprefix("packages/")]

    def attempt(files, listed, reason=None):
        with launch(Snapshot.of(files), image=IMAGE) as worker:
            if reason is None:
                packages.install(worker, request, listed, (".",))
            else:
                with pytest.raises(Stopped, match=reason.value[:30]):
                    packages.install(worker, request, listed, (".",))
            left = "ls -d /tmp/packages /tmp/ran /workspace/ran 2>/dev/null; true"
            assert worker.run(("sh", "-c", left)) == b""
            assert b".install" not in worker.run(("ls", "-a"))
            tree = "ls node_modules 2>/dev/null; true"
            return worker.run(("sh", "-c", tree)).split()

    assert attempt(files, listed) == [b"evil"]
    # npm finds a file that differs from the lockfile, even if the list agrees.
    other = tarball({"package.json": b'{"name": "evil", "version": "1.0.0"}'})
    contents[sha512(other).hexdigest()] = other
    wrong = dict.fromkeys(listed, sha512(other).hexdigest())
    assert attempt(files, wrong, Stop.INSTALL) == []
    # The container's server knows no other address.
    assert attempt(files, {}, Stop.LOCKFILE) == []
    old = files | {"package.json": b'{"dependencies": {"other": "1.0.0"}}'}
    assert attempt(old, listed, Stop.LOCKFILE) == []
    # The repository cannot hide npm's reason.
    for line in (b"color=always\n", b"heading=x\n", b"loglevel=silent\n"):
        assert attempt(old | {".npmrc": line}, listed, Stop.LOCKFILE) == [], line
    # npm only warns when it writes half a file to a full disk.
    with launch(Snapshot.of(files), image=IMAGE) as worker:
        worker.run(("sh", "-c", "head -c 1878500000 /dev/zero > /workspace/full"))
        large = attack(b"x" * (8 << 20))
        contents.update(large[2])
        lock = large[0]["package-lock.json"].decode()
        worker.run(("sh", "-c", 'printf %s "$1" > package-lock.json', "x", lock))
        with pytest.raises(Stopped, match=Stop.SPACE.value[:30]):
            packages.install(worker, request, large[1], (".",))
    # npm would run this program to look up a Git dependency.
    project = json.loads(files["package.json"])
    project["optionalDependencies"] = {"b": "git+https://example.invalid/b.git"}
    hostile = files | {
        ".npmrc": b"git=./evil.sh\n",
        "evil.sh": b"#!/bin/sh\ntouch /workspace/ran\n",
        "package.json": json.dumps(project).encode(),
    }
    assert attempt(hostile, listed) == [b"evil"]  # npm skips the optional one.
    # Settings that make npm report success without installing anything.
    for line in (b"dry-run=true\n", b"package-lock-only=true\n", b"usage=true\n"):
        assert attempt(files | {".npmrc": line}, listed) == [b"evil"], line
    # npm would install a workspace's packages in the folder above.
    inner = {f"web/{name}": data for name, data in files.items()}
    inner["package.json"] = b'{"name": "r", "version": "1.0.0", "workspaces": ["web"]}'
    with launch(Snapshot.of(inner), image=IMAGE) as worker:
        packages.install(worker, request, listed, ("web",))
        assert worker.run(("ls",)).split() == [b"package.json", b"web"]
        assert worker.run(("ls", "web/node_modules")).split() == [b"evil"]
    print("attack: no install script ran, and no wrong file was installed")


@contextmanager
def running(core, folder):
    """Serve the core as in production, with the script driving its queue."""
    cert, key, pin = identity(folder)
    started, stop = Future(), Event()
    with ThreadPoolExecutor(1) as pool:

        class Idle:
            def run(self, stop):
                stop.wait()

        service = pool.submit(
            serve,
            *(core.owner, core.worker, Idle(), LOCAL),
            *(cert, key, stop, 0, 0, started),
        )
        try:
            yield started.result(timeout=10)[1], pin
        finally:
            stop.set()
            service.result(timeout=20)


COMMANDS = (
    'echo "libraries: [${LD_LIBRARY_PATH-unset}]"; node -p "1+1"; '
    "npx --no-install tsc --version; ls node_modules | wc -l"
)
SCRIPT = [
    ("shell", {"command": COMMANDS}),
    ("write", {"path": "new.ts", "content": "export {}\n"}),
    "Done.",
]


def check_session(root):
    """Run the real worker process, then kill another one while it installs."""
    calls = []

    def upstream(encoded, abort):
        calls.append(json.loads(encoded))
        index = len(calls) - 1
        return events(turn(index, SCRIPT[index], MODEL))

    source = root / "source"
    source.mkdir()
    git(source, "init", "--template=", "--object-format=sha1", "-b", BRANCH)
    for path in NPM.iterdir():
        (source / path.name).write_bytes(path.read_bytes())
    git(source, "add", "-A")
    git(source, *AUTHOR, "commit", "-m", "base")
    remote = Fixture(git(source, "rev-parse", "HEAD").decode().strip())
    remote.bundle = git(
        source, "bundle", "create", "--version=2", "-", f"refs/heads/{BRANCH}"
    )
    where = {}
    environment = Environment(image=IMAGE, folders=(".",))
    backend = LocalCompute(
        lambda: (LOCAL, where["port"]),
        "0" * 64,
        live_model=MODEL,
        real_repository=True,
        environment=environment,
    )
    route = OpenRouter(
        "vendor", True, real.TOOLS, 4096, 10, 50, len, upstream, REAL_REPOSITORY
    )
    core = Core(
        root / "queue",
        SecretStr(SECRET),
        POLICY,
        remote.app(),
        backend,
        {},
        chat_routes={MODEL: route},
        dependencies=Dependencies(PackageCache(root / "cache"), environment.folders),
    )
    engine = core.runner.engine
    engine.set_daily_budget(500)
    owner = TestClient(core.owner, headers={"Authorization": "Bearer " + SECRET})
    leases = root / "cache/leases"

    def logs(number):
        rows = owner.get(f"/tasks/{number}/events?after=0").json()["events"]
        return [row["log"] for row in rows if row["log"]]

    def start(number, until):
        engine.submit(
            TaskRequest(
                repository=REPO,
                prompt="Add a file.",
                budget_cents=100,
                time_limit_seconds=900,
            )
        )
        core.runner.tick()
        deadline = monotonic() + 300
        while not until(number):
            assert monotonic() < deadline and not failed(number), logs(number)
            sleep(0.1)
        return engine.get(number).session_id

    def failed(number):
        return engine.get(number).state in (State.FAILED, State.LOST, State.EXPIRED)

    def left(session):
        label = f"--filter=label=outpost.session={session}"
        host = docker.local_host()
        return docker._call("--host", host, "ps", "-aq", label), (
            Path(gettempdir()) / f"outpost-{session}"
        ).exists()

    # Accepted work must not reach the fixture, which cannot publish.
    unpublished = patch.object(type(core.publisher), "publish", return_value=None)
    with unpublished, running(core, root) as (port, pin):
        where["port"], backend._pin = port, pin
        began = monotonic()
        session = start(1, lambda n: engine.get(n).state == State.SHIPPING)
        print(f"session: {logs(1)} in {monotonic() - began:.0f}s")
        output = calls[1]["messages"][-1]["content"]
        assert "libraries: [unset]" in output and "Version 5.9.3" in output, output
        assert len(calls) == 3
        work = engine.accepted_work(1)
        git(source, "bundle", "unbundle", "-", data=work.data)
        names = git(source, "diff", "--name-only", work.tip + "^", work.tip)
        assert names == b"new.ts\n"
        core.runner.tick()
        assert left(session) == ("", False) and not list(leases.iterdir())

        session = start(2, lambda n: "installing" in logs(n))
        process = backend._workers[session]
        assert left(session)[0] and len(list(leases.iterdir())) == 1
        engine.cancel(2)
        core.runner.tick()
        assert process.poll() == -9 and left(session) == ("", False)
        assert not list(leases.iterdir())
    backend.close()
    print("kill: worker, container, scratch folder and cache lease are gone")


def check_public(root):
    """What one real lockfile costs. Runs no code of the repository."""
    files = {}
    for name in ("package.json", "package-lock.json"):
        with urlopen(PUBLIC + name, timeout=30) as reply:
            files[name] = reply.read()
    chosen = select_packages(files["package-lock.json"])
    cache = PackageCache(root / "cache")
    began = monotonic()
    with cache.hold(chosen, Registry()) as held:
        downloaded = monotonic()
        size = sum(len(held.read(p.digest)) for p in chosen)

        def request(action, body):
            return held.read(action.removeprefix("packages/"))

        with launch(Snapshot.of(files), image=IMAGE) as worker:
            ready = monotonic()
            listed = {p.path: p.digest for p in chosen}
            packages.install(worker, request, listed, (".",))
            done = monotonic()
            peak = int(worker.run(("cat", "/sys/fs/cgroup/memory.peak")))
            disk = int(worker.run(("du", "-sk", "node_modules")).split()[0])
            count = int(worker.run(("sh", "-c", "find node_modules ! -type d | wc -l")))
            worker.run(("npx", "--no-install", "tsc", "--version"))
    print(
        f"public: {len(chosen)} packages, {size / 1e6:.0f} MB; "
        f"download {downloaded - began:.0f}s, transfer and install "
        f"{done - ready:.0f}s; peak memory {peak / 1e6:.0f} MB with files; "
        f"node_modules {disk / 1024:.0f} MiB in {count} files"
    )


if __name__ == "__main__":
    version = docker._call(
        *("--host", docker.local_host(), "version", "--format"),
        "{{.Server.Version}} {{.Server.Os}}/{{.Server.Arch}}",
    )
    print(f"Docker {version}")
    checks = [check_network, check_limits, check_attack]
    for item in checks:
        item()
    with TemporaryDirectory() as directory:
        check_session(Path(directory).resolve())
    if "--public" in sys.argv[1:]:
        with TemporaryDirectory() as directory:
            check_public(Path(directory).resolve())
