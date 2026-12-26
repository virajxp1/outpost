"""Real sockets and an ephemeral self-signed leaf, with no public network."""

import ssl
from concurrent.futures import Future, ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from socket import create_connection
from threading import Event

import pytest
from fastapi import FastAPI, Request

from outpost.features.identity import create_gateway_identity, load_gateway_identity
from outpost.listeners import pinned_request, serve

LOCAL = "127.0.0.1"


class Loop:
    def __init__(self) -> None:
        self.started = Event()

    def run(self, stop: Event) -> None:
        self.started.set()
        stop.wait(10)


def _identity_folder(root: Path) -> Path:
    return root / "identity-parent" / "identity"


def identity(tmp_path: Path) -> tuple[Path, Path, str]:
    folder = _identity_folder(tmp_path)
    folder.parent.mkdir(mode=0o700, exist_ok=True)
    gateway = create_gateway_identity(folder, days=1)
    return gateway.cert, gateway.key, gateway.pin


def stored_identity(tmp_path: Path) -> tuple[Path, Path, str]:
    gateway = load_gateway_identity(_identity_folder(tmp_path))
    return gateway.cert, gateway.key, gateway.pin


# API-1
def test_listeners(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    owner, worker = FastAPI(), FastAPI()
    calls: list[str] = []

    @owner.get("/owner")
    def owner_only() -> bool:
        return True

    @worker.post("/worker")
    def worker_only(request: Request) -> bool:
        calls.append(request.headers["authorization"])
        return True

    cert, key, pin = identity(tmp_path)
    loop, stop = Loop(), Event()
    started = Future[tuple[int, int]]()
    caplog.set_level("INFO")
    with ThreadPoolExecutor() as pool:
        future = pool.submit(
            serve, owner, worker, loop, LOCAL, cert, key, stop, 0, 0, started
        )
        try:
            op, wp = started.result(timeout=5)
            assert loop.started.wait(5)
            client = HTTPConnection(LOCAL, op, timeout=3)
            client.request("GET", "/owner")
            assert client.getresponse().read() == b"true"
            client.request("POST", "/worker")
            assert client.getresponse().status == 404
            client.close()
            secret = "opaque-test-token"
            path = f"/worker?private={secret}"
            with pytest.raises(ssl.SSLError):
                pinned_request(LOCAL, wp, "0" * 64, "POST", path, secret)
            assert calls == []
            assert pinned_request(LOCAL, wp, pin, "GET", "/owner", secret)[0] == 404
            assert pinned_request(LOCAL, wp, pin, "POST", path, secret) == (
                200,
                b"true",
            )
            assert calls == [f"Bearer {secret}"]
        finally:
            stop.set()
            future.result(timeout=5)
    assert secret not in caplog.text


# API-1
@pytest.mark.parametrize("address", ["0.0.0.0", "8.8.8.8", "localhost", "224.0.0.1"])
def test_private_only(address: str) -> None:
    with pytest.raises(ValueError, match="Worker address|Expected 4 octets"):
        serve(FastAPI(), FastAPI(), Loop(), address, Path(), Path(), Event(), 0, 0)


# API-1
def test_tls_required(tmp_path: Path) -> None:
    loop = Loop()
    started = Future[tuple[int, int]]()
    with pytest.raises(ValueError, match="TLS"):
        serve(
            FastAPI(),
            FastAPI(),
            loop,
            LOCAL,
            tmp_path / "cert",
            tmp_path / "key",
            Event(),
            0,
            0,
            started,
        )
    with pytest.raises(ValueError, match="TLS"):
        started.result(timeout=0)
    assert not loop.started.is_set()


# API-1
def test_fixed_ports_can_be_served_again_at_once(tmp_path: Path) -> None:
    """A restarted core must not wait for old connections to leave TIME_WAIT."""
    cert, key, pin = identity(tmp_path)
    worker = FastAPI()

    @worker.post("/ping")
    def ping() -> bool:
        return True

    ports = (0, 0)
    for _ in range(2):
        stop = Event()
        started = Future[tuple[int, int]]()
        with ThreadPoolExecutor(1) as pool:
            task = pool.submit(
                serve,
                FastAPI(),
                worker,
                Loop(),
                LOCAL,
                cert,
                key,
                stop,
                ports[0],
                ports[1],
                started,
            )
            try:
                ports = started.result(timeout=10)
                # The server closes first, so its side holds TIME_WAIT.
                with create_connection((LOCAL, ports[0])) as client:
                    client.sendall(b"GET / HTTP/1.1\r\nConnection: close\r\n\r\n")
                    while client.recv(4096):
                        pass
                assert pinned_request(LOCAL, ports[1], pin, "POST", "/ping", "x")[0]
            finally:
                stop.set()
            task.result(timeout=15)
