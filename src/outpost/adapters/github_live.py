"""GitHub.com access as one short-lived App installation on one repository."""

import json
import logging
import os
import stat
import subprocess
import time
from base64 import urlsafe_b64encode
from collections.abc import Generator
from contextlib import contextmanager, suppress
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from typing import Any, cast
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
    try:
        info = key.lstat()
    except FileNotFoundError:
        raise InstallationStop("Missing App private key") from None
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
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
        try:
            return json.loads(data)
        except ValueError:  # A dropped connection can shorten the body.
            raise OSError("GitHub sent an incomplete reply") from None
    except HTTPException:
        raise OSError("GitHub connection failed") from None
    finally:
        connection.close()


def _revoke(token: SecretStr) -> None:
    try:
        request(token, "/installation/token", "DELETE")
    except (OSError, InstallationStop):
        logging.getLogger(__name__).error(
            "GitHub token not revoked. Uninstall the App or wait one hour"
        )
        raise OSError(
            "GitHub token not revoked. Uninstall the App or wait one hour"
        ) from None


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
    try:
        issued = request(_jwt(app_id, key), path, "POST")
    except (OSError, KeyboardInterrupt):
        logging.getLogger(__name__).error(
            "GitHub token reply was lost. Uninstall the App or wait one hour"
        )
        raise
    token = SecretStr(issued["token"])
    try:
        if issued["permissions"] != GRANTS:
            raise InstallationStop("GATE-2: unexpected token permissions")
        check_repositories(token, repository)
        yield token
    except BaseException:
        try:
            _revoke(token)
        except OSError:
            pass  # Keep the first error, which can name a branch to delete.
        raise
    _revoke(token)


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
    deleted = False
    if tip is None:
        # A listing can lag behind the write, so act on the names first.
        with suppress(OSError, InstallationStop):
            if number is not None:
                _close(token, root, number)
        deleted = _drop_ref(token, path)
    head = f"{repository.split('/')[0]}:{branch}"
    pulls = f"{root}/pulls?{urlencode({'state': 'open', 'head': head})}"
    _confirm_cleanup(token, root, branch, pulls, path, tip, deleted)


def _confirm_cleanup(
    token: SecretStr,
    root: str,
    branch: str,
    pulls: str,
    path: str,
    tip: str | None,
    deleted: bool,
) -> None:
    verified = tip is None
    empty = 0
    clean = 0
    had_error = False
    for delay in _DELAYS:
        time.sleep(delay)
        try:
            if verified and not deleted:
                deleted = _drop_ref(token, path)
            opened, refs, seen = _cleanup_state(token, root, branch, pulls)
            if tip is not None and not seen <= {tip}:
                raise InstallationStop("Another change is on Outpost's branch")
            if not opened and not refs:
                empty, clean, done = _empty_step(deleted, tip, verified, empty, clean)
                if done:
                    return
                continue
            empty = 0
            clean = 0
            verified = True
            close_error = _close_pulls(token, root, opened)
            if refs or not deleted:
                deleted = _drop_ref(token, path)
            if close_error is not None:
                raise close_error
        except OSError:
            empty = 0
            clean = 0
            had_error = True
    if (
        tip is not None
        and not verified
        and clean > 0
        and not had_error
        and _ref_absent(token, root, branch)
    ):
        return
    raise OSError("GitHub did not confirm the cleanup")


def _empty_step(
    deleted: bool,
    tip: str | None,
    verified: bool,
    empty: int,
    clean: int,
) -> tuple[int, int, bool]:
    if deleted:
        empty += 1
        return empty, clean, empty == _EMPTY_LISTINGS
    if tip is not None and not verified:
        return 0, clean + 1, False
    return 0, 0, False


def _ref_absent(token: SecretStr, root: str, branch: str) -> bool:
    try:
        request(token, f"{root}/git/ref/heads/{quote(branch)}")
        return False
    except InstallationStop as error:
        if "HTTP 404" in str(error):
            return True
        raise


def _close_pulls(
    token: SecretStr, root: str, opened: list[dict[str, Any]]
) -> Exception | None:
    close_error: Exception | None = None
    for pull in opened:
        try:
            _close(token, root, pull["number"])
        except (OSError, InstallationStop) as error:
            if close_error is None:
                close_error = error
    return close_error


def _cleanup_state(
    token: SecretStr, root: str, branch: str, pulls: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], set[str]]:
    opened = request(token, pulls)
    found = request(token, f"{root}/git/matching-refs/heads/{quote(branch)}")
    if type(opened) is not list or type(found) is not list:
        raise OSError("Unexpected cleanup reply")
    rows = cast(list[dict[str, Any]], opened)
    refs = cast(list[dict[str, Any]], found)
    try:
        matching = [item for item in refs if item["ref"] == f"refs/heads/{branch}"]
        seen = {str(pull["head"]["sha"]) for pull in rows}
        seen |= {str(item["object"]["sha"]) for item in matching}
    except (KeyError, TypeError):
        raise OSError("Unexpected cleanup reply") from None
    return rows, matching, seen


def _drop_ref(token: SecretStr, path: str) -> bool:
    """Delete one ref. A 422 means it is already gone after a lost reply."""
    try:
        request(token, path, "DELETE")
        return True
    except InstallationStop:
        raise
    except OSError as error:
        return "HTTP 422" in str(error) or str(error).strip() == "422"


def _close(token: SecretStr, root: str, number: int) -> None:
    request(token, f"{root}/pulls/{number}", "PATCH", {"state": "closed"})
