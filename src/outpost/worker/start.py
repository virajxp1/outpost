"""Start one worker on this VM. The core sends the job on stdin over SSH."""

import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryFile

RUN = Path("/run/outpost")
MAX_JOB = 256 << 10


def start(command: list[str], job: bytes, *, folder: Path = RUN) -> None:
    """Refuse a second job, since a VM belongs to one session."""
    if not command or not 0 < len(job) <= MAX_JOB:
        raise ValueError("Expected one command and a bounded job")
    marker = os.open(folder / "started", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(marker)
    with TemporaryFile() as data, (folder / "log").open("wb") as log:
        # The file has no name, so the token leaves no path on the disk.
        data.write(job)
        data.seek(0)
        subprocess.Popen(
            command,
            stdin=data,
            stdout=log,
            stderr=log,
            cwd="/",
            start_new_session=True,
        )


def main() -> None:
    module = sys.argv[1:]
    flag = [] if module and module[0].startswith("/") else ["-m"]
    try:
        start([sys.executable, *flag, *module], sys.stdin.buffer.read(MAX_JOB + 1))
    except (OSError, ValueError) as error:
        sys.exit(f"Worker not started: {type(error).__name__}")


if __name__ == "__main__":
    main()
