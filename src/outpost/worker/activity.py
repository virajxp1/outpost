"""Optional diagnostics from the worker's one change and clean test run."""

import json
import re
from collections.abc import Callable
from pathlib import Path

from outpost.adapters.git import GitUnavailable, git
from outpost.kernel.redaction import clean
from outpost.worker.repository import TEST_COMMAND

_MOST_LINES = 65536  # The core's own limit.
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


def edit(request: Sender, names: list[str], repo: Path) -> None:
    """Report the whole change as one entry. Count only lines inside its hunks."""
    try:
        patch = git(
            repo,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--minimal",
            "refs/heads/result^",
            "refs/heads/result",
        ).decode()
    except (GitUnavailable, UnicodeError):
        return
    files: list[str] = []
    lines: list[str] = []
    # Every line of a file's contents starts with a space or a sign.
    for part in re.split(r"^diff --git .*\n", patch, flags=re.MULTILINE)[1:]:
        head, marker, body = part.partition("\n@@ ")
        if not marker:
            continue
        paths = [row for row in head.split("\n") if row.startswith(("--- ", "+++ "))]
        # Git can shorten function headings mid-token before we can redact them.
        hunks = re.sub(
            r"^(@@ [^@\n]+ @@).*", r"\1", marker[1:] + body, flags=re.MULTILINE
        )
        files.append("\n".join([*paths, hunks]))
        lines += hunks.split("\n")
    if not files:
        return
    name = clean(names[0] if len(names) == 1 else f"{len(names)} files")
    fields: dict[str, object] = {
        "kind": "edit",
        "path": name[:256],
        "added": min(sum(line.startswith("+") for line in lines), _MOST_LINES),
        "removed": min(sum(line.startswith("-") for line in lines), _MOST_LINES),
    }
    send(request, fields, "diff", "".join(files), 4096, len(name) > 256)


def result(request: Sender, output: bytes, passed: bool) -> None:
    send(
        request,
        {"kind": "test", "command": TEST_COMMAND, "passed": passed},
        "output",
        output.decode(errors="replace"),
        2048,
    )
