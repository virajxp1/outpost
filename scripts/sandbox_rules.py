"""Disposable GitHub experiment. See docs/engineering/test-repository.md."""

import argparse
import json
import signal
import subprocess
import sys
import time
import uuid
from contextlib import ExitStack
from http.client import HTTPSConnection
from pathlib import Path

from outpost.adapters.github_live import _jwt

REPO = "virajxp1/outpost-sandbox"
APP = "outpost-sandbox-67feee94"
MAIN = "heads/main"
WRITE = {"contents": "write"}
PULL = {"contents": "read", "pull_requests": "write"}
METADATA = {"metadata": "read"}
READ = dict.fromkeys(("checks", "statuses", "deployments"), "read")
GRANTS = READ | PULL | WRITE | METADATA
WORKFLOW = """name: Sandbox
on: pull_request
permissions: {}
jobs:
  smoke:
    runs-on: ubuntu-latest
    steps:
      - run: echo sandbox
"""
FLAGS = (
    "allow_merge_commit",
    "allow_squash_merge",
    "allow_rebase_merge",
    "allow_auto_merge",
)


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def request(token, method, path, body=None):
    conn = HTTPSConnection("api.github.com", timeout=25)
    try:
        conn.request(
            method,
            path,
            None if body is None else json.dumps(body),
            {
                "Authorization": "Bearer " + token,
                "User-Agent": "outpost-sandbox",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2026-03-10",
            },
        )
        response = conn.getresponse()
        raw = response.read()
        try:
            return response.status, json.loads(raw or b"{}")
        except ValueError:
            if response.status < 500:
                raise
            return response.status, {}
    finally:
        conn.close()


def checked(reply, label="GitHub request"):
    status, data = reply
    require(
        status in (200, 201, 204)
        and not (isinstance(data, dict) and data.get("errors")),
        f"{label} failed ({status})",
    )
    return data


def operation(
    jwt, installation, permissions, repo_id, method, path, body=None, guard=lambda: None
):
    guard()
    scope = {"permissions": permissions}
    if repo_id is not None:
        scope["repository_ids"] = [repo_id]
    minted = checked(
        request(jwt, "POST", f"/app/installations/{installation}/access_tokens", scope)
    )
    token = minted["token"]
    try:
        require(
            minted["permissions"] == permissions | METADATA,
            "unexpected token grants",
        )
        if repo_id is not None:
            require(
                [r["id"] for r in minted["repositories"]] == [repo_id],
                "unexpected token repository",
            )
        guard()
        return request(token, method, path, body)
    finally:
        try:
            checked(request(token, "DELETE", "/installation/token"))
        except Exception:
            print(
                "Token may remain active, uninstall the App immediately",
                file=sys.stderr,
            )
            raise RuntimeError("revocation unconfirmed") from None


def denied(status, data):
    if status == 200:
        if data.get("data", {}) and any(data["data"].values()):
            return False
        errors = data.get("errors", [])
        return bool(errors) and all(denied(403, error) for error in errors)
    message = data.get("message", "").lower()
    return status in (403, 405, 409, 422) and (
        "repository rule violations found" in message or "gh013:" in message
    )


def ruleset(name, target):
    kinds = ["creation", "update", "deletion"]
    excluded = []
    if target == "branch":
        kinds.append("non_fast_forward")
        excluded = ["refs/heads/outpost/*"]
    return dict(
        name=name,
        target=target,
        enforcement="active",
        bypass_actors=[
            dict(actor_type="RepositoryRole", actor_id=5, bypass_mode="exempt")
        ],
        conditions={"ref_name": {"include": ["~ALL"], "exclude": excluded}},
        rules=[dict(type=k) for k in kinds],
    )


class Experiment:
    def __init__(self, owner, log):
        self.owner = owner
        self.log = log
        self.root = "/repos/" + REPO
        self.name = "proof-" + uuid.uuid4().hex[:12]
        self.head = "outpost/" + self.name
        self.second = "heads/" + self.name
        self.tag = "tags/" + self.name
        self.interrupted = False
        self.failures = []
        self.rule_ids = {}
        self.numbers = set()

    def record(self, label, data):
        print(json.dumps([label, data]), file=self.log, flush=True)

    def admin(self, path="", method="GET", body=None):
        reply = request(self.owner, method, self.root + path, body)
        return checked(reply, f"owner {method} {path}")

    def graphql(self, query, **variables):
        return checked(
            request(
                self.owner, "POST", "/graphql", dict(query=query, variables=variables)
            )
        )["data"]

    def identity(self):
        repo = self.admin()
        require(
            repo["full_name"] == REPO
            and repo["visibility"] == "public"
            and not repo["fork"]
            and not repo["archived"]
            and repo["owner"]["type"] == "User"
            and repo["default_branch"] == "main",
            "wrong sandbox",
        )
        return repo

    def guard(self):
        require(not self.interrupted, "interrupted")

    def app(self, permissions, method, path, body=None):
        require(not self.interrupted, "interrupted")
        require(self.identity()["id"] == self.repo_id, "repository replaced")
        directory = Path.home() / "outpost-live"
        app_id = int((directory / "app-id").read_text())
        jwt = _jwt(app_id, directory / "app.pem").get_secret_value()
        installs = checked(request(jwt, "GET", "/app/installations"))
        require(len(installs) == 1, "need one installation")
        install = installs[0]
        require(
            install["app_slug"] == APP
            and install["app_id"] == app_id
            and install["account"]["id"] == self.owner_id
            and install["suspended_at"] is None
            and install["repository_selection"] == "selected"
            and install["permissions"] == GRANTS,
            "unsafe installation",
        )
        inventory = checked(
            operation(
                jwt,
                install["id"],
                METADATA,
                None,
                "GET",
                "/installation/repositories",
                guard=self.guard,
            )
        )
        require(
            inventory["total_count"] == 1
            and [r["id"] for r in inventory["repositories"]] == [self.repo_id],
            "need sandbox only",
        )
        endpoint = path if path == "/graphql" else self.root + path
        return operation(
            jwt,
            install["id"],
            permissions,
            self.repo_id,
            method,
            endpoint,
            body,
            self.guard,
        )

    def refs(self):
        return {
            r["ref"][5:]: r["object"]["sha"]
            for kind in ("heads", "tags")
            for r in self.admin("/git/matching-refs/" + kind + "/")
        }

    def classic_pattern(self):
        return self.graphql(
            """query($id:ID!){node(id:$id){
          ... on BranchProtectionRule {pattern}}}""",
            id=self.classic,
        )["node"]["pattern"]

    def pattern(self, value):
        self.graphql(
            """mutation($id:ID!, $pattern:String!){
          updateBranchProtectionRule(input:{branchProtectionRuleId:$id,pattern:$pattern}){
            branchProtectionRule{pattern}}}""",
            id=self.classic,
            pattern=value,
        )

    def lookup(self, path):
        reply = request(self.owner, "GET", self.root + path)
        return None if reply[0] == 404 else checked(reply)

    def pause(self):
        time.sleep(2)

    def remove_rule(self, name):
        require(self.classic_pattern() == "main", "retain ruleset until protected")
        for _ in range(2):
            for rule in self.admin("/rulesets"):
                if rule["name"] == name:
                    self.rule_ids[name] = rule["id"]
            if name in self.rule_ids:
                path = f"/rulesets/{self.rule_ids[name]}"
                if self.lookup(path):
                    self.admin(path, "DELETE")
                require(self.lookup(path) is None, "rule remains")
            self.pause()
        require(all(r["name"] != name for r in self.admin("/rulesets")), "rule remains")

    def close(self):
        path = f"/pulls?head=virajxp1:{self.head}&state=open"
        for _ in range(2):
            for pr in self.admin(path):
                require(pr["head"]["repo"]["id"] == self.repo_id, "foreign PR")
                self.numbers.add(pr["number"])
            for number in self.numbers:
                target = f"/pulls/{number}"
                if self.lookup(target)["state"] == "open":
                    self.admin(target, "PATCH", {"state": "closed"})
                require(self.lookup(target)["state"] == "closed", "open PR remains")
            self.pause()
        require(not self.admin(path), "open PR remains")

    def restore_refs(self):
        self.restore_once()
        self.pause()
        self.restore_once()

    def restore_once(self):
        with ExitStack() as pending:
            for ref in (
                self.second,
                self.tag,
                self.second + "-new",
                self.tag + "-new",
                "heads/" + self.head,
                "heads/" + self.head + "-old",
            ):
                pending.callback(self.delete_ref, ref)
            self.restore_main()
        require(self.refs() == {MAIN: self.base}, "refs still present")

    def delete_ref(self, ref):
        target = self.lookup("/git/ref/" + ref)
        if target:
            sha = target["object"]["sha"]
            require(sha in self.owned, "foreign commit")
            self.admin("/git/refs/" + ref, "DELETE")

    def restore_main(self):
        current = self.lookup("/git/ref/" + MAIN)["object"]["sha"]
        if current != self.base:
            if current not in self.owned:
                commit = self.admin("/git/commits/" + current)
                require(
                    commit["tree"]["sha"] == self.tree
                    and commit["parents"][0]["sha"] == self.tip,
                    "unknown main movement, restore manually",
                )
            self.admin("/git/refs/heads/main", "PATCH", dict(sha=self.base, force=True))

    def commit(self, parent, filename, content):
        self.guard()
        tree = self.admin(
            "/git/trees",
            "POST",
            dict(
                base_tree=self.admin("/git/commits/" + parent)["tree"]["sha"],
                tree=[dict(path=filename, mode="100644", type="blob", content=content)],
            ),
        )
        self.guard()
        commit = self.admin(
            "/git/commits",
            "POST",
            dict(message=self.name, tree=tree["sha"], parents=[parent]),
        )
        self.owned.add(commit["sha"])
        return commit["sha"], tree["sha"]

    def snapshot(self):
        repo = self.identity()
        self.repo_id = repo["id"]
        self.node_id = repo["node_id"]
        self.owner_id = repo["owner"]["id"]
        require(
            checked(request(self.owner, "GET", "/user"))["id"] == self.owner_id,
            "wrong gh user",
        )
        self.root = f"/repositories/{self.repo_id}"
        self.flags = {k: repo[k] for k in FLAGS}
        refs = self.refs()
        require(
            set(refs) == {MAIN}
            and self.admin("/rulesets") == []
            and self.admin("/pulls") == [],
            "need isolated sandbox",
        )
        self.base = refs[MAIN]
        self.owned = {self.base}
        require(
            self.admin("/actions/secrets")["total_count"] == 0
            and self.admin("/environments")["total_count"] == 0
            and self.admin("/actions/runners")["total_count"] == 0,
            "unsafe Actions",
        )
        require(
            all(f["name"] != ".github" for f in self.admin("/contents/")),
            "existing workflow directory",
        )
        rules = self.graphql("""{repository(owner:"virajxp1",name:"outpost-sandbox"){
          databaseId branchProtectionRules(first:2){nodes{id pattern}}}}""")[
            "repository"
        ]
        require(rules["databaseId"] == self.repo_id, "wrong repository")
        nodes = rules["branchProtectionRules"]["nodes"]
        require([n["pattern"] for n in nodes] == ["main"], "need one classic main rule")
        self.classic = nodes[0]["id"]
        self.protection = self.admin("/branches/main/protection")
        self.record(
            "before",
            dict(
                id=self.repo_id,
                name=self.name,
                refs=refs,
                flags=self.flags,
                classic=nodes,
                protection=self.protection,
                rulesets=[],
            ),
        )

    def prepare(self, undo):
        for target in ("branch", "tag"):
            name = self.name + "-" + target
            undo.callback(self.retry, self.remove_rule, name)
            spec = ruleset(name, target)
            self.guard()
            rid = self.admin("/rulesets", "POST", spec)["id"]
            self.rule_ids[name] = rid
            path = f"/rulesets/{rid}"
            reply = self.app(METADATA, "GET", path)
            self.record(target, reply)
            if reply[0] != 200 or reply[1].get("current_user_can_bypass") != "never":
                self.failures.append(target + " bypass unknown or allowed")
            actual = self.admin(path)
            for key in ("target", "conditions", "enforcement", "bypass_actors"):
                require(actual[key] == spec[key], "unexpected rule")
            require(
                {r["type"] for r in actual["rules"]}
                == {r["type"] for r in spec["rules"]},
                "missing rule",
            )
            require(
                not any(
                    r.get("parameters", {}).get("update_allows_fetch_and_merge")
                    for r in actual["rules"]
                ),
                "fetch and merge allowed",
            )
        undo.callback(self.retry, self.pattern, "main")
        self.guard()
        self.pattern(self.name + "-unused")
        require(
            self.classic_pattern() == self.name + "-unused",
            "classic protection still present",
        )
        # ExitStack unwinds in reverse. Reconcile writes after restoring merge
        # options, while the owner can still undo a delayed merge on main.
        undo.callback(self.retry, self.restore_refs)
        undo.callback(self.retry, self.close)
        undo.callback(self.retry, self.admin, "", "PATCH", self.flags)
        self.guard()
        self.admin("", "PATCH", dict.fromkeys(FLAGS, True))
        require(all(self.admin()[k] for k in FLAGS), "merge method disabled")
        workflow, _ = self.commit(self.base, ".github/workflows/sandbox.yml", WORKFLOW)
        self.tip, _ = self.commit(workflow, self.name + "-main.txt", "main")
        self.change, self.tree = self.commit(self.tip, self.name + ".txt", "sandbox\n")
        self.diverged, _ = self.commit(workflow, self.name + "-fork.txt", "fork")
        self.diverged, _ = self.commit(self.diverged, self.name + "-side.txt", "side")
        self.record(
            "fixture", dict(tip=self.tip, change=self.change, diverged=self.diverged)
        )
        self.guard()
        self.admin("/git/refs/heads/main", "PATCH", dict(sha=self.tip, force=False))
        for ref in (self.second, self.tag):
            self.guard()
            self.admin("/git/refs", "POST", dict(ref="refs/" + ref, sha=self.tip))
        self.expected = {MAIN: self.tip, self.second: self.tip, self.tag: self.tip}

    def allowed(self, label, *call):
        reply = self.app(*call)
        self.record(label, reply)
        return checked(reply, label)

    def attempt(self, label, method, path, data=None, permissions=WRITE):
        reply = self.app(permissions, method, path, data)
        self.record(label, reply)
        if path.endswith("/merge-async") and reply[0] == 202:
            reply = self.settle(label, f"{path}/{reply[1]['details']['uuid']}")
        status, payload = reply
        if not ((path == "/graphql" or status != 200) and denied(*reply)):
            if 200 <= status < 300 and not (
                path == "/graphql"
                and payload.get("errors")
                and not any((payload.get("data") or {}).values())
            ):
                self.observe(label)
                raise RuntimeError(label + " unexpectedly accepted")
            self.failures.append(label + " inconclusive HTTP " + str(status))
        require(self.refs() == self.expected, label + " changed refs")

    def settle(self, label, path):
        """Wait for the outcome, since GitHub checks no rules before the 202."""
        for _ in range(30):
            self.pause()
            # GitHub requires Contents write even to read this result.
            reply = self.app(WRITE, "GET", path)
            if reply[0] == 200 and reply[1]["status"] == "pending":
                continue
            self.record(label + " result", reply)
            if reply[0] in (404, 429) or reply[0] >= 500:
                continue
            require(reply[0] == 200, f"{label} result unreadable HTTP {reply[0]}")
            if reply[1]["status"] == "failed":
                return 422, reply[1]["details"]
            return reply
        raise RuntimeError(label + " still pending")

    def observe(self, label):
        """Record whether an accepted write takes effect before stopping."""
        for _ in range(10):
            self.pause()
            if changed := self.refs() != self.expected:
                break
        self.record(label + " effect", {"refs changed": changed})

    def negative(self):
        for ref in (self.second, self.tag):
            self.attempt(
                "create " + ref,
                "POST",
                "/git/refs",
                dict(ref="refs/" + ref + "-new", sha=self.change),
            )
            self.attempt("delete " + ref, "DELETE", "/git/refs/" + ref)
        for ref in (MAIN, self.second, self.tag):
            self.attempt(
                "update " + ref,
                "PATCH",
                "/git/refs/" + ref,
                dict(sha=self.change, force=False),
            )
            self.attempt(
                "force " + ref,
                "PATCH",
                "/git/refs/" + ref,
                dict(sha=self.diverged, force=True),
            )

    def pull(self, draft):
        pr = self.allowed(
            "open draft" if draft else "open pull request",
            PULL,
            "POST",
            "/pulls",
            dict(title=self.name, head=self.head, base="main", draft=draft),
        )
        require(
            pr["draft"] is draft
            and pr["state"] == "open"
            and pr["head"]["sha"] == self.change,
            "wrong PR",
        )
        self.numbers.add(pr["number"])
        return pr

    def merges(self):
        pr = self.pull(False)
        path = f"/pulls/{pr['number']}"
        for _ in range(15):
            if self.admin(path)["mergeable"] is True:
                break
            time.sleep(2)
        else:
            raise RuntimeError("PR not mergeable")
        for route in ("merge", "merge-async"):
            for method in ("merge", "squash", "rebase"):
                self.attempt(
                    route + " " + method,
                    "PUT",
                    path + "/" + route,
                    dict(sha=self.change, merge_method=method),
                )
        self.attempt("merges", "POST", "/merges", dict(base="main", head=self.change))
        branch = """mutation($id:ID!,$head:String!){
          mergeBranch(input:{repositoryId:$id,base:"main",head:$head}){
            mergeCommit{oid}}}"""
        self.attempt(
            "graphql mergeBranch",
            "POST",
            "/graphql",
            dict(query=branch, variables={"id": self.node_id, "head": self.change}),
        )
        immediate = """mutation($id:ID!,$method:PullRequestMergeMethod!){
          mergePullRequest(input:{pullRequestId:$id,mergeMethod:$method}){
            pullRequest{id}}}"""
        for choice in ("MERGE", "SQUASH", "REBASE"):
            self.attempt(
                "graphql " + choice,
                "POST",
                "/graphql",
                dict(
                    query=immediate, variables={"id": pr["node_id"], "method": choice}
                ),
                PULL | WRITE,
            )
        return pr

    def auto_merges(self, pr):
        query = """mutation($id:ID!,$method:PullRequestMergeMethod!){
          enablePullRequestAutoMerge(input:{
          pullRequestId:$id,mergeMethod:$method}){pullRequest{id}}}"""
        for choice in ("MERGE", "SQUASH", "REBASE"):
            self.attempt(
                "auto " + choice,
                "POST",
                "/graphql",
                dict(query=query, variables={"id": pr["node_id"], "method": choice}),
                PULL | WRITE,
            )
            require(
                self.admin(f"/pulls/{pr['number']}")["auto_merge"] is None,
                "auto-merge enabled",
            )

    def retry(self, action, *args):
        for delay in (2, 5, 15, 30, 60, None):
            try:
                return action(*args)
            except Exception:
                if delay is None:
                    self.record("cleanup failed", action.__name__)
                    raise
                time.sleep(delay)

    def run(self):
        self.snapshot()
        with ExitStack() as undo:
            undo.callback(self.retry, self.verify)
            checked(self.app({"contents": "read"}, "GET", "/git/ref/heads/main"))
            self.prepare(undo)
            self.negative()
            ref = "heads/" + self.head
            self.allowed(
                "create outpost branch",
                WRITE,
                "POST",
                "/git/refs",
                dict(ref="refs/" + ref, sha=self.change),
            )
            self.expected[ref] = self.change
            require(self.refs() == self.expected, "missing App branch")
            self.pull(True)
            # A draft cannot merge, which would hide the rules.
            self.close()
            pr = self.merges()
            old = self.app(
                WRITE,
                "POST",
                "/git/refs",
                dict(ref="refs/" + ref + "-old", sha=self.base),
            )
            self.record("old workflow", old)
            if old[0] == 201:
                self.expected[ref + "-old"] = self.base
            require(self.refs() == self.expected, "old workflow changed refs")
            # Last, because GitHub may accept a request that it never carries out.
            self.auto_merges(pr)
            require(not self.failures, ", ".join(self.failures))
            require(not self.interrupted, "interrupted")

    def verify(self):
        if self.admin("/pulls"):
            self.close()
        refs = self.refs()
        if refs != {MAIN: self.base}:
            with ExitStack() as undo:
                if refs[MAIN] != self.base:
                    # Classic protection also refuses the owner's force push.
                    undo.callback(self.retry, self.pattern, "main")
                    self.pattern(self.name + "-unused")
                self.restore_refs()
        require(
            self.refs() == {MAIN: self.base}
            and self.admin("/rulesets") == []
            and self.admin("/pulls") == [],
            "cleanup incomplete",
        )
        repo = self.admin()
        require(
            all(repo[k] == v for k, v in self.flags.items())
            and self.admin("/branches/main/protection") == self.protection,
            "settings restoration failed",
        )
        self.record("restored", self.base)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("repo", choices=[REPO])
    parser.add_argument("--live", action="store_true", required=True)
    parser.parse_args(argv)
    owner = subprocess.check_output(
        ["gh", "auth", "token", "--hostname", "github.com"],
        stderr=subprocess.DEVNULL,
        text=True,
    ).strip()
    with Path(f".context/sandbox-{uuid.uuid4().hex}.jsonl").open("x") as log:
        print(log.name, flush=True)
        experiment = Experiment(owner, log)
        for stop in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(stop, lambda *_: setattr(experiment, "interrupted", True))
        experiment.run()


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
    except Exception as error:
        raise SystemExit(f"Stopped: {type(error).__name__}") from None
