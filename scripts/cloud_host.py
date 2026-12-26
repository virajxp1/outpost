"""Run the cloud canary's scenarios on the core VM. check_cloud.py starts this.

The first line on stdin is the JSON configuration. Lines on stdout that start
with "@" are JSON events for check_cloud.py. All other lines are for people.
"""

import json
import logging
import os
import pickle
import secrets
import signal
import subprocess
import sys
from contextlib import suppress
from http.client import HTTPConnection
from pathlib import Path
from socket import AF_UNIX, create_connection, socket
from threading import Event
from time import monotonic, sleep, time
from uuid import uuid4

import cloud_worker
from check_local import attack, budget, launch, restart
from local_fixture import REPO, cleanup, harness, normal
from pydantic import SecretStr

# local_fixture loads check_worker, which adds the test fixtures to sys.path.
from budget_cases import BUDGET_CASES  # isort: skip
from check_worker import POLICY, repository  # isort: skip
from test_cli_flow import outpost  # isort: skip
from test_publication import Remote  # isort: skip

from outpost.adapters.compute.gce import Gce, GceError, GcePolicy
from outpost.adapters.compute.gce_live import ComputeApi, GceLive
from outpost.adapters.compute.ssh import Delivery, Ssh, SshError
from outpost.adapters.metadata import AccessToken
from outpost.features.access import SERVE_HEADERS_INFO, JumpHost, PrivateAccess
from outpost.features.canary import (
    CAPS,
    Provider,
    check_network,
    check_outage,
    check_statuses,
    check_worker_vm,
    console_tail,
)
from outpost.features.jump import SshJump
from outpost.features.reconciliation import CloudCompute, CloudSetup, Reconciler
from outpost.features.registry import CoreStorage, NetworkPlan
from outpost.features.serve_cli import TailscaleCli
from outpost.features.tasks import TaskEngine
from outpost.kernel.compute import ComputeError, machine_name
from outpost.kernel.routes import task_path
from outpost.kernel.tasks import ACTIVE_STATES, State
from outpost.service import run_core
from outpost.worker.start import RUN

MOUNT = Path("/var/lib/outpost")
KEYS = MOUNT / "keys"
CASES = MOUNT / "cases"
CONFIG = MOUNT / "canary.json"
LEDGER = MOUNT / "created"
LOCAL = "127.0.0.1"
# Long enough for check_cloud.py to delete the core VM first.
DEADLINE_SECONDS = 480
OUTAGE_SECONDS = 120


def tell(event):
    print(f"@{json.dumps(event)}", flush=True)


def created():
    """The name of every worker VM this run asked for."""
    return LEDGER.read_text().split() if LEDGER.exists() else []


def die():
    """Crash at exactly this point."""
    os.kill(os.getpid(), signal.SIGKILL)
    while True:  # On some systems this thread goes on for some milliseconds.
        sleep(1)


class CanaryTransport(GceLive):
    """Enforce the caps, inspect each VM, and crash on request."""

    def __init__(self, api, ssh, seconds, *, mode=None, crash=None):
        super().__init__(api, Delivery(ssh))
        self._seconds = seconds
        self._mode = mode
        self._crash = crash

    def insert_instance(self, project, zone, name, body):
        alive = self.list_instances(project, zone)
        if len(created()) >= CAPS.workers or len(alive) >= CAPS.alive:
            raise GceError("the canary's VM cap is reached")
        if not 0 < self._seconds <= CAPS.worker_seconds:
            raise GceError("the canary's VM lifetime cap is exceeded")
        self._place = project, zone
        if self._crash == "before":
            die()
        with LEDGER.open("a") as ledger:
            ledger.write(f"{name}\n")
            ledger.flush()
            os.fsync(ledger.fileno())
        try:
            row = super().insert_instance(project, zone, name, body)
        except ComputeError as error:  # The adapter hides this status and reason.
            print(f"Worker VM creation: {error}")
            raise
        if self._crash == "after":
            die()
        self._inspect(name, row)
        print(f"PASS worker VM {name}: private, no identity, provider deadline")
        return row

    def bootstrap(self, machine, runtime, payload):
        if self._mode is not None:
            runtime = f"/opt/outpost/scripts/cloud_worker.py {self._mode}"
        # A lost create reply leaves a VM that nothing has inspected yet.
        self._inspect(machine.name, self._api.get(*self._place, machine.name))
        try:
            super().bootstrap(machine, runtime, payload)
        except (ComputeError, OSError):
            self._show_console(machine)  # The adapter deletes this VM next.
            raise

    def _inspect(self, name, row):
        try:
            check_worker_vm(row, self._seconds)
        except AssertionError as error:  # The adapter hides this reason too.
            print(f"FAIL worker VM {name}: {error or 'unsafe setting'}")
            raise

    def _show_console(self, machine):
        try:
            text = self._api.console(*self._place, machine.name)
        except (ComputeError, OSError) as error:
            text = f"unavailable: {type(error).__name__}"
        print(console_tail(machine.name, text))


def show_log(site, session):
    """The log goes with its VM, so read it before each deletion."""
    if log := site.read(session, "log"):
        print(f"Worker log: {log[-2000:]}", flush=True)


class Backend(CloudCompute):
    """Cloud workers, with what the shared checks need to see of them."""

    def __init__(self, engine, site, setup):
        super().__init__(
            engine,
            setup.adapter,
            address=setup.address,
            port=setup.port,
            pin=setup.pin,
        )
        self._site = site
        self._setup = setup

    def launch(self, assignment, request, token):
        self.token = token
        super().launch(assignment, request, token)

    def delete(self, session_id):
        show_log(self._site, session_id)
        super().delete(session_id)

    def target(self):
        return self._setup.address, self._setup.port, self._setup.pin

    def report(self, session):
        text = self._site.read(session, "report")
        if text:
            return json.loads(text)
        if log := self._site.read(session, "log"):
            raise RuntimeError(f"The scripted worker stopped: {log[-2000:]}")
        sleep(3)
        return None

    def idle(self):
        return not self._setup.adapter.list_owned()

    def check_removed(self, session):
        assert self._site.instance(session) is None
        print("PASS worker VM removed")

    def close(self):
        self._setup.close()


class Setup(CloudSetup):
    def compose(self, engine):
        backend = Backend(engine, self.site, self)
        return backend, Reconciler(engine, self.adapter)

    def close(self):
        for machine in self.adapter.list_owned():
            show_log(self.site, machine.session_id)
            self.adapter.delete(machine.session_id)


class CloudSite:
    """Run the checks shared with check_local on worker VMs."""

    seconds = 900  # For one task with the real agent, including the VM boot.
    wait = 300
    owner_port = cloud_worker.OWNER_PORT
    joined = False  # Whether the core has tried to join the tailnet.

    def __init__(self, config):
        plan = NetworkPlan(config["project"], zone=config["zone"])
        self.address, self.worker_port = plan.worker_listener
        self.config = config
        self.api = ComputeApi(AccessToken())
        self.ssh = Ssh(
            KEYS / "id",
            KEYS / "hosts",
            lambda name: self.api.host_key(plan.project, plan.zone, name),
        )
        key = " ".join((KEYS / "id.pub").read_text().split()[:2])
        root = f"projects/{plan.project}"
        self.policy = {
            "installation_id": config["installation"],
            "project": plan.project,
            "zone": plan.zone,
            "image": f"{root}/global/images/{config['image']}",
            "network": f"{root}/global/networks/{plan.network}",
            "subnet": f"{root}/regions/{plan.region}/subnetworks/{plan.worker_subnet}",
            "core_address": self.address,
            "core_ssh_key": key,
            "machine_type": CAPS.machine_type,
        }

    def adapter(self, seconds=CAPS.worker_seconds, **options):
        policy = GcePolicy.model_validate(self.policy | {"deadline_seconds": seconds})
        return Gce(policy, CanaryTransport(self.api, self.ssh, seconds, **options))

    def setup(self, pin, **options):
        made = Setup(self.adapter(**options), self.address, self.worker_port, pin)
        object.__setattr__(made, "site", self)  # The dataclass is frozen.
        return made

    def agent(self):
        return lambda endpoint, pin: self.setup(pin)

    def scripted(self, root, mode):
        return lambda endpoint, pin: self.setup(pin, mode=mode)

    def name(self, session):
        return machine_name(self.policy["installation_id"], session)

    def instance(self, session):
        policy = self.policy
        return self.api.get(policy["project"], policy["zone"], self.name(session))

    def private_address(self, session):
        (machine,) = self.adapter().list(session)
        return machine.private_address

    def read(self, session, name):
        """Return the text of one file in the worker's run folder, if any."""
        try:
            data = self.ssh.run(
                self.name(session),
                self.private_address(session),
                *("cat", str(RUN / name)),
            )
        except (SshError, GceError, ValueError):
            return ""
        return data.decode(errors="replace")


def http(port, path, *, method="GET", body=None, **headers):
    client = HTTPConnection(LOCAL, port, timeout=90)
    try:
        client.request(
            method, path, body, {k.replace("_", "-"): v for k, v in headers.items()}
        )
        reply = client.getresponse()
        return reply.status, reply.read()
    finally:
        client.close()


def owner_checks(site, port, owner):
    """Repeat the owner boundary's refusals against the live listeners."""
    bearer = {"Authorization": f"Bearer {owner}"}
    served = {
        "Tailscale_User_Login": site.config["owner_login"],
        "Tailscale_Headers_Info": SERVE_HEADERS_INFO,
    }
    active = "/tasks/1/access/session"
    check_statuses(
        {
            "owner": http(port, "/tasks/1", **bearer)[0],
            "no_bearer": http(port, "/tasks/1")[0],
            "no_identity": http(port, active, **bearer)[0],
            "wrong_identity": http(
                port,
                active,
                **bearer,
                **(served | {"Tailscale_User_Login": "other@example.org"}),
            )[0],
            "funnel": http(
                port, active, **bearer, **served, Tailscale_Funnel_Request="?1"
            )[0],
            "identity_alone": http(port, active, **served)[0],
        },
        dict(
            owner=200,
            no_bearer=401,
            no_identity=403,
            wrong_identity=403,
            funnel=403,
            identity_alone=401,
        ),
    )
    try:
        create_connection((site.address, port), timeout=5).close()
    except OSError:
        print("PASS owner listener absent from the private address")
    else:
        raise AssertionError("the owner listener is on the private address")
    return bearer | served


def jump_checks(port, headers, session, cancel):
    """Use a real channel, then prove that closing the session ends it."""
    root = f"/tasks/1/sessions/{session}/access"
    status, body = http(port, root, method="POST", body='{"kind":"shell"}', **headers)
    assert status == 201, f"channel refused with {status}"
    connection = json.loads(body)["connection"]
    with socket(AF_UNIX) as shell:
        shell.settimeout(30)
        shell.connect(str(KEYS / "jump" / connection))
        shell.sendall(b"cat answer.txt\n")
        assert shell.recv(64) == b"wrong\n"
        print("PASS shell channel reached the session's devcontainer")
        cancel()
        assert shell.recv(64) == b""
    assert http(port, f"{root}/{connection}", **headers)[0] == 403
    assert http(port, root, method="POST", body='{"kind":"shell"}', **headers)[0] == 403
    print("PASS cancellation closed the channel and refused another")


def tailnet_checks(site, access, port, owner, session):
    """Join the tailnet, then let the owner's own computer use the route."""
    key = KEYS / "tailnet"
    key.touch(mode=0o600)
    key.write_text(site.config["tailnet_key"])
    run = ("sudo", "-n")
    try:
        subprocess.run([*run, "systemctl", "start", "tailscaled"], check=True)
        site.joined = True
        subprocess.run(
            [
                *(*run, "tailscale", "up", f"--auth-key=file:{key}"),
                *("--hostname=outpost-canary", "--operator=outpost", "--timeout=60s"),
            ],
            check=True,
            capture_output=True,
        )
    finally:
        key.unlink()
    access.enable_serve(port, TailscaleCli())
    status = json.loads(
        subprocess.run(
            ["tailscale", "status", "--json"], check=True, capture_output=True
        ).stdout
    )
    host = status["Self"]["DNSName"].rstrip(".")
    tell({"tailnet": host, "owner": owner, "session": session})
    check_statuses(
        json.loads(sys.stdin.readline()),
        dict(tailnet_owner=200, tailnet_identity=200, tailnet_no_bearer=401),
    )


def leave(access, site):
    try:
        access.close()
    finally:
        if site.joined:
            # An ephemeral node goes at once. Any other key would leave one behind.
            left = subprocess.run(["tailscale", "logout"], timeout=60).returncode
            print("Remove outpost-canary by hand" if left else "Left the tailnet")


def network(root, site):
    jump = SshJump(site.ssh, site.policy["installation_id"], KEYS / "jump")
    access = PrivateAccess(
        site.config["owner_login"], JumpHost(site.private_address, jump)
    )
    try:
        with harness(
            root,
            site.scripted(root, "network"),
            Provider().routes(),
            50,
            site=site,
            access=access,
        ) as (core, remote, cli):
            backend, report = launch(root, core, cli, 50, site)
            here = cloud_worker.outside()
            assert set(here.values()) == {"open"}, f"no control from the core: {here}"
            check_network(report)
            session = core.runner.engine.get(1).session_id
            port, owner = cli.connection
            owner = owner.get_secret_value()
            headers = owner_checks(site, port, owner)
            check_statuses(
                {"worker_identity": worker_identity(backend, session)},
                {"worker_identity": 403},
            )
            if site.config["tailnet_key"]:
                tailnet_checks(site, access, port, owner, session)
            jump_checks(port, headers, session, lambda: cli("cancel", "1"))
            core.runner.tick()
            cleanup(core, backend)
            assert not remote.writes
    finally:
        leave(access, site)


def worker_identity(backend, session):
    """A valid worker token must not make a claimed owner identity acceptable."""
    script = (
        "import http.client, ssl, sys, json;"
        "a, p, path, token = json.load(sys.stdin);"
        "c = http.client.HTTPSConnection(a, p, timeout=20,"
        " context=ssl._create_unverified_context());"
        "c.request('POST', path, b'', {'Authorization': 'Bearer ' + token,"
        " 'Tailscale-User-Login': 'x'});"
        "print(c.getresponse().status)"
    )
    address, port, _ = backend.target()
    data = [address, port, task_path(1, session, "heartbeat")]
    done = subprocess.run(
        [sys.executable, "-I", "-c", script],
        input=json.dumps([*data, backend.token.get_secret_value()]).encode(),
        capture_output=True,
        check=True,
        timeout=30,
    )
    return int(done.stdout)


class StoredRemote(Remote):
    """A fake GitHub that outlives the core process, as the real one does."""

    path = None

    def save(self):
        pending = self.path.with_suffix(".tmp")
        pending.write_bytes(pickle.dumps(self))
        pending.replace(self.path)

    def apply(self, token, target, bundle):
        super().apply(token, target, bundle)
        self.save()


class CoreProcess:
    """The real service in its own process, so that a kill is a real crash."""

    def __init__(self, root, site, mode):
        self.root = root
        self.site = site
        self.mode = mode
        self.process = None
        self.pin = CoreStorage.open(root, require_mount=root == MOUNT).identity.pin
        self.engine = TaskEngine(root / "tasks.db")
        self.engine.set_daily_budget(500)
        self.token = root / "owner-token"
        self.token.touch(mode=0o600)
        self.token.write_text(secrets.token_hex(32) + "\n")
        remote = repository(root / "source", StoredRemote)
        remote.path = root / "remote"
        remote.save()

    @property
    def remote(self):
        return pickle.loads((self.root / "remote").read_bytes())

    def start(self, crash=""):
        command = [sys.executable, "-u", __file__, str(self.root), self.mode, crash]
        self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL)
        deadline = monotonic() + 300  # It may first delete an orphan.
        while True:
            with suppress(OSError):
                create_connection((LOCAL, self.site.owner_port), timeout=1).close()
                return
            assert self.process.poll() is None, "the core stopped at startup"
            assert monotonic() < deadline, "the core did not start"
            sleep(0.2)

    def kill(self):
        self.process.kill()
        assert self.process.wait(timeout=10) == -signal.SIGKILL
        with suppress(ConnectionRefusedError):
            create_connection((self.site.address, self.site.worker_port), timeout=2)
            raise AssertionError("the core still answers")

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=60)
            except subprocess.TimeoutExpired:
                self.process.kill()

    def cli(self, *args, prompt=""):
        url = f"http://{LOCAL}:{self.site.owner_port}"
        code, out, err = outpost(url, self.token, *args, prompt=prompt)
        assert code == 0, (out, err)
        return out

    def submit(self):
        limits = ("--seconds", "1500", "--budget-cents", "50")
        self.cli("submit", REPO, *limits, prompt="cloud check")

    def wait(self, ready, seconds, what):
        deadline = monotonic() + seconds
        while not ready(task := self.engine.get(1)):
            assert monotonic() < deadline, f"{what}: still {task.state}"
            sleep(1)
        return task


def serve_core(root, mode, crash):
    """The child process. It has no fake for compute, SSH, storage or HTTP."""
    site = CloudSite(json.loads(CONFIG.read_text()))
    storage = CoreStorage.open(root, require_mount=root == MOUNT)
    remote = pickle.loads((root / "remote").read_bytes())
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    run_core(
        storage.database,
        SecretStr((root / "owner-token").read_text().strip()),
        POLICY,
        remote.app(),
        site.setup(storage.identity.pin, mode=mode, crash=crash),
        {},
        address=site.address,
        cert=storage.identity.cert,
        key=storage.identity.key,
        stop=stop,
        owner_port=site.owner_port,
        worker_port=site.worker_port,
    )


def crash(root, site, stage):
    """Kill the core around the create call and look for an orphan."""
    core = CoreProcess(root, site, "budget")
    owned = site.adapter().list_owned
    try:
        core.start(crash=stage)
        core.submit()
        assert core.process.wait(timeout=300) == -signal.SIGKILL
        (intent,) = core.engine.launch_intents()
        assert not intent.acknowledged
        assert len(owned()) == (stage == "after")
        core.start()
        deadline = monotonic() + 120
        while owned():
            assert monotonic() < deadline, "the orphan was not removed"
            sleep(2)
        sleep(10)  # Several ticks, in which a second VM would appear.
        assert not owned() and core.engine.get(1).state == State.STARTING
        core.cli("cancel", "1")
        core.wait(lambda task: task.cleaned, 120, "cleanup")
        assert created().count(site.name(intent.session_id)) == (stage == "after")
        print(f"PASS crash {stage} creation: no orphan and no second VM")
    finally:
        core.stop()


def finished(task):
    """The core removes the VM first, so SHIPPING can outlast the cleanup."""
    return task.cleaned and task.state not in (*ACTIVE_STATES, State.SHIPPING)


def outage(root, site):
    core = CoreProcess(root, site, "outage")
    try:
        core.start()
        core.submit()
        core.wait(lambda task: task.state == State.RUNNING, 420, "startup")
        sleep(12)  # At least two heartbeats.
        session = core.engine.get(1).session_id
        killed = time()
        core.kill()
        print(f"Core killed. Waiting {OUTAGE_SECONDS} seconds", flush=True)
        while time() - killed < OUTAGE_SECONDS:
            sleep(1)
        assert site.instance(session) is not None, "the worker VM is gone"
        back = time()
        core.start()
        heard = core.wait(lambda task: task.last_contact > back, 60, "contact")
        done = core.wait(finished, 300, "completion")
        check_outage(
            [event.state for event in core.engine.history(1)],
            down=back - killed,
            contact=heard.last_contact,
            back=back,
        )
        assert done.session_id == session and site.instance(session) is None
        assert core.remote.writes == ["push", "draft"]
        core.stop()
        kept = CoreStorage.open(root, require_mount=True)
        assert kept.identity.pin == core.pin
        print("PASS database, accepted work and gateway pin kept on the data disk")
    except BaseException:
        for machine in site.adapter().list_owned():
            show_log(site, machine.session_id)
        raise
    finally:
        core.stop()


def deadline(site):
    """Leave one VM for the provider to delete after this core is gone."""
    session = uuid4().hex
    site.adapter(DEADLINE_SECONDS).create(session)
    tell({"deadline": site.name(session), "seconds": DEADLINE_SECONDS})


def main():
    if not __debug__:
        raise RuntimeError("Canary requires Python assertions")
    config = json.loads(sys.stdin.readline())
    # The checks run the installed "outpost" command, which SSH's PATH lacks.
    os.environ["PATH"] = f"{Path(sys.executable).parent}:{os.environ['PATH']}"
    for folder in (KEYS, CASES):
        folder.mkdir(mode=0o700)
    CONFIG.touch(mode=0o600)
    CONFIG.write_text(json.dumps(config | {"tailnet_key": ""}))
    keygen = ("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(KEYS / "id"))
    subprocess.run(keygen, check=True)
    site = CloudSite(config)
    step("L11: real OpenCode with a fake provider")
    normal(CASES / "agent", site)
    for case in BUDGET_CASES:
        step(f"L13: budget {case[0]} of {case[1]}")
        budget(CASES / f"budget-{case[0]}-{case[1]}", *case, site)
    step("L13: refusals")
    token = attack(CASES / "attack", site)
    step("L13: silence after a restart")
    restart(CASES / "restart", token, site)
    step("C05: network and private access")
    network(CASES / "network", site)
    for stage in ("before", "after"):
        step(f"C05: core crash {stage} creation")
        crash(CASES / f"crash-{stage}", site, stage)
    step("C05: two-minute core outage")
    outage(MOUNT, site)
    step("C05: provider deadline")
    deadline(site)


def step(title):
    print(f"\n== {title}", flush=True)


if __name__ == "__main__":
    logging.basicConfig()
    if len(sys.argv) == 4:
        serve_core(Path(sys.argv[1]), sys.argv[2], sys.argv[3] or None)
    else:
        main()
