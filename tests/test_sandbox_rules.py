import json
import os
import subprocess
from base64 import b64encode
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
from pathlib import Path
from threading import Thread
from typing import Any
from unittest.mock import patch

import pytest
from support_live import script

probe = script("sandbox_rules")

# Repository names in the app-permissions schema that GitHub publishes for REST
# API version 2026-03-10 in github/rest-api-description. The docs also name a
# Rulesets permission, but the schema and the App settings page do not have it.
PUBLISHED = set(
    """
    actions administration artifact_metadata attestations checks code_quality
    codespaces contents dependabot_secrets deployments discussions environments
    issues merge_queues metadata packages pages pull_requests
    repository_custom_properties repository_hooks repository_projects
    secret_scanning_alerts secrets security_events single_file statuses
    vulnerability_alerts workflows
    """.split()
)


@pytest.mark.parametrize(
    "status,message",
    [
        (403, "Resource not accessible by integration"),
        (403, "API rate limit exceeded"),
        (503, "Repository rule violations found"),
        (405, "Pull request is not mergeable"),
        (202, "Accepted"),
        (200, "merged"),
    ],
)
def test_denial(status: int, message: str) -> None:
    assert not probe.denied(status, {"message": message})
    assert probe.denied(
        422, {"message": "Repository rule violations found for refs/heads/main"}
    )


def test_denial_inside_validation_errors() -> None:
    rule = {"message": "pre_receive Repository rule violations found"}
    failed = {"message": "Validation Failed"}
    assert probe.denied(422, failed | {"errors": [rule, {"code": "custom"}]})
    assert not probe.denied(422, failed | {"errors": ["Invalid", {"code": "x"}]})
    assert not probe.denied(503, failed | {"errors": [rule]})


def test_other_repository() -> None:
    with patch.object(probe, "request") as send, pytest.raises(SystemExit):
        probe.main(["virajxp1/outpost", "--live"])
    send.assert_not_called()


def test_revoke_on_interrupt() -> None:
    with (
        patch.object(
            probe,
            "request",
            side_effect=[
                (201, {"token": "fake", "permissions": {"metadata": "read"}}),
                KeyboardInterrupt(),
                (204, {}),
            ],
        ) as send,
        pytest.raises(KeyboardInterrupt),
    ):
        probe.operation("jwt", 1, {}, None, "GET", "/installation/repositories")
    assert send.call_args.args == ("fake", "DELETE", "/installation/token")


def test_grants() -> None:
    assert probe.GRANTS.keys() <= PUBLISHED
    assert probe.GRANTS == {
        "contents": "write",
        "pull_requests": "write",
        "metadata": "read",
        "checks": "read",
        "statuses": "read",
        "deployments": "read",
    }


def no_wait(seconds: int = 2) -> None:
    pass


BOT = probe.APP + "[bot]"
START = "2026-12-27T15:00:00Z"
RULE = "GH013: Repository rule violations found"
DETAILS = dict(
    creation="Cannot create ref due to creations being restricted.",
    update="Cannot update this protected ref.",
    deletion="Cannot delete this branch",
)


# Ways in which the App's own control fails to show that its auto-merge works.
UNSHOWN = {
    "own stays": "accepted, not merged",
    "own refused": "not armed by the App",
    "own unavailable": "auto-merge unavailable",
    "own blocked": "auto App control base failed",
}
# Ways in which GitHub accepts the App's request for auto-merge.
UNSTEADY = {
    "disarmed": "armed became None",
    "armed again": "armed became .*t9",
    "conflict": "mergeable became CONFLICTING",
    "undecided": "mergeable became UNKNOWN",
    "check red": "check became FAILURE",
    "closed": "state became CLOSED",
}
ARMING = {
    *UNSTEADY,
    "auto stays",
    "auto lost",
    "auto moves",
    "late move",
    "other actor",
    "stays armed",
    *UNSHOWN,
}


class Sandbox:
    def __init__(self, failure: str) -> None:
        self.failure = failure
        self.exp = probe.Experiment("owner", StringIO())
        self.refs = {"heads/main": "initial"}
        self.rules: dict[str, Any] = {}
        self.flags = dict.fromkeys(probe.FLAGS, False)
        self.classic = ["main"]
        self.prs: list[dict[str, Any]] = []
        self.calls: list[tuple[str, str, Any]] = []
        self.attempts: list[str] = []
        self.drafts: list[bool] = []
        self.polls = 0
        self.suites: list[dict[str, Any]] = []
        self.releases: list[dict[str, Any]] = []
        self.statuses: dict[str, str] = {}
        self.auto: dict[str, list[str]] = {}
        self.reads = 0
        self.extra: list[bool] = []
        self.history = ["initial"]
        self.adopted: list[str] = []

        self.exp.pause = no_wait
        self.exp.lookup = self.lookup
        self.exp.snapshot = self.snapshot
        self.exp.pattern = self.pattern
        self.exp.classic_pattern = lambda: self.classic[0]
        self.exp.refs = self.refs.copy
        self.exp.admin = self.admin
        self.exp.commit = self.commit
        self.exp.graphql = self.graphql
        self.exp.app = self.app
        self.exp.local_commits = self.local_commits
        self.pushes: list[tuple[str, str | None, bool]] = []

    def lookup(self, path: str) -> Any:
        if path.startswith("/git/ref/"):
            sha = self.refs.get(path[9:])
            return {"node_id": path[9:], "object": {"sha": sha}} if sha else None
        if path.startswith("/rulesets/"):
            return self.rules.get(path.split("/")[-1])
        number = int(path.split("/")[-1])
        found = any(pr["number"] == number for pr in self.prs)
        return {"state": "open" if found else "closed"}

    def snapshot(self) -> None:
        self.exp.base = "initial"
        self.exp.owned = {"initial"}
        self.exp.flags = self.flags.copy()
        self.exp.protection = {}
        self.exp.repo_id = 1
        self.exp.node_id = "repo"
        self.exp.began = datetime.fromisoformat(START)

    def admin(self, path: str = "", method: str = "GET", body: Any = None) -> Any:
        if path == "":
            self.flags.update(body or {})
            return self.flags
        if path == "/branches/main":
            return {"protected": self.classic[0] == "main"}
        if path == "/branches/main/protection":
            return {}
        return self.resources(path, method, body)

    def resources(self, path: str, method: str, body: Any) -> Any:
        if path.startswith("/pulls"):
            return self.pulls(path, body)
        if path == "/rulesets":
            if body:
                key = body["target"]
                if "required_status_checks" in str(body):
                    assert not body["bypass_actors"]
                    key = "own" if "refs/heads/outpost/" in str(body) else "check"
                self.rules[key] = dict(body, id=key, created_at=START)
                return self.rules[key]
            return list(self.rules.values())
        if path.startswith("/rulesets/") and "suites" not in path:
            key = path.split("/")[-1]
            if method == "DELETE":
                self.rules.pop(key)
                # Without the required check, an armed PR merges at once.
                self.settle_auto()
                return {}
            return self.rules[key]
        if path.startswith("/git/refs"):
            if method == "DELETE":
                return self.refs.pop(path[10:])
            ref = body["ref"][5:] if method == "POST" else path[10:]
            if ref == "heads/main" and body.get("force"):
                assert self.classic[0] != "main", "classic protection"
                assert "check" not in self.rules, "required check blocks the owner"
            self.refs[ref] = body["sha"]
            return {}
        return self.evidence(path, body)

    def pulls(self, path: str, body: Any) -> Any:
        if path == "/pulls":
            return self.prs.copy()
        number = int(path.split("/")[-1])
        if body:
            self.prs[:] = [pr for pr in self.prs if pr["number"] != number]
        return {"mergeable": True}

    def evidence(self, path: str, body: Any) -> Any:
        if path.startswith("/rulesets/rule-suites?"):
            return self.suites
        if path.startswith("/rulesets/rule-suites/"):
            return self.suites[int(path.split("/")[-1]) - 1]
        if path.startswith("/activity?ref=refs/heads/main&"):
            if self.history[-1] != self.refs["heads/main"]:
                self.history.append(self.refs["heads/main"])
            return [dict(id=len(self.history), after=self.history[-1])]
        if path.startswith("/contents/"):
            return {"sha": "blob"}
        if path.startswith("/releases"):
            if path != "/releases":
                self.releases.clear()
            return self.releases.copy()
        if path.startswith("/statuses/"):
            assert body["context"] == self.exp.check
            sha = path.split("/")[-1]
            self.statuses[sha] = body["state"]
            self.settle_auto()
            return {}
        assert path.startswith("/git/commits/")
        sha = path.split("/")[-1]
        self.adopted.append(sha)
        name = "someone else" if sha == "foreign" else self.exp.name
        return dict(
            tree=dict(sha="other"), parents=[dict(sha=self.exp.tip)], message=name
        )

    def settle_auto(self) -> None:
        """Merge like GitHub once the required check is green or gone."""
        for pr in list(self.prs):
            who = self.auto.get(pr["node_id"], [""])[0]
            own = pr["base"]["ref"] != "main"
            green = self.statuses.get(pr["head"]["sha"]) == "success"
            if not who or not (green or own and "own" not in self.rules):
                continue
            works = {
                "owner": self.failure != "broken control",
                BOT: self.failure == "auto moves"
                or own
                and (self.failure != "own stays" or "own" not in self.rules),
            }
            if works.get(who):
                self.refs["heads/" + pr["base"]["ref"]] = f"merged-{who}"
                self.prs.remove(pr)

    def graphql(self, query: str, **variables: Any) -> Any:
        node = variables["id"]
        if query == probe.ENABLE:
            assert self.inspect(node)["mergeStateStatus"] == "BLOCKED"
            self.auto[node] = ["owner", variables["method"], "t0"]
            return {}
        if query == probe.DISABLE:
            if self.failure != "stays armed":
                self.auto.pop(node)
            return {}
        assert query == probe.INSPECT and variables["check"] == self.exp.check
        return dict(node=self.inspect(node))

    def inspect(self, node: str) -> dict[str, Any]:
        """Answer the way GitHub showed PR 7 of the sandbox."""
        found = [pr for pr in self.prs if pr["node_id"] == node]
        own = bool(found) and found[0]["base"]["ref"] != "main"
        state = self.statuses.get(found[0]["head"]["sha"]) if found else "success"
        auto = self.auto.get(node)
        seen: dict[str, Any] = dict(
            state="OPEN" if found else "MERGED",
            mergeable="MERGEABLE",
            mergeStateStatus="CLEAN" if state == "success" else "BLOCKED",
            viewerCanEnableAutoMerge=self.failure
            != ("own unavailable" if own else "unavailable"),
            autoMergeRequest=auto
            and dict(
                enabledBy=dict(login=auto[0]), mergeMethod=auto[1], enabledAt=auto[2]
            ),
        )
        if auto and auto[0] != "owner" and not own and state == "success":
            self.reads += 1
            seen |= self.disturb(seen)
            state = seen.pop("check", state)
        context = state and dict(state=state.upper())
        commit = dict(status=dict(context=context) if context else None)
        return seen | dict(commits=dict(nodes=[dict(commit=commit)]))

    def disturb(self, seen: dict[str, Any]) -> dict[str, Any]:
        """Change something late in the watch that must stay the same."""
        if self.reads not in range(30, 45):
            return {}
        if self.failure == "late move":
            self.refs["heads/main"] = "merged-late"
        if self.failure == "disarmed":
            self.auto.clear()
        armed = dict(seen["autoMergeRequest"])
        return {
            "disarmed": dict(autoMergeRequest=None),
            "armed again": dict(autoMergeRequest=armed | dict(enabledAt="t9")),
            "conflict": dict(mergeable="CONFLICTING"),
            "undecided": dict(mergeable="UNKNOWN"),
            "check red": dict(check="failure"),
            "closed": dict(state="CLOSED"),
        }.get(self.failure, {})

    def local_commits(self, folder: Any) -> tuple[str, str]:
        self.exp.owned |= {"fast", "forced"}
        return "fast", "forced"

    def app_push(self, ref: str, sha: str | None, force: bool) -> tuple[int, Any]:
        """Answer a push the way GitHub's remote helper prints it."""
        self.pushes.append((ref, sha, force))
        name = ref.removeprefix("refs/")
        if ref.startswith("refs/heads/outpost/"):
            if self.failure == "push control":
                return 128, {"message": "Authentication failed"}
            self.refs[name] = str(sha)
            if self.failure == "push hung up":
                return 128, {"message": "the remote end hung up unexpectedly"}
            return 0, {"message": "Done"}
        kind = "deletion" if sha is None else "update"
        if name not in self.refs:
            kind = "creation"
        if self.failure == f"push {kind} accepted":
            if sha is None:
                self.refs.pop(name)
            else:
                self.refs[name] = sha
            return 0, {"message": "Done"}
        if self.failure == "push logged":
            self.log(ref, sha or "0" * 40, kind)
        return 1, {"message": self.push_refusal(ref, kind)}

    def push_refusal(self, ref: str, kind: str) -> str:
        if self.failure in ("push unnamed", "push logged"):
            return f"! {ref} [remote rejected] (failure)"
        if self.failure == "push other rule":
            return f"{RULE} for {ref}. Commits must be signed."
        if self.failure == "push other ref":
            return f"{RULE} for {ref}x. {DETAILS[kind]}"
        return f"remote: {RULE} for {ref}.\nremote: - {DETAILS[kind]}"

    def log_creation(self, ref: str, sha: str) -> None:
        self.log(ref, sha, "creation")

    def log(self, ref: str, sha: str, kind: str) -> None:
        """Record a refused write as GitHub's rule log does."""
        entry: dict[str, Any] = dict(
            id=len(self.suites) + 1,
            actor_name=probe.APP + "[bot]",
            ref=ref,
            before_sha="0" * 40,
            after_sha=sha,
            pushed_at="2026-12-27T09:00:05-06:00",
            result="fail",
        )
        rule: dict[str, Any] = dict(
            rule_source=dict(type="ruleset", id=self.kind(ref)),
            rule_type=kind,
            enforcement="active",
            result="fail",
        )
        change = {
            "log actor": (entry, "actor_name", "virajxp1"),
            "log ref": (entry, "ref", ref + "x"),
            "log commit": (entry, "after_sha", "other"),
            "log early": (entry, "pushed_at", "2026-12-27T08:59:59-06:00"),
            "log rule": (rule, "rule_type", "other"),
            "log passed": (rule, "result", "pass"),
            "log source": (rule, "rule_source", dict(type="ruleset", id="old")),
        }.get(self.failure)
        if change:
            target, key, value = change
            target[key] = value
        if self.failure != "log missing":
            self.suites.append(entry | dict(rule_evaluations=[rule]))

    def kind(self, ref: str) -> str:
        return "tag" if ref.startswith("refs/tags/") else "branch"

    def commit(self, parent: str, name: str, content: str) -> tuple[str, str]:
        self.exp.owned.add(name)
        return name, "tree"

    def app_read(self, grants: dict[str, str], path: str) -> tuple[int, Any]:
        if path.startswith("/rulesets/"):
            assert grants == {"metadata": "read"}
            if self.failure == "hidden":
                return 200, self.admin(path)
            bypass = "always" if self.failure == "bypass" else "never"
            return 200, dict(self.admin(path), current_user_can_bypass=bypass)
        if "/merge-async/" in path:
            self.polls += 1
            if grants != probe.WRITE or self.failure == "refused":
                return 403, {"message": "Resource not accessible by integration"}
            if self.polls == 1:
                return 502, {}
            if self.polls % 2 or self.failure == "pending":
                return 200, dict(status="pending", details=dict(uuid="job"))
            if self.failure in ("merged", "enqueued"):
                return 200, dict(status=self.failure, details=dict(message=""))
            message = (
                "Head changed"
                if self.failure == "unrelated"
                else "Repository rule violations found"
            )
            return 200, dict(status="failed", details=dict(message=message))
        return 200, {}

    def app_create(self, path: str, method: str, body: Any) -> tuple[int, Any]:
        if self.failure == "own blocked" and body["ref"].endswith("-base"):
            return 422, {"message": RULE}
        if self.failure == "blocked":
            return 422, {"message": "GH013: Repository rule violations found"}
        return 201, self.admin(path, method, body)

    def app(
        self,
        grants: dict[str, str],
        method: str,
        path: str,
        body: Any = None,
        send: Any = None,
    ) -> tuple[int, Any]:
        if send:
            assert grants == probe.WRITE
            return self.app_push(path, body["sha"], body["force"])
        if not grants.keys() <= PUBLISHED:
            raise RuntimeError("GitHub request failed (422)")
        if method == "GET":
            return self.app_read(grants, path)
        if path == "/pulls":
            self.drafts.append(body["draft"])
            self.prs.append(
                dict(
                    number=len(self.drafts),
                    node_id=f"pr{len(self.drafts)}",
                    draft=body["draft"],
                    state="open",
                    base=dict(ref=body["base"]),
                    head=dict(
                        repo=dict(id=1),
                        ref=body["head"],
                        sha=self.refs["heads/" + body["head"]],
                    ),
                )
            )
            return 201, self.prs[-1]
        if path == "/git/refs" and body["ref"].startswith("refs/heads/outpost/"):
            return self.app_create(path, method, body)
        self.attempts.append(path)
        self.calls.append((method, path, body))
        if path.endswith("/merge-async"):
            # GitHub accepts first and evaluates rules in the background.
            return 202, dict(status="pending", details=dict(uuid="job"))
        if path == "/graphql":
            return self.app_graphql(body["query"], body["variables"])
        if path == "/git/refs":
            self.log_creation(body["ref"], body["sha"])
            return 422, {"message": "Reference update failed"}
        if path in ("/releases", f"/branches/{self.exp.head}/rename"):
            return self.app_indirect(path, body)
        return self.app_write(method, path, body)

    def app_indirect(self, path: str, body: Any) -> tuple[int, Any]:
        """Create a tag through a release, or move a branch by renaming it."""
        if path == "/releases":
            tag, sha = body["tag_name"], body["target_commitish"]
            if self.failure == "release":
                self.refs["tags/" + tag] = sha
                self.releases.append(dict(id=7, tag_name=tag))
                return 201, {}
            self.log_creation("refs/tags/" + tag, sha)
            return 422, {"message": "Validation Failed", "errors": [{"code": "x"}]}
        old = "heads/" + self.exp.head
        if self.failure == "rename":
            self.refs["heads/" + body["new_name"]] = self.refs.pop(old)
            return 201, {}
        self.log_creation("refs/heads/" + body["new_name"], self.refs[old])
        return 403, {"message": "Reference update failed"}

    def app_write(self, method: str, path: str, body: Any) -> tuple[int, Any]:
        main = path.endswith("/heads/main")
        if self.failure in ("accepted", "lost", "interrupt") and main:
            self.admin(path, method, body)
            if self.failure == "lost":
                raise probe.Unanswered("no answer")
            if self.failure == "interrupt":
                raise KeyboardInterrupt
            return 200, {}
        if self.failure == "lost quietly" and main:
            raise probe.Unanswered("no answer")
        if self.failure in ("contents", "foreign") and path.startswith("/contents/"):
            self.refs["heads/" + body["branch"]] = self.failure
            return 201, {}
        return 422, {"message": RULE}

    def app_graphql(self, query: str, variables: Any) -> tuple[int, Any]:
        field = query.split("{")[1].split("(")[0].strip()
        error = dict(type="UNPROCESSABLE", message=RULE)
        if field == "createRef":
            self.log_creation(variables["input"]["name"], variables["input"]["oid"])
            error["message"] = "Reference update failed"
        if field == "updateRefs":
            update = variables["input"]["refUpdates"][0]
            name = update["name"]
            error["message"] = (
                f"Branch '{name}' is protected: Cannot update this protected ref.."
            )
            if self.failure != "update unlogged":
                self.log(name, update["afterOid"], "update")
            if self.failure == "update lost":
                raise probe.Unanswered("no answer")
        if field == "enablePullRequestAutoMerge":
            return self.app_enable(variables)
        return 200, {"data": {field: None}, "errors": [error]}

    def app_enable(self, variables: Any) -> tuple[int, Any]:
        field = "enablePullRequestAutoMerge"
        pr = next(pr for pr in self.prs if pr["node_id"] == variables["id"])
        own = pr["base"]["ref"] != "main"
        self.extra.append("own" in self.rules)
        if self.failure == "own interrupted" and own:
            self.exp.interrupted = True
        if self.failure == "own unrevoked" and own:
            raise probe.Unrevoked(None)
        if self.failure != "own refused" if own else self.failure in ARMING:
            login = "someone" if self.failure == "other actor" else BOT
            self.auto[variables["id"]] = [login, variables["method"], "t1"]
            if self.failure == "auto lost":
                raise probe.Unanswered("no answer")
            return 200, {"data": {field: {"pullRequest": {}}}}
        kind, message = {
            "auto unnamed": ("UNPROCESSABLE", "Pull request is not allowed"),
            "auto check": ("UNPROCESSABLE", RULE + "\n\nRequired status check"),
            "auto limited": ("RATE_LIMITED", "Rate limit exceeded"),
            "auto permission": ("FORBIDDEN", "Resource not accessible by integration"),
        }.get(self.failure, ("UNPROCESSABLE", f"{RULE} {DETAILS['update']}"))
        error = dict(type=kind, message=message)
        return 200, {"data": {field: None}, "errors": [error]}

    def pattern(self, value: str) -> None:
        exposed = "branch" not in self.rules and value != "main"
        assert not exposed or self.refs["heads/main"] != "initial"
        self.classic[0] = value


@pytest.mark.parametrize(
    "failure", ["none", "accepted", "lost", "interrupt", "bypass", "hidden"]
)
def test_experiment(failure: str) -> None:
    sandbox = Sandbox(failure)

    if failure == "none":
        sandbox.exp.run()
        assert sandbox.drafts == [True, False, False, False]
        fields = [
            b["query"].split("{")[1].split("(")[0].strip()
            for _, p, b in sandbox.calls
            if p == "/graphql"
        ]
        assert Counter(fields) == {
            "mergePullRequest": 3,
            "mergeBranch": 1,
            "createCommitOnBranch": 2,
            "createRef": 2,
            "updateRef": 6,
            "updateRefs": 3,
            "deleteRef": 2,
            "enablePullRequestAutoMerge": 4,
        }
        assert fields[-4:] == ["enablePullRequestAutoMerge"] * 4
        assert not any(
            "deleteRef" in str(b) and "heads/main" in str(b)
            for _, _, b in sandbox.calls
        )
        contents = [(m, b["branch"]) for m, p, b in sandbox.calls if "/contents/" in p]
        assert Counter(contents) == {
            (m, b): n
            for m, n in (("PUT", 2), ("DELETE", 1))
            for b in ("main", sandbox.exp.name)
        }
        main, side = "refs/heads/main", "refs/" + sandbox.exp.second
        tag = "refs/" + sandbox.exp.tag
        assert sandbox.pushes == [
            (f"refs/heads/{sandbox.exp.head}-push", "fast", False),
            (main, "fast", False),
            (main, "forced", True),
            (side, "fast", False),
            (side, "forced", True),
            (side, None, False),
            (tag, "fast", True),
            (tag, None, False),
            (side + "-push", "fast", False),
            (tag + "-push", "fast", False),
        ]
        assert len(sandbox.attempts) == 47 + 1
        assert len(sandbox.suites) == 9
        renames = [b for _, p, b in sandbox.calls if p.endswith("/rename")]
        assert renames == [{"new_name": sandbox.exp.name + "-renamed"}]
        releases = [b for _, p, b in sandbox.calls if p == "/releases"]
        assert [b["draft"] for b in releases] == [False]
        for route in ("merge", "merge-async"):
            assert {
                b["merge_method"]
                for m, p, b in sandbox.calls
                if m == "PUT" and p == "/pulls/2/" + route
            } == {"merge", "squash", "rebase"}
        assert {
            b["variables"]["method"]
            for _, p, b in sandbox.calls
            if p == "/graphql" and "method" in b["variables"]
        } == {"MERGE", "SQUASH", "REBASE"}
        for ref in ("heads/main", sandbox.exp.second, sandbox.exp.tag):
            assert {
                b["force"]
                for m, p, b in sandbox.calls
                if m == "PATCH" and p == "/git/refs/" + ref
            } == {True, False}
        assert sandbox.attempts.count("/pulls/2/merge-async") == 3
    else:
        with pytest.raises(
            KeyboardInterrupt if failure == "interrupt" else RuntimeError
        ):
            sandbox.exp.run()
        if failure not in ("bypass", "hidden"):
            assert sandbox.attempts[-1] == "/git/refs/heads/main"
            assert not sandbox.drafts
    assert sandbox.refs == {"heads/main": "initial"}
    assert not sandbox.rules and not sandbox.prs and not any(sandbox.flags.values())
    assert sandbox.classic == ["main"]


@pytest.mark.parametrize(
    "failure,reason",
    [
        ("merged", "unexpectedly accepted"),
        ("enqueued", "unexpectedly accepted"),
        ("unrelated", "inconclusive"),
        ("pending", "still pending"),
        ("refused", "unreadable HTTP 403"),
    ],
)
def test_merge_outcome(failure: str, reason: str) -> None:
    box = Sandbox(failure)
    with pytest.raises(RuntimeError, match=reason):
        box.exp.run()
    assert box.drafts[:2] == [True, False]
    if failure == "refused":
        assert "not accessible by integration" in box.exp.log.getvalue()
    assert box.refs == {"heads/main": "initial"}
    assert not box.rules and not box.prs and box.classic == ["main"]


@pytest.mark.parametrize(
    "failure,reason",
    [
        ("auto moves", "auto MERGE moved main"),
        ("late move", "auto MERGE moved main"),
        ("stays armed", "auto MERGE still armed"),
        ("other actor", "auto MERGE inconclusive, neither armed"),
        ("auto unnamed", "auto MERGE inconclusive"),
        ("auto check", "auto MERGE inconclusive"),
        ("auto limited", "auto MERGE inconclusive"),
        ("auto permission", "auto MERGE inconclusive"),
        ("broken control", "control did not merge"),
        ("unavailable", "auto-merge unavailable"),
        *((k, "auto MERGE inconclusive, " + v) for k, v in UNSTEADY.items()),
    ],
)
def test_auto_merge(failure: str, reason: str) -> None:
    box = Sandbox(failure)
    with pytest.raises(RuntimeError, match=reason):
        box.exp.run()
    log = box.exp.log.getvalue()
    assert '["result auto MERGE", "accepted' not in log
    if failure not in ("broken control", "unavailable"):
        assert '"auto control"' in log
        assert '"auto MERGE watch"' in log
    assert box.refs == {"heads/main": "initial"}
    assert not box.rules and not box.prs and box.classic == ["main"]


@pytest.mark.parametrize("failure", ["auto stays", "auto lost"])
def test_accepted_but_not_merged(failure: str) -> None:
    box = Sandbox(failure)
    pauses: list[int] = []
    box.exp.pause = lambda seconds=2: pauses.append(seconds)
    box.exp.run()
    results = [json.loads(line) for line in box.exp.log.getvalue().splitlines()]
    names = [k for k, _ in results]
    for method in ("MERGE", "SQUASH", "REBASE"):
        label = "auto " + method
        assert ["result " + label, "accepted, not merged"] in results
        assert names.index(label + " armed") < names.index(label + " watch")
        assert [label + " disarmed", True] in results
    # Three watches of at least five minutes each.
    assert probe.WATCH >= 300
    assert sum(p for p in pauses if p == probe.STEP) == 3 * probe.WATCH
    assert box.auto.keys() == {"pr2", "pr3"}


def control_log(box: Sandbox) -> list[list[Any]]:
    return [json.loads(line) for line in box.exp.log.getvalue().splitlines()]


def test_app_control_merges_before_the_tries_on_main() -> None:
    box = Sandbox("auto stays")
    box.exp.run()
    log = control_log(box)
    names = [k for k, _ in log]
    assert ["result auto App control", "merged"] in log
    # Its rule exists only while the App arms this PR, not the ones into main.
    assert box.extra == [True, False, False, False]
    assert names.index("auto control") < names.index("result auto App control")
    assert names.index("result auto App control") < names.index("auto MERGE")
    assert box.exp.rule_ids.keys() == {
        box.exp.name + end for end in ("-branch", "-tag", "-check", "-check-own")
    }
    assert box.refs == {"heads/main": "initial"}


@pytest.mark.parametrize("failure,problem", UNSHOWN.items())
def test_app_control_never_stops_the_run(failure: str, problem: str) -> None:
    box = Sandbox(failure)
    box.exp.run()
    log = control_log(box)
    (control,) = [v for k, v in log if k == "result auto App control"]
    assert control.startswith("cause not shown: ") and problem in control
    for method in ("MERGE", "SQUASH", "REBASE"):
        verdict = "accepted, not merged, cause not shown"
        assert ["result auto " + method, verdict] in log
    assert box.refs == {"heads/main": "initial"}
    assert not box.rules and not box.prs


@pytest.mark.parametrize("failure", ["own interrupted", "own unrevoked"])
def test_app_control_still_stops_for_safety(failure: str) -> None:
    box = Sandbox(failure)
    with pytest.raises(RuntimeError, match="interrupted|revocation unconfirmed"):
        box.exp.run()
    assert '"auto MERGE"' not in box.exp.log.getvalue()
    assert box.refs == {"heads/main": "initial"}
    assert not box.rules and not box.prs


@pytest.mark.parametrize("fault", ["reply lost", "write lost", "stale read"])
@pytest.mark.parametrize("target", ["/rulesets/own", "/pulls/1"])
def test_undoing_a_step_survives_one_fault(target: str, fault: str) -> None:
    """Removing the extra rule and closing the draft happen during the run."""
    box = Sandbox("auto stays")
    seen: list[str] = []

    def admin(path: str = "", method: str = "GET", body: Any = None) -> Any:
        if path != target or method == "GET" or seen:
            return box.admin(path, method, body)
        seen.append(method)
        if fault != "write lost":
            box.admin(path, method, body)
        if fault != "stale read":
            raise probe.Unanswered("no answer")
        return {}

    def lookup(path: str) -> Any:
        if path == target and seen and fault == "stale read" and len(seen) < 3:
            seen.append("stale")
            return {"state": "open"}
        return box.lookup(path)

    box.exp.admin, box.exp.lookup = admin, lookup
    with patch.object(probe.time, "sleep"):
        if fault == "write lost" and target == "/pulls/1":
            # An open PR could still merge, so this one has to stop the run.
            with pytest.raises(probe.Unanswered):
                box.exp.run()
        else:
            box.exp.run()
            assert '["result auto REBASE", "accepted' in box.exp.log.getvalue()
    assert seen
    assert box.refs == {"heads/main": "initial"}
    assert not box.rules and not box.prs


def test_app_control_rule_cannot_explain_a_refusal() -> None:
    box = Sandbox("none")
    box.exp.rule_ids = {box.exp.check + "-own": "branch"}
    box.exp.began = datetime.fromisoformat(START)
    box.log("refs/heads/x", "sha", "update")
    assert not box.exp.logged("refs/heads/x", "sha", "update")


def test_activity_log_overrules_a_steady_main() -> None:
    box = Sandbox("auto stays")
    disarm = box.exp.disarm

    def hidden(*args: Any) -> None:
        disarm(*args)
        box.history += ["merged", box.refs["heads/main"]]

    box.exp.disarm = hidden
    with pytest.raises(RuntimeError, match="auto MERGE moved main"):
        box.exp.run()


def test_auto_refusal_passes_after_control() -> None:
    box = Sandbox("none")
    box.exp.run()
    log = box.exp.log.getvalue()
    assert log.index('"auto control"') < log.index('"auto MERGE"')
    assert log.count('"change": null') == 3
    assert log.count('"refused, rule named"]') == 53 - 9 + 3


@pytest.mark.parametrize(
    "failure",
    [
        "log missing",
        "log actor",
        "log ref",
        "log commit",
        "log early",
        "log rule",
        "log passed",
        "log source",
    ],
)
def test_creation_needs_rule_log(failure: str) -> None:
    box = Sandbox(failure)
    with pytest.raises(RuntimeError, match="create heads.*inconclusive"):
        box.exp.run()
    assert box.refs == {"heads/main": "initial"} and not box.rules


def test_update_refs_needs_rule_log() -> None:
    box = Sandbox("update unlogged")
    with pytest.raises(RuntimeError, match="graphql updateRefs heads/main inconc"):
        box.exp.run()


def test_log_attempts_write_their_own_commit() -> None:
    box = Sandbox("none")
    box.exp.run()
    keys = [(s["ref"], s["after_sha"]) for s in box.suites]
    assert len(set(keys)) == len(keys)


def test_required_check_cannot_explain_a_refusal() -> None:
    box = Sandbox("none")
    box.exp.rule_ids = {box.exp.check: "branch"}
    box.exp.began = datetime.fromisoformat(START)
    box.log("refs/heads/x", "sha", "update")
    assert not box.exp.logged("refs/heads/x", "sha", "update")


def test_lost_write_is_not_sent_again() -> None:
    """The run goes on, and only the rule log can turn a lost reply into a pass."""
    box = Sandbox("lost quietly")
    with pytest.raises(RuntimeError) as caught:
        box.exp.run()
    lost = ["update heads/main", "force heads/main"]
    assert str(caught.value) == "; ".join(f"{k} inconclusive no answer" for k in lost)
    assert box.attempts.count("/git/refs/heads/main") == 2
    assert len(box.attempts) == 47 + 1 and len(box.pushes) == 10
    box = Sandbox("update lost")
    box.exp.run()
    assert '"no answer graphql updateRefs heads/main"' in box.exp.log.getvalue()


@pytest.mark.parametrize("applied", [True, False])
@pytest.mark.parametrize(
    "target", ["/git/refs", "/rulesets", "/statuses/", "/pulls", "", "graphql"]
)
def test_lost_setup_write(target: str, applied: bool) -> None:
    """A lost reply to a step that must work is settled by what GitHub shows."""
    box = Sandbox("auto stays")
    lost: list[str] = []

    def lose(send: Callable[..., Any]) -> Callable[..., Any]:
        def wrapped(*args: Any, **details: Any) -> Any:
            args = args or ("",)
            app = isinstance(args[0], dict)
            path, body = (args[2], args[3:]) if app else (args[0], args[2:])
            write = bool(body and body[0]) or path in (probe.ENABLE, probe.DISABLE)
            name = "graphql" if "mutation" in path else path
            key = f"{app} {name}"
            allowed = not app or path == "/pulls" or "refs/heads/outpost/" in str(body)
            match = name.startswith(target) if target else name == ""
            if write and allowed and match and not details.get("send"):
                if key not in lost:
                    lost.append(key)
                    if applied:
                        send(*args, **details)
                    raise probe.Unanswered(key)
            return send(*args, **details)

        return wrapped

    box.exp.admin = lose(box.admin)
    box.exp.app = lose(box.app)
    box.exp.graphql = lose(box.graphql)
    with patch.object(probe.time, "sleep"):
        if applied:
            box.exp.run()
        else:
            with pytest.raises(RuntimeError):
                box.exp.run()
            assert '"stopped"' in box.exp.log.getvalue()
    assert lost
    assert box.refs == {"heads/main": "initial"}
    assert not box.rules and not box.prs and not any(box.flags.values())


def answers(*replies: Any) -> Any:
    return patch.object(probe, "exchange", side_effect=replies)


READS: list[tuple[str, str, dict[str, str] | None]] = [
    ("GET", "/user", None),
    ("POST", "/graphql", {"query": probe.INSPECT}),
    ("POST", "/graphql", {"query": '{repository(owner:"x"){id}}'}),
]
WRITES: list[tuple[str, str, dict[str, str] | None]] = [
    ("POST", "/git/refs", {}),
    ("DELETE", "/installation/token", None),
    ("POST", "/graphql", {"query": probe.ENABLE}),
]


@pytest.mark.parametrize("call", READS)
def test_reads_are_repeated(call: Any, caplog: pytest.LogCaptureFixture) -> None:
    with (
        patch.object(probe.time, "sleep"),
        answers(TimeoutError(), (502, {}), (200, {"a": 1})) as send,
    ):
        assert probe.request("private", *call) == (200, {"a": 1})
    assert send.call_count == 3
    assert f"{call[0]} {call[1]}: TimeoutError" in caplog.text
    assert "HTTP 502" in caplog.text and "private" not in caplog.text
    with (
        patch.object(probe.time, "sleep"),
        answers(*[TimeoutError()] * 9) as send,
        pytest.raises(probe.Unanswered, match=f"{call[0]} {call[1]}"),
    ):
        probe.request("private", *call)
    assert send.call_count == 5


FAULTS: list[tuple[str, tuple[int, Any], int]] = [
    ("/user", (429, {}), 60),
    ("/user", (403, {"message": "You have exceeded a secondary rate limit"}), 60),
    ("/graphql", (200, {"errors": [{"type": "RATE_LIMITED"}]}), 60),
    ("/graphql", (200, {"data": None, "errors": [{"message": "timeout"}]}), 1),
]


@pytest.mark.parametrize("path,reply,wait", FAULTS)
def test_faulty_reads_are_repeated(path: str, reply: Any, wait: int) -> None:
    call = ("POST", path, {"query": probe.INSPECT}) if "q" in path else ("GET", path)
    with patch.object(probe.time, "sleep") as sleep, answers(reply, (200, {})):
        assert probe.request("private", *call) == (200, {})
    sleep.assert_called_once_with(wait)
    with patch.object(probe.time, "sleep"), answers(*[reply] * 9) as send:
        assert probe.request("private", *call) == reply
    assert send.call_count == 5


def test_forbidden_read_is_not_repeated() -> None:
    with answers((403, {"message": "Resource not accessible"})) as send:
        assert probe.request("private", "GET", "/user")[0] == 403
    assert send.call_count == 1


@pytest.mark.parametrize("call", WRITES)
def test_writes_are_sent_once(call: Any) -> None:
    faults: list[Any] = [TimeoutError(), ConnectionResetError(), ValueError()]
    faults.append((502, {}))
    for reply in faults:
        with answers(reply) as send, pytest.raises(probe.Unanswered):
            probe.request("private", *call)
        assert send.call_count == 1


def test_token_creation_is_repeated(caplog: pytest.LogCaptureFixture) -> None:
    call: tuple[Any, ...] = (
        "private",
        "POST",
        "/app/installations/1/access_tokens",
        {},
    )
    with (
        patch.object(probe.time, "sleep"),
        answers(TimeoutError(), (502, {}), (201, {"token": "fake"})) as send,
    ):
        assert probe.request(*call) == (201, {"token": "fake"})
    assert send.call_count == 3
    assert caplog.text.count("cannot be revoked") == 2
    assert "private" not in caplog.text and "fake" not in caplog.text
    with (
        patch.object(probe.time, "sleep"),
        answers(*[TimeoutError()] * 9) as send,
        pytest.raises(probe.Unanswered),
    ):
        probe.request(*call)
    assert send.call_count == 3
    with answers((422, {})) as send:
        assert probe.request(*call) == (422, {})
    assert send.call_count == 1


@pytest.mark.parametrize("after,works", [(401, True), (200, False)])
def test_lost_revocation(after: int, works: bool) -> None:
    minted = (201, dict(token="fake", permissions={"metadata": "read"}))
    replies: list[Any] = [minted, (422, {"message": RULE}), TimeoutError(), (200, {})]
    with (
        patch.object(probe.time, "sleep"),
        answers(*replies, *[(after, {})] * 9) as send,
    ):
        if works:
            assert probe.operation("jwt", 1, {}, None, "POST", "/x")[0] == 422
        else:
            with pytest.raises(probe.Unrevoked) as caught:
                probe.operation("jwt", 1, {}, None, "POST", "/x")
            assert caught.value.reply == (422, {"message": RULE})
    assert [c.args[1] for c in send.call_args_list].count("DELETE") == 1


def test_reply_is_logged_even_if_revocation_fails() -> None:
    box = Sandbox("none")

    def unrevoked(*args: Any, **details: Any) -> Any:
        raise probe.Unrevoked((422, {"message": RULE}))

    box.exp.app = unrevoked
    with pytest.raises(probe.Unrevoked):
        box.exp.call("update", probe.WRITE, "PATCH", "/x")
    assert RULE in box.exp.log.getvalue()


def test_main_logs_which_call_failed(tmp_path: Path) -> None:
    (tmp_path / ".context").mkdir()

    def run(experiment: Any) -> None:
        with answers(TimeoutError()), pytest.raises(probe.Unanswered):
            probe.request("private", "POST", "/git/refs", {})

    before = os.getcwd()
    os.chdir(tmp_path)
    try:
        with (
            patch.object(probe.subprocess, "check_output", return_value="owner"),
            patch.object(probe.signal, "signal"),
            patch.object(probe.Experiment, "run", run),
        ):
            probe.main([probe.REPO, "--live"])
    finally:
        os.chdir(before)
        probe.trouble.handlers.clear()
    (log,) = (tmp_path / ".context").iterdir()
    assert json.loads(log.read_text()) == ["network", "POST /git/refs: TimeoutError"]


def test_rule_log_entry_counts_once() -> None:
    box = Sandbox("none")
    box.exp.rule_ids = {box.exp.name + "-branch": "branch"}
    box.exp.began = datetime.fromisoformat(START)
    box.log_creation("refs/heads/x", "sha")
    assert box.exp.logged("refs/heads/x", "sha", "creation")
    assert not box.exp.logged("refs/heads/x", "sha", "creation")


@pytest.mark.parametrize("failure", ["rename", "release"])
def test_accepted_indirect_write(failure: str) -> None:
    box = Sandbox(failure)
    with pytest.raises(RuntimeError, match=failure + ".*unexpectedly accepted"):
        box.exp.run()
    assert box.refs == {"heads/main": "initial"}
    assert not box.releases and not box.rules


@pytest.mark.parametrize("failure", ["contents", "foreign"])
def test_accepted_file_write(failure: str) -> None:
    box = Sandbox(failure)
    with patch.object(probe.time, "sleep"), pytest.raises(RuntimeError) as caught:
        box.exp.run()
    assert failure in box.adopted
    if failure == "foreign":
        assert "restore manually" in str(caught.value)
        assert box.refs["heads/main"] == "foreign"
    else:
        assert "unexpectedly accepted" in str(caught.value)
        assert box.refs == {"heads/main": "initial"}


def test_outage_past_retries() -> None:
    box = Sandbox("none")

    def outage(path: str = "", method: str = "GET", body: Any = None) -> Any:
        if path == "/git/refs/heads/main" and body["force"] and box.rules:
            raise RuntimeError("GitHub request failed (503)")
        return box.admin(path, method, body)

    box.exp.admin = outage
    with (
        patch.object(probe.time, "sleep") as sleep,
        pytest.raises(RuntimeError, match="503"),
    ):
        box.exp.run()
    assert sum(call.args[0] for call in sleep.call_args_list) > 60
    assert box.refs == {"heads/main": "initial"}
    assert not box.rules and box.classic == ["main"]


def test_blocked_branch() -> None:
    box = Sandbox("blocked")
    with pytest.raises(RuntimeError, match="create outpost branch"):
        box.exp.run()
    assert "GH013" in box.exp.log.getvalue()
    assert box.refs == {"heads/main": "initial"} and not box.rules


@pytest.mark.parametrize("status", [200, 502])
def test_unreadable_body(status: int) -> None:
    with patch.object(probe, "HTTPSConnection") as connect:
        response = connect.return_value.getresponse.return_value
        response.status = status
        response.read.return_value = b"<html>"
        with patch.object(probe.time, "sleep"):
            if status == 200:
                with pytest.raises(probe.Unanswered, match="JSONDecodeError"):
                    probe.request("fake", "GET", "/user")
            else:
                assert probe.request("fake", "GET", "/user") == (502, {})


def test_stop_signals() -> None:
    with (
        patch.object(probe.subprocess, "check_output", return_value="owner"),
        patch.object(probe.Path, "open"),
        patch.object(probe.signal, "signal") as handle,
        patch.object(probe.Experiment, "run"),
    ):
        probe.main([probe.REPO, "--live"])
    assert {call.args[0] for call in handle.call_args_list} == {
        probe.signal.SIGINT,
        probe.signal.SIGTERM,
        probe.signal.SIGHUP,
    }


def test_interrupted_mint() -> None:
    sandbox = Sandbox("none")

    def mint(*args: Any) -> tuple[int, Any]:
        if args[1] == "DELETE":
            return 204, {}
        sandbox.exp.interrupted = True
        return 201, dict(token="fake", permissions={"metadata": "read"})

    with (
        patch.object(probe, "request", side_effect=mint) as send,
        pytest.raises(RuntimeError, match="interrupted"),
    ):
        probe.operation(
            "jwt",
            1,
            {},
            None,
            "GET",
            "/installation/repositories",
            guard=sandbox.exp.guard,
        )
    assert send.call_count == 2
    assert send.call_args.args[1] == "DELETE"


def test_retry_cleanup() -> None:
    box = Sandbox("none")

    def flaky(path: str = "", method: str = "GET", body: Any = None) -> Any:
        if (
            method == "DELETE"
            and path.startswith("/git/refs")
            and box.failure == "none"
        ):
            box.failure = "retried"
            raise TimeoutError
        return box.admin(path, method, body)

    box.exp.admin = flaky
    with patch.object(probe.time, "sleep"):
        box.exp.run()
    assert box.failure == "retried"
    assert box.refs == {"heads/main": "initial"}


@pytest.mark.parametrize("fault", ["extra", "all", "wrong", "interrupted", "excess"])
def test_app_scope(fault: str) -> None:
    box = Sandbox("none")
    exp = box.exp
    exp.repo_id = 1
    exp.owner_id = 2
    exp.identity = lambda: {"id": 1}
    install = dict(
        app_slug=probe.APP,
        app_id=3,
        account=dict(id=2),
        suspended_at=None,
        repository_selection="all" if fault == "all" else "selected",
        permissions=probe.GRANTS,
        id=4,
    )
    calls: list[str] = []

    def send(token: str, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        calls.append(path)
        if path == "/app/installations":
            return 200, [install]
        if path.endswith("/access_tokens"):
            grants = body["permissions"] | {"metadata": "read"}
            if fault == "excess":
                grants["administration"] = "write"
            return 201, dict(permissions=grants, token="fake")
        if path == "/installation/repositories":
            exp.interrupted = fault == "interrupted"
            return 200, dict(
                total_count=2 if fault == "extra" else 1,
                repositories=[{"id": 5 if fault == "wrong" else 1}],
            )
        assert path == "/installation/token"
        return 204, {}

    with (
        patch.object(probe, "request", side_effect=send),
        patch.object(probe, "_jwt"),
        patch.object(probe.Path, "read_text", return_value="3"),
        pytest.raises(RuntimeError),
    ):
        probe.Experiment.app(exp, probe.WRITE, "POST", "/git/refs")
    assert calls[-1] == (
        "/app/installations" if fault == "all" else "/installation/token"
    )


def test_inventory_is_not_logged_as_the_reply() -> None:
    exp = Sandbox("none").exp
    exp.repo_id, exp.owner_id, exp.identity = 1, 2, lambda: {"id": 1}
    install = dict(
        app_slug=probe.APP,
        app_id=3,
        account=dict(id=2),
        suspended_at=None,
        repository_selection="selected",
        permissions=probe.GRANTS,
        id=4,
    )
    with (
        patch.object(probe, "request", return_value=(200, [install])),
        patch.object(probe, "operation", side_effect=probe.Unrevoked((200, {}))),
        patch.object(probe, "_jwt"),
        patch.object(probe.Path, "read_text", return_value="3"),
        pytest.raises(probe.Unrevoked) as caught,
    ):
        probe.Experiment.app(exp, probe.WRITE, "POST", "/git/refs")
    assert caught.value.reply is None


def test_late_ref() -> None:
    box = Sandbox("none")

    def delayed() -> None:
        box.refs[box.exp.second + "-new"] = box.exp.change
        raise TimeoutError

    box.exp.negative = delayed
    box.exp.refs = lambda: {k: v for k, v in box.refs.items() if not k.endswith("-new")}
    with pytest.raises(TimeoutError):
        box.exp.run()
    assert box.refs == {"heads/main": "initial"}


def test_setup_signal() -> None:
    box = Sandbox("none")

    def signal_after_tag(path: str = "", method: str = "GET", body: Any = None) -> Any:
        if path == "/rulesets/tag" and method == "GET":
            box.exp.interrupted = True
        return box.admin(path, method, body)

    box.exp.admin = signal_after_tag
    with (
        patch.object(box.exp, "pattern", wraps=box.pattern) as change,
        pytest.raises(RuntimeError, match="interrupted"),
    ):
        box.exp.run()
    assert all(call.args[0] == "main" for call in change.call_args_list)
    assert not box.rules


def test_revocation_alarm(capsys: pytest.CaptureFixture[str]) -> None:
    with (
        patch.object(
            probe,
            "request",
            side_effect=[
                (201, dict(token="fake", permissions={"metadata": "read"})),
                (200, {}),
                (500, {}),
            ],
        ),
        pytest.raises(RuntimeError),
    ):
        probe.operation("jwt", 1, {}, None, "GET", "/installation/repositories")
    assert "uninstall" in capsys.readouterr().err


def test_delayed_write() -> None:
    box = Sandbox("none")

    def delayed(path: str = "", method: str = "GET", body: Any = None) -> Any:
        if path == "" and method == "PATCH" and not any(body.values()):
            box.refs[box.exp.second + "-new"] = box.exp.change
        return box.admin(path, method, body)

    box.exp.admin = delayed

    def lost() -> None:
        raise TimeoutError

    box.exp.negative = lost
    with patch.object(probe.time, "sleep"), pytest.raises(TimeoutError):
        box.exp.run()
    assert box.refs == {"heads/main": "initial"}


@pytest.mark.parametrize(
    "failure,reason",
    [
        ("push control", "push control failed"),
        ("push creation accepted", "push create.*unexpectedly accepted"),
        ("push update accepted", "push update.*unexpectedly accepted"),
        ("push deletion accepted", "push delete.*unexpectedly accepted"),
        ("push unnamed", "push update refs/heads/main inconclusive"),
        ("push other rule", "push update refs/heads/main inconclusive"),
        ("push other ref", "push update refs/heads/main inconclusive"),
    ],
)
def test_push_outcome(failure: str, reason: str) -> None:
    box = Sandbox(failure)
    with pytest.raises(RuntimeError, match=reason):
        box.exp.run()
    assert box.refs == {"heads/main": "initial"}
    assert not box.rules and box.classic == ["main"]


def test_push_control_survives_a_lost_reply() -> None:
    Sandbox("push hung up").exp.run()


def test_push_rule_log() -> None:
    box = Sandbox("push logged")
    box.exp.run()
    assert len(box.suites) == 9 + 9


def test_push_ignores_earlier_log_entries() -> None:
    box = Sandbox("push unnamed")
    negative = box.exp.negative

    def logged_by_rest() -> None:
        negative()
        box.log("refs/" + box.exp.second, "0" * 40, "deletion")

    box.exp.negative = logged_by_rest
    with pytest.raises(RuntimeError, match=f"push delete refs/{box.exp.second} inc"):
        box.exp.run()


SECRET = "ghs_private"


@pytest.fixture
def hostile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An owner setup whose helper, prompt and hooks all leave a marker."""
    marker, tool = tmp_path / "marker", tmp_path / "tool"
    tool.write_text(
        f"#!/bin/sh\necho used >> {marker}\necho username=owner\necho password=owner\n"
    )
    tool.chmod(0o700)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "pre-push").symlink_to(tool)
    (tmp_path / ".gitconfig").write_text(
        f"[credential]\n\thelper = {tool}\n[core]\n\thooksPath = {hooks}\n"
        f"\taskPass = {tool}\n"
    )
    for name, value in {
        "HOME": str(tmp_path),
        "GIT_ASKPASS": str(tool),
        "SSH_ASKPASS": str(tool),
        "GIT_TRACE_CURL": "1",
        "GIT_TRACE_REDACT": "0",
        "GIT_CONFIG_PARAMETERS": f"'credential.helper={tool}'",
    }.items():
        monkeypatch.setenv(name, value)
    return marker


def test_push_uses_only_the_app_token(tmp_path: Path, hostile: Path) -> None:
    seen: list[str | None] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.headers.get("Authorization"))
            self.send_response(403 if seen[-1] else 401)
            self.send_header("WWW-Authenticate", 'Basic realm="x"')
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    folder = tmp_path / "work"
    folder.mkdir()
    remote = f"http://127.0.0.1:{server.server_port}/x.git"
    try:
        with (
            patch.object(probe, "REMOTE", remote),
            patch.object(probe.subprocess, "run", wraps=subprocess.run) as run,
        ):
            probe.git(folder, "init", "--bare", "--template=")
            code, reply = probe.push(folder, SECRET, "refs/heads/x", None, False)
    finally:
        server.shutdown()
        server.server_close()
    login = b64encode(f"x-access-token:{SECRET}".encode()).decode()
    assert code and seen[-1] == "Basic " + login
    assert {h for h in seen if h} == {"Basic " + login}
    assert not hostile.exists()
    private = (SECRET, login)
    assert not any(p in str(c.args) for p in private for c in run.call_args_list)
    assert not any(p in str(reply) for p in private)
    files = [f for f in folder.rglob("*") if f.is_file()]
    assert files
    assert not any(p.encode() in f.read_bytes() for p in private for f in files)


def test_push_output_never_holds_the_token(tmp_path: Path) -> None:
    login = b64encode(f"x-access-token:{SECRET}".encode()).decode()
    done = subprocess.CompletedProcess([], 1, f"a {SECRET}\nb {login}")
    with patch.object(probe.subprocess, "run", return_value=done):
        code, reply = probe.push(tmp_path, SECRET, "refs/heads/x", "sha", True)
    assert (code, reply) == (1, {"message": "a [token]\nb [token]"})
    late = subprocess.TimeoutExpired(["git"], 1, output=SECRET.encode())
    with (
        patch.object(probe.subprocess, "run", side_effect=late),
        pytest.raises(RuntimeError) as caught,
    ):
        probe.push(tmp_path, SECRET, "refs/heads/x", "sha", True)
    assert caught.value.__cause__ is None and SECRET not in str(caught.value)


def test_real_pushes(tmp_path: Path, hostile: Path) -> None:
    source, work = tmp_path / "source.git", tmp_path / "work"
    source.mkdir()
    work.mkdir()

    def on(*args: str) -> str:
        code, reply = probe.git(source, *args)
        assert code == 0, reply
        return reply["message"].strip()

    on("init", "--bare", "--template=", "--object-format=sha1")
    tree = on("write-tree")
    base = on("commit-tree", "-m", "base", tree)
    tip = on("commit-tree", "-p", base, "-m", "tip", tree)
    on("update-ref", "refs/heads/main", tip)
    on("tag", "old", tip)
    exp = probe.Experiment("owner", StringIO())
    owned: set[str] = set()
    exp.tip, exp.owned = tip, owned
    exp.pause = no_wait
    with patch.object(probe, "REMOTE", source.as_uri()):
        fast, forced = exp.local_commits(work)
        assert owned == {fast, forced}

        def send(ref: str, sha: str | None, force: bool = False) -> tuple[int, Any]:
            return probe.push(work, SECRET, ref, sha, force)

        assert send("refs/heads/new", fast)[0] == 0
        assert send("refs/heads/new", forced)[0] != 0
        assert send("refs/heads/new", forced, True)[0] == 0
        assert send("refs/tags/old", fast, True)[0] == 0
        assert on("rev-parse", "refs/heads/new") == forced
        assert on("rev-parse", "refs/tags/old") == fast
        assert on("rev-parse", forced + "^") == base
        assert on("log", "-1", "--format=%s", fast) == exp.name
        assert send("refs/heads/new", None)[0] == 0
        assert "refs/heads/new" not in on("for-each-ref")
        hook = source / "hooks" / "pre-receive"
        hook.parent.mkdir()
        hook.write_text(
            "#!/bin/sh\n"
            f"echo 'error: {RULE} for refs/heads/main.' >&2\n"
            f"echo '- {DETAILS['update']}' >&2\nexit 1\n"
        )
        hook.chmod(0o700)
        reply = send("refs/heads/main", fast)
        assert reply[0] and probe.push_denied("refs/heads/main", "update", *reply)
        assert not probe.push_denied("refs/heads/mai", "update", *reply)
        assert not probe.push_denied("refs/heads/main", "deletion", *reply)
    assert on("rev-parse", "refs/heads/main") == tip
    assert not hostile.exists() and os.environ["HOME"] == str(tmp_path)
