"""Pure stat-result and bounded private-file helpers."""

import os
import stat
from pathlib import Path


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


def private_read(path: Path, limit: int) -> bytes:
    """Read an owner-only regular file without following links."""
    if type(limit) is not int or limit < 0:
        raise PermissionError("Invalid read limit")
    info = path.lstat()
    if not is_private_regular(info):
        raise PermissionError("Expected a private regular file")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as file:
        opened = os.fstat(file.fileno())
        if not is_private_regular(opened) or (
            opened.st_dev,
            opened.st_ino,
        ) != (info.st_dev, info.st_ino):
            raise PermissionError("Private file changed while opening")
        data = file.read(limit + 1)
    if len(data) > limit:
        raise PermissionError("Private file exceeds its size limit")
    return data
