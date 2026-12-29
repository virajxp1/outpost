"""List the registry files that one npm lockfile pins. Treat it as hostile.

The format and the platform rules follow npm 11: its package-lock.json page,
@npmcli/arborist and npm-install-checks.
"""

import json
import re
from base64 import b64decode, b64encode
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from outpost.adapters.git import git
from outpost.adapters.npm import NAME, Package, PackageRefused
from outpost.kernel.chat import unique_fields
from outpost.kernel.validation import PATH_SEGMENT_PATTERN, SHA1_ID

MAX_LOCKFILE_BYTES = 8 << 20
_MAX_LOCATION = 1024  # Keeps the work on deeply nested names small.
_LOCKFILE = "package-lock.json"
_SHRINKWRAP = "npm-shrinkwrap.json"
_FOLDER = re.compile(rf"\.|{PATH_SEGMENT_PATTERN}(?:/{PATH_SEGMENT_PATTERN})*")
_LOCATION = re.compile(rf"(?:node_modules/{NAME}/)*node_modules/(?P<name>{NAME})")
_SHA512 = re.compile(r"sha512-([A-Za-z0-9+/]{86}==)")

type _Entry = dict[str, object]


@dataclass(frozen=True)
class Platform:
    """What Node calls the worker's system, processor and C library."""

    os: str = "linux"
    cpu: str = "arm64"
    libc: str = "musl"


WORKER = Platform()


def read_lockfile(repository: Path, base: str, folder: str, *, first: str) -> bytes:
    """Read it from a commit in the core's mirror, never from a checkout.

    The first task's commit on the default branch must hold the same file. For a
    new task that is the base itself.
    """
    if not _FOLDER.fullmatch(folder):
        raise PackageRefused("the install folder is not valid", folder)
    if not SHA1_ID.fullmatch(base) or not SHA1_ID.fullmatch(first):
        raise PackageRefused("expected a full commit ID")
    prefix = "" if folder == "." else folder + "/"
    path = prefix + _LOCKFILE

    found = _listed(repository, base, prefix)
    if found != _listed(repository, first, prefix):
        raise PackageRefused("the lockfile changed since the first task", path)
    blob = _only_file(found, path)
    if int(git(repository, "cat-file", "-s", blob)) > MAX_LOCKFILE_BYTES:
        raise PackageRefused("the lockfile is too large", path)
    return git(repository, "cat-file", "blob", blob)


def _listed(repository: Path, commit: str, prefix: str) -> dict[str, list[str]]:
    """Return the mode, type and ID that a folder lists for each lockfile name."""
    # List the whole folder. A search for one name can miss it in a tree that a
    # hostile client wrote out of order.
    args = ("ls-tree", "-z", "--full-tree", commit, "--", *filter(None, [prefix]))
    found: dict[str, list[str]] = {_LOCKFILE: [], _SHRINKWRAP: []}
    for row in git(repository, *args).split(b"\0"):
        meta, _, name = row.partition(b"\t")
        for wanted, rows in found.items():
            if name == (prefix + wanted).encode():
                rows.append(meta.decode("ascii"))
    return found


def _only_file(found: dict[str, list[str]], path: str) -> str:
    if found[_SHRINKWRAP]:
        # npm 11 prefers this file. Later versions ignore it.
        raise PackageRefused(f"remove {_SHRINKWRAP} and use {_LOCKFILE}", path)
    if not found[_LOCKFILE]:
        raise PackageRefused(f"No {_LOCKFILE} in the install folder", path)
    if len(found[_LOCKFILE]) > 1:
        raise PackageRefused("the folder lists the lockfile twice", path)
    mode, _, blob = found[_LOCKFILE][0].split(" ")
    if mode not in ("100644", "100755"):
        raise PackageRefused("the lockfile must be a regular file", path)
    return blob


def select_packages(data: bytes, platform: Platform = WORKER) -> tuple[Package, ...]:
    """Return the files npm needs on this platform, after checking every entry.

    An optional package that names another platform is left out, as npm does. A
    package that names no C library stays, because the lockfile cannot tell.
    """
    entries = _entries(data)
    pinned: dict[str, Package] = {}
    chosen: dict[str, Package] = {}
    for location, entry in entries.items():
        if location == "":
            continue  # The project itself.
        package = _package(location, entry, entries)
        if package is None:
            continue
        if pinned.setdefault(package.path, package) != package:
            raise PackageRefused("one file has two hashes", location)
        if _fits(location, entry, platform):
            chosen[package.path] = package
        elif entry.get("optional") is not True:
            raise PackageRefused("it does not run on the worker's platform", location)
    return tuple(chosen.values())


def _constant(name: str) -> None:
    raise ValueError(name)


def _entries(data: bytes) -> dict[str, _Entry]:
    if len(data) > MAX_LOCKFILE_BYTES:
        raise PackageRefused("the lockfile is too large")
    try:
        value: object = json.loads(
            data.decode(), object_pairs_hook=unique_fields, parse_constant=_constant
        )
    except (ValueError, RecursionError):
        raise PackageRefused(
            "the lockfile must be valid JSON without repeated fields"
        ) from None
    top = cast(_Entry, value) if isinstance(value, dict) else {}
    version, packages = top.get("lockfileVersion"), top.get("packages")
    # Version 1 lacks what npm needs offline. Version 4 changes the packages.
    if type(version) is not int or version not in (2, 3):
        raise PackageRefused("the lockfile must have lockfileVersion 2 or 3")
    if not isinstance(packages, dict):
        raise PackageRefused("the lockfile lists no packages")
    entries = cast(dict[str, object], packages)
    for location, entry in entries.items():
        if not isinstance(entry, dict):
            raise PackageRefused("the entry is not valid", location)
    return cast(dict[str, _Entry], entries)


def _flag(location: str, entry: _Entry, name: str) -> bool:
    value = entry.get(name, False)
    if type(value) is not bool:
        raise PackageRefused(f"{name} must be true or false", location)
    return value


def _package(
    location: str, entry: _Entry, entries: dict[str, _Entry]
) -> Package | None:
    """Return what the entry pins, or None if its parent's file contains it."""
    if len(location) > _MAX_LOCATION:
        raise PackageRefused("the location is too long", location)
    match = _LOCATION.fullmatch(location)
    if match is None:
        raise PackageRefused("only packages in node_modules are supported", location)
    if "link" in entry:
        raise PackageRefused("links to folders are not supported", location)
    _flag(location, entry, "optional")
    bundled = _flag(location, entry, "inBundle") and _in_bundle(location, entries)
    if bundled and "resolved" not in entry and "integrity" not in entry:
        return None
    name, version = entry.get("name", match["name"]), entry.get("version")
    if type(name) is not str or type(version) is not str:
        raise PackageRefused("the name or version is not valid", location)
    integrity = entry.get("integrity")
    hashed = _SHA512.fullmatch(integrity) if type(integrity) is str else None
    digest = b64decode(hashed[1]) if hashed else b""
    # npm compares the text, so accept only the usual spelling of these bytes.
    if hashed is None or b64encode(digest).decode() != hashed[1]:
        raise PackageRefused("it needs exactly one SHA-512 hash", location)
    try:
        package = Package(name, version, digest.hex())
    except PackageRefused:
        raise PackageRefused("the name or version is not valid", location) from None
    # Compare text instead of parsing an address that an attacker wrote.
    if entry.get("resolved") != package.url:
        raise PackageRefused(f"its address must be {package.url}", location)
    return None if bundled else package


def _in_bundle(location: str, entries: dict[str, _Entry]) -> bool:
    """Whether a package above this one, not the project, says it bundles others."""
    end = location.rfind("/node_modules/")
    while end > 0:
        listed = entries.get(location[:end], {}).get("bundleDependencies")
        if listed is True or (isinstance(listed, list) and listed):
            return True
        end = location.rfind("/node_modules/", 0, end)
    return False


def _fits(location: str, entry: _Entry, platform: Platform) -> bool:
    # Read all three, so a bad field is refused whatever the others say.
    return all(
        [
            _allows(location, entry, "os", platform.os),
            _allows(location, entry, "cpu", platform.cpu),
            _allows(location, entry, "libc", platform.libc),
        ]
    )


def _allows(location: str, entry: _Entry, field: str, actual: str) -> bool:
    """Apply checkList from npm-install-checks."""
    value = entry.get(field, [])
    listed = cast(list[object], value) if isinstance(value, list) else [value]
    names = [name for name in listed if isinstance(name, str)]
    if len(names) != len(listed):
        raise PackageRefused(f"{field} is not valid", location)
    if names == ["any"]:
        return True
    denied = [name[1:] for name in names if name.startswith("!")]
    return actual not in denied and (actual in names or len(denied) == len(names))
