"""Optional diagnostics from the worker's one edit and clean test run."""

import json
from collections.abc import Callable
from difflib import unified_diff

from outpost.kernel.redaction import redact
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
    text = redact(text)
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


def edit(request: Sender, name: str, original: bytes, answer: bytes) -> None:
    lines = list(
        unified_diff(
            original.decode().splitlines(True),
            answer.decode().splitlines(True),
            "a/" + name,
            "b/" + name,
        )
    )
    name = redact(name)
    fields: dict[str, object] = {
        "kind": "edit",
        "path": name[:256],
        "added": sum(line.startswith("+") for line in lines[2:]),
        "removed": sum(line.startswith("-") for line in lines[2:]),
    }
    diff = "".join(
        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
        for line in lines
    )
    send(request, fields, "diff", diff, 4096, len(name) > 256)


def result(request: Sender, output: bytes, passed: bool) -> None:
    send(
        request,
        {"kind": "test", "command": TEST_COMMAND, "passed": passed},
        "output",
        output.decode(errors="replace"),
        2048,
    )
