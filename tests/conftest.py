import os
from typing import Protocol, cast

import pytest
from support import Clock
from support_validation import fake_validation_cli as fake_validation_cli
from support_validation import validation_cli as validation_cli


class _SkipReport(Protocol):
    nodeid: str


class _TerminalReporter(Protocol):
    stats: dict[str, list[_SkipReport]]

    def write_sep(self, sep: str, title: str) -> None: ...


# Map a pytest node id, such as tests/test_file.py::test_name, to a one-line
# reason. Parametrized runs match their base node id. The suite has no
# intentionally skipped tests today, so keep this empty unless a skip is
# verified as legitimate for every CI environment.
SKIP_ALLOWLIST: dict[str, str] = {}


def _ci_enabled() -> bool:
    return os.getenv("CI", "").strip().lower() in {"1", "true"}


def _is_allowlisted(nodeid: str) -> bool:
    base = nodeid.split("[", 1)[0]
    return any(
        reason.strip() and key in (nodeid, base)
        for key, reason in SKIP_ALLOWLIST.items()
    )


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if not _ci_enabled():
        return

    reporter = cast(
        _TerminalReporter | None,
        session.config.pluginmanager.get_plugin("terminalreporter"),
    )
    if reporter is None:
        return

    skipped = [report.nodeid for report in reporter.stats.get("skipped", [])]
    unexpected = [nodeid for nodeid in skipped if not _is_allowlisted(nodeid)]
    if unexpected:
        reporter.write_sep(
            "=",
            f"{len(unexpected)} unexpected skipped test(s) in CI; failing run: "
            + ", ".join(unexpected),
        )
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.fixture
def clock() -> Clock:
    return Clock()
