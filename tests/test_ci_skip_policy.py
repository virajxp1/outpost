import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

import tests.ci_skip_policy as skip_policy


def _session(
    exitstatus: pytest.ExitCode = pytest.ExitCode.OK,
) -> pytest.Session:
    session = SimpleNamespace(exitstatus=exitstatus, testsfailed=0, shouldfail=None)
    return cast(pytest.Session, session)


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
    skip_policy.pytest_runtest_logreport(_test_report(nodeid, skipped=True))


@pytest.fixture(autouse=True)
def _clean_policy_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(skip_policy, "blocked_nodeids", [])
    yield


@pytest.mark.parametrize("value", ["true", "1", "TRUE", "yes", "on"])
def test_ci_fails_on_unexpected_skip(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("CI", value)
    _report_skip("tests/test_example.py::test_skipped")
    session = _session()

    skip_policy.pytest_sessionfinish(session, pytest.ExitCode.OK)

    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    assert session.shouldfail == (
        "1 unexpected skipped or xfail/xpass test(s) in CI; failing run: "
        "tests/test_example.py::test_skipped"
    )


def test_ci_collects_skips_xfails_xpasses_and_module_skips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CI", "true")
    skip_policy.pytest_runtest_logreport(
        _test_report("tests/test_example.py::test_skipped", skipped=True)
    )
    skip_policy.pytest_runtest_logreport(
        _test_report("tests/test_example.py::test_xfail", skipped=True, wasxfail=True)
    )
    skip_policy.pytest_runtest_logreport(
        _test_report("tests/test_example.py::test_xpass", wasxfail=True)
    )
    skip_policy.pytest_collectreport(_collect_report("tests/test_example.py"))
    session = _session()

    skip_policy.pytest_sessionfinish(session, pytest.ExitCode.OK)

    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    assert session.shouldfail == (
        "4 unexpected skipped or xfail/xpass test(s) in CI; failing run: "
        "tests/test_example.py::test_skipped, tests/test_example.py::test_xfail, "
        "tests/test_example.py::test_xpass, tests/test_example.py"
    )


def test_ci_allows_allowlisted_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    monkeypatch.setitem(
        skip_policy.SKIP_ALLOWLIST,
        "tests/test_example.py::test_docker",
        "Requires a local Docker daemon",
    )
    _report_skip("tests/test_example.py::test_docker[case]")
    session = _session()

    skip_policy.pytest_sessionfinish(session, pytest.ExitCode.OK)

    assert session.exitstatus == pytest.ExitCode.OK
    assert session.shouldfail is None


def test_allowlist_trims_key_whitespace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    monkeypatch.setitem(
        skip_policy.SKIP_ALLOWLIST,
        " tests/test_example.py::test_docker ",
        "Requires a local Docker daemon",
    )
    _report_skip("tests/test_example.py::test_docker[case]")
    session = _session()

    skip_policy.pytest_sessionfinish(session, pytest.ExitCode.OK)

    assert session.exitstatus == pytest.ExitCode.OK
    assert session.shouldfail is None


@pytest.mark.parametrize("reason", [" ", "\u200b", "reason\nmore"])
def test_allowlist_requires_a_reason(
    monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    monkeypatch.setenv("CI", "true")
    monkeypatch.setitem(
        skip_policy.SKIP_ALLOWLIST, "tests/test_example.py::test_x", reason
    )
    _report_skip("tests/test_example.py::test_x")
    session = _session()

    skip_policy.pytest_sessionfinish(session, pytest.ExitCode.OK)

    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED


def test_runtestloop_marks_session_failed_before_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CI", "true")
    _report_skip("tests/test_example.py::test_skipped")
    session = _session()
    loop = skip_policy.pytest_runtestloop(session)
    next(loop)
    with pytest.raises(StopIteration):
        loop.send(True)

    assert session.testsfailed == 1


def test_runtestloop_ignores_allowlisted_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    monkeypatch.setitem(
        skip_policy.SKIP_ALLOWLIST, "tests/test_example.py::test_allowed", "Reason"
    )
    _report_skip("tests/test_example.py::test_allowed")
    session = _session()
    loop = skip_policy.pytest_runtestloop(session)
    next(loop)
    with pytest.raises(StopIteration):
        loop.send(True)

    assert session.testsfailed == 0


def test_existing_failure_status_is_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    _report_skip("tests/test_example.py::test_skipped")
    session = _session(pytest.ExitCode.INTERRUPTED)

    skip_policy.pytest_sessionfinish(session, int(pytest.ExitCode.INTERRUPTED))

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
    session = _session()

    skip_policy.pytest_sessionfinish(session, pytest.ExitCode.OK)

    assert session.exitstatus == pytest.ExitCode.OK
    assert session.shouldfail is None


def test_ci_zero_skips_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    session = _session()

    skip_policy.pytest_sessionfinish(session, pytest.ExitCode.OK)

    assert session.exitstatus == pytest.ExitCode.OK
    assert session.shouldfail is None


def _write_skip_probe(directory: Path) -> Path:
    probe = directory / "test_skip_probe.py"
    probe.write_text(
        "import pytest\n\n\n"
        "def test_pass_probe() -> None:\n"
        "    assert True\n\n\n"
        "def test_skip_probe() -> None:\n"
        "    pytest.skip('probe')\n\n\n"
        "@pytest.mark.xfail\n"
        "def test_xfail_probe() -> None:\n"
        "    assert False\n\n\n"
        "@pytest.mark.xfail\n"
        "def test_xpass_probe() -> None:\n"
        "    assert True\n"
    )
    return probe


def _run_pytest_probe(
    probe: Path,
    cwd: Path,
    env_value: str,
    *extra_args: str,
    isolated: bool = False,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["CI"] = env_value
    if isolated:
        tests_dir = Path(__file__).resolve().parent
        pythonpath = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            str(tests_dir) if not pythonpath else f"{tests_dir}{os.pathsep}{pythonpath}"
        )
    else:
        env.pop("PYTHONPATH", None)
    command = [sys.executable, "-m", "pytest"]
    if isolated:
        command.extend(["-p", "ci_skip_policy"])
    command.extend([*extra_args, str(probe)])
    return subprocess.run(
        command,
        cwd=cwd,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )


def _run_temp_probe(
    env_value: str,
    *extra_args: str,
    parent: Path | None = None,
    cwd: Path | None = None,
    isolated: bool = False,
    prefix: str = "skip_policy_",
) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory(prefix=prefix, dir=parent) as tmp:
        directory = Path(tmp)
        probe = _write_skip_probe(directory)
        return _run_pytest_probe(
            probe,
            cwd or directory,
            env_value,
            *extra_args,
            isolated=isolated,
        )


def _run_probe_skip(
    env_value: str, *extra_args: str
) -> subprocess.CompletedProcess[str]:
    return _run_temp_probe(env_value, *extra_args, isolated=True)


def _run_root_probe_skip(env_value: str) -> subprocess.CompletedProcess[str]:
    repo_root = Path(__file__).resolve().parent.parent
    return _run_temp_probe(
        env_value,
        "-q",
        parent=repo_root,
        cwd=repo_root,
        prefix="skip_policy_repo_",
    )


def test_ci_real_session_fails_skip_without_terminal_reporter() -> None:
    result = _run_probe_skip("true", "-p", "no:terminal")

    assert result.returncode == 1


def test_ci_real_session_reports_failure_before_summary() -> None:
    result = _run_probe_skip("true")

    assert result.returncode == 1
    banner = "unexpected skipped or xfail/xpass test(s) in CI; failing run:"
    assert banner in result.stdout
    assert result.stdout.index(banner) < result.stdout.index("1 passed")
    assert "test_xfail_probe" in result.stdout
    assert "test_xpass_probe" in result.stdout
    assert "test_skip_probe" in result.stdout


def test_non_ci_real_session_permits_skip() -> None:
    result = _run_probe_skip("false")

    assert result.returncode == 0


def test_ci_real_session_fails_module_skip() -> None:
    with tempfile.TemporaryDirectory(prefix="skip_policy_module_") as tmp:
        directory = Path(tmp)
        probe = directory / "test_module_skip.py"
        probe.write_text(
            "import pytest\n\npytest.skip('module', allow_module_level=True)\n"
        )
        result = _run_pytest_probe(
            probe,
            directory,
            "true",
            isolated=True,
        )

    assert result.returncode == 1
    assert "test_module_skip.py" in result.stdout


def test_root_conftest_applies_policy_to_repo_probes() -> None:
    result = _run_root_probe_skip("true")

    assert result.returncode == 1
    assert (
        "unexpected skipped or xfail/xpass test(s) in CI; failing run:" in result.stdout
    )
    assert "test_skip_probe.py::test_skip_probe" in result.stdout
