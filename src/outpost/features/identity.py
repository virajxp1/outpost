"""Persistent gateway TLS identity shared by cloud storage and live checks."""

import fcntl
import logging
import os
import secrets
import stat
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from shutil import rmtree
from ssl import PEM_cert_to_DER_cert, cert_time_to_seconds
from tempfile import mkdtemp
from time import time

from outpost.adapters.openssl import OpenSslError, run_openssl
from outpost.private import (
    private_directory_for_write,
    private_read,
    sync_directory,
    sync_file,
)

_MAX_IDENTITY_BYTES = 1 << 20
_log = logging.getLogger(__name__)


class IdentityDenied(Exception):
    """Refuse this gateway identity operation with fixed text."""


class IdentityExists(IdentityDenied):
    """Another opener already created the gateway identity directory."""


@dataclass(frozen=True)
class GatewayIdentity:
    """Persistent TLS key pair whose certificate digest workers pin."""

    cert: Path
    key: Path
    pin: str


def _identity_paths(folder: Path, pin: str) -> GatewayIdentity:
    return GatewayIdentity(folder / "cert", folder / "key", pin)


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


def _certificate_time(cert_bytes: bytes, field: str) -> float:
    flag = "-startdate" if field == "notBefore" else "-enddate"
    raw = _openssl(
        ["x509", "-noout", flag],
        data=cert_bytes,
        error="Invalid gateway identity",
    )
    try:
        value = raw.decode("ascii").strip().removeprefix(f"{field}=")
        return cert_time_to_seconds(value)
    except (UnicodeDecodeError, ValueError):
        raise IdentityDenied("Invalid gateway identity") from None


def _load_identity(folder: Path) -> GatewayIdentity:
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
    now = time()
    if _certificate_time(cert_bytes, "notBefore") > now:
        raise IdentityDenied("Gateway identity certificate is not yet valid")
    if _certificate_time(cert_bytes, "notAfter") <= now:
        raise IdentityDenied("Gateway identity certificate expired")
    return _identity_paths(folder, sha256(der).hexdigest())


def _generate_identity(folder: Path, *, days: int) -> None:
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
        sync_file(key)
        sync_file(cert)
        sync_directory(folder)
    except OSError:
        raise IdentityDenied("Could not persist gateway identity") from None


@contextmanager
def _locked_parent(parent: Path) -> Generator[None]:
    if not private_directory_for_write(parent):
        raise IdentityDenied("Gateway identity parent must be owner-only")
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


def _sibling_prefix(folder: Path, kind: str) -> str:
    return f".{folder.name}-{kind}-"


def _matching(folder: Path, kind: str) -> list[Path]:
    prefix = _sibling_prefix(folder, kind)
    try:
        return [
            path for path in folder.parent.iterdir() if path.name.startswith(prefix)
        ]
    except OSError:
        raise IdentityDenied("Could not inspect gateway identity") from None


def _backups(folder: Path) -> list[Path]:
    return _matching(folder, "backup")


def has_identity_backup(folder: Path) -> bool:
    return bool(_backups(folder))


def _cleanup_failure(strict: bool) -> None:
    if strict:
        raise IdentityDenied("Could not clean stale gateway identity")
    _log.warning("Could not remove previous gateway identity")


def _clean_matching(folder: Path, kind: str, *, strict: bool) -> None:
    try:
        entries = _matching(folder, kind)
    except IdentityDenied:
        if strict:
            raise
        _log.warning("Could not inspect stale gateway identity")
        return
    for path in entries:
        try:
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                rmtree(path)
            else:
                path.unlink()
        except OSError:
            _cleanup_failure(strict)


def _clean_stale(folder: Path, kind: str) -> None:
    _clean_matching(folder, kind, strict=True)


def _remove_backups(folder: Path) -> None:
    _clean_matching(folder, "backup", strict=False)


def _restore_backup(backup: Path, folder: Path) -> None:
    try:
        backup.rename(folder)
    except OSError:
        raise IdentityDenied(
            f"Could not restore gateway identity; recover {backup.name}"
        ) from None


def _sync_parent(parent: Path) -> None:
    try:
        sync_directory(parent)
    except OSError:
        raise IdentityDenied("Could not persist gateway identity") from None


def load_gateway_identity(folder: Path) -> GatewayIdentity:
    with _locked_parent(folder.parent):
        identity = _load_identity(folder)
        _clean_stale(folder, "tmp")
        _clean_stale(folder, "backup")
        return identity


@contextmanager
def _staged_locked(folder: Path, *, days: int) -> Generator[tuple[Path, str]]:
    _clean_stale(folder, "tmp")
    prefix = _sibling_prefix(folder, "tmp")
    try:
        temporary = Path(mkdtemp(dir=folder.parent, prefix=prefix))
    except OSError:
        raise IdentityDenied("Could not create gateway identity") from None
    try:
        _generate_identity(temporary, days=days)
        validated = _load_identity(temporary)
        yield temporary, validated.pin
    finally:
        if temporary.exists():
            rmtree(temporary, ignore_errors=True)


@contextmanager
def _staged_identity(folder: Path, *, days: int) -> Generator[tuple[Path, str]]:
    if type(days) is not int or not 1 <= days <= 3650:
        raise IdentityDenied("Invalid identity lifetime")
    with _locked_parent(folder.parent):
        with _staged_locked(folder, days=days) as staged:
            yield staged


def _install_staged(
    temporary: Path,
    folder: Path,
    pin: str,
    error: str,
    *,
    on_failure: Callable[[], None] | None = None,
) -> tuple[GatewayIdentity, bool]:
    try:
        temporary.rename(folder)
    except OSError:
        if on_failure is not None:
            on_failure()
        raise IdentityDenied(error) from None
    try:
        _sync_parent(folder.parent)
    except IdentityDenied:
        _log.warning("Could not persist gateway identity directory")
        return _identity_paths(folder, pin), False
    return _identity_paths(folder, pin), True


def open_gateway_identity(
    folder: Path, *, required: Callable[[], bool]
) -> GatewayIdentity:
    """Load or create the identity atomically under one parent lock."""
    with _locked_parent(folder.parent):
        if _missing(folder):
            if required():
                raise IdentityDenied(
                    "Gateway identity is missing from existing core storage"
                )
            with _staged_locked(folder, days=365) as (temporary, pin):
                identity, _ = _install_staged(
                    temporary, folder, pin, "Could not create gateway identity"
                )
                return identity
        identity = _load_identity(folder)
        _clean_stale(folder, "tmp")
        _clean_stale(folder, "backup")
        return identity


def create_gateway_identity(folder: Path, *, days: int = 365) -> GatewayIdentity:
    """Create one new TLS identity at a fresh owner-only directory."""
    with _staged_identity(folder, days=days) as (temporary, pin):
        if not _missing(folder):
            raise IdentityExists("Gateway identity already exists")
        identity, _ = _install_staged(
            temporary, folder, pin, "Could not create gateway identity"
        )
        return identity


def rotate_gateway_identity(folder: Path, *, days: int = 365) -> GatewayIdentity:
    """Explicitly replace an existing identity and return its new pin."""
    with _staged_identity(folder, days=days) as (temporary, pin):
        if _missing(folder):
            if not _backups(folder):
                raise IdentityDenied("Gateway identity is missing")
            identity, synced = _install_staged(
                temporary, folder, pin, "Could not rotate gateway identity"
            )
            if synced:
                _remove_backups(folder)
                _sync_parent(folder.parent)
            return identity
        backup = (
            folder.parent / f"{_sibling_prefix(folder, 'backup')}{secrets.token_hex(4)}"
        )
        try:
            folder.rename(backup)
        except OSError:
            raise IdentityDenied("Could not rotate gateway identity") from None
        identity, synced = _install_staged(
            temporary,
            folder,
            pin,
            "Could not rotate gateway identity",
            on_failure=lambda: _restore_backup(backup, folder),
        )
        if synced:
            _remove_backups(folder)
            _sync_parent(folder.parent)
        return identity
