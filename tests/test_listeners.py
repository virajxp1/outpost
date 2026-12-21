"""Real sockets and an ephemeral self-signed leaf, with no public network."""

import ssl
import subprocess
from concurrent.futures import Future, ThreadPoolExecutor
from hashlib import sha256
from http.client import HTTPConnection
from pathlib import Path
from threading import Event

import pytest
from fastapi import FastAPI, Request

from outpost.listeners import pinned_request, serve

LOCAL = "127.0.0.1"


class Loop:
    def __init__(self) -> None:
        self.started = Event()

    def run(self, stop: Event) -> None:
        self.started.set()
        stop.wait(10)


def identity(tmp_path: Path) -> tuple[Path, Path, str]:
    key, cert = tmp_path / "key", tmp_path / "cert"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=offline",
            "-keyout",
            key,
            "-out",
            cert,
        ],
        check=True,
        stderr=subprocess.DEVNULL,
    )
    return cert, key, sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).hexdigest()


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
