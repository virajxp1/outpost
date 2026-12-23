"""Bounded Git handoff. The core supplies the base, task and policy."""

import io
import re
from dataclasses import dataclass
from pathlib import Path

from outpost.adapters.git import BundleError as BundleError
from outpost.adapters.validation import run_validation
from outpost.kernel.validation import SHA1, SHA1_PATTERN

MAX_COMMITS = 64
MAX_BASE_BYTES = 16 << 20


@dataclass(frozen=True)
class ValidatedResult:
    bundle: bytes
    tip: str


def _positive(value: int, maximum: int) -> None:
    if type(value) is not int or not 1 <= value <= maximum:
        raise BundleError("Invalid handoff limit or task number")


def _check(base: str, max_bytes: int) -> None:
    _positive(max_bytes, MAX_BASE_BYTES)
    if type(base) is not str or not re.fullmatch(SHA1_PATTERN, base):
        raise BundleError("Expected a full lowercase SHA-1 base")


def export_base(repository: Path, base: str, *, max_bytes: int) -> bytes:
    """Export only the assigned history from a trusted local Git repository."""
    _check(base, max_bytes)
    root = repository / ".git" if (repository / ".git").is_dir() else repository
    objects = (root / "objects").resolve()
    if not objects.is_dir() or any(c in str(objects) for c in ',"\n\r'):
        raise BundleError("Expected a local Git object directory")
    data = run_validation(base, max_bytes, objects=objects)
    if not data.startswith(f"# v2 git bundle\n{base} refs/heads/base\n\nPACK".encode()):
        raise BundleError("Unexpected base bundle")
    return data


def validate_result(
    stream: io.FileIO | io.BytesIO,
    base: str,
    number: int,
    *,
    max_bytes: int,
    max_commits: int,
) -> ValidatedResult:
    """Read one unbuffered upload. Release the rebuilt bundle after cleanup."""
    _check(base, max_bytes)
    if type(stream) not in (io.FileIO, io.BytesIO):
        raise BundleError("Expected an unbuffered bundle stream")
    _positive(number, 2**31 - 2)
    _positive(max_commits, MAX_COMMITS)
    data = run_validation(
        base, max_bytes, stream=stream, number=number, count=max_commits
    )
    match = re.match(
        rb"# v2 git bundle\n("
        + SHA1.encode()
        + rb") refs/heads/outpost/"
        + str(number).encode()
        + rb"\n\nPACK",
        data,
    )
    if not match:
        raise BundleError("Unexpected result bundle")
    return ValidatedResult(data, match[1].decode("ascii"))
