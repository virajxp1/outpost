"""Run both HTTP surfaces and one queue loop in the same process."""

import ssl
from collections.abc import Generator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from http.client import HTTPSConnection
from ipaddress import IPv4Address
from pathlib import Path
from socket import SO_REUSEADDR, SOL_SOCKET, socket
from threading import Event
from typing import Protocol

from fastapi import FastAPI
from uvicorn import Config, Server

from outpost.kernel.compute import is_private_address
from outpost.kernel.validation import pins_match


class QueueLoop(Protocol):
    def run(self, stop: Event) -> None: ...


def _private(address: str) -> str:
    if not is_private_address(address):
        raise ValueError("Worker address must be loopback or RFC 1918")
    return str(IPv4Address(address))


def pinned_request(
    address: str,
    port: int,
    pin: str,
    method: str,
    path: str,
    token: str,
    body: bytes = b"",
    *,
    timeout: float = 30,
    limit: int = 16 << 20,
) -> tuple[int, bytes]:
    """Trust exactly one DER leaf digest supplied privately by the launcher."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    client = HTTPSConnection(_private(address), port, context=context, timeout=timeout)
    try:
        client.connect()
        client.auto_open = 0  # Never reconnect after verifying this socket.
        if not isinstance(client.sock, ssl.SSLSocket):
            raise ssl.SSLError("Missing TLS")
        leaf = client.sock.getpeercert(binary_form=True)
        if not leaf or not pins_match(pin, sha256(leaf).hexdigest()):
            raise ssl.SSLError("Unexpected core certificate")
        client.request(method, path, body, {"Authorization": f"Bearer {token}"})
        reply = client.getresponse()
        expected = reply.length
        data = reply.read(limit + 1)
        if len(data) > limit:
            raise OSError("core reply too large")
        # read(n) can return a short body silently on premature EOF.
        if expected is not None and len(data) != expected:
            raise OSError("incomplete core reply")
        return reply.status, data
    finally:
        client.close()


def _server(app: FastAPI, cert: Path | None = None, key: Path | None = None) -> Server:
    return Server(
        Config(
            app,
            access_log=False,
            log_config=None,
            log_level="warning",
            ws="none",
            proxy_headers=False,
            ssl_certfile=cert,
            ssl_keyfile=key,
            timeout_graceful_shutdown=5,
        )
    )


@contextmanager
def startup(started: Future[tuple[int, int]] | None) -> Generator[None]:
    """Always resolve the future, so a caller never waits on a failed start."""
    try:
        yield
    except BaseException as exc:
        if started is not None and not started.done():
            started.set_exception(exc)
        raise
    finally:
        if started is not None:
            started.cancel()  # No effect once started or failed.


def serve(
    owner: FastAPI,
    worker: FastAPI,
    runner: QueueLoop,
    address: str,
    cert: Path,
    key: Path,
    stop: Event,
    owner_port: int,
    worker_port: int,
    started: Future[tuple[int, int]] | None = None,
    discord: QueueLoop | None = None,
) -> None:
    """Bind both endpoints before dispatch. Stop every loop if any exits."""
    with startup(started):
        address = _private(address)
        if not cert.is_file() or not key.is_file():
            raise ValueError("TLS certificate and key files required")
        with socket() as local, socket() as private, ThreadPoolExecutor(4) as pool:
            for sock in (local, private):
                # A restart must not wait for old connections in TIME_WAIT.
                sock.setsockopt(SOL_SOCKET, SO_REUSEADDR, 1)
            local.bind(("127.0.0.1", owner_port))
            private.bind((address, worker_port))
            servers = [_server(owner), _server(worker, cert, key)]
            jobs = [
                pool.submit(server.run, [sock])
                for server, sock in zip(servers, (local, private), strict=True)
            ]
            try:
                for job in jobs:
                    job.add_done_callback(lambda _: stop.set())
                while not stop.wait(0.01):
                    if all(server.started for server in servers):
                        if started is not None:
                            started.set_result(
                                (local.getsockname()[1], private.getsockname()[1])
                            )
                        jobs.append(pool.submit(runner.run, stop))
                        jobs[-1].add_done_callback(lambda _: stop.set())
                        if discord:
                            jobs.append(pool.submit(discord.run, stop))
                            jobs[-1].add_done_callback(lambda _: stop.set())
                        stop.wait()
                        break
            finally:
                stop.set()
                for server in servers:
                    server.should_exit = True
            for job in jobs:
                job.result()
