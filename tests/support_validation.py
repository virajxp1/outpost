"""Exercise the validator subprocess on synthetic Git data without Docker."""

import os
import sys
from pathlib import Path

import pytest

_CLI = r"""
import hashlib
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
assert args[:2] == ["--host", "unix:///fake"]
if args[2] in ("version", "image"):  # What the core asks before it starts.
    print("arm64")
    sys.exit(0)
assert args[2] in ("run", "ps", "rm")
end = args.index("-c") + 1 if args[2] == "run" else len(args)
with Path(__file__).with_suffix(".jsonl").open("a") as log:
    print(json.dumps(args[:end]), file=log)
if args[2] == "rm":
    sys.exit(0)
if args[2] == "ps":
    if os.getenv("OUTPOST_FAKE_PS") == "late":
        if Path(__file__).with_suffix(".jsonl").read_text().count('"ps"') == 2:
            print("a" * 64)
    sys.exit("private" if os.getenv("OUTPOST_FAKE_PS") == "fail" else 0)

assert args[end - 4] == "--entrypoint=python3"
assert args[end - 2:end] == ["-IB", "-c"]
fault = os.getenv("OUTPOST_FAKE_RUN")
if fault in ("partial", "truncated", "oversize"):
    # A plausible header lets the test detect a missed process or size failure.
    header = b"# v2 git bundle\n" + b"a" * 40 + b" refs/heads/outpost/1\n\nPACK"
    data = header.ljust(1 << 20 if fault == "oversize" else 512, b"x")
    sys.stdout.buffer.write(hashlib.sha256(data).digest())
    sys.stdout.buffer.write(data[:-1] if fault == "truncated" else data)
    sys.exit("private" if fault == "partial" else 0)
if fault == "timeout":
    time.sleep(60)
    sys.exit("private")

command = args[end - 2:]
for option in args[:end]:
    if option.startswith("--mount="):
        prefix = "--mount=type=bind,src="
        suffix = ",dst=/source-objects,readonly"
        assert option.startswith(prefix) and option.endswith(suffix)
        command[command.index("/source-objects", 3)] = option[len(prefix):-len(suffix)]
# The validator image has no outpost package, so hide this environment's copy.
os.execv(sys.executable, [sys.executable, "-S", *command])
"""


@pytest.fixture
def fake_validation_cli(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Return the JSONL command log, excluding validator source and data."""
    # The Git fixture commits everything under tmp_path.
    docker = tmp_path_factory.mktemp("validation") / "docker"
    docker.write_text(f"#!{sys.executable}\n{_CLI}")
    docker.chmod(0o700)
    monkeypatch.setenv("PATH", str(docker.parent), prepend=os.pathsep)
    monkeypatch.setenv("DOCKER_HOST", "unix:///fake")
    return docker.with_suffix(".jsonl")


@pytest.fixture
def validation_cli(request: pytest.FixtureRequest) -> None:
    """Use the real local daemon only for opt-in integration runs."""
    if os.getenv("OUTPOST_REAL_DOCKER") != "1":
        request.getfixturevalue("fake_validation_cli")
