"""The live transport behind the real policy and publisher. No sockets."""

import subprocess
from collections.abc import Generator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import SecretStr
from support import proposal
from support_live import GitHub, evidence, offline
from test_repositories import OWNER, POLICY, REPO

from outpost.adapters import github_live
from outpost.adapters.git import git
from outpost.adapters.github import (
    GitHubApp,
    InstallationStop,
    RepositoryDenied,
    Target,
    TransportFault,
)

REF = "refs/heads/outpost/1"


@pytest.fixture
def remote(tmp_path: Path) -> tuple[GitHub, str, bytes]:
    remote = GitHub()
    remote.source = tmp_path / "source"
    remote.source.mkdir()
    base, tip, data = proposal(remote.source)
    git(remote.source, "branch", remote.default, base)
    remote.refs = {remote.default: base}
    return remote, tip, data.replace(b"refs/heads/result", REF.encode(), 1)


@pytest.fixture
def app(remote: tuple[GitHub, str, bytes], tmp_path: Path) -> Generator[GitHubApp]:
    github = remote[0]
    with (
        offline(github),
        github_live.installation(17, 3, tmp_path, evidence(github)) as app,
    ):
        yield app
    assert github.calls[-1] == "DELETE /installation/token"


def target(github: GitHub, tip: str, head: str | None) -> Target:
    return Target(REPO, github.default, github.refs[github.default], REF, head, tip)


# REPO-7, PUB-7
def test_publish(
    remote: tuple[GitHub, str, bytes], app: GitHubApp, tmp_path: Path
) -> None:
    github, tip, bundle = remote
    base = POLICY.prepare(app, OWNER, REPO, tmp_path).base
    assert (base.branch, base.sha) == (github.default, github.refs[github.default])
    app.snapshot(REPO, REF)
    app.apply(target(github, tip, None), bundle)
    assert git(github.source, "rev-parse", REF).decode().strip() == tip
    head = POLICY.publication_head(app, REPO, REF, final=True, published={})[1]
    assert head == tip
    app.apply(target(github, tip, tip), None)
    (pull,) = app.snapshot(REPO, REF).pulls
    assert (pull.number, pull.tip, pull.draft, pull.open) == (1, tip, True, True)
    with pytest.raises(OSError):  # A second draft for the same branch.
        app.apply(target(github, tip, tip), None)
    assert len(github.pulls) == 1


# PUB-7
@pytest.mark.parametrize("change", ["protection", "head", "unseen", "base", "ref"])
def test_no_write_after_change(
    remote: tuple[GitHub, str, bytes], app: GitHubApp, change: str
) -> None:
    github, tip, bundle = remote
    goal = target(github, tip, None)
    if change != "unseen":
        app.snapshot(REPO, REF)
    if change == "protection":
        github.protected = False
    elif change == "head":
        github.refs["outpost/1"] = "c" * 40
    elif change == "base":
        goal = Target(REPO, github.default, "c" * 40, REF, None, tip)
    elif change == "ref":
        goal = Target(REPO, github.default, goal.base, "refs/heads/main", None, tip)
    with pytest.raises((OSError, InstallationStop)):
        app.apply(goal, bundle)
    assert git(github.source, "for-each-ref", REF) == b"" and not github.pulls


# PUB-7
def test_refuse_unrelated_history(
    remote: tuple[GitHub, str, bytes], app: GitHubApp, tmp_path: Path
) -> None:
    github = remote[0]
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "--template=", "--object-format=sha1", "-b", "outpost/1")
    author = ("-c", "user.name=x", "-c", "user.email=x@example.org")
    git(other, *author, "commit", "--allow-empty", "-m", "unrelated")
    tip = git(other, "rev-parse", "HEAD").decode().strip()
    bundle = git(other, "bundle", "create", "--version=2", "-", REF)
    app.snapshot(REPO, REF)
    with pytest.raises(TransportFault):
        app.apply(target(github, tip, None), bundle)
    assert git(github.source, "for-each-ref", REF) == b""


# REPO-7
@pytest.mark.parametrize("change", ["grant", "repository", "default", "protection"])
def test_drift(
    remote: tuple[GitHub, str, bytes], app: GitHubApp, change: str, tmp_path: Path
) -> None:
    github = remote[0]
    if change == "grant":
        github.permissions["actions"] = "write"
    elif change == "repository":
        github.repositories.append("tester/other")
    elif change == "default":
        github.default = "other"
    else:
        github.protected = False
    with pytest.raises(InstallationStop):
        POLICY.prepare(app, OWNER, REPO, tmp_path)


# REPO-7
def test_stop_survives_publication(
    remote: tuple[GitHub, str, bytes], app: GitHubApp
) -> None:
    """A failed safeguard must stop the installation, not just this task."""
    remote[0].protected = False
    with pytest.raises(InstallationStop):
        app.snapshot(REPO, REF)


# REPO-7
@pytest.mark.parametrize("change", ["handoff", "refs", "grants"])
def test_live_limits(remote: tuple[GitHub, str, bytes], change: str) -> None:
    github = remote[0]
    review: dict[str, Any] = evidence(github)
    if change == "handoff":
        review["handoff"] = review["handoff"] | {"access": []}
    elif change == "refs":
        review["handoff"]["refs"]["refs/heads/x"] = {"sha": "c" * 40, "workflows": []}
    else:
        review["handoff"]["requested"]["permissions"]["contents"] = "read"
    with (
        offline(github),
        pytest.raises(RepositoryDenied),
        github_live.installation(17, 3, Path(), review),
    ):
        pytest.fail("connected")
    assert not github.calls


# REPO-4
def test_git_keeps_token_private(tmp_path: Path) -> None:
    failed = subprocess.CalledProcessError(1, "git", stderr=b"secret-token")
    with (
        patch.object(github_live.subprocess, "run", side_effect=failed) as run,
        pytest.raises(OSError) as caught,
    ):
        github_live._network(tmp_path, SecretStr("secret-token"), "fetch")  # pyright: ignore[reportPrivateUsage]
    assert "secret-token" not in str(caught.value) and caught.value.__cause__ is None
    assert "secret-token" not in str(run.call_args.args)
    environment = run.call_args.kwargs["env"]
    assert environment["GIT_CONFIG_NOSYSTEM"] == "1" and "SSH_AUTH_SOCK" not in str(
        environment
    )
