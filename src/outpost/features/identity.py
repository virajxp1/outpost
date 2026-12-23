"""Persistent gateway TLS identity shared by cloud storage and live checks."""

import fcntl
import os
import secrets
import stat
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from shutil import rmtree
from ssl import PEM_cert_to_DER_cert, cert_time_to_seconds
from tempfile import mkdtemp
from time import time

from outpost.features.openssl import OpenSslError, run_openssl
from outpost.private import (
    private_directory_for_write,
    private_read,
)

_MAX_IDENTITY_BYTES = 1 << 20


class IdentityDenied(Exception):
    """Refuse this gateway identity operation with fixed text."""


@dataclass(frozen=True)
class GatewayIdentity:
    """Persistent TLS key pair whose certificate digest workers pin."""

    cert: Path
    key: Path
    pin: str


def _openssl(args: list[str], *, data: bytes | None, error: str) -> bytes:
    try:
        return run_openssl(args, input=data, timeout=30, error=error)
    except OpenSslError:
        raise IdentityDenied(error) from None


def _identity_file(path: Path) -> bytes:
    try:
        return private_read(path, _MAX_IDENTITY_BYTES)
    except FileNotFoundError:
        raise IdentityDenied("Gateway identity is incomplete") from None
    except OSError:
        raise IdentityDenied(
            "Gateway identity must be a private regular file readable by its owner"
        ) from None


def load_gateway_identity(folder: Path) -> GatewayIdentity:
    if not private_directory_for_write(folder):
        raise IdentityDenied("Gateway identity directory must be owner-only")
    cert, key = folder / "cert", folder / "key"
    cert_bytes = _identity_file(cert)
    key_bytes = _identity_file(key)
    try:
        der = PEM_cert_to_DER_cert(cert_bytes.decode("ascii"))
        key_text = key_bytes.decode("ascii")
    except (UnicodeDecodeError, ValueError):
        raise IdentityDenied("Invalid gateway identity") from None
    if not der or "PRIVATE KEY-----" not in key_text:
        raise IdentityDenied("Invalid gateway identity")
    cert_public = _openssl(
        ["x509", "-noout", "-pubkey"], data=cert_bytes, error="Invalid gateway identity"
    )
    key_public = _openssl(
        ["pkey", "-pubout", "-passin", "pass:"],
        data=key_bytes,
        error="Invalid gateway identity",
    )
    if not cert_public or cert_public != key_public:
        raise IdentityDenied("Invalid gateway identity")
    _openssl(
        ["x509", "-noout", "-checkend", "0"],
        data=cert_bytes,
        error="Gateway identity certificate expired",
    )
    start = (
        _openssl(
            ["x509", "-noout", "-startdate"],
            data=cert_bytes,
            error="Invalid gateway identity",
        )
        .decode("ascii")
        .strip()
        .removeprefix("notBefore=")
    )
    try:
        not_before = cert_time_to_seconds(start)
    except ValueError:
        raise IdentityDenied("Invalid gateway identity") from None
    if not_before > time():
        raise IdentityDenied("Gateway identity certificate is not yet valid")
    return GatewayIdentity(cert, key, sha256(der).hexdigest())


def _generate_identity(folder: Path, *, days: int = 365) -> None:
    cert, key = folder / "cert", folder / "key"
    _openssl(
        [
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            str(days),
            "-subj",
            "/CN=outpost",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        data=None,
        error="OpenSSL could not create the gateway identity",
    )
    try:
        key.chmod(0o600)
        cert.chmod(0o600)
    except OSError:
        raise IdentityDenied("OpenSSL could not create the gateway identity") from None


@contextmanager
def _locked_parent(parent: Path) -> Generator[None]:
    try:
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        raise IdentityDenied("Could not lock gateway identity directory") from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:
            raise IdentityDenied("Could not lock gateway identity directory") from None
        yield
    finally:
        os.close(fd)


def _missing(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        raise IdentityDenied("Could not inspect gateway identity") from None
    return False


def _clean_stale(parent: Path, prefix: str) -> None:
    try:
        entries = list(parent.glob(f"{prefix}*"))
    except OSError:
        raise IdentityDenied("Could not clean stale gateway identity") from None
    for path in entries:
        try:
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                rmtree(path)
            else:
                path.unlink()
        except OSError:
            raise IdentityDenied("Could not clean stale gateway identity") from None


def create_gateway_identity(folder: Path, *, days: int = 365) -> GatewayIdentity:
    """Create one new TLS identity at a fresh owner-only directory."""
    if type(days) is not int or not 1 <= days <= 3650:
        raise IdentityDenied("Invalid identity lifetime")
    parent = folder.parent
    if not private_directory_for_write(parent):
        raise IdentityDenied("Gateway identity parent must be owner-only")
    prefix = f".{folder.name}-"
    with _locked_parent(parent):
        if not _missing(folder):
            raise IdentityDenied("Gateway identity already exists")
        _clean_stale(parent, prefix)
        try:
            temporary = Path(mkdtemp(dir=parent, prefix=prefix))
        except OSError:
            raise IdentityDenied("Could not create gateway identity") from None
        try:
            _generate_identity(temporary, days=days)
            validated = load_gateway_identity(temporary)
            try:
                temporary.rename(folder)
            except OSError:
                raise IdentityDenied("Could not create gateway identity") from None
            return GatewayIdentity(folder / "cert", folder / "key", validated.pin)
        finally:
            if temporary.exists():
                rmtree(temporary, ignore_errors=True)


def rotate_gateway_identity(folder: Path, *, days: int = 365) -> GatewayIdentity:
    """Explicitly replace an existing identity and return its new pin."""
    if type(days) is not int or not 1 <= days <= 3650:
        raise IdentityDenied("Invalid identity lifetime")
    parent = folder.parent
    if not private_directory_for_write(parent):
        raise IdentityDenied("Gateway identity parent must be owner-only")
    prefix = f".{folder.name}-"
    with _locked_parent(parent):
        if _missing(folder):
            raise IdentityDenied("Gateway identity is missing")
        _clean_stale(parent, prefix)
        try:
            temporary = Path(mkdtemp(dir=parent, prefix=prefix))
        except OSError:
            raise IdentityDenied("Could not create gateway identity") from None
        backup = parent / f".{folder.name}-old-{secrets.token_hex(4)}"
        try:
            _generate_identity(temporary, days=days)
            validated = load_gateway_identity(temporary)
            try:
                folder.rename(backup)
            except OSError:
                raise IdentityDenied("Could not rotate gateway identity") from None
            try:
                temporary.rename(folder)
            except OSError:
                try:
                    backup.rename(folder)
                except OSError:
                    raise IdentityDenied("Could not restore gateway identity") from None
                raise IdentityDenied("Could not rotate gateway identity") from None
            try:
                rmtree(backup)
            except OSError:
                raise IdentityDenied(
                    "Could not clean previous gateway identity"
                ) from None
            return GatewayIdentity(folder / "cert", folder / "key", validated.pin)
        finally:
            if temporary.exists():
                rmtree(temporary, ignore_errors=True)
