"""In-memory stand-ins for the two live services. No sockets."""

import json
import re
import time
from base64 import b64encode
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib.util import module_from_spec, spec_from_file_location
from io import BytesIO
from pathlib import Path
from threading import Event
from types import ModuleType
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

from pydantic import SecretStr
from support_worker import FILES, FIXED, LIVE_FILE, commit
from test_openrouter import events
from test_repositories import GRANTS, NUMBER, OWNER, REPO

from outpost.adapters import github_live, openrouter_live
from outpost.adapters.git import git
from outpost.adapters.github import GitHubApp, InstallationStop
from outpost.adapters.github_reads import AppView
from outpost.features.live_policy import LiveRules
from outpost.features.owner_check import OwnerCheck, Subject, record_check
from outpost.features.repo_check import Approvals, Facts, Result, app_rulesets
from outpost.worker.repository import ANSWER
from outpost.worker.repository import MODEL as SYNTHETIC_MODEL

BASE = "a" * 40
TIP = "b" * 40


def script(name: str) -> ModuleType:
    path = Path(__file__).parents[1] / "scripts" / f"{name}.py"
    spec = spec_from_file_location(name, path)
    assert spec and spec.loader
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def account(login: str = "tester", number: int = 7, kind: str = "User") -> Any:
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


class Reply(BytesIO):
    def __init__(self, data: bytes, status: int = 200, **headers: str) -> None:
        super().__init__(data)
        self.status = status
        self.headers = {k.replace("_", "-").lower(): v for k, v in headers.items()}

    def getheader(self, name: str) -> str | None:
        return self.headers.get(name.lower())


class Socket:
    """One HTTPSConnection. Construct through `connect` to record requests."""

    def __init__(self, replies: list[Reply]) -> None:
        self.replies = replies
        self.requests: list[tuple[str, str, Any, dict[str, str]]] = []
        self.hosts: list[str] = []
        self.sock = self
        self.closed = 0
        self.key: Callable[[], Reply] | None = None  # Answers after the first check.
        self.on_shutdown: Callable[[], None] = lambda: None
        self.on_connect: Callable[[], None] = lambda: None

    def __call__(self, host: str, timeout: float) -> "Socket":
        self.hosts.append(host)
        return self

    def connect(self) -> None:
        self.on_connect()

    def shutdown(self, how: int) -> None:
        self.on_shutdown()

    def request(
        self, method: str, path: str, body: bytes | None, headers: dict[str, str]
    ) -> None:
        self.requests.append((method, path, body and json.loads(body), headers))

    def getresponse(self) -> Reply:
        path = self.requests[-1][1]
        if self.key and [r[1] for r in self.requests].count(path) > 1:
            if path.endswith("/key"):
                return self.key()
        return self.replies.pop(0)

    def close(self) -> None:
        self.closed += 1


@dataclass(frozen=True)
class Issued:
    """What one installation token may do, and until when."""

    permissions: dict[str, str]
    repositories: list[str]
    expires: float


def _needs(method: str, route: str) -> dict[str, str]:
    """The least access that GitHub documents for each route used here."""
    level = "read" if method == "GET" else "write"
    if route.startswith("/pulls"):
        return {"pull_requests": level}
    if route.startswith(("/git/", "/branches", "/contents/")):
        return {"contents": level}
    return {"metadata": "read"}


class GitHub:
    """Replaces the adapter's `request`. Holds one repository's remote state."""

    def __init__(self) -> None:
        self.default = "main"
        self.protected = True  # Only the smoke check reads this.
        # The App's view, which leaves out the bypass list.
        self.rulesets: dict[int, dict[str, Any]] = {
            number: ruleset(number, name, target, exclude)
            | {"current_user_can_bypass": "never", "updated_at": "2026-01-01T00:00:00Z"}
            for number, name, target, exclude in (
                (1, "outpost-branches", "branch", ["refs/heads/outpost/*"]),
                (2, "outpost-tags", "tag", []),
            )
        }
        self.covering: list[int] = []  # Other rulesets on outpost/* branches.
        self.facts: dict[str, Any] = {}  # Changes to the repository's own reply.
        self.permissions: dict[str, str] = dict(GRANTS)
        self.repositories = [REPO]
        self.refs: dict[str, str] = {"main": BASE}
        self.pulls: list[dict[str, Any]] = []
        self.calls: list[str] = []
        self.fail = ""
        self.stale = 0  # Listings that still miss recent changes.
        self.deny = ""
        self.down = ""
        self.source = Path()
        self.suspended: str | None = None
        self.on_push: Callable[[], None] = lambda: None
        self.now = 0.0
        self.tokens: dict[str, Issued] = {}  # Valid until revoked or expired.
        self.minted: list[tuple[str, Issued]] = []
        self.unknown = 0  # Requests until GitHub knows a new token everywhere.
        self.fresh = 0
        self.transfers = self.git_unknown = 0  # Git can learn of it later.
        self.unsigned = 0  # App requests that arrive with an expired signature.

    def __call__(
        self, auth: SecretStr, path: str, method: str = "GET", body: Any = None
    ) -> Any:
        call = f"{method} {urlsplit(path).path}"
        self.calls.append(call)
        if self.deny and self.deny in call:
            raise InstallationStop("denied")
        if self.down and self.down in call:
            raise OSError("GitHub answered HTTP 503")
        listing = call.endswith("/pulls") or "/matching-refs/" in call
        if method == "GET" and listing and self.stale:
            self.stale -= 1
            return []
        self.used = self.authorize(auth, method, path)
        result = self.answer(method, path, body)
        # The write took effect, but its reply was lost.
        if self.fail and self.fail in call:
            self.fail = ""
            raise OSError("lost")
        return result

    def issue(
        self, permissions: dict[str, str], repositories: list[str] | None = None
    ) -> SecretStr:
        """A new token for these repositories, or for all that are installed."""
        value = f"ghs_synthetic{len(self.minted):027}"
        names = self.repositories if repositories is None else repositories
        issued = Issued(dict(permissions), list(names), self.now + 3600)
        self.tokens[value] = issued
        self.minted.append((value, issued))
        self.fresh = self.unknown
        return SecretStr(value)

    def authorize(self, auth: SecretStr, method: str, path: str) -> str:
        """GitHub answers 401 to a dead token and 403 to one that is too narrow."""
        if path.startswith("/app/"):
            if self.unsigned:
                self.unsigned -= 1
                raise InstallationStop(f"GitHub answered HTTP 401 to {method}")
            return ""  # Signed with the App's key, which `offline` replaces.
        value = auth.get_secret_value()
        issued = self.tokens.get(value)
        if self.fresh:
            self.fresh -= 1
            issued = None
        if issued is None or self.now >= issued.expires:
            raise InstallationStop(f"GitHub answered HTTP 401 to {method}")
        root = f"/repos/{REPO}"
        if path.startswith(root):
            route = urlsplit(path).path.removeprefix(root)
            for name, level in _needs(method, route).items():
                if issued.permissions.get(name) not in (level, "write"):
                    raise InstallationStop(f"GitHub answered HTTP 403 to {method}")
            assert REPO in issued.repositories
        return value

    def mint(self, body: Any) -> dict[str, Any]:
        wanted: dict[str, str] = body["permissions"]
        ids: list[int] | None = body.get("repository_ids")
        installed = {self.number(name): name for name in self.repositories}
        if self.suspended:
            raise InstallationStop("GitHub answered HTTP 403 to POST")
        if (
            not all(
                self.permissions.get(name) in (level, "write")
                for name, level in wanted.items()
            )
            or not set(ids or []) <= installed.keys()
        ):
            raise github_live.Rejected("GitHub answered HTTP 422 to POST")
        names = None if ids is None else [installed[number] for number in ids]
        token = self.issue(wanted, names).get_secret_value()
        reply: dict[str, Any] = {"token": token, "permissions": dict(wanted)}
        if names is not None:
            reply["repositories"] = [self.row(name) for name in names]
        return reply

    @staticmethod
    def number(name: str) -> int:
        return NUMBER if name == REPO else 100 + sum(name.encode())

    def row(self, name: str) -> dict[str, Any]:
        return {"id": self.number(name), "full_name": name}

    def answer(self, method: str, path: str, body: Any) -> Any:
        url = urlsplit(path)
        route = url.path.removeprefix(f"/repos/{REPO}")
        if method == "GET":
            return self.read(route, parse_qs(url.query))
        return self.write(method, route, body)

    def installation_info(self) -> dict[str, Any]:
        return {
            "account": {"login": OWNER},
            "repository_selection": "selected",
            "permissions": dict(self.permissions),
            "suspended_at": self.suspended,
        }

    def read(self, route: str, query: dict[str, list[str]]) -> Any:
        if route.startswith("/git/ref/heads/"):
            return self.ref(route.removeprefix("/git/ref/heads/"))
        if route.startswith("/git/matching-refs/heads/"):
            return self.matching(route.removeprefix("/git/matching-refs/heads/"))
        if re.fullmatch("/pulls/[0-9]+", route):
            return self.pulls[int(route[7:]) - 1]
        if route.startswith("/rules/branches/"):
            return [{"type": "update", "ruleset_id": n} for n in self.covering]
        if route.startswith("/rulesets/"):
            return self.rulesets[int(route.rsplit("/", 1)[1])]
        if route.startswith("/git/trees/"):
            return self.tree(route.rsplit("/", 1)[1])
        if route.startswith("/git/blobs/"):
            data = git(self.source, "cat-file", "blob", route.rsplit("/", 1)[1])
            return {"content": b64encode(data).decode(), "encoding": "base64"}
        if route.startswith("/branches/"):
            return self.branch(unquote(route.removeprefix("/branches/")))
        return self.read_exact(route, query)

    def read_exact(self, route: str, query: dict[str, list[str]]) -> Any:
        match route:
            case "/app/installations/17":
                return self.installation_info()
            case "/installation/repositories":
                # A token limited to one repository never shows the others.
                scope = self.tokens[self.used].repositories
                rows = [self.row(name) for name in self.repositories if name in scope]
                return {"total_count": len(rows), "repositories": rows}
            case "":
                return self.repository()
            case "/rulesets":
                keys = ("id", "name", "target", "enforcement")
                return [{k: rule[k] for k in keys} for rule in self.rulesets.values()]
            case "/branches":
                return [self.branch(name) for name in self.refs]
            case "/pulls":
                return self.pulls_for(query)
            case _:
                raise InstallationStop(f"Unexpected GET {route}")

    def repository(self) -> dict[str, Any]:
        return {
            "id": NUMBER,
            "full_name": REPO,
            "private": False,
            "visibility": "public",
            "archived": False,
            "disabled": False,
            "fork": False,
            "default_branch": self.default,
            "owner": account(OWNER),
        } | self.facts

    def tree(self, sha: str) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        if self.source.name:  # Some tests hold no Git objects.
            for line in git(self.source, "ls-tree", "-z", sha).split(b"\0")[:-1]:
                info, name = line.decode().split("\t", 1)
                mode, kind, item = info.split()
                rows.append({"path": name, "mode": mode, "type": kind, "sha": item})
        return {"sha": sha, "truncated": False, "tree": rows}

    def pulls_for(self, query: dict[str, list[str]]) -> list[dict[str, Any]]:
        return [
            pull
            for pull in self.pulls
            if query["head"] == [f"{OWNER}:{pull['head']['ref']}"]
            and query["state"][0] in ("all", pull["state"])
        ]

    def ref(self, name: str) -> dict[str, Any]:
        if name not in self.refs:
            raise InstallationStop("GitHub answered HTTP 404 to GET")
        return {
            "ref": f"refs/heads/{name}",
            "object": {"sha": self.refs[name]},
        }

    def matching(self, name: str) -> list[dict[str, Any]]:
        return [
            {"ref": f"refs/heads/{ref}", "object": {"sha": sha}}
            for ref, sha in self.refs.items()
            if ref.startswith(name)
        ]

    def write(self, method: str, route: str, body: Any) -> Any:
        match method, route.rsplit("/", 1)[0]:
            case "POST", "/app/installations/17":
                return self.mint(body)
            case "DELETE", "/installation":
                del self.tokens[self.used]
            case "POST", "":
                return self.draft(body)
            case "PATCH", "/pulls":
                pull = self.pulls[int(route[7:]) - 1]
                assert body.keys() <= {"state", "body"}
                pull.update(body)
                return pull
            case "POST", "/git":
                self.refs[body["ref"].removeprefix("refs/heads/")] = body["sha"]
            case "PUT", "/contents":
                assert self.refs[body["branch"]] == BASE
                self.refs[body["branch"]] = TIP
                return {"commit": {"sha": TIP}}
            case "DELETE", "/git/refs/heads/outpost":
                if route.removeprefix("/git/refs/heads/") not in self.refs:
                    raise OSError("422")
                del self.refs[route.removeprefix("/git/refs/heads/")]
            case _:
                raise InstallationStop(f"Unexpected {method} {route}")

    def network(self, folder: Path, token: SecretStr, *args: str) -> None:
        """Replaces the adapter's Git transfer. Use the local source repository."""
        self.transfers += 1
        if self.fresh or self.transfers <= self.git_unknown:
            self.fresh = max(0, self.fresh - 1)
            raise OSError("Git transfer unavailable")
        issued = self.tokens[token.get_secret_value()]
        level = "write" if args[0] == "push" else "read"
        assert issued.permissions["contents"] == level
        assert issued.repositories == [REPO] and self.now < issued.expires
        address = f"https://github.com/{REPO}.git"
        assert address in args
        if args[0] == "push":
            self.on_push()
        git(folder, *(str(self.source) if a == address else a for a in args))
        if args[0] == "push":
            tip, ref = args[-1].split(":")
            self.refs[ref.removeprefix("refs/heads/")] = tip

    def branch(self, name: str) -> dict[str, Any]:
        return {
            "name": name,
            "protected": name == self.default and self.protected,
            "commit": {"sha": self.refs[name]},
        }

    def draft(self, body: Any) -> dict[str, Any]:
        assert body["draft"] is True and body["base"] == self.default
        repo = {"full_name": REPO}
        head = {"ref": body["head"], "sha": self.refs[body["head"]], "repo": repo}
        pull = {
            "number": len(self.pulls) + 1,
            "draft": True,
            "state": "open",
            "auto_merge": None,
            "body": body.get("body"),
            "head": head,
            "base": {"ref": self.default, "repo": repo},
        }
        self.pulls.append(pull)
        return pull


@contextmanager
def offline(remote: GitHub) -> Generator[None]:
    """Give the adapter this remote in place of its key, HTTPS and Git."""
    with (
        # A caller that bypasses the stand-in must fail, never reach GitHub.
        patch.object(github_live, "HTTPSConnection", side_effect=AssertionError),
        patch.object(github_live, "request", remote),
        patch.object(github_live, "_network", remote.network),
        patch.object(github_live, "_jwt"),
        patch.object(github_live.time, "sleep"),
    ):
        yield


SUBJECT = Subject(REPO, NUMBER, 3, 17, Approvals(repository_id=NUMBER))


def owner_check(
    remote: GitHub,
    folder: Path,
    *,
    subject: Subject = SUBJECT,
    environments: frozenset[str] = frozenset(),
    clock: Callable[[], float] = time.time,
) -> float:
    """Save what a passing `outpost repo check` would find now."""
    seen: dict[str, str] = {}
    view = AppView(lambda path: remote.answer("GET", "/" + path, None))
    assert not list(app_rulesets(view, REPO, NUMBER, seen))
    facts = Facts(remote.default, environments, seen)
    result = Result(REPO, remote.default, None, (), (), facts)
    until = record_check(folder, subject, lambda _: result, clock=clock)[1]
    assert until
    return until


def live_rules(
    folder: Path, subject: Subject = SUBJECT, stop: Event | None = None
) -> LiveRules:
    return LiveRules(subject, OwnerCheck(folder, subject), stop or Event())


@contextmanager
def installed(
    remote: GitHub, folder: Path, stop: Event | None = None
) -> Generator[GitHubApp]:
    """The real transport and rules after a passing check by the owner."""
    owner_check(remote, folder)
    app = (17, 3, folder, REPO, NUMBER)
    rules = live_rules(folder, stop=stop)
    with offline(remote), github_live.installation(*app, rules) as github:
        yield github


MODEL = "vendor/live-model"
REAL_MODEL = "anthropic/claude-haiku-5.5"  # The only one for real repositories.
KEY = "sk-or-v1-" + "0" * 40


KEY_NOW = datetime(2030, 1, 1, tzinfo=UTC)


@contextmanager
def key_clock() -> Generator[None]:
    """Issue and check the 24-hour key at the same instant."""
    with patch.object(openrouter_live, "datetime", wraps=datetime) as clock:
        clock.now.return_value = KEY_NOW
        yield


def key_info(**change: object) -> bytes:
    tomorrow = (KEY_NOW + timedelta(days=1)).isoformat()
    info = {"limit": 1, "limit_reset": None, "expires_at": tomorrow}
    return json.dumps({"data": info | change}).encode()


def zero_retention(model: str, provider: str, **change: object) -> bytes:
    route = {"model_id": model, "tag": provider, "safety_retention": False}
    other = {"model_id": "x/y", "tag": "openai", "safety_retention": True}
    return json.dumps({"data": [other, route | change]}).encode()


def repository_turn(index: int, model: str) -> list[str]:
    """The recorded turn, with its edit aimed at the live repository file."""
    old = FILES[LIVE_FILE].split("$((", 1)[1].rsplit("))", 1)[0]
    new = FIXED.decode().split("$((", 1)[1].rsplit("))", 1)[0]
    changes = {
        f'"model":"{SYNTHETIC_MODEL}"': f'"model":"{model}"',
        ANSWER: f"/workspace/{LIVE_FILE}",
        "wrong": old,
        "right": new,
    }
    turn: list[str] = []
    for event in events(index):
        for old, new in changes.items():
            event = event.replace(old, new)
        turn.append(event)
    return turn


def live_folder(
    root: Path,
    remote: GitHub,
    files: Mapping[str, str | bytes] = FILES,
    **change: object,
) -> Path:
    """Everything the owner prepares, for a remote with one small repository."""
    remote.source = root / "source"
    base, _ = commit(remote.source, files)
    git(remote.source, "branch", remote.default, base)
    remote.refs = {remote.default: base}
    folder = root / "live"
    folder.mkdir(mode=0o700)
    settings = {
        "repository": REPO,
        "app_id": 3,
        "installation_id": 17,
        "model": MODEL,
        "provider": "vendor",
        "input_price": 10,
        "output_price": 50,
        "daily_cents": 20,
        "repo_check": {"repository_id": NUMBER},
        "worker": "disposable",
    }
    (folder / "live.json").write_text(json.dumps(settings | change))
    owner_check(remote, folder)
    for name in ("router-key", "app.pem"):
        (folder / name).touch(mode=0o600)
        (folder / name).write_text(KEY)
    return folder


@contextmanager
def rehearsal(
    remote: GitHub, turns: Sequence[str] | None = None, /, **key: object
) -> Generator[Socket]:
    """Both services in memory. By default the model replays one correct repair."""
    if turns is None:
        turns = ["".join(repository_turn(i, MODEL)) for i in range(3)]
    routes = [
        row
        for model in (MODEL, REAL_MODEL)
        for row in json.loads(zero_retention(model, "vendor"))["data"]
    ]
    checks = [
        Reply(key_info(**key)),
        Reply(json.dumps({"data": routes}).encode()),
    ]
    server = Socket(checks + [Reply(text.encode()) for text in turns])
    server.key = lambda: Reply(key_info(**key))
    with (
        key_clock(),
        offline(remote),
        patch.object(openrouter_live, "HTTPSConnection", server),
    ):
        yield server
