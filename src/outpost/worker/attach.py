"""Join one session's devcontainer from its VM for the core's jump host."""

import os
import re
import subprocess
import sys

from outpost.kernel.validation import HEX64, SESSION_ID
from outpost.worker.opencode import API_PORT, HOST, WORKSPACE


def container(session: str) -> str:
    if SESSION_ID.fullmatch(session) is None:
        raise ValueError("invalid session")
    found = subprocess.run(
        [
            *("docker", "ps", "--quiet", "--no-trunc"),
            *("--filter", f"label=outpost.session={session}"),
        ],
        capture_output=True,
        check=True,
        text=True,
        timeout=15,
    ).stdout.split()
    if len(found) != 1 or re.fullmatch(HEX64, found[0]) is None:
        raise ValueError("no single session container")
    return found[0]


def command(session: str, action: str, port: str | None = None) -> list[str]:
    """Return the bridge command. An empty list means that only a check was asked."""
    number = port if port is None else int(port)
    if (number is not None) != (action == "port") or (
        number is not None and not 1 <= number <= 65535
    ):
        raise ValueError("unexpected port")
    inside = {
        "check": [],
        "shell": ["sh"],
        "agent": ["nc", HOST, str(API_PORT)],
        "port": ["nc", HOST, str(number)],
    }[action]
    target = container(session)
    return ["docker", "exec", "-i", "-w", WORKSPACE, target, *inside] if inside else []


def main() -> None:
    try:
        bridge = command(*sys.argv[1:])
        if bridge:
            os.execvp(bridge[0], bridge)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        sys.exit("Session is not available")


if __name__ == "__main__":
    main()
