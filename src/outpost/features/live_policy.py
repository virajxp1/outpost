"""Apply the repository rules to what GitHub shows now.

The transport calls this with its own short token, before each task and right
before each write. Every failed or unreadable rule pauses the repository. Only
a base that the default branch no longer holds refuses a single task.
"""

import logging
from base64 import b64encode
from collections.abc import Callable, Iterable
from concurrent.futures import Future, wait
from functools import partial
from pathlib import Path
from threading import Event, Thread
from urllib.parse import quote

from outpost.adapters.git import BundleError, git
from outpost.adapters.github import Live, RepositoryPaused, Target, TaskDenied
from outpost.adapters.github_reads import AppView, Unreadable
from outpost.features import repo_replies as gh
from outpost.features.owner_check import OwnerCheck, Record, Subject
from outpost.features.repo_check import (
    Fault,
    app_read,
    app_rulesets,
    check_change,
    default_branch,
    read_revision,
)

type Get = Callable[[str], object]
_ABSENT = "HTTP 404"
_STOP_SECONDS = 0.25  # How soon a slow check notices that the core stops.
_log = logging.getLogger(__name__)


def _pause(faults: Iterable[Fault]) -> None:
    """Name the first fault to the owner. Log every one with its fix."""
    found = list(dict.fromkeys(faults))
    if not found:
        return
    for fault in found:
        _log.error("Rule %s failed: %s. %s", fault.rule, fault.what, fault.fix)
    more = f" (and {len(found) - 1} more)" if len(found) > 1 else ""
    what = found[0].what.rstrip(".")
    raise RepositoryPaused(
        f"Rule {found[0].rule}: {what}{more}. Run outpost repo check"
    )


class LiveRules:
    def __init__(self, subject: Subject, owner_check: OwnerCheck, stop: Event) -> None:
        """Set `stop` to end a slow workflow check when the core stops."""
        self._subject = subject
        self._stop = stop
        self._owner_check = owner_check
        # The default tip whose workflows passed, and the approvals it passed by.
        self._passed: tuple[str, tuple[str, ...]] | None = None

    def public(self, get: Get) -> None:
        """A0 alone, from a single read."""
        try:
            self._identity(AppView(get))
        except Unreadable as error:
            raise RepositoryPaused(str(error)) from None

    def _identity(self, view: AppView) -> gh.Repository:
        name = self._subject.repository
        repo = app_read(view, f"repos/{name}", gh.Repository)
        wrongs = {
            "GitHub now shows another repository under this name": repo.full_name
            != name
            or repo.id != self._subject.repository_id,
            "It is not public": repo.private or repo.visibility != "public",
            "It is archived or disabled": repo.archived or repo.disabled,
            "It is a fork": repo.fork,
            "It does not belong to the owner's personal account": repo.owner.type
            != "User"
            or repo.owner.login != name.split("/")[0],
        }
        _pause(Fault("A0", what, "") for what, wrong in wrongs.items() if wrong)
        return repo

    def review(self, get: Get, ref: str | None) -> Live:
        """Apply A0, A1 and A2 for the default branch, and require a recent check."""
        try:
            return self._review(AppView(_remembered(get)), ref)
        except Unreadable as error:
            raise RepositoryPaused(str(error)) from None

    def _review(self, view: AppView, ref: str | None) -> Live:
        record = self._owner_check.current()
        repo = self._identity(view)
        name, branch = self._subject.repository, repo.default_branch
        if branch != record.branch:
            raise RepositoryPaused(
                "The default branch is not the one the owner checked. Run outpost "
                "repo check to confirm it"
            )
        seen: dict[str, str] = {}
        task = (ref or "refs/heads/outpost/1").removeprefix("refs/heads/")
        faults = [
            *default_branch(branch),
            *app_rulesets(view, name, repo.id, seen, task),
        ]
        _pause(faults)
        if record.rulesets != seen:
            raise RepositoryPaused(
                "A ruleset changed since the owner's check. Run outpost repo check"
            )
        path = f"repos/{name}/branches/{quote(branch, safe='')}"
        found = app_read(view, path, gh.Branch)
        if found.name != branch:
            raise Unreadable(f"Cannot read {path} (another branch)")
        self._default_workflows(view, found.commit.sha, record)
        head = None if ref is None else self._head(view, ref)
        return Live(name, repo.id, branch, found.commit.sha, head)

    def _head(self, view: AppView, ref: str) -> str | None:
        path = f"repos/{self._subject.repository}/git/ref/{ref.removeprefix('refs/')}"
        try:
            found = app_read(view, path, gh.Ref)
        except RepositoryPaused as error:
            if _ABSENT in error.reason:
                return None
            raise
        if found.ref != ref:
            raise Unreadable(f"Cannot read {path} (another ref)")
        return found.object.sha

    def _checked(self, check: Callable[[], tuple[Fault, ...]]) -> tuple[Fault, ...]:
        """Run the slow check so that a stop of the core can leave it behind.

        Python cannot end a thread, but this one does not outlive the process.
        """
        done: Future[tuple[Fault, ...]] = Future()

        def work() -> None:
            try:
                done.set_result(check())
            except BaseException as error:
                done.set_exception(error)

        Thread(target=work, daemon=True).start()
        while True:
            wait([done], timeout=_STOP_SECONDS)
            if done.done():
                return done.result()
            if self._stop.is_set():
                # No answer, so nothing may be written and the work is kept.
                raise OSError("The core is stopping")

    def _default_workflows(self, view: AppView, tip: str, record: Record) -> None:
        """Read the files once per commit, since a commit never changes."""
        key = tip, tuple(record.environments)
        if self._passed == key:
            return
        revision = read_revision(view, self._subject.repository, tip)
        faults = self._checked(
            partial(
                check_change,
                default=revision,
                candidate=revision,
                merged=revision,
                environments=frozenset(record.environments),
                accepted=self._subject.approvals.accepted_workflows,
            )
        )
        _pause(faults)
        self._passed = key

    def history(self, folder: Path, origin: str, default: str) -> None:
        """Publishing onto a rewritten branch could bring back removed commits."""
        kind = f"{origin}\n".encode()
        held = git(folder, "cat-file", "--batch-check=%(objecttype)", data=kind)
        if held == b"commit\n" and _holds(folder, default, origin):
            return
        raise TaskDenied(
            "The default branch no longer holds the commit this task started from. "
            "Submit a new task"
        )

    def change(self, folder: Path, target: Target, default: str) -> None:
        """A push runs the tip's workflows. A pull request runs the merge result's."""
        self.history(folder, target.base, default)
        # Only a draft finds the tip already pushed. GitHub refuses an empty one.
        if target.head == target.tip and _holds(folder, default, target.tip):
            raise TaskDenied("The default branch already holds this task's work")
        record = self._owner_check.current()
        merged = git(folder, "merge-tree", "--write-tree", "-z", default, target.tip)
        tree = merged.split(b"\0", 1)[0].decode()
        view = AppView(_local(folder))
        name = self._subject.repository
        try:
            faults = self._checked(
                partial(
                    check_change,
                    default=read_revision(view, name, default),
                    candidate=read_revision(view, name, target.tip),
                    merged=read_revision(view, name, tree),
                    environments=frozenset(record.environments),
                    accepted=self._subject.approvals.accepted_workflows,
                )
            )
        except Unreadable as error:
            raise RepositoryPaused(str(error)) from None
        _pause(faults)


def _holds(folder: Path, branch: str, commit: str) -> bool:
    try:
        git(folder, "merge-base", "--is-ancestor", commit, branch)
        return True
    except BundleError as error:
        if type(error) is not BundleError:
            raise  # Git could not run, which proves nothing.
        return False


def _remembered(get: Get) -> Get:
    """Ask GitHub once for each path within one review."""
    replies: dict[str, object] = {}

    def once(path: str) -> object:
        if path not in replies:
            replies[path] = get(path)
        return replies[path]

    return once


def _local(folder: Path) -> Get:
    """Answer the two Git object reads from a local copy, in GitHub's shape."""

    def get(path: str) -> object:
        kind, sha = path.split("/")[-2:]
        if kind == "blobs":
            data = git(folder, "cat-file", "blob", sha)
            return {"content": b64encode(data).decode(), "encoding": "base64"}
        rows: list[dict[str, object]] = []
        for line in git(folder, "ls-tree", "-z", "-l", sha).split(b"\0")[:-1]:
            info, name = line.split(b"\t", 1)
            mode, kind, item, size = info.decode().split()
            rows.append(
                {
                    "path": name.decode(errors="backslashreplace"),
                    "mode": mode,
                    "type": kind,
                    "sha": item,
                    "size": None if size == "-" else int(size),
                }
            )
        return {"sha": sha, "truncated": False, "tree": rows}

    return get
