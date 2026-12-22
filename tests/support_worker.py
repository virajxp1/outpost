"""A small ordinary repository with a failing test."""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from outpost.adapters.compute.docker import ALPINE
from outpost.adapters.git import git
from outpost.worker.repository import TEST_COMMAND

FILES = {
    ".devcontainer.json": json.dumps({"image": ALPINE}),
    "README.md": "Adds two numbers.\n",
    "lib/add.sh": "echo $(($1 - $2))\n",
    "test.sh": '[ "$(sh lib/add.sh 3 1)" = 4 ] && printf PASS\n',
}
FIXED = b"echo $(($1 + $2))\n"
LIVE_FILE = next(name for name in FILES if name.startswith("lib/"))
AUTHOR = ("-c", "user.name=x", "-c", "user.email=x@example.org")


def commit(root: Path, files: Mapping[str, str | bytes]) -> tuple[str, bytes]:
    root.mkdir()
    git(root, "init", "--template=", "--object-format=sha1", "-b", "base")
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode())
        if name.startswith("lib/"):
            path.chmod(0o755)
    git(root, "add", "-A")
    git(root, *AUTHOR, "commit", "-m", "base")
    base = git(root, "rev-parse", "HEAD").decode().strip()
    return base, git(root, "bundle", "create", "--version=2", "-", "refs/heads/base")


def replies(path: str) -> dict[str, Any]:
    """The agent's own record of one edit and one passing test, newest first."""
    shell = {
        "status": "completed",
        "input": {"command": TEST_COMMAND},
        "metadata": {"exit": 0, "truncated": False},
        "content": [{"type": "text", "text": "PASS"}],
    }
    edit = {"status": "completed", "input": {"path": path}}
    calls = [{"name": "shell", "state": shell}], [{"name": "edit", "state": edit}]
    return {
        "data": [
            {"type": "idle", "outcome": "succeeded"},
            {"type": "assistant", "finish": "stop"},
            *({"type": "assistant", "content": call} for call in calls),
            {"type": "user"},
        ]
    }
