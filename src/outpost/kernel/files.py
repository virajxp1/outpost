"""Shared wire limits for immutable, flat task files."""

import json
import re
from contextvars import ContextVar
from time import monotonic
from typing import cast

from outpost.kernel.chat import unique_fields

MAX_BYTES = 1 << 20
MAX_TASK_BYTES = 16 << 20
MAX_TASK_FILES = 256
FILE_NAME = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}"


def valid_name(name: str) -> bool:
    return re.fullmatch(FILE_NAME, name) is not None


def listing(data: bytes) -> dict[str, int]:
    rows: object = json.loads(data, object_pairs_hook=unique_fields)
    result: dict[str, int] = {}
    if not isinstance(rows, list):
        raise ValueError
    for row in cast(list[object], rows):
        match row:
            case {"name": str(name), "size": int(size)} if (
                valid_name(name)
                and name not in result
                and type(size) is int
                and 0 <= size <= MAX_BYTES
            ):
                result[name] = size
            case _:
                raise ValueError
    if len(result) > MAX_TASK_FILES or sum(result.values()) > MAX_TASK_BYTES:
        raise ValueError
    return result


# Each refresh or collection spans multiple Docker and HTTPS calls. Keep its
# deadline local to the calling context so heartbeats are unaffected.
transfer_deadline: ContextVar[float | None] = ContextVar(
    "transfer_deadline", default=None
)


def timeout(default: float) -> float:
    deadline = transfer_deadline.get()
    if deadline is None:
        return default
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError
    return min(default, remaining)
