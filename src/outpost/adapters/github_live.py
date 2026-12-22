"""GitHub.com access as one short-lived App installation on one repository."""

import json
import logging
import os
import subprocess
import time
from base64 import urlsafe_b64encode
from collections.abc import Generator
from contextlib import contextmanager, suppress
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from pydantic import SecretStr

from outpost.adapters.github import InstallationStop

GRANTS = {"contents": "write", "pull_requests": "write", "metadata": "read"}
_SUCCESS = {"GET": 200, "POST": 201, "PUT": 201, "PATCH": 200, "DELETE": 204}
_REPLY_BYTES = 2 << 20
# GitHub can take a few seconds to list a change.
_DELAYS = (0, 1, 2, 4, 8, 8)
_EMPTY_LISTINGS = 3


def _encode(value: bytes) -> bytes:
    return urlsafe_b64encode(value).rstrip(b"=")


def _jwt(app_id: int, key: Path) -> SecretStr:
    """Sign with OpenSSL, so the private key never enters this process."""
    if key.stat().st_mode & 0o077:
        raise InstallationStop("Only you may have access to the App's private key")
    now = int(time.time())
    claims = {"iss": str(app_id), "iat": now - 60, "exp": now + 480}
    header = _encode(b'{"alg":"RS256","typ":"JWT"}')
    data = header + b"." + _encode(json.dumps(claims).encode())
    try:
        signature = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", str(key), "-passin", "pass:"],
            input=data,
            capture_output=True,
            check=True,
            timeout=5,
            env={"PATH": os.environ["PATH"]},
        ).stdout
    except subprocess.SubprocessError:
        raise InstallationStop("Cannot sign with the App's private key") from None
    return SecretStr((data + b"." + _encode(signature)).decode())


def request(
    auth: SecretStr,
    path: str,
    method: str = "GET",
    body: dict[str, object] | None = None,
) -> Any:
    """Raise OSError if a retry could help or the outcome of a write is unknown."""
    connection = HTTPSConnection("api.github.com", timeout=10)
    try:
        connection.request(
            method,
            path,
            None if body is None else json.dumps(body).encode(),
            {
                "User-Agent": "outpost",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2026-03-10",
                "Authorization": "Bearer " + auth.get_secret_value(),
            },
        )
        response = connection.getresponse()
        status = response.status
        # A repeated create or delete answers 422 when the first one worked.
        repeated = status == 422 and method in ("POST", "DELETE")
        if status >= 500 or status == 429 or repeated:
            raise OSError(f"GitHub answered HTTP {status} to {method}")
        if status != _SUCCESS[method]:
            raise InstallationStop(f"GitHub answered HTTP {status} to {method}")
        if response.getheader("Link"):
            raise InstallationStop("GitHub returned more than one page")
        if method == "DELETE":
            return None
        data = response.read(_REPLY_BYTES + 1)
        if len(data) > _REPLY_BYTES:
            raise InstallationStop("Oversized GitHub reply")
        return json.loads(data)
    except HTTPException:
        raise OSError("GitHub connection failed") from None
    finally:
        connection.close()


def installed_scope(
    installation_id: int, app_id: int, key: Path, repository: str
) -> dict[str, Any]:
    """GATE-2: read the actual installation and require the minimum grants."""
    info = request(_jwt(app_id, key), f"/app/installations/{installation_id}")
    scope = {
        "account": info["account"]["login"],
        "selection": info["repository_selection"],
        "repositories": [repository],
        "permissions": info["permissions"],
    }
    expected = {
        "account": repository.split("/")[0],
        "selection": "selected",
        "repositories": [repository],
        "permissions": GRANTS,
    }
    if info["suspended_at"] is not None or scope != expected:
        raise InstallationStop("GATE-2: unexpected installation scope")
    return scope


def check_repositories(token: SecretStr, repository: str) -> None:
    """GATE-2: the installation must cover this repository and no other."""
    found = request(token, "/installation/repositories?per_page=100")
    names = [item["full_name"] for item in found["repositories"]]
    if found["total_count"] != 1 or names != [repository]:
        raise InstallationStop("GATE-2: installation covers another repository")


@contextmanager
def installation_token(
    installation_id: int, app_id: int, key: Path, repository: str
) -> Generator[SecretStr]:
    """Mint one token for an exactly scoped installation. Revoke it on exit."""
    installed_scope(installation_id, app_id, key, repository)
    path = f"/app/installations/{installation_id}/access_tokens"
    issued = request(_jwt(app_id, key), path, "POST")
    token = SecretStr(issued["token"])
    try:
        if issued["permissions"] != GRANTS:
            raise InstallationStop("GATE-2: unexpected token permissions")
        check_repositories(token, repository)
        yield token
    except BaseException:
        try:
            request(token, "/installation/token", "DELETE")
        except (OSError, InstallationStop):
            # Keep the first error, which can name a branch to delete.
            logging.getLogger(__name__).error(
                "GitHub token not revoked. Uninstall the App or wait one hour"
            )
        raise
    request(token, "/installation/token", "DELETE")


def retire(
    token: SecretStr,
    repository: str,
    branch: str,
    *,
    tip: str | None = None,
    number: int | None = None,
) -> None:
    """Close this branch's drafts and delete it, then confirm that both are gone.

    Pass tip unless the branch name is random, to spare anyone else's commits.
    """
    root = f"/repos/{repository}"
    path = f"{root}/git/refs/heads/{quote(branch)}"
    if tip is None:
        # A listing can lag behind the write, so act on the names first.
        with suppress(OSError):
            if number is not None:
                _close(token, root, number)
        with suppress(OSError):
            request(token, path, "DELETE")
    head = f"{repository.split('/')[0]}:{branch}"
    pulls = f"{root}/pulls?{urlencode({'state': 'open', 'head': head})}"
    empty = 0
    for delay in _DELAYS:
        time.sleep(delay)
        try:
            opened = request(token, pulls)
            found = request(token, f"{root}/git/matching-refs/heads/{quote(branch)}")
            refs = [item for item in found if item["ref"] == f"refs/heads/{branch}"]
            empty = 0 if opened or refs else empty + 1
            if empty == _EMPTY_LISTINGS:
                return
            seen = {item["head"]["sha"] for item in opened}
            seen |= {item["object"]["sha"] for item in refs}
            if tip is not None and not seen <= {tip}:
                raise InstallationStop("Another change is on Outpost's branch")
            for pull in opened:
                _close(token, root, pull["number"])
            if refs:
                request(token, path, "DELETE")
        except OSError:
            empty = 0
    raise OSError("GitHub did not confirm the cleanup")


def _close(token: SecretStr, root: str, number: int) -> None:
    request(token, f"{root}/pulls/{number}", "PATCH", {"state": "closed"})
