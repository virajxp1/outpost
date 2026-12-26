"""The live Compute Engine transport, guest setup and channels with local doubles."""

import json
import os
import subprocess
import sys
from collections.abc import Callable, Generator, Mapping
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from socket import AF_UNIX, SHUT_WR, socket
from tempfile import TemporaryDirectory
from typing import cast

import pytest
from support import Clock
from test_compute_contract import (
    CORE_KEY,
    INSTALLATION,
    OTHER_SESSION,
    SESSION,
    TOKEN,
    make_job,
    make_policy,
)

from outpost.adapters.compute import gce_live
from outpost.adapters.compute.gce import AmbiguousCreate, Gce, GceError
from outpost.adapters.compute.gce_live import ApiError, ComputeApi, GceLive
from outpost.adapters.compute.ssh import Delivery, Ssh, SshError
from outpost.adapters.metadata import AccessToken
from outpost.features.access import AccessKind, JumpTarget, ServeSpec
from outpost.features.jump import SshJump
from outpost.features.serve_cli import TailscaleCli
from outpost.kernel.compute import Machine, labels_for, machine_name
from outpost.worker import attach, guest, start

PROJECT, ZONE = "outpost-test-123", "us-central1-a"
NAME = machine_name(INSTALLATION, SESSION)
ENCODED = CORE_KEY.split()[1]
SECRET = "access-token-sentinel"


@dataclass
class Answer:
    status: int
    data: bytes

    def read(self, amt: int, /) -> bytes:
        return self.data[:amt]


@dataclass
class ApiDouble:
    """Compute Engine's v1 paths, operations and pages for one zone."""

    instances: dict[str, dict[str, object]] = field(
        default_factory=dict[str, dict[str, object]]
    )
    calls: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    headers: list[Mapping[str, str]] = field(default_factory=list[Mapping[str, str]])
    lose: str = ""  # Drop the reply to this method after applying it.
    refuse: dict[str, tuple[int, str]] = field(
        default_factory=dict[str, tuple[int, str]]
    )
    recover: int = 0  # The call number from which nothing is refused.
    operation_error: str = ""
    slow: int = 0
    page: int = 500
    keep: bool = False
    _answer: Answer = field(default_factory=lambda: Answer(200, b"{}"))

    def __call__(self) -> "ApiDouble":
        return self

    def close(self) -> None:
        pass

    def getresponse(self) -> Answer:
        return self._answer

    def _set(self, status: int, value: object) -> None:
        self._answer = Answer(status, json.dumps(value).encode())

    def request(
        self, method: str, url: str, body: bytes | None, headers: Mapping[str, str]
    ) -> None:
        self.calls.append((method, url))
        self.headers.append(headers)
        if len(self.calls) == self.recover:
            self.refuse.clear()
        if method in self.refuse:
            status, reason = self.refuse[method]
            self._set(status, {"error": {"errors": [{"reason": reason}]}})
            return
        root = f"/compute/v1/projects/{PROJECT}/zones/{ZONE}/"
        assert url.startswith(root)
        path, _, query = url.removeprefix(root).partition("?")
        kind, _, name = path.partition("/")
        if kind == "operations":
            self.slow -= 1
            self._set(200, self._operation())
        elif method == "POST":
            row = cast(dict[str, object], json.loads(body or b""))
            self.instances[cast(str, row["name"])] = row | {
                "networkInterfaces": [{"networkIP": "10.42.1.5"}]
            }
            self._set(200, self._operation())
        elif method == "DELETE":
            if name not in self.instances:
                self._set(404, {})
            else:
                if not self.keep:
                    del self.instances[name]
                self._set(200, self._operation())
        elif name:
            row = self.instances.get(name)
            self._set(200 if row else 404, row or {})
        else:
            self._list(query)
        if method == self.lose:
            raise HTTPException

    def _operation(self) -> dict[str, object]:
        if self.slow > 0:
            return {"name": "operation-1", "status": "RUNNING"}
        done: dict[str, object] = {"name": "operation-1", "status": "DONE"}
        if self.operation_error:
            done |= {
                "error": {"errors": [{"code": self.operation_error}]},
                "httpErrorStatusCode": 503,
            }
        return done

    def _list(self, query: str) -> None:
        offset = int(query.partition("pageToken=")[2] or 0)
        rows = list(self.instances.values())[offset : offset + self.page]
        after = offset + self.page
        more = {"nextPageToken": str(after)} if after < len(self.instances) else {}
        # The API omits "items" for an empty zone.
        self._set(200, ({"items": rows} if rows else {}) | more)


def compute(double: ApiDouble, clock: Clock | None = None) -> ComputeApi:
    timer = clock or Clock()

    def pause(seconds: float) -> None:
        timer.now += seconds

    return ComputeApi(lambda: SECRET, connect=double, clock=timer, pause=pause)


class Recorder:
    def __init__(self) -> None:
        self.jobs: list[tuple[str, str, bytes]] = []

    def deliver(self, machine: Machine, command: str, payload: bytes) -> None:
        self.jobs.append((machine.name, command, payload))


def no_revoke(number: int, session: str) -> None:
    pytest.fail("revoked")


# COMPUTE-6
def test_live_transport_runs_one_machine_through_its_life() -> None:
    double, sent = ApiDouble(slow=2), Recorder()
    adapter = Gce(make_policy(), GceLive(compute(double), sent))
    machine = adapter.create(SESSION)
    assert machine.private_address == "10.42.1.5"
    assert adapter.create(SESSION) == machine
    assert [method for method, _ in double.calls].count("POST") == 1
    adapter.bootstrap(machine, make_job(), no_revoke)
    assert sent.jobs == [(NAME, "outpost.worker.main", make_job().encode())]
    adapter.delete(SESSION)
    assert not double.instances and adapter.list() == []
    assert all(h["Authorization"] == f"Bearer {SECRET}" for h in double.headers)
    assert TOKEN not in str(double.calls)


# COMPUTE-6
def test_list_reads_every_page() -> None:
    double = ApiDouble(page=1)
    for session in (SESSION, OTHER_SESSION):
        labels = labels_for(INSTALLATION, session)
        double.instances[session] = {"name": f"vm-{session[0]}", "labels": labels}
    rows = compute(double).list(PROJECT, ZONE)
    assert [row["name"] for row in rows] == ["vm-a", "vm-b"]


# COMPUTE-6
def test_reads_survive_a_short_outage_but_a_create_is_sent_once() -> None:
    clock = Clock()
    double = ApiDouble()
    double.refuse["GET"] = (503, "backendError")
    api = compute(double, clock)
    with pytest.raises(ApiError, match="503"):
        api.list(PROJECT, ZONE)
    assert 20 <= clock.now < 40 and len(double.calls) > 2
    double.recover = len(double.calls) + 2
    assert api.list(PROJECT, ZONE) == []

    double = ApiDouble(refuse={"GET": (403, "forbidden"), "POST": (503, "x")})
    api = compute(double)
    with pytest.raises(ApiError, match="403"):
        api.list(PROJECT, ZONE)
    with pytest.raises(AmbiguousCreate):
        api.insert(PROJECT, ZONE, NAME, {"name": NAME})
    assert [method for method, _ in double.calls] == ["GET", "POST"]


# COMPUTE-6
def test_lost_create_reply_finds_the_machine() -> None:
    double = ApiDouble(lose="POST")
    machine = Gce(make_policy(), GceLive(compute(double), Recorder())).create(SESSION)
    assert machine.name == NAME and list(double.instances) == [NAME]


# COMPUTE-6
@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"refuse": {"POST": (403, "forbidden")}}, ApiError),
        ({"refuse": {"POST": (400, "invalid")}}, ApiError),
        ({"refuse": {"POST": (409, "alreadyExists")}}, AmbiguousCreate),
        ({"refuse": {"POST": (503, "backendError")}}, AmbiguousCreate),
        ({"operation_error": "ZONE_RESOURCE_POOL_EXHAUSTED"}, AmbiguousCreate),
        ({"slow": 10_000}, AmbiguousCreate),
    ],
)
def test_create_failure_is_definite_only_when_refused(
    change: dict[str, object], error: type[Exception]
) -> None:
    double = ApiDouble()
    for name, value in change.items():
        setattr(double, name, value)
    with pytest.raises(error) as caught:
        compute(double).insert(PROJECT, ZONE, NAME, {"name": NAME})
    assert SECRET not in str(caught.value)


# COMPUTE-6
def test_delete_confirms_absence() -> None:
    double = ApiDouble()
    api = compute(double)
    api.delete(PROJECT, ZONE, NAME)  # Already absent.
    double.instances[NAME] = {"name": NAME}
    double.keep = True
    with pytest.raises(GceError, match="still exists"):
        api.delete(PROJECT, ZONE, NAME)


# COMPUTE-6
def test_api_refuses_an_oversized_or_malformed_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    double = ApiDouble(instances={NAME: {"name": NAME}})
    monkeypatch.setattr(gce_live, "_LIMIT", 4)
    with pytest.raises(GceError, match="malformed"):
        compute(double).get(PROJECT, ZONE, NAME)


# COMPUTE-6
def test_access_token_is_reused_until_shortly_before_expiry() -> None:
    clock, reads = Clock(), list[str]()

    def read(path: str) -> bytes:
        reads.append(path)
        return json.dumps({"access_token": "t", "expires_in": 3600}).encode()

    token = AccessToken(read, clock)
    assert token() == token() == "t"
    clock.now = 3299
    token()
    assert reads == ["service-accounts/default/token"]
    clock.now = 3300
    token()
    assert len(reads) == 2
    with pytest.raises(OSError, match="invalid access token reply"):
        AccessToken(lambda _: b"{}", clock)()


FAKE_SSH = """#!{python}
import os, sys
args = sys.argv[1:]
with open({log!r}, "a") as log:
    log.write(repr(args) + "\\n")
if os.path.exists({down!r}):
    sys.exit(255)
remote = args[args.index("--") + 2:]
if remote == ["true"] or remote[-1] == "check":
    sys.exit(0)
if remote[-1] == "shell":
    os.execvp("cat", ["cat"])
sys.stdout.buffer.write(sys.stdin.buffer.read())
"""


@pytest.fixture
def folder(monkeypatch: pytest.MonkeyPatch) -> Generator[Path]:
    """A short path, since a Unix socket name has a small limit."""
    with TemporaryDirectory(dir="/tmp") as name:
        path = Path(name)
        script = path / "ssh"
        script.write_text(
            FAKE_SSH.format(
                python=sys.executable, log=str(path / "log"), down=str(path / "down")
            )
        )
        script.chmod(0o700)
        monkeypatch.setenv("PATH", f"{path}:{os.environ['PATH']}")
        yield path


def ssh(folder: Path, key: Callable[[str], str | None] = lambda _: ENCODED) -> Ssh:
    clock = Clock()

    def pause(seconds: float) -> None:
        clock.now += seconds

    return Ssh(folder / "id", folder / "hosts", key, clock=clock, pause=pause)


MACHINE = Machine(
    NAME, NAME, INSTALLATION, SESSION, labels_for(INSTALLATION, SESSION), "10.42.1.5"
)


# COMPUTE-7
def test_job_is_delivered_once_over_a_pinned_connection(folder: Path) -> None:
    keys = iter([None, None, ENCODED])
    Delivery(ssh(folder, lambda _: next(keys))).deliver(
        MACHINE, "outpost.worker.main", make_job().encode()
    )
    known = (folder / "hosts" / NAME).read_text()
    assert known == f"{NAME} ssh-ed25519 {ENCODED}\n"
    log = (folder / "log").read_text()
    assert log.count("outpost.worker.start") == 1
    assert TOKEN not in log
    for option in ("StrictHostKeyChecking=yes", f"HostKeyAlias={NAME}"):
        assert log.count(option) == 2


# COMPUTE-7
def test_no_job_without_a_published_host_key(folder: Path) -> None:
    for key in (None, "x\nother ssh-ed25519 key"):

        def published(_: str, value: str | None = key) -> str | None:
            return value

        with pytest.raises(SshError):
            Delivery(ssh(folder, published)).deliver(MACHINE, "m", b"job")
    (folder / "down").touch()
    with pytest.raises(SshError, match="reachable in time"):
        Delivery(ssh(folder)).deliver(MACHINE, "m", b"job")
    assert "worker.start" not in (folder / "log").read_text()


# ACCESS-7
def test_channel_bridges_until_it_is_closed(folder: Path) -> None:
    jump = SshJump(ssh(folder), INSTALLATION, folder / "jump")
    target = JumpTarget(1, SESSION, "10.42.1.5", AccessKind.SHELL)
    connection = jump.open(target)
    path = folder / "jump" / connection
    assert path.stat().st_mode & 0o777 == 0o600
    with socket(AF_UNIX) as client:
        client.settimeout(10)
        client.connect(str(path))
        client.sendall(b"echo")
        assert client.recv(16) == b"echo"
        jump.close(connection)
        assert client.recv(16) == b""  # Closing ends a channel in use.
    assert not path.exists()
    jump.close(connection)

    port = jump.open(JumpTarget(1, SESSION, "10.42.1.5", AccessKind.PORT, 8000))
    with socket(AF_UNIX) as client:
        client.settimeout(10)
        client.connect(str(folder / "jump" / port))
        client.sendall(b"x")
        client.shutdown(SHUT_WR)
        assert client.recv(16) == b"x"
    assert f"'{SESSION}', 'port', '8000'" in (folder / "log").read_text()
    jump.close(port)

    jump.open(target)
    SshJump(ssh(folder), INSTALLATION, folder / "jump").reclaim()
    assert not (folder / "jump").exists()
    (folder / "down").touch()
    with pytest.raises(SshError):
        jump.open(target)


# ACCESS-7
def test_attach_reaches_only_the_session_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = "a" * 64 + "\n"

    def run(args: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        assert f"label=outpost.session={SESSION}" in args
        return subprocess.CompletedProcess(args, 0, output)

    monkeypatch.setattr(subprocess, "run", run)
    base = ["docker", "exec", "-i", "-w", "/workspace", "a" * 64]
    assert attach.command(SESSION, "check") == []
    assert attach.command(SESSION, "shell") == [*base, "sh"]
    assert attach.command(SESSION, "agent") == [*base, "nc", "127.0.0.1", "4096"]
    assert attach.command(SESSION, "port", "80") == [*base, "nc", "127.0.0.1", "80"]
    for bad in (("shell", "80"), ("port", None), ("port", "0"), ("port", "x")):
        with pytest.raises(ValueError):
            attach.command(SESSION, *bad)
    with pytest.raises(ValueError):
        attach.command("*", "shell")
    output *= 2
    with pytest.raises(ValueError, match="no single"):
        attach.command(SESSION, "shell")


# ACCESS-7
def test_serve_cli_removes_only_its_own_route() -> None:
    calls: list[tuple[str, ...]] = []
    serve = TailscaleCli(lambda command: calls.append(tuple(command)))
    serve.disable()
    assert calls == []
    spec = ServeSpec(owner_port=8080, https_port=8443)
    serve.enable(spec)
    serve.disable()
    assert calls == [spec.arguments, ("tailscale", "serve", "--https=8443", "off")]


# COMPUTE-7
def test_guest_starts_one_worker_with_the_job_on_stdin(tmp_path: Path) -> None:
    out = tmp_path / "out"
    copy = f"import sys; open({str(out)!r}, 'w').write(sys.stdin.read())"
    start.start([sys.executable, "-c", copy], b"job", folder=tmp_path)
    for _ in range(100):
        if out.exists() and out.read_text():
            break
        subprocess.run(["sleep", "0.1"], check=True)
    assert out.read_text() == "job"
    with pytest.raises(FileExistsError):
        start.start([sys.executable, "-c", copy], b"job", folder=tmp_path)
    for job in (b"", b"x" * (start.MAX_JOB + 1)):
        with pytest.raises(ValueError):
            start.start(["true"], job, folder=tmp_path / "other")


class GuestDouble:
    def __init__(self, etc: Path) -> None:
        self.etc = etc
        self.calls: list[tuple[str, ...]] = []
        self.rules = ""
        self.disks: list[dict[str, object]] = []
        self.signatures: list[str] = []

    def __call__(self, *command: str, data: str = "") -> str:
        self.calls.append(command)
        if command[0] == "ssh-keygen":
            path = Path(command[-1])
            path.write_text("private")
            path.with_name(path.name + ".pub").write_text(f"{CORE_KEY} root@vm\n")
        if command[0] == "nft":
            self.rules = data
        if command[0] == "lsblk":
            return json.dumps({"blockdevices": self.disks})
        if command[0] == "wipefs":
            found = [{"type": kind} for kind in self.signatures]
            return json.dumps({"signatures": found})
        return ""


# COMPUTE-7
def test_guest_closes_metadata_and_dns_before_ssh(tmp_path: Path) -> None:
    system = GuestDouble(tmp_path)
    sent: list[tuple[str, bytes]] = []

    def put(path: str, *, method: str, body: bytes) -> bytes:
        assert method == "PUT" and not system.rules
        sent.append((path, body))
        return b""

    (tmp_path / "resolv.conf").symlink_to(tmp_path / "stub")
    guest.accept_core(CORE_KEY, tmp_path)
    guest.publish_host_key(system, tmp_path, put)
    guest.lock_down("10.42.0.2", system, tmp_path)
    assert sent == [("guest-attributes/hostkeys/ssh-ed25519", ENCODED.encode())]
    assert (tmp_path / "outpost_authorized_keys").read_text() == (
        f"restrict {CORE_KEY}\n"
    )
    assert not (tmp_path / "resolv.conf").is_symlink()
    assert "nameserver 10.42.0.2\n" in (tmp_path / "resolv.conf").read_text()
    assert "ip daddr 169.254.0.0/16 drop" in system.rules
    assert "udp dport 67 accept" in system.rules
    for key in ("ssh-rsa AAAA", f"{CORE_KEY}\nssh-ed25519 more"):
        with pytest.raises(ValueError):
            guest.accept_core(key, tmp_path)
    with pytest.raises(ValueError):
        guest.lock_down("8.8.8.8", system, tmp_path)


def no_chown(path: Path, user: str, group: str) -> None:
    pass


# COMPUTE-7
def test_only_the_core_user_may_start_tailscale(tmp_path: Path) -> None:
    system = GuestDouble(tmp_path)
    guest.allow_tailscale(system, tmp_path)
    path = tmp_path / "outpost-tailscale"
    assert path.stat().st_mode & 0o777 == 0o440
    assert system.calls == [("visudo", "-cf", str(path))]


# COMPUTE-7
def test_core_formats_only_the_named_data_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(guest, "chown", no_chown)

    system = GuestDouble(tmp_path)
    # Early in boot, lsblk can report no filesystem on a disk that has one.
    system.disks = [
        {"name": "/dev/nvme0n2", "type": "disk", "mountpoints": [None], "fstype": None}
    ]
    guest.mount_data(system, tmp_path / "data")
    device = "/dev/disk/by-id/google-outpost-core-data"
    assert [c[-1] for c in system.calls if c[0] == "mkfs.ext4"] == [device]
    assert any(c == ("mount", device, str(tmp_path / "data")) for c in system.calls)
    assert (tmp_path / "data").stat().st_mode & 0o777 == 0o700
    system.calls.clear()
    system.signatures = ["ext4"]
    guest.mount_data(system, tmp_path / "data")
    assert not [c for c in system.calls if c[0] == "mkfs.ext4"]
    system.signatures = ["xfs"]
    with pytest.raises(ValueError, match="unexpected content"):
        guest.mount_data(system, tmp_path / "data")
    system.disks = []
    with pytest.raises(ValueError, match="expected the data disk"):
        guest.mount_data(system, tmp_path / "data")
    assert not [c for c in system.calls if c[0] == "mkfs.ext4"]


# COMPUTE-7
def test_guest_retries_a_busy_metadata_server() -> None:
    clock = Clock()
    replies: list[bytes | None] = [None, None, b"ready"]

    def pause(seconds: float) -> None:
        clock.now += seconds

    def busy(path: str, **options: object) -> bytes:
        assert (path, options) == ("attributes/x", {"method": "PUT"})
        if (reply := replies.pop(0)) is None:
            raise OSError("503")
        return reply

    call = guest.patient(busy, clock=clock, pause=pause)
    assert call("attributes/x", method="PUT") == b"ready"

    def down(path: str) -> bytes:
        raise OSError("503")

    started = clock.now
    with pytest.raises(OSError, match="503"):
        guest.patient(down, clock=clock, pause=pause)("attributes/x")
    assert 60 <= clock.now - started < 70


# COMPUTE-7
def test_guest_failure_names_the_command(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_: str) -> str:
        raise subprocess.CalledProcessError(1, ("nft", "-f", "-"))

    monkeypatch.setattr(guest, "attribute", fail)
    with pytest.raises(SystemExit, match="CalledProcessError nft"):
        guest.main()


# COMPUTE-6
def test_console_is_read_from_the_provider() -> None:
    double = ApiDouble()
    double.instances[f"{NAME}/serialPort"] = {"contents": "Guest setup failed"}
    assert compute(double).console(PROJECT, ZONE, NAME) == "Guest setup failed"
