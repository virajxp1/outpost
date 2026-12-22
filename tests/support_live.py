"""In-memory stand-ins for the two live services. No sockets."""

import json
from collections.abc import Callable, Generator
from contextlib import contextmanager
from importlib.util import module_from_spec, spec_from_file_location
from io import BytesIO
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

from pydantic import SecretStr
from test_repositories import GRANTS, OWNER, REPO, Fixture

from outpost.adapters import github_live
from outpost.adapters.git import git
from outpost.adapters.github import InstallationStop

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
        self.source = Path()
        self.tags: list[str] = []
        self.suspended: str | None = None
        self.on_push: Callable[[], None] = lambda: None

    def __call__(
        self, auth: SecretStr, path: str, method: str = "GET", body: Any = None
    ) -> Any:
        call = f"{method} {urlsplit(path).path}"
        self.calls.append(call)
        if self.deny and self.deny in call:
            raise InstallationStop("denied")
        listing = call.endswith("/pulls") or "/matching-refs/" in call
        if method == "GET" and listing and self.stale:
            self.stale -= 1
            return []
        result = self.answer(method, path, body)
        # The write took effect, but its reply was lost.
        if self.fail and self.fail in call:
            self.fail = ""
            raise OSError("lost")
        return result

    def answer(self, method: str, path: str, body: Any) -> Any:
        url = urlsplit(path)
        route = url.path.removeprefix(f"/repos/{REPO}")
        if method == "GET":
            return self.read(route, parse_qs(url.query))
        return self.write(method, route, body)

    def read(self, route: str, query: dict[str, list[str]]) -> Any:
        match route:
            case "/app/installations/17":
                return {
                    "account": {"login": OWNER},
                    "repository_selection": "selected",
                    "permissions": self.permissions,
                    "suspended_at": self.suspended,
                }
            case "/installation/repositories":
                rows = [{"full_name": name} for name in self.repositories]
                return {"total_count": len(rows), "repositories": rows}
            case "":
                return {"full_name": REPO, "default_branch": self.default}
            case "/tags":
                return self.tags
            case "/branches":
                return [self.branch(name) for name in self.refs]
            case "/pulls":
                return self.pulls_for(query)
            case _ if route.startswith("/git/ref/heads/"):
                return self.ref(route.removeprefix("/git/ref/heads/"))
            case _ if route.startswith("/git/matching-refs/heads/"):
                return self.matching(route.removeprefix("/git/matching-refs/heads/"))
            case _ if route.startswith("/branches/"):
                return self.branch(unquote(route.removeprefix("/branches/")))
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
                return {"token": "issued", "permissions": self.permissions}
            case "DELETE", "/installation":
                return None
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
        assert token.get_secret_value() == "issued"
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
