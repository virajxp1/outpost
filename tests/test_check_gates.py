import json
import subprocess
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any
from unittest.mock import patch

import pytest
from support_live import BASE, script
from test_repositories import OWNER, REPO

GATES = script("check_gates")
ROOT = f"repos/{REPO}"


def settings() -> dict[str, Any]:
    empty = {"total_count": 0}
    return {
        ROOT: {
            "full_name": REPO,
            "private": False,
            "fork": False,
            "owner": {"type": "User"},
            "default_branch": "main",
        },
        f"{ROOT}/branches": [{"name": "main", "commit": {"sha": BASE}}],
        f"{ROOT}/tags": [],
        f"{ROOT}/git/trees/{BASE}": {"truncated": False, "tree": [{"path": "a.sh"}]},
        f"{ROOT}/commits": [{"sha": BASE, "commit": {"message": "one\x1b[2J\n\ntwo"}}],
        f"{ROOT}/collaborators": [{"login": OWNER}],
        f"{ROOT}/invitations": [],
        f"{ROOT}/keys": [],
        f"{ROOT}/branches/main/protection": {
            "enforce_admins": {"enabled": True},
            "required_pull_request_reviews": {
                "required_approving_review_count": 1,
                "dismiss_stale_reviews": True,
            },
            "allow_force_pushes": {"enabled": False},
            "allow_deletions": {"enabled": False},
        },
        f"{ROOT}/actions/permissions/workflow": {
            "default_workflow_permissions": "read",
            "can_approve_pull_request_reviews": False,
        },
        f"{ROOT}/environments": dict(empty),
        f"{ROOT}/actions/secrets": dict(empty),
        f"{ROOT}/dependabot/secrets": dict(empty),
        f"{ROOT}/codespaces/secrets": dict(empty),
    }


def run(remote: dict[str, Any], out: Path, *extra: str) -> None:
    real: Any = subprocess.run

    def gh(command: list[str], **options: Any) -> CompletedProcess[Any]:
        if command[0] == "git":  # The policy checks ref names with Git.
            return real(command, **options)
        assert command[:4] == ["gh", "api", "--method", "GET"]
        assert command[4:6] == ["--hostname", "github.com"]
        path = command[-1].split("?")[0]
        if path not in remote:
            error = "gh: secret detail (HTTP 404)\n"
            return CompletedProcess(command, 1, "", error)
        return CompletedProcess(command, 0, json.dumps(remote[path]), "")

    with patch.object(GATES.subprocess, "run", gh):
        GATES.main([REPO, "--disposable", "--synthetic", "--out", str(out), *extra])


# REPO-6
def test_records_evidence(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    first, second = tmp_path / "recorded.json", tmp_path / "handoff.json"
    run(settings(), first)
    run(settings(), second, "--same-as", str(first))
    assert first.read_bytes() == second.read_bytes()
    printed = capsys.readouterr().out
    assert "PASS" in printed and "one\\x1b[2J" in printed and "\x1b" not in printed
    moved = settings()
    moved[f"{ROOT}/branches"][0]["commit"]["sha"] = "b" * 40
    moved[f"{ROOT}/git/trees/{'b' * 40}"] = moved[f"{ROOT}/git/trees/{BASE}"]
    third = tmp_path / "third.json"
    with pytest.raises(SystemExit, match="differ"):
        run(moved, third, "--same-as", str(first))
    assert not third.exists()


PROTECTION = f"{ROOT}/branches/main/protection"
REVIEWS = "required_pull_request_reviews"

CASES: list[tuple[str, Any, str]] = [
    (ROOT, {"private": True}, "GATE-1"),
    (ROOT, {"fork": True}, "GATE-1"),
    (ROOT, {"owner": {"type": "Organization"}}, "GATE-1"),
    (f"{ROOT}/collaborators", [{"login": OWNER}, {"login": "x"}], "GATE-1"),
    (f"{ROOT}/invitations", [{}], "GATE-1"),
    (f"{ROOT}/keys", [{}], "GATE-1"),
    (PROTECTION, None, "HTTP 404"),
    (
        PROTECTION,
        {REVIEWS: None},
        "GATE-3: in the branch protection rule, require a pull",
    ),
    (PROTECTION, {REVIEWS: {"required_approving_review_count": 0}}, "1 approval"),
    (PROTECTION, {REVIEWS: {"required_approving_review_count": 1}}, "stale"),
    (PROTECTION, {"enforce_admins": {"enabled": False}}, "bypassing"),
    (PROTECTION, {"allow_force_pushes": {"enabled": True}}, "GATE-3"),
    (PROTECTION, {"allow_deletions": {"enabled": True}}, "GATE-3"),
    (PROTECTION, {"allow_deletions": None}, "GATE-3"),
    (
        PROTECTION,
        {
            REVIEWS: {
                "required_approving_review_count": 1,
                "dismiss_stale_reviews": True,
                "bypass_pull_request_allowances": {"apps": [{"slug": "outpost"}]},
            }
        },
        "GATE-3",
    ),
    (f"{ROOT}/tags", [{}], "GATE-4"),
    (f"{ROOT}/branches", [{"name": "main"}, {"name": "x"}], "GATE-4"),
    (f"{ROOT}/git/trees/{BASE}", {"tree": [{"path": ".github/a.yml"}]}, "GATE-4"),
    (f"{ROOT}/git/trees/{BASE}", {"tree": [{"path": ".GitHub/a.yml"}]}, "GATE-4"),
    (
        f"{ROOT}/git/trees/{BASE}",
        {"tree": [{"path": "vendor/.gitmodules"}]},
        "GATE-4",
    ),
    (f"{ROOT}/git/trees/{BASE}", {"truncated": True}, "GATE-4"),
    (PROTECTION, [], "GATE-3"),
    (f"{ROOT}/commits", [], "GATE-1"),
    (f"{ROOT}/commits", [{"sha": BASE, "commit": {"message": 5}}], "GATE-1"),
    (
        f"{ROOT}/actions/permissions/workflow",
        {"default_workflow_permissions": "write"},
        "GATE-1 through GATE-6",
    ),
    (
        f"{ROOT}/actions/permissions/workflow",
        {"can_approve_pull_request_reviews": True},
        "GATE-4",
    ),
    (f"{ROOT}/environments", {"total_count": 1}, "GATE-5"),
    (f"{ROOT}/actions/secrets", {"total_count": 1}, "GATE-5"),
    (f"{ROOT}/dependabot/secrets", {"total_count": 1}, "GATE-5"),
    (f"{ROOT}/codespaces/secrets", {"total_count": 1}, "GATE-5"),
]


# REPO-6
@pytest.mark.parametrize(
    ("path", "change", "gate"),
    CASES,
)
def test_unsafe_setting(tmp_path: Path, path: str, change: Any, gate: str) -> None:
    remote = settings()
    if change is None:
        del remote[path]
    elif isinstance(change, dict):
        remote[path].update(change)
    else:
        remote[path] = change
    out = tmp_path / "evidence.json"
    with pytest.raises(SystemExit) as stopped:
        run(remote, out)
    message = str(stopped.value)
    assert message.startswith("STOP") and gate in message and "secret d" not in message
    assert not out.exists()


# REPO-6
def test_needs_confirmation(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        GATES.main([REPO, "--out", "x"])
    assert stopped.value.code == 2 and "--disposable" in capsys.readouterr().err


def test_needs_synthetic_confirmation(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        GATES.main([REPO, "--disposable", "--out", "x"])
    assert stopped.value.code == 2 and "--synthetic" in capsys.readouterr().err


def test_preflight_stop_advice() -> None:
    policy = GATES.RepositoryPolicy("o", "o/r")
    with pytest.raises(GATES.RepositoryDenied) as stopped:
        policy.preflight({}, {})
    assert "suspend or uninstall" in str(stopped.value)


def test_malformed_stderr_is_not_quoted(tmp_path: Path) -> None:
    failed = CompletedProcess(["gh"], 1, "", "gh: token abc123 failed\n")
    with (
        patch.object(GATES.subprocess, "run", return_value=failed),
        pytest.raises(SystemExit) as stopped,
    ):
        GATES.main([REPO, "--disposable", "--synthetic", "--out", str(tmp_path / "x")])
    message = str(stopped.value)
    assert "no status" in message and "abc123" not in message


@pytest.mark.parametrize(("page2", "error"), [([], None), ([{"x": 1}], "Too many")])
def test_rows_paginates_exactly_full_page(
    page2: list[dict[str, int]], error: str | None
) -> None:
    full = [{"x": index} for index in range(100)]
    with patch.object(GATES, "read", side_effect=[full, page2]):
        if error:
            with pytest.raises(GATES.RepositoryDenied, match=error):
                GATES.rows("repos/o/r/commits")
        else:
            assert GATES.rows("repos/o/r/commits") == full


def test_failed_output_write_leaves_no_file(tmp_path: Path) -> None:
    out = tmp_path / "evidence.json"
    with (
        patch.object(GATES.os, "fsync", side_effect=OSError("disk full")),
        pytest.raises(SystemExit, match="disk full"),
    ):
        run(settings(), out)
    assert not out.exists() and not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("path", "text"),
    [
        (f"{ROOT}/invitations", "invitations"),
        (f"{ROOT}/keys", "deploy keys"),
    ],
)
def test_access_problems_named(tmp_path: Path, path: str, text: str) -> None:
    remote = settings()
    remote[path] = [{}]
    with pytest.raises(SystemExit, match=text):
        run(remote, tmp_path / "x")


# REPO-6
def test_slow_answer(tmp_path: Path) -> None:
    slow = subprocess.TimeoutExpired("gh", 30)
    with (
        patch.object(GATES.subprocess, "run", side_effect=slow),
        pytest.raises(SystemExit, match="STOP.*no answer"),
    ):
        GATES.main([REPO, "--disposable", "--synthetic", "--out", str(tmp_path / "x")])
