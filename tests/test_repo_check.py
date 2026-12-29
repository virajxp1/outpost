"""The repository check through its command, on stand-ins for both views."""

import asyncio
import json
import re
import time
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from subprocess import TimeoutExpired
from time import monotonic
from typing import Any, cast
from unittest.mock import patch

import pytest
from support_live import BASE
from support_repo import (
    APP_ID,
    FOLDER,
    NUMBER,
    REPO,
    ROOT,
    SECRET,
    WORKFLOW,
    Sample,
    account,
    blob_id,
)
from typer.testing import CliRunner

from outpost.adapters.github_live import Rejected
from outpost.features import repo_check
from outpost.features.owner_check import FILE
from outpost.features.repo_check import Revision, check_change, ruleset
from outpost.surfaces.cli import app

OTHER = "c" * 40
PAGES = b"""on: workflow_dispatch
permissions: {}
jobs:
  deploy:
    runs-on: ubuntu-latest
    environment: github-pages
    permissions: {contents: read, pages: write, id-token: write}
"""
MAIN_ONLY = [{"id": 1, "name": "main", "type": "branch"}]


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    key = root / "app.pem"
    key.write_text(SECRET)
    key.chmod(0o600)
    configure(root)
    return root


def configure(root: Path, repository: str = REPO, **approvals: Any) -> None:
    settings: dict[str, Any] = {
        "repository": repository,
        "app_id": APP_ID,
        "installation_id": 17,
        "model": "a/b",
        "provider": "c",
        "input_price": 1,
        "output_price": 1,
        "daily_cents": 1,
        "repo_check": {"repository_id": NUMBER} | approvals,
    }
    if approvals.get("repository_id", 1) is None:
        del settings["repo_check"]
    (root / "live.json").write_text(json.dumps(settings))


def run(sample: Sample, root: Path, repository: str = REPO) -> tuple[int, str]:
    """Run the command. No run may show a secret or write anything but its result."""

    def others() -> dict[Path, bytes]:
        files = [path for path in root.iterdir() if path.stem != "repo-check"]
        return {path: path.read_bytes() for path in files}

    before = others()
    with sample.connected():
        done = CliRunner().invoke(
            app, ["repo", "check", repository, "--settings", str(root)]
        )
    assert SECRET not in done.output and "jwt" not in done.output
    assert others() == before
    saved = root / FILE
    if saved.exists() and repository == REPO:
        assert SECRET.encode() not in saved.read_bytes()
        outcome = json.loads(saved.read_bytes())["outcome"]
        assert outcome == ("refused" if done.exit_code else "ready")
        assert ("accepts this check until" in done.output) is (outcome == "ready")
    # Every other App call is a GET. The stand-in refuses any other owner call.
    writes = [call[1:] for call in sample.app_calls if call[1] != "GET"]
    assert writes in (
        [],
        [("POST", "/app/installations/17/access_tokens")],
        [
            ("POST", "/app/installations/17/access_tokens"),
            ("DELETE", "/installation/token"),
        ],
        # A revocation without an answer is asked for again.
        [
            ("POST", "/app/installations/17/access_tokens"),
            *[("DELETE", "/installation/token")] * 4,
        ],
    )
    return done.exit_code, done.output


def refused(sample: Sample, root: Path, repository: str = REPO) -> list[str]:
    """Return each fault as `[rule] text` with its fix."""
    code, output = run(sample, root, repository)
    assert code == 1 and output.startswith("REFUSED"), output
    faults = re.split(r"\n\n(?=\d+\. \[)", output.split("\n\nFor you")[0])[1:]
    assert faults and all("\n   Fix: " in fault for fault in faults)
    return [fault.split(". ", 1)[1] for fault in faults]


# RCHECK-1, RCHECK-2, CLI-17
def test_ready_twice(folder: Path) -> None:
    first, second = Sample(), Sample()
    code, output = run(first, folder)
    assert code == 0, output
    said, until = output.split("\nThe core accepts this check until ")
    assert said == (
        f"READY {REPO} at main {BASE}\n\nFor you to judge:\n"
        "- People with access: tester\n"
    )
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d UTC\.\n", until)
    again = run(second, folder)
    assert (again[0], again[1].split("\nThe core")[0]) == (code, said)
    assert first.app_calls[-1][1:] == ("DELETE", "/installation/token")


# RCHECK-14
def test_only_the_cores_repository_is_saved(folder: Path) -> None:
    run(Sample(), folder)
    before = (folder / FILE).read_bytes()
    code, output = run(Sample(), folder, "tester/other")
    assert code == 1 and "accepts" not in output
    assert (folder / FILE).read_bytes() == before


# RCHECK-14
def test_unconfirmed_repository_drops_the_saved_pass(folder: Path) -> None:
    run(Sample(), folder)
    configure(folder, repository_id=None)
    assert run(Sample(), folder)[0] == 1 and not (folder / FILE).exists()


Change = Callable[[Sample], None]


def owner(path: str, **fields: Any) -> Change:
    return lambda sample: sample.owner[f"{ROOT}{path}"].update(fields)


def app_sees(path: str, **fields: Any) -> Change:
    return lambda sample: sample.app[f"{ROOT}{path}"].update(fields)


def replace(path: str, reply: Any) -> Change:
    return lambda sample: sample.owner.update({f"{ROOT}{path}": reply})


def installed(**fields: Any) -> Change:
    return lambda sample: sample.installation.update(fields)


def permissions(**fields: Any) -> Change:
    return lambda sample: sample.installation["permissions"].update(fields)


def rules(number: int, *kinds: str) -> Change:
    return app_sees(f"/rulesets/{number}", rules=[{"type": kind} for kind in kinds])


def names(include: list[str], exclude: list[str]) -> Any:
    return {"ref_name": {"include": include, "exclude": exclude}}


def actors(number: int, *extra: Any) -> Change:
    admin = {"actor_type": "RepositoryRole", "actor_id": 5, "bypass_mode": "exempt"}
    return owner(f"/rulesets/{number}", bypass_actors=[admin, *extra])


def suite(app: Any) -> Any:
    return {"total_count": 1, "check_suites": [{"app": app}]}


def update_rule(parameters: Any) -> Change:
    def change(sample: Sample) -> None:
        found = sample.app[f"{ROOT}/rulesets/1"]["rules"]
        found[-1] = {"type": "update", "parameters": parameters}

    return change


def drop(view: str, path: str, key: str) -> Change:
    def change(sample: Sample) -> None:
        del getattr(sample, view)[f"{ROOT}{path}"][key]

    return change


INCLUDE, EXCLUDE = ["~ALL"], ["refs/heads/outpost/*"]
RENDER = {"id": 9, "slug": "render"}
SUITES = f"/commits/{BASE}/check-suites"
STATUSES = f"/commits/{BASE}/statuses"
UPDATE = "It lacks the update rule"

# Each change alone must refuse, name its rule and say nothing else.
FAULTS: dict[str, tuple[Change, str, str]] = {
    "private": (owner("", private=True, visibility="private"), "A0", "not public"),
    "private-flag": (owner("", private=True), "A0", "not public"),
    "internal": (owner("", visibility="internal"), "A0", "not public"),
    "archived": (owner("", archived=True), "A0", "archived"),
    "disabled": (owner("", disabled=True), "A0", "disabled"),
    "fork": (owner("", fork=True), "A0", "fork"),
    "renamed": (owner("", full_name="tester/new"), "A0", "another name"),
    "organization": (
        owner("", owner=account(kind="Organization")),
        "A0",
        "personal account",
    ),
    "login": (
        lambda s: s.owner.update(user=account("other", 8)),
        "A0",
        "login does not own",
    ),
    "app-repository": (app_sees("", id=5), "A1", "different repositories"),
    "no-branch-ruleset": (
        lambda s: s.app[f"{ROOT}/rulesets"].pop(0),
        "A1",
        "Ruleset outpost-branches is missing",
    ),
    "no-tag-ruleset": (
        lambda s: s.app[f"{ROOT}/rulesets"].pop(1),
        "A1",
        "Ruleset outpost-tags is missing",
    ),
    "two-rulesets": (
        lambda s: s.app[f"{ROOT}/rulesets"].append(
            {"id": 3, "name": "outpost-tags", "target": "tag", "enforcement": "active"}
        ),
        "A1",
        "Two rulesets are named outpost-tags",
    ),
    "evaluate": (app_sees("/rulesets/1", enforcement="evaluate"), "A1", "not active"),
    "disabled-tags": (
        app_sees("/rulesets/2", enforcement="disabled"),
        "A1",
        "not active",
    ),
    "target": (app_sees("/rulesets/2", target="branch"), "A1", "not target tag"),
    "include": (
        app_sees("/rulesets/1", conditions=names(["~DEFAULT_BRANCH"], EXCLUDE)),
        "A1",
        "covers other names",
    ),
    "exclude": (
        app_sees("/rulesets/1", conditions=names(INCLUDE, [*EXCLUDE, "refs/heads/x"])),
        "A1",
        "covers other names",
    ),
    "tag-exclude": (
        app_sees("/rulesets/2", conditions=names(INCLUDE, ["refs/tags/v*"])),
        "A1",
        "covers other names",
    ),
    "no-creation": (
        rules(1, "update", "deletion", "non_fast_forward"),
        "A1",
        "lacks the creation rule",
    ),
    "no-update": (rules(1, "creation", "deletion", "non_fast_forward"), "A1", UPDATE),
    "no-deletion": (
        rules(1, "creation", "update", "non_fast_forward"),
        "A1",
        "lacks the deletion rule",
    ),
    "force": (
        rules(1, "creation", "update", "deletion"),
        "A1",
        "lacks the non_fast_forward rule",
    ),
    "tag-update": (rules(2, "creation", "deletion"), "A1", UPDATE),
    "fetch-and-merge": (
        update_rule({"update_allows_fetch_and_merge": True}),
        "A1",
        "may allow fetch and merge",
    ),
    "fetch-unknown": (update_rule({}), "A1", "may allow fetch and merge"),
    "app-bypass": (
        app_sees("/rulesets/1", current_user_can_bypass="always"),
        "A1",
        "outpost-branches: The App can bypass it",
    ),
    "app-pull-bypass": (
        app_sees("/rulesets/1", current_user_can_bypass="pull_requests_only"),
        "A1",
        "The App can bypass it",
    ),
    "app-exempt": (
        app_sees("/rulesets/2", current_user_can_bypass="exempt"),
        "A1",
        "outpost-tags: The App can bypass it",
    ),
    "bypass-hidden": (
        drop("app", "/rulesets/1", "current_user_can_bypass"),
        "A1",
        "does not say whether the App can bypass",
    ),
    "owner-sees-no-ruleset": (
        lambda s: s.owner[f"{ROOT}/rulesets"].pop(0),
        "A1",
        "login does not see ruleset outpost-branches",
    ),
    "swapped-ruleset": (app_sees("/rulesets/1", id=8), "A1", "another ruleset"),
    "nameless-app": (
        actors(
            1, {"actor_type": "Integration", "actor_id": None, "bypass_mode": "exempt"}
        ),
        "A1",
        "exempts the wrong actors",
    ),
    "bypass-list-hidden": (
        drop("owner", "/rulesets/2", "bypass_actors"),
        "A1",
        "hides the bypass list of ruleset outpost-tags",
    ),
    "app-listed": (
        actors(
            1,
            {
                "actor_type": "Integration",
                "actor_id": APP_ID,
                "bypass_mode": "exempt",
            },
        ),
        "A1",
        "exempts the wrong actors",
    ),
    "write-role": (
        actors(
            2,
            {"actor_type": "RepositoryRole", "actor_id": 4, "bypass_mode": "exempt"},
        ),
        "A1",
        "exempts the wrong actors",
    ),
    "bot-always": (
        actors(
            1, {"actor_type": "Integration", "actor_id": 9, "bypass_mode": "always"}
        ),
        "A1",
        "exempts the wrong actors",
    ),
    "deploy-key": (
        actors(
            1, {"actor_type": "DeployKey", "actor_id": None, "bypass_mode": "exempt"}
        ),
        "A1",
        "exempts the wrong actors",
    ),
    "no-admin": (
        owner("/rulesets/1", bypass_actors=[]),
        "A1",
        "exempts the wrong actors",
    ),
    "blocked": (
        lambda s: s.app[f"{ROOT}/rules/branches/outpost/1"].append(
            {"type": "creation", "ruleset_id": 9}
        ),
        "A1",
        "Ruleset 9 also covers outpost/1",
    ),
    "other-app": (installed(app_id=99), "A1", "another App or account"),
    "other-account": (
        installed(account=account(number=8)),
        "A1",
        "another App or account",
    ),
    "suspended": (installed(suspended_at="2026-01-01"), "A1", "suspended"),
    "all-repositories": (installed(repository_selection="all"), "A1", "all of your"),
    "extra-permission": (
        permissions(administration="read"),
        "A1",
        "too much: administration",
    ),
    "wider-permission": (permissions(checks="write"), "A1", "too much: checks"),
    "narrow-permission": (permissions(contents="read"), "A1", "missing: contents"),
    "missing-permission": (
        lambda s: s.installation["permissions"].pop("deployments"),
        "A1",
        "missing: deployments",
    ),
    "actions-secret": (
        replace(
            "/actions/secrets", {"total_count": 1, "secrets": [{"name": "API_KEY"}]}
        ),
        "A2",
        "Repository-level actions secrets: API_KEY",
    ),
    "dependabot-secret": (
        replace(
            "/dependabot/secrets", {"total_count": 1, "secrets": [{"name": "API_KEY"}]}
        ),
        "A2",
        "dependabot secrets",
    ),
    "codespaces-secret": (
        replace(
            "/codespaces/secrets", {"total_count": 1, "secrets": [{"name": "API_KEY"}]}
        ),
        "A2",
        "codespaces secrets",
    ),
    "environment-open": (
        lambda s: s.environment("prod", None, 1),
        "A2",
        "Environment prod holds secrets",
    ),
    "environment-tag": (
        lambda s: s.environment(
            "prod", [*MAIN_ONLY, {"id": 2, "name": "v1", "type": "tag"}], 1
        ),
        "A2",
        "Environment prod holds secrets",
    ),
    "environment-tag-main": (
        lambda s: s.environment("prod", [{"id": 1, "name": "main", "type": "tag"}], 1),
        "A2",
        "Environment prod holds secrets",
    ),
    "environment-other": (
        lambda s: s.environment(
            "prod", [{"id": 1, "name": "outpost/*", "type": "branch"}], 1
        ),
        "A2",
        "Environment prod holds secrets",
    ),
    "workflow": (
        lambda s: s.commit(
            BASE, {"ci.yml": WORKFLOW.replace(b"ubuntu-latest", b"self-hosted")}
        ),
        "A2",
        f"{FOLDER}/ci.yml line 5, job build on main: unsafe runner",
    ),
    "null-filter": (
        lambda s: s.commit(
            BASE,
            {
                "ci.yml": WORKFLOW.replace(
                    b"[push, pull_request]", b"{push: {tags: [null]}}"
                )
            },
        ),
        "A2",
        "unsafe trigger",
    ),
    "runner": (
        replace(
            "/actions/runners",
            {"total_count": 1, "runners": [{"id": 1, "name": "ubuntu-latest"}]},
        ),
        "A4",
        "self-hosted runner",
    ),
    "check-app": (replace(SUITES, suite(RENDER)), "A4", "render acts on"),
    "check-nameless": (replace(SUITES, suite(None)), "A4", "names no app"),
    "status-bot": (
        replace(STATUSES, [{"creator": account("vercel[bot]", 9, "Bot")}]),
        "A4",
        "vercel acts on",
    ),
    "status-person": (replace(STATUSES, [{"creator": account()}]), "A4", "@tester"),
    "status-nameless": (replace(STATUSES, [{"creator": None}]), "A4", "no creator"),
    "deployment-app": (
        replace(
            "/deployments",
            [{"id": 1, "creator": account(), "performed_via_github_app": RENDER}],
        ),
        "A4",
        "render acts on",
    ),
    "deployment-person": (
        replace("/deployments", [{"id": 1, "creator": account()}]),
        "A4",
        "@tester acts on",
    ),
}


# RCHECK-3 to RCHECK-8
@pytest.mark.parametrize("name", FAULTS)
def test_each_fault_refuses(folder: Path, name: str) -> None:
    change, rule, text = FAULTS[name]
    first, second = Sample(), Sample()
    change(first)
    change(second)
    faults = refused(first, folder)
    assert len(faults) == 1, faults
    assert faults[0].startswith(f"[{rule}] ") and text in faults[0].split("\n")[0]
    assert refused(second, folder) == faults


# RCHECK-1
def test_names_every_failed_rule(folder: Path) -> None:
    sample = Sample()
    for name in ("fork", "no-tag-ruleset", "actions-secret", "runner", "check-app"):
        FAULTS[name][0](sample)
    assert [fault[:4] for fault in refused(sample, folder)] == [
        "[A0]",
        "[A1]",
        "[A2]",
        "[A4]",
        "[A4]",
    ]


OWNER_PATHS = [path for path in Sample().owner if "/rulesets/" not in path]


# RCHECK-9
@pytest.mark.parametrize("reply", ["missing", "empty", "text"])
@pytest.mark.parametrize("path", OWNER_PATHS)
def test_unreadable_owner_answer_refuses(folder: Path, path: str, reply: str) -> None:
    sample = Sample(check_schema=False)
    if reply == "missing":
        del sample.owner[path]
    else:
        sample.owner[path] = {} if reply == "empty" else SECRET
    faults = refused(sample, folder)
    assert any("Cannot read" in fault for fault in faults)


APP_PATHS = list(Sample().app)


# RCHECK-9
@pytest.mark.parametrize("reply", ["missing", "empty", "text"])
@pytest.mark.parametrize("path", APP_PATHS)
def test_unreadable_app_answer_refuses(folder: Path, path: str, reply: str) -> None:
    sample = Sample(check_schema=False)
    if reply == "missing":
        del sample.app[path]
    else:
        sample.app[path] = {} if reply == "empty" else SECRET
    (fault,) = refused(sample, folder)
    assert fault.startswith("[A1] Cannot read") and "new design" in fault


# RCHECK-9
@pytest.mark.parametrize(
    "path",
    ["/environments", "/actions/secrets", "/actions/runners", SUITES],
)
def test_short_list_refuses(folder: Path, path: str) -> None:
    sample = Sample()
    sample.owner[f"{ROOT}{path}"]["total_count"] = 1
    (fault,) = refused(sample, folder)
    assert "incomplete list" in fault


# RCHECK-9
def test_reads_past_the_first_page(folder: Path) -> None:
    sample = Sample()
    people = [account(f"p{n:03}", n) for n in range(150)]
    sample.owner[f"{ROOT}/collaborators"] = people
    assert "p149" in run(sample, folder)[1]
    sample.owner[f"{ROOT}/collaborators"] = people * 4
    (fault,) = refused(Sample(owner=sample.owner), folder)
    assert "500 entries or more" in fault


# RCHECK-9
def test_longer_list_than_stated_refuses(folder: Path) -> None:
    sample = Sample()
    names = [{"name": f"K{n}"} for n in range(100)]
    sample.owner[f"{ROOT}/actions/secrets"] = {"total_count": 99, "secrets": names}
    (fault,) = refused(sample, folder)
    assert "incomplete list" in fault


# RCHECK-9
def test_default_branch_must_be_listed(folder: Path) -> None:
    sample = Sample()
    sample.owner[f"{ROOT}/branches"][0]["name"] = "other"
    first, second = refused(sample, folder)
    assert "does not list the default branch" in first and "Not checked" in second


# RCHECK-6
def test_too_many_files_refuse(folder: Path) -> None:
    sample = Sample(files={f"{n}.yml": WORKFLOW for n in range(101)})
    (fault,) = refused(sample, folder)
    assert "over 100 files" in fault
    assert not any("/git/blobs/" in call for call in sample.owner_calls)


# RCHECK-6
def test_same_folder_twice_refuses(folder: Path) -> None:
    sample = Sample()
    rows = sample.owner[f"{ROOT}/git/trees/{BASE}"]["tree"]
    rows.append(sample.folder(".github", "0" * 40))
    assert "is not a folder" in refused(sample, folder)[0]


def cut_blob(sample: Sample) -> None:
    blob = sample.owner[f"{ROOT}/git/blobs/{blob_id(WORKFLOW)}"]
    blob["content"] = ""


def lose_blob(sample: Sample) -> None:
    del sample.owner[f"{ROOT}/git/blobs/{blob_id(WORKFLOW)}"]


def tree_change(depth: int, **fields: Any) -> Change:
    def change(sample: Sample) -> None:
        sha = BASE
        for _ in range(depth):
            sha = sample.owner[f"{ROOT}/git/trees/{sha}"]["tree"][0]["sha"]
        sample.owner[f"{ROOT}/git/trees/{sha}"].update(fields)

    return change


def entry_change(depth: int, **fields: Any) -> Change:
    def change(sample: Sample) -> None:
        sha = BASE
        for _ in range(depth):
            sha = sample.owner[f"{ROOT}/git/trees/{sha}"]["tree"][0]["sha"]
        sample.owner[f"{ROOT}/git/trees/{sha}"]["tree"][0].update(fields)

    return change


# RCHECK-6: an empty or partial set of files would look safe.
@pytest.mark.parametrize(
    "change",
    [
        cut_blob,
        tree_change(0, truncated=True),
        tree_change(1, truncated=True),
        tree_change(2, truncated=True),
        tree_change(2, sha="0" * 40),
        entry_change(0, type="blob"),
        entry_change(1, type="commit"),
        entry_change(2, mode="120000"),
        entry_change(2, type="tree"),
        entry_change(2, size=3 * 1024 * 1024),
        lose_blob,
    ],
)
def test_partial_workflows_refuse(folder: Path, change: Change) -> None:
    sample = Sample()
    change(sample)
    rules = [fault[:4] for fault in refused(sample, folder)]
    assert rules == ["[A2]"]


# RCHECK-6
def test_no_workflows_is_safe(folder: Path) -> None:
    sample = Sample()
    sample.tree(BASE, [])
    assert run(sample, folder)[0] == 0


# RCHECK-3
def test_settings_must_name_the_repository(folder: Path) -> None:
    sample = Sample()
    (fault,) = refused(sample, folder, "tester/other")
    assert "do not list" in fault
    configure(folder, repository_id=None)
    (fault,) = refused(Sample(), folder)
    assert f"numeric ID, {NUMBER}" in fault and "repo_check.repository_id" in fault
    configure(folder, repository_id=5)
    (again,) = refused(Sample(), folder)
    assert again == fault
    assert not sample.owner_calls and not sample.app_calls


# RCHECK-3
@pytest.mark.parametrize("name", ["virajxp1/outpost", "VirajXP1/Outpost"])
def test_outpost_is_refused_without_contact(folder: Path, name: str) -> None:
    sample = Sample()
    (fault,) = refused(sample, folder, name)
    assert fault.startswith("[A0]")
    assert not sample.owner_calls and not sample.app_calls


# RCHECK-4
def test_fix_holds_the_exact_ruleset(folder: Path) -> None:
    sample = Sample()
    sample.app[f"{ROOT}/rulesets"].pop(0)
    sample.app[f"{ROOT}/rulesets/2"]["enforcement"] = "disabled"
    create, change = refused(sample, folder)
    assert f"gh api --method POST repos/{REPO}/rulesets --input - <<'JSON'" in create
    assert f"gh api --method PUT repos/{REPO}/rulesets/2 --input - <<" in change
    for text, name in ((create, "outpost-branches"), (change, "outpost-tags")):
        printed = json.loads(text.split("<<'JSON'\n")[1].split("\nJSON")[0])
        assert printed == ruleset(name)
        # The check accepts what it tells the owner to create.
        fixed = Sample()
        number = 1 if name == "outpost-branches" else 2
        actors = printed.pop("bypass_actors")
        fixed.app[f"{ROOT}/rulesets/{number}"].update(printed)
        fixed.owner[f"{ROOT}/rulesets/{number}"]["bypass_actors"] = actors
        assert run(fixed, folder)[0] == 0


# RCHECK-4
def test_update_rule_without_parameters(folder: Path) -> None:
    sample = Sample()
    rules(1, "creation", "update", "deletion", "non_fast_forward")(sample)
    assert run(sample, folder)[0] == 0


# RCHECK-4
def test_exempt_bot_is_allowed(folder: Path) -> None:
    sample = Sample()
    bot = {"actor_type": "Integration", "actor_id": 9, "bypass_mode": "exempt"}
    actors(1, bot)(sample)
    code, output = run(sample, folder)
    assert code == 0
    # Nothing else shows the owner who else may update the default branch.
    link = f"https://github.com/{REPO}/rules/1"
    assert f"- Apps exempt from ruleset outpost-branches: 1. See {link}\n" in output


# RCHECK-5: neither view stands in for the other.
def test_views_stay_separate(folder: Path) -> None:
    sample = Sample()
    for number in (1, 2):
        rule = sample.owner[f"{ROOT}/rulesets/{number}"]
        rule |= {"current_user_can_bypass": "never", "enforcement": "disabled"}
        app_rule = sample.app[f"{ROOT}/rulesets/{number}"]
        app_rule |= {"current_user_can_bypass": "exempt"}
    faults = refused(sample, folder)
    assert len(faults) == 2 and all("The App can bypass it" in f for f in faults)
    assert all(token == "jwt" or token == SECRET for token, _, _ in sample.app_calls)
    app_paths = {path.split("?")[0] for _, _, path in sample.app_calls}
    for settings in (
        "secrets",
        "environments",
        "runners",
        "hooks",
        "collaborators",
        "keys",
    ):
        assert not any(settings in path for path in app_paths)


# RCHECK-5: as an App with Metadata read received them in the live sandbox run.
def test_app_view_has_the_live_shape(folder: Path) -> None:
    sample = Sample()
    for number in (1, 2):
        rule = sample.app[f"{ROOT}/rulesets/{number}"]
        assert "bypass_actors" not in rule
        assert rule["current_user_can_bypass"] == "never"
        assert rule["conditions"] and rule["rules"]
    assert run(sample, folder)[0] == 0


# RCHECK-5
@pytest.mark.parametrize(
    "issued",
    [
        {"permissions": {"metadata": "read", "contents": "read"}},
        {"permissions": {"metadata": "write"}},
        {"repositories": [{"id": 5}]},
        {"repositories": [{"id": NUMBER}, {"id": 5}]},
        {"repositories": None},
    ],
)
def test_wider_token_is_revoked_unused(folder: Path, issued: Any) -> None:
    sample = Sample()
    sample.issued |= issued
    (fault,) = refused(sample, folder)
    assert "token with other access" in fault
    assert [call[1] for call in sample.app_calls][-2:] == ["POST", "DELETE"]


# RCHECK-5
def test_unrevoked_token_refuses(folder: Path) -> None:
    sample = Sample()
    sample.failures["DELETE /installation/token"] = OSError("lost")
    (fault,) = refused(sample, folder)
    assert "GitHub token not revoked. Uninstall the App" in fault


# RCHECK-9
def test_system_error_is_not_quoted(folder: Path) -> None:
    sample = Sample()
    sample.failures["GET /app/installations/17"] = OSError(5, SECRET)
    (fault,) = refused(sample, folder)
    assert "no answer" in fault


# RCHECK-4
def test_default_branch_under_outpost(folder: Path) -> None:
    sample = Sample()
    sample.owner[ROOT]["default_branch"] = "Outpost/main"
    sample.owner[f"{ROOT}/branches"][0]["name"] = "Outpost/main"
    (fault,) = refused(sample, folder)
    assert "one that Outpost may write to" in fault


# RCHECK-7
def test_manual_pages_warning(folder: Path) -> None:
    def sample(data: bytes = PAGES) -> Sample:
        made = Sample(files={"pages.yml": data})
        made.environment("github-pages", MAIN_ONLY, 0)
        return made

    (fault,) = refused(sample(), folder)
    digest = sha256(PAGES).hexdigest()
    path = f"{FOLDER}/pages.yml"
    assert (
        "extra permissions" in fault
        and f'add "{digest}" to the list repo_check.accepted_workflows "{path}"'
        in fault
    )
    configure(folder, accepted_workflows={path: [digest]})
    assert run(sample(), folder)[0] == 0
    # A changed file asks again.
    (fault,) = refused(sample(PAGES + b"# new\n"), folder)
    assert "You accepted another version" in fault


# RCHECK-7
def test_acceptance_covers_only_the_warning(folder: Path) -> None:
    path = f"{FOLDER}/pages.yml"
    for data in (
        PAGES.replace(b"ubuntu-latest", b"custom"),
        PAGES.replace(b"workflow_dispatch", b"[workflow_dispatch, push]"),
        PAGES + b"    env: {K: '${{ secrets.K }}'}\n",
    ):
        configure(folder, accepted_workflows={path: [sha256(data).hexdigest()]})
        assert refused(Sample(files={"pages.yml": data}), folder)
    # The environment is open to every branch, so its approval does not count.
    configure(folder, accepted_workflows={path: [sha256(PAGES).hexdigest()]})
    open_pages = Sample(files={"pages.yml": PAGES})
    open_pages.environment("github-pages", None, 0)
    (fault,) = refused(open_pages, folder)
    assert "unsafe environment" in fault


# RCHECK-7
def test_manual_secret_in_limited_environment(folder: Path) -> None:
    data = PAGES.replace(b", pages: write, id-token: write", b"")
    data += b"    env: {K: '${{ secrets.K }}'}\n"
    sample = Sample(files={"pages.yml": data})
    sample.environment("github-pages", MAIN_ONLY, 1)
    assert run(sample, folder)[0] == 0


def by_hand(sample: Sample, *, release: bool = False) -> None:
    """Put a job with one environment on main, on two branches and at a tag."""
    data = PAGES.replace(b", pages: write, id-token: write", b"")
    data += b"    env: {K: '${{ secrets.K }}'}\n"
    if release:
        data = data.replace(b"workflow_dispatch", b"release")
    sample.commit(BASE, {"pages.yml": data})
    add_branch(sample, "a", OTHER, {"pages.yml": data})
    add_branch(sample, "b", "d" * 40, {"pages.yml": data + b"#"})
    if not release:
        add_tag(sample, "v1", "e" * 40, {"pages.yml": data})


# RCHECK-9: an environment that could not be read is not an open one.
@pytest.mark.parametrize("path", ["", "/github-pages/deployment-branch-policies"])
def test_unread_environment_accuses_no_workflow(folder: Path, path: str) -> None:
    def limited() -> Sample:
        made = Sample()
        made.environment("github-pages", MAIN_ONLY, 1)
        by_hand(made)
        return made

    assert run(limited(), folder)[0] == 0
    sample = limited()
    del sample.owner[f"{ROOT}/environments{path}"]
    # A fault that no environment can change still shows.
    add_branch(sample, "wide", "f" * 40, {"ci.yml": WIDE})
    first, second = refused(sample, folder)
    assert "Cannot read " in first and "elete" not in first
    assert " on branch wide: " in second


# RCHECK-12
def test_open_environment_is_the_first_fix(folder: Path) -> None:
    sample = Sample()
    sample.environment("github-pages", None, 0)
    by_hand(sample)
    faults = refused(sample, folder)
    assert len(faults) == 6
    for fault in faults:
        assert 'Fix: Limit the environment "github-pages" to the default' in fault


# RCHECK-7: that limit would stop a release.
def test_release_job_is_not_told_to_limit_its_environment(folder: Path) -> None:
    sample = Sample()
    by_hand(sample, release=True)
    assert all("Limit the environment" not in f for f in refused(sample, folder))


# RCHECK-8
def test_confirmed_apps(folder: Path) -> None:
    sample = Sample()
    actions = {"id": 15368, "slug": "github-actions"}
    ours = {"id": APP_ID, "slug": "my-outpost"}
    sample.owner[f"{ROOT}{SUITES}"] = {
        "total_count": 2,
        "check_suites": [{"app": RENDER}, {"app": actions}],
    }
    sample.owner[f"{ROOT}/deployments"] = [
        {"id": 1, "creator": account(), "performed_via_github_app": ours}
    ]
    (fault,) = refused(sample, folder)
    assert '"render" to "builds-off" or "no-secrets"' in fault
    configure(folder, confirmed_apps={"render": "builds-off"})
    assert run(Sample(owner=sample.owner), folder)[0] == 0


# RCHECK-8
def test_apps_on_pull_requests(folder: Path) -> None:
    sample = Sample()
    sample.owner[f"{ROOT}/pulls"] = [{"head": {"sha": OTHER}}]
    root = f"{ROOT}/commits/{OTHER}"
    sample.owner[f"{root}/check-suites"] = suite(RENDER)
    sample.owner[f"{root}/statuses"] = []
    (fault,) = refused(sample, folder)
    assert "render acts on" in fault


# RCHECK-9
def test_unreadable_answers_get_a_fix_that_works(folder: Path) -> None:
    login = "Check your GitHub login"

    def only(sample: Sample) -> str:
        (fault,) = refused(sample, folder)
        assert login not in fault
        return fault

    nameless = Sample()
    nameless.owner[f"{ROOT}/deployments"] = [{"id": 12, "creator": None}]
    assert f"--method DELETE repos/{REPO}/deployments/12" in only(nameless)
    status = Sample()
    status.owner[f"{ROOT}{STATUSES}"] = [{"creator": None}]
    assert "no longer among the last ten" in only(status)
    many = Sample()
    many.owner[f"{ROOT}{STATUSES}"] = [{"creator": account("a[bot]", 9, "Bot")}] * 500
    assert "no longer among the last ten" in only(many)
    hooks = Sample()
    hooks.owner[f"{ROOT}/hooks"] = [{"id": n, "active": True} for n in range(500)]
    assert "until fewer than 500 remain" in only(hooks)
    twice = Sample()
    FAULTS["two-rulesets"][0](twice)
    assert f"https://github.com/{REPO}/rules" in only(twice)
    # A read that may work next time still points at the login.
    lost = Sample()
    del lost.owner[f"{ROOT}/hooks"]
    assert login in refused(lost, folder)[0]


def add_branch(sample: Sample, name: str, sha: str, files: dict[str, bytes]) -> None:
    sample.owner[f"{ROOT}/branches"].append(
        {"name": name, "commit": {"sha": sha}, "protected": False}
    )
    sample.commit(sha, files)


WIDE = WORKFLOW.replace(b"contents: read", b"contents: write")


# RCHECK-12
def test_unsafe_workflow_on_another_branch(folder: Path) -> None:
    sample = Sample()
    add_branch(sample, "old", OTHER, {"ci.yml": WIDE})
    add_branch(sample, "older", "d" * 40, {"ci.yml": WIDE})
    add_branch(sample, "same", "e" * 40, {"ci.yml": WORKFLOW})
    (fault,) = refused(sample, folder)
    assert fault.startswith(
        f"[A2] {FOLDER}/ci.yml line 2, job build on branches old, older: "
        "unsafe permissions."
    )
    assert "Fix: Delete each named branch or correct the file there." in fault
    assert "Set permissions to {}" in fault


# RCHECK-12
def test_default_and_branch_are_both_named(folder: Path) -> None:
    sample = Sample(files={"ci.yml": WIDE})
    add_branch(sample, "same", OTHER, {"ci.yml": WIDE})
    add_branch(sample, "old", "d" * 40, {"ci.yml": WIDE + b"# old\n"})
    first, *others = refused(sample, folder)
    assert " on main: " in first and len(others) == 2
    assert " on branch old: " in others[0] and " on branch same: " in others[1]


# RCHECK-7, RCHECK-12
def test_accepted_file_counts_on_every_branch(folder: Path) -> None:
    path = f"{FOLDER}/pages.yml"
    configure(folder, accepted_workflows={path: [sha256(PAGES).hexdigest()]})

    def sample(data: bytes) -> Sample:
        made = Sample()
        made.environment("github-pages", MAIN_ONLY, 0)
        add_branch(made, "pages", OTHER, {"ci.yml": WORKFLOW, "pages.yml": data})
        return made

    assert run(sample(PAGES), folder)[0] == 0
    (fault,) = refused(sample(PAGES + b"# new\n"), folder)
    assert " on branch pages: " in fault and "Delete each named branch" in fault
    # Both versions can be accepted, so an update on a branch need not block.
    both = [sha256(data).hexdigest() for data in (PAGES, PAGES + b"# new\n")]
    assert f'add "{both[1]}"' in fault
    configure(folder, accepted_workflows={path: both})
    assert run(sample(PAGES + b"# new\n"), folder)[0] == 0


# RCHECK-12
def test_broken_branch_is_named(folder: Path) -> None:
    sample = Sample()
    add_branch(sample, "old", OTHER, {"ci.yml": WORKFLOW})
    sample.owner[f"{ROOT}/git/trees/{OTHER}"]["tree"][0]["type"] = "blob"
    add_branch(sample, "wide", "d" * 40, {"ci.yml": WIDE})
    first, second = refused(sample, folder)
    assert first.startswith("[A2] Branch old: ") and "is not a folder" in first
    assert "delete the branch" in first and "GitHub login" not in first
    assert " on branch wide: " in second


# RCHECK-6
def test_shared_files_are_read_once(folder: Path) -> None:
    sample = Sample()
    for number in range(9):
        add_branch(sample, f"b{number}", str(number) * 40, {"ci.yml": WORKFLOW})
    answer = sample.answer

    def slow(replies: dict[str, Any], target: str) -> Any:
        if "/git/" in target:
            time.sleep(0.01)  # Let every thread ask before the first answer.
        return answer(replies, target)

    with patch.object(sample, "answer", slow):
        assert run(sample, folder)[0] == 0
    objects = [call for call in sample.owner_calls if "/git/" in call]
    assert len(objects) == len(set(objects))


# RCHECK-6
def test_repository_with_sha256_ids(folder: Path) -> None:
    sample = Sample()
    blob = sample.owner.pop(f"{ROOT}/git/blobs/{blob_id(WORKFLOW)}")
    name = sha256(b"blob %d\0" % len(WORKFLOW) + WORKFLOW).hexdigest()
    sample.owner[f"{ROOT}/git/blobs/{name}"] = blob | {"sha": name}
    for path, tree in sample.owner.items():
        if "/git/trees/" in path and tree["tree"][0]["path"] == "ci.yml":
            tree["tree"][0]["sha"] = name
    assert run(sample, folder)[0] == 0
    blob = sample.owner[f"{ROOT}/git/blobs/{name}"]
    blob["content"] = ""
    again = Sample()
    again.owner = sample.owner
    assert "incomplete" in refused(again, folder)[0]


# RCHECK-7
def test_acceptance_says_who_can_start_it(folder: Path) -> None:
    stolen = "A stolen Outpost token could also start this job."
    for event, shown in (
        (b"workflow_dispatch", False),
        (b"repository_dispatch", True),
    ):
        sample = Sample(files={"p.yml": PAGES.replace(b"workflow_dispatch", event)})
        sample.environment("github-pages", MAIN_ONLY, 0)
        (fault,) = refused(sample, folder)
        assert (stolen in fault) == shown


# RCHECK-7
def test_tag_environment_advice_keeps_releases(folder: Path) -> None:
    tags = [{"id": 1, "name": "v*", "type": "tag"}]
    data = PAGES.replace(b"workflow_dispatch", b"release")
    sample = Sample(files={"release.yml": data})
    sample.environment("github-pages", tags, 1)
    faults = refused(sample, folder)
    (advised,) = [f for f in faults if "Environment github-pages" in f]
    assert "by hand from the default branch" in advised


# RCHECK-1, RCHECK-3, RCHECK-5: one App can serve both, but only for one repository.
def test_fixes_protect_the_live_core(folder: Path) -> None:
    sample = Sample()
    del sample.installation["permissions"]["checks"]
    (shared,) = refused(sample, folder)
    assert "missing: checks" in shared and "separate" not in shared
    (listed,) = refused(Sample(), folder, "tester/x")
    lost = Sample()
    lost.failures["POST /app/installations/17/access_tokens"] = Rejected()
    (absent,) = refused(lost, folder)
    for fault in (listed, absent):
        assert "outpost serve" in fault and "separate App" in fault


# RCHECK-8
def test_lists_what_the_owner_must_judge(folder: Path) -> None:
    sample = Sample()
    token = "ghp_" + "a" * 20
    sample.owner[f"{ROOT}/collaborators"] = [account(), account("friend", 8)]
    config = {"url": f"https://u:{SECRET}@example.org/{SECRET}", "secret": SECRET}
    sample.owner[f"{ROOT}/hooks"] = [{"id": 5, "active": True, "config": config}]
    sample.owner[f"{ROOT}/branches"] += [
        {"name": name, "commit": {"sha": OTHER}, "protected": False}
        for name in ("old\u202e", token)
    ]
    sample.commit(OTHER, {"ci.yml": WORKFLOW, "old.yml": WORKFLOW + b"# old\n"})
    code, output = run(sample, folder)
    assert code == 0
    judged = output.split("For you to judge:\n")[1].split("\n\n")[0]
    assert judged.splitlines() == [
        "- People with access: friend, tester",
        f"- Webhook (active): https://github.com/{REPO}/settings/hooks/5",
        "- Workflow on <redacted> that differs from main: .github/workflows/old.yml",
        "- Workflow on 'old\\u202e' that differs from main: .github/workflows/old.yml",
    ]


# RCHECK-8
def test_lists_write_keys_and_open_invitations(folder: Path) -> None:
    sample = Sample()
    sample.owner[f"{ROOT}/keys"] = [
        {"id": 1, "key": f"ssh-ed25519 {SECRET}", "title": "ci", "read_only": False},
        {"id": 2, "key": f"ssh-ed25519 {SECRET}", "title": "mirror", "read_only": True},
        {"id": 3, "key": f"ssh-ed25519 {SECRET}", "title": "a\nb", "read_only": False},
    ]
    invited = {"id": 1, "invitee": account("friend", 8), "permissions": "write"}
    sample.owner[f"{ROOT}/invitations"] = [
        invited,
        invited | {"id": 2, "invitee": account("late", 9), "expired": True},
        invited | {"id": 3, "invitee": None, "permissions": "read", "expired": False},
    ]
    code, output = run(sample, folder)
    assert code == 0
    judged = output.split("For you to judge:\n")[1].split("\n\n")[0]
    keys = f"https://github.com/{REPO}/settings/keys"
    access = f"https://github.com/{REPO}/settings/access"
    assert judged.splitlines() == [
        "- People with access: tester",
        f"- Open invitation (write) for friend: {access}",
        f"- Open invitation (read) for an unnamed person: {access}",
        f"- Deploy key with write access: ci. See {keys}",
        f"- Deploy key with write access: 'a\\nb'. See {keys}",
    ]


# RCHECK-9
@pytest.mark.parametrize(
    ("error", "text"),
    [
        (TimeoutExpired("gh", 30), "no answer"),
        (FileNotFoundError(2, SECRET), "install the GitHub CLI"),
        (PermissionError(1, SECRET), "GitHub CLI failed"),
    ],
)
def test_owner_login_unavailable(folder: Path, error: Exception, text: str) -> None:
    sample = Sample()
    with patch.object(Sample, "gh", side_effect=error):
        first, second = refused(sample, folder)
    assert text in first and "[A1, A2, A4] Not checked" in second


# RCHECK-10
def test_unusable_settings(folder: Path) -> None:
    def fails(text: str, repository: str = REPO) -> None:
        with Sample().connected():
            done = CliRunner().invoke(
                app, ["repo", "check", repository, "--settings", str(folder)]
            )
        assert done.exit_code == 1 and text in done.output
        assert SECRET not in done.output

    configure(folder, accepted_workflows={"a": [SECRET]})
    fails("Check live.json: repo_check.accepted_workflows.a")
    configure(folder, confirmed_apps={"render": "yes"})
    fails("Check live.json: repo_check.confirmed_apps.render")
    configure(folder)
    (folder / "app.pem").chmod(0o644)
    fails("app.pem must be a regular file")
    folder.chmod(0o755)
    fails("Only you may have access")
    done = CliRunner().invoke(app, ["repo", "check", "x", "--settings", str(folder)])
    assert done.exit_code == 2


SAFE = {f"{FOLDER}/ci.yml": WORKFLOW}
UNSAFE = {f"{FOLDER}/ci.yml": WORKFLOW.replace(b"contents: read", b"contents: write")}


def change(
    default: Any = SAFE, candidate: Any = SAFE, merged: Any = SAFE, **options: Any
) -> tuple[repo_check.Fault, ...]:
    made = [files and Revision(files) for files in (default, candidate, merged)]
    settings: dict[str, Any] = {"environments": frozenset[str](), "accepted": {}}
    return asyncio.run(
        check_change(
            default=made[0],
            candidate=made[1],
            merged=made[2],
            **settings | options,
        )
    )


# RCHECK-11
def test_change_checks_all_three_revisions() -> None:
    assert change() == ()
    for name, label in (
        ("default", "default"),
        ("candidate", "candidate"),
        ("merged", "merge result"),
    ):
        (fault,) = change(**{name: UNSAFE})
        assert f" on {label}: unsafe permissions" in fault.what
        (fault,) = change(**{name: None})
        assert fault.what == f"Cannot read every workflow on {label}."


# RCHECK-11: each side is safe, and their merge starts a job with write access.
def test_safe_sides_can_merge_into_an_unsafe_result() -> None:
    call = f"{FOLDER}/call.yml"
    tool = f"{FOLDER}/tool.yml"
    caller = (
        b"on: push\npermissions: {}\njobs:\n  a:\n    uses: ./" + tool.encode() + b"\n"
    )
    idle = caller.replace(b"on: push", b"on: schedule")
    safe_tool = b"on: workflow_call\n" + WORKFLOW.split(b"\n", 1)[1]
    wide_tool = safe_tool.replace(b"contents: read", b"contents: write")
    ours, theirs = {call: caller, tool: safe_tool}, {call: idle, tool: wide_tool}
    assert change(ours, theirs, ours) == ()
    (fault,) = change(ours, theirs, {call: caller, tool: wide_tool})
    assert tool in fault.what and "merge result" in fault.what


# RCHECK-7, RCHECK-11
def test_change_asks_again_for_a_changed_file() -> None:
    path = f"{FOLDER}/pages.yml"
    options: dict[str, Any] = {
        "environments": frozenset({"github-pages"}),
        "accepted": {path: [sha256(PAGES).hexdigest()]},
    }
    same = {path: PAGES}
    assert change(same, same, same, **options) == ()
    (fault,) = change(same, {path: PAGES + b"#"}, same, **options)
    assert "on candidate" in fault.what and "another version" in fault.what


# RCHECK-11
def test_slow_check_leaves_the_event_loop_free() -> None:
    lines = b"".join(b"  j%d: {a: [1, 2, 3, 4, 5, 6, 7, 8]}\n" % n for n in range(500))
    files = {
        f"{FOLDER}/{n}.yml": b"on: push\npermissions: {}\njobs:\n" + lines
        for n in range(8)
    }

    async def main() -> tuple[float, float]:
        started = last = monotonic()
        longest = 0.0
        task = asyncio.create_task(
            check_change(
                default=Revision(files),
                candidate=Revision(files),
                merged=Revision(files),
                environments=frozenset(),
                accepted={},
            )
        )
        while not task.done():
            await asyncio.sleep(0.005)
            now = monotonic()
            longest, last = max(longest, now - last), now
        assert task.result()
        return last - started, longest

    total, longest = asyncio.run(main())
    assert longest < total / 2


# RCHECK-12
def test_broken_default_does_not_hide_a_branch(folder: Path) -> None:
    sample = Sample()
    lose_blob(sample)
    add_branch(sample, "old", OTHER, {"ci.yml": WIDE})
    code, output = run(sample, folder)
    assert code == 1 and "REFUSED (2 to fix)" in output
    assert "[A2] Cannot read" in output and " on branch old: " in output
    assert "differs from" not in output


RELEASE = PAGES.replace(b"workflow_dispatch", b"release").replace(
    b"    environment: github-pages\n", b""
)


def add_tag(sample: Sample, name: str, sha: str, files: dict[str, bytes]) -> None:
    sample.owner[f"{ROOT}/tags"].append({"name": name, "commit": {"sha": sha}})
    sample.commit(sha, files)


# RCHECK-13
def test_release_workflow_only_at_a_tag(folder: Path) -> None:
    def sample() -> Sample:
        made = Sample()
        add_tag(made, "v1", OTHER, {"release.yml": RELEASE})
        add_tag(made, "v2", "d" * 40, {"release.yml": RELEASE})
        return made

    (fault,) = refused(sample(), folder)
    path, digest = f"{FOLDER}/release.yml", sha256(RELEASE).hexdigest()
    assert " on tags v1, v2: " in fault and "Delete each named tag" in fault
    assert f'add "{digest}"' in fault and "stolen Outpost token" in fault
    assert "Set permissions" not in fault  # The file at a tag cannot change.
    configure(folder, accepted_workflows={path: [digest]})
    assert run(sample(), folder)[0] == 0


# RCHECK-13: the Limits section says what this leaves open.
def test_only_releases_count_at_a_tag(folder: Path) -> None:
    sample = Sample()
    files = {"ci.yml": WIDE, "pages.yml": PAGES, "README.md": b"Hello"}
    add_tag(sample, "v1", OTHER, files)
    assert run(sample, folder)[0] == 0


# RCHECK-13: nobody can correct a file at a tag, so its exact bytes may be accepted.
@pytest.mark.parametrize(
    "data",
    [
        RELEASE.replace(b"ubuntu-latest", b"ubuntu-18.04"),
        RELEASE.replace(b"permissions", b"# permissions"),
        RELEASE + b"    environment: pypi\n",
        b"on: &x push\n",
        b"on: release\n",
        RELEASE.replace(b"release", b"Release"),
        RELEASE.replace(b"on: release", b"name: x"),
    ],
)
def test_any_file_at_a_tag_can_be_accepted(folder: Path, data: bytes) -> None:
    def sample(where: Callable[..., None]) -> Sample:
        made = Sample()
        where(made, "v1", OTHER, {"r.yml": data})
        return made

    assert "Or read the file and accept it" in refused(sample(add_tag), folder)[0]
    path = f"{FOLDER}/r.yml"
    configure(folder, accepted_workflows={path: [sha256(data).hexdigest()]})
    assert run(sample(add_tag), folder)[0] == 0
    # On a branch the same acceptance covers only what the owner may accept there.
    if b"pypi" not in data:
        assert refused(sample(add_branch), folder)


# RCHECK-13: past the limit nobody knows what else the file holds.
def test_too_much_at_a_tag_cannot_be_accepted(folder: Path) -> None:
    job = "  j%d: {runs-on: custom, environment: '${{ x }}'}\n"
    data = ("on: release\njobs:\n" + "".join(job % n for n in range(400))).encode()
    digest = sha256(data).hexdigest()
    configure(folder, accepted_workflows={f"{FOLDER}/r.yml": [digest]})
    sample = Sample()
    add_tag(sample, "v1", OTHER, {"r.yml": data})
    (fault,) = refused(sample, folder)
    assert "unsafe limit" in fault and "accept it" not in fault
    assert "Delete each named tag" in fault


# RCHECK-13: a second run must not reveal a fault that the first one knew.
def test_same_unsafe_file_is_named_everywhere(folder: Path) -> None:
    sample = Sample(files={"release.yml": RELEASE})
    add_tag(sample, "v1", OTHER, {"release.yml": RELEASE})
    add_branch(sample, "next", "d" * 40, {"release.yml": RELEASE})
    first, second, third = refused(sample, folder)
    assert " on main: " in first and " on branch next: " in second
    assert " on tag v1: " in third


# RCHECK-7
def test_one_file_is_offered_once(folder: Path) -> None:
    data = RELEASE + RELEASE.split(b"jobs:\n")[1].replace(b"deploy", b"again")
    faults = refused(Sample(files={"r.yml": data}), folder)
    assert len(faults) == 2
    assert sum("accepted_workflows" in fault for fault in faults) == 1


# RCHECK-5
def test_app_not_installed_on_the_repository(
    folder: Path, caplog: pytest.LogCaptureFixture
) -> None:
    sample = Sample()
    sample.failures["POST /app/installations/17/access_tokens"] = Rejected(
        "GitHub answered HTTP 422 to POST"
    )
    (fault,) = refused(sample, folder)
    assert "The App is not installed on this repository" in fault
    assert "Add it under Only select repositories" in fault
    assert not caplog.records  # No token exists, so none was lost.


# RCHECK-13
def test_broken_tag_is_named(folder: Path) -> None:
    sample = Sample()
    add_tag(sample, "v1", OTHER, {"ci.yml": WORKFLOW})
    sample.owner[f"{ROOT}/git/trees/{OTHER}"]["truncated"] = True
    (fault,) = refused(sample, folder)
    assert fault.startswith("[A2] Tag v1: ") and "delete the tag" in fault


# RCHECK-9, RCHECK-12, RCHECK-13: a failed read says nothing bad about the place.
@pytest.mark.parametrize("where", [add_branch, add_tag])
def test_failed_read_never_advises_deletion(
    folder: Path, where: Callable[..., None]
) -> None:
    sample = Sample()
    where(sample, "v1", OTHER, {"ci.yml": WORKFLOW})
    del sample.owner[f"{ROOT}/git/trees/{OTHER}"]
    (fault,) = refused(sample, folder)
    assert " v1: Cannot read " in fault and "run this check again" in fault
    assert "elete" not in fault


# RCHECK-13: GitHub reads only .yml and .yaml files, so nothing else matters there.
@pytest.mark.parametrize("name", ["docs", "ci.yml"])
def test_folder_at_a_tag(folder: Path, name: str) -> None:
    def sample(where: Callable[..., None]) -> Sample:
        made = Sample()
        where(made, "v1", OTHER, {"safe.yml": WORKFLOW})
        for reply in made.owner.values():
            if isinstance(reply, dict) and "tree" in reply:
                rows = cast(dict[str, Any], reply)["tree"]
                if rows and rows[0]["path"] == "safe.yml":
                    rows.append(made.folder(name, "e" * 40))
        return made

    (fault,) = refused(sample(add_branch), folder)
    assert "Replace it with a regular file" in fault
    if name == "docs":
        assert run(sample(add_tag), folder)[0] == 0
    else:
        (fault,) = refused(sample(add_tag), folder)
        assert "delete the tag" in fault and "Replace it" not in fault


# RCHECK-9: the App reads one page, so say what makes the list fit.
def test_too_many_rulesets_for_the_app(folder: Path) -> None:
    sample = Sample()
    rows = sample.app[f"{ROOT}/rulesets"]
    rows += [dict(rows[0], id=n, name=f"r{n}") for n in range(100, 198)]
    assert len(rows) == 100 and run(sample, folder)[0] == 0
    sample = Sample()
    sample.app[f"{ROOT}/rulesets"] = [*rows, dict(rows[0], id=198, name="r198")]
    (fault,) = refused(sample, folder)
    assert "more than one page" in fault and "at most 100 remain" in fault
    assert "app.pem" not in fault


# RCHECK-7
@pytest.mark.parametrize(
    ("data", "what"),
    [
        (RELEASE, "extra permissions"),
        (
            RELEASE.replace(b"pages: write, id-token: write", b"issues: read"),
            "extra permissions",
        ),
        (
            RELEASE.replace(b"{contents: read, pages: write, id-token: write}", b"{}")
            + b"    env: {K: '${{ secrets.K }}'}\n",
            "secrets",
        ),
        (
            RELEASE.replace(b"{contents: read, pages: write, id-token: write}", b"{}")
            + b"    environment: pypi\n",
            "environment",
        ),
    ],
)
def test_warning_says_what_is_unsafe(folder: Path, data: bytes, what: str) -> None:
    (fault,) = refused(Sample(files={"r.yml": data}), folder)
    assert f"on main: unsafe {what}." in fault and "accept it" in fault


# RCHECK-7: an edit would make the accepted hash stale.
def test_acceptance_waits_for_the_other_problems(folder: Path) -> None:
    data = PAGES.replace(b"ubuntu-latest", b"self-hosted")
    safe = PAGES + b"#"
    faults = refused(Sample(files={"a.yml": data, "b.yml": safe}), folder)
    (first,) = [fault for fault in faults if "a.yml line 7" in fault]
    assert "live.json" not in first
    assert "correct this file's other problems first" in first
    assert any("b.yml" in fault and "accept it" in fault for fault in faults)


# RCHECK-9
def test_empty_repository_gets_a_fix_that_works(folder: Path) -> None:
    sample = Sample()
    sample.owner[f"{ROOT}/branches"] = []
    fault = refused(sample, folder)[0]
    assert "has no branches" in fault and "Push a first commit" in fault
    assert "GitHub login" not in fault


# RCHECK-8: one unreadable commit or deployment must not hide an app.
def test_every_app_fault_shows_at_once(folder: Path) -> None:
    sample = Sample()
    sample.owner[f"{ROOT}/pulls"] = [{"head": {"sha": OTHER}}]
    suites = {"total_count": 1, "check_suites": [{"app": RENDER}]}
    sample.owner[f"{ROOT}/commits/{OTHER}/check-suites"] = suites
    sample.owner[f"{ROOT}/commits/{OTHER}/statuses"] = []
    sample.owner[f"{ROOT}/commits/{BASE}/statuses"] = [{"creator": None}]
    sample.owner[f"{ROOT}/deployments"] = [
        {"id": 7, "creator": None, "performed_via_github_app": None}
    ]
    first, second, third = refused(sample, folder)
    assert f"A status on commit {BASE} names no creator" in first
    assert "Deployment 7 names no creator" in second
    assert "render acts on this repository" in third


# RCHECK-8
def test_own_checks_need_no_confirmation(folder: Path) -> None:
    sample = Sample()
    ours = {"id": APP_ID, "slug": "my-outpost"}
    sample.owner[f"{ROOT}{SUITES}"] = {
        "total_count": 1,
        "check_suites": [{"app": ours}],
    }
    assert run(sample, folder)[0] == 0


# RCHECK-4, RCHECK-5
def test_duplicate_ruleset_hides_no_other_fault(folder: Path) -> None:
    sample = Sample()
    for view in (sample.app, sample.owner):
        rows = view[f"{ROOT}/rulesets"]
        view[f"{ROOT}/rulesets"] = [*rows, dict(rows[0], id=5)]
    sample.app[f"{ROOT}/rulesets/2"]["enforcement"] = "disabled"
    sample.owner[f"{ROOT}/rulesets/2"]["bypass_actors"] = []
    sample.app[f"{ROOT}/rules/branches/outpost/1"] = [
        {"type": "deletion", "ruleset_id": 9}
    ]
    faults = refused(sample, folder)
    wanted = [
        "Two rulesets are named outpost-branches",
        "Ruleset outpost-tags is wrong",
        "Ruleset 9 also covers outpost/1",
        "Ruleset outpost-tags exempts the wrong actors",
    ]
    assert len(faults) == 4
    assert all(text in fault for text, fault in zip(wanted, faults, strict=True))


# RCHECK-5: a refusal links to the ruleset that the owner must change.
@pytest.mark.parametrize("case", ["app-listed", "app-can-bypass"])
def test_bypass_fix_links_to_the_ruleset(folder: Path, case: str) -> None:
    sample = Sample()
    if case == "app-listed":
        sample.owner[f"{ROOT}/rulesets/1"]["bypass_actors"] = []
    else:
        sample.app[f"{ROOT}/rulesets/1"]["current_user_can_bypass"] = "always"
    (fault,) = refused(sample, folder)
    assert f"https://github.com/{REPO}/rules/1." in fault


# RCHECK-11: a change to an accepted file must have a setting that passes.
def test_change_can_accept_both_versions() -> None:
    path, new = f"{FOLDER}/pages.yml", PAGES + b"#"
    both = [sha256(data).hexdigest() for data in (PAGES, new)]
    options: dict[str, Any] = {
        "environments": frozenset({"github-pages"}),
        "accepted": {path: both},
    }
    assert change({path: PAGES}, {path: new}, {path: new}, **options) == ()


# RCHECK-7
def test_environment_names_ignore_case(folder: Path) -> None:
    data = PAGES.replace(b"pages: write, id-token: write", b"")
    data = data.replace(b"github-pages", b"GitHub-Pages").replace(b", }", b"}")
    sample = Sample(files={"pages.yml": data})
    sample.environment("github-pages", MAIN_ONLY, 0)
    assert run(sample, folder)[0] == 0


# RCHECK-7
@pytest.mark.parametrize("kind", ["actions", "dependabot", "codespaces"])
def test_only_actions_secrets_fit_an_environment(folder: Path, kind: str) -> None:
    sample = Sample()
    FAULTS[f"{kind}-secret"][0](sample)
    (fault,) = refused(sample, folder)
    assert ("environment" in fault) == (kind == "actions")
