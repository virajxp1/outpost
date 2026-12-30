"""Git commands and the self-contained program run inside the validator.

The validator image has no outpost package. Import only the standard library.
"""

import hashlib
import json
import os
import re
import resource
import signal
import subprocess
import sys
import unicodedata
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

_RESULT = re.compile(rb"# v2 git bundle\n([0-9a-f]{40}) refs/heads/result\n\n(?=PACK)")

_MAX_OBJECTS = 50_000
_MAX_EXPANDED = 64 << 20
ERRORS = {
    41: "Unrelated history",
    42: "Too much expanded data",
    43: "Too many objects",
    124: "Validation timed out",
}


# The only commit text the core accepts, because GitHub acts on some messages.
AUTHOR = "Outpost <worker@example.invalid>"
AUTHOR_FLAGS = ("-c", "user.name=Outpost", "-c", "user.email=worker@example.invalid")
MESSAGE = "Apply the agent change\n"
_COMMIT = re.compile(
    rf"tree [0-9a-f]{{40}}\n(parent [0-9a-f]{{40}}\n)+"
    rf"author {re.escape(AUTHOR)} [0-9]+ [+-][0-9]{{4}}\n"
    rf"committer {re.escape(AUTHOR)} [0-9]+ [+-][0-9]{{4}}\n\n{MESSAGE}".encode()
)

MAX_CHANGED_FILES = 20
MAX_FILE_BYTES = 256 << 10
MAX_CHANGE_BYTES = 1 << 20
# Far below what any interpreter can read, so both sides give the same answer.
MAX_JSON_DEPTH = 100

REFUSED = 40
RULES = {
    "ci": "agents may not change CI files",
    "git": "agents may not change Git or ownership files",
    "hosting": "agents may not change hosting files",
    "dependencies": "agents may not change dependency files",
    "settings": "agents may not change editor or agent settings",
    "instructions": "agents may not change agent instructions",
    "hidden": "agents may not change names that start with a dot",
    "name": "the name has hidden, reserved, leading or trailing characters",
    "link": "agents may not add, change or remove links and submodules",
    "executable": "agents may not make a file executable",
    "text": "the file must be plain UTF-8 text without control characters",
    "size": f"a changed file may hold at most {MAX_FILE_BYTES >> 10} KiB",
    "total": f"a change may hold at most {MAX_CHANGE_BYTES >> 20} MiB",
    "files": f"a change may touch at most {MAX_CHANGED_FILES} files",
    "package": "agents may not change dependencies or overrides in package.json",
    "json": "package.json must be valid JSON without repeated fields, "
    f"nested at most {MAX_JSON_DEPTH} levels deep",
    "commits": "a change must be one commit",
    "commit": "the commit must have Outpost's fixed author and message",
}
_NAMES = {
    name: rule
    for rule, names in {
        "ci": ".github .circleci .buildkite .gitlab-ci.yml .travis.yml "
        "azure-pipelines.yml jenkinsfile",
        "git": ".gitmodules .gitattributes .gitignore codeowners",
        "hosting": "vercel.json vercel.toml vercel.ts render.yaml netlify.toml "
        "fly.toml railway.json railway.toml procfile",
        "dependencies": "package-lock.json npm-shrinkwrap.json yarn.lock "
        "pnpm-lock.yaml .npmrc uv.lock poetry.lock pnpm-workspace.yaml bun.lock "
        "bun.lockb package.yaml package.json5 pyproject.toml setup.py setup.cfg "
        "pipfile",
        "settings": ".vscode .idea .claude .cursor .cursorrules .codex .gemini "
        ".opencode opencode.json opencode.jsonc .mcp.json .husky .envrc "
        ".devcontainer .devcontainer.json",
        "instructions": "agents.md claude.md claude.local.md gemini.md context.md",
    }.items()
    for name in names.split()
}
_REQUIREMENTS = re.compile(r"requirements.*\.(txt|in)")
_DOT_FILES = re.compile(
    r"\.(env\.example|prettierrc.*|prettierignore|eslintrc.*|editorconfig|nvmrc)"
)
# Fields that choose which packages are installed, or which tool installs them.
_PACKAGE_FIELDS = (
    "dependencies devDependencies peerDependencies optionalDependencies "
    "bundleDependencies bundledDependencies peerDependenciesMeta dependenciesMeta "
    "overrides resolutions pnpm packageManager workspaces catalog catalogs "
    "trustedDependencies patchedDependencies devEngines"
).split()
# Letters that look like Latin ones but survive NFKC and case folding.
_LOOKALIKES = str.maketrans(
    "\u0410\u0412\u0415\u0405\u0406\u0408\u041a\u041c\u041d\u041e\u0420\u0421\u0422\u0423\u0425"
    "\u0430\u0435\u043e\u0440\u0441\u0443\u0445\u0456\u0458\u0455\u0501\u04bb\u04cf\u051b\u051d"
    "\u0391\u0392\u0395\u0396\u0397\u0399\u039a\u039c\u039d\u039f\u03a1\u03a4\u03a5\u03a7"
    "\u03b1\u03b9\u03ba\u03bd\u03bf\u03c1\u03c5\u0131\u0251\u0261",
    "ABESIJKMHOPCTYXaeopcyxijsdhlqwABEZHIKMNOPTYXaikvopuiag",
)
# Characters that show nothing, beyond those in the Unicode C categories.
_INVISIBLE = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2028\u2029\u2065\u2800\u3164\ufe00-\ufe0f\uffa0\ufff0-\ufff8"
    "\U000e0000-\U000e0fff]"
)
# Windows drops trailing dots and spaces, and gives ":", "\\" and "~1" a meaning.
_RESERVED = re.compile(r"[\\:]|~[0-9]|(?:^|/)\s|[\s.](?:/|\Z)")
_DIRECTION = re.compile("[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_ODD_CHARACTER = re.compile(r"[^A-Za-z0-9 ._/@+()\[\]\\-]")
_TREE, _FILE, _SCRIPT = "040000", "100644", "100755"
_NO_BLOB = "0" * 40
# Exit code 1 from these answers a question. From others it is a failure.
_PREDICATES = ("check-ignore", "check-ref-format", "merge-base")


class BundleError(Exception):
    """The handoff failed. Never forward Git diagnostics from worker data."""


class TooLarge(BundleError):
    """The history is over an intake limit. It says nothing about its source."""


class GitUnavailable(BundleError):
    """Git could not run to completion. Retry without trusting any output."""


class ChangeRefused(BundleError):
    """The change breaks a rule. The text is safe to show the owner."""

    def __init__(self, rule: str, path: str | None = None) -> None:
        self.rule, self.path = rule, path
        super().__init__(refusal_text(rule, path))

    def encode(self) -> bytes:
        path = b"" if self.path is None else b"\0" + shown(self.path).encode()
        return self.rule.encode() + path

    @classmethod
    def decode(cls, data: bytes) -> "ChangeRefused":
        rule, found, path = data.decode("ascii", "replace").partition("\0")
        if rule not in RULES:
            raise BundleError("Git validation failed")
        return cls(rule, path if found else None)


def refusal_text(rule: str, path: str | None = None) -> str:
    name = f'"{shown(path)}": ' if path is not None else ""
    return f"Change refused: {name}{RULES[rule]}"


def shown(path: str) -> str:
    """Keep a name readable without letting it carry markup or hidden text."""

    def escape(match: re.Match[str]) -> str:
        code = ord(match[0])
        if code < 0x80 or 0xDC80 <= code <= 0xDCFF:  # Markup, or a byte not in UTF-8.
            return f"\\x{code & 0xFF:02x}"
        return ascii(match[0])[1:-1]

    text = _ODD_CHARACTER.sub(escape, path)
    return text if len(text) <= 200 else text[:197] + "..."


def git(directory: Path, *args: str, data: bytes = b"", literal: bool = True) -> bytes:
    try:
        return subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "pack.threads=1", *args],
            cwd=directory,
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(directory),
                "LC_ALL": "C",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_NO_REPLACE_OBJECTS": "1",
                # Real names hold brackets, which Git would read as a pattern.
                "GIT_LITERAL_PATHSPECS": str(int(literal)),
                "GIT_ALLOW_PROTOCOL": "file",
                "GIT_TERMINAL_PROMPT": "0",
            },
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=True,
        ).stdout
    except subprocess.TimeoutExpired:
        raise GitUnavailable("Validation timed out") from None
    except OSError:
        raise GitUnavailable("Git unavailable") from None
    except subprocess.CalledProcessError as error:
        # Only a negative predicate proves a publication conflict. A fatal
        # exit (for example ENOSPC during init) says nothing about ancestry.
        if error.returncode == 1 and args[0] == "merge-tree":
            return error.stdout  # A tree that holds conflict markers.
        if error.returncode == 1 and args[0] in _PREDICATES:
            raise BundleError(f"Git {args[0]} failed") from None
        raise GitUnavailable(f"Git {args[0]} unavailable") from None


def require_commit(directory: Path, oid: str) -> None:
    # Batch mode reports a missing object on stdout with a successful exit.
    kind = git(
        directory, "cat-file", "--batch-check=%(objecttype)", data=f"{oid}\n".encode()
    )
    if kind != b"commit\n":
        raise BundleError("Expected a commit")


def _canonical(text: str) -> str:
    """Give names that a person or a file system may confuse the same spelling."""
    letters = unicodedata.normalize("NFKD", text)
    base = "".join(c for c in letters if unicodedata.category(c) != "Mn")
    return unicodedata.normalize("NFKC", base.translate(_LOOKALIKES).casefold())


def path_rule(path: str, *, folder: bool = False) -> str | None:
    """Name the rule that keeps an agent away from this path, at any depth."""
    normal = unicodedata.normalize("NFKC", path)
    if (
        any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Co") for c in path)
        or _INVISIBLE.search(path)
        or _RESERVED.search(normal)
        or normal.count("/") != path.count("/")
    ):
        return "name"
    parts = _canonical(path).split("/")
    for index, part in enumerate(parts):
        rule = _NAMES.get(part)
        if rule or _REQUIREMENTS.fullmatch(part):
            return rule or "dependencies"
        if part.startswith("."):
            last = index == len(parts) - 1 and not folder
            if not last or not _DOT_FILES.fullmatch(path.rsplit("/", 1)[-1]):
                return "hidden"
    return None


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Repeated field")
    return fields


def _constant(name: str) -> None:
    raise ValueError(name)


def _require_shallow(text: str) -> None:
    """Count brackets outside strings before the parser recurses into them."""
    depth, quoted = 0, False
    for match in re.finditer(r'\\.|["\[\]{}]', text, re.DOTALL):
        mark = match[0]
        if mark == '"':
            quoted = not quoted
        elif not quoted and mark in "[{":
            depth += 1
            if depth > MAX_JSON_DEPTH:
                raise ValueError("Nested too deep")
        elif not quoted and mark in "]}":
            depth -= 1


def _package_fields(data: bytes) -> str:
    text = data.decode("utf-8-sig")
    _require_shallow(text)
    value: Any = json.loads(text, object_pairs_hook=_unique, parse_constant=_constant)
    if not isinstance(value, dict):
        raise ValueError("Expected an object")
    chosen: dict[str, Any] = {
        key: value[key] for key in _PACKAGE_FIELDS if key in value
    }
    return json.dumps(chosen, sort_keys=True)


def _is_plain(data: bytes) -> bool:
    try:
        text = data.decode()
    except UnicodeDecodeError:
        return False
    return not _DIRECTION.search(text) and not any(
        unicodedata.category(c) == "Cc" and c not in "\t\n\r" for c in text
    )


def _changed_files(directory: Path, commit: str) -> set[tuple[str, str, str]]:
    """Check names and modes. Return each path with its old and new blob."""
    # Without rename detection both names of a renamed file appear.
    output = git(
        directory,
        "diff-tree",
        "--raw",
        "--no-abbrev",
        "--no-renames",
        "--no-commit-id",
        "--root",
        "-m",
        "-r",
        "-t",
        "-z",
        commit,
    ).split(b"\0")
    files: set[tuple[str, str, str]] = set()
    rows = list(zip(output[::2], output[1::2], strict=False))
    # Name a file rather than its folder. A folder matters alone when it is empty.
    rows.sort(key=lambda row: _TREE.encode() in row[0][:14])
    for meta, name in rows:
        old, new, before, after, _ = meta.decode("ascii").removeprefix(":").split(" ")
        path = name.decode("utf-8", "surrogateescape")
        rule = path_rule(path, folder=_TREE in (old, new))
        if rule:
            raise ChangeRefused(rule, path)
        if _TREE in (old, new):
            continue
        if {"120000", "160000"} & {old, new} or new not in ("000000", _FILE, _SCRIPT):
            raise ChangeRefused("link", path)
        if new == _SCRIPT != old:
            raise ChangeRefused("executable", path)
        files.add((path, before, after))
    return files


def _check_package(directory: Path, path: str, blobs: tuple[str, str]) -> None:
    fields: list[str] = []
    for blob in blobs:
        try:
            if blob == _NO_BLOB:
                fields.append("{}")
                continue
            if _sizes(directory, [blob])[0] > MAX_FILE_BYTES:
                raise ValueError("Too large to compare")
            fields.append(_package_fields(git(directory, "cat-file", "blob", blob)))
        except (ValueError, RecursionError):
            raise ChangeRefused("json", path) from None
    if fields[0] != fields[1]:
        raise ChangeRefused("package", path)


def _sizes(directory: Path, blobs: list[str]) -> list[int]:
    data = "".join(f"{blob}\n" for blob in blobs).encode()
    output = git(directory, "cat-file", "--batch-check=%(objectsize)", data=data)
    return [int(line) for line in output.splitlines()]


def check_changes(directory: Path, commits: list[str]) -> None:
    """Refuse commits that touch protected files or exceed the change limits."""
    files: set[tuple[str, str, str]] = set()
    for commit in commits:
        files |= _changed_files(directory, commit)
        if not _COMMIT.fullmatch(git(directory, "cat-file", "commit", commit)):
            raise ChangeRefused("commit")
    if len({path for path, _, _ in files}) > MAX_CHANGED_FILES:
        raise ChangeRefused("files")
    _check_contents(
        directory, sorted((path, new) for path, _, new in files if new != _NO_BLOB)
    )
    for path, old, new in sorted(files):
        if _canonical(path).rsplit("/", 1)[-1] == "package.json":
            _check_package(directory, path, (old, new))


def _check_contents(directory: Path, written: list[tuple[str, str]]) -> None:
    sizes = _sizes(directory, [blob for _, blob in written])
    for (path, _), size in zip(written, sizes, strict=True):
        if size > MAX_FILE_BYTES:
            raise ChangeRefused("size", path)
    if sum(sizes) > MAX_CHANGE_BYTES:
        raise ChangeRefused("total")
    for path, blob in written:
        if not _is_plain(git(directory, "cat-file", "blob", blob)):
            raise ChangeRefused("text", path)


def _expanded(directory: Path, base: str | None = None) -> None:
    # Include unadvertised objects on intake. For trusted exports only the
    # assigned history matters. Count resolved sizes, even for deltas.
    check = ("cat-file", "--batch-check=%(objectsize)")
    if base is None:
        sizes = git(directory, *check, "--batch-all-objects", "--unordered")
    else:
        ids = git(directory, "rev-list", "--objects", "--no-object-names", base)
        if ids.count(b"\n") > _MAX_OBJECTS:
            raise TooLarge("Too many objects")
        sizes = git(directory, *check, data=ids)
    if sum(map(int, sizes.splitlines())) > _MAX_EXPANDED:
        raise TooLarge("Too much expanded data")


def index_pack(directory: Path, data: bytes, start: int) -> None:
    """Index a bundle's pack and enforce intake limits in a fresh repository."""
    # Check the pack header before invoking index-pack.
    if int.from_bytes(data[start + 8 : start + 12]) > _MAX_OBJECTS:
        raise TooLarge("Too many objects")
    # File mode rejects trailing bytes that Git permits on a stream.
    pack = directory / "objects/pack" / f"pack-{data[-20:].hex()}.pack"
    pack.write_bytes(data[start:])
    git(directory, "index-pack", "--strict", "--threads=1", str(pack))
    _expanded(directory)


def _validate(directory: Path, data: bytes, base: str, count: int) -> str:
    match = _RESULT.match(data)
    if not match:
        raise BundleError("Expected a single result ref in a v2 bundle")
    tip = match[1].decode("ascii")

    index_pack(directory, data, match.end())
    require_commit(directory, base)
    require_commit(directory, tip)
    git(directory, "merge-base", "--is-ancestor", base, tip)
    commits = (
        git(
            directory,
            "rev-list",
            f"--max-count={count + 1}",
            f"{base}..{tip}",
        )
        .decode("ascii")
        .splitlines()
    )
    if len(commits) > count == 1:
        raise ChangeRefused("commits")
    if not 1 <= len(commits) <= count:
        raise BundleError("Invalid proposed commit count")
    if git(directory, "rev-list", "--max-parents=0", "-1", f"{base}..{tip}"):
        raise BundleError("Unrelated history")
    check_changes(directory, commits)
    return tip


def _build(
    directory: Path,
    base: str,
    limit: int,
    number: int,
    count: int,
    size: int,
    source: str,
) -> bytes:
    git(directory, "init", "--bare", "--template=", "--object-format=sha1")
    if source:
        (directory / "objects/info/alternates").write_text(source + "\n")
        require_commit(directory, base)
        _expanded(directory, base)
        ref, tip = "refs/heads/base", base
    else:
        data = sys.stdin.buffer.read(limit + 1)
        if len(data) != size or size > limit:
            raise BundleError("Incomplete transfer")
        tip = _validate(directory, data, base, count)
        ref = f"refs/heads/outpost/{number}"
    git(directory, "update-ref", ref, tip)
    path = directory / "output.bundle"
    resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
    git(directory, "bundle", "create", "--version=2", str(path), ref)
    return path.read_bytes()


def _send(data: bytes) -> None:
    # Detect truncated stdout even if the transport exits successfully.
    sys.stdout.buffer.write(hashlib.sha256(data).digest())
    sys.stdout.buffer.write(data)


def _main() -> None:
    # PID 1 must also stop if the Docker client disappears mid-transfer.
    signal.signal(signal.SIGALRM, lambda _signum, _frame: os._exit(124))
    signal.alarm(30)
    resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
    _, base, limit, number, count, size, source = sys.argv
    with TemporaryDirectory() as temp:
        data = _build(
            Path(temp), base, int(limit), int(number), int(count), int(size), source
        )
    _send(data)


if __name__ == "__main__":
    try:
        _main()
    except ChangeRefused as refusal:
        _send(refusal.encode())
        sys.exit(REFUSED)
    except BundleError as error:
        sys.exit(next((code for code, text in ERRORS.items() if text == str(error)), 1))
