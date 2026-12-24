"""Shared wire limits for immutable, flat task files."""

import json
import re
from typing import cast

MAX_BYTES = 1 << 20
MAX_TASK_BYTES = 16 << 20
MAX_TASK_FILES = 256


def valid_name(name: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", name) is not None


def listing(data: bytes) -> dict[str, int]:
    rows: object = json.loads(data)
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
