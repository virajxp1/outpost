"""Persistent gateway TLS identity shared by cloud storage and live checks."""

import fcntl
import logging
import os
import re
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
DEFAULT_IDENTITY_DAYS = 365
_BACKUP_SUFFIX = re.compile(r"[0-9a-f]{8}")
_TMP_SUFFIX = re.compile(r"[A-Za-z0-9_]{8}")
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


def _pair(folder: Path) -> tuple[Path, Path]:
    return folder / "cert", folder / "key"


def _identity_paths(folder: Path, pin: str) -> GatewayIdentity:
    cert, key = _pair(folder)
    return GatewayIdentity(cert, key, pin)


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
    cert, key = _pair(folder)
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
    cert, key = _pair(folder)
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


def _check_folder(folder: Path) -> None:
    if not folder.name or folder.name.startswith("."):
        raise IdentityDenied("Invalid gateway identity directory name")


def _sibling_prefix(folder: Path, kind: str) -> str:
    return f".{folder.name}-{kind}-"


def _matching(folder: Path, kind: str) -> list[Path]:
    prefix = _sibling_prefix(folder, kind)
    shape = _BACKUP_SUFFIX if kind == "backup" else _TMP_SUFFIX
    try:
        return [
            path
            for path in folder.parent.iterdir()
            if path.name.startswith(prefix)
            and shape.fullmatch(path.name[len(prefix) :])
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


def _make_writable(path: Path) -> None:
    try:
        info = path.lstat()
    except OSError:
        return
    if not stat.S_ISDIR(info.st_mode):
        return
    try:
        path.chmod(0o700)
        children = list(path.iterdir())
    except OSError:
        return
    for child in children:
        _make_writable(child)


def _remove_tree(path: Path) -> None:
    try:
        rmtree(path)
    except OSError:
        _make_writable(path)
        rmtree(path)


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
                _remove_tree(path)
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


def _persist_after_cleanup(parent: Path) -> None:
    try:
        sync_directory(parent)
    except OSError:
        _log.warning("Could not persist gateway identity directory")


def _load_and_clean_locked(folder: Path) -> GatewayIdentity:
    identity = _load_identity(folder)
    _clean_stale(folder, "tmp")
    _clean_stale(folder, "backup")
    return identity


def load_gateway_identity(folder: Path) -> GatewayIdentity:
    _check_folder(folder)
    with _locked_parent(folder.parent):
        return _load_and_clean_locked(folder)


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
    _check_folder(folder)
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
) -> GatewayIdentity:
    try:
        temporary.rename(folder)
    except OSError:
        if on_failure is not None:
            on_failure()
        raise IdentityDenied(error) from None
    _sync_parent(folder.parent)
    return _identity_paths(folder, pin)


def open_gateway_identity(
    folder: Path, *, required: Callable[[], bool]
) -> GatewayIdentity:
    """Load or create the identity atomically under one parent lock."""
    _check_folder(folder)
    with _locked_parent(folder.parent):
        if _missing(folder):
            if _backups(folder) or required():
                raise IdentityDenied(
                    "Gateway identity is missing from existing core storage"
                )
            with _staged_locked(folder, days=DEFAULT_IDENTITY_DAYS) as (
                temporary,
                pin,
            ):
                return _install_staged(
                    temporary, folder, pin, "Could not create gateway identity"
                )
        return _load_and_clean_locked(folder)


def create_gateway_identity(
    folder: Path, *, days: int = DEFAULT_IDENTITY_DAYS
) -> GatewayIdentity:
    """Create one new TLS identity at a fresh owner-only directory."""
    with _staged_identity(folder, days=days) as (temporary, pin):
        if not _missing(folder):
            raise IdentityExists("Gateway identity already exists")
        return _install_staged(
            temporary, folder, pin, "Could not create gateway identity"
        )


def rotate_gateway_identity(
    folder: Path, *, days: int = DEFAULT_IDENTITY_DAYS
) -> GatewayIdentity:
    """Explicitly replace an existing identity and return its new pin."""
    with _staged_identity(folder, days=days) as (temporary, pin):
        if _missing(folder):
            identity = _install_staged(
                temporary, folder, pin, "Could not rotate gateway identity"
            )
            _remove_backups(folder)
            _persist_after_cleanup(folder.parent)
            return identity
        backup = (
            folder.parent / f"{_sibling_prefix(folder, 'backup')}{secrets.token_hex(4)}"
        )
        try:
            folder.rename(backup)
        except OSError:
            raise IdentityDenied("Could not rotate gateway identity") from None
        identity = _install_staged(
            temporary,
            folder,
            pin,
            "Could not rotate gateway identity",
            on_failure=lambda: _restore_backup(backup, folder),
        )
        _remove_backups(folder)
        _persist_after_cleanup(folder.parent)
        return identity
