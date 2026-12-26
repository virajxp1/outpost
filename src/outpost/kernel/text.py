"""Combine a stored prompt with its context, and name a task from it."""

import re
import unicodedata
from functools import lru_cache

from outpost.kernel.redaction import clean, redact

NAME_LENGTH = 60
# A token is ASCII, so a joiner between two other characters hides none.
_EMOJI_JOINER = re.compile(r"(?<=[^\x00-\x7f])\u200d(?=[^\x00-\x7f])")
_CONTEXT = "Owner-approved context:\n"
_REQUEST = "\n\nNew request:\n"


def continuation_prompt(context: str, prompt: str) -> str:
    # Indent a copy of the heading, so the first one always starts the request.
    # The line break before the context can be part of a copy.
    before = (_CONTEXT + context).replace(_REQUEST.rstrip("\n"), "\n\n New request:")
    return f"{before}{_REQUEST}{prompt}"


@lru_cache(maxsize=256)  # The panel polls. A prompt never changes.
def task_name(prompt: str, *, continued: bool = False) -> str | None:
    """Name a task for its owner only. The rest of the prompt stays private."""
    if continued:
        # Skip the context, which describes the earlier task.
        prompt = prompt.partition(_REQUEST)[2]
    line = next(iter(prompt.strip().splitlines()), "")
    name = " ".join(line.split())
    # A color code or an invisible character can hide where a token starts or
    # split it. clean removes them, but it also matches tokens inside words such
    # as risk-assessment, so a plain line keeps the word boundaries.
    seen = _EMOJI_JOINER.sub("", name)
    hidden = any(unicodedata.category(c).startswith("C") for c in seen)
    name = (clean(name) if hidden else redact(seen)).strip()
    if not any(c.isalnum() for c in name):
        return None
    if len(name) > NAME_LENGTH:
        name = name[: NAME_LENGTH - 1].rstrip() + "…"
    return name
