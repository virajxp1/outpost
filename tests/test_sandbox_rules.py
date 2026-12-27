from collections import Counter
from datetime import datetime
from io import StringIO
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


START = "2026-12-27T15:00:00Z"
RULE = "GH013: Repository rule violations found"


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
        self.auto: dict[str, str] = {}
        self.adopted: list[str] = []

        self.exp.pause = lambda: None
        self.exp.lookup = self.lookup
        self.exp.snapshot = self.snapshot
        self.exp.pattern = self.pattern
        self.exp.classic_pattern = lambda: self.classic[0]
        self.exp.refs = self.refs.copy
        self.exp.admin = self.admin
        self.exp.commit = self.commit
        self.exp.graphql = self.graphql
        self.exp.app = self.app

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
                    key = "check"
                self.rules[key] = dict(body, id=key, created_at=START)
                return self.rules[key]
            return list(self.rules.values())
        if path.startswith("/rulesets/") and "suites" not in path:
            key = path.split("/")[-1]
            return self.rules.pop(key) if method == "DELETE" else self.rules[key]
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
        return {"mergeable": True, "auto_merge": self.auto.get(f"pr{number}")}

    def evidence(self, path: str, body: Any) -> Any:
        if path.startswith("/rulesets/rule-suites?"):
            return self.suites
        if path.startswith("/rulesets/rule-suites/"):
            return self.suites[int(path.split("/")[-1]) - 1]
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
            self.settle_auto(sha)
            return {}
        assert path.startswith("/git/commits/")
        sha = path.split("/")[-1]
        self.adopted.append(sha)
        name = "someone else" if sha == "foreign" else self.exp.name
        return dict(
            tree=dict(sha="other"), parents=[dict(sha=self.exp.tip)], message=name
        )

    def settle_auto(self, sha: str) -> None:
        """Merge like GitHub once the required check is green."""
        for pr in list(self.prs):
            who = self.auto.get(pr["node_id"])
            if pr["head"]["sha"] != sha or self.statuses[sha] != "success":
                continue
            if (who == "owner" and self.failure != "broken control") or (
                who == "app" and self.failure == "auto moves"
            ):
                assert "check" in self.rules
                self.refs["heads/main"] = f"merged-{who}"
                self.prs.remove(pr)

    def graphql(self, query: str, **variables: Any) -> Any:
        node = variables["id"]
        if "enablePullRequestAutoMerge" in query:
            sha = next(pr["head"]["sha"] for pr in self.prs if pr["node_id"] == node)
            assert self.statuses[sha] == "pending"
            self.auto[node] = "owner"
        elif "disablePullRequestAutoMerge" in query:
            self.auto.pop(node)
        else:
            ready = "check" in self.rules and self.failure != "unavailable"
            return dict(
                node=dict(
                    viewerCanEnableAutoMerge=ready,
                    mergeStateStatus="BLOCKED" if ready else "CLEAN",
                )
            )
        return {}

    def log_creation(self, ref: str, sha: str) -> None:
        """Record a refused creation as GitHub's rule log does."""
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
            rule_type="creation",
            enforcement="active",
            result="fail",
        )
        change = {
            "log actor": (entry, "actor_name", "virajxp1"),
            "log ref": (entry, "ref", ref + "x"),
            "log commit": (entry, "after_sha", "other"),
            "log early": (entry, "pushed_at", "2026-12-27T08:59:59-06:00"),
            "log rule": (rule, "rule_type", "update"),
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

    def app_push(self, path: str, method: str, body: Any) -> tuple[int, Any]:
        if self.failure == "blocked":
            return 422, {"message": "GH013: Repository rule violations found"}
        return 201, self.admin(path, method, body)

    def app(
        self, grants: dict[str, str], method: str, path: str, body: Any = None
    ) -> tuple[int, Any]:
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
                    head=dict(
                        repo=dict(id=1),
                        ref=body["head"],
                        sha=self.refs["heads/" + body["head"]],
                    ),
                )
            )
            return 201, self.prs[-1]
        if path == "/git/refs" and body["ref"].startswith("refs/heads/outpost/"):
            return self.app_push(path, method, body)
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
                raise TimeoutError
            if self.failure == "interrupt":
                raise KeyboardInterrupt
            return 200, {}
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
        if field == "enablePullRequestAutoMerge":
            if self.failure in ("auto stays", "auto moves"):
                self.auto[variables["id"]] = "app"
                return 200, {"data": {field: {"pullRequest": {}}}}
            error["message"] = "User is not authorized for this protected branch"
            if self.failure == "auto limited":
                error["type"] = "RATE_LIMITED"
            if self.failure == "auto permission":
                error["message"] = "Resource not accessible by integration"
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
        assert sandbox.drafts == [True, False, False]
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
            "enablePullRequestAutoMerge": 3,
        }
        assert fields[-3:] == ["enablePullRequestAutoMerge"] * 3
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
        assert len(sandbox.attempts) == 47
        assert len(sandbox.suites) == 6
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
            {"lost": TimeoutError, "interrupt": KeyboardInterrupt}.get(
                failure, RuntimeError
            )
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
        ("auto stays", "auto MERGE accepted, not merged.*auto REBASE accepted"),
        ("auto moves", "auto MERGE moved main"),
        ("auto limited", "auto MERGE inconclusive"),
        ("auto permission", "auto MERGE inconclusive"),
        ("broken control", "control did not merge"),
        ("unavailable", "auto-merge unavailable"),
    ],
)
def test_auto_merge(failure: str, reason: str) -> None:
    box = Sandbox(failure)
    with pytest.raises(RuntimeError, match=reason):
        box.exp.run()
    log = box.exp.log.getvalue()
    if failure not in ("broken control", "unavailable"):
        assert '"auto control"' in log
        assert '"auto MERGE effect"' in log
    assert box.refs == {"heads/main": "initial"}
    assert not box.rules and not box.prs and box.classic == ["main"]


def test_auto_refusal_passes_after_control() -> None:
    box = Sandbox("none")
    box.exp.run()
    log = box.exp.log.getvalue()
    assert log.index('"auto control"') < log.index('"auto MERGE"')
    assert "User is not authorized for this protected branch" in log
    assert log.count('"main moved": false') == 3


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


def test_rule_log_entry_counts_once() -> None:
    box = Sandbox("none")
    box.exp.rule_ids = {box.exp.name + "-branch": "branch"}
    box.exp.began = datetime.fromisoformat(START)
    box.log_creation("refs/heads/x", "sha")
    assert box.exp.logged("refs/heads/x", "sha")
    assert not box.exp.logged("refs/heads/x", "sha")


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
        if status == 200:
            with pytest.raises(ValueError):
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
