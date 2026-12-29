"""Lockfiles are written by an attacker. Nothing here opens a connection."""

from pathlib import Path
from time import monotonic

import pytest
from support_packages import entry, lockfile, package, sri
from test_bundles import commit, git
from test_bundles import repo as repo

from outpost.adapters.npm import PackageRefused
from outpost.features.lockfile import (
    MAX_LOCKFILE_BYTES,
    read_lockfile,
    select_packages,
)

AT = "node_modules/left-pad"
URL = "https://registry.npmjs.org/left-pad/-/left-pad-1.3.0.tgz"


def refused(data: bytes) -> str:
    with pytest.raises(PackageRefused) as error:
        select_packages(data)
    message = str(error.value)
    assert message.isascii() and message.isprintable()
    return message


# PKG-2
def test_selects_pinned_packages() -> None:
    data = lockfile(
        {
            AT: entry(),
            "node_modules/@scope/JSON.x": entry("@scope/JSON.x", "2.0.0-rc.1", b"b"),
            "node_modules/@node_modules/a": entry("@node_modules/a", data=b"c"),
            # The same file in two places is one download.
            "node_modules/@scope/JSON.x/node_modules/left-pad": entry(),
            # npm writes the real name beside an alias.
            "node_modules/alias": entry("real", data=b"d") | {"name": "real"},
        }
    )
    assert select_packages(data) == (
        package(),
        package("@scope/JSON.x", "2.0.0-rc.1", b"b"),
        package("@node_modules/a", data=b"c"),
        package("real", data=b"d"),
    )
    assert package("@a/b").path == "/@a/b/-/b-1.3.0.tgz"


# PKG-3
@pytest.mark.parametrize(
    "resolved",
    [
        None,
        "",
        7,
        [URL],
        "http://registry.npmjs.org/left-pad/-/left-pad-1.3.0.tgz",
        "HTTPS://registry.npmjs.org/left-pad/-/left-pad-1.3.0.tgz",
        "https://registry.yarnpkg.com/left-pad/-/left-pad-1.3.0.tgz",
        "https://evil.example/left-pad/-/left-pad-1.3.0.tgz",
        "https://registry.npmjs.org.evil.example/left-pad/-/left-pad-1.3.0.tgz",
        "https://registry.npmjs.org./left-pad/-/left-pad-1.3.0.tgz",
        "https://REGISTRY.npmjs.org/left-pad/-/left-pad-1.3.0.tgz",
        "https://127.0.0.1/left-pad/-/left-pad-1.3.0.tgz",
        "https://2130706433/left-pad/-/left-pad-1.3.0.tgz",
        "https://169.254.169.254/computeMetadata/v1/",
        "https://[::1]/left-pad/-/left-pad-1.3.0.tgz",
        "https://localhost/left-pad/-/left-pad-1.3.0.tgz",
        "https://registry.npmjs.org:443/left-pad/-/left-pad-1.3.0.tgz",
        "https://registry.npmjs.org:8443/left-pad/-/left-pad-1.3.0.tgz",
        "https://user:pass@registry.npmjs.org/left-pad/-/left-pad-1.3.0.tgz",
        "https://registry.npmjs.org@evil.example/left-pad/-/left-pad-1.3.0.tgz",
        "https://registry.npmjs.org\\@evil.example/left-pad/-/left-pad-1.3.0.tgz",
        "https://registry.npmjs.org//evil.example/left-pad/-/left-pad-1.3.0.tgz",
        "//registry.npmjs.org/left-pad/-/left-pad-1.3.0.tgz",
        "https://registry.npmjs.org/x/../left-pad/-/left-pad-1.3.0.tgz",
        "https://registry.npmjs.org/left-pad/-/../../-/user/token",
        "https://registry.npmjs.org/x%2f..%2fleft-pad/-/left-pad-1.3.0.tgz",
        "https://registry.npmjs.org/left%2Dpad/-/left-pad-1.3.0.tgz",
        "https://registry.npmjs.org/left-pad%2f-%2fleft-pad-1.3.0.tgz",
        "https://registry.npmjs.org/other/-/other-1.3.0.tgz",
        "https://registry.npmjs.org/left-pad/-/left-pad-1.2.0.tgz",
        "https://registry.npmjs.org/left-pad",
        URL + "?token=secret",
        URL + "#sha1",
        URL + "\n",
        " " + URL,
        URL + "\r\nHost: evil.example",
        URL.replace("left", "l\u0435ft"),
        "file:../left-pad.tgz",
        "file:///etc/passwd",
        "../left-pad",
        "/etc/passwd",
        "git+ssh://git@github.com/x/left-pad.git#" + "a" * 40,
        "git+https://github.com/x/left-pad.git#" + "a" * 40,
        "git://github.com/x/left-pad.git",
        "github:x/left-pad",
        "ssh://git@github.com/x/left-pad.git",
        "ftp://registry.npmjs.org/left-pad/-/left-pad-1.3.0.tgz",
        "data:application/octet-stream;base64,AA==",
        "npm:left-pad@1.3.0",
    ],
)
def test_only_the_exact_registry_address(resolved: object) -> None:
    skipped: dict[str, object] = {"optional": True, "os": ["darwin"]}
    for extra in ({}, skipped):
        bad = entry(resolved=resolved) | extra
        assert f'"{AT}"' in refused(lockfile({"node_modules/a": entry("a"), AT: bad}))
    missing = entry()
    del missing["resolved"]
    assert "address" in refused(lockfile({AT: missing}))


# PKG-4
@pytest.mark.parametrize(
    "integrity",
    [
        None,
        "",
        5,
        [sri(b"tarball")],
        "sha1-X3kpjwA8S0ZOWGWLvUpbKnGjuUw=",
        "sha256-" + "A" * 43 + "=",
        "sha384-" + "A" * 64,
        "md5-1B2M2Y8AsgTpgAmY7PhCfg==",
        "SHA512-" + sri(b"tarball")[7:],
        sri(b"tarball")[7:],
        sri(b"tarball")[:-1],
        sri(b"tarball") + "?x",
        sri(b"tarball") + " " + sri(b"other"),
        sri(b"tarball") + " sha1-X3kpjwA8S0ZOWGWLvUpbKnGjuUw=",
        sri(b"tarball") + "\n",
        # The same bytes in another spelling, which npm would not match.
        "sha512-" + "A" * 85 + "B==",
        "sha512-" + "A" * 85 + "_==",
    ],
)
def test_needs_one_sha512(integrity: object) -> None:
    message = refused(lockfile({AT: entry(integrity=integrity)}))
    assert f'"{AT}"' in message and "SHA-512" in message
    missing = entry(optional=True, os=["win32"])
    del missing["integrity"]
    assert "SHA-512" in refused(lockfile({AT: missing}))


# PKG-3
@pytest.mark.parametrize(
    "location",
    [
        "packages/a",
        "../a",
        "/node_modules/a",
        "node_modules/../a",
        "node_modules/..",
        "node_modules/.bin",
        "node_modules/a/../b",
        "node_modules//a",
        "node_modules/a/",
        "node_modules/a/b",
        "node_modules/@a",
        "node_modules/@a/..",
        "node_modules/a%2fb",
        "node_modules/a?b",
        "node_modules/a b",
        "node_modules/a\n",
        "node_modules/a\\b",
        "node_modules/_a",
        "node_modules/node_modules",
        "node_modules/" + "a" * 215,
        "node_modules/a/" * 80 + "node_modules/a",
        "node_modules/\u0430",
        "node_modules/\ud800",
        "Node_Modules/a",
        "__proto__",
    ],
)
def test_bad_location(location: str) -> None:
    refused(lockfile({location: entry()}))


# PKG-3
@pytest.mark.parametrize(
    "fields",
    [
        {"name": "../x"},
        {"name": "x/y"},
        {"name": "@x/y/z"},
        {"name": ""},
        {"name": None},
        {"name": 3},
        {"version": "1.3"},
        {"version": "1.3.0/../../x"},
        {"version": "1.3.0?x"},
        {"version": "1.3.0+build"},
        {"version": "01.3.0"},
        {"version": "1.3.0\n"},
        {"version": "1.3.0-" + "a" * 300},
        {"version": "file:x"},
        {"version": None},
        {"link": True},
        {"link": False},
        {"optional": "yes"},
        {"inBundle": 1},
        {"os": 3},
        {"os": ["linux", 3]},
        {"cpu": {"arm64": True}},
        {"libc": True},
    ],
)
def test_bad_field(fields: dict[str, object]) -> None:
    assert f'"{AT}"' in refused(lockfile({AT: entry() | fields}))
    link = {"resolved": "packages/a", "link": True}
    assert "link" in refused(lockfile({AT: link}))


# PKG-3
def test_one_file_has_one_hash() -> None:
    nested = "node_modules/a/node_modules/left-pad"
    data = {"node_modules/a": entry("a"), AT: entry(), nested: entry(data=b"other")}
    assert "two hashes" in refused(lockfile(data))


# PKG-5
@pytest.mark.parametrize(
    ("fields", "fits"),
    [
        ({}, True),
        ({"os": ["linux"], "cpu": ["arm64"], "libc": ["musl"]}, True),
        ({"os": "linux", "cpu": "arm64", "libc": "musl"}, True),
        ({"os": ["darwin", "linux"]}, True),
        ({"os": ["any"]}, True),
        ({"os": []}, True),
        ({"os": ["!win32"]}, True),
        ({"os": ["!win32", "!darwin"], "cpu": ["!x64"]}, True),
        ({"os": ["darwin"]}, False),
        ({"os": ["!linux"]}, False),
        ({"os": ["linux", "!linux"]}, False),
        ({"os": ["any", "darwin"]}, False),
        ({"os": ["!win32", "darwin"]}, False),
        ({"cpu": ["x64"]}, False),
        ({"cpu": ["wasm32"]}, False),
        ({"cpu": ["arm"]}, False),
        ({"libc": ["glibc"]}, False),
        ({"os": ["linux"], "cpu": ["arm64"], "libc": ["glibc"]}, False),
    ],
)
def test_platform(fields: dict[str, object], fits: bool) -> None:
    """The rows follow checkList in npm-install-checks 7."""
    optional = lockfile({AT: entry(optional=True) | fields})
    assert select_packages(optional) == ((package(),) if fits else ())
    # npm stops when a required package does not fit. A dev flag changes nothing.
    for flags in ({}, {"dev": True}, {"devOptional": True}, {"optional": False}):
        required = lockfile({AT: entry() | flags | fields})
        if fits:
            assert select_packages(required) == (package(),)
        else:
            assert "platform" in refused(required)


# PKG-5
def test_bundled_packages() -> None:
    inner = {"version": "1.0.0", "inBundle": True}
    inside = AT + "/node_modules/b"
    for listed in (["b"], True):
        parent = entry(bundleDependencies=listed)
        assert select_packages(lockfile({AT: parent, inside: inner})) == (package(),)
        deeper = {inside: inner, inside + "/node_modules/c": inner}
        assert select_packages(lockfile({AT: parent} | deeper)) == (package(),)
    # A bundle flag alone must not hide a package without a hash.
    none: list[str] = []
    empty: tuple[dict[str, object], ...] = (
        {},
        {"bundleDependencies": none},
        {"bundleDependencies": False},
    )
    for bundle in empty:
        data = lockfile({AT: entry() | bundle, inside: inner})
        assert "SHA-512" in refused(data)
    assert "SHA-512" in refused(lockfile({"node_modules/b": inner}))
    # npm still downloads what the root project bundles.
    assert select_packages(lockfile({AT: entry(inBundle=True)})) == (package(),)
    parent = entry(bundleDependencies=["b"])
    full = entry("b", data=b"b", inBundle=True)
    assert select_packages(lockfile({AT: parent, inside: full})) == (package(),)
    bad = inner | {"resolved": "https://evil.example/b.tgz", "integrity": sri(b"b")}
    assert "address" in refused(lockfile({AT: parent, inside: bad}))


# PKG-1
@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"[]",
        b"null",
        b"{",
        b"\xff{}",
        b'\xef\xbb\xbf{"lockfileVersion": 3, "packages": {}}',
        '{"lockfileVersion": 3, "packages": {}}'.encode("utf-16"),
        b"[" * 200_000,
        b'{"lockfileVersion": 3, "packages": {}, "packages": {}}',
        b'{"lockfileVersion": 3, "packages": {"": {"a": 1, "a": 2}}}',
        b'{"lockfileVersion": 3, "packages": {}, "x": NaN}',
        b'{"lockfileVersion": ' + b"9" * 5000 + b', "packages": {}}',
        b'<<<<<<< a\n{"lockfileVersion": 3, "packages": {}}\n=======\n{}\n>>>>>>> b',
        b'{"packages": {}}',
        b'{"lockfileVersion": 1, "dependencies": {}}',
        b'{"lockfileVersion": 1, "packages": {}}',
        b'{"lockfileVersion": 4, "packages": {}}',
        b'{"lockfileVersion": "3", "packages": {}}',
        b'{"lockfileVersion": true, "packages": {}}',
        b'{"lockfileVersion": 3}',
        b'{"lockfileVersion": 3, "packages": []}',
        b'{"lockfileVersion": 3, "packages": {"node_modules/a": []}}',
        b'{"lockfileVersion": 3, "packages": {"node_modules/a": null}}',
    ],
)
def test_unreadable_lockfile(data: bytes) -> None:
    refused(data)


# PKG-1
def test_lockfile_size_and_version() -> None:
    data = lockfile({AT: entry()}, lockfileVersion=2, dependencies={"evil": {}})
    assert select_packages(data) == (package(),)
    full = data + b" " * (MAX_LOCKFILE_BYTES - len(data))
    assert select_packages(full) == (package(),)
    assert "large" in refused(full + b" ")


# PKG-1
def test_deep_nesting_is_cheap() -> None:
    deep = "node_modules/a/" * 500_000 + "node_modules/b"
    bundled = {"version": "1.0.0", "inBundle": True}
    started = monotonic()
    refused(lockfile({deep: bundled}))
    rows = {"node_modules/a/" * 60 + f"node_modules/b{n}": bundled for n in range(5000)}
    refused(lockfile(rows | {"node_modules/z": entry("z", integrity="")}))
    assert monotonic() - started < 10


# PKG-1
def test_message_hides_odd_characters() -> None:
    name = "node_modules/\u202e`<@everyone>\x1b[31m" + "x" * 500
    assert len(refused(lockfile({name: entry()}))) < 400


def tracked(repo: Path, files: dict[str, bytes]) -> str:
    for name, data in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(data)
    return commit(repo, "seed.txt", str(len(list(repo.iterdir()))))


# PKG-1
def test_reads_the_pinned_commit(repo: Path) -> None:
    old = lockfile({AT: entry()})
    base = tracked(repo, {"package-lock.json": old, "apps/web/package-lock.json": b"w"})
    tip = tracked(repo, {"package-lock.json": b"changed"})
    assert read_lockfile(repo, base, ".", first=base) == old
    assert read_lockfile(repo, base, "apps/web", first=base) == b"w"
    # The folder that did not change still matches the first task's commit.
    assert read_lockfile(repo, tip, "apps/web", first=base) == b"w"
    with pytest.raises(PackageRefused, match="changed"):
        read_lockfile(repo, tip, ".", first=base)


# PKG-1
def test_unusable_lockfile_in_git(repo: Path) -> None:
    base = tracked(repo, {"package-lock.json": b"{}", "a/npm-shrinkwrap.json": b"{}"})
    for folder in ("..", "/etc", "a/../b", "", "a//b", "a\n", "-a", "./a", "a/"):
        with pytest.raises(PackageRefused, match="folder"):
            read_lockfile(repo, base, folder, first=base)
    with pytest.raises(PackageRefused, match="npm-shrinkwrap.json"):
        read_lockfile(repo, base, "a", first=base)
    with pytest.raises(PackageRefused, match="No package-lock.json"):
        read_lockfile(repo, base, "missing", first=base)
    for bad in ("HEAD", "result", base[:12], base + "\n", "--help"):
        with pytest.raises(PackageRefused, match="commit"):
            read_lockfile(repo, bad, ".", first=bad)
    (repo / "b").mkdir()
    (repo / "b/package-lock.json").symlink_to("/etc/passwd")
    (repo / "c/package-lock.json").mkdir(parents=True)
    (repo / "c/package-lock.json/x").write_text("x")
    (repo / "d").symlink_to("a")
    big = tracked(repo, {"e/package-lock.json": b" " * (MAX_LOCKFILE_BYTES + 1)})
    for folder in ("b", "c"):
        with pytest.raises(PackageRefused, match="regular file"):
            read_lockfile(repo, big, folder, first=big)
    with pytest.raises(PackageRefused, match="No package-lock.json"):
        read_lockfile(repo, big, "d", first=big)
    with pytest.raises(PackageRefused, match="large"):
        read_lockfile(repo, big, "e", first=big)


# PKG-1
@pytest.mark.parametrize("folder", [".", "apps/web"])
def test_hostile_tree_order(repo: Path, folder: str) -> None:
    """Git stops early in a tree that is out of order when it looks for one name."""

    def write(kind: bytes, data: bytes) -> str:
        args = ("hash-object", "-w", "--literally", "-t", kind.decode(), "--stdin")
        return git(repo, *args, data=data).decode().strip()

    blob = bytes.fromhex(write(b"blob", lockfile({AT: entry()})))
    for names in (
        (b"package-lock.json", b"zzz", b"npm-shrinkwrap.json"),
        (b"package-lock.json", b"package-lock.json"),
        (b"zzz", b"package-lock.json", b"package-lock.json"),
    ):
        tree = write(b"tree", b"".join(b"100644 " + n + b"\0" + blob for n in names))
        for part in reversed(folder.split("/") if folder != "." else []):
            row = f"40000 {part}".encode() + b"\0" + bytes.fromhex(tree)
            tree = write(b"tree", row)
        tip = git(repo, "commit-tree", tree, "-m", "x").decode().strip()
        with pytest.raises(PackageRefused):
            read_lockfile(repo, tip, folder, first=tip)


# PKG-1
def test_shrinkwrap_beside_a_lockfile(repo: Path) -> None:
    """Old npm versions prefer it and new ones ignore it, so refuse both."""
    both = {"package-lock.json": lockfile({}), "npm-shrinkwrap.json": lockfile({})}
    base = tracked(repo, both)
    assert git(repo, "ls-files").count(b".json") == 2
    with pytest.raises(PackageRefused, match="npm-shrinkwrap.json"):
        read_lockfile(repo, base, ".", first=base)
