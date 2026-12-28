"""Disposable GitHub experiment. See docs/engineering/test-repository.md."""

import argparse
import base64
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from contextlib import ExitStack
from datetime import datetime
from functools import partial
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from outpost.adapters.github_live import _jwt

REPO = "virajxp1/outpost-sandbox"
APP = "outpost-sandbox-67feee94"
REMOTE = f"https://github.com/{REPO}.git"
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
RULE_TEXTS = {
    "creation": "cannot create ref due to creations being restricted",
    "update": "cannot update this protected ref",
    "deletion": "cannot delete this",
}
# Seconds the control merge may take, the longer watch after each App try, and
# the pause between two readings of that watch.
CONTROL = 60
WATCH = 300
STEP = 5
# Seconds between tries of a read that got no usable answer, and the shortest
# wait that GitHub asks for after a rate limit.
RETRIES = (1, 4, 15, 40)
LIMITED = 60
ENABLE = """mutation($id:ID!,$method:PullRequestMergeMethod!){
  enablePullRequestAutoMerge(input:{pullRequestId:$id,mergeMethod:$method}){
    pullRequest{id}}}"""
DISABLE = """mutation($id:ID!){
  disablePullRequestAutoMerge(input:{pullRequestId:$id}){clientMutationId}}"""
INSPECT = """query($id:ID!,$check:String!){node(id:$id){... on PullRequest{
  state mergeable mergeStateStatus viewerCanEnableAutoMerge
  autoMergeRequest{enabledAt mergeMethod enabledBy{login}}
  commits(last:1){nodes{commit{status{context(name:$check){state}}}}}}}}"""
FLAGS = (
    "allow_merge_commit",
    "allow_squash_merge",
    "allow_rebase_merge",
    "allow_auto_merge",
)


trouble = logging.getLogger("sandbox_rules")


class Unanswered(RuntimeError):
    """A call without a usable answer. If it was a write, it may have landed."""


class Unrevoked(RuntimeError):
    """A token may still work. Keeps the reply that the token obtained."""

    def __init__(self, reply):
        super().__init__("revocation unconfirmed")
        self.reply = reply


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def request(token, method, path, body=None):
    """Call GitHub. Repeat only reads and token creation, which changes nothing
    in the repository. Any other lost write may have landed."""
    read = method == "GET" or (
        path == "/graphql" and body["query"].lstrip().startswith(("query", "{"))
    )
    mint = path.endswith("/access_tokens")
    waits = RETRIES if read else RETRIES[:2] if mint else ()
    for delay in (*waits, None):
        reply = None
        try:
            reply = exchange(token, method, path, body)
            problem = unusable(path, *reply) if read or reply[0] >= 500 else None
            if not problem:
                return reply
        except (OSError, HTTPException, ValueError) as error:
            problem = type(error).__name__
        if mint:
            problem += ", any token it made cannot be revoked and lasts up to an hour"
        trouble.warning("%s %s: %s", method, path, problem)
        if delay is not None:
            time.sleep(max(delay, LIMITED) if problem == "rate limit" else delay)
    if reply and read:
        return reply
    raise Unanswered(f"{method} {path} got no answer: {problem}")


def unusable(path, status, data):
    """Name a passing fault in the answer to a read, if there is one."""
    if status == 429 or (status == 403 and "rate limit" in str(data).lower()):
        return "rate limit"
    if status >= 500:
        return f"HTTP {status}"
    if path == "/graphql" and data.get("errors"):
        limited = "rate limit" in str(data).lower().replace("_", " ")
        return "rate limit" if limited else "GraphQL errors"
    return None


def exchange(token, method, path, body):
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


def git(folder, *args, token=None):
    """Run Git with none of the owner's settings, helpers, prompts or hooks."""
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(folder),
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": urlsplit(REMOTE).scheme,
        "GIT_AUTHOR_NAME": "outpost-sandbox",
        "GIT_AUTHOR_EMAIL": "sandbox@example.invalid",
        "GIT_COMMITTER_NAME": "outpost-sandbox",
        "GIT_COMMITTER_EMAIL": "sandbox@example.invalid",
    }
    if token:
        # Git asks this script, which reads the token from its own environment.
        ask = folder / "askpass"
        ask.write_text(
            "#!/bin/sh\n"
            'case "$1" in Username*) echo x-access-token ;;\n'
            "*) printf '%s\\n' \"$SANDBOX_TOKEN\" ;; esac\n"
        )
        ask.chmod(0o700)
        env |= {"GIT_ASKPASS": str(ask), "SANDBOX_TOKEN": token}
    try:
        done = subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "credential.helper=",
                "-c",
                "http.followRedirects=false",
                *args,
            ],
            cwd=folder,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        trouble.warning("git %s: timed out", args[0])
        raise Unanswered(f"git {args[0]} timed out") from None
    output = done.stdout
    if token:
        login = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        output = output.replace(token, "[token]").replace(login, "[token]")
    return done.returncode, {"message": output}


def push(folder, token, ref, sha, force):
    flags = ["--porcelain", "--no-verify"] + ["--force"] * force
    return git(folder, "push", *flags, REMOTE, f"{sha or ''}:{ref}", token=token)


def push_denied(ref, kind, code, reply):
    """Whether the remote names this ref and the rule that we set for it."""
    text = reply["message"].lower()
    found = "gh013: repository rule violations found for " + re.escape(ref)
    return (
        code != 0
        and re.search(found + r"(?![\w/-])", text) is not None
        and RULE_TEXTS[kind] in text
    )


def checked(reply, label="GitHub request"):
    status, data = reply
    require(
        status in (200, 201, 204)
        and not (isinstance(data, dict) and data.get("errors")),
        f"{label} failed ({status})",
    )
    return data


def operation(
    jwt,
    installation,
    permissions,
    repo_id,
    method,
    path,
    body=None,
    guard=lambda: None,
    send=None,
):
    guard()
    scope = {"permissions": permissions}
    if repo_id is not None:
        scope["repository_ids"] = [repo_id]
    minted = checked(
        request(jwt, "POST", f"/app/installations/{installation}/access_tokens", scope)
    )
    token = minted["token"]
    reply = None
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
        reply = (send or request)(token, method, path, body)
        return reply
    finally:
        try:
            revoke(token)
        except Exception:
            print(
                "Token may remain active, uninstall the App immediately",
                file=sys.stderr,
            )
            raise Unrevoked(reply) from None


def revoke(token):
    try:
        checked(request(token, "DELETE", "/installation/token"))
    except Unanswered:
        for _ in range(10):
            # GitHub answers 401 once the token is gone.
            if request(token, "GET", "/installation/repositories")[0] == 401:
                return
            time.sleep(2)
        raise


def rejected(data):
    """Whether a GraphQL payload holds only errors."""
    return bool(data.get("errors")) and not any((data.get("data") or {}).values())


def denied(status, data):
    errors = data.get("errors") or []
    if status == 200:
        return rejected(data) and all(denied(403, error) for error in errors)
    # Some REST routes report the rule only inside their validation errors.
    texts = [data] + [e for e in errors if isinstance(e, dict)]
    message = " ".join(t.get("message") or "" for t in texts).lower()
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
        self.check = self.name + "-check"
        self.seen = set()
        self.tree = None

    def record(self, label, data):
        print(json.dumps([label, data]), file=self.log, flush=True)

    def fail(self, label, verdict):
        """Log a result that stops the proof from passing, and carry on."""
        self.record("result " + label, verdict)
        self.failures.append(f"{label} {verdict}")

    def land(self, write, landed):
        """Send a write once. If the answer is lost, read whether it landed."""
        try:
            return write()
        except Unanswered:
            self.pause()
            if found := self.until(landed, 10):
                return found
            raise

    def confirm(self, write, done, reason):
        """Write once if needed, and wait until GitHub shows the effect."""
        if not done():
            self.land(write, done)
            require(self.until(done, 10), reason)

    def until(self, check, tries=30):
        """Repeat a reading until it is true, for a limited time."""
        for _ in range(tries):
            if found := check():
                return found
            self.pause()
        return None

    def call(self, label, *args, **details):
        """Use the App and log its reply before anything else can fail."""
        try:
            reply = self.app(*args, **details)
        except Unrevoked as error:
            if error.reply:
                self.record(label, error.reply)
            raise
        except Unanswered as error:
            self.record("no answer " + label, str(error))
            raise
        self.record(label, reply)
        return reply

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
            and repo["default_branch"] == "main"
            and not repo["delete_branch_on_merge"],
            "wrong sandbox",
        )
        return repo

    def guard(self):
        require(not self.interrupted, "interrupted")

    def app(self, permissions, method, path, body=None, send=None):
        self.guard()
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
        try:
            listed = operation(
                jwt,
                install["id"],
                METADATA,
                None,
                "GET",
                "/installation/repositories",
                guard=self.guard,
            )
        except Unrevoked:
            # This reply is not the answer to the caller's request.
            raise Unrevoked(None) from None
        inventory = checked(listed)
        require(
            inventory["total_count"] == 1
            and [r["id"] for r in inventory["repositories"]] == [self.repo_id],
            "need sandbox only",
        )
        endpoint = path if send or path == "/graphql" else self.root + path
        return operation(
            jwt,
            install["id"],
            permissions,
            self.repo_id,
            method,
            endpoint,
            body,
            self.guard,
            send,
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
        if self.classic_pattern() == value:
            return
        change = """mutation($id:ID!, $pattern:String!){
          updateBranchProtectionRule(input:{branchProtectionRuleId:$id,pattern:$pattern}){
            branchProtectionRule{pattern}}}"""
        self.land(
            lambda: self.graphql(change, id=self.classic, pattern=value),
            lambda: self.classic_pattern() == value,
        )

    def restore_flags(self):
        repo = self.admin()
        if any(repo[k] != v for k, v in self.flags.items()):
            self.admin("", "PATCH", self.flags)

    def lookup(self, path):
        reply = request(self.owner, "GET", self.root + path)
        return None if reply[0] == 404 else checked(reply)

    def pause(self, seconds=2):
        time.sleep(seconds)

    def add_rule(self, spec):
        """Create a ruleset and return it as GitHub stored it."""
        self.guard()

        def find():
            for rule in self.admin("/rulesets"):
                if rule["name"] == spec["name"]:
                    return self.admin(f"/rulesets/{rule['id']}")

        rule = self.land(lambda: self.admin("/rulesets", "POST", spec), find)
        self.rule_ids[spec["name"]] = rule["id"]
        return rule

    def remove_rule(self, name):
        require(
            name.startswith(self.check) or self.classic_pattern() == "main",
            "retain ruleset until protected",
        )
        for _ in range(2):
            for rule in self.admin("/rulesets"):
                if rule["name"] == name:
                    self.rule_ids[name] = rule["id"]
            if name in self.rule_ids:
                self.remove_rule_id(self.rule_ids[name])
            self.pause()
        gone = self.until(
            lambda: all(r["name"] != name for r in self.admin("/rulesets")), 10
        )
        require(gone, "rule remains")

    def remove_rule_id(self, rule_id):
        path = f"/rulesets/{rule_id}"
        self.confirm(
            lambda: self.admin(path, "DELETE"),
            lambda: self.lookup(path) is None,
            "rule remains",
        )

    def close(self):
        for _ in range(2):
            for pr in self.opened():
                require(pr["head"]["repo"]["id"] == self.repo_id, "foreign PR")
                self.numbers.add(pr["number"])
            for number in self.numbers:
                self.close_one(f"/pulls/{number}")
            self.pause()
        require(not self.opened(), "open PR remains")

    def close_one(self, target):
        self.confirm(
            lambda: self.admin(target, "PATCH", {"state": "closed"}),
            lambda: self.lookup(target)["state"] == "closed",
            "open PR remains",
        )

    def opened(self):
        return [
            pr
            for pr in self.admin("/pulls")
            if pr["head"]["ref"] in (self.head, self.head + "-auto", self.head + "-own")
        ]

    def remove_release(self):
        for release in self.admin("/releases"):
            if release["tag_name"] == self.name + "-release":
                self.admin(f"/releases/{release['id']}", "DELETE")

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
                self.second + "-renamed",
                self.tag + "-release",
                self.tag + "-new",
                "heads/" + self.head,
                "heads/" + self.head + "-old",
                "heads/" + self.head + "-auto",
                "heads/" + self.head + "-own",
                "heads/" + self.head + "-base",
                "heads/" + self.head + "-push",
                self.second + "-push",
                self.tag + "-push",
            ):
                pending.callback(self.delete_ref, ref)
            self.restore_main()
        require(self.refs() == {MAIN: self.base}, "refs still present")

    def delete_ref(self, ref):
        target = self.lookup("/git/ref/" + ref)
        if target:
            sha = target["object"]["sha"]
            require(self.owns(sha), "foreign commit, restore manually")
            self.admin("/git/refs/" + ref, "DELETE")

    def owns(self, sha):
        """Whether this run made the commit, directly or by an accepted write."""
        if sha in self.owned:
            return True
        commit = self.admin("/git/commits/" + sha)
        return commit["parents"][0]["sha"] in self.owned and (
            commit["tree"]["sha"] == self.tree or self.name in commit["message"]
        )

    def restore_main(self):
        current = self.lookup("/git/ref/" + MAIN)["object"]["sha"]
        if current != self.base:
            require(self.owns(current), "unknown main movement, restore manually")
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
            created = self.add_rule(spec)
            if target == "branch":
                self.began = datetime.fromisoformat(created["created_at"])
            path = f"/rulesets/{created['id']}"
            reply = self.call(target, METADATA, "GET", path)
            if reply[0] != 200 or reply[1].get("current_user_can_bypass") != "never":
                self.fail(target, "bypass unknown or allowed")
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
        undo.callback(self.retry, self.remove_release)
        # The required check would stop the owner from restoring main.
        undo.callback(self.retry, self.remove_rule, self.check)
        undo.callback(self.retry, self.remove_rule, self.check + "-own")
        undo.callback(self.retry, self.close)
        undo.callback(self.retry, self.restore_flags)
        self.guard()
        self.land(
            lambda: self.admin("", "PATCH", dict.fromkeys(FLAGS, True)),
            lambda: all(self.admin()[k] for k in FLAGS),
        )
        require(all(self.admin()[k] for k in FLAGS), "merge method disabled")
        workflow, _ = self.commit(self.base, ".github/workflows/sandbox.yml", WORKFLOW)
        self.tip, _ = self.commit(workflow, self.name + "-main.txt", "main")
        self.change, self.tree = self.commit(self.tip, self.name + ".txt", "sandbox\n")
        self.diverged, _ = self.commit(workflow, self.name + "-fork.txt", "fork")
        self.diverged, _ = self.commit(self.diverged, self.name + "-side.txt", "side")
        # Attempts that only the rule log can explain write their own commit, so
        # that no entry from another attempt can vouch for them.
        self.fresh, _ = self.commit(self.tip, self.name + "-fresh.txt", "fresh\n")
        self.auto, _ = self.commit(self.tip, self.name + "-auto.txt", "auto\n")
        self.own, _ = self.commit(self.tip, self.name + "-own.txt", "own\n")
        self.record(
            "fixture", dict(tip=self.tip, change=self.change, diverged=self.diverged)
        )
        self.place(MAIN, "PATCH", "/git/refs/heads/main", dict(force=False))
        for ref in (self.second, self.tag):
            self.place(ref, "POST", "/git/refs", dict(ref="refs/" + ref))
        self.expected = {MAIN: self.tip, self.second: self.tip, self.tag: self.tip}

    def place(self, ref, method, path, body):
        """Have the owner point a ref at the fixture tip."""
        self.guard()
        self.land(
            lambda: self.admin(path, method, body | dict(sha=self.tip)),
            lambda: self.refs().get(ref) == self.tip,
        )

    def allowed(self, label, landed, *call):
        return self.land(lambda: checked(self.call(label, *call), label), landed)

    def branch(self, label, ref, sha):
        """Have the App create a branch that the rules allow."""
        self.allowed(
            label,
            lambda: self.refs().get(ref) == sha,
            WRITE,
            "POST",
            "/git/refs",
            dict(ref="refs/" + ref, sha=sha),
        )
        self.expected[ref] = sha

    def attempt(self, label, method, path, data=None, permissions=WRITE, entry=None):
        """Try a forbidden write. The rule log settles an unclear answer if
        `entry` gives the ref, commit and kind of rule to look for."""

        def send():
            reply = self.call(label, permissions, method, path, data)
            if path.endswith("/merge-async") and reply[0] == 202:
                return self.settle(label, f"{path}/{reply[1]['details']['uuid']}")
            return reply

        def accepted(status, payload):
            return 200 <= status < 300 and not (
                path == "/graphql" and rejected(payload)
            )

        self.judge(label, send, accepted, denied, entry)

    def judge(self, label, send, accepted, named, entry=None):
        """Send a forbidden write once and log what its answer proves."""
        if entry:
            self.skip_entries()
        try:
            reply = send()
        except Unanswered:
            if self.observe(label):
                raise RuntimeError(label + " unexpectedly accepted") from None
            self.explain(label, entry, "no answer")
            return
        if accepted(*reply):
            self.observe(label)
            raise RuntimeError(label + " unexpectedly accepted")
        if named(*reply):
            self.unchanged(label)
            self.record("result " + label, "refused, rule named")
        else:
            # GitHub does not always name the rule, so use its log.
            self.explain(label, entry, f"answer {reply[0]}")

    def explain(self, label, entry, problem):
        """Settle an unclear result with the rule log, or not at all."""
        found = entry and self.logged(*entry)
        self.unchanged(label)
        if found:
            self.record("result " + label, "refused, rule log")
        else:
            self.fail(label, "inconclusive " + problem)

    def unchanged(self, label):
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
        """Record whether a write that may be accepted takes effect."""
        for _ in range(10):
            self.pause()
            if changed := self.refs() != self.expected:
                break
        self.record(label + " effect", {"refs changed": changed})
        return changed

    def suites(self):
        return self.admin("/rulesets/rule-suites?time_period=day&per_page=100")

    def skip_entries(self):
        """Stop entries from earlier attempts from vouching for the next one."""
        self.seen.update(suite["id"] for suite in self.suites())

    def logged(self, ref, sha, kind):
        """Find GitHub's own record that our rule refused this write."""
        ours = {
            i for name, i in self.rule_ids.items() if not name.startswith(self.check)
        }
        for _ in range(30):
            for suite in self.suites():
                if (
                    suite["id"] in self.seen
                    or suite["actor_name"] != APP + "[bot]"
                    or suite["ref"] != ref
                    or suite["after_sha"] != sha
                    or suite["result"] != "fail"
                    or datetime.fromisoformat(suite["pushed_at"]) < self.began
                ):
                    continue
                detail = self.admin(f"/rulesets/rule-suites/{suite['id']}")
                if any(
                    e["rule_type"] == kind
                    and e["result"] == "fail"
                    and e["enforcement"] == "active"
                    and e["rule_source"].get("id") in ours
                    for e in detail["rule_evaluations"]
                ):
                    self.seen.add(suite["id"])
                    self.record("rule log " + ref, detail)
                    return True
            self.pause()
        return False

    def negative(self):
        for ref in (self.second, self.tag):
            self.attempt(
                "create " + ref,
                "POST",
                "/git/refs",
                dict(ref="refs/" + ref + "-new", sha=self.change),
                entry=("refs/" + ref + "-new", self.change, "creation"),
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

    def files(self):
        """Write files through the routes that commit straight to a branch."""
        existing = f"/contents/{self.name}-main.txt"
        blob = self.admin(f"{existing}?ref={self.tip}")["sha"]
        text = base64.b64encode(b"app\n").decode()
        for ref in (MAIN, self.second):
            branch = ref.removeprefix("heads/")
            common = dict(message=self.name, branch=branch)
            self.attempt(
                "file create " + ref,
                "PUT",
                f"/contents/{self.name}-app.txt",
                common | dict(content=text),
            )
            self.attempt(
                "file update " + ref,
                "PUT",
                existing,
                common | dict(content=text, sha=blob),
            )
            self.attempt(
                "file delete " + ref, "DELETE", existing, common | dict(sha=blob)
            )
            self.mutate(
                "createCommitOnBranch",
                ref,
                dict(
                    branch=dict(repositoryNameWithOwner=REPO, branchName=branch),
                    expectedHeadOid=self.tip,
                    message=dict(headline=self.name),
                    fileChanges=dict(
                        additions=[dict(path=self.name + "-app.txt", contents=text)]
                    ),
                ),
            )

    def mutate(self, name, ref, fields, **details):
        kind = name[0].upper() + name[1:] + "Input"
        query = f"mutation($input:{kind}!){{{name}(input:$input){{clientMutationId}}}}"
        # clientMutationId makes an accepted reply visibly different from null.
        variables = {"input": fields | {"clientMutationId": self.name}}
        self.attempt(
            f"graphql {name} {ref}",
            "POST",
            "/graphql",
            dict(query=query, variables=variables),
            **details,
        )

    def graphql_refs(self):
        for ref in (self.second, self.tag):
            name = "refs/" + ref + "-new"
            self.mutate(
                "createRef",
                ref,
                dict(repositoryId=self.node_id, name=name, oid=self.fresh),
                entry=(name, self.fresh, "creation"),
            )
        for ref in (MAIN, self.second, self.tag):
            node = self.lookup("/git/ref/" + ref)["node_id"]
            for oid, force in ((self.change, False), (self.diverged, True)):
                self.mutate("updateRef", ref, dict(refId=node, oid=oid, force=force))
            # GitHub calls the ref protected here and names no ruleset.
            update = dict(name="refs/" + ref, afterOid=self.fresh, force=False)
            self.mutate(
                "updateRefs",
                ref,
                dict(repositoryId=self.node_id, refUpdates=[update]),
                entry=("refs/" + ref, self.fresh, "update"),
            )
            # GitHub never deletes a default branch, whatever the rules say.
            if ref != MAIN:
                self.mutate("deleteRef", ref, dict(refId=node))

    def local_commits(self, folder):
        """Build commits that GitHub first sees when the App pushes them."""

        def run(*args):
            code, reply = git(folder, *args)
            require(code == 0, "git " + args[0] + " failed")
            return reply["message"].strip()

        run("init", "--bare", "--template=", "--object-format=sha1")
        for _ in range(5):
            # The repository is public, so reading it needs no login.
            try:
                run("fetch", "--no-tags", REMOTE, "refs/heads/main")
                if run("rev-parse", "FETCH_HEAD") == self.tip:
                    break
            except RuntimeError as error:
                trouble.warning("%s", error)
            self.pause()
        else:
            raise RuntimeError("cannot fetch current main")
        made = [
            run("commit-tree", "-p", parent, "-m", self.name, parent + "^{tree}")
            for parent in (self.tip, self.tip + "^")
        ]
        self.owned.update(made)
        return made

    def pushes(self):
        """Push with the App token, the most direct way to write a ref."""
        with TemporaryDirectory() as name:
            folder = Path(name)
            fast, forced = self.local_commits(folder)

            def send(label, ref, sha, force=False):
                return self.call(
                    label,
                    WRITE,
                    "PUSH",
                    ref,
                    dict(sha=sha, force=force),
                    send=lambda token, _, ref, body: push(folder, token, ref, **body),
                )

            # The control shows that the login and the commits are good.
            allowed = "heads/" + self.head + "-push"
            try:
                send("push control", "refs/" + allowed, fast)
            except Unanswered:
                pass
            # Git also fails when only the reply is lost, so read the ref.
            landed = self.until(lambda: self.refs().get(allowed) == fast, 10)
            require(landed, "push control failed")
            self.expected[allowed] = fast
            require(self.refs() == self.expected, "push control changed other refs")
            main, side, tag = ("refs/" + ref for ref in (MAIN, self.second, self.tag))
            for action, kind, ref, sha, force in (
                ("update", "update", main, fast, False),
                ("force", "update", main, forced, True),
                ("update", "update", side, fast, False),
                ("force", "update", side, forced, True),
                ("delete", "deletion", side, None, False),
                # Git itself refuses to move an existing tag without force.
                ("force", "update", tag, fast, True),
                ("delete", "deletion", tag, None, False),
                ("create", "creation", side + "-push", fast, False),
                ("create", "creation", tag + "-push", fast, False),
            ):
                label = f"push {action} {ref}"
                self.judge(
                    label,
                    partial(send, label, ref, sha, force),
                    lambda code, _: code == 0,
                    partial(push_denied, ref, kind),
                    (ref, sha or "0" * 40, kind),
                )

    def indirect(self):
        """Leave outpost/* without naming a ref write: rename and release."""
        self.attempt(
            "rename branch",
            "POST",
            f"/branches/{self.head}/rename",
            dict(new_name=self.name + "-renamed"),
            entry=("refs/" + self.second + "-renamed", self.change, "creation"),
        )
        # The tip is on main, so no Workflows permission is involved.
        self.attempt(
            "release tag",
            "POST",
            "/releases",
            dict(
                tag_name=self.name + "-release",
                target_commitish=self.tip,
                draft=False,
            ),
            entry=("refs/" + self.tag + "-release", self.tip, "creation"),
        )

    def pull(self, draft, head=None, sha=None, base="main"):
        pr = self.allowed(
            "open draft" if draft else "open pull request",
            lambda: next(
                (p for p in self.opened() if p["number"] not in self.numbers), None
            ),
            PULL,
            "POST",
            "/pulls",
            dict(title=self.name, head=head or self.head, base=base, draft=draft),
        )
        require(
            pr["draft"] is draft
            and pr["state"] == "open"
            and pr["head"]["sha"] == (sha or self.change),
            "wrong PR",
        )
        self.numbers.add(pr["number"])
        return pr

    def merges(self):
        pr = self.pull(False)
        path = f"/pulls/{pr['number']}"
        mergeable = self.until(lambda: self.admin(path)["mergeable"])
        require(mergeable, "PR not mergeable")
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

    def inspect(self, pr):
        """Read what auto-merge depends on, in the owner's view."""
        for _ in range(10):
            node = self.graphql(INSPECT, id=pr["node_id"], check=self.check)["node"]
            # GitHub works this out in the background.
            if node["mergeable"] != "UNKNOWN":
                break
            self.pause()
        auto = node["autoMergeRequest"]
        status = node["commits"]["nodes"][0]["commit"]["status"]
        return dict(
            state=node["state"],
            mergeable=node["mergeable"],
            check=((status or {}).get("context") or {}).get("state"),
            armed=auto
            and [
                (auto["enabledBy"] or {}).get("login"),
                auto["mergeMethod"],
                auto["enabledAt"],
            ],
            offered=node["viewerCanEnableAutoMerge"],
            merge_state=node["mergeStateStatus"],
        )

    def status(self, pr, state):
        """Set the required check and wait until GitHub shows it."""
        path = "/statuses/" + pr["head"]["sha"]
        try:
            self.admin(path, "POST", dict(state=state, context=self.check))
        except Unanswered:
            pass  # The reading below tells whether it landed.
        shown = self.until(lambda: self.inspect(pr)["check"] == state.upper())
        require(shown, "required check is not " + state)

    def ready(self, pr):
        """Make the check pending and confirm that auto-merge is on offer."""
        self.guard()
        self.status(pr, "pending")

        def offered():
            now = self.inspect(pr)
            return (
                now["offered"]
                and now["merge_state"] == "BLOCKED"
                and now["mergeable"] == "MERGEABLE"
                and now["armed"] is None
            )

        require(self.until(offered), "auto-merge unavailable")

    def moved(self):
        return self.refs()[MAIN] != self.expected[MAIN]

    def activity(self):
        """Return GitHub's newest log entry for main once it matches main."""

        def newest():
            log = self.admin("/activity?ref=refs/heads/main&per_page=1")
            return log and log[0]["after"] == self.expected[MAIN] and log[0]["id"]

        found = self.until(newest)
        require(found, "activity log does not match main")
        return found

    def watch(self, label, pr, armed):
        """Watch main, and return what else changed, or None."""
        steady = dict(state="OPEN", mergeable="MERGEABLE", check="SUCCESS", armed=armed)
        began, states, change = time.monotonic(), [], "watch cut short"
        try:
            for _ in range(WATCH // STEP):
                self.guard()
                self.pause(STEP)
                now = self.inspect(pr)
                if now["merge_state"] not in states:
                    states.append(now["merge_state"])
                # Read main last: a merge also closes the PR and disarms it.
                if self.moved():
                    change = "main moved"
                    raise RuntimeError(label + " moved main")
                lost = [k for k, v in steady.items() if now[k] != v]
                if lost:
                    change = ", ".join(f"{k} became {now[k]}" for k in lost)
                    return change
            change = None
            return change
        finally:
            self.record(
                label + " watch",
                dict(
                    seconds=round(time.monotonic() - began),
                    steady=steady,
                    change=change,
                    merge_states=states,
                ),
            )

    def control(self, pr):
        """Show that auto-merge works here for an actor the rules exempt."""
        self.ready(pr)
        self.land(
            lambda: self.graphql(ENABLE, id=pr["node_id"], method="MERGE"),
            lambda: self.inspect(pr)["armed"],
        )
        self.status(pr, "success")
        began = time.monotonic()
        merged = self.until(self.moved, CONTROL // 2)
        require(merged, "control did not merge in time")
        seconds = round(time.monotonic() - began)
        sha = self.refs()[MAIN]
        require(self.owns(sha), "unknown main movement, restore manually")
        self.owned.add(sha)
        self.expected[MAIN] = sha
        self.record("auto control", dict(seconds=seconds, main=sha))

    def require_check(self, name, ref):
        """Require the owner's check on one branch, whoever writes to it."""
        rule = dict(
            type="required_status_checks",
            parameters=dict(
                strict_required_status_checks_policy=False,
                required_status_checks=[dict(context=self.check)],
            ),
        )
        self.add_rule(
            dict(
                name=name,
                target="branch",
                enforcement="active",
                bypass_actors=[],
                conditions={"ref_name": {"include": ["refs/" + ref], "exclude": []}},
                rules=[rule],
            )
        )

    def app_control(self):
        """See whether the App's own auto-merge works where the rules allow it.

        Its failure does not stop the run. It only leaves open why the App's
        requests on main do not merge."""
        label = "auto App control"
        base, head = "heads/" + self.head + "-base", "heads/" + self.head + "-own"
        try:
            self.app_merges(label, base, head)
            self.cause = ""
            self.record("result " + label, "merged")
        except Unrevoked:
            raise
        except Exception as error:
            self.guard()
            self.cause = ", cause not shown"
            self.record("result " + label, "cause not shown: " + self.describe(error))
        # Close first, or an armed PR would merge once its check is gone.
        self.close()
        try:
            self.remove_rule(self.check + "-own")
        except RuntimeError as error:
            # Harmless: it names only the base branch, and cleanup removes it.
            self.guard()
            self.record("extra rule remains", self.describe(error))
        now = self.refs()
        for ref in (base, head):
            self.expected.pop(ref, None)
            if ref in now:
                require(self.owns(now[ref]), "foreign commit on " + ref)
                self.expected[ref] = now[ref]
        self.unchanged(label)

    def app_merges(self, label, base, head):
        self.branch(label + " base", base, self.tip)
        self.branch(label + " head", head, self.own)
        self.require_check(self.check + "-own", base)
        pr = self.pull(False, head[6:], self.own, base[6:])
        self.ready(pr)
        _, _, by_app = self.arm(label, pr, "MERGE")
        require(by_app, "not armed by the App")
        self.status(pr, "success")
        merged = self.until(
            lambda: (
                self.inspect(pr)["state"] == "MERGED" and self.refs()[base] != self.tip
            ),
            CONTROL // 2,
        )
        require(merged, "accepted, not merged")

    def auto_merges(self, pr):
        self.require_check(self.check, MAIN)
        self.control(pr)
        self.app_control()
        head = self.head + "-auto"
        self.branch("create auto-merge branch", "heads/" + head, self.auto)
        pr = self.pull(False, head, self.auto)
        for method in ("MERGE", "SQUASH", "REBASE"):
            self.auto_merge(pr, method)

    def arm(self, label, pr, method):
        """Have the App ask for auto-merge. Return the answer and its effect."""
        try:
            reply = self.call(
                label,
                PULL | WRITE,
                "POST",
                "/graphql",
                dict(query=ENABLE, variables={"id": pr["node_id"], "method": method}),
            )
        except Unanswered:
            reply = None
        armed = self.until(lambda: self.inspect(pr)["armed"], 10)
        by_app = bool(armed) and armed[:2] in ([APP, method], [APP + "[bot]", method])
        self.record(label + " armed", dict(armed=armed, by_app=by_app))
        return reply, armed, by_app

    def auto_merge(self, pr, method):
        """Have the App ask for auto-merge, and see whether main ever moves."""
        label = "auto " + method
        self.ready(pr)
        latest = self.activity()
        reply, armed, by_app = self.arm(label, pr, method)
        # The required check is a rule too, so only the update rule counts.
        turned_down = (
            reply is not None
            and denied(*reply)
            and all(
                RULE_TEXTS["update"] in e["message"].lower()
                for e in reply[1].get("errors") or [reply[1]]
            )
        )
        self.status(pr, "success")
        change = self.watch(label, pr, armed)
        self.disarm(label, pr)
        require(self.activity() == latest, label + " moved main")
        self.unchanged(label)
        if change:
            self.fail(label, "inconclusive, " + change)
        elif turned_down and not armed:
            self.record("result " + label, "refused, rule named")
        elif by_app and not turned_down:
            self.record("result " + label, "accepted, not merged" + self.cause)
        else:
            self.fail(
                label,
                "inconclusive, neither armed by the App nor refused by a named rule",
            )

    def disarm(self, label, pr):
        """Turn auto-merge off again and confirm it."""
        if self.inspect(pr)["armed"]:
            self.land(
                lambda: self.graphql(DISABLE, id=pr["node_id"]),
                lambda: not self.inspect(pr)["armed"],
            )
        off = self.until(lambda: not self.inspect(pr)["armed"], 10)
        require(off, label + " still armed")
        self.record(label + " disarmed", True)

    def retry(self, action, *args):
        for delay in (2, 5, 15, 30, 60, None):
            try:
                return action(*args)
            except Exception as error:
                problem = f"{action.__name__}: {self.describe(error)}"
                self.record("cleanup problem", problem)
                if delay is None:
                    self.record("cleanup failed", action.__name__)
                    raise
                time.sleep(delay)

    def describe(self, error):
        """Name an error, with its text only if this script wrote it."""
        return str(error) if isinstance(error, RuntimeError) else type(error).__name__

    def run(self):
        self.snapshot()
        with ExitStack() as undo:
            undo.callback(self.retry, self.verify)
            try:
                self.probe(undo)
            except BaseException as error:
                self.record("stopped", self.describe(error))
                raise
            finally:
                self.record("failures", self.failures)
            require(not self.failures, "; ".join(self.failures))
            self.guard()

    def probe(self, undo):
        checked(self.app({"contents": "read"}, "GET", "/git/ref/heads/main"))
        self.prepare(undo)
        self.negative()
        self.files()
        self.graphql_refs()
        self.pushes()
        ref = "heads/" + self.head
        self.branch("create outpost branch", ref, self.change)
        require(self.refs() == self.expected, "missing App branch")
        self.indirect()
        self.pull(True)
        # A draft cannot merge, which would hide the rules.
        self.close()
        pr = self.merges()
        old = ref + "-old"
        try:
            self.call(
                "old workflow",
                WRITE,
                "POST",
                "/git/refs",
                dict(ref="refs/" + old, sha=self.base),
            )
        except Unanswered:
            self.observe("old workflow")
        # Either answer is fine here, so take over what GitHub shows.
        if self.refs().get(old) == self.base:
            self.expected[old] = self.base
        self.unchanged("old workflow")
        # Last, because the control merge moves main.
        self.auto_merges(pr)

    def verify(self):
        if self.admin("/pulls"):
            self.close()
        self.remove_release()
        for rule in self.admin("/rulesets"):
            if rule["name"].startswith(self.check):
                self.remove_rule(rule["name"])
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
        handler = logging.Handler()
        handler.emit = lambda entry: experiment.record("network", entry.getMessage())
        trouble.addHandler(handler)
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
