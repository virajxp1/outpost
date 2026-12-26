"""Optional diagnostics from the worker's one edit and clean test run."""

import json
import re
from collections.abc import Callable
from pathlib import Path

from outpost.adapters.git import GitUnavailable, git
from outpost.kernel.redaction import clean
from outpost.worker.repository import TEST_COMMAND

type Sender = Callable[[str, bytes], bytes]


def send(
    request: Sender,
    fields: dict[str, object],
    key: str,
    text: str,
    limit: int,
    clipped: bool = False,
) -> None:
    text = clean(text)
    excerpt = text[:limit]
    while True:
        data = json.dumps(
            {**fields, key: excerpt, "truncated": clipped or len(excerpt) < len(text)},
            ensure_ascii=False,
        ).encode()
        if len(data) <= 16384:
            break
        excerpt = excerpt[: len(excerpt) // 2]
    try:
        request("activity", data)
    except OSError:
        pass


def edit(request: Sender, name: str, repo: Path) -> None:
    # The proposal commits exactly one file. Count only lines inside its hunks.
    try:
        patch = git(
            repo,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--minimal",
            "refs/heads/result^",
            "refs/heads/result",
        ).decode()
    except (GitUnavailable, UnicodeError):
        return
    _, marker, body = patch.partition("\n@@ ")
    if not marker:
        return
    # Git can shorten function headings mid-token before we can redact them.
    hunks = re.sub(
        r"^(@@ [^@\n]+ @@).*", r"\1", marker.lstrip("\n") + body, flags=re.MULTILINE
    )
    lines = hunks.split("\n")
    diff = f"--- a/{name}\n+++ b/{name}\n{hunks}"
    name = clean(name)
    fields: dict[str, object] = {
        "kind": "edit",
        "path": name[:256],
        "added": sum(line.startswith("+") for line in lines),
        "removed": sum(line.startswith("-") for line in lines),
    }
    send(request, fields, "diff", diff, 4096, len(name) > 256)


def result(request: Sender, output: bytes, passed: bool) -> None:
    send(
        request,
        {"kind": "test", "command": TEST_COMMAND, "passed": passed},
        "output",
        output.decode(errors="replace"),
        2048,
    )
