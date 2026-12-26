"""Combine a stored prompt with its context, and name a task from it."""

import unicodedata
from functools import lru_cache

from outpost.kernel.redaction import redact

NAME_LENGTH = 60
_CONTEXT = "Owner-approved context:\n"
_REQUEST = "\n\nNew request:\n"


def continuation_prompt(context: str, prompt: str) -> str:
    # Indent a copy of the heading, so the first one always starts the request.
    # The line break before the context can be part of a copy.
    before = (_CONTEXT + context).replace(_REQUEST.rstrip("\n"), "\n\n New request:")
    return f"{before}{_REQUEST}{prompt}"


def _printable(line: str) -> str:
    """Drop control, format (such as bidirectional) and unassigned characters."""
    spaced = " ".join(line.split())
    return "".join(c for c in spaced if unicodedata.category(c)[0] != "C")


@lru_cache(maxsize=256)  # The panel polls. A prompt never changes.
def task_name(prompt: str, *, continued: bool = False) -> str | None:
    """Name a task for its owner only. The rest of the prompt stays private."""
    if continued:
        # Skip the context, which describes the earlier task.
        prompt = prompt.partition(_REQUEST)[2]
    line = next(iter(prompt.strip().splitlines()), "")
    # An invisible character can hide a token's start or split the token itself.
    name = redact(_printable(redact(line))).strip()
    if not any(c.isalnum() for c in name):
        return None
    if len(name) > NAME_LENGTH:
        name = name[: NAME_LENGTH - 1].rstrip() + "…"
    return name
