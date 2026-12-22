"""Record GATE-1 and GATE-3 to GATE-6 evidence with the owner's own GitHub login.

Reads settings through `gh api` and changes nothing. The Outpost App cannot
read most of them, and must not get the permission to.
"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

from outpost.adapters.git import protected_path
from outpost.adapters.github_live import GRANTS
from outpost.features.repositories import RepositoryDenied, RepositoryPolicy

_PAGE = 100
_STATUS = re.compile(r"\(HTTP (\d+)\)\s*$")


def read(path):
    """GET only. Report the path and HTTP status, never the reply."""
    command = ["gh", "api", "--method", "GET", "--hostname", "github.com", path]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        raise RepositoryDenied(f"Cannot read {path} (no answer)") from None
    if done.returncode:
        match = _STATUS.search(done.stderr)
        status = f"HTTP {match.group(1)}" if match else "no status"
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
    unsafe = [item["path"] for item in tree["tree"] if protected_path(item["path"])]
    stop_if(tree["truncated"] or unsafe, "GATE-4/6: remove .github and .gitmodules")
    commits = rows(f"{root}/commits")
    stop_if(not commits, "GATE-1: expected at least one commit")
    print("Every commit must be synthetic:")
    for item in commits:
        title = item["commit"]["message"].splitlines()[:1]
        print(f"  {item['sha'][:12]} {ascii(''.join(title))}")
    return tip


def check_access(root, owner):
    """No other person, invitation or deploy key may reach the repository."""
    people = [item["login"] for item in rows(f"{root}/collaborators")]
    invitations = rows(f"{root}/invitations")
    keys = rows(f"{root}/keys")
    stop_if(invitations, "GATE-1: remove invitations")
    stop_if(keys, "GATE-1: remove deploy keys")
    stop_if(people != [owner], "GATE-1: expected only the owner to have access")
    return people


def _admin_bypass(rule):
    admin = rule.get("enforce_admins")
    enabled = admin.get("enabled") if isinstance(admin, dict) else None
    if type(enabled) is not bool:
        raise RepositoryDenied("GATE-3: in the branch protection rule, cannot read enforce_admins")
    return [] if enabled else ["administrators"]


def _enabled(rule, key):
    setting = rule.get(key)
    enabled = setting.get("enabled") if isinstance(setting, dict) else None
    if type(enabled) is not bool:
        raise RepositoryDenied(f"GATE-3: in the branch protection rule, cannot read {key}")
    return enabled


def protection(root, branch):
    """Read the classic rule. A missing rule stops with HTTP 404."""
    rule = read(f"{root}/branches/{quote(branch, safe='')}/protection")
    found = rule.get("required_pull_request_reviews")
    if found is not None and not isinstance(found, dict):
        raise RepositoryDenied(
            "GATE-3: in the branch protection rule, cannot read required pull requests"
        )
    review = found or {}
    approvals = review.get("required_approving_review_count", 0)
    if type(approvals) is not int or approvals < 0:
        raise RepositoryDenied(
            "GATE-3: in the branch protection rule, cannot read required approvals"
        )
    allowances = review.get("bypass_pull_request_allowances") or {}
    if not isinstance(allowances, dict):
        raise RepositoryDenied(
            "GATE-3: in the branch protection rule, cannot read bypass allowances"
        )
    bypass = _admin_bypass(rule)
    for group in allowances.values():
        if not isinstance(group, list):
            raise RepositoryDenied(
                "GATE-3: in the branch protection rule, cannot read bypass allowances"
            )
        for item in group:
            if not isinstance(item, dict):
                raise RepositoryDenied(
                    "GATE-3: in the branch protection rule, cannot read bypass allowances"
                )
            name = item.get("login") or item.get("slug")
            if not isinstance(name, str) or not name:
                raise RepositoryDenied(
                    "GATE-3: in the branch protection rule, cannot read bypass allowances"
                )
            bypass.append(name)
    force = _enabled(rule, "allow_force_pushes")
    deletions = _enabled(rule, "allow_deletions")
    for wrong, fix in (
        (not review, "require a pull request"),
        (approvals < 1, "require 1 approval"),
        (review.get("dismiss_stale_reviews") is not True, "dismiss stale approvals"),
        (bypass, "do not allow bypassing"),
        (force, "turn off force pushes"),
        (deletions, "turn off deletions"),
    ):
        stop_if(wrong, f"GATE-3: in the branch protection rule, {fix}")
    return {
        "branch": branch,
        "active": True,
        "require_pull_request": bool(review),
        "required_approvals": approvals,
        "dismiss_stale_approvals": review.get("dismiss_stale_reviews") is True,
        "force_pushes": force,
        "deletions": deletions,
        "bypass_actors": bypass,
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
