import sys
from types import FrameType
from typing import Any

import pytest

from outpost.features.workflows import check_workflows

FILE = ".github/workflows/build.yml"
OTHER = ".github/workflows/other.yaml"
END = ".github/workflows/end.yml"


def workflow(event: str = "push", job: str = "runs-on: ubuntu-latest") -> bytes:
    return (
        f"on: {event}\npermissions: {{contents: read}}\njobs:\n  build:\n    {job}\n"
    ).encode()


# FLOW-1
@pytest.mark.parametrize(
    "event",
    [
        "push",
        "[issues, pull_request]",
        "issues",
        "{issues: {types: [opened]}}",
        "{schedule: [{cron: '0 0 * * *'}], issues: {types: [status_changed]}}",
        "{push: {branches: ['outpost/1']}}",
        "{push: {branches: ['feat/**']}}",
        "{push: {branches-ignore: [main]}}",
        "{push: {tags: [v1], branches-ignore: [main]}}",
        "{push: {branches: [refs/heads/outpost/1]}}",
        "{push: {branches: [refs/heads/main]}}",
        "{push: {branches: [heads/outpost/1]}}",
        "{push: {branches: [/outpost/1]}}",
        "{push: {branches: [Outpost/1]}}",
        "{push: {branches: [main, '*']}}",
        "{push: {branches: main}}",
        "{push: {branches: [{a: b}]}}",
        "{push: {branches: [], tags: [v1]}}",
        "{push: {tags: ['']}}",
        "{push: {tags: [{a: b}]}}",
        "{push: {tags: [v1, [v2]]}}",
        "{push: {tags: ['!v1']}}",
        "{push: {tags: []}}",
        "{push: {tags: v1}}",
        "{push: {tags-ignore: ['']}}",
        "{push: {tags-ignore: []}}",
        "{push: {tags: [v1], tags-ignore: [v2]}}",
        "{push: {branches: [main], tags: ['']}}",
        "{push: {paths: [docs]}}",
        "{pull_request: {branches: [main], paths: [docs]}}",
        "workflow_dispatch",
        "release",
        "repository_dispatch",
    ],
)
def test_events(event: str) -> None:
    result = check_workflows({FILE: workflow(event)})
    assert result.jobs == ((FILE, "build"),)
    assert not result.problems


@pytest.mark.parametrize(
    "event",
    [
        "[schedule, workflow_call]",
        "{push: {branches: [main, stable]}}",
        "{push: {tags: ['v*']}}",
        "{push: {tags-ignore: [v1]}}",
        "{push: {tags: [v1], paths: [docs]}}",
        "{push: {tags: [v1], paths-ignore: [docs]}}",
        "{push: {tags: [v1, '!v1.0']}}",
        "{push: {branches: [main], tags: [v1]}}",
    ],
)
def test_excluded(event: str) -> None:
    result = check_workflows({FILE: workflow(event, "runs-on: self-hosted")})
    assert not result.jobs and not result.problems


# FLOW-2
def test_reasons() -> None:
    result = check_workflows(
        {
            FILE: workflow(
                "pull_request_target",
                "runs-on: self-hosted\n    permissions: write-all\n"
                "    environment: prod"
                "\n    if: false\n    env: {X: \"${{ secrets['PRIVATE_VALUE'] }}\"}",
            )
        }
    )
    assert {p.rule for p in result.problems} == {
        "trigger",
        "runner",
        "permissions",
        "environment",
        "secret",
    }
    assert all(
        p.file == FILE and p.job == "build" and p.line and p.fix
        for p in result.problems
    )
    assert "PRIVATE_VALUE" not in repr(result)


@pytest.mark.parametrize(
    ("field", "rule"),
    [
        ("runs-on: [ubuntu-latest]", "runner"),
        ("runs-on: ${{ matrix.os }}", "runner"),
        ("runs-on: ${{ inputs.os }}", "runner"),
        ("runs-on: custom", "runner"),
        ("permissions: read-all", "permissions"),
        ("permissions: {contents: write}", "permissions"),
        ("permissions: {contents: admin}", "permissions"),
        ("permissions: {contents: }", "permissions"),
        ("permissions: {issues: read}", "permissions"),
        ("permissions: {id-token: write}", "permissions"),
        ("secrets: inherit", "secret"),
        ("if: secrets.github_token", "secret"),
        ("if: toJSON(SeCrEtS)", "secret"),
        ("uses: org/repo/.github/workflows/a.yml@main", "call"),
        ("uses: ./.github/workflows/missing.yml", "call"),
    ],
)
def test_policy(field: str, rule: str) -> None:
    assert rule in {
        p.rule for p in check_workflows({FILE: workflow(job=field)}).problems
    }


def test_true_is_not_on() -> None:
    data = workflow().replace(b"on:", b"true:", 1)
    assert {p.rule for p in check_workflows({FILE: data}).problems} == {
        "shape",
        "trigger",
    }


def test_supported_fields() -> None:
    result = check_workflows(
        {
            FILE: b"""name: CI
run-name: CI
on: push
permissions: {}
env: {A: b}
defaults: {run: {shell: bash}}
concurrency: ci
jobs:
  first:
    runs-on: ubuntu-latest
  build:
    name: Build
    needs: first
    if: always()
    runs-on: ubuntu-latest
    permissions: {contents: read}
    concurrency: build
    outputs: {a: b}
    env: {A: b}
    defaults: {run: {shell: bash}}
    timeout-minutes: 5
    strategy: {matrix: {a: [1, 2]}}
    continue-on-error: true
    container: node:22
    services: {db: {image: postgres}}
    steps: [{run: make}]
  call:
    uses: ./.github/workflows/other.yaml
    with: {a: b}
""",
            OTHER: workflow("workflow_call"),
        }
    )
    assert len(result.jobs) == 4
    assert not result.problems


def test_blames_only_the_unsafe_job() -> None:
    data = workflow(job="runs-on: ubuntu-latest") + (
        b"  bad: {runs-on: ubuntu-latest, if: secrets.A}\n  empty: {name: x}\n"
    )
    result = check_workflows({FILE: data})
    assert [(p.job, p.rule) for p in result.problems] == [
        ("bad", "secret"),
        ("empty", "runner"),
    ]


def test_event_list_must_be_text() -> None:
    result = check_workflows({FILE: workflow("[{push: x}]")})
    assert [p.rule for p in result.problems] == ["trigger"]


def test_job_shape() -> None:
    for job in (b"build: {}", b"a b: {runs-on: ubuntu-latest}"):
        data = b"on: push\npermissions: {}\njobs:\n  " + job
        assert "shape" in {p.rule for p in check_workflows({FILE: data}).problems}


def test_defaults() -> None:
    data = workflow(job="runs-on: ubuntu-latest\n    if: secrets.GITHUB_TOKEN")
    assert not check_workflows({FILE: data}).problems
    missing = data.replace(b"permissions: {contents: read}\n", b"")
    assert check_workflows({FILE: missing}).problems
    for event in ("workflow_run", "future_event"):
        assert check_workflows({FILE: workflow(event)}).problems


@pytest.mark.parametrize(
    "runner",
    "ubuntu-slim ubuntu-latest ubuntu-22.04 ubuntu-24.04 ubuntu-26.04 "
    "ubuntu-22.04-arm ubuntu-24.04-arm ubuntu-26.04-arm windows-latest windows-2022 "
    "windows-2025 windows-2025-vs2026 windows-11-arm windows-11-vs2026-arm "
    "macos-latest macos-15 macos-15-intel macos-26 macos-26-intel xcode-27".split(),
)
def test_standard_runners(runner: str) -> None:
    assert not check_workflows({FILE: workflow(job=f"runs-on: {runner}")}).problems


@pytest.mark.parametrize(
    "extra",
    [
        "env: {X: '${{ toJSON(secrets) }}'}",
        "env: {X: '${{ SECRETS.X }}'}",
        "env: {X: '${{ secrets.GITHUB_TOKEN_2 }}'}",
        'env: {X: "${{ \\x73ecrets.X }}"}',
        "env: {'${{ secrets.X }}': y}",
        "run-name: ${{ secrets.X }}",
    ],
)
def test_workflow_secrets(extra: str) -> None:
    result = check_workflows({FILE: workflow() + extra.encode()})
    assert [(p.rule, p.job, p.line) for p in result.problems] == [
        ("secret", "build", 6)
    ]


def test_lines() -> None:
    result = check_workflows(
        {
            FILE: b"""on: push
jobs:
  build:
    name: q
    runs-on:
      group: big
    environment:
      name: prod
    permissions:
      contents: read
      issues: write
      actions: write
    env:
      A: b
      C: >-
        text
        ${{ secrets.X }}
    secrets: inherit
"""
        }
    )
    assert sorted((p.line, p.rule) for p in result.problems) == [
        (5, "runner"),
        (7, "environment"),
        (11, "permissions"),
        (12, "permissions"),
        (15, "secret"),
        (18, "secret"),
    ]


@pytest.mark.parametrize("jobs", [b"", b"jobs:\n", b"jobs: {}\n", b"jobs: [a]\n"])
def test_no_jobs(jobs: bytes) -> None:
    result = check_workflows({FILE: b"on: push\npermissions: {}\n" + jobs})
    assert [(p.job, p.rule) for p in result.problems] == [(None, "shape")]


def test_step_secrets() -> None:
    result = check_workflows(
        {
            FILE: b"""on: push
permissions: {contents: none}
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v6
        with: {token: "${{ secrets.GITHUB_TOKEN }}"}
      - uses: ./action
        with:
          key: ${{ secrets.A }}
      - run: echo ${{ secrets.B }}
      - if: secrets.C
        run: echo
"""
        }
    )
    assert [(p.rule, p.line) for p in result.problems] == [
        ("secret", 11),
        ("secret", 12),
        ("secret", 13),
    ]


def test_unknown_fields() -> None:
    data = workflow(job="runs-on: ubuntu-latest\n    snapshot: x") + b"future: x"
    result = check_workflows({FILE: data})
    assert [(p.rule, p.line) for p in result.problems] == [("shape", 7), ("shape", 6)]


# FLOW-3
def test_self_reference() -> None:
    files = {
        FILE: workflow(job=f"uses: $/{OTHER}"),
        OTHER: workflow("workflow_call", "runs-on: self-hosted"),
    }
    assert [(p.file, p.rule) for p in check_workflows(files).problems] == [
        (OTHER, "runner")
    ]
    files[FILE] = workflow(job=f"uses: $/{OTHER}@main")
    assert [p.rule for p in check_workflows(files).problems] == ["call"]


def test_call_target() -> None:
    call = f"uses: ./{OTHER}"
    # A file without workflow_call is not callable, even if it looks safe.
    files = {FILE: workflow(job=call), OTHER: workflow("issues")}
    assert [p.rule for p in check_workflows(files).problems] == ["call"]
    files[OTHER] = workflow("workflow_call")
    for field in ("runs-on: self-hosted", "steps: []"):
        files[FILE] = workflow(job=f"{call}\n    {field}")
        assert [p.rule for p in check_workflows(files).problems] == ["runner"]


@pytest.mark.parametrize("target", [f"ab{OTHER}", OTHER, "{a: b}", "", f".//{OTHER}"])
def test_call_syntax(target: str) -> None:
    files = {FILE: workflow(job=f"uses: {target}"), OTHER: workflow("workflow_call")}
    assert [p.rule for p in check_workflows(files).problems] == ["call"]


def test_shared_target_is_listed_once() -> None:
    first = workflow(job=f"uses: ./{OTHER}")
    files = {
        FILE: first + f"  again: {{uses: ./{OTHER}}}\n".encode(),
        OTHER: workflow("workflow_call", "runs-on: self-hosted"),
    }
    result = check_workflows(files)
    assert result.jobs == ((FILE, "build"), (OTHER, "build"), (FILE, "again"))
    assert [(p.file, p.rule) for p in result.problems] == [(OTHER, "runner")]


def test_call_permissions() -> None:
    files = {
        FILE: workflow(job=f"uses: ./{OTHER}"),
        OTHER: b"on: workflow_call\njobs: {a: {runs-on: ubuntu-latest}}",
    }
    assert [(p.file, p.rule) for p in check_workflows(files).problems] == [
        (OTHER, "permissions")
    ]


def test_calls() -> None:
    files = {
        FILE: workflow("push", f"uses: ./{OTHER}"),
        OTHER: workflow("workflow_call", f"uses: ./{END}"),
        END: workflow("workflow_call", "runs-on: self-hosted"),
    }
    result = check_workflows(files)
    assert len(result.jobs) == 3
    assert [(p.file, p.rule) for p in result.problems] == [(END, "runner")]
    files[END] = workflow("workflow_call")
    assert not check_workflows(files).problems
    files[END] = workflow("workflow_call", f"uses: ./{OTHER}")
    assert check_workflows(files).problems


# FLOW-4
@pytest.mark.parametrize(
    "data",
    [
        b"on: [",
        b"\xff",
        workflow() + b"on: issues",
        workflow() + b"ON: issues",
        workflow() + b"env: &a {X: x}\nname: *a",
        workflow() + b"name: &a hello",
        workflow() + b"name: !custom value",
        workflow() + b"name: " + b"[" * 1000 + b"]" * 1000,
        workflow() + b"#" * 300000,
        workflow() + b"---\non: issues",
        workflow() + b"env: {a: x, a: y}",
        workflow() + b"env: {a: x, A: y}",
        workflow() + b"env: {<<: x}",
        workflow() + b"env: {'': x}",
        workflow() + b"env: {[a]: x}",
        workflow() + "#\u0085env: {}".encode(),
        workflow() + "#\u2028env: {}".encode(),
        workflow() + "#\u2029env: {}".encode(),
        workflow() + "name: a\ufeffb".encode(),
        b"%YAML 1.2\n---\n" + workflow(),
        b"%TAG !e! tag:example.com,2000:\n---\n" + workflow(),
        b"",
        workflow() + b"name: \x01",
        workflow() + b"env: " + b"[" * 40 + b"]" * 40,
    ],
)
def test_invalid(data: bytes) -> None:
    result = check_workflows({FILE: data})
    assert [(p.job, p.rule) for p in result.problems] == [(None, "yaml")]


def test_invalid_line() -> None:
    for suffix in (b"env: ]", b"env: {a: x,\n  a: y}"):
        result = check_workflows({FILE: workflow() + b"name: x\n" + suffix})
        assert [p.line for p in result.problems] == [7 + suffix.count(b"\n")]


@pytest.mark.parametrize(
    "bad",
    [
        b'name: "\\uD800"',
        b'name: "\\x00"',
        b"name: \x01",
        b"name: \xff",
        "name: \u2028".encode(),
        "name: \ufeff".encode(),
        b"---\non: issues",
        b"name: !custom x",
    ],
)
def test_refused_text_line(bad: bytes) -> None:
    for newline in (b"\n", b"\r\n"):
        data = (workflow() + b"# note\n" + bad).replace(b"\n", newline)
        result = check_workflows({FILE: data})
        assert [(p.rule, p.line) for p in result.problems] == [("yaml", 7)]


def test_byte_order_mark() -> None:
    mark = b"\xef\xbb\xbf"
    assert not check_workflows({FILE: mark + workflow()}).problems
    data = mark + workflow() + "name: \u00e9\u00e9".encode() + b"\xff"
    result = check_workflows({FILE: data})
    assert [(p.rule, p.line) for p in result.problems] == [("yaml", 6)]


def test_lone_carriage_return() -> None:
    # Some parsers read the permissions as part of the comment.
    data = workflow().replace(b"permissions:", b"# note\rpermissions:")
    result = check_workflows({FILE: data})
    assert [(p.rule, p.line) for p in result.problems] == [("yaml", 2)]


def test_directive_line() -> None:
    result = check_workflows({FILE: b"# note\n%YAML 1.2\n---\n" + workflow()})
    assert [(p.rule, p.line) for p in result.problems] == [("yaml", 2)]


def test_longest_path() -> None:
    folder = ".github/workflows/"
    path = folder + "a" * (250 - len(folder) - 4) + ".yml"
    assert not check_workflows({path: workflow()}).problems
    result = check_workflows({path.replace(".yml", "a.yml"): workflow()})
    assert [(p.file, p.rule) for p in result.problems] == [
        (".github/workflows", "path")
    ]


def test_depth() -> None:
    data = workflow() + b"env: " + b"[" * 39 + b"]" * 39
    assert not check_workflows({FILE: data}).problems


@pytest.mark.parametrize(
    "suffix",
    [
        b'name: "\\UFFFFFFFF"',
        b'name: "\\uD800"',
        b'name: "\\x00"',
    ],
)
def test_bad_escape(suffix: bytes) -> None:
    assert check_workflows({FILE: workflow() + suffix}).problems


def test_limits() -> None:
    names = [f".github/workflows/{i}.yml" for i in range(101)]
    assert not check_workflows(dict.fromkeys(names[1:], workflow())).problems
    result = check_workflows(dict.fromkeys(names, workflow()))
    assert [p.rule for p in result.problems] == ["limit"]
    many = b"on: push\njobs:\n" + b"".join(
        f"  j{i}: {{runs-on: ubuntu-latest, permissions: {{}}}}\n".encode()
        for i in range(501)
    )
    assert [p.rule for p in check_workflows({FILE: many}).problems] == ["limit"]


# FLOW-4
def test_long_directive() -> None:
    assert check_workflows(
        {FILE: b"%YAML " + b"1" * 5000 + b".1\n---\n" + workflow()}
    ).problems


@pytest.mark.parametrize(
    ("path", "shown"),
    [
        ("build.yml", "build.yml"),
        (".github/workflows/README.md", ".github/workflows/README.md"),
        (".github/workflows/x/a.yml", ".github/workflows/x/a.yml"),
        (".github/workflows/a\nb.yml", ".github/workflows"),
        (f".github/workflows/{'a' * 252}.yml", ".github/workflows"),
        (".github/workflows/a\u202eb.yml", ".github/workflows"),
    ],
)
def test_paths(path: str, shown: str) -> None:
    result = check_workflows({path: workflow()})
    assert [(p.file, p.rule) for p in result.problems] == [(shown, "path")]


def test_repeats_do_not_hide_other_jobs() -> None:
    secrets = ", ".join(["'${{ secrets.A }}'"] * 1100)
    data = workflow(job=f"runs-on: ubuntu-latest\n    steps: [{secrets}]") + (
        b"  last: {runs-on: self-hosted}\n"
    )
    assert [(p.job, p.rule) for p in check_workflows({FILE: data}).problems] == [
        ("build", "secret"),
        ("last", "runner"),
    ]


def test_same_line() -> None:
    field = "env: {A: '${{ secrets.A }}', B: '${{ secrets.B }}'}"
    data = workflow(job=f"runs-on: ubuntu-latest\n    {field}")
    assert [p.rule for p in check_workflows({FILE: data}).problems] == ["secret"]


def work(files: dict[str, bytes]) -> int:
    count = 0

    def trace(frame: FrameType, event: str, _arg: object):
        nonlocal count
        frame.f_trace_opcodes = True
        count += event == "opcode"
        return trace

    before = sys.gettrace()
    sys.settrace(trace)
    try:
        check_workflows(files)
    finally:
        sys.settrace(before)
    return count


def test_shared_work_is_not_repeated_per_job() -> None:
    def permissions(jobs: int, width: int) -> dict[str, bytes]:
        names = "".join(f"  j{i}: {{runs-on: ubuntu-latest}}\n" for i in range(jobs))
        bad = ", ".join(f"p{i}: write" for i in range(width))
        return {FILE: f"on: push\njobs:\n{names}permissions: {{{bad}}}".encode()}

    def calls(jobs: int, width: int) -> dict[str, bytes]:
        names = "".join(f"  j{i}: {{uses: ./{OTHER}}}\n" for i in range(jobs))
        return {
            FILE: f"on: push\npermissions: {{}}\njobs:\n{names}".encode(),
            OTHER: workflow(f"[workflow_call{', issues' * width}]"),
        }

    for build in (permissions, calls):
        work(build(1, 1))  # Fill regular expression caches before counting.
        # Widening the shared part must cost the same for one job as for many.
        one = work(build(1, 200)) - work(build(1, 100))
        many = work(build(400, 200)) - work(build(400, 100))
        assert many < one * 1.5


def test_total_size() -> None:
    data = workflow() + b"#" * (256 * 1024 - len(workflow()))
    names = [f".github/workflows/{i}.yml" for i in range(9)]
    assert not check_workflows(dict.fromkeys(names[:8], data)).problems
    assert [p.rule for p in check_workflows(dict.fromkeys(names, data)).problems] == [
        "limit"
    ]


def test_problem_limit() -> None:
    jobs = "".join(f"  j{i}: {{}}\n" for i in range(500))
    env = "".join(f"  s{i}: secrets\n" for i in range(100))
    result = check_workflows({FILE: f"on: push\njobs:\n{jobs}env:\n{env}".encode()})
    assert len(result.jobs) == 500
    assert len(result.problems) == 1001
    assert result.problems[-1].rule == "limit"


def test_job_names() -> None:
    long, bad = "J" * 101, "a b"
    data = f"on: push\npermissions: {{}}\njobs:\n  {long}: {{}}\n  {bad}: {{}}\n"
    result = check_workflows({FILE: data.encode()})
    assert result.jobs == ((FILE, "<invalid>"),) * 2
    assert {p.job for p in result.problems} == {"<invalid>"}
    longest = workflow().replace(b"build", b"J" * 100)
    assert not check_workflows({FILE: longest}).problems


# FLOW-1
@pytest.mark.parametrize("null", ["null", "~", "Null", "NULL", ""])
@pytest.mark.parametrize(
    "field", ["branches", "branches-ignore", "tags", "tags-ignore", "paths"]
)
def test_null_filter(field: str, null: str) -> None:
    config = f"\n  push:\n    tags: [v1]\n    {field}:\n      - {null}\n"
    if field == "tags":
        config = config.replace("    tags: [v1]\n", "", 1)
    data = workflow(config)
    (problem,) = check_workflows({FILE: data}).problems
    assert (problem.rule, problem.acceptable) == ("trigger", False)
    assert data.decode().splitlines()[problem.line - 1].strip() == f"- {null}".strip()


def test_quoted_null_is_a_name() -> None:
    result = check_workflows({FILE: workflow("{push: {tags: ['null', '~']}}")})
    assert not result.jobs and not result.problems


# FLOW-5
WRITES = "runs-on: ubuntu-latest\n    permissions: {pages: write, id-token: write}"
SECRET = "runs-on: ubuntu-latest\n    env: {K: '${{ secrets.K }}'}"
LIMITED = "\n    environment: {name: github-pages, url: 'https://example.org'}"
PYPI = "\n    environment: pypi"
SAFE = "runs-on: ubuntu-latest"
MANUAL = "workflow_dispatch"
BOTH = "[workflow_dispatch, release]"
SECRET_ASKED = {("secret", True)}
DECIDES = ("environment", "pypi")


@pytest.mark.parametrize(
    ("event", "job", "expected"),
    [
        (MANUAL, WRITES, {("permissions", True)}),
        ("{workflow_dispatch: , schedule: [{cron: '0 0 * * *'}]}", WRITES, None),
        ("release", WRITES, {("permissions", True)}),
        ("repository_dispatch", WRITES, {("permissions", True)}),
        ("[workflow_dispatch, push]", WRITES, {("permissions", False)}),
        ("[workflow_dispatch, issues]", WRITES, {("permissions", False)}),
        (MANUAL, WRITES + LIMITED, {("permissions", True)}),
        ("push", WRITES + LIMITED, {("permissions", False), ("environment", False)}),
        (MANUAL, SECRET, {("secret", False)}),
        (MANUAL, SECRET + LIMITED, set[object]()),
        (MANUAL, SECRET + "\n    environment: github-pages", set[object]()),
        (
            MANUAL,
            SECRET + "\n    environment: other",
            {("secret", False), ("environment", False)},
        ),
        (
            MANUAL,
            SECRET + "\n    environment: ${{ inputs.name }}",
            {("secret", False), ("environment", False)},
        ),
        ("release", SECRET, {("secret", True)}),
        ("repository_dispatch", SECRET, {("secret", True)}),
        ("release", SECRET + LIMITED, {("secret", True)}),
        ("release", WRITES + PYPI, {("permissions", True), ("environment", True)}),
        ("release", SAFE + "\n    environment: '${{ x }}'", {("environment", False)}),
        ("release", SAFE + "\n    environment: {url: x}", {("environment", False)}),
        (BOTH, SAFE + PYPI, {("environment", False)}),
        ("repository_dispatch", SECRET + LIMITED, {("secret", True)}),
        ("repository_dispatch", WRITES + LIMITED, {("permissions", True)}),
        (BOTH, SECRET, {("secret", False)}),
        (BOTH, SECRET + LIMITED, {("secret", True)}),
        ("[workflow_dispatch, repository_dispatch]", SECRET + LIMITED, SECRET_ASKED),
        (MANUAL, "runs-on: custom", {("runner", False)}),
        (MANUAL, WRITES.replace("{pages: write, id-token: write}", "write-all"), 0),
        (MANUAL, WRITES.replace("pages: write", "pages: admin"), 0),
    ],
)
def test_owner_started(event: str, job: str, expected: object) -> None:
    result = check_workflows({FILE: workflow(event, job)}, frozenset({"github-pages"}))
    found = {(p.rule, p.acceptable) for p in result.problems}
    if expected is None:
        expected = {("permissions", True)}
    if expected == 0:
        assert ("permissions", False) in found
    else:
        assert found == expected


# FLOW-5: no environment protects a secret of the whole workflow.
@pytest.mark.parametrize(
    ("event", "job", "names"),
    [
        (MANUAL, SECRET + PYPI, {("secret", "pypi"), ("environment", "pypi")}),
        (MANUAL, SECRET + LIMITED, set[Any]()),
        (MANUAL, WRITES + PYPI, {("permissions", None), ("environment", "pypi")}),
        ("repository_dispatch", SECRET + PYPI, {("secret", None), DECIDES}),
        ("push", SECRET + PYPI, {("secret", None), ("environment", None)}),
        (MANUAL, SAFE + "\n    environment: '${{ x }}'", {("environment", None)}),
    ],
)
def test_names_the_environment_that_decides(event: str, job: str, names: Any) -> None:
    data, known = workflow(event, job), frozenset({"github-pages"})
    problems = check_workflows({FILE: data}, known).problems
    assert {(p.rule, p.environment) for p in problems} == names
    data += b"env: {K: '${{ secrets.K }}'}\n"
    problems = check_workflows({FILE: data}, known).problems
    assert {(p.rule, p.environment) for p in problems} == names | {("secret", None)}


@pytest.mark.parametrize(
    ("event", "remote"),
    [(MANUAL, False), ("release", True), ("repository_dispatch", True), (BOTH, True)],
)
def test_says_when_a_token_could_start_it(event: str, remote: bool) -> None:
    (problem,) = {
        (p.acceptable, p.remote)
        for p in check_workflows({FILE: workflow(event, WRITES)}).problems
    }
    assert problem == (True, remote)


def test_manual_job_needs_permissions() -> None:
    data = workflow(MANUAL).replace(b"permissions: {contents: read}\n", b"")
    (problem,) = check_workflows({FILE: data}).problems
    assert (problem.rule, problem.acceptable) == ("permissions", False)


def test_environments_start_unconfirmed() -> None:
    result = check_workflows({FILE: workflow(MANUAL, SECRET + LIMITED)})
    assert {(p.rule, p.acceptable) for p in result.problems} == {
        ("secret", False),
        ("environment", False),
    }


# A called file is only as safe as the least trusted event that can reach it.
@pytest.mark.parametrize("name", ["a", "z"])
@pytest.mark.parametrize(
    ("event", "acceptable"), [("release", True), ("pull_request", False)]
)
def test_called_from_owner_started(event: str, acceptable: bool, name: str) -> None:
    call = f"permissions: {{contents: read}}\n    uses: ./{END}"
    files = {
        FILE: workflow(MANUAL, call),
        f".github/workflows/{name}.yml": workflow(event, call),
        END: workflow("workflow_call", WRITES),
    }
    (problem,) = check_workflows(files).problems
    assert (problem.file, problem.acceptable) == (END, acceptable)


def test_reach_passes_through_calls() -> None:
    def call(target: str) -> str:
        return f"permissions: {{contents: read}}\n    uses: ./{target}"

    files = {
        FILE: workflow("push", call(OTHER)),
        OTHER: workflow("workflow_call", call(END)),
        END: workflow("[workflow_call, workflow_dispatch]", WRITES),
    }
    (problem,) = check_workflows(files).problems
    assert (problem.file, problem.acceptable) == (END, False)
