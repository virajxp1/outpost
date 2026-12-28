"""In-memory stand-ins for the two live services. No sockets."""

import json
import re
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib.util import module_from_spec, spec_from_file_location
from io import BytesIO
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

from pydantic import SecretStr
from support_worker import FILES, FIXED, LIVE_FILE, commit
from test_openrouter import events
from test_repositories import GRANTS, OWNER, REPO, Fixture

from outpost.adapters import github_live, openrouter_live
from outpost.adapters.git import git
from outpost.adapters.github import InstallationStop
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
        self.on_shutdown: Callable[[], None] = lambda: None

    def __call__(self, host: str, timeout: float) -> "Socket":
        self.hosts.append(host)
        return self

    def connect(self) -> None: ...

    def shutdown(self, how: int) -> None:
        self.on_shutdown()

    def request(
        self, method: str, path: str, body: bytes | None, headers: dict[str, str]
    ) -> None:
        self.requests.append((method, path, body and json.loads(body), headers))

    def getresponse(self) -> Reply:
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
        self.protected = True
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
        self.tags: list[str] = []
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
        return 100 + sum(name.encode())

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
                return {"full_name": REPO, "default_branch": self.default}
            case "/tags":
                return self.tags
            case "/branches":
                return [self.branch(name) for name in self.refs]
            case "/pulls":
                return self.pulls_for(query)
            case _:
                raise InstallationStop(f"Unexpected GET {route}")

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
                self.pulls[int(route[7:]) - 1]["state"] = body["state"]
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
        assert issued.permissions == {"metadata": "read", "contents": level}
        assert issued.repositories == [REPO] and self.now < issued.expires
        assert args[-2] == f"https://github.com/{REPO}.git"
        if args[0] == "push":
            self.on_push()
        git(folder, *args[:-2], str(self.source), args[-1])
        if args[0] == "push":
            tip, ref = args[-1].split(":")
            self.refs[ref.removeprefix("refs/heads/")] = tip

    def branch(self, name: str) -> dict[str, Any]:
        protected = name == self.default and self.protected
        return {
            "name": name,
            "protected": protected,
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


def evidence(remote: GitHub) -> dict[str, Any]:
    """What the owner's gate check would record for this remote."""
    review = Fixture(remote.refs[remote.default]).snapshots()[0]
    ref = f"refs/heads/{remote.default}"
    review["default_branch"] = remote.default
    review["protection"] |= {"branch": remote.default}  # pyright: ignore[reportOperatorIssue]
    review["refs"] = {ref: {"sha": remote.refs[remote.default], "workflows": []}}
    review["environments"] = []
    return {name: review for name in ("recorded", "before_install", "handoff")}


MODEL = "vendor/live-model"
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


def live_folder(root: Path, remote: GitHub) -> Path:
    """Everything the owner prepares, for a remote with one small repository."""
    remote.source = root / "source"
    base, _ = commit(remote.source, FILES)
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
    }
    files = {"live": settings, **evidence(remote)}
    for name, data in files.items():
        (folder / f"{name}.json").write_text(json.dumps(data))
    for name in ("router-key", "app.pem"):
        (folder / name).touch(mode=0o600)
        (folder / name).write_text(KEY)
    return folder


@contextmanager
def rehearsal(remote: GitHub, **key: object) -> Generator[Socket]:
    """Both services in memory. The model replays one correct repair."""
    turns = [Reply("".join(repository_turn(i, MODEL)).encode()) for i in range(3)]
    checks = [Reply(key_info(**key)), Reply(zero_retention(MODEL, "vendor"))]
    server = Socket(checks + turns)
    with (
        key_clock(),
        offline(remote),
        patch.object(openrouter_live, "HTTPSConnection", server),
    ):
        yield server
