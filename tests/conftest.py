import os
from collections.abc import Generator
from typing import Protocol, cast

import pytest
from support import Clock
from support_validation import fake_validation_cli as fake_validation_cli
from support_validation import validation_cli as validation_cli


class _TerminalReporter(Protocol):
    def write_sep(self, sep: str, title: str, **markup: bool) -> None: ...


# Map a pytest node id, such as tests/test_file.py::test_name, to a one-line
# reason. Parametrized runs match their base node id. The suite has no
# intentionally skipped tests today, so keep this empty unless a skip is
# verified as legitimate for every CI environment.
SKIP_ALLOWLIST: dict[str, str] = {}
blocked_nodeids: list[str] = []


def _ci_enabled() -> bool:
    return os.getenv("CI", "").strip().lower() in {"1", "true"}


def _is_allowlisted(nodeid: str) -> bool:
    base = nodeid.split("[", 1)[0]
    for key, reason in SKIP_ALLOWLIST.items():
        if reason.strip() and key.strip() in (nodeid, base):
            return True
    return False


def _record(nodeid: str) -> None:
    if nodeid not in blocked_nodeids:
        blocked_nodeids.append(nodeid)


def _unexpected_nodeids() -> list[str]:
    return [nodeid for nodeid in blocked_nodeids if not _is_allowlisted(nodeid)]


def pytest_sessionstart(session: pytest.Session) -> None:
    blocked_nodeids.clear()


def pytest_collectreport(report: pytest.CollectReport) -> None:
    if report.skipped:
        _record(report.nodeid)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if report.skipped or hasattr(report, "wasxfail"):
        _record(report.nodeid)


@pytest.hookimpl(wrapper=True)
def pytest_runtestloop(session: pytest.Session) -> Generator[None, object, object]:
    result = yield
    if _ci_enabled():
        unexpected = _unexpected_nodeids()
        if unexpected:
            session.testsfailed += len(unexpected)
    return result


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if not _ci_enabled():
        return

    unexpected = _unexpected_nodeids()
    if not unexpected:
        return

    reporter = cast(
        _TerminalReporter | None,
        session.config.pluginmanager.get_plugin("terminalreporter"),
    )
    if reporter is not None:
        reporter.write_sep(
            "=",
            f"{len(unexpected)} unexpected skipped or xfail/xpass test(s) in CI; "
            "failing run: " + ", ".join(unexpected),
            red=True,
        )
    if session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.fixture
def clock() -> Clock:
    return Clock()
