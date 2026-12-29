"""A local stand-in for the npm registry, and lockfiles that point at it."""

import json
import socket
import ssl
import subprocess
from base64 import b64encode
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from hashlib import sha512
from pathlib import Path
from threading import Thread

from outpost.adapters.npm import HOST, Package, Registry

ADDRESS = "104.16.0.35"  # Public, so the address check accepts it. Never contacted.
type Sent = Callable[[], Iterable[bytes]]


def sri(data: bytes) -> str:
    return "sha512-" + b64encode(sha512(data).digest()).decode()


def package(
    name: str = "left-pad", version: str = "1.3.0", data: bytes = b"tarball"
) -> Package:
    return Package(name, version, sha512(data).hexdigest())


def entry(
    name: str = "left-pad",
    version: str = "1.3.0",
    data: bytes = b"tarball",
    **fields: object,
) -> dict[str, object]:
    resolved = package(name, version, data).url
    return {"version": version, "resolved": resolved, "integrity": sri(data)} | fields


def lockfile(packages: Mapping[str, object], **fields: object) -> bytes:
    root: dict[str, object] = {"": {"name": "web", "version": "1.0.0"}}
    head: dict[str, object] = {"name": "web", "lockfileVersion": 3, "requires": True}
    return json.dumps(head | {"packages": root | dict(packages)} | fields).encode()


def answer(
    data: bytes, status: str = "200 OK", headers: str = "", length: int | None = None
) -> bytes:
    size = len(data) if length is None else length
    return (
        f"HTTP/1.1 {status}\r\nContent-Length: {size}\r\n{headers}\r\n".encode() + data
    )


@dataclass
class Standin:
    """Serves exact bytes over TLS and records every request and connection."""

    certificate: Path
    replies: dict[str, bytes | Sent] = field(default_factory=dict[str, bytes | Sent])
    requests: list[str] = field(default_factory=list[str])
    dialed: list[str] = field(default_factory=list[str])
    answers: list[str] = field(default_factory=lambda: [ADDRESS])
    port: int = 0

    def serve(self, *files: tuple[Package, bytes]) -> None:
        for item, data in files:
            self.replies[item.path] = answer(data)

    @property
    def paths(self) -> list[str]:
        return [request.split(" ")[1] for request in self.requests]

    def dial(self, address: str, seconds: float) -> socket.socket:
        self.dialed.append(address)
        return socket.create_connection(("127.0.0.1", self.port), seconds)

    def registry(self) -> Registry:
        return Registry(
            resolve=lambda _host: self.answers,
            dial=self.dial,
            context=ssl.create_default_context(cafile=str(self.certificate)),
            pause=0,
        )

    def _connection(self, raw: socket.socket, context: ssl.SSLContext) -> None:
        with suppress(OSError), raw, context.wrap_socket(raw, server_side=True) as tls:
            while True:
                request = b""
                while not request.endswith(b"\r\n\r\n"):
                    part = tls.recv(4096)
                    if not part:
                        return
                    request += part
                self.requests.append(request.decode())
                reply = self.replies.get(self.paths[-1], answer(b"", "404 Not Found"))
                if isinstance(reply, bytes):
                    tls.sendall(reply)
                    continue
                for part in reply():
                    tls.sendall(part)
                return

    @contextmanager
    def running(self) -> Generator[None]:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.certificate, self.certificate.with_suffix(".key"))

        def accept(server: socket.socket) -> None:
            while True:
                try:
                    raw, _ = server.accept()
                except OSError:
                    return
                Thread(
                    target=self._connection, args=(raw, context), daemon=True
                ).start()

        with socket.create_server(("127.0.0.1", 0)) as server:
            self.port = server.getsockname()[1]
            thread = Thread(target=accept, args=(server,), daemon=True)
            thread.start()
            try:
                yield
            finally:
                with suppress(OSError):
                    server.shutdown(socket.SHUT_RDWR)
                server.close()
                thread.join(5)


def certificate(folder: Path, host: str = HOST) -> Path:
    path = folder / f"{host}.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2"]
        + ["-subj", f"/CN={host}", "-addext", f"subjectAltName=DNS:{host}"]
        + ["-keyout", str(path.with_suffix(".key")), "-out", str(path)],
        check=True,
        capture_output=True,
    )
    return path
