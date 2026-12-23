"""Cloud egress policy and persistent core storage, with no external calls."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from shutil import rmtree
from threading import Barrier
from typing import Any, cast

import pytest
from support import example_bundle

from outpost.adapters.git import git
from outpost.features import identity as identity_module
from outpost.features.identity import (
    IdentityDenied,
    create_gateway_identity,
    load_gateway_identity,
    open_gateway_identity,
)
from outpost.features.registry import (
    MAX_DOWNLOAD_BYTES,
    CloudDenied,
    CloudPolicy,
    CoreStorage,
    GatewayIdentity,
    NetworkPlan,
    Reply,
)
from outpost.features.tasks import TaskEngine
from outpost.kernel.layout import DATABASE, INITIALIZED, work_glob
from outpost.kernel.tasks import Signal, TaskRequest
from outpost.private import private_read

SESSION = "a" * 32
MODEL = "tester/model"


class Fetch:
    """Record registry requests and answer with fixed replies."""

    def __init__(self, replies: dict[str, Reply]) -> None:
        self.replies = replies
        self.urls: list[str] = []
        self.limits: list[int] = []
        self.methods: list[str] = []

    def __call__(self, method: str, url: str, limit: int) -> Reply:
        self.methods.append(method)
        self.urls.append(url)
        self.limits.append(limit)
        return self.replies[url]


class BoundedFetch(Fetch):
    """Read at most limit bytes, as a compliant registry adapter would."""

    def __call__(self, method: str, url: str, limit: int) -> Reply:
        self.methods.append(method)
        self.urls.append(url)
        self.limits.append(limit)
        reply = self.replies[url]
        return Reply(reply.status, reply.location, reply.body[:limit])


def policy(
    root: Path, *, models: frozenset[str] = frozenset({MODEL})
) -> tuple[CloudPolicy, GatewayIdentity]:
    storage = CoreStorage.open(root)
    return (
        CloudPolicy(
            NetworkPlan(project="outpost-test"),
            storage.identity.pin,
            models,
        ),
        storage.identity,
    )


# CLOUD-1
def test_dedicated_network_and_private_listener() -> None:
    plan = NetworkPlan(project="outpost-test")
    assert plan.network == "outpost"
    assert plan.network != "default"
    assert plan.core_subnet == "outpost-core"
    assert plan.worker_subnet == "outpost-workers"
    assert plan.core_cidr.is_private and plan.worker_cidr.is_private
    assert plan.worker_listener == ("10.42.0.2", 8443)
    assert plan.resolver == plan.core_address
    assert plan.core_address in plan.core_cidr
    assert not plan.worker_cidr.overlaps(plan.core_cidr)


# CLOUD-1
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("network", "default"),
        ("core_subnet", "default"),
        ("worker_subnet", "default"),
        ("core_cidr", IPv4Network("8.8.8.0/24")),
        ("worker_cidr", IPv4Network("8.8.8.0/24")),
        ("core_cidr", IPv4Network("10.42.0.0/30")),
        ("core_address", IPv4Address("8.8.8.8")),
        ("core_address", IPv4Address("10.42.0.1")),
        ("core_address", IPv4Address("10.42.0.254")),
        ("resolver", IPv4Address("8.8.8.8")),
        ("resolver", IPv4Address("10.42.0.1")),
        ("resolver", IPv4Address("10.42.0.3")),
        ("worker_cidr", "10.42.0.0/24"),
        ("worker_cidr", IPv4Network("10.42.1.0/32")),
        ("gateway_port", 80),
        ("project", "OUTPOST"),
    ],
)
def test_refuse_unsafe_network_values(field: str, value: object) -> None:
    plan = NetworkPlan(project="outpost-test")
    with pytest.raises(CloudDenied):
        replace(plan, **{field: value})


# CLOUD-1
def test_refuse_overlapping_network() -> None:
    plan = NetworkPlan(project="outpost-test")
    with pytest.raises(CloudDenied):
        replace(plan, worker_cidr=plan.core_cidr)


# CLOUD-2
def test_resolution_only_through_core_resolver(tmp_path: Path) -> None:
    network = NetworkPlan(project="outpost-test")
    cloud, _ = policy(tmp_path / "core")
    assert cloud.resolve("ghcr.io", via=network.resolver) == "ghcr.io"
    with pytest.raises(CloudDenied):
        cloud.resolve("evil.example", via=network.resolver)
    with pytest.raises(CloudDenied):
        cloud.resolve("ghcr.io", via=IPv4Address("8.8.8.8"))
    with pytest.raises(CloudDenied):
        cloud.resolve("169.254.169.254", via=network.resolver)
    for host in ("127.1", "0x7f.0.0.1", "0177.0.0.1"):
        with pytest.raises(CloudDenied):
            cloud.resolve(host, via=network.resolver)
        with pytest.raises(CloudDenied):
            CloudPolicy(network, cloud.pin, {MODEL}, registries={host})
    with pytest.raises(CloudDenied):
        CloudPolicy(network, cloud.pin, {MODEL}, registries={"169.254.169.254"})


# CLOUD-3
def test_permitted_download_follows_allowlisted_redirect(tmp_path: Path) -> None:
    cloud, _ = policy(tmp_path / "core")
    start = "https://ghcr.io/v2/tester/sample/manifests/latest"
    blob = "https://pkg-containers.githubusercontent.com/blobs/1?sig=abc"
    fetch = Fetch(
        {
            start: Reply(302, location=blob),
            blob: Reply(200, body=b"manifest"),
        }
    )
    download = cloud.download(start, fetch)
    assert download.url == blob
    assert download.data == b"manifest"
    assert fetch.urls == [start, blob]
    assert cloud.registry_request("HEAD", start) == start


# CLOUD-3
def test_head_follows_allowlisted_redirect(tmp_path: Path) -> None:
    cloud, _ = policy(tmp_path / "core")
    start = "https://ghcr.io/v2/tester/sample/manifests/latest"
    target = "https://pkg-containers.githubusercontent.com/blobs/1?sig=abc"
    fetch = Fetch({start: Reply(302, location=target), target: Reply(200)})
    result = cloud.request("HEAD", start, fetch)
    assert result.url == target and result.data == b""
    assert fetch.urls == [start, target]
    assert fetch.methods == ["HEAD", "HEAD"]


# CLOUD-3
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_refuse_registry_uploads(tmp_path: Path, method: str) -> None:
    cloud, _ = policy(tmp_path / "core")
    with pytest.raises(CloudDenied):
        cloud.registry_request(
            method, "https://ghcr.io/v2/tester/sample/manifests/latest"
        )


# CLOUD-3
@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/v2/",
        "https://ghcr.io.evil.example/v2/",
        "https://169.254.169.254/latest/meta-data/",
        "http://ghcr.io/v2/",
        "https://ghcr.io:444/v2/",
        "https://token@ghcr.io/v2/",
        "https://ghcr.io/v2/#fragment",
        "https://ghcr.io/v2/#",
        "HTTPS://ghcr.io/v2/",
        "ftp://ghcr.io/v2/",
    ],
)
def test_refuse_out_of_policy_endpoints(tmp_path: Path, url: str) -> None:
    cloud, _ = policy(tmp_path / "core")
    with pytest.raises(CloudDenied):
        cloud.registry_request("GET", url)


# CLOUD-3
def test_refuse_redirect_outside_allowlist(tmp_path: Path) -> None:
    cloud, _ = policy(tmp_path / "core")
    start = "https://ghcr.io/v2/tester/sample/manifests/latest"
    fetch = Fetch(
        {
            start: Reply(302, location="https://evil.example/blob"),
        }
    )
    with pytest.raises(CloudDenied):
        cloud.download(start, fetch)
    assert fetch.urls == [start]
    loop = Fetch({start: Reply(302, location=start)})
    with pytest.raises(CloudDenied):
        cloud.download(start, loop)
    equivalent = Fetch(
        {
            start: Reply(
                302,
                location="https://ghcr.io:443/v2/tester/sample/manifests/latest",
            )
        }
    )
    with pytest.raises(CloudDenied):
        cloud.download(start, equivalent)
    assert equivalent.urls == [start]
    missing = Fetch({start: Reply(302)})
    with pytest.raises(CloudDenied):
        cloud.download(start, missing)
    malformed = Fetch({start: Reply(302, location="http://[::1/")})
    with pytest.raises(CloudDenied):
        cloud.download(start, malformed)


# CLOUD-3
def test_redirect_limit_and_download_size(tmp_path: Path) -> None:
    cloud, _ = policy(tmp_path / "core")
    urls = [f"https://ghcr.io/v2/tester/sample/{index}" for index in range(7)]
    allowed = {urls[index]: Reply(302, location=urls[index + 1]) for index in range(5)}
    allowed[urls[5]] = Reply(200, body=b"ok")
    fetch = Fetch(allowed)
    assert cloud.download(urls[0], fetch).url == urls[5]
    assert fetch.urls == urls[:6]
    assert fetch.limits == [MAX_DOWNLOAD_BYTES + 1] * 6
    too_many = {urls[index]: Reply(302, location=urls[index + 1]) for index in range(6)}
    too_many[urls[6]] = Reply(200, body=b"ok")
    fetch = Fetch(too_many)
    with pytest.raises(CloudDenied):
        cloud.download(urls[0], fetch)
    assert fetch.urls == urls[:6]

    storage = CoreStorage.open(tmp_path / "limited")
    limited = CloudPolicy(
        NetworkPlan(project="outpost-test"),
        storage.identity.pin,
        {MODEL},
        max_download_bytes=4,
    )
    url = "https://ghcr.io/v2/tester/sample/blob"
    fetch = Fetch({url: Reply(200, body=b"1234")})
    assert limited.download(url, fetch).data == b"1234"
    assert fetch.limits == [5]
    with pytest.raises(CloudDenied):
        limited.download(url, Fetch({url: Reply(200, body=b"12345")}))
    bounded = BoundedFetch({url: Reply(200, body=b"12345")})
    with pytest.raises(CloudDenied):
        limited.download(url, bounded)
    assert bounded.limits == [5]
    incomplete = Fetch({url: Reply(200, body=b"12", complete=False)})
    with pytest.raises(CloudDenied):
        limited.download(url, incomplete)

    start = "https://ghcr.io/v2/tester/sample/start"
    target = "https://ghcr.io/v2/tester/sample/target"
    chained = Fetch(
        {
            start: Reply(302, location=target, body=b"12"),
            target: Reply(200, body=b"34"),
        }
    )
    assert limited.download(start, chained).data == b"34"
    assert chained.limits == [5, 3]
    over_budget = Fetch(
        {
            start: Reply(302, location=target, body=b"12"),
            target: Reply(200, body=b"345"),
        }
    )
    with pytest.raises(CloudDenied):
        limited.download(start, over_budget)
    assert over_budget.limits == [5, 3]
    exhausted = BoundedFetch(
        {
            start: Reply(302, location=target, body=b"1234"),
            target: Reply(200, body=b"x"),
        }
    )
    with pytest.raises(CloudDenied):
        limited.download(start, exhausted)
    assert exhausted.limits == [5, 1]


# CLOUD-3
def test_repr_hides_registry_urls(tmp_path: Path) -> None:
    cloud, _ = policy(tmp_path / "core")
    start = "https://ghcr.io/v2/tester/sample/start?sig=secret"
    target = "https://ghcr.io/v2/tester/sample/target?sig=secret"
    reply = Reply(302, location=target)
    download = cloud.download(
        start, Fetch({start: Reply(302, location=target), target: Reply(200)})
    )
    assert "secret" not in repr(reply) + repr(download)
    assert start not in repr(download) and target not in repr(download)


# CLOUD-4
def test_permitted_model_route_and_pinned_identity(tmp_path: Path) -> None:
    cloud, identity = policy(tmp_path / "core")
    route = cloud.model_route(1, SESSION, MODEL)
    assert route == f"https://10.42.0.2:8443/tasks/1/{SESSION}/model"
    assert cloud.authorize_model("POST", route, pin=identity.pin, model=MODEL) == route
    cloud.verify_pin(identity.pin)


# CLOUD-4
@pytest.mark.parametrize(
    "pin",
    [
        "0" * 64,
        "A" * 64,
        "a" * 63,
        "",
        "z" * 64,
    ],
)
def test_refuse_untrusted_pins(tmp_path: Path, pin: str) -> None:
    cloud, _ = policy(tmp_path / "core")
    with pytest.raises(CloudDenied):
        cloud.verify_pin(pin)


# CLOUD-4
def test_refuse_model_outside_policy(tmp_path: Path) -> None:
    cloud, identity = policy(tmp_path / "core")
    route = cloud.model_route(1, SESSION, MODEL)
    with pytest.raises(CloudDenied):
        cloud.authorize_model("POST", route, pin=identity.pin, model="other/model")
    with pytest.raises(CloudDenied):
        cloud.authorize_model("GET", route, pin=identity.pin, model=MODEL)
    with pytest.raises(CloudDenied):
        cloud.authorize_model(
            "POST",
            f"https://example.com:8443/tasks/1/{SESSION}/model",
            pin=identity.pin,
            model=MODEL,
        )
    with pytest.raises(CloudDenied):
        cloud.authorize_model(
            "POST",
            f"https://10.42.0.2:8443/tasks/1/{SESSION}/base",
            pin=identity.pin,
            model=MODEL,
        )
    with pytest.raises(CloudDenied):
        cloud.model_route(1, SESSION, "other/model")
    for model in ("../x", "a/.."):
        with pytest.raises(CloudDenied):
            cloud.model_route(1, SESSION, model)


# CLOUD-4
def test_refuse_invalid_policy_inputs(tmp_path: Path) -> None:
    network = NetworkPlan(project="outpost-test")
    cloud, identity = policy(tmp_path / "core")
    with pytest.raises(CloudDenied):
        CloudPolicy(cast(Any, object()), identity.pin, {MODEL})
    with pytest.raises(CloudDenied):
        CloudPolicy(network, identity.pin, cast(Any, None))
    with pytest.raises(CloudDenied):
        CloudPolicy(network, identity.pin, cast(Any, MODEL))
    with pytest.raises(CloudDenied):
        CloudPolicy(network, identity.pin, {MODEL}, registries=cast(Any, None))
    with pytest.raises(CloudDenied):
        CloudPolicy(network, identity.pin, {MODEL}, registries=cast(Any, "ghcr.io"))
    assert cloud.network == network


# CLOUD-5
@pytest.mark.usefixtures("validation_cli")
def test_restart_retains_core_state(tmp_path: Path) -> None:
    root = tmp_path / "disk"
    storage = CoreStorage.open(root)
    base, tip, bundle = example_bundle()
    engine = TaskEngine(storage.database, capacity=1, admit=lambda _: base)
    engine.set_daily_budget(100)
    request = TaskRequest(
        repository="tester/sample",
        prompt="retained",
        budget_cents=10,
        time_limit_seconds=120,
    )
    engine.submit(request)
    task = engine.claim()
    assert task is not None and task.session_id is not None
    session = task.session_id
    token = engine.issue_token(1, session).get_secret_value()
    engine.worker_contact(1, session, token, Signal.READY)
    engine.save_checkpoint(
        1,
        session,
        token,
        BytesIO(bundle),
        max_bytes=65536,
        max_commits=1,
    )

    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "--template=", "--object-format=sha1", "-b", "main")
    (source / "README").write_text("retained\n")
    git(source, "add", "README")
    git(
        source,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.org",
        "commit",
        "-m",
        "retained",
    )
    mirror = storage.mirrors / "sample.git"
    mirror.mkdir(mode=0o700)
    git(mirror, "init", "--bare", "--template=", "--object-format=sha1", "-b", "main")
    git(mirror, "fetch", str(source), "HEAD:refs/heads/main")
    mirror_tip = git(mirror, "rev-parse", "refs/heads/main")
    cert = storage.identity.cert.read_bytes()
    key = storage.identity.key.read_bytes()

    reopened = CoreStorage.open(root)
    assert reopened.database == storage.database
    restored = TaskEngine(reopened.database, create=False)
    assert restored.get(1).request == request
    work = restored.checkpoint(1)
    assert work is not None and work.tip == tip and work.intact()
    assert (
        git(reopened.mirrors / "sample.git", "rev-parse", "refs/heads/main")
        == mirror_tip
    )
    assert reopened.identity.pin == storage.identity.pin
    assert reopened.identity.cert.read_bytes() == cert
    assert reopened.identity.key.read_bytes() == key
    assert reopened.identity.cert.stat().st_mode & 0o777 == 0o600
    assert reopened.identity.key.stat().st_mode & 0o777 == 0o600
    assert reopened.gateway.stat().st_mode & 0o777 == 0o700
    (artifact,) = root.glob(f"{work_glob(DATABASE)}/*.bundle")
    assert artifact.stat().st_mode & 0o077 == 0


# CLOUD-5
def test_storage_refuses_unsafe_or_damaged_identity(tmp_path: Path) -> None:
    target = tmp_path / "real"
    target.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(CloudDenied):
        CoreStorage.open(link)
    public = tmp_path / "public"
    public.mkdir(mode=0o755)
    public.chmod(0o755)
    with pytest.raises(CloudDenied):
        CoreStorage.open(public)

    root = tmp_path / "damaged"
    storage = CoreStorage.open(root)
    (storage.gateway / "key").unlink()
    with pytest.raises(CloudDenied):
        CoreStorage.open(root)


# CLOUD-5
def test_storage_refuses_damaged_identity_and_linked_state(tmp_path: Path) -> None:
    other = CoreStorage.open(tmp_path / "other")
    mismatch = tmp_path / "mismatch"
    storage = CoreStorage.open(mismatch)
    storage.identity.key.write_bytes(other.identity.key.read_bytes())
    with pytest.raises(CloudDenied):
        CoreStorage.open(mismatch)

    truncated = tmp_path / "truncated"
    storage = CoreStorage.open(truncated)
    storage.identity.key.write_text("-----BEGIN PRIVATE KEY-----\n")
    with pytest.raises(CloudDenied):
        CoreStorage.open(truncated)

    garbage_cert = tmp_path / "cert"
    storage = CoreStorage.open(garbage_cert)
    storage.identity.cert.write_text(
        "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n"
    )
    with pytest.raises(CloudDenied):
        CoreStorage.open(garbage_cert)

    linked_gateway = tmp_path / "linked-gateway"
    storage = CoreStorage.open(linked_gateway)
    real_gateway = linked_gateway / "real-gateway"
    storage.gateway.rename(real_gateway)
    storage.gateway.symlink_to(real_gateway)
    with pytest.raises(CloudDenied):
        CoreStorage.open(linked_gateway)

    linked_db = tmp_path / "linked-db"
    storage = CoreStorage.open(linked_db)
    outside_db = tmp_path / "outside.db"
    outside_db.write_bytes(b"")
    outside_db.chmod(0o600)
    storage.database.unlink()
    storage.database.symlink_to(outside_db)
    with pytest.raises(CloudDenied):
        CoreStorage.open(linked_db)

    linked_work = tmp_path / "linked-work"
    CoreStorage.open(linked_work)
    outside_work = tmp_path / "outside-work"
    outside_work.mkdir(mode=0o700)
    (linked_work / f"{DATABASE}.work-test").symlink_to(outside_work)
    with pytest.raises(CloudDenied):
        CoreStorage.open(linked_work)

    public_db = tmp_path / "public-db"
    storage = CoreStorage.open(public_db)
    storage.database.write_bytes(b"")
    storage.database.chmod(0o644)
    with pytest.raises(CloudDenied):
        CoreStorage.open(public_db)


# CLOUD-5
def test_storage_refuses_missing_durable_state(tmp_path: Path) -> None:
    missing_gateway = tmp_path / "missing-gateway"
    storage = CoreStorage.open(missing_gateway)
    storage.database.write_bytes(b"state")
    rmtree(storage.gateway)
    with pytest.raises(CloudDenied):
        CoreStorage.open(missing_gateway)

    missing_db = tmp_path / "missing-db"
    storage = CoreStorage.open(missing_db)
    assert storage.database.stat().st_mode & 0o777 == 0o600
    storage.database.unlink()
    with pytest.raises(CloudDenied):
        CoreStorage.open(missing_db)

    backup_root = tmp_path / "backup"
    storage = CoreStorage.open(backup_root)
    backup = backup_root / ".gateway-backup-deadbeef"
    storage.gateway.rename(backup)
    with pytest.raises(CloudDenied):
        CoreStorage.open(backup_root)
    assert backup.is_dir()

    marker_root = tmp_path / "marker-only"
    storage = CoreStorage.open(marker_root)
    assert (marker_root / INITIALIZED).is_file()
    rmtree(storage.gateway)
    with pytest.raises(CloudDenied):
        CoreStorage.open(marker_root)
    replaced = CoreStorage.rotate(marker_root, days=1)
    assert CoreStorage.open(marker_root).identity.pin == replaced.identity.pin

    no_mirrors = tmp_path / "no-mirrors"
    storage = CoreStorage.open(no_mirrors)
    rmtree(storage.mirrors)
    rotated = CoreStorage.rotate(no_mirrors, days=1)
    assert rotated.mirrors.is_dir()

    corrupt = tmp_path / "empty-corrupt"
    storage = CoreStorage.open(corrupt)
    (storage.mirrors / "sample.git").mkdir(mode=0o700)
    storage.database.write_bytes(b"")
    with pytest.raises(CloudDenied):
        CoreStorage.open(corrupt)
    with pytest.raises(CloudDenied):
        CoreStorage.rotate(corrupt)


# CLOUD-5
def test_identity_cleanup_uses_literal_names_and_checks_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "parent"
    parent.mkdir(mode=0o700)
    decoy = parent / ".a-tmp-unrelated"
    decoy.mkdir(mode=0o700)
    literal = create_gateway_identity(parent / "[a]", days=1)
    assert decoy.exists() and literal.cert.is_file()

    private = tmp_path / "private-parent"
    private.mkdir(mode=0o700)
    identity = create_gateway_identity(private / "id", days=1)
    sibling = private / ".id-tmp-sibling1"
    sibling.mkdir(mode=0o700)
    private.chmod(0o755)
    with pytest.raises(IdentityDenied):
        load_gateway_identity(private / "id")
    assert sibling.exists() and identity.cert.is_file()
    private.chmod(0o700)

    manual = parent / ".manual-backup-notes"
    manual.write_text("keep")
    manual_identity = create_gateway_identity(parent / "manual", days=1)
    load_gateway_identity(parent / "manual")
    assert manual.exists() and manual_identity.cert.is_file()

    orphan = parent / "orphan"
    orphan_backup = parent / ".orphan-backup-deadbeef"
    orphan_backup.mkdir(mode=0o700)
    with pytest.raises(IdentityDenied):
        open_gateway_identity(orphan, required=lambda: False)
    assert orphan_backup.is_dir() and not orphan.exists()

    with pytest.raises(IdentityDenied):
        create_gateway_identity(parent / ".hidden", days=1)

    original = identity_module.sync_directory

    def fail_parent(path: Path) -> None:
        if path.resolve() == parent.resolve():
            raise OSError("injected")
        original(path)

    monkeypatch.setattr(identity_module, "sync_directory", fail_parent)
    with pytest.raises(IdentityDenied):
        create_gateway_identity(parent / "synced", days=1)
    monkeypatch.setattr(identity_module, "sync_directory", original)
    assert load_gateway_identity(parent / "synced").cert.is_file()


# CLOUD-5
def test_identity_requires_openssl_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "parent"
    parent.mkdir(mode=0o700)
    monkeypatch.delenv("PATH")
    with pytest.raises(IdentityDenied):
        create_gateway_identity(parent / "id", days=1)


# CLOUD-5
def test_open_finishes_fresh_bootstrap(tmp_path: Path) -> None:
    root = tmp_path / "bootstrap"
    root.mkdir(mode=0o700)
    (root / DATABASE).touch(mode=0o600)
    storage = CoreStorage.open(root)
    assert storage.identity.pin and storage.database.exists()


# CLOUD-5
def test_identity_creation_is_atomic(tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    parent.mkdir(mode=0o700)
    folder = parent / "identity"
    first = create_gateway_identity(folder, days=1)
    with pytest.raises(IdentityDenied):
        create_gateway_identity(folder, days=1)
    assert first.cert.is_file() and first.key.is_file()
    existing = parent / "empty"
    existing.mkdir(mode=0o700)
    with pytest.raises(IdentityDenied):
        create_gateway_identity(existing, days=1)
    assert list(existing.iterdir()) == []
    stale = parent / ".fresh-tmp-stale123"
    stale.mkdir(mode=0o700)
    (stale / "key").write_text("stale")
    fresh = create_gateway_identity(parent / "fresh", days=1)
    assert not stale.exists() and fresh.cert.is_file()


# CLOUD-5
def test_private_read_refuses_negative_limit(tmp_path: Path) -> None:
    path = tmp_path / "secret"
    path.write_bytes(b"data")
    path.chmod(0o600)
    assert private_read(path, 4) == b"data"
    with pytest.raises(PermissionError):
        private_read(path, -2)


# CLOUD-5
def test_identity_validity_and_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = identity_module.time
    expired_root = tmp_path / "expired"
    expired = CoreStorage.open(expired_root)
    future_root = tmp_path / "future"
    CoreStorage.open(future_root)
    rotatable = CoreStorage.open(tmp_path / "rotation")
    damaged_root = tmp_path / "damaged"
    damaged = CoreStorage.open(damaged_root)
    other = CoreStorage.open(tmp_path / "other")
    damaged.identity.key.write_bytes(other.identity.key.read_bytes())
    with pytest.raises(CloudDenied):
        CoreStorage.open(damaged_root)
    base = time.time()
    monkeypatch.setattr(identity_module, "time", lambda: base + 366 * 86400)
    with pytest.raises(CloudDenied):
        CoreStorage.open(expired_root)
    monkeypatch.setattr(identity_module, "time", lambda: base - 86400)
    with pytest.raises(CloudDenied):
        CoreStorage.open(future_root)
    monkeypatch.setattr(identity_module, "time", original)
    recovered = CoreStorage.rotate(expired_root, days=1)
    assert recovered.identity.pin != expired.identity.pin
    assert CoreStorage.open(expired_root).identity.pin == recovered.identity.pin
    fixed = CoreStorage.rotate(damaged_root, days=1)
    assert fixed.identity.pin != damaged.identity.pin
    assert CoreStorage.open(damaged_root).identity.pin == fixed.identity.pin
    rotation_root = tmp_path / "rotation-valid"
    rotatable = CoreStorage.open(rotation_root)
    rotatable.gateway.chmod(0o500)
    rotated = rotatable.rotate_identity(days=1)
    assert rotated.identity.pin != rotatable.identity.pin
    assert CoreStorage.open(rotation_root).identity.pin == rotated.identity.pin
    assert not list(rotation_root.glob(".gateway-*"))


# CLOUD-5
def test_rotation_recovers_interrupted_swap(tmp_path: Path) -> None:
    root = tmp_path / "interrupted"
    storage = CoreStorage.open(root)
    backup = root / ".gateway-backup-deadbeef"
    storage.gateway.rename(backup)
    stale = root / ".gateway-tmp-old12345"
    stale.mkdir(mode=0o700)
    recovered = CoreStorage.rotate(root, days=1)
    assert recovered.identity.pin != storage.identity.pin
    assert CoreStorage.open(root).identity.pin == recovered.identity.pin
    assert not backup.exists() and not stale.exists()


# CLOUD-5
def test_rotate_keeps_mount_requirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "mounted"
    expected = root.resolve()

    def is_mount(path: Path | str) -> bool:
        return Path(path).resolve() == expected

    monkeypatch.setattr("outpost.features.registry.os.path.ismount", is_mount)
    storage = CoreStorage.open(root, require_mount=True)

    def not_mounted(_path: Path | str) -> bool:
        return False

    monkeypatch.setattr("outpost.features.registry.os.path.ismount", not_mounted)
    with pytest.raises(CloudDenied):
        storage.rotate_identity(days=1)

    missing = tmp_path / "typo"
    with pytest.raises(CloudDenied):
        CoreStorage.rotate(missing)
    assert not missing.exists()
    assert CoreStorage.open(missing).identity.pin


# CLOUD-5
def test_open_cleans_stale_identity_leftovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "core"
    storage = CoreStorage.open(root)
    stale_tmp = root / ".gateway-tmp-old12345"
    stale_tmp.mkdir(mode=0o700)
    (stale_tmp / "key").write_text("new-key")
    stale_backup = root / ".gateway-backup-deadbeef"
    stale_backup.mkdir(mode=0o700)
    (stale_backup / "key").write_text("old-key")
    reopened = CoreStorage.open(root)
    assert reopened.identity.pin == storage.identity.pin
    assert not stale_tmp.exists() and not stale_backup.exists()

    original_rmtree = identity_module.rmtree

    def fail_backup(path: Path, ignore_errors: bool = False) -> None:
        if path.name.startswith(".gateway-backup-"):
            raise OSError("injected")
        original_rmtree(path, ignore_errors=ignore_errors)

    monkeypatch.setattr(identity_module, "rmtree", fail_backup)
    rotated = storage.rotate_identity(days=1)
    assert list(root.glob(".gateway-backup-*"))
    monkeypatch.setattr(identity_module, "rmtree", original_rmtree)
    assert CoreStorage.open(root).identity.pin == rotated.identity.pin
    assert not list(root.glob(".gateway-backup-*"))
    assert not list(root.glob(".gateway-tmp-*"))


# CLOUD-5
def test_storage_mount_and_concurrent_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unmounted = tmp_path / "disk"
    with pytest.raises(CloudDenied):
        CoreStorage.open(unmounted, require_mount=True)
    assert not unmounted.exists()

    root = tmp_path / "race"
    path_type = type(root)
    original = path_type.mkdir
    raced = False

    def mkdir(
        self: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False
    ) -> None:
        nonlocal raced
        if self == root and not raced:
            raced = True
            original(self, mode=0o700)
            raise FileExistsError
        original(self, mode=mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(path_type, "mkdir", mkdir)
    storage = CoreStorage.open(root)
    assert storage.root == root.resolve()

    shared = tmp_path / "shared"
    shared.mkdir(mode=0o700)
    barrier = Barrier(2)

    def open_shared() -> GatewayIdentity:
        barrier.wait()
        return CoreStorage.open(shared).identity

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(open_shared) for _ in range(2)]
        identities = [job.result() for job in jobs]
    assert identities[0].pin == identities[1].pin
