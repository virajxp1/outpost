"""Install packages offline, with a container that is a local folder."""

import io
import json
import re
import subprocess
import sys
import tarfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from time import sleep
from typing import Any
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError
from support_packages import entry, lockfile, package

from outpost.adapters.compute import devcontainer, docker
from outpost.adapters.compute.devcontainer import Snapshot, Worker
from outpost.adapters.compute.docker import REAL, DockerError, ImageMissing
from outpost.kernel.images import IMAGES, RUN_SECONDS, Environment
from outpost.kernel.stops import Stop, Stopped
from outpost.worker import main, packages
from outpost.worker.repository import Base

A, B = package("a", data=b"a" * 100), package("@x/b", data=b"b" * 100)
NODE = Environment(
    image="node-22-alpine", folders=(".", "web"), checks=("npm run lint",)
)


class Fed(Worker):
    """Record the tar stream that a container would read."""

    code = b"OK"
    failure = ""

    def __init__(self) -> None:
        super().__init__("unix:///fake", "a" * 64)
        self.asked: list[tuple[Any, ...]] = []
        self.received = b""

    @contextmanager
    def stream(self, command: tuple[str, ...]) -> Generator[subprocess.Popen[bytes]]:
        end = "sys.exit(3)" if self.failure == "feed" else ""
        code = f"import sys; print(sys.stdin.buffer.read().hex()); {end}"
        with subprocess.Popen(
            [sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE
        ) as process:
            yield process
            assert process.stdout
            self.received = bytes.fromhex(process.stdout.read().decode())

    def run(self, command: tuple[str, ...], **options: Any) -> bytes:
        self.asked.append((command, options))
        if self.failure == "gone" or (self.failure == "run" and command != ("true",)):
            raise DockerError("lost")
        return self.code


def core(action: str, body: bytes) -> bytes:
    assert not body
    replies = {f"packages/{A.digest}": b"a" * 100, f"packages/{B.digest}": b"b" * 100}
    return replies[action]


LISTED = {A.path: A.digest, B.path: B.digest}


def stopped(reason: Stop) -> Any:
    return pytest.raises(Stopped, match=f"^{reason.value[:40]}")


# INSTALL-6
def test_install_feeds_checked_files() -> None:
    worker = Fed()
    packages.install(worker, core, LISTED, NODE.folders)
    with tarfile.open(fileobj=io.BytesIO(worker.received)) as archive:
        found = {
            member.name: archive.extractfile(member).read()  # pyright: ignore
            for member in archive
        }
    assert json.loads(found.pop("list.json")) == LISTED
    assert b"127.0.0.1" in found.pop("serve.js") and found.pop("check.js")
    assert found == {A.digest: b"a" * 100, B.digest: b"b" * 100}
    ((command, options),) = worker.asked
    script = command[2]
    assert command[3:] == ("install", ".", "web") and options["seconds"] == 420
    for flag in (
        "ci --ignore-scripts",
        "--replace-registry-host=always",
        "--heading=npm",
    ):
        assert flag in script


# INSTALL-3
def test_worker_checks_the_hash_again() -> None:
    with stopped(Stop.DOWNLOAD):
        packages.install(Fed(), MagicMock(return_value=b"other"), LISTED, NODE.folders)


# INSTALL-6
@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (b"EUSAGE", Stop.LOCKFILE),
        (b"E404", Stop.LOCKFILE),
        (b"ENOSPC", Stop.SPACE),
        (b"EINTEGRITY", Stop.INSTALL),
        (b"private text", Stop.INSTALL),
        (b"", Stop.INSTALL),
    ],
)
def test_failed_install_has_a_fixed_reason(code: bytes, reason: Stop) -> None:
    worker = Fed()
    worker.code = code
    with stopped(reason):
        packages.install(worker, core, LISTED, NODE.folders)


# INSTALL-6
@pytest.mark.parametrize(
    ("log", "status", "code"),
    [
        ("npm warn deprecated a@1.0.0: old", 0, "OK"),
        ("npm warn tar TAR_ENTRY_ERROR ENOSPC: no space left, write", 0, "ENOSPC"),
        ("npm warn tar TAR_ENTRY_ERROR EACCES: no, open", 0, "TAR_ENTRY_ERROR"),
        ("npm error code E404\nnpm error code EUSAGE", 1, "E404"),
        ("added 0 packages", 0, "INCOMPLETE"),
        ("lost", 1, ""),
    ],
)
def test_script_reports_what_npm_only_warns_about(
    tmp_path: Path, log: str, status: int, code: str
) -> None:
    folders = {"/workspace": tmp_path / "work", "/tmp/packages": tmp_path / "files"}
    script = packages._INSTALL  # pyright: ignore[reportPrivateUsage]
    for name, folder in folders.items():
        folder.mkdir()
        script = script.replace(name, str(folder))
    programs = {
        "node": f"""[ "$1" = serve.js ] || exit {int(log == "added 0 packages")}
            touch ready; exec sleep 30""",
        "npm": f"echo '{log}' >&2; exit {status}",
    }
    for name, text in programs.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{text}\n")
        (tmp_path / name).chmod(0o755)
    done = subprocess.run(
        ["sh", "-c", script, "install", "."],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
        capture_output=True,
        timeout=20,
    )
    assert done.stdout.decode() == code
    assert not folders["/tmp/packages"].exists()


# INSTALL-6
def test_repository_cannot_leave_out_the_programs(tmp_path: Path) -> None:
    """Run the real npm. Its scripts find their tools only in node_modules/.bin."""
    manifest = b'{"name": "a", "version": "1.0.0", "bin": {"tool": "run.js"}}'
    contents = {"package.json": manifest, "run.js": b"#!/usr/bin/env node\n"}
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in contents.items():
            info = tarfile.TarInfo(f"package/{name}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    item = package("a", "1.0.0", buffer.getvalue())
    work, files = tmp_path / "work", tmp_path / "files"
    script = packages._INSTALL  # pyright: ignore[reportPrivateUsage]
    script = script.replace("/workspace", str(work)).replace(
        "/tmp/packages", str(files)
    )
    for folder in (work, files):
        folder.mkdir()
    needs = {"name": "web", "version": "1.0.0", "dependencies": {"a": "1.0.0"}}
    lock = json.loads(
        lockfile(
            {
                "node_modules/a": entry(
                    "a", "1.0.0", buffer.getvalue(), bin={"tool": "run.js"}
                )
            }
        )
    )
    lock["packages"][""] = needs
    (work / "package.json").write_text(json.dumps(needs))
    (work / "package-lock.json").write_text(json.dumps(lock))
    (work / ".npmrc").write_text("bin-links=false\n")
    (files / "serve.js").write_text(packages._SERVER)  # pyright: ignore[reportPrivateUsage]
    (files / "check.js").write_text(packages._CHECK)  # pyright: ignore[reportPrivateUsage]
    (files / "list.json").write_text(json.dumps({item.path: item.digest}))
    (files / item.digest).write_bytes(buffer.getvalue())
    done = subprocess.run(
        ["sh", "-c", script, "install", "."], capture_output=True, timeout=60
    )
    assert done.stdout == b"OK" and (work / "node_modules/a/run.js").exists()
    assert (work / "node_modules/.bin/tool").exists()


# INSTALL-6
@pytest.mark.parametrize(
    ("entry", "complete"),
    [
        ({}, False),
        ({"dev": True}, False),
        ({"optional": True}, True),
        ({"devOptional": True}, True),
        ({"peer": True}, True),
    ],
)
def test_success_needs_every_required_package(
    tmp_path: Path, entry: dict[str, bool], complete: bool
) -> None:
    script = tmp_path / "check.js"
    script.write_text(packages._CHECK)  # pyright: ignore[reportPrivateUsage]
    found = {"": {}, "node_modules/a": {}, "node_modules/a/node_modules/b": entry}
    lock = json.dumps({"packages": found})
    (tmp_path / "package-lock.json").write_text(lock)
    (tmp_path / "node_modules/a").mkdir(parents=True)

    def passes() -> bool:
        command = ("node", str(script))
        return subprocess.run(command, cwd=tmp_path, check=False).returncode == 0

    assert passes() == complete
    (tmp_path / "node_modules/a/node_modules/b").mkdir(parents=True)
    assert passes()


# INSTALL-6
def test_slow_transfer_does_not_blame_the_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(action: str, body: bytes) -> bytes:
        sleep(0.5)
        return core(action, body)

    monkeypatch.setattr(packages, "TRANSFER_SECONDS", 0.1)
    with stopped(Stop.DOWNLOAD):
        packages.install(Fed(), slow, LISTED, NODE.folders)


# INSTALL-6
def test_failed_transfer() -> None:
    for failure, error in (("feed", Stop.SPACE), ("run", Stop.INSTALL)):
        worker = Fed()
        worker.failure = failure
        with stopped(error):
            packages.install(worker, core, LISTED, NODE.folders)
    worker = Fed()
    worker.failure = "gone"
    with pytest.raises(DockerError):  # Not the packages' fault.
        packages.install(worker, core, LISTED, NODE.folders)


# INSTALL-4
def test_core_answers() -> None:
    def deny(error: Exception) -> Any:
        return MagicMock(side_effect=["", error])

    with pytest.raises(PermissionError):  # The core has already said why.
        packages.listed(deny(PermissionError("packages")))
    with stopped(Stop.DOWNLOAD):
        packages.listed(deny(OSError("packages")))
    request = MagicMock(side_effect=[b"", json.dumps(LISTED).encode()])
    assert packages.listed(request) == LISTED
    # Contact first, since a long download must not look like a dead worker.
    assert [call.args[0] for call in request.call_args_list] == [
        "heartbeat",
        "packages",
    ]


# INSTALL-7
@pytest.mark.parametrize(
    ("files", "links", "folders", "refused"),
    [
        (["node_modules/own/a.js"], [], (".",), True),
        (["web/node_modules/own/a.js"], [], (".", "web"), True),
        (["node_modules"], [], (".",), True),
        ([], ["node_modules/own"], (".",), True),
        ([], ["web/node_modules"], ("web",), True),
        (["web/node_modules/own/a.js"], [], (".",), False),
        (["node_modules/own/a.js"], [], (), False),
        (["my_node_modules/a.js", "a.js"], [], (".",), False),
    ],
)
def test_tracked_packages_refused(
    files: list[str], links: list[str], folders: tuple[str, ...], refused: bool
) -> None:
    projects = ["package.json", "web/package.json"]
    base = Base(Snapshot.of(dict.fromkeys(files + projects, b"")), frozenset(links))
    if refused:
        with stopped(Stop.TRACKED):
            packages.require_installable(base, folders)
    else:
        packages.require_installable(base, folders)


# INSTALL-7
def test_install_folder_needs_its_own_package_file() -> None:
    base = Base(Snapshot.of({"package.json": b"{}"}), frozenset({"web/package.json"}))
    packages.require_installable(base, (".",))
    for folder in ("web", "other"):
        with stopped(Stop.LOCKFILE):
            packages.require_installable(base, (folder,))


# INSTALL-6 CHECK-5
def test_every_part_fits_in_the_start_of_a_task() -> None:
    seconds = main._SECONDS  # pyright: ignore[reportPrivateUsage]
    total = seconds["base"] + seconds["packages"]
    # The checks of the base come before the worker is ready.
    assert total + RUN_SECONDS <= 1800 - 120
    # The agent's packages and the checks of its change must also fit the hour.
    total += packages.TRANSFER_SECONDS + packages.INSTALL_SECONDS
    assert total + 2 * RUN_SECONDS <= REAL.seconds - 300


# INSTALL-8 CHECK-5
@pytest.mark.parametrize(
    "fields",
    [
        {"image": "node:22"},
        {"image": IMAGES["node-22-alpine"].reference},
        {"folders": ("../x",)},
        {"folders": ("/x",)},
        {"folders": ("web", "web")},
        {"folders": ("web/node_modules/x",)},
        {"folders": ("a b",)},
        {"folders": ("-x",)},
        {"folders": tuple("abcdef")},
        {"commands": ("x",)},
        {"checks": ()},
        {"checks": ("true",) * 6},
        {"checks": (" ",)},
        {"checks": ("a\nb",)},
        {"checks": ("caf\u00e9",)},
        {"checks": ("x" * 201,)},
        {"checks": ("echo '<!-- x -->'",)},
        {"check_seconds": 0},
        {"check_seconds": 601},
    ],
)
def test_owner_settings(fields: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Environment.model_validate(
            {"image": "node-22-alpine", "checks": ("npm test",)} | fields
        )


# INSTALL-8
def test_images_are_pinned() -> None:
    for image in IMAGES.values():
        assert re.fullmatch(r"[a-z0-9./-]+@sha256:[0-9a-f]{64}", image.reference)


# INSTALL-9
def test_missing_image_names_the_command(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []

    def call(*args: str, **_: object) -> str:
        calls.append(args)
        if "image" in args:
            raise DockerError("no such image")
        return "29"

    monkeypatch.setenv("DOCKER_HOST", "unix:///fake")
    monkeypatch.setattr(docker, "_call", call)
    with (
        pytest.raises(ImageMissing) as missing,
        devcontainer.launch(Snapshot.of({}), image="node-22-alpine"),
    ):
        pytest.fail("started without the image")
    assert missing.value.reference == IMAGES["node-22-alpine"].reference
    assert not any("run" in args or "pull" in args for args in calls)


# INSTALL-10
def test_container_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []

    def call(*args: str, **_: object) -> str:
        calls.append(args)
        if "inspect" in args:
            return "sha256:" + "0123456789abcdef" * 4
        return "a" * 64 if "run" in args else ""

    monkeypatch.setenv("DOCKER_HOST", "unix:///fake")
    monkeypatch.setattr(docker, "_call", call)
    monkeypatch.setattr(Worker, "run", MagicMock(return_value=b""))
    with devcontainer.launch(Snapshot.of({}), image="node-22-alpine"):
        pass
    (started,) = [args for args in calls if "run" in args]
    assert {
        *docker.HARDENED_FLAGS,
        "--pull=never",
        "--memory=4096m",
        "--memory-swap=4096m",
        "--cpus=2",
        "--pids-limit=512",
    } <= set(started)
    assert started[-2:] == (IMAGES["node-22-alpine"].reference, "3600")
    sizes = [
        int(part.removeprefix("size=").removesuffix("m"))
        for arg in started
        if arg.startswith("--tmpfs=")
        for part in arg.split(",")
        if part.startswith("size=")
    ]
    assert sum(sizes) == 2560
    assert not any("docker.sock" in arg or "--volume" in arg for arg in started)
