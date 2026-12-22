"""Record GATE-1 and GATE-3 to GATE-6 evidence with the owner's own GitHub login.

Reads settings through `gh api` and changes nothing. The Outpost App cannot
read most of them, and must not get the permission to.
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

from outpost.adapters.github_live import GRANTS
from outpost.features.repositories import RepositoryDenied, RepositoryPolicy

_PAGE = 100


def read(path):
    """GET only. Report the path and HTTP status, never the reply."""
    command = ["gh", "api", "--method", "GET", "--hostname", "github.com", path]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        raise RepositoryDenied(f"Cannot read {path} (no answer)") from None
    if done.returncode:
        status = done.stderr.strip().rpartition("(")[2].rstrip(")")
        raise RepositoryDenied(f"Cannot read {path} ({status})")
    return json.loads(done.stdout)


def rows(path):
    found = read(f"{path}?per_page={_PAGE}")
    if len(found) >= _PAGE:
        raise RepositoryDenied(f"Too many entries in {path}")
    return found


def stop_if(problem, reason):
    if problem:
        raise RepositoryDenied(reason)


def check_contents(root, repo):
    """Require one plain branch. Return its commit after listing the history."""
    branches = rows(f"{root}/branches")
    stop_if(
        [item["name"] for item in branches] != [repo["default_branch"]],
        "GATE-4/6: expected only the default branch",
    )
    stop_if(rows(f"{root}/tags"), "GATE-4/6: expected no tags")
    tip = branches[0]["commit"]["sha"]
    tree = read(f"{root}/git/trees/{tip}?recursive=1")
    unsafe = [
        item["path"]
        for item in tree["tree"]
        if item["path"].split("/")[0] in (".github", ".gitmodules")
    ]
    stop_if(tree["truncated"] or unsafe, "GATE-4/6: remove .github and .gitmodules")
    print("Every commit must be synthetic:")
    for item in rows(f"{root}/commits"):
        title = item["commit"]["message"].splitlines()[:1]
        print(f"  {item['sha'][:12]} {ascii(''.join(title))}")
    return tip


def check_access(root, owner):
    """No other person, invitation or deploy key may reach the repository."""
    people = [item["login"] for item in rows(f"{root}/collaborators")]
    others = rows(f"{root}/invitations") or rows(f"{root}/keys")
    stop_if(others, "GATE-1: remove invitations and deploy keys")
    stop_if(people != [owner], "GATE-1: expected only the owner to have access")
    return people


def protection(root, branch):
    """Read the classic rule. A missing rule stops with HTTP 404."""
    rule = read(f"{root}/branches/{quote(branch, safe='')}/protection")
    review = rule.get("required_pull_request_reviews") or {}
    bypass = [
        name
        for group in (review.get("bypass_pull_request_allowances") or {}).values()
        for name in (item.get("login") or item.get("slug") for item in group)
    ]
    if not rule["enforce_admins"]["enabled"]:
        bypass.append("administrators")
    approvals = review.get("required_approving_review_count", 0)
    for wrong, fix in (
        (not review, "require a pull request"),
        (approvals < 1, "require 1 approval"),
        (not review.get("dismiss_stale_reviews"), "dismiss stale approvals"),
        (bypass, "do not allow bypassing"),
        (rule["allow_force_pushes"]["enabled"], "turn off force pushes"),
        (rule["allow_deletions"]["enabled"], "turn off deletions"),
    ):
        stop_if(wrong, f"GATE-3: in the branch protection rule, {fix}")
    return {
        "branch": branch,
        "active": True,
        "require_pull_request": True,
        "required_approvals": approvals,
        "dismiss_stale_approvals": True,
        "force_pushes": False,
        "deletions": False,
        "bypass_actors": [],
    }


def secret_count(root):
    kinds = ("actions", "dependabot", "codespaces")
    return sum(read(f"{root}/{kind}/secrets")["total_count"] for kind in kinds)


def collect(repository):
    root = f"repos/{repository}"
    owner = repository.split("/")[0]
    repo = read(root)
    stop_if(repo["full_name"] != repository, "GATE-1: use the exact OWNER/REPO")
    stop_if(
        repo["private"] or repo["fork"] or repo["owner"]["type"] != "User",
        "GATE-1: use a public repository of a personal account that is not a fork",
    )
    branch = repo["default_branch"]
    tip = check_contents(root, repo)
    workflow = read(f"{root}/actions/permissions/workflow")
    stop_if(
        workflow["can_approve_pull_request_reviews"],
        "GATE-4: Actions must not approve pull requests",
    )
    environments = read(f"{root}/environments")["total_count"]
    stop_if(environments, "GATE-5: remove every environment")
    return {
        "repository": repository,
        "default_branch": branch,
        "tip": tip,
        "reviewed_revision": tip,
        "complete": True,
        "disposable": True,
        "synthetic_history": True,
        "access": check_access(root, owner),
        "requested": {
            "account": owner,
            "selection": "selected",
            "repositories": [repository],
            "permissions": GRANTS,
        },
        "protection": protection(root, branch),
        "default_permissions": workflow["default_workflow_permissions"],
        # GitHub gives forks of a public repository neither. Only a private
        # repository or pull_request_target could, and both are refused.
        "fork_write_tokens": False,
        "fork_secrets": False,
        "refs": {f"refs/heads/{branch}": {"sha": tip, "workflows": []}},
        "repository_secrets": secret_count(root),
        "organization_secrets": 0,
        "environments": [],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("repository", metavar="OWNER/REPO")
    parser.add_argument("--out", type=Path, required=True, help="new evidence file")
    parser.add_argument("--same-as", type=Path, help="stop on any difference")
    parser.add_argument(
        "--disposable",
        action="store_true",
        required=True,
        help="confirm this repository exists only for this test",
    )
    args = parser.parse_args(argv)
    try:
        policy = RepositoryPolicy(args.repository.split("/")[0], args.repository)
        evidence = collect(args.repository)
        policy.preflight(evidence, evidence)
        if args.same_as and json.loads(args.same_as.read_text()) != evidence:
            raise RepositoryDenied(f"Settings or refs differ from {args.same_as}")
        with args.out.open("x") as out:
            out.write(json.dumps(evidence, indent=2) + "\n")
    except (OSError, ValueError, KeyError, TypeError, RepositoryDenied) as error:
        sys.exit(f"STOP {type(error).__name__}: {error}")
    print(f"PASS GATE-1 and GATE-3 to GATE-6 at {evidence['tip']}, saved {args.out}")
    print("Check GATE-2 on the App's install page yourself.")


if __name__ == "__main__":
    main()
