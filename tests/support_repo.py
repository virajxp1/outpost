"""One repository as GitHub shows it to the owner and, separately, to the App.

Every reply is compared with GitHub's published schema. No sockets.
"""

import json
from collections.abc import Generator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from hashlib import sha1
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any, cast
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

from pydantic import SecretStr
from support_live import BASE

from outpost.adapters import github_live, github_reads
from outpost.adapters.github import InstallationStop

REPO = "tester/sample"
ROOT = f"repos/{REPO}"
NUMBER = 4242
OWNER_ID = 7
APP_ID = 3
SCHEMAS = json.loads(
    (Path(__file__).parent / "fixtures/github/schemas.json").read_text()
)["schemas"]
SECRET = "sk-very-secret-value"
WORKFLOW = b"""on: [push, pull_request]
permissions: {contents: read}
jobs:
  build:
    runs-on: ubuntu-latest
"""
FOLDER = ".github/workflows"


def blob_id(data: bytes) -> str:
    return sha1(b"blob %d\0" % len(data) + data).hexdigest()


def account(login: str = "tester", number: int = OWNER_ID, kind: str = "User") -> Any:
    return {"login": login, "id": number, "type": kind}


def ruleset(number: int, name: str, target: str, exclude: list[str]) -> Any:
    kinds = ["creation", "deletion"] + ["non_fast_forward"] * (target == "branch")
    return {
        "id": number,
        "name": name,
        "target": target,
        "source_type": "Repository",
        "source": REPO,
        "enforcement": "active",
        "conditions": {"ref_name": {"include": ["~ALL"], "exclude": exclude}},
        "rules": [{"type": kind} for kind in kinds]
        + [
            {
                "type": "update",
                "parameters": {"update_allows_fetch_and_merge": False},
            }
        ],
    }


def repository() -> Any:
    return {
        "id": NUMBER,
        "full_name": REPO,
        "private": False,
        "visibility": "public",
        "archived": False,
        "disabled": False,
        "fork": False,
        "default_branch": "main",
        "owner": account(),
    }


def owner_replies() -> dict[str, Any]:
    """What `gh api` returns for the owner. Only this view has settings."""
    admin = {"actor_type": "RepositoryRole", "actor_id": 5, "bypass_mode": "exempt"}
    rules = [
        ruleset(1, "outpost-branches", "branch", ["refs/heads/outpost/*"]),
        ruleset(2, "outpost-tags", "tag", []),
    ]
    for rule in rules:
        # The owner is exempt. Reading this as the App's state would be the mistake.
        rule |= {"bypass_actors": [admin], "current_user_can_bypass": "exempt"}
    secrets = {"total_count": 0, "secrets": list[Any]()}
    return {
        "user": account(),
        ROOT: repository(),
        f"{ROOT}/branches": [
            {"name": "main", "commit": {"sha": BASE}, "protected": False}
        ],
        f"{ROOT}/rulesets": [
            {key: rule[key] for key in ("id", "name", "target", "enforcement")}
            for rule in rules
        ],
        f"{ROOT}/rulesets/1": rules[0],
        f"{ROOT}/rulesets/2": rules[1],
        f"{ROOT}/actions/secrets": secrets,
        f"{ROOT}/dependabot/secrets": secrets,
        f"{ROOT}/codespaces/secrets": secrets,
        f"{ROOT}/environments": {"total_count": 0, "environments": []},
        f"{ROOT}/actions/runners": {"total_count": 0, "runners": []},
        f"{ROOT}/commits": [{"sha": BASE}],
        f"{ROOT}/pulls": [],
        f"{ROOT}/commits/{BASE}/check-suites": {"total_count": 0, "check_suites": []},
        f"{ROOT}/commits/{BASE}/statuses": [],
        f"{ROOT}/deployments": [],
        f"{ROOT}/tags": [],
        f"{ROOT}/collaborators": [account()],
        f"{ROOT}/hooks": [],
    }


def app_replies() -> dict[str, Any]:
    """What the App's token returns. It never sees the bypass list."""
    found = owner_replies()
    keep = {ROOT, f"{ROOT}/rulesets", f"{ROOT}/rulesets/1", f"{ROOT}/rulesets/2"}
    replies = {path: deepcopy(found[path]) for path in keep}
    for number in (1, 2):
        rule = replies[f"{ROOT}/rulesets/{number}"]
        del rule["bypass_actors"]
        rule["current_user_can_bypass"] = "never"
    replies[f"{ROOT}/rules/branches/outpost/1"] = []
    return replies


def _published(schema: dict[str, Any], value: Any, where: str) -> None:
    """Refuse a stand-in reply that GitHub's schema does not allow."""
    if value is None:
        assert schema.get("nullable"), f"{where} is never null"
        return
    if options := schema.get("oneOf"):
        errors: list[str] = []
        for option in options:
            try:
                return _published(option, value, where)
            except AssertionError as error:
                errors.append(str(error))
        raise AssertionError(errors)
    kinds = {
        "object": dict,
        "array": list,
        "string": str,
        "integer": int,
        "boolean": bool,
    }
    assert type(value) is kinds[schema["type"]], f"{where} is not {schema['type']}"
    assert value in schema.get("enum", [value]), f"{where}: {value} is not published"
    if isinstance(value, list):
        for item in value:  # pyright: ignore[reportUnknownVariableType]
            _published(schema["items"], item, f"{where}[]")
    if isinstance(value, dict) and "properties" in schema:
        for key, item in value.items():  # pyright: ignore[reportUnknownVariableType]
            assert key in schema["properties"], f"{where}.{key} is not published"
            _published(schema["properties"][key], item, f"{where}.{key}")


def template(path: str) -> str:
    """Find the published operation for a request path."""
    parts = path.split("/")
    matches = [
        name
        for name in SCHEMAS
        if len(names := name.strip("/").split("/")) == len(parts)
        and all(n.startswith("{") or n == p for n, p in zip(names, parts, strict=True))
    ]
    assert matches, f"{path} is not a published GET"
    return min(matches, key=lambda name: name.count("{"))


@dataclass
class Sample:
    owner: dict[str, Any] = field(default_factory=owner_replies)
    app: dict[str, Any] = field(default_factory=app_replies)
    installation: Any = None
    issued: dict[str, Any] = field(default_factory=dict[str, Any])
    files: dict[str, bytes] = field(default_factory=lambda: {"ci.yml": WORKFLOW})
    owner_calls: list[str] = field(default_factory=list[str])
    app_calls: list[tuple[str, str, str]] = field(
        default_factory=list[tuple[str, str, str]]
    )
    failures: dict[str, Any] = field(default_factory=dict[str, Any])
    check_schema: bool = True

    def __post_init__(self) -> None:
        self.installation = {
            "id": 17,
            "app_id": APP_ID,
            "account": account(),
            "suspended_at": None,
            "repository_selection": "selected",
            "permissions": {
                "contents": "write",
                "pull_requests": "write",
                "metadata": "read",
                "checks": "read",
                "statuses": "read",
                "deployments": "read",
            },
        }
        self.issued = {
            "token": SECRET,
            "expires_at": "2026-01-01T00:00:00Z",
            "permissions": {"metadata": "read"},
            "repositories": [{"id": NUMBER}],
        }
        self.commit(BASE, self.files)

    def commit(self, sha: str, files: dict[str, bytes]) -> None:
        """Serve a commit's trees and blobs."""
        folder = sha1(repr(sorted(files.items())).encode()).hexdigest()
        github = sha1(folder.encode()).hexdigest()
        rows = [
            {
                "path": name,
                "mode": "100644",
                "type": "blob",
                "sha": blob_id(data),
                "size": len(data),
            }
            for name, data in files.items()
        ]
        self.tree(folder, rows)
        self.tree(github, [self.folder("workflows", folder)])
        self.tree(sha, [self.folder(".github", github)], "f" * 40)
        for data in files.values():
            encoded = github_live.b64encode(data).decode()
            self.owner[f"{ROOT}/git/blobs/{blob_id(data)}"] = {
                "sha": blob_id(data),
                "size": len(data),
                "encoding": "base64",
                "content": encoded[:60] + "\n" + encoded[60:],
            }

    def folder(self, name: str, sha: str) -> dict[str, Any]:
        return {"path": name, "mode": "040000", "type": "tree", "sha": sha}

    def tree(self, sha: str, rows: list[Any], shown: str | None = None) -> None:
        self.owner[f"{ROOT}/git/trees/{sha}"] = {
            "sha": shown or sha,
            "truncated": False,
            "tree": rows,
        }

    def environment(self, name: str, policies: list[Any] | None, secrets: int) -> None:
        root = f"{ROOT}/environments"
        rows = self.owner[root]["environments"]
        limits = {"protected_branches": False, "custom_branch_policies": True}
        rows.append(
            {
                "id": 1,
                "name": name,
                "deployment_branch_policy": None if policies is None else limits,
            }
        )
        self.owner[root]["total_count"] = len(rows)
        if policies is not None:
            self.owner[f"{root}/{name}/deployment-branch-policies"] = {
                "total_count": len(policies),
                "branch_policies": policies,
            }
        self.owner[f"{root}/{name}/secrets"] = {
            "total_count": secrets,
            "secrets": [{"name": f"KEY_{n}"} for n in range(secrets)],
        }

    def answer(self, replies: dict[str, Any], target: str) -> Any:
        url = urlsplit(target)
        path = unquote(url.path)
        if path not in replies:
            return None
        reply = replies[path]
        if self.check_schema:
            _published(SCHEMAS[template(url.path)], reply, path)
        # Return one page, as GitHub does.
        query = parse_qs(url.query)
        if path.endswith("/pulls"):
            assert query["state"] == ["all"], "GitHub lists only open pull requests"
        size, page = (int(query.get(k, [d])[0]) for k, d in PAGING)
        cut = slice((page - 1) * size, page * size)
        if isinstance(reply, list):
            return reply[cut]  # pyright: ignore[reportUnknownVariableType]
        if isinstance(reply, dict) and "total_count" in reply:
            rows = cast(dict[str, Any], reply)
            return {k: v[cut] if isinstance(v, list) else v for k, v in rows.items()}  # pyright: ignore[reportUnknownVariableType]
        return reply  # pyright: ignore[reportUnknownVariableType]

    def gh(self, command: list[str], **options: Any) -> CompletedProcess[Any]:
        assert command[:6] == ["gh", "api", "--method", "GET", "--hostname"] + [
            "github.com"
        ]
        assert command[6:8] == ["--header", "X-GitHub-Api-Version: 2026-03-10"]
        (target,) = command[8:]
        self.owner_calls.append(target)
        reply = self.answer(self.owner, target)
        if reply is None:
            detail = f"{SECRET} (HTTP 404)\n"
            return CompletedProcess(command, 1, SECRET, detail)
        return CompletedProcess(command, 0, json.dumps(reply), SECRET)

    def request(
        self, auth: SecretStr, path: str, method: str = "GET", body: Any = None
    ) -> Any:
        token = auth.get_secret_value()
        self.app_calls.append((token, method, path))
        failure = self.failures.get(f"{method} {path}")
        if failure:
            raise failure
        if path == "/app/installations/17":
            assert token == "jwt"
            _published(
                SCHEMAS["/app/installations/{installation_id}"], self.installation, path
            )
            return self.installation
        if path == "/app/installations/17/access_tokens":
            assert (token, method) == ("jwt", "POST")
            assert body == {
                "permissions": {"metadata": "read"},
                "repository_ids": [NUMBER],
            }
            return self.issued
        assert token == SECRET
        if (method, path) == ("DELETE", "/installation/token"):
            return None
        assert method == "GET", f"The check tried to write: {method} {path}"
        reply = self.answer(self.app, path.removeprefix("/"))
        if reply is None:
            raise InstallationStop("GitHub answered HTTP 403 to GET")
        rows = self.app[unquote(urlsplit(path).path.removeprefix("/"))]
        # GitHub links to other pages from a full first page and from any later one.
        later = parse_qs(urlsplit(path).query).get("page", ["1"]) != ["1"]
        if isinstance(rows, list) and (later or len(cast(list[Any], rows)) > 100):
            raise InstallationStop(github_live.MANY_PAGES)
        return reply

    @contextmanager
    def connected(self) -> Generator[None]:
        jwt = SecretStr("jwt")
        with (
            patch.object(github_reads.subprocess, "run", self.gh),
            patch.object(github_live, "request", self.request),
            patch.object(github_reads, "request", self.request),
            patch.object(github_live, "_jwt", return_value=jwt),
            patch.object(github_live.time, "sleep"),
        ):
            yield


PAGING = (("per_page", "30"), ("page", "1"))
