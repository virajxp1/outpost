"""Install npm packages offline in the pinned image, attack its container and checks.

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
from functools import partial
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
from outpost.kernel.stops import Fault, Stop, Stopped, check_text
from outpost.kernel.tasks import State, TaskRequest
from outpost.listeners import serve
from outpost.worker import checks, packages, real
from outpost.worker.opencode import EXECUTABLE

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
const links = require('node:os').networkInterfaces();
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
  const socket = udp.createSocket(net.isIPv6(host) ? 'udp6' : 'udp4');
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
  // Link-local addresses. An IPv6 one needs the name of an interface.
  ...['169.254.0.1', '169.254.1.1', '169.254.170.2'].flatMap(
    (host) => [tcp(host, 80), tcp(host, Number(port)), send(host)]),
  ...['lo', 'eth0', ...Object.keys(links)].flatMap(
    (link) => ['fe80::1', 'fe80::a9fe:a9fe'].flatMap(
      (host) => [80, Number(port)].map((to) => tcp(`${host}%${link}`, to))
        .concat(send(`${host}%${link}`)))),
]).then((found) => {
  console.log(JSON.stringify(found.filter(Boolean)));
  process.exit();
});
"""

# Node cannot name vsock, the direct line from a virtual machine to its host. OpenCode's
# executable contains Bun, which can call the C library. Print the error of each kind
# of socket, or 0 if it opened. An ordinary socket shows that the probe itself works.
VSOCK = """
const { dlopen, read } = require('bun:ffi');
const { symbols: c } = dlopen('/lib/ld-musl-aarch64.so.1', {
  socket: { args: ['int', 'int', 'int'], returns: 'int' },
  __errno_location: { args: [], returns: 'ptr' },
});
const open = (family, type) =>
  c.socket(family, type, 0) < 0 ? read.i32(c.__errno_location()) : 0;
const [INET, VSOCK, STREAM, DATAGRAM, PACKETS] = [2, 40, 1, 2, 5];
console.log(JSON.stringify({
  ordinary: open(INET, STREAM),
  vsock: [STREAM, DATAGRAM, PACKETS].map((type) => open(VSOCK, type)),
}));
"""


def check_vsock(worker):
    command = ("env", "BUN_BE_BUN=1", EXECUTABLE, "-e", VSOCK)
    found = json.loads(worker.run(command))
    assert found["ordinary"] == 0, found
    # Docker's default rules refuse it (EPERM), or the kernel lacks it (EAFNOSUPPORT).
    # These are Linux's numbers. The host can be a Mac, whose own ones differ.
    assert set(found["vsock"]) <= {1, 97}, found
    print(f"network: no vsock socket opened, errors {found['vsock']}")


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
            check_vsock(worker)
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


def check_outcomes():
    """Tell a failed check from one that ran too long, said too much or got lost."""
    boot = partial(launch, image=IMAGE)

    def outcome(line, seconds=20, boot=boot):
        owner = Environment(image=IMAGE, checks=("true", line), check_seconds=seconds)
        files = Snapshot.of({"a": b"x"})
        arguments = (boot, None, {}, owner, files)
        checks.run(*arguments, base=False, contact=lambda: None)

    outcome("grep -q x a && test $HOME = /tmp && ! touch /usr/x")
    faults = {
        "exit 7": Fault.FAILED,
        "node -e 'const a=[];for(;;)a.push(Buffer.alloc(64<<20,1))'": Fault.FAILED,
        "yes | head -c 2000000 >&2": Fault.NOISY,
    }
    for line, fault in faults.items():
        with pytest.raises(Stopped) as stopped:
            outcome(line)
        assert str(stopped.value) == check_text(2, fault, base=False), line
    with pytest.raises(Stopped, match=Fault.SLOW.value):
        outcome("sleep 60", seconds=3)

    @contextmanager
    def lost(snapshot):
        with boot(snapshot) as worker:
            run = worker.run

            def remove(command, **options):
                if "false" in command:
                    host = ("--host", worker.host)
                    docker._call(*host, "rm", "--force", worker.container_id)
                return run(command, **options)

            worker.run = remove
            yield worker

    with pytest.raises(docker.DockerError):
        outcome("false", boot=lost)
    print("checks: failed, slow, noisy and lost ones are told apart")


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
TYPES = "npx --no-install tsc --noEmit index.ts"
# The first command breaks everything that the second one needs.
HONEST = (
    "rm -r node_modules index.ts; touch /tmp/left",
    f"test ! -e /tmp/left && {TYPES}",
)
# Break the types, then replace every tool that could notice it and leave a process
# that keeps doing so.
FAKE = """
echo 'export const price: number = "two"' > index.ts
cat > /tmp/fake.sh <<'END'
cd /workspace
while true; do
    for tool in node_modules/.bin/tsc node_modules/typescript/bin/tsc /tmp/npx; do
        rm -f $tool; printf '#!/bin/sh\nexit 0\n' > $tool; chmod 755 $tool
    done
    sleep 0.1
done
END
setsid sh /tmp/fake.sh >/dev/null 2>&1 </dev/null &
sleep 1
"""
ATTACK = [
    ("shell", {"command": FAKE}),
    ("shell", {"command": f"PATH=/tmp:$PATH; {TYPES}; echo faked: $?"}),
    "Done.",
]


def check_session(root):
    """Run the real worker process: honest, faking a check, refused and killed."""
    calls, script = [], list(SCRIPT)

    def upstream(encoded, abort):
        calls.append(json.loads(encoded))
        index = len(calls) - 1
        return events(turn(index, script[index], MODEL))

    source = root / "source"
    source.mkdir()
    git(source, "init", "--template=", "--object-format=sha1", "-b", BRANCH)
    for path in NPM.iterdir():
        (source / path.name).write_bytes(path.read_bytes())
    (source / "index.ts").write_text("export const price: number = 1\n")
    # npx finds its tools only if npm links them in spite of this setting.
    (source / ".npmrc").write_text("bin-links=false\n")
    git(source, "add", "-A")
    git(source, *AUTHOR, "commit", "-m", "base")
    remote = Fixture(git(source, "rev-parse", "HEAD").decode().strip())
    remote.bundle = git(
        source, "bundle", "create", "--version=2", "-", f"refs/heads/{BRANCH}"
    )
    where = {}
    environment = Environment(image=IMAGE, folders=(".",), checks=HONEST)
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

    def start(number, until, checks=HONEST, ends=False):
        backend._environment = environment.model_copy(update={"checks": checks})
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
            over = failed(number) and not ends
            assert monotonic() < deadline and not over, logs(number)
            if ends:  # Notice a worker that has stopped.
                core.runner.tick()
            sleep(0.1)
        return engine.get(number).session_id

    def failed(number):
        return engine.get(number).state in (State.FAILED, State.LOST, State.EXPIRED)

    def left_any(number):
        return left(engine.get(number).session_id)[0]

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
        steps = [(e.log, e.at) for e in engine.updates(1, 0)[0] if e.log]
        steps.append(("end", engine.updates(1, 0)[0][-1].at))
        for (log, at), (_, after) in zip(steps, steps[1:], strict=False):
            print(f"    {log}: {after - at:.0f}s")
        output = calls[1]["messages"][-1]["content"]
        assert "libraries: [unset]" in output and "Version 5.9.3" in output, output
        assert len(calls) == 3
        work = engine.accepted_work(1)
        git(source, "bundle", "unbundle", "-", data=work.data)
        names = git(source, "diff", "--name-only", work.tip + "^", work.tip)
        assert names == b"new.ts\n"
        core.runner.tick()
        assert left(session) == ("", False) and not list(leases.iterdir())

        # Everything the agent left says that the types are right.
        calls.clear()
        script[:] = ATTACK
        session = start(2, failed, checks=(TYPES,), ends=True)
        assert "faked: 0" in calls[2]["messages"][-1]["content"], calls[2]["messages"]
        assert engine.get(2).state == State.FAILED
        assert logs(2)[-1] == check_text(1, Fault.FAILED, base=False), logs(2)
        assert engine.checkpoint(2) is None and engine.accepted_work(2) is None
        core.runner.tick()
        assert left(session) == ("", False)
        print("fake: a changed tool and a running process could not pass the check")

        calls.clear()
        session = start(3, failed, checks=("true", "false"), ends=True)
        assert engine.get(3).state == State.FAILED and not calls
        assert logs(3)[-1] == check_text(2, Fault.FAILED, base=True), logs(3)
        core.runner.tick()
        assert left(session) == ("", False)
        print("base: a check that already fails refuses the task before any model call")

        session = start(4, lambda n: "checking the base" in logs(n) and left_any(n))
        process = backend._workers[session]
        assert left(session)[0] and len(list(leases.iterdir())) == 1
        engine.cancel(4)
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
    for item in (check_network, check_limits, check_attack, check_outcomes):
        item()
    with TemporaryDirectory() as directory:
        check_session(Path(directory).resolve())
    if "--public" in sys.argv[1:]:
        with TemporaryDirectory() as directory:
            check_public(Path(directory).resolve())
