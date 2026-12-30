"""The core's own text in a draft: which checks passed, and a fixed warning."""

import pytest

from outpost.kernel.draft_text import END, START, WARNING, kind, place, section, weakens

TIP = "b" * 40
CHECKS = ("npm run lint", "npx --no-install tsc --noEmit")


# CHECK-6
def test_text_names_the_commands_and_the_commit() -> None:
    text = section(CHECKS, TIP, {"src/a.ts": 1})
    assert text.startswith(START) and text.endswith(END) and TIP in text
    assert "\n    npm run lint\n    npx --no-install tsc --noEmit\n" in text
    assert "Outpost replaces this section" in text
    assert "does not prove" in text and WARNING not in text
    warned = section(CHECKS, TIP, {"src/a.ts": 1, "a.test.ts": 1})
    assert WARNING in warned and "a.test.ts" not in warned


# CHECK-7
@pytest.mark.parametrize(
    "path",
    """package.json web/package.json Package.JSON tsconfig.json tsconfig.build.json
    jsconfig.json types/env.d.ts .eslintrc.cjs web/.eslintrc.json .prettierrc
    .prettierignore .editorconfig .nvmrc eslint.config.mjs vitest.config.ts
    vitest.workspace.ts next.config.js jest.setup.js setupTests.ts babel.config.js
    biome.json tslint.json config/eslint/base.js tools/lint.mjs scripts/check.sh
    Makefile turbo.json src/a.test.ts src/a.spec.tsx a_test.go test_a.py test.sh
    tests/helper.ts __tests__/a.ts src/__mocks__/fs.ts e2e/login.ts
    cypress/support.js src/__snapshots__/a.snap a.cy.ts test/fixtures/a.json
    src/testUtils.ts test-helpers.js cspell.json dprint.json knip.json
    gulpfile.js Gruntfile.js justfile script/run.js
    ci/index.js bin/check.mjs""".split(),
)
def test_change_that_can_weaken_a_check(path: str) -> None:
    assert weakens([path]) and weakens(["src/a.ts", path])


# CHECK-7
@pytest.mark.parametrize(
    "path",
    """README.md src/a.ts app/(shop)/page.tsx src/latest.ts src/contest/page.tsx
    src/protest.ts .env.example lib/inspect.ts public/a.svg src/config.ts
    docs/testimonials.md""".split(),
)
def test_other_change_has_no_warning(path: str) -> None:
    assert not weakens([path])


# CHECK-7
@pytest.mark.parametrize(
    ("line", "path", "expected"),
    [
        ("sh run.sh", "run.sh", True),
        ("cd web && node './ci/Verify.mjs' --all", "web/ci/verify.mjs", True),
        ("node ci/verify", "ci/verify.js", True),
        ("npm run lint", "src/run.ts", False),
        ("sh run.sh", "src/run.ts", False),
        ("npx prettier --check src", "src/a.ts", False),
        ("sh ./", "src/a.ts", False),
        ("sh ./", "LICENSE", False),
    ],
)
def test_change_to_a_file_that_a_check_names(
    line: str, path: str, expected: bool
) -> None:
    assert (WARNING in section((line,), TIP, {path: 1})) == expected


# CHECK-9
@pytest.mark.parametrize(
    ("expected", "paths"),
    {
        "code": "src/a.ts app/(shop)/page.tsx unknown strange.xyz src/latest.ts",
        "tests": "src/a.test.ts tests/data.json test_a.py a.cy.ts e2e/login.ts "
        "src/mocks/a.ts testing/a.ts",
        "generated files": "package-lock.json web/uv.lock a.min.js dist/a.js "
        "src/__snapshots__/a.snap",
        "docs": "README.md docs/a.png guide.mdx LICENSE",
        "configuration": "package.json tsconfig.json .eslintrc.cjs next.config.js "
        "a.yml Makefile",
    }.items(),
)
def test_kind_of_a_file(expected: str, paths: str) -> None:
    assert {kind(path) for path in paths.split()} == {expected}


# CHECK-9
def test_text_counts_lines_by_kind_and_names_no_file() -> None:
    hostile = "docs/@owner\n\n# [x](https://example.invalid)<!--.md"
    changed = {"a.ts": 7, "b.ts": 5, "a.test.ts": 3, hostile: 2, "logo.png": 0}
    text = section(CHECKS, TIP, changed)
    assert "\nLines added and removed: 12 code, 3 tests, 2 docs.\n" in text
    assert "@" not in text and "example" not in text and text.count("<!--") == 2
    assert "Lines added and removed: none." in section(CHECKS, TIP, {"logo.png": 0})


NEW = section(CHECKS, TIP, {})
OLD = section(("old",), "a" * 40, {"a.test.ts": 1})


# CHECK-8
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (OLD, NEW),
        (f"Mine.\n\n{OLD}\n\nAlso mine.", f"Mine.\n\n{NEW}\n\nAlso mine."),
        # GitHub's own editor sends such line ends. A person's text keeps them.
        (
            f"Mine.\r\n{OLD}\r\nx".replace("\n", "\r\n").replace("\r\r", "\r"),
            f"Mine.\r\n{NEW}\r\nx",
        ),
        (NEW, NEW),
        (None, None),
        ("", None),
        ("Only a person's text", None),
        (OLD.replace(END, ""), None),
        (OLD.replace(START, ""), None),
        (OLD + OLD, None),
        (OLD + START, None),
        (END + "text" + START, None),
    ],
)
def test_only_the_marked_section_changes(
    body: str | None, expected: str | None
) -> None:
    assert place(body, NEW) == expected
