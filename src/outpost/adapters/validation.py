"""Bound the transfer on the core side. All Git work runs in Docker."""

import hashlib
import io
import math
import os
import select
import subprocess
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryFile
from time import monotonic, sleep
from typing import BinaryIO
from uuid import uuid4

from outpost.adapters import git
from outpost.adapters.compute.docker import CODE_IMAGE, DockerError, local_host
from outpost.adapters.git import BundleError

WALL_SECONDS = 30


def _remaining(deadline: float) -> float:
    left = deadline - monotonic()
    if left <= 0:
        raise BundleError("Validation timed out")
    return left


def _chunks(stream: io.BytesIO | int, limit: int, deadline: float) -> Iterator[bytes]:
    poller = select.poll()
    if isinstance(stream, int):
        poller.register(stream, select.POLLIN)
    while True:
        timeout = _remaining(deadline)
        size = min(64 << 10, limit + 1)
        if isinstance(stream, io.BytesIO):
            chunk = stream.read(size)
        else:
            if not poller.poll(math.ceil(timeout * 1000)):
                raise BundleError("Validation timed out")
            chunk = os.read(stream, size)
        if not chunk:
            return
        limit -= len(chunk)
        if limit < 0:
            raise BundleError("Bundle too large")
        yield chunk


def _cleanup(client: list[str], name: str, *, uncertain: bool) -> None:
    def call(*args: str) -> bytes:
        return subprocess.run(
            [*client, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=True,
        ).stdout

    query = ("ps", "--all", "--quiet", "--no-trunc", f"--filter=name=^/{name}$")
    found = call(*query)
    # A daemon can finish creation after the attached client times out.
    if uncertain:
        for delay in (0.2, 0.5, 1.0):
            if found:
                break
            sleep(delay)
            found = call(*query)
    if found:
        try:
            call("rm", "--force", name)
        except subprocess.CalledProcessError:
            # --rm can race forced removal. Require confirmation either way.
            pass
        if call(*query):
            raise BundleError("Validator removal failed")


def _execute(
    command: list[str], upload: BinaryIO, limit: int, deadline: float
) -> tuple[int, bytearray]:
    with subprocess.Popen(
        command,
        stdin=upload,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    ) as process:
        try:
            assert process.stdout is not None
            output = bytearray()
            for chunk in _chunks(process.stdout.fileno(), limit + 32, deadline):
                output.extend(chunk)
            status = process.wait(timeout=_remaining(deadline))
        finally:
            if process.poll() is None:
                process.kill()
    return status, output


def _verified_output(status: int, output: bytearray) -> bytes:
    if status:
        raise BundleError(git.ERRORS.get(status, "Git validation failed"))
    data = bytes(memoryview(output)[32:])
    if hashlib.sha256(data).digest() != bytes(output[:32]):
        raise BundleError("Incomplete validator output")
    return data


def run_validation(
    base: str,
    limit: int,
    *,
    objects: Path | None = None,
    stream: io.BytesIO | io.FileIO | None = None,
    number: int = 0,
    count: int = 0,
) -> bytes:
    deadline = monotonic() + WALL_SECONDS
    name = f"outpost-validate-{uuid4().hex}"
    try:
        with TemporaryFile() as upload:
            if stream is not None:
                source = stream.fileno() if isinstance(stream, io.FileIO) else stream
                for chunk in _chunks(source, limit, deadline):
                    upload.write(chunk)
            size = upload.tell()
            upload.seek(0)
            client = [
                "docker",
                "--host",
                local_host(timeout=min(15, _remaining(deadline))),
            ]
            mount: list[str] = []
            if objects:
                mount = [
                    f"--mount=type=bind,src={objects},dst=/source-objects,readonly"
                ]
            command = [
                *client,
                "run",
                f"--name={name}",
                "--interactive",
                "--rm",
                "--pull=never",
                "--network=none",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--user=65534:65534",
                "--log-driver=none",
                "--pids-limit=16",
                "--memory=256m",
                "--memory-swap=256m",
                "--cpus=1",
                "--ipc=none",
                "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=96m,mode=1777",
                *mount,
                "--entrypoint=python3",
                CODE_IMAGE,
                "-IB",
                "-c",
                Path(git.__file__).read_text(),
                base,
                str(limit),
                str(number),
                str(count),
                str(size),
                "/source-objects" if objects else "",
            ]
            _remaining(deadline)
            status = 125  # Launch may still be in progress if the client dies.
            try:
                status, output = _execute(command, upload, limit, deadline)
            finally:
                _cleanup(client, name, uncertain=status == 125 or status < 0)
            result = _verified_output(status, output)
            _remaining(deadline)
            return result
    except subprocess.TimeoutExpired:
        raise BundleError("Validation timed out") from None
    except (DockerError, OSError, ValueError, subprocess.SubprocessError):
        raise BundleError("Isolated validation failed") from None
