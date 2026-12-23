"""Owner-only filesystem checks shared by core features."""

from pathlib import Path

from outpost.kernel.private import (
    is_private_directory,
    is_private_regular,
)
from outpost.kernel.private import private_read as private_read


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
