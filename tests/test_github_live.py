"""The live transport behind the real policy and publisher. No sockets."""

import os
import subprocess
from collections.abc import Generator
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import SecretStr
from support import proposal
from support_live import GitHub, Reply, Socket, installed, offline
from test_repositories import NUMBER, OWNER, POLICY, REPO

from outpost.adapters import github_live
from outpost.adapters.git import GitUnavailable, git
from outpost.adapters.github import (
    Base,
    GitHubApp,
    HistoryTooLarge,
    InspectionUnavailable,
    InstallationStop,
    RepositoryPaused,
    Target,
    TaskDenied,
    TransportFault,
)
from outpost.features.installation import Installation, stop_marker
from outpost.kernel.draft_text import section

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
    with installed(remote[0], tmp_path) as app:
        yield app
    assert not remote[0].tokens


def start_of(github: GitHub) -> Base:
    commit = github.refs[github.default]
    return Base(f"refs/heads/{github.default}", commit, commit)


def target(github: GitHub, tip: str, head: str | None) -> Target:
    return Target(REPO, github.default, github.refs[github.default], REF, head, tip)


# REPO-7, PUB-7
def test_publish(
    remote: tuple[GitHub, str, bytes], app: GitHubApp, tmp_path: Path
) -> None:
    github, tip, bundle = remote
    start = github.refs[github.default]
    base = POLICY.prepare(app, OWNER, REPO, tmp_path, start).base
    assert base == Base(f"refs/heads/{github.default}", start, start)
    app.snapshot(REPO, REF)
    app.apply(target(github, tip, None), bundle)
    assert git(github.source, "rev-parse", REF).decode().strip() == tip
    assert POLICY.publication_head(app, REPO, REF)[0].head == tip
    app.apply(target(github, tip, tip), None)
    (pull,) = app.snapshot(REPO, REF).pulls
    assert (pull.number, pull.tip, pull.draft, pull.open) == (1, tip, True, True)
    with pytest.raises(OSError):  # A second draft for the same branch.
        app.apply(target(github, tip, tip), None)
    assert len(github.pulls) == 1


# PUB-7
@pytest.mark.parametrize("change", ["ruleset", "head", "unseen", "base", "ref"])
def test_no_write_after_change(
    remote: tuple[GitHub, str, bytes], app: GitHubApp, change: str
) -> None:
    github, tip, bundle = remote
    goal = target(github, tip, None)
    if change != "unseen":
        app.snapshot(REPO, REF)
    if change == "ruleset":
        del github.rulesets[1]
    elif change == "head":
        github.refs["outpost/1"] = "c" * 40
    elif change == "base":
        goal = Target(REPO, github.default, "c" * 40, REF, None, tip)
    elif change == "ref":
        goal = Target(REPO, github.default, goal.base, "refs/heads/main", None, tip)
    with pytest.raises((OSError, TaskDenied, RepositoryPaused, TransportFault)):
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
    base = github.refs[github.default]
    git(other, "fetch", str(github.source), github.default)
    git(other, "update-ref", "refs/heads/base", base)
    author = ("-c", "user.name=x", "-c", "user.email=x@example.org")
    git(other, *author, "commit", "--allow-empty", "-m", "unrelated")
    tip = git(other, "rev-parse", "HEAD").decode().strip()
    full = git(other, "bundle", "create", "--version=2", "-", REF, "refs/heads/base")
    # Keep the base object in the pack while declaring only the unrelated tip.
    bundle = f"# v2 git bundle\n{tip} {REF}\n\n".encode() + full[full.index(b"PACK") :]
    app.snapshot(REPO, REF)
    with pytest.raises(TransportFault):
        app.apply(target(github, tip, None), bundle)
    assert git(github.source, "for-each-ref", REF) == b""


def connect(reply: Reply) -> Socket:
    server = Socket([reply])
    with patch.object(github_live, "HTTPSConnection", server):
        assert github_live.request(SecretStr("private"), "/x") == {"a": 1}
    return server


# REPO-7
def test_request() -> None:
    server = connect(Reply(b'{"a": 1}'))
    ((method, path, body, headers),) = server.requests
    assert (method, path, body) == ("GET", "/x", None)
    assert headers["Authorization"] == "Bearer private"
    assert server.hosts == ["api.github.com"] and server.closed == 1


# REPO-7
@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (Reply(b"", 502), OSError),
        (Reply(b"", 429), OSError),
        (Reply(b"", 403, Retry_After="60"), OSError),
        (Reply(b"", 403, X_RateLimit_Remaining="0"), OSError),
        (Reply(b'{"message":"secondary rate limit"}', 403), OSError),
        (
            Reply(
                b'{"message":"You have triggered an abuse detection mechanism."}',
                403,
            ),
            OSError,
        ),
        (Reply(b'{"message":"Forbidden"}', 403), InstallationStop),
        (Reply(b'{"a": '), OSError),
        (Reply(b"", 403, X_RateLimit_Remaining="9"), InstallationStop),
        (Reply(b"", 401), InstallationStop),
        (Reply(b"", 302), InstallationStop),
        (Reply(b"[]", Link='<x>; rel="next"'), InstallationStop),
        (Reply(b" " * (2 << 20) + b"{}"), InstallationStop),
    ],
)
def test_bad_reply(reply: Reply, error: type[Exception]) -> None:
    """Only a temporary fault may be retried. Anything else stops the App."""
    with pytest.raises(error) as caught:
        connect(reply)
    assert "private" not in str(caught.value)


# PUB-7
@pytest.mark.parametrize("head", [False, True])
def test_push_keeps_other_commits(
    remote: tuple[GitHub, str, bytes], app: GitHubApp, head: bool
) -> None:
    """Someone moves the branch after the last check and before the push."""
    github, tip, bundle = remote
    base = github.refs[github.default]
    if head:
        git(github.source, "branch", "outpost/1", base)
        github.refs["outpost/1"] = base
    author = ("-c", "user.name=x", "-c", "user.email=x@example.org")
    tree = f"{base}^{{tree}}"
    other = git(github.source, *author, "commit-tree", tree, "-p", base, "-m", "x")
    moved = other.decode().strip()
    github.on_push = lambda: void(git(github.source, "update-ref", REF, moved))
    app.snapshot(REPO, REF)
    with pytest.raises((OSError, TransportFault)):
        app.apply(target(github, tip, base if head else None), bundle)
    assert git(github.source, "rev-parse", REF).decode().strip() == moved


def void(_: bytes) -> None: ...


# PUB-7
def test_inconsistent_reads(remote: tuple[GitHub, str, bytes], app: GitHubApp) -> None:
    """Someone pushes to the task branch while the pulls are read."""
    github = remote[0]
    read = github.read

    def racing(route: str, query: dict[str, list[str]]) -> Any:
        if route == "/pulls":
            github.refs["outpost/1"] = "c" * 40
        return read(route, query)

    with patch.object(github, "read", racing), pytest.raises(OSError):
        app.snapshot(REPO, REF)


# PUB-7
def test_closed_pull_is_seen(remote: tuple[GitHub, str, bytes], app: GitHubApp) -> None:
    github, tip, _ = remote
    github.refs["outpost/1"] = tip
    app.snapshot(REPO, REF)
    app.apply(target(github, tip, tip), None)
    github.pulls[0]["state"] = "closed"
    (pull,) = app.snapshot(REPO, REF).pulls
    assert not pull.open


# PUB-7
@pytest.mark.parametrize("change", ["draft", "bundle"])
def test_only_the_confirmed_tip(
    remote: tuple[GitHub, str, bytes], app: GitHubApp, change: str
) -> None:
    github, tip, bundle = remote
    base = github.refs[github.default]
    if change == "draft":  # The branch still holds an older commit.
        github.refs["outpost/1"] = base
        goal, data = target(github, tip, base), None
    else:
        goal, data = target(github, tip, None), bundle.replace(b"outpost/1", b"other/1")
    app.snapshot(REPO, REF)
    with pytest.raises(TaskDenied):
        app.apply(goal, data)
    assert not github.pulls and not git(github.source, "for-each-ref", REF)


# PUB-7
@pytest.mark.parametrize("change", ["sha", "ref"])
def test_draft_reply_must_match_head(
    remote: tuple[GitHub, str, bytes], app: GitHubApp, change: str
) -> None:
    github, tip, _ = remote
    original = github.draft

    def draft(body: Any) -> dict[str, Any]:
        pull = original(body)
        if change == "sha":
            pull["head"]["sha"] = "c" * 40
        else:
            pull["head"]["ref"] = "other"
        return pull

    github.refs["outpost/1"] = tip
    app.snapshot(REPO, REF)
    with patch.object(github, "draft", draft), pytest.raises(OSError):
        app.apply(target(github, tip, tip), None)
    assert github.pulls[0]["state"] == "closed"


# PUB-7
def test_snapshot_must_match_apply_ref(
    remote: tuple[GitHub, str, bytes], app: GitHubApp
) -> None:
    github, tip, bundle = remote
    app.snapshot(REPO, REF)
    other = Target(
        REPO,
        github.default,
        github.refs[github.default],
        "refs/heads/outpost/2",
        None,
        tip,
    )
    data = bundle.replace(b"outpost/1", b"outpost/2")
    with pytest.raises(OSError):
        app.apply(other, data)
    assert "outpost/2" not in github.refs and not github.pulls


# REPO-7
@pytest.mark.parametrize(
    "route", ["/app/installations/17", "/installation/repositories"]
)
def test_malformed_installation_reply(
    remote: tuple[GitHub, str, bytes], app: GitHubApp, route: str
) -> None:
    github = remote[0]
    read = github.read

    def broken(path: str, query: dict[str, list[str]]) -> Any:
        if path == route:
            return None
        return read(path, query)

    with (
        patch.object(github, "read", broken),
        pytest.raises(InstallationStop, match="GATE-2"),
    ):
        app.inspect(REPO)


def _listed(github: GitHub, reply: Any) -> Any:
    read = github.read

    def listed(path: str, query: dict[str, list[str]]) -> Any:
        if path != "/installation/repositories":
            return read(path, query)
        if isinstance(reply, Exception):
            raise reply
        return {"total_count": len(reply), "repositories": reply}

    return patch.object(github, "read", listed)


# REPO-7
@pytest.mark.parametrize(
    "reply",
    [
        InstallationStop(github_live.MANY_PAGES),
        InstallationStop(github_live.OVERSIZED),
        [{"full_name": "tester/other", "id": NUMBER + 1}],
        [{"full_name": REPO, "id": NUMBER}, {"full_name": "tester/other", "id": 9}],
    ],
)
def test_access_to_other_repositories_stops(
    remote: tuple[GitHub, str, bytes], app: GitHubApp, tmp_path: Path, reply: Any
) -> None:
    """Too many repositories to list are also more than the agreed one."""
    with (
        _listed(remote[0], reply),
        pytest.raises(InstallationStop, match="GATE-2"),
        Installation(tmp_path / "db", app).access() as guarded,
    ):
        guarded.inspect(REPO)
    assert stop_marker(tmp_path / "db").exists()


# REPO-7
@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (list[Any](), "not installed on this repository"),
        ([{"full_name": "tester/renamed", "id": NUMBER}], "renamed"),
    ],
)
def test_a_lost_or_renamed_repository_only_pauses(
    remote: tuple[GitHub, str, bytes],
    app: GitHubApp,
    tmp_path: Path,
    reply: Any,
    reason: str,
) -> None:
    """The App reaches nothing beyond the agreed repository, so nothing is at risk."""
    installation = Installation(tmp_path / "db", app)
    with (
        _listed(remote[0], reply),
        pytest.raises(RepositoryPaused, match=reason),
        installation.access() as guarded,
    ):
        guarded.inspect(REPO)
    with installation.access() as guarded:  # A fresh check passes.
        assert guarded.inspect(REPO).repository == REPO


# REPO-7
def test_malformed_token_reply(remote: tuple[GitHub, str, bytes]) -> None:
    github = remote[0]
    write = github.write

    def broken(method: str, route: str, body: Any) -> Any:
        if method == "POST" and route.endswith("access_tokens"):
            return {"token": 5}
        return write(method, route, body)

    with (
        patch.object(github, "write", broken),
        offline(github),
        pytest.raises(InstallationStop, match="GATE-2"),
        github_live.installation_token(17, 3, Path(), REPO),
    ):
        pytest.fail("connected")


# REPO-7
def test_network_missing_git(tmp_path: Path) -> None:
    with (
        patch.object(github_live.subprocess, "run", side_effect=FileNotFoundError),
        pytest.raises(OSError, match="Git transfer unavailable"),
    ):
        github_live._network(tmp_path, SecretStr("t"), "fetch")  # pyright: ignore[reportPrivateUsage]


# REPO-7
@pytest.mark.parametrize("route", ["", "/rulesets", "/branches/main", "/rulesets/1"])
def test_malformed_inventory(
    remote: tuple[GitHub, str, bytes], app: GitHubApp, route: str
) -> None:
    github = remote[0]
    read = github.read

    def broken(path: str, query: dict[str, list[str]]) -> Any:
        if path == route:
            return None
        return read(path, query)

    with patch.object(github, "read", broken), pytest.raises(RepositoryPaused):
        app.inspect(REPO)


# REPO-7
def test_malformed_pull_reply(
    remote: tuple[GitHub, str, bytes], app: GitHubApp
) -> None:
    github = remote[0]
    read = github.read

    def broken(path: str, query: dict[str, list[str]]) -> Any:
        if path == "/pulls":
            return [{"number": 1}]
        return read(path, query)

    with patch.object(github, "read", broken), pytest.raises(RepositoryPaused):
        app.snapshot(REPO, REF)


# REPO-7
def test_git_unavailable_is_retryable(
    remote: tuple[GitHub, str, bytes], app: GitHubApp
) -> None:
    github, tip, bundle = remote
    with (
        patch.object(github_live, "git", side_effect=GitUnavailable("down")),
        pytest.raises(InspectionUnavailable),
    ):
        app.fetch(REPO, start_of(github))
    app.snapshot(REPO, REF)
    with (
        patch.object(github_live, "git", side_effect=GitUnavailable("down")),
        pytest.raises(OSError) as failed,
    ):
        app.apply(target(github, tip, None), bundle)
    assert not isinstance(failed.value, TransportFault)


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


# PUB-8
def test_advance_draft(remote: tuple[GitHub, str, bytes], app: GitHubApp) -> None:
    github, tip, data = remote
    app.snapshot(REPO, REF)
    app.apply(target(github, tip, None), data)
    app.snapshot(REPO, REF)
    app.apply(target(github, tip, tip), None)
    (draft,) = app.snapshot(REPO, REF).pulls
    git(
        github.source,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.org",
        "commit",
        "--allow-empty",
        "-m",
        "followup",
    )
    new = git(github.source, "rev-parse", "HEAD").decode().strip()
    data = git(
        github.source, "bundle", "create", "--version=2", "-", "refs/heads/result"
    ).replace(b"refs/heads/result", REF.encode(), 1)
    app.apply(replace(target(github, new, tip), draft=draft), data)
    assert git(github.source, "rev-parse", REF).decode().strip() == new
    assert len(github.pulls) == 1


def drafted(
    remote: tuple[GitHub, str, bytes], app: GitHubApp, text: str | None
) -> Target:
    """Open a draft, and return the target of a later update to its text."""
    github, tip, data = remote
    app.snapshot(REPO, REF)
    app.apply(target(github, tip, None), data)
    app.snapshot(REPO, REF)
    app.apply(replace(target(github, tip, tip), text=text), None)
    (draft,) = app.snapshot(REPO, REF).pulls
    text = section(("new",), tip, {"package.json": 1})
    return replace(target(github, tip, tip), draft=draft, text=text)


# CHECK-6
def test_draft_text_is_sent_only_with_checks(
    remote: tuple[GitHub, str, bytes], app: GitHubApp
) -> None:
    with patch.object(remote[0], "draft", wraps=remote[0].draft) as sent:
        drafted(remote, app, None)
    assert sent.call_args.args[0].keys() == {"draft", "title", "head", "base"}


# CHECK-8
def test_update_only_the_section(
    remote: tuple[GitHub, str, bytes], app: GitHubApp
) -> None:
    github = remote[0]
    goal = drafted(remote, app, section(("old",), "a" * 40, {}))
    pull = github.pulls[0]
    pull["body"] = "Mine.\n" + pull["body"] + "\nAlso mine."
    before = {key: value for key, value in pull.items() if key != "body"}
    assert app.describe(goal)
    assert pull["body"] == f"Mine.\n{goal.text}\nAlso mine."
    assert {key: value for key, value in pull.items() if key != "body"} == before
    # The write token could change nothing but pull requests.
    writes = [i.permissions for _, i in github.minted if "write" in str(i.permissions)]
    assert writes[-1] == {
        "pull_requests": "write",
        "contents": "read",
        "metadata": "read",
    }
    app.snapshot(REPO, REF)
    github.calls.clear()
    assert app.describe(goal)
    assert not any(call.startswith("PATCH") for call in github.calls)


# CHECK-8
def test_damaged_section_is_never_written(
    remote: tuple[GitHub, str, bytes], app: GitHubApp
) -> None:
    github = remote[0]
    goal = drafted(remote, app, section(("old",), "a" * 40, {}))
    for body in ("Only mine.", None):
        github.pulls[0]["body"] = body
        app.snapshot(REPO, REF)
        assert not app.describe(goal)
        assert github.pulls[0]["body"] == body


# CHECK-8
def test_text_over_the_limit_of_github_is_left_alone(
    remote: tuple[GitHub, str, bytes], app: GitHubApp
) -> None:
    """GitHub would refuse it, and finished work must not wait for that."""
    github = remote[0]
    old = section(("old",), "a" * 40, {})
    goal = drafted(remote, app, old)
    assert goal.text and len(goal.text) > len(old)
    for spare, sent in ((0, False), (len(goal.text) - len(old), True)):
        body = old + "x" * (65_536 - len(old) - spare)
        github.pulls[0]["body"] = body
        app.snapshot(REPO, REF)
        assert app.describe(goal) == sent
        assert (github.pulls[0]["body"] != body) == sent


# CHECK-8
@pytest.mark.parametrize(
    "change", ["ruleset", "head", "closed", "ready", "other", "text"]
)
def test_no_update_after_a_change(
    remote: tuple[GitHub, str, bytes], app: GitHubApp, change: str
) -> None:
    """The text gets the same checks as a push and a draft."""
    github = remote[0]
    goal = drafted(remote, app, section(("old",), "a" * 40, {}))
    pull = github.pulls[0]
    body = pull["body"]
    match change:
        case "ruleset":
            del github.rulesets[1]
        case "head":
            github.refs["outpost/1"] = github.refs[github.default]
        case "closed":
            pull["state"] = "closed"
        case "ready":
            pull["draft"] = False
        case "other":
            assert goal.draft
            goal = replace(goal, draft=replace(goal.draft, number=2))
        case _:
            goal = replace(goal, text=None)
    with pytest.raises((OSError, RepositoryPaused)):
        app.describe(goal)
    assert pull["body"] == body


# PUB-10
@pytest.mark.parametrize(
    ("received", "kind", "tries"),
    [
        ([17], HistoryTooLarge, 1),  # Data came all the time, so it is no outage.
        ([10, 10], OSError, 2),  # Two short downloads do not add up.
        ([0, 0], OSError, 2),
        ([3, 17], HistoryTooLarge, 2),
    ],
)
def test_download_tells_a_large_history_from_an_outage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    received: list[int],
    kind: type[Exception],
    tries: int,
) -> None:
    """A stand-in for Git stores this many MiB, then hangs until its time is up."""
    folder, tools = tmp_path / "repo", tmp_path / "bin"
    (folder / "objects/pack").mkdir(parents=True)
    tools.mkdir()
    log = tmp_path / "log"
    sizes = " ".join(map(str, received))
    (tools / "git").write_text(
        f'#!/bin/sh\necho "$@" >> {log}\nset -- {sizes}\n'
        f"shift $(($(wc -l < {log}) - 1))\n"
        "python3 -c 'import os,sys; "
        'open(f"objects/pack/tmp_pack_{os.getpid()}", "wb")'
        ".truncate(int(sys.argv[1]) << 20)' $1\n"
        "exec sleep 20\n"
    )
    (tools / "git").chmod(0o700)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setattr(github_live, "_TRANSFER_SECONDS", 4)
    download = getattr(github_live, "_download")  # noqa: B009
    with patch.object(github_live.time, "sleep"), pytest.raises(kind):
        download(folder, SecretStr("x"), REPO, "a" * 40)
    lines = log.read_text().splitlines()
    # Git otherwise unpacks a few large files in memory, where nothing shows them.
    assert len(lines) == tries and all("fetch.unpackLimit=1" in x for x in lines)


# PUB-10
def test_large_history_never_pauses_or_stops(
    app: GitHubApp, remote: tuple[GitHub, str, bytes], tmp_path: Path
) -> None:
    github, tip, data = remote
    installation = Installation(tmp_path / "db", app)
    with patch.object(github_live, "_download", side_effect=HistoryTooLarge):
        with pytest.raises(HistoryTooLarge), installation.access() as held:
            held.fetch(REPO, start_of(github))
        with pytest.raises(HistoryTooLarge), installation.access() as held:
            held.snapshot(REPO, REF)
            held.apply(target(github, tip, None), data)
    assert not installation.stopped and installation.paused is None
    assert list(github.refs) == [github.default]
