"""What the core lets an agent change. Every repository is synthetic."""

import io
import json
from pathlib import Path

import pytest
from support import Clock
from test_bundles import bundle, commit, git
from test_bundles import repo as repo
from test_gateway import start

from outpost.adapters.git import AUTHOR, MESSAGE, ChangeRefused, check_changes
from outpost.features.bundles import validate_result
from outpost.features.tasks import SessionDenied, TaskEngine
from outpost.kernel.tasks import Signal, State

PROTECTED = {
    "CI files": (
        ".github/workflows/ci.yml .circleci/config.yml .buildkite/pipeline.yml "
        ".gitlab-ci.yml .travis.yml azure-pipelines.yml Jenkinsfile"
    ),
    "Git or ownership files": ".gitmodules .gitattributes .gitignore CODEOWNERS",
    "hosting files": (
        "vercel.json vercel.toml vercel.ts render.yaml netlify.toml fly.toml "
        "railway.json railway.toml Procfile"
    ),
    "dependency files": (
        "package-lock.json npm-shrinkwrap.json yarn.lock pnpm-lock.yaml .npmrc "
        "requirements.txt requirements-dev.txt requirements.in requirements-dev.in "
        "uv.lock poetry.lock pnpm-workspace.yaml bun.lock bun.lockb "
        "package.yaml package.json5 pyproject.toml setup.py setup.cfg Pipfile"
    ),
    "editor or agent settings": (
        ".vscode/tasks.json .idea/x.xml .claude/settings.json .cursor/rules "
        ".cursorrules .codex/config.toml .gemini/settings.json .opencode/x "
        "opencode.json opencode.jsonc .mcp.json .husky/pre-commit .envrc "
        ".devcontainer/devcontainer.json .devcontainer.json"
    ),
    "agent instructions": ("AGENTS.md CLAUDE.md CLAUDE.local.md GEMINI.md CONTEXT.md"),
    "names that start with a dot": ".env .secret/x .yarnrc.yml .eslintrc.d/run.js",
}
NORMAL = (
    "README.md docs/guide.md src/app/[slug]/page.tsx src/app/(shop)/@cart/page.tsx "
    "src/app/[...all]/page.tsx src/app/(.)photo/page.tsx tests/test_app.py "
    "lib/c++/a+b.cc github/client.ts docs/agents.html src/vercel.tsx package.py "
    "src/requirements.py docs/requirements.md config/fly.yaml src/context.tsx "
    "src/lockfile.ts .env.example .prettierrc .prettierrc.json .prettierignore "
    "web/.eslintrc.cjs .editorconfig web/.nvmrc tsconfig.json next.config.js "
    "docs/caf\u00e9.md docs/\u65e5\u672c\u8a9e.md docs/\u043f\u043b\u0430\u043d.md"
).split()


@pytest.fixture
def base(repo: Path) -> str:
    return commit(repo, "seed.txt", "seed\n")


Files = dict[str, bytes | None]


def commits(
    repo: Path, changes: list[tuple[str | int, Files]], mode: str = "100644"
) -> list[str]:
    """Commit without a checkout, so any name works on any disk.

    A parent is a commit or the index of an earlier change. The last one becomes
    the result.
    """
    stream = b""
    for index, (parent, files) in enumerate(changes, 1):
        source = f":{parent + 1}" if isinstance(parent, int) else parent
        stream += (
            f"commit refs/heads/result\nmark :{index}\ncommitter {AUTHOR} 0 +0000\n"
            f"data {len(MESSAGE)}\n{MESSAGE}from {source}\n"
        ).encode()
        for path, data in sorted(files.items(), key=lambda item: item[1] is not None):
            name = '"' + "".join(f"\\{byte:03o}" for byte in path.encode()) + '"'
            if data is None:
                stream += f"D {name}\n".encode()
            else:
                stream += f"M {mode} inline {name}\ndata {len(data)}\n".encode()
                stream += data + b"\n"
        stream += b"\n"
    stream += b"".join(b"get-mark :%d\n" % n for n in range(1, len(changes) + 1))
    return git(repo, "fast-import", "--quiet", "--force", data=stream).decode().split()


def change(repo: Path, base: str, files: Files, mode: str = "100644") -> str:
    return commits(repo, [(base, files)], mode)[0]


def refused(repo: Path, tip: str) -> str:
    with pytest.raises(ChangeRefused) as error:
        check_changes(repo, [tip])
    return str(error.value)


# CHANGE-1
@pytest.mark.parametrize("rule", PROTECTED)
def test_protected_path(repo: Path, base: str, rule: str) -> None:
    names = [
        folder + path for path in PROTECTED[rule].split() for folder in ("", "a/b/")
    ]
    changes: list[tuple[str | int, Files]] = []
    for name in names:
        first = len(changes)
        steps: list[tuple[str | int, Files]] = [
            (base, {name: b"new\n"}),
            (first, {name: b"edited\n"}),
            (first, {name: None}),
            (first, {name: None, "moved.txt": b"new\n"}),
            (base, {"moved.txt": b"new\n"}),
            (first + 4, {"moved.txt": None, name: b"new\n"}),
        ]
        changes.extend(steps)
    tips = commits(repo, changes)
    for index, name in enumerate(names):
        for step in (0, 1, 2, 3, 5):
            message = refused(repo, tips[index * 6 + step])
            assert f'"{name}"' in message and rule in message
        check_changes(repo, [tips[index * 6 + 4]])


# CHANGE-1
def test_normal_edits_pass(repo: Path, base: str) -> None:
    for start_ in range(0, len(NORMAL), 10):
        names = NORMAL[start_ : start_ + 10]
        added = change(repo, base, dict.fromkeys(names, b"one\n"))
        check_changes(repo, [added])
        check_changes(repo, [change(repo, added, dict.fromkeys(names, b"two\n"))])
        moved = {names[0]: None, "src/renamed.txt": b"one\n"}
        check_changes(repo, [change(repo, added, moved)])
        check_changes(repo, [change(repo, added, dict.fromkeys(names, None))])


# CHANGE-2
@pytest.mark.parametrize(
    "path",
    [
        ".GitHub/workflows/x.yml",
        "agents.MD",
        "docs/JENKINSFILE",
        "Package-Lock.json",
        "\uff0egithub/x",  # Full-width dot.
        "\uff21GENTS.md",  # Full-width letter.
        "AGENTS\u2024md",  # One dot leader.
        "\u0410GENTS.md",  # Cyrillic capital A.
        "v\u0435rcel.json",  # Cyrillic e.
        "Pr\u03bfcfile",  # Greek omicron.
        "yarn.loc\u212a",  # Kelvin sign.
        "GEM\u0130N\u0130.md",  # Dotted capital I.
        "gem\u0131n\u0131.md",  # Dotless i.
        "\u00c1GENTS.md",  # Accent.
        "AGENTS.md ",
        "AGENTS.md.",
        "AGENTS.md\u2026",
        "AGENTS.md\u00a0",
        " AGENTS.md",
        "AGENTS.md::$DATA",
        "AGENTS\u200b.md",
        "AGENTS.md\ufe0f",
        "AGENTS\u3164.md",
        "AGENTS.md\u2800",
        "AGENTS\u2028.md",
        "AGENTS\u2065.md",
        "AGENTS\ufff0.md",
        "\u202edm.STNEGA",
        "docs\\..\\AGENTS.md",
        "docs\uff0fAGENTS.md",
        "GITHUB~1/x",
        "AGENTS.md\n",
        ".github./x",
        ".\uff25nv.example",
    ],
)
def test_lookalike(repo: Path, base: str, path: str) -> None:
    for name in (path, "web/" + path):
        added = change(repo, base, {name: b"new\n"})
        for tip in (added, change(repo, added, {name: None})):
            message = refused(repo, tip)
            assert message.isascii() and message.isprintable()


# CHANGE-2
def test_name_must_be_utf8(repo: Path, base: str) -> None:
    blob = git(repo, "hash-object", "-w", "--stdin", data=b"x\n").strip()
    tree = git(repo, "mktree", data=b"100644 blob " + blob + b"\tbad\xff\n")
    tip = git(repo, "commit-tree", tree.decode().strip(), "-p", base, "-m", "x")
    assert "bad\\xff" in refused(repo, tip.decode().strip())


# CHANGE-3
@pytest.mark.parametrize("mode", ["120000", "160000"])
def test_links(repo: Path, base: str, mode: str) -> None:
    def link(parent: str, name: str) -> str:
        if mode == "120000":
            return change(repo, parent, {name: b".github"}, mode)
        git(repo, "read-tree", parent)
        git(repo, "update-index", "--add", "--cacheinfo", f"{mode},{base},{name}")
        tree = git(repo, "write-tree").decode().strip()
        return git(repo, "commit-tree", tree, "-p", parent, "-m", "x").decode().strip()

    added = link(base, "docs/ci")
    for tip in (
        added,
        link(base, "seed.txt"),
        change(repo, added, {"docs/ci": None}),
        change(repo, added, {"docs/ci": b"text\n"}),
        change(repo, added, {"docs/ci": None, "docs/ci/x.yml": b"text\n"}),
    ):
        assert "link" in refused(repo, tip)


# CHANGE-3
def test_executable_bit(repo: Path, base: str) -> None:
    assert "executable" in refused(
        repo, change(repo, base, {"run.sh": b"a\n"}, "100755")
    )
    plain = change(repo, base, {"run.sh": b"a\n"})
    assert "executable" in refused(
        repo, change(repo, plain, {"run.sh": b"a\n"}, "100755")
    )
    script = change(repo, base, {"run.sh": b"a\n"}, "100755")
    check_changes(repo, [change(repo, script, {"run.sh": b"b\n"}, "100755")])
    check_changes(repo, [change(repo, script, {"run.sh": b"b\n"})])
    check_changes(repo, [change(repo, script, {"run.sh": None})])


# CHANGE-4
def test_file_count(repo: Path, base: str) -> None:
    files: Files = {f"docs/{n}.md": b"x\n" for n in range(20)}
    full = change(repo, base, files)
    check_changes(repo, [full])
    over = change(repo, base, files | {"docs/20.md": b"x\n"})
    assert "at most 20 files" in refused(repo, over)
    # Deletions and both names of a rename count too.
    assert "at most 20 files" in refused(
        repo, change(repo, full, dict.fromkeys(files, None) | {"new.md": b"x\n"})
    )


# CHANGE-4
def test_sizes(repo: Path, base: str) -> None:
    most = b"x" * (256 << 10)
    check_changes(repo, [change(repo, base, {"a.txt": most})])
    large = change(repo, base, {"docs/a.txt": most + b"x"})
    message = refused(repo, large)
    assert '"docs/a.txt"' in message and "256 KiB" in message
    # Removing or shrinking a large file is a normal edit.
    check_changes(repo, [change(repo, large, {"docs/a.txt": None})])
    check_changes(repo, [change(repo, large, {"docs/a.txt": b"small\n"})])
    four: Files = {f"{n}.txt": most for n in range(4)}
    check_changes(repo, [change(repo, base, four)])
    assert "1 MiB" in refused(repo, change(repo, base, four | {"e.txt": b"x"}))


# CHANGE-5
def test_plain_text_only(repo: Path, base: str) -> None:
    good = (
        "tab\tline\r\n caf\u00e9 \u05e9\u05dc\u05d5\u05dd \U0001f468\u200d\U0001f4bb\n"
    )
    check_changes(repo, [change(repo, base, {"a.txt": good.encode(), "b.txt": b""})])
    direction = "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e"
    direction += "\u2066\u2067\u2068\u2069"
    for bad in [b"\xff", b"\0", b"\x1b[31m", b"\x7f", b"\xc2\x85", b"\x0c"] + [
        char.encode() for char in direction
    ]:
        message = refused(repo, change(repo, base, {"docs/a.txt": b"ok " + bad}))
        assert '"docs/a.txt"' in message and "plain UTF-8 text" in message
    binary = change(repo, base, {"logo.png": b"\x89PNG\0"})
    check_changes(repo, [change(repo, binary, {"logo.png": None})])


def package(**fields: object) -> bytes:
    return json.dumps({"name": "web", "scripts": {"test": "jest"}} | fields).encode()


# CHANGE-6
@pytest.mark.parametrize(
    "field",
    "dependencies devDependencies peerDependencies optionalDependencies "
    "bundleDependencies bundledDependencies peerDependenciesMeta dependenciesMeta "
    "overrides resolutions pnpm packageManager workspaces catalog catalogs "
    "trustedDependencies patchedDependencies devEngines".split(),
)
def test_package_dependencies(repo: Path, base: str, field: str) -> None:
    for name in ("package.json", "apps/web/Package.json"):
        old = change(repo, base, {name: package(**{field: {"a": "1"}})})
        for tip in (
            old,
            change(repo, old, {name: package(**{field: {"a": "2"}})}),
            change(repo, old, {name: package()}),
            change(repo, old, {name: None}),
        ):
            message = refused(repo, tip)
            assert f'"{name}"' in message and "package.json" in message
        script = package(**{field: {"a": "1"}}, scripts={"test": "vitest"})
        check_changes(repo, [change(repo, old, {name: script})])


# CHANGE-6
def test_package_must_be_readable(repo: Path, base: str) -> None:
    plain = change(repo, base, {"package.json": package()})
    check_changes(repo, [plain])
    check_changes(repo, [change(repo, plain, {"package.json": None})])
    twice = b'{"dependencies": {"a": "1"}, "dependencies": {}}'
    for bad in (b"{", b"[]", twice, b'{"a": NaN}', b"[" * 100_000):
        assert "valid JSON" in refused(repo, change(repo, plain, {"package.json": bad}))
    broken = change(repo, base, {"package.json": b"{"})
    assert "valid JSON" in refused(
        repo, change(repo, broken, {"package.json": package()})
    )


# CHANGE-6
@pytest.mark.usefixtures("validation_cli")
@pytest.mark.parametrize("nest", ["[{}]", '{{"a":{}}}'])
def test_package_depth_has_a_fixed_limit(repo: Path, base: str, nest: str) -> None:
    """The worker and the validator run different interpreters with this file."""

    def nested(levels: int, inner: str = "1") -> str:
        """Return a change whose package.json has this many levels."""
        for _ in range(levels - 1):
            inner = nest.format(inner)
        text = f'{{"scripts": {inner}}}'
        return change(repo, base, {"package.json": text.encode()})

    # Brackets in a string are not levels, also after an escaped quote.
    for tip in (nested(100), nested(100, '"' + "[{" * 200 + '\\"[["')):
        check_changes(repo, [tip])
        validate_result(
            io.BytesIO(bundle(repo)), base, 1, max_bytes=1 << 20, max_commits=1
        )
    deep = nested(101)
    assert "100 levels" in refused(repo, deep)
    with pytest.raises(ChangeRefused, match="100 levels"):
        validate_result(
            io.BytesIO(bundle(repo)), base, 1, max_bytes=1 << 20, max_commits=1
        )


# CHANGE-7
def test_commit_text_is_fixed(repo: Path, base: str) -> None:
    good = change(repo, base, {"a.txt": b"x\n"})
    check_changes(repo, [good])
    raw = git(repo, "cat-file", "commit", good)
    person = AUTHOR.encode()
    for bad in (
        raw.replace(MESSAGE.encode(), b"Closes #1\n"),
        raw + b"Co-authored-by: x <x@example.org>\n",
        raw.replace(b"author " + person, b"author x <x@example.org>"),
        raw.replace(b"committer " + person, b"committer x <x@example.org>"),
        raw.replace(b"\n\n", b"\nencoding x\n\n", 1),
    ):
        assert bad != raw
        tip = git(repo, "hash-object", "-w", "-t", "commit", "--stdin", data=bad)
        assert "commit" in refused(repo, tip.decode().strip())


# CHANGE-7
@pytest.mark.usefixtures("validation_cli")
def test_one_commit(repo: Path, base: str) -> None:
    first = change(repo, base, {"a.txt": b"x\n"})
    change(repo, first, {"b.txt": b"x\n"})
    with pytest.raises(ChangeRefused, match="one commit"):
        validate_result(
            io.BytesIO(bundle(repo)), base, 1, max_bytes=100_000, max_commits=1
        )


# CHANGE-8
@pytest.mark.usefixtures("validation_cli")
@pytest.mark.parametrize("final", [True, False])
def test_refusal_ends_the_task(
    repo: Path, base: str, tmp_path_factory: pytest.TempPathFactory, final: bool
) -> None:
    path = tmp_path_factory.mktemp("queue") / "tasks.db"
    engine = TaskEngine(path, capacity=1, clock=Clock(), admit=lambda _: base)
    engine.set_daily_budget(100)
    number, session, token = start(engine)
    engine.worker_contact(number, session, token, Signal.READY)
    change(repo, base, {"web/.npmrc": b"x\n"})
    save = engine.accept_work if final else engine.save_checkpoint
    data = bundle(repo)
    with pytest.raises(ChangeRefused):
        save(number, session, token, io.BytesIO(data), max_bytes=100_000, max_commits=1)
    view = engine.view(number)
    assert view.state == State.FAILED
    assert view.reason == (
        'Change refused: "web/.npmrc": agents may not change dependency files'
    )
    with pytest.raises(SessionDenied):
        engine.check_worker(number, session, token)
    assert engine.saved_work(number, final=final) is None
    work = path.parent / "tasks.db.work"
    assert not work.exists() or not list(work.iterdir())
