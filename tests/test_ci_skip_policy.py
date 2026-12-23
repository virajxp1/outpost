import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import conftest as tests_conftest
import pytest


class _Reporter:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def write_sep(self, sep: str, title: str, **markup: bool) -> None:
        self.messages.append(title)


def _session(
    exitstatus: pytest.ExitCode = pytest.ExitCode.OK, *, reporter: bool = True
) -> tuple[pytest.Session, _Reporter]:
    terminal = _Reporter()

    def get_plugin(name: str) -> _Reporter | None:
        return terminal if reporter and name == "terminalreporter" else None

    config = SimpleNamespace(pluginmanager=SimpleNamespace(get_plugin=get_plugin))
    session = SimpleNamespace(config=config, exitstatus=exitstatus, testsfailed=0)
    return cast(pytest.Session, session), terminal


def _test_report(
    nodeid: str, *, skipped: bool = False, wasxfail: bool = False
) -> pytest.TestReport:
    attrs: dict[str, object] = {"nodeid": nodeid, "skipped": skipped}
    if wasxfail:
        attrs["wasxfail"] = "expected failure"
    return cast(pytest.TestReport, SimpleNamespace(**attrs))


def _collect_report(nodeid: str, *, skipped: bool = True) -> pytest.CollectReport:
    return cast(pytest.CollectReport, SimpleNamespace(nodeid=nodeid, skipped=skipped))


def _report_skip(nodeid: str) -> None:
    tests_conftest.pytest_runtest_logreport(_test_report(nodeid, skipped=True))


@pytest.fixture(autouse=True)
def _clean_policy_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(tests_conftest, "blocked_nodeids", [])
    yield


@pytest.mark.parametrize("value", ["true", "1", "TRUE"])
def test_ci_fails_on_unexpected_skip(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("CI", value)
    _report_skip("tests/test_example.py::test_skipped")
    session, reporter = _session()

    tests_conftest.pytest_sessionfinish(session, pytest.ExitCode.OK)

    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    assert reporter.messages == [
        "1 unexpected skipped or xfail/xpass test(s) in CI; failing run: "
        "tests/test_example.py::test_skipped"
    ]


def test_ci_collects_skips_xfails_xpasses_and_module_skips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CI", "true")
    tests_conftest.pytest_runtest_logreport(
        _test_report("tests/test_example.py::test_skipped", skipped=True)
    )
    tests_conftest.pytest_runtest_logreport(
        _test_report("tests/test_example.py::test_xfail", skipped=True, wasxfail=True)
    )
    tests_conftest.pytest_runtest_logreport(
        _test_report("tests/test_example.py::test_xpass", wasxfail=True)
    )
    tests_conftest.pytest_collectreport(_collect_report("tests/test_example.py"))
    session, reporter = _session()

    tests_conftest.pytest_sessionfinish(session, pytest.ExitCode.OK)

    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    assert reporter.messages == [
        "4 unexpected skipped or xfail/xpass test(s) in CI; failing run: "
        "tests/test_example.py::test_skipped, tests/test_example.py::test_xfail, "
        "tests/test_example.py::test_xpass, tests/test_example.py"
    ]


def test_ci_fails_without_terminal_reporter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CI", "true")
    _report_skip("tests/test_example.py::test_skipped")
    session, reporter = _session(reporter=False)

    tests_conftest.pytest_sessionfinish(session, pytest.ExitCode.OK)

    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    assert reporter.messages == []


def test_ci_allows_allowlisted_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    monkeypatch.setitem(
        tests_conftest.SKIP_ALLOWLIST,
        "tests/test_example.py::test_docker",
        "Requires a local Docker daemon",
    )
    _report_skip("tests/test_example.py::test_docker[case]")
    session, reporter = _session()

    tests_conftest.pytest_sessionfinish(session, pytest.ExitCode.OK)

    assert session.exitstatus == pytest.ExitCode.OK
    assert reporter.messages == []


def test_allowlist_trims_key_whitespace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    monkeypatch.setitem(
        tests_conftest.SKIP_ALLOWLIST,
        " tests/test_example.py::test_docker ",
        "Requires a local Docker daemon",
    )
    _report_skip("tests/test_example.py::test_docker[case]")
    session, reporter = _session()

    tests_conftest.pytest_sessionfinish(session, pytest.ExitCode.OK)

    assert session.exitstatus == pytest.ExitCode.OK
    assert reporter.messages == []


def test_allowlist_requires_a_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    monkeypatch.setitem(
        tests_conftest.SKIP_ALLOWLIST, "tests/test_example.py::test_x", " "
    )
    _report_skip("tests/test_example.py::test_x")
    session, _ = _session()

    tests_conftest.pytest_sessionfinish(session, pytest.ExitCode.OK)

    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED


def test_runtestloop_marks_session_failed_before_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CI", "true")
    _report_skip("tests/test_example.py::test_skipped")
    session, _ = _session()
    loop = tests_conftest.pytest_runtestloop(session)
    next(loop)
    with pytest.raises(StopIteration):
        loop.send(True)

    assert session.testsfailed == 1


def test_runtestloop_ignores_allowlisted_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    monkeypatch.setitem(
        tests_conftest.SKIP_ALLOWLIST, "tests/test_example.py::test_allowed", "Reason"
    )
    _report_skip("tests/test_example.py::test_allowed")
    session, _ = _session()
    loop = tests_conftest.pytest_runtestloop(session)
    next(loop)
    with pytest.raises(StopIteration):
        loop.send(True)

    assert session.testsfailed == 0


def test_existing_failure_status_is_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    _report_skip("tests/test_example.py::test_skipped")
    session, _ = _session(pytest.ExitCode.INTERRUPTED)

    tests_conftest.pytest_sessionfinish(session, int(pytest.ExitCode.INTERRUPTED))

    assert session.exitstatus == pytest.ExitCode.INTERRUPTED


@pytest.mark.parametrize("value", [None, "", "false", "0"])
def test_non_ci_permits_skips(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv("CI", raising=False)
    else:
        monkeypatch.setenv("CI", value)
    _report_skip("tests/test_example.py::test_skipped")
    session, reporter = _session()

    tests_conftest.pytest_sessionfinish(session, pytest.ExitCode.OK)

    assert session.exitstatus == pytest.ExitCode.OK
    assert reporter.messages == []


def test_ci_zero_skips_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    session, reporter = _session()

    tests_conftest.pytest_sessionfinish(session, pytest.ExitCode.OK)

    assert session.exitstatus == pytest.ExitCode.OK
    assert reporter.messages == []


def _run_probe_skip(
    env_value: str, *extra_args: str
) -> subprocess.CompletedProcess[str]:
    tests_dir = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory(dir=str(tests_dir), prefix=".skip_policy_") as tmp:
        probe = Path(tmp) / "test_skip_probe.py"
        probe.write_text(
            "import pytest\n\n\n"
            "def test_pass_probe() -> None:\n"
            "    assert True\n\n\n"
            "def test_skip_probe() -> None:\n"
            "    pytest.skip('probe')\n"
        )
        env = os.environ.copy()
        env["CI"] = env_value
        return subprocess.run(
            [sys.executable, "-m", "pytest", *extra_args, str(probe)],
            cwd=tests_dir.parent,
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )


def test_ci_real_session_fails_skip_without_terminal_reporter() -> None:
    result = _run_probe_skip("true", "-p", "no:terminal")

    assert result.returncode == 1


def test_ci_real_session_reports_failure_before_summary() -> None:
    result = _run_probe_skip("true")

    assert result.returncode == 1
    assert (
        "unexpected skipped or xfail/xpass test(s) in CI; failing run:" in result.stdout
    )


def test_non_ci_real_session_permits_skip() -> None:
    result = _run_probe_skip("false")

    assert result.returncode == 0
