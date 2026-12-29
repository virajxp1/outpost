"""The repository rules behind the real transport and local Git. No sockets."""

from collections.abc import Callable, Generator
from pathlib import Path
from threading import Event
from time import monotonic, time
from typing import Any
from unittest.mock import patch

import pytest
from support import proposal
from support_live import (
    GitHub,
    installed,
    owner_check,
)
from test_repositories import NUMBER, OWNER, POLICY, REPO

from outpost.adapters import github_live
from outpost.adapters.git import git
from outpost.adapters.github import (
    Base,
    CheckNeeded,
    GitHubApp,
    InspectionUnavailable,
    InstallationStop,
    NotShown,
    RepositoryPaused,
    Target,
    TaskDenied,
    TransportFault,
)
from outpost.features import live_policy
from outpost.features.installation import Installation, stop_marker
from outpost.features.owner_check import FILE, OWNER_CHECK_SECONDS
from outpost.features.repo_check import Fault

REF = "refs/heads/outpost/1"
BRANCHES, TAGS = 1, 2  # Ruleset numbers.
CI = ".github/workflows/ci.yml"
SAFE = """on: [push, pull_request]
permissions: {contents: read}
jobs:
  build:
    runs-on: ubuntu-latest
    steps: [{run: make}]
"""
UNSAFE = SAFE.replace("contents: read", "contents: write")
AUTHOR = ("-c", "user.name=x", "-c", "user.email=x@example.org")


class Site:
    """One finished task on a repository whose rules all pass."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.github = GitHub()
        self.source = self.github.source = folder / "source"
        self.source.mkdir()
        self.base, self.tip, data = proposal(self.source)
        self.bundle = data.replace(b"refs/heads/result", REF.encode(), 1)
        git(self.source, "branch", "main", self.base)
        self.github.refs = {"main": self.base}
        self.app: GitHubApp
        self.stop = Event()

    def commit(self, parent: str | None, files: dict[str, str]) -> str:
        """Create a commit that holds the parent's files and these."""
        git(self.source, "read-tree", *([parent] if parent else ["--empty"]))
        for path, text in files.items():
            blob = git(self.source, "hash-object", "-w", "--stdin", data=text.encode())
            entry = f"100644,{blob.decode().strip()},{path}"
            git(self.source, "update-index", "--add", "--cacheinfo", entry)
        tree = git(self.source, "write-tree").decode().strip()
        parents = ["-p", parent] if parent else []
        made = git(self.source, *AUTHOR, "commit-tree", tree, *parents, "-m", "x")
        return made.decode().strip()

    def move(self, sha: str, name: str = "main") -> None:
        git(self.source, "update-ref", f"refs/heads/{name}", sha)
        self.github.refs[name] = sha

    def add(self, files: dict[str, str]) -> str:
        """Someone pushes one commit to the default branch."""
        sha = self.commit(self.github.refs["main"], files)
        self.move(sha)
        return sha

    def target(self, head: str | None) -> Target:
        return Target(REPO, self.github.default, self.base, REF, head, self.tip)

    def look(self) -> object:
        return self.app.snapshot(REPO, REF)

    def push(self) -> None:
        self.app.apply(self.target(None), self.bundle)

    def draft(self) -> None:
        self.app.apply(self.target(self.tip), None)

    def ready(self, write: str) -> Callable[[], None]:
        """Bring the remote to where this write is due."""
        self.look()
        if write == "push":
            return self.push
        self.push()
        self.look()
        return self.draft

    @property
    def written(self) -> tuple[bool, int]:
        return "outpost/1" in self.github.refs, len(self.github.pulls)


@pytest.fixture
def site(tmp_path: Path) -> Generator[Site]:
    site = Site(tmp_path)
    with installed(site.github, tmp_path, site.stop) as site.app:
        yield site
    assert not site.github.tokens


type Change = Callable[[Site], None]


def fact(**fields: Any) -> Change:
    return lambda site: site.github.facts.update(fields)


def rule(number: int, **fields: Any) -> Change:
    return lambda site: site.github.rulesets[number].update(fields)


def without(number: int, kind: str) -> Change:
    def change(site: Site) -> None:
        found = site.github.rulesets[number]
        found["rules"] = [r for r in found["rules"] if r["type"] != kind]

    return change


def hidden(number: int) -> Change:
    return lambda site: void(
        site.github.rulesets[number].pop("current_user_can_bypass")
    )


def void(_: object) -> None: ...


def merging(site: Site) -> None:
    update = site.github.rulesets[BRANCHES]["rules"][-1]
    update["parameters"]["update_allows_fetch_and_merge"] = True


def twin(site: Site) -> None:
    site.github.rulesets[9] = site.github.rulesets[BRANCHES] | {"id": 9}


def switched(site: Site) -> None:
    site.move(site.base, "trunk")
    site.github.default = "trunk"


def old_check(site: Site) -> None:
    owner_check(site.github, site.folder, clock=lambda: time() - OWNER_CHECK_SECONDS)


ORGANIZATION = {"login": OWNER, "id": 7, "type": "Organization"}
STRANGER = {"login": "stranger", "id": 8, "type": "User"}
COVERS = "It covers other names"
# Each change alone must pause the repository and name its reason.
FAULTS: dict[str, tuple[Change, str]] = {
    "private": (fact(private=True, visibility="private"), "A0: It is not public"),
    "private-flag": (fact(private=True), "A0: It is not public"),
    "internal": (fact(visibility="internal"), "A0: It is not public"),
    "archived": (fact(archived=True), "A0: It is archived"),
    "disabled": (fact(disabled=True), "A0: It is archived or disabled"),
    "fork": (fact(fork=True), "A0: It is a fork"),
    "renamed": (fact(full_name="tester/new"), "A0: GitHub now shows another"),
    "replaced": (fact(id=NUMBER + 1), "A0: GitHub now shows another"),
    "organization": (fact(owner=ORGANIZATION), "A0: It does not belong"),
    "transferred": (fact(owner=STRANGER), "A0: It does not belong"),
    "hidden-visibility": (fact(visibility=None), "no valid visibility"),
    "no-branches": (lambda s: void(s.github.rulesets.pop(1)), "outpost-branches is mi"),
    "no-tags": (lambda s: void(s.github.rulesets.pop(2)), "outpost-tags is missing"),
    "twin": (twin, "Two rulesets are named outpost-branches"),
    "inactive": (rule(1, enforcement="disabled"), "It is not active"),
    "evaluate": (rule(2, enforcement="evaluate"), "It is not active"),
    "target": (rule(1, target="push"), "It does not target branch"),
    "excluded": (
        rule(1, conditions={"ref_name": {"include": ["~ALL"], "exclude": ["main"]}}),
        COVERS,
    ),
    "tags-excluded": (
        rule(2, conditions={"ref_name": {"include": ["v*"], "exclude": []}}),
        COVERS,
    ),
    "creation": (without(1, "creation"), "lacks the creation"),
    "update": (without(1, "update"), "lacks the update"),
    "deletion": (without(1, "deletion"), "lacks the deletion"),
    "force": (without(1, "non_fast_forward"), "lacks the non_fast_forward"),
    "tag-creation": (without(2, "creation"), "lacks the creation"),
    "tag-update": (without(2, "update"), "lacks the update"),
    "tag-deletion": (without(2, "deletion"), "lacks the deletion"),
    "merging": (merging, "may allow fetch and merge"),
    "bypass": (rule(1, current_user_can_bypass="exempt"), "The App can bypass"),
    "tag-bypass": (rule(2, current_user_can_bypass="always"), "The App can bypass"),
    "hidden-bypass": (hidden(1), "does not say whether the App can bypass"),
    "covering": (lambda s: s.github.covering.append(5), "Ruleset 5 also covers"),
    "edited": (
        rule(1, updated_at="2026-02-02T00:00:00Z"),
        "A ruleset changed since the owner's check",
    ),
    "workflow": (lambda s: void(s.add({CI: UNSAFE})), "A2: .github/workflows/ci.yml"),
    "switched": (switched, "default branch is not the one the owner checked"),
    "reserved-default": (
        lambda s: (
            s.move(s.base, "outpost/9"),
            setattr(s.github, "default", "outpost/9"),
        )[1],
        "default branch is not the one",
    ),
    "no-check": (lambda s: (s.folder / FILE).unlink(), "check is missing"),
    "old-check": (old_check, "check is over 24 hours old"),
}


# RULES-1 RULES-2 RULES-3
@pytest.mark.parametrize("name", FAULTS)
def test_each_rule_alone_pauses(site: Site, name: str, tmp_path: Path) -> None:
    """No task starts, nothing is written and nothing latches."""
    change, reason = FAULTS[name]
    installation = Installation(tmp_path / "db", site.app)
    base = Base("refs/heads/main", site.base, site.base)
    change(site)
    uses: list[Callable[[GitHubApp], object]] = [
        lambda app: app.inspect(REPO),
        lambda app: app.fetch(REPO, base),
        lambda app: app.snapshot(REPO, REF),
    ]
    for use in uses:
        with pytest.raises(RepositoryPaused) as caught, installation.access() as app:
            use(app)
        assert reason in str(caught.value) and ".." not in str(caught.value)
        # The status reads the owner's check itself, so no copy can go stale.
        kept = isinstance(caught.value, CheckNeeded) or installation.paused
        assert kept is True or reason in (kept or "")
    assert not stop_marker(tmp_path / "db").exists() and site.written == (False, 0)


# RULES-1 RULES-4
@pytest.mark.parametrize("write", ["push", "draft"])
@pytest.mark.parametrize("name", FAULTS)
def test_change_between_check_and_write(site: Site, name: str, write: str) -> None:
    """The checks passed and the write token exists. Only the last look sees it."""
    change, _ = FAULTS[name]
    due = site.ready(write)
    before = site.written
    mint = site.github.mint

    def then_change(body: Any) -> Any:
        reply = mint(body)
        if "write" in body["permissions"].values():
            change(site)
        return reply

    with (
        patch.object(site.github, "mint", then_change),
        pytest.raises((RepositoryPaused, OSError)),
    ):
        due()
    assert site.written == before


# RULES-1 PUB-9
@pytest.mark.parametrize("write", ["push", "draft"])
def test_released_after_a_fresh_check(site: Site, write: str) -> None:
    due = site.ready(write)
    removed = site.github.rulesets.pop(BRANCHES)
    with pytest.raises(RepositoryPaused):
        due()
    # The owner adds the ruleset again, which GitHub shows as a new one.
    site.github.rulesets[7] = removed | {"id": 7, "updated_at": "2026-03-03T00:00:00Z"}
    with pytest.raises(RepositoryPaused, match="A ruleset changed"):
        site.look()
    owner_check(site.github, site.folder)
    site.look()
    due()
    assert site.written == (True, int(write == "draft"))


# RULES-5 GATE-8
def test_public_uses_three_requests(site: Site) -> None:
    site.github.calls.clear()
    site.app.public(REPO)
    assert site.github.calls == [
        "POST /app/installations/17/access_tokens",
        f"GET /repos/{REPO}",
        "DELETE /installation/token",
    ]


# RULES-5
@pytest.mark.parametrize("name", [n for n, (_, why) in FAULTS.items() if "A0" in why])
def test_public_applies_rule_a0(site: Site, name: str) -> None:
    FAULTS[name][0](site)
    with pytest.raises(RepositoryPaused, match="A0"):
        site.app.public(REPO)


# GATE-11
@pytest.mark.parametrize("call", ["GET /repos/", "POST /app/"])
@pytest.mark.parametrize(
    ("answer", "kind"),
    [
        ("GitHub answered HTTP 403 to GET", NotShown),
        ("GitHub answered HTTP 404 to GET", NotShown),
        ("GitHub answered HTTP 301 to GET", RepositoryPaused),
        ("GitHub sent a malformed reply", RepositoryPaused),
    ],
)
def test_public_names_an_odd_refusal(
    site: Site, call: str, answer: str, kind: type[RepositoryPaused]
) -> None:
    def odd(auth: Any, path: str, method: str = "GET", body: Any = None) -> Any:
        if f"{method} {path}".startswith(call):
            raise InstallationStop(answer)
        return site.github(auth, path, method, body)

    with patch.object(github_live, "request", odd):
        with pytest.raises(RepositoryPaused) as paused:
            site.app.public(REPO)
    assert type(paused.value) is kind


# --- When the default branch moves --------------------------------------------


# MOVE-1
@pytest.mark.parametrize("write", ["push", "draft"])
@pytest.mark.parametrize(
    "files", [{"other.txt": "x"}, {CI: SAFE}, {"file.txt": "a conflict\n"}]
)
def test_new_commits_on_top(site: Site, write: str, files: dict[str, str]) -> None:
    if write == "draft":
        site.look()
        site.push()
    tip = site.add(files)
    site.look()
    (site.push if write == "push" else site.draft)()
    assert site.written == (True, int(write == "draft"))
    assert site.github.refs["main"] == tip


# MOVE-2
def test_unsafe_workflow_on_the_default_branch(site: Site) -> None:
    """Hold the work. The owner's fix releases it without a new task."""
    site.add({CI: UNSAFE})
    with pytest.raises(RepositoryPaused, match="A2"):
        site.look()
    site.add({CI: SAFE})
    site.look()
    site.push()
    assert site.written == (True, 0)


# MOVE-3
def test_moved_between_claim_and_transfer(site: Site, tmp_path: Path) -> None:
    root = tmp_path / "mirrors"
    root.mkdir()
    claimed = POLICY.check(site.app, OWNER, REPO).tip
    site.add({"later.txt": "x"})
    mirror = POLICY.prepare(site.app, OWNER, REPO, root, claimed)
    assert mirror.base.commit == claimed == site.base
    names = git(mirror.path, "ls-tree", "--name-only", "main").decode()
    assert "later.txt" not in names


# MOVE-4
def test_continue_after_the_default_moved(site: Site, tmp_path: Path) -> None:
    site.look()
    site.push()
    site.add({"later.txt": "x"})
    root = tmp_path / "mirrors"
    root.mkdir()
    mirror = POLICY.prepare(
        site.app, OWNER, REPO, root, site.tip, continuation=(REF, site.base)
    )
    assert mirror.base == Base(REF, site.tip, site.base)


def rewritten(site: Site) -> None:
    site.move(site.commit(None, {"new.txt": "x"}))


# MOVE-5
@pytest.mark.parametrize("write", ["push", "draft"])
@pytest.mark.parametrize("when", ["before", "during"])
def test_rewritten_history_refuses_the_task(site: Site, write: str, when: str) -> None:
    """Publishing could bring removed commits back. New tasks work at once."""
    due = site.ready(write)
    before = site.written
    if when == "before":
        rewritten(site)
        site.look()
        with pytest.raises(TaskDenied, match="no longer holds"):
            due()
    else:
        mint = site.github.mint

        def then_rewrite(body: Any) -> Any:
            if "write" in body["permissions"].values():
                rewritten(site)
            return mint(body)

        with (
            patch.object(site.github, "mint", then_rewrite),
            pytest.raises(OSError),
        ):
            due()
    assert site.written == before
    assert POLICY.check(site.app, OWNER, REPO).tip == site.github.refs["main"]


# MOVE-5
def test_base_that_github_no_longer_has(site: Site) -> None:
    """A deleted commit must refuse the task instead of being asked for forever."""
    gone = Base("refs/heads/main", "c" * 40, "c" * 40)
    with pytest.raises(TaskDenied, match="no longer holds"):
        site.app.fetch(REPO, gone)


# MOVE-5
def test_rewritten_history_refuses_a_continuation(site: Site, tmp_path: Path) -> None:
    site.look()
    site.push()
    rewritten(site)
    with pytest.raises(TaskDenied, match="no longer holds"):
        POLICY.prepare(
            site.app, OWNER, REPO, tmp_path, site.tip, continuation=(REF, site.base)
        )


# MOVE-6 OCHECK-2
def test_switched_default_waits_for_the_owner(site: Site) -> None:
    switched(site)
    with pytest.raises(RepositoryPaused, match="not the one the owner checked"):
        site.look()
    owner_check(site.github, site.folder)
    site.look()
    site.push()
    assert site.written == (True, 0)


# MOVE-7
def test_branch_merged_before_its_draft(site: Site) -> None:
    """GitHub refuses a draft without commits, so asking again never ends."""
    due = site.ready("draft")
    before = site.written
    site.move(site.commit(site.tip, {"new.txt": "x"}))
    site.look()
    with pytest.raises(TaskDenied, match="already holds"):
        due()
    assert site.written == before


# MOVE-7
@pytest.mark.parametrize("name", ["outpost/2", "feature", "main-copy"])
def test_other_branches_are_not_compared(site: Site, name: str) -> None:
    site.look()
    site.move(site.commit(site.base, {CI: UNSAFE}), name)
    site.push()
    assert site.written == (True, 0)


# MOVE-7
def test_auto_merge_refuses_the_draft(site: Site) -> None:
    """It could complete later, if someone loosens the rules."""
    site.ready("draft")()
    site.github.pulls[0]["auto_merge"] = {"merge_method": "squash"}
    with pytest.raises(TaskDenied, match="auto-merge"):
        site.look()
    site.github.pulls[0]["state"] = "closed"
    site.look()


# --- The change itself --------------------------------------------------------


def propose(site: Site, files: dict[str, str]) -> None:
    site.tip = site.commit(site.base, files)
    git(site.source, "update-ref", REF, site.tip)
    made = git(site.source, "bundle", "create", "--version=2", "-", REF)
    site.bundle = made
    git(site.source, "update-ref", "-d", REF)


# RULES-3
def test_unsafe_candidate(site: Site) -> None:
    propose(site, {CI: UNSAFE})
    site.look()
    with pytest.raises(RepositoryPaused, match="on candidate"):
        site.push()
    assert site.written == (False, 0)


# RULES-7
@pytest.mark.parametrize("use", ["task", "push", "draft"])
def test_stop_does_not_wait_for_a_slow_workflow_check(site: Site, use: str) -> None:
    """The unfinished check counts as no answer, so nothing is written."""
    due = site.look if use == "task" else site.ready(use)
    before, release = site.written, Event()

    def slow(**_: Any) -> tuple[Fault, ...]:
        site.stop.set()
        release.wait(20)
        return ()

    started = monotonic()
    with patch.object(live_policy, "check_change", slow):
        with pytest.raises((OSError, InspectionUnavailable)):
            due()
    assert monotonic() - started < 10 and site.written == before
    release.set()


# RULES-7
def test_stop_keeps_a_finished_workflow_check(site: Site) -> None:
    """The cleanup after a stop still checks what it reads."""
    site.stop.set()
    site.look()
    site.add({CI: UNSAFE})
    with pytest.raises(RepositoryPaused, match="A2"):
        site.look()


# RULES-7
def test_error_in_the_workflow_check_is_not_lost(site: Site) -> None:
    with patch.object(live_policy, "check_change", side_effect=ValueError):
        with pytest.raises(TransportFault, match="ValueError"):
            site.look()


# RULES-3
def test_unsafe_merge_result(site: Site) -> None:
    """Both sides are safe alone. Together one job gets the default access."""
    spaced = SAFE.replace("    steps", "    # one\n    # two\n    # three\n    steps")
    site.base = site.add({CI: spaced})
    inner = spaced.replace("permissions: {contents: read}\n", "").replace(
        "    runs-on", "    permissions: {contents: read}\n    runs-on"
    )
    propose(site, {CI: inner})
    site.add({CI: spaced + "  more:\n    runs-on: ubuntu-latest\n"})
    site.look()
    with pytest.raises(RepositoryPaused, match="on merge result"):
        site.push()
    assert site.written == (False, 0)


# --- GitHub is unavailable ----------------------------------------------------


# RULES-6
@pytest.mark.parametrize("use", ["public", "inspect", "fetch", "look", "push", "draft"])
def test_outage_at_every_request(site: Site, use: str, tmp_path: Path) -> None:
    """Fail each request in turn. None may pass, pause, stop or write."""
    base = Base("refs/heads/main", site.base, site.base)
    uses: dict[str, Callable[[], object]] = {
        "public": lambda: site.app.public(REPO),
        "inspect": lambda: site.app.inspect(REPO),
        "fetch": lambda: site.app.fetch(REPO, base),
        "look": site.look,
    }
    due = uses.get(use) or site.ready(use)
    before = site.written
    call, network = GitHub.__call__, site.github.network
    point = count = 0

    def counted() -> None:
        nonlocal count
        count += 1
        if count > point:  # The outage lasts.
            raise OSError("GitHub answered HTTP 503")

    def down(*args: Any) -> Any:
        counted()
        return call(site.github, *args)

    def cut(*args: Any) -> None:
        counted()
        network(*args)

    with patch.object(github_live, "request", down):
        with patch.object(github_live, "_network", cut):
            while True:
                assert point < 100, "The outage never ended"
                count = 0
                try:
                    due()
                    break
                except (OSError, InspectionUnavailable) as error:
                    assert type(error) in (OSError, InspectionUnavailable)
                last = count > point and site.written != before
                if last:  # The write was sent and only the revocation failed.
                    break
                point += 1
                site.github.tokens.clear()
                if use in ("push", "draft"):
                    with (
                        patch.object(github_live, "request", site.github),
                        patch.object(github_live, "_network", network),
                    ):
                        site.look()
    site.github.tokens.clear()
    assert point >= {"public": 3}.get(use, 8)
    assert site.written != before if use in ("push", "draft") else True


# RULES-6
def test_wider_access_still_stops_everything(site: Site, tmp_path: Path) -> None:
    """A failed rule must never hide that the App can reach too much."""
    site.github.repositories.append("tester/other")
    site.github.rulesets.clear()
    (site.folder / FILE).unlink()
    installation = Installation(tmp_path / "db", site.app)
    with pytest.raises(InstallationStop), installation.access() as app:
        app.inspect(REPO)
    assert stop_marker(tmp_path / "db").exists()
