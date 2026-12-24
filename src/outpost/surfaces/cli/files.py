"""Local endpoints for the owner's binary transfers."""

import os
import stat
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from secrets import token_hex

from outpost.kernel.files import MAX_BYTES
from outpost.surfaces.cli.client import ServiceError


@contextmanager
def _parent(path: Path) -> Generator[int]:
    """Pin every directory component, even if its name changes during IO."""
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    directory = os.open(".", flags)
    try:
        for part in path.parent.parts:
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        yield directory
    finally:
        os.close(directory)


def read(path: Path) -> bytes:
    try:
        with _parent(path) as directory:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open(path.name, flags, dir_fd=directory)
            with os.fdopen(fd, "rb") as source:
                before = os.fstat(fd)
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                    raise OSError
                data = source.read(MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    raise ServiceError("File exceeds 1 MiB.")
                if (
                    len(data) != before.st_size
                    or os.fstat(fd).st_ctime_ns != before.st_ctime_ns
                ):
                    raise ServiceError("File changed while reading.")
                return data
    except OSError:
        raise ServiceError(
            "Cannot read file. Use a regular file without links."
        ) from None


def save(path: Path, data: bytes) -> None:
    """Publish a complete file with a single no-clobber hard link."""
    try:
        with _parent(path) as directory:
            temp = ".outpost-" + token_hex(16)
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
            fd = os.open(temp, flags, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "wb") as output:
                    output.write(data)
                    output.flush()
                    os.fsync(fd)
                os.link(
                    temp,
                    path.name,
                    src_dir_fd=directory,
                    dst_dir_fd=directory,
                    follow_symlinks=False,
                )
            finally:
                os.unlink(temp, dir_fd=directory)
    except FileExistsError:
        raise ServiceError("Destination already exists.") from None
    except OSError:
        raise ServiceError(
            "Cannot save file. Use a writable directory without links."
        ) from None
