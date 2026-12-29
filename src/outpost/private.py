"""Stdlib-only owner-only filesystem checks shared by CLI and core features."""

import os
import secrets
import stat
from contextlib import suppress
from pathlib import Path


class OversizedFile(PermissionError):
    """The file holds more bytes than the caller expects."""


def is_private_directory(info: os.stat_result, *, owner_write: bool = False) -> bool:
    return (
        stat.S_ISDIR(info.st_mode)
        and not info.st_mode & 0o077
        and info.st_uid == os.getuid()
        and (not owner_write or (info.st_mode & 0o700) == 0o700)
    )


def is_private_regular(info: os.stat_result, *, writable: bool = False) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.getuid()
        and not info.st_mode & 0o077
        and bool(info.st_mode & stat.S_IRUSR)
        and (not writable or bool(info.st_mode & stat.S_IWUSR))
    )


def private_directory(directory: Path, *, owner_write: bool = False) -> bool:
    return is_private_directory(directory.lstat(), owner_write=owner_write)


def private_directory_for_write(directory: Path) -> bool:
    try:
        return private_directory(directory, owner_write=True)
    except OSError:
        return False


def private_regular(path: Path, *, writable: bool = False) -> None:
    """Refuse a missing, linked or foreign regular file."""
    if not is_private_regular(path.lstat(), writable=writable):
        raise PermissionError("Expected a private regular file")


def _sync(path: Path, flags: int) -> None:
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _open_private(path: Path, *, writable: bool = False) -> tuple[int, os.stat_result]:
    info = path.lstat()
    if not is_private_regular(info, writable=writable):
        raise PermissionError("Expected a private regular file")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        opened = os.fstat(fd)
        if not is_private_regular(opened, writable=writable) or (
            opened.st_dev,
            opened.st_ino,
        ) != (info.st_dev, info.st_ino):
            raise PermissionError("Private file changed while opening")
        return fd, opened
    except BaseException:
        os.close(fd)
        raise


def private_regular_info(path: Path, *, writable: bool = False) -> os.stat_result:
    """Open an owner-only regular file without following links and return fstat."""
    fd, opened = _open_private(path, writable=writable)
    os.close(fd)
    return opened


def create_private_file(path: Path, data: bytes = b"") -> bool:
    """Create a mode-0600 file and flush its bytes; False if it already exists."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
    except OSError:
        with suppress(OSError):
            path.unlink()
        raise
    return True


def ensure_private_directory(path: Path, *, create: bool = True) -> bool:
    if create:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
        except OSError:
            return False
    return private_directory_for_write(path)


def sync_file(path: Path) -> None:
    _sync(path, os.O_RDONLY)


def sync_directory(directory: Path) -> None:
    _sync(directory, os.O_RDONLY | os.O_DIRECTORY)


def private_read(path: Path, limit: int) -> bytes:
    """Read an owner-only regular file without following links."""
    if type(limit) is not int or limit < 0:
        raise PermissionError("Invalid read limit")
    fd, _ = _open_private(path)
    with os.fdopen(fd, "rb") as file:
        data = file.read(limit + 1)
    if len(data) > limit:
        raise OversizedFile("Private file exceeds its size limit")
    return data


def replace_private_file(path: Path, data: bytes) -> None:
    """Replace a mode-0600 file in one step. A crash leaves the old or new one."""
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}")
    if not create_private_file(temporary, data):
        raise OSError("Temporary path already exists")
    try:
        os.replace(temporary, path)
    except BaseException:
        with suppress(OSError):
            temporary.unlink()
        raise
    sync_directory(path.parent)
