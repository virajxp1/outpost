"""One checked connection to a stand-in registry. Nothing leaves this machine."""

import io
import re
import socket
from collections.abc import Generator, Iterable
from pathlib import Path
from time import monotonic, sleep

import pytest
from support_packages import ADDRESS, Standin, answer, certificate, package

from outpost.adapters.npm import (
    HOST,
    Package,
    PackageRefused,
    PackagesUnavailable,
    is_public,
)

LIMIT = 1 << 20


@pytest.fixture(scope="session")
def trusted(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return certificate(tmp_path_factory.mktemp("tls"))


@pytest.fixture
def standin(trusted: Path) -> Generator[Standin]:
    server = Standin(trusted)
    with server.running():
        yield server


def save(
    standin: Standin, *items: Package, limit: int = LIMIT, seconds: float = 20
) -> bytes:
    file = io.BytesIO()
    with standin.registry().connect(seconds) as connection:
        for item in items or (package(),):
            assert connection.save(item, file, limit) == len(file.getvalue())
    return file.getvalue()


# PKG-6
def test_download(standin: Standin) -> None:
    other = package("@a/b", data=b"other")
    standin.serve((package(), b"tarball"), (other, b"other"))
    assert save(standin, package(), other) == b"other"
    assert standin.paths == [package().path, "/@a/b/-/b-1.3.0.tgz"]
    assert standin.dialed == [ADDRESS]  # One connection, to the checked address.
    for request in standin.requests:
        assert request.startswith("GET ") and f"\r\nHost: {HOST}\r\n" in request
        names = set(re.findall(r"\r\n([\w-]+):", request))
        assert names == {"Host", "Accept-Encoding", "User-Agent"}


# PKG-6
def test_proxy_settings_are_ignored(
    standin: Standin, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("https_proxy", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    standin.serve((package(), b"tarball"))
    assert save(standin) == b"tarball"


# PKG-3
@pytest.mark.parametrize(
    ("name", "version", "digest"),
    [
        ("../x", "1.0.0", "a" * 128),
        ("a/b", "1.0.0", "a" * 128),
        ("a", "1.0.0/..", "a" * 128),
        ("a", "1.0.0", "a" * 127),
        ("a", "1.0.0", "A" * 128),
        ("a", "1.0.0", "../" + "a" * 125),
        ("a", "1.0.0", "a" * 128 + "\n"),
    ],
)
def test_package_cannot_name_another_file(name: str, version: str, digest: str) -> None:
    with pytest.raises(PackageRefused):
        Package(name, version, digest)


# PKG-7
@pytest.mark.parametrize("code", [301, 302, 303, 307, 308, 300, 304])
def test_redirect(standin: Standin, code: int) -> None:
    for target in (f"https://{HOST}/x", "http://127.0.0.1/", ""):
        header = f"Location: {target}\r\n"
        standin.replies[package().path] = answer(b"", f"{code} Moved", header)
        with pytest.raises(PackageRefused, match="redirect"):
            save(standin)
    assert set(standin.paths) == {package().path}
    assert set(standin.dialed) == {ADDRESS}


# PKG-8
def test_wrong_bytes(standin: Standin) -> None:
    good = b"tarball"
    for bad in (b"tarbalk", b"tarbal", b"tarball\n", b""):
        standin.replies[package().path] = answer(bad)
        with pytest.raises(PackageRefused, match="SHA-512"):
            save(standin)
    for status in ("404 Not Found", "403 Forbidden", "206 Partial Content"):
        standin.replies[package().path] = answer(good, status)
        with pytest.raises(PackageRefused, match=status[:3]):
            save(standin)
    assert len(standin.requests) == 7  # A refusal is never tried again.


# PKG-8
def test_too_large(standin: Standin) -> None:
    data = b"x" * 200_000
    item = package(data=data)
    standin.serve((item, data))
    assert save(standin, item, limit=200_000) == data
    file = io.BytesIO()
    with standin.registry().connect(20) as connection:
        with pytest.raises(PackageRefused, match="large"):
            connection.save(item, file, 199_999)
    assert file.getvalue() == b""  # Refused from the stated length alone.


# PKG-8
@pytest.mark.parametrize(
    "head",
    [
        "",
        "Content-Length: -1\r\n",
        "Content-Length: x\r\n",
        "Transfer-Encoding: chunked\r\n",
        "Transfer-Encoding: chunked\r\nContent-Length: 7\r\n",
    ],
)
@pytest.mark.parametrize("start", ["7", "-1", "-5", "7fffffffffffffff"])
def test_size_must_be_stated(standin: Standin, head: str, start: str) -> None:
    """http.client reads without a limit after a chunk size of -1."""
    sent = 0

    def endless() -> Iterable[bytes]:
        nonlocal sent
        yield f"HTTP/1.1 200 OK\r\n{head}\r\n{start}\r\n".encode()
        while sent < 50 << 20:
            sent += 1 << 16
            yield b"x" * (1 << 16)

    standin.replies[package().path] = endless
    file = io.BytesIO()
    with standin.registry().connect(20) as connection:
        with pytest.raises(PackagesUnavailable, match="size"):
            connection.save(package(), file, LIMIT)
    assert file.getvalue() == b"" and sent < 50 << 20


# PKG-9
def test_dropped_connection_is_tried_again(standin: Standin) -> None:
    calls = 0

    def flaky() -> Iterable[bytes]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return []
        if calls == 2:
            return [answer(b"tar", length=7)]
        return [answer(b"tarball")]

    standin.replies[package().path] = flaky
    assert save(standin) == b"tarball"
    assert calls == 3 and standin.dialed == [ADDRESS] * 3


# PKG-9
@pytest.mark.parametrize(
    "reply",
    [
        b"",
        b"nonsense\r\n\r\n",
        answer(b"tar", length=7),
        answer(b"", "500 Oops"),
        answer(b"", "503 Busy"),
        answer(b"", "429 Slow down"),
        b"HTTP/1.1 200 OK\r\n" + b"X: y\r\n" * 200 + b"\r\n",
    ],
)
def test_outage(standin: Standin, reply: bytes) -> None:
    standin.replies[package().path] = lambda: [reply]
    with pytest.raises(PackagesUnavailable):
        save(standin)
    assert len(standin.requests) == 3


# PKG-9
@pytest.mark.parametrize("start", [b"", b"HTTP/1.1 200 OK\r\n", b"continue"])
def test_deadline_ends_a_slow_reply(standin: Standin, start: bytes) -> None:
    def drip() -> Iterable[bytes]:
        if start == b"continue":
            while True:
                yield b"HTTP/1.1 100 Continue\r\n\r\n"
                sleep(0.01)
        yield start
        while True:
            yield b"X"
            sleep(0.05)

    standin.replies[package().path] = drip
    started = monotonic()
    with pytest.raises(PackagesUnavailable, match="time"):
        save(standin, seconds=1)
    assert monotonic() - started < 5


# PKG-9
def test_deadline_ends_a_closing_reply(standin: Standin) -> None:
    """http.client lets go of the connection before it reads such a body."""

    def drip() -> Iterable[bytes]:
        yield b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 40\r\n\r\n"
        for _ in range(40):
            yield b"x"
            sleep(0.1)

    standin.replies[package().path] = drip
    started = monotonic()
    with pytest.raises(PackagesUnavailable, match="time"):
        save(standin, seconds=0.5)
    assert monotonic() - started < 2


# PKG-9
def test_deadline_covers_every_address(standin: Standin) -> None:
    def silent(_address: str, seconds: float) -> socket.socket:
        sleep(seconds)
        raise TimeoutError

    registry = standin.registry()
    registry.dial = silent
    standin.answers = [ADDRESS] * 100
    started = monotonic()
    with registry.connect(1) as connection:
        with pytest.raises(PackagesUnavailable, match="time"):
            connection.save(package(), io.BytesIO(), LIMIT)
    assert monotonic() - started < 3


# PKG-9
def test_disk_error_is_not_an_outage(standin: Standin) -> None:
    class Full(io.BytesIO):
        def write(self, data: object, /) -> int:
            raise OSError(28, "No space left on device")

    standin.serve((package(), b"tarball"))
    with standin.registry().connect(20) as connection:
        with pytest.raises(OSError, match="No space") as error:
            connection.save(package(), Full(), LIMIT)
    assert not isinstance(error.value, PackagesUnavailable)
    assert len(standin.requests) == 1


# PKG-10
@pytest.mark.parametrize(
    "address",
    "0.0.0.0 0.1.2.3 10.0.0.1 100.64.0.1 127.0.0.1 127.9.9.9 169.254.169.254 "
    "172.16.0.1 172.31.255.255 192.0.0.1 192.0.2.1 192.168.1.1 198.18.0.1 "
    "198.51.100.1 203.0.113.1 224.0.0.1 239.1.1.1 240.0.0.1 255.255.255.255 "
    ":: ::1 ::ffff:127.0.0.1 ::ffff:104.16.0.35 ::127.0.0.1 64:ff9b::7f00:1 "
    "64:ff9b::a9fe:a9fe 64:ff9b:1::1 100::1 2001::1 2001:db8::1 2002:7f00:1:: "
    "3fff::1 5f00::1 fc00::1 fd00:ec2::254 fe80::1 fe80::1%lo0 fec0::1 ff02::1 "
    "ff0e::1 localhost".split()
    + ["", "104.16.0.35 ", "0x7f.1", "2130706433"],
)
def test_internal_address(standin: Standin, address: str) -> None:
    assert not is_public(address)
    standin.serve((package(), b"tarball"))
    # One bad answer spoils the rest, in any order.
    for answers in ([address], [ADDRESS, address], [address, ADDRESS]):
        standin.answers = answers
        with pytest.raises(PackagesUnavailable, match="address"):
            save(standin)
    assert standin.dialed == [] and standin.requests == []


# PKG-10
def test_public_address() -> None:
    for address in ("104.16.0.35", "1.1.1.1", "2606:4700::6810:23", "2a00:1450::1"):
        assert is_public(address)


# PKG-10
def test_name_is_looked_up_once(standin: Standin) -> None:
    """A second answer could differ from the one that was checked."""
    asked: list[str] = []

    def resolve(host: str) -> list[str]:
        asked.append(host)
        return [ADDRESS] if len(asked) == 1 else ["127.0.0.1"]

    standin.replies[package().path] = lambda: []
    registry = standin.registry()
    registry.resolve = resolve
    with registry.connect(20) as connection, pytest.raises(PackagesUnavailable):
        connection.save(package(), io.BytesIO(), LIMIT)
    assert asked == [HOST] and standin.dialed == [ADDRESS] * 3


# PKG-10
def test_lookup_failures(standin: Standin) -> None:
    def failing(_host: str) -> list[str]:
        raise socket.gaierror(8, "not known")

    def hanging(_host: str) -> list[str]:
        sleep(5)
        return [ADDRESS]

    def empty(_host: str) -> list[str]:
        return []

    for resolve in (failing, hanging, empty):
        registry = standin.registry()
        registry.resolve = resolve
        started = monotonic()
        with pytest.raises(PackagesUnavailable):
            with registry.connect(0.5):
                pass
        assert monotonic() - started < 3
    assert standin.dialed == []


# PKG-10
def test_next_address_is_tried(standin: Standin) -> None:
    standin.serve((package(), b"tarball"))
    standin.answers = ["2606:4700::6810:23", ADDRESS]
    registry = standin.registry()

    def dial(address: str, seconds: float) -> socket.socket:
        if ":" in address:
            raise OSError("no route")
        return standin.dial(address, seconds)

    registry.dial = dial
    file = io.BytesIO()
    with registry.connect(20) as connection:
        connection.save(package(), file, LIMIT)
    assert file.getvalue() == b"tarball"


# PKG-10
def test_retry_starts_with_another_address(standin: Standin) -> None:
    standin.serve((package(), b"tarball"))
    broken = "104.16.0.36"
    standin.answers = [broken, ADDRESS]
    registry = standin.registry()

    def dial(address: str, seconds: float) -> socket.socket:
        if address == broken:
            ours, theirs = socket.socketpair()
            theirs.close()
            return ours
        return standin.dial(address, seconds)

    registry.dial = dial
    file = io.BytesIO()
    with registry.connect(20) as connection:
        connection.save(package(), file, LIMIT)
    assert file.getvalue() == b"tarball"


# PKG-6
def test_certificate_must_match(standin: Standin, tmp_path: Path) -> None:
    standin.serve((package(), b"tarball"))
    other = Standin(certificate(tmp_path, "evil.example"))
    other.serve((package(), b"tarball"))
    with other.running():
        with pytest.raises(PackagesUnavailable):
            save(other)  # A trusted certificate for another name.
        registry = other.registry()
        registry.context = standin.registry().context
        with registry.connect(20) as connection:
            with pytest.raises(PackagesUnavailable):  # An untrusted certificate.
                connection.save(package(), io.BytesIO(), LIMIT)
    assert other.requests == []
