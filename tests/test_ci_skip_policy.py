from types import SimpleNamespace
from typing import cast

import conftest as tests_conftest
import pytest


class _Reporter:
    def __init__(self, skipped: list[str]) -> None:
        self.stats: dict[str, list[SimpleNamespace]] = {
            "skipped": [SimpleNamespace(nodeid=nodeid) for nodeid in skipped]
        }
        self.messages: list[str] = []

    def write_sep(self, sep: str, title: str) -> None:
        self.messages.append(title)


def _session(
    skipped: list[str], exitstatus: pytest.ExitCode = pytest.ExitCode.OK
) -> tuple[pytest.Session, _Reporter]:
    reporter = _Reporter(skipped)

    def get_plugin(name: str) -> _Reporter | None:
        return reporter if name == "terminalreporter" else None

    config = SimpleNamespace(pluginmanager=SimpleNamespace(get_plugin=get_plugin))
    session = SimpleNamespace(config=config, exitstatus=exitstatus)
    return cast(pytest.Session, session), reporter


@pytest.mark.parametrize("value", ["true", "1", "TRUE"])
def test_ci_fails_on_unexpected_skip(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("CI", value)
    session, reporter = _session(["tests/test_example.py::test_skipped"])

    tests_conftest.pytest_sessionfinish(session, pytest.ExitCode.OK)

    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    assert reporter.messages == [
        "1 unexpected skipped test(s) in CI; failing run: "
        "tests/test_example.py::test_skipped"
    ]


def test_ci_allows_allowlisted_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    monkeypatch.setitem(
        tests_conftest.SKIP_ALLOWLIST,
        "tests/test_example.py::test_docker",
        "Requires a local Docker daemon",
    )
    session, reporter = _session(["tests/test_example.py::test_docker[case]"])

    tests_conftest.pytest_sessionfinish(session, pytest.ExitCode.OK)

    assert session.exitstatus == pytest.ExitCode.OK
    assert reporter.messages == []


def test_allowlist_requires_a_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    monkeypatch.setitem(
        tests_conftest.SKIP_ALLOWLIST, "tests/test_example.py::test_x", " "
    )
    session, _ = _session(["tests/test_example.py::test_x"])

    tests_conftest.pytest_sessionfinish(session, pytest.ExitCode.OK)

    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED


@pytest.mark.parametrize("value", [None, "", "false", "0"])
def test_non_ci_permits_skips(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv("CI", raising=False)
    else:
        monkeypatch.setenv("CI", value)
    session, reporter = _session(["tests/test_example.py::test_skipped"])

    tests_conftest.pytest_sessionfinish(session, pytest.ExitCode.OK)

    assert session.exitstatus == pytest.ExitCode.OK
    assert reporter.messages == []


def test_ci_zero_skips_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    session, reporter = _session([])

    tests_conftest.pytest_sessionfinish(session, pytest.ExitCode.OK)

    assert session.exitstatus == pytest.ExitCode.OK
    assert reporter.messages == []
