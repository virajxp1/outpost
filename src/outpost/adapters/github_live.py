"""GitHub.com access as one App installation on one repository.

Every operation creates its own narrow tokens and revokes them.
"""

import json
import logging
import os
import subprocess
import time
from base64 import b64encode, urlsafe_b64encode
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Any, cast
from urllib.parse import quote, urlencode

from pydantic import SecretStr

from outpost.adapters.git import GitUnavailable, git, index_pack, require_commit
from outpost.adapters.github import (
    Base,
    GitHubApp,
    HistoryTooLarge,
    InstallationStop,
    Live,
    NotShown,
    Pull,
    RepositoryPaused,
    Rules,
    Snapshot,
    Target,
    TaskDenied,
)
from outpost.adapters.openssl import OpenSslError, run_openssl
from outpost.kernel.draft_text import place
from outpost.kernel.validation import TASK_REF
from outpost.private import private_regular

API_VERSION = "2026-03-10"
MANY_PAGES = "GitHub returned more than one page"
OVERSIZED = "Oversized GitHub reply"
_MORE = "GATE-2: installation covers another repository"
# Only `outpost repo check` needs these three so far.
_READS = {"checks": "read", "statuses": "read", "deployments": "read"}
GRANTS = {"contents": "write", "pull_requests": "write", "metadata": "read"} | _READS
# What each token may do. None ever holds all of GRANTS.
_METADATA = {"metadata": "read"}
_READ = _METADATA | {"contents": "read"}
_LIST = _READ | {"pull_requests": "read"}
_PUSH = _METADATA | {"contents": "write"}
_DRAFT = _READ | {"pull_requests": "write"}
_REMOVE = _PUSH | {"pull_requests": "write"}
_END_SECONDS = 60
_TRANSFER_SECONDS = 30
# With less than this in that time, call it an outage. New tasks refuse a larger base.
_LARGE_BYTES = 16 << 20
_SUCCESS = {"GET": 200, "POST": 201, "PUT": 201, "PATCH": 200, "DELETE": 204}
_REPLY_BYTES = 2 << 20
# GitHub can take a few seconds to list a change.
_DELAYS = (0, 1, 2, 4, 8, 8)
_EMPTY_LISTINGS = 3
# GitHub can refuse a new token for a few seconds.
_SETTLE = (0, 1, 2, 3)
_NOT_REVOKED = "GitHub token not revoked. Uninstall the App or wait one hour"


class _TimedOut(OSError):
    """Git was still busy when its time was up."""


class Rejected(OSError):
    """GitHub answered 422 to a write, so this request changed nothing."""


class OutOfReach(Rejected):
    """GitHub issues no such token, so the App lacks the repository or the access."""


def refuse_outpost(repository: str) -> None:
    if repository.lower() == "virajxp1/outpost":
        raise ValueError("Outpost is never a target")


def _encode(value: bytes) -> bytes:
    return urlsafe_b64encode(value).rstrip(b"=")


def _jwt(app_id: int, key: Path) -> SecretStr:
    """Sign with OpenSSL, so the private key never enters this process."""
    try:
        private_regular(key)
    except FileNotFoundError:
        raise RepositoryPaused("app.pem is missing") from None
    except PermissionError:
        raise InstallationStop(
            "Only you may have access to the App's private key"
        ) from None
    now = int(time.time())
    claims = {"iss": str(app_id), "iat": now - 60, "exp": now + 480}
    header = _encode(b'{"alg":"RS256","typ":"JWT"}')
    data = header + b"." + _encode(json.dumps(claims).encode())
    try:
        signature = run_openssl(
            ["dgst", "-sha256", "-sign", str(key), "-passin", "pass:"],
            input=data,
            timeout=5,
            error="Cannot sign with the App's private key",
        )
    except OpenSslError:
        raise RepositoryPaused("Cannot sign with the App's private key") from None
    return SecretStr((data + b"." + _encode(signature)).decode())


def _as_app(
    app_id: int,
    key: Path,
    path: str,
    method: str = "GET",
    body: dict[str, object] | None = None,
) -> Any:
    """Send one request that the App signs.

    A signature lasts minutes and can expire if the computer sleeps before the
    request leaves. GitHub then did nothing, so sign again once.
    """
    for last in (False, True):
        signed = _jwt(app_id, key)
        try:
            return request(signed, path, method, body)
        except InstallationStop as error:
            if error.reason in (MANY_PAGES, OVERSIZED):
                # The App's access is unknown, as after any malformed reply.
                raise InstallationStop(f"GATE-2: {error.reason}") from None
            if last or not _refused(error):
                raise _no_answer(error) from None
    raise AssertionError("unreachable")


def _no_answer(error: InstallationStop) -> RepositoryPaused:
    """A reply that shows nothing is unsafe, but it is no sign of excess access."""
    odd = any(code in error.reason for code in ("HTTP 403", "HTTP 404"))
    return (NotShown if odd else RepositoryPaused)(error.reason)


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
                "X-GitHub-Api-Version": API_VERSION,
                "Authorization": "Bearer " + auth.get_secret_value(),
            },
        )
        response = connection.getresponse()
        status = response.status
        # A repeated create or delete answers 422 when the first one worked.
        repeated = status == 422 and method in ("POST", "DELETE")
        # A rate limit can also answer 403. It says nothing about the safeguards.
        limited = status == 403 and (
            response.getheader("Retry-After") is not None
            or response.getheader("X-RateLimit-Remaining") == "0"
        )
        if status == 403 and not limited:
            body_bytes = response.read(_REPLY_BYTES + 1)
            text = body_bytes.lower()
            limited = any(
                phrase in text
                for phrase in (
                    b"rate limit",
                    b"secondary rate",
                    b"abuse detection",
                    b"too many requests",
                )
            )
        if repeated:
            raise Rejected(f"GitHub answered HTTP {status} to {method}")
        if status >= 500 or status == 429 or limited:
            raise OSError(f"GitHub answered HTTP {status} to {method}")
        if status != _SUCCESS[method]:
            raise InstallationStop(f"GitHub answered HTTP {status} to {method}")
        if response.getheader("Link"):
            raise InstallationStop(MANY_PAGES)
        if method == "DELETE":
            return None
        data = response.read(_REPLY_BYTES + 1)
        if len(data) > _REPLY_BYTES:
            raise InstallationStop(OVERSIZED)
        try:
            return json.loads(data)
        except ValueError:  # A dropped connection can shorten the body.
            raise OSError("GitHub sent an incomplete reply") from None
    except HTTPException:
        raise OSError("GitHub connection failed") from None
    finally:
        connection.close()


def _refused(error: InstallationStop) -> bool:
    """True if GitHub does not accept the token: not yet, or not any more."""
    return "HTTP 401" in error.reason


def _use(
    token: SecretStr,
    path: str,
    method: str = "GET",
    body: dict[str, object] | None = None,
) -> Any:
    """Send one request of an operation with its short token.

    A dead token says nothing about the rules, so another operation may try again
    with a new one. Any other refusal pauses the repository. Never repeat a write.
    """
    for delay in _SETTLE if method == "GET" else (0,):
        time.sleep(delay)
        try:
            return request(token, path, method, body)
        except InstallationStop as error:
            if not _refused(error):
                raise _no_answer(error) from None
    raise OSError("GitHub does not accept this operation's token")


def _revoke(token: SecretStr) -> None:
    gone = False
    try:
        for delay in _SETTLE:
            time.sleep(delay)
            try:
                request(token, "/installation/token", "DELETE")
                return
            except OSError:
                gone = False  # The reply may be lost, so ask again.
            except InstallationStop as error:
                gone = _refused(error)
                if not gone:
                    break
        if gone:
            return  # Still unknown after some seconds, so it has ended.
    except KeyboardInterrupt:
        logging.getLogger(__name__).error(_NOT_REVOKED)
        raise
    logging.getLogger(__name__).error(_NOT_REVOKED)
    raise OSError(_NOT_REVOKED)


def lacks_reads(permissions: object) -> bool:
    """True if nothing but some of the later read permissions is missing."""
    return (
        isinstance(permissions, dict)
        and permissions != GRANTS
        and _READS | cast(dict[str, object], permissions) == GRANTS
    )


def installed_scope(
    installation_id: int, app_id: int, key: Path, repository: str
) -> dict[str, Any]:
    """GATE-2: read the actual installation and require exactly the agreed grants."""
    raw = read_installation(installation_id, app_id, key)
    if not isinstance(raw, dict):
        raise InstallationStop("GATE-2: malformed installation reply")
    info = cast(dict[str, Any], raw)
    account = info.get("account")
    admin = cast(dict[str, Any], account) if isinstance(account, dict) else {}
    login = admin.get("login")
    selection = info.get("repository_selection")
    permissions = info.get("permissions")
    if (
        "suspended_at" not in info
        or not isinstance(login, str)
        or not isinstance(selection, str)
        or not isinstance(permissions, dict)
        or not all(
            isinstance(level, str)
            for level in cast(dict[str, Any], permissions).values()
        )
    ):
        raise InstallationStop("GATE-2: malformed installation reply")
    grants = cast(dict[str, Any], permissions)
    scope = {
        "account": login,
        "selection": selection,
        "repositories": [repository],
        "permissions": grants,
    }
    expected = {
        "account": repository.split("/")[0],
        "selection": "selected",
        "repositories": [repository],
        "permissions": GRANTS,
    }
    if lacks_reads(grants):
        if scope | {"permissions": GRANTS} == expected:
            raise RepositoryPaused(
                "The App lacks agreed read access. In the App's settings set Checks, "
                "Commit statuses and Deployments to read-only and change nothing "
                "else. Then accept the change at "
                "https://github.com/settings/installations"
            )
    if scope != expected:
        if _within(scope, expected):
            raise RepositoryPaused("The App has less access than agreed")
        raise InstallationStop("GATE-2: unexpected installation scope")
    if info["suspended_at"] is not None:
        raise RepositoryPaused(
            "The App's installation is suspended. Unsuspend it at "
            "https://github.com/settings/installations"
        )
    return scope


def _within(scope: dict[str, Any], expected: dict[str, Any]) -> bool:
    """True if only permissions differ and none is wider than agreed."""
    if scope | {"permissions": GRANTS} != expected:
        return False
    levels = {"read": 1, "write": 2}
    return all(
        level in levels and levels[level] <= levels.get(GRANTS.get(name, ""), 0)
        for name, level in scope["permissions"].items()
    )


def check_repositories(
    token: SecretStr, repository: str, repository_id: int | None = None
) -> int:
    """GATE-2: require this repository and no other. Return its ID.

    Pass a token for the whole installation. A narrower one hides the others.
    With the agreed ID, a new name for the same repository only pauses it.
    """
    try:
        found = _use(token, "/installation/repositories?per_page=100")
    except RepositoryPaused as error:
        if error.reason in (MANY_PAGES, OVERSIZED):
            raise InstallationStop(_MORE) from None
        raise
    if not isinstance(found, dict):
        raise InstallationStop("GATE-2: malformed repository reply")
    data = cast(dict[str, Any], found)
    try:
        rows = [
            (item["full_name"], item["id"])
            for item in cast(list[dict[str, Any]], data["repositories"])
        ]
        total = data["total_count"]
    except (KeyError, TypeError):
        raise InstallationStop("GATE-2: malformed repository reply") from None
    if (total, rows) == (0, []):
        raise RepositoryPaused("The App is not installed on this repository")
    if total != 1 or len(rows) != 1:
        raise InstallationStop(_MORE)
    name, number = rows[0]
    if type(number) is not int:
        raise InstallationStop("GATE-2: malformed repository reply")
    if name != repository:
        if number == repository_id:
            raise RepositoryPaused("The repository was renamed on GitHub")
        raise InstallationStop(_MORE)
    return number


@contextmanager
def _listing(
    installation_id: int,
    app_id: int,
    key: Path,
    repository: str,
    repository_id: int | None = None,
) -> Generator[tuple[SecretStr, int]]:
    """Check the scope. Yield a token that can only list it and the repository's ID."""
    missing = None
    try:
        installed_scope(installation_id, app_id, key, repository)
    except RepositoryPaused as error:
        missing = error  # A second repository still outranks missing access.
    try:
        with _scoped(installation_id, app_id, key, _METADATA, None) as token:
            number = check_repositories(token, repository, repository_id)
            if missing is not None:
                raise missing
            yield token, number
    except RepositoryPaused:
        if missing is not None:  # It names the fix. A refused token does not.
            raise missing from None
        raise


@contextmanager
def installation_token(
    installation_id: int, app_id: int, key: Path, repository: str
) -> Generator[SecretStr]:
    """For the owner's checks: a token that can also remove drafts and branches."""
    app = (installation_id, app_id, key)
    with _listing(*app, repository) as (_, number):
        pass
    with _scoped(*app, _REMOVE, number) as token:
        check_repositories(token, repository)  # Waits until GitHub knows the token.
        yield token


@contextmanager
def metadata_token(
    installation_id: int, app_id: int, key: Path, repository_id: int
) -> Generator[SecretStr]:
    """Mint a token that can only read one repository's metadata."""
    with _scoped(installation_id, app_id, key, _METADATA, repository_id) as token:
        yield token


def read_installation(installation_id: int, app_id: int, key: Path) -> object:
    """Return the App's own unverified view of one installation."""
    return _as_app(app_id, key, f"/app/installations/{installation_id}")


def _exact(
    issued: dict[str, Any], permissions: dict[str, str], repository_id: int | None
) -> bool:
    if issued.get("permissions") != permissions:
        return False
    if repository_id is None:
        return True
    rows = issued.get("repositories")
    if not isinstance(rows, list) or len(cast(list[Any], rows)) != 1:
        return False
    row = cast(list[Any], rows)[0]
    return isinstance(row, dict) and cast(dict[str, Any], row).get("id") == (
        repository_id
    )


@contextmanager
def _scoped(
    installation_id: int,
    app_id: int,
    key: Path,
    permissions: dict[str, str],
    repository_id: int | None,
) -> Generator[SecretStr]:
    """Mint a token with exactly this access. Revoke it on exit.

    Without an ID it reaches every installed repository. Use that only to list them.
    """
    path = f"/app/installations/{installation_id}/access_tokens"
    body: dict[str, object] = {"permissions": permissions}
    if repository_id is not None:
        body["repository_ids"] = [repository_id]
    try:
        issued = _as_app(app_id, key, path, "POST", body)
    except Rejected as error:  # GitHub issued no token, so none was lost.
        raise OutOfReach(str(error)) from None
    except (OSError, KeyboardInterrupt):
        logging.getLogger(__name__).error(
            "GitHub token reply was lost. Uninstall the App or wait one hour"
        )
        raise
    if not isinstance(issued, dict):
        raise InstallationStop("GATE-2: malformed token reply")
    issued_data = cast(dict[str, Any], issued)
    value = issued_data.get("token")
    if not isinstance(value, str) or not value:
        raise InstallationStop("GATE-2: malformed token reply")
    token = SecretStr(value)
    try:
        if not _exact(issued_data, permissions, repository_id):
            raise InstallationStop("GATE-2: GitHub issued a token with other access")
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


@dataclass(frozen=True)
class _Reader:
    """The tokens of one operation that reads one repository."""

    listing: SecretStr = field(repr=False)
    token: SecretStr = field(repr=False)


@dataclass
class _Transport:
    number: int
    app_id: int
    key: Path = field(repr=False)
    repository_id: int
    rules: Rules = field(repr=False)
    previous: Snapshot | None = None
    previous_key: tuple[str, str] | None = None
    ended: bool = False
    busy: Lock = field(default_factory=Lock, repr=False)

    @contextmanager
    def _operation(self) -> Generator[tuple[int, int, Path]]:
        with self.busy:
            if self.ended:
                raise OSError("GitHub access has ended")
            try:
                yield self.number, self.app_id, self.key
            except OutOfReach:
                raise RepositoryPaused(
                    "The App cannot reach this repository with the agreed access"
                ) from None

    @contextmanager
    def reading(
        self, repository: str, permissions: dict[str, str]
    ) -> Generator[_Reader]:
        with (
            self._operation() as app,
            _listing(*app, repository, self.repository_id) as (listing, number),
        ):
            if number != self.repository_id:
                raise RepositoryPaused("Another repository now has this name")
            with _scoped(*app, permissions, number) as token:
                yield _Reader(listing, token)

    def end(self) -> None:
        """Let a running operation revoke its tokens. Start no other."""
        self.ended = True
        if self.busy.acquire(timeout=_END_SECONDS):
            self.busy.release()
        else:
            logging.getLogger(__name__).error(_NOT_REVOKED)

    def public(self, repository: str) -> None:
        """Three requests: create a token, read the repository, revoke the token."""
        with (
            self._operation() as app,
            _scoped(*app, _METADATA, self.repository_id) as token,
        ):
            self.rules.public(_reads(token))

    def inspect(self, repository: str, ref: str | None) -> Live:
        with self.reading(repository, _READ) as reader:
            return self._review(reader, repository, ref)

    def _review(self, reader: _Reader, repository: str, ref: str | None) -> Live:
        """Read the App's access again too, since it can change at any time."""
        installed_scope(self.number, self.app_id, self.key, repository)
        check_repositories(reader.listing, repository, self.repository_id)
        return self.rules.review(_reads(reader.token), ref)

    def fetch(self, repository: str, base: Base) -> bytes:
        try:
            with _workspace() as path:
                with self.reading(repository, _READ) as reader:
                    live = self._review(reader, repository, None)
                    wanted = {live.tip}
                    if base.ref != "refs/heads/" + live.default:
                        wanted.add(base.commit)
                    _download(path, reader.token, repository, *sorted(wanted))
                self.rules.history(path, base.origin, live.tip)
                git(path, "update-ref", base.ref, base.commit)
                return git(path, "bundle", "create", "--version=2", "-", base.ref)
        except GitUnavailable:
            raise OSError("Git transfer unavailable") from None

    def snapshot(self, repository: str, ref: str) -> Snapshot:
        with self.reading(repository, _LIST) as reader:
            live = self._review(reader, repository, ref)
            pulls = self._pulls(reader.token, repository, ref)
            if live != self._review(reader, repository, ref):
                raise OSError("Inconsistent inventory")
        self.previous = Snapshot(live, pulls)
        self.previous_key = (repository, ref)
        return self.previous

    def _pulls(self, token: SecretStr, repository: str, ref: str) -> tuple[Pull, ...]:
        params = urlencode(
            dict(
                state="all",
                head=repository.split("/")[0] + ":" + ref.removeprefix("refs/heads/"),
                per_page=100,
            )
        )
        pulls = _use(token, f"/repos/{repository}/pulls?{params}")
        if type(pulls) is not list:
            raise RepositoryPaused("GitHub sent no list of pull requests")
        rows = cast(list[dict[str, Any]], pulls)
        try:
            if any(p["auto_merge"] is not None for p in rows if p["state"] == "open"):
                raise TaskDenied("Someone turned on auto-merge for the draft")
            return tuple(
                Pull(
                    p["head"]["repo"]["full_name"],
                    "refs/heads/" + p["head"]["ref"],
                    p["head"]["sha"],
                    p["base"]["ref"],
                    p["number"],
                    p["base"]["repo"]["full_name"],
                    p["draft"],
                    p["state"] == "open",
                )
                for p in rows
            )
        except (KeyError, TypeError):
            raise RepositoryPaused("GitHub sent a malformed pull request") from None

    def apply(self, target: Target, bundle: bytes | None) -> None:
        if target.draft is not None and bundle is None:
            raise OSError("Publication changed")
        self._write(target, bundle)

    def describe(self, target: Target) -> bool:
        if target.draft is None or not target.text:
            raise OSError("Publication changed")
        return self._write(target, None)

    def _write(self, target: Target, bundle: bytes | None) -> bool:
        writes = _DRAFT if bundle is None else _PUSH
        previous = self.previous
        if (
            not TASK_REF.fullmatch(target.ref)
            or target.ref == "refs/heads/" + target.default
            or not previous
            or self.previous_key != (target.repository, target.ref)
            or previous.pulls != ((target.draft,) if target.draft else ())
            or (previous.live.default, previous.live.head)
            != (target.default, target.head)
        ):
            raise OSError("Publication changed")
        if bundle is None and target.head != target.tip:
            raise TaskDenied("The branch does not hold the tested commit")
        try:
            with _workspace() as path:
                return self._apply(path, writes, target, bundle, previous)
        except GitUnavailable:
            raise OSError("Git transfer unavailable") from None

    def _same_pulls(self, reader: _Reader, target: Target, previous: Snapshot) -> None:
        if previous.pulls != self._pulls(reader.token, target.repository, target.ref):
            raise OSError("Publication changed")

    def _apply(
        self,
        path: Path,
        writes: dict[str, str],
        target: Target,
        bundle: bytes | None,
        previous: Snapshot,
    ) -> bool:
        """Return False if the text of the draft cannot take the new section."""
        app = (self.number, self.app_id, self.key)
        if bundle is not None:
            _unpack(path, target, bundle)
        with self.reading(target.repository, _LIST) as reader:
            # This also waits until GitHub knows the token, which Git does not.
            self._same_pulls(reader, target, previous)
            wanted = {previous.live.tip}
            if bundle is None:
                wanted.add(target.tip)
            # The slow checks come first. They judge exact commits, and the last
            # review below refuses to go on if a branch has left them.
            _download(path, reader.token, target.repository, *sorted(wanted))
            self.rules.change(path, target, previous.live.tip)
            # Create the write token before the last review, which must sit next
            # to the write.
            with _scoped(*app, writes, self.repository_id) as token:
                self._same_pulls(reader, target, previous)
                if previous.live != self._review(reader, target.repository, target.ref):
                    raise OSError("Publication changed")
                if target.draft and bundle is None:
                    return _update_text(token, target)
                if bundle is None:
                    _open_draft(token, target)
                else:
                    _network(
                        path,
                        token,
                        "push",
                        f"--force-with-lease={target.ref}:{target.head or ''}",
                        f"https://github.com/{target.repository}.git",
                        f"{target.tip}:{target.ref}",
                    )
        return True


def _unpack(path: Path, target: Target, bundle: bytes) -> None:
    header = f"# v2 git bundle\n{target.tip} {target.ref}\n\n".encode()
    if not bundle.startswith(header + b"PACK"):
        raise TaskDenied("Unexpected publication artifact")
    index_pack(path, bundle, len(header))
    start = target.head or target.base
    require_commit(path, target.tip)
    require_commit(path, start)
    git(path, "merge-base", "--is-ancestor", start, target.tip)


def _reads(token: SecretStr) -> Callable[[str], object]:
    return lambda path: cast(object, _use(token, "/" + path))


def _draft_ok(pull: dict[str, Any], target: Target) -> bool:
    number, head, base = pull.get("number"), pull.get("head"), pull.get("base")
    if (
        pull.get("draft") is not True
        or pull.get("state") != "open"
        or type(number) is not int
        or number < 1
        or not isinstance(head, dict)
        or not isinstance(base, dict)
    ):
        return False
    head_data, base_data = cast(dict[str, Any], head), cast(dict[str, Any], base)
    head_repo, base_repo = head_data.get("repo"), base_data.get("repo")
    return (
        head_data.get("sha") == target.tip
        and head_data.get("ref") == target.ref.removeprefix("refs/heads/")
        and isinstance(head_repo, dict)
        and cast(dict[str, Any], head_repo).get("full_name") == target.repository
        and base_data.get("ref") == target.default
        and isinstance(base_repo, dict)
        and cast(dict[str, Any], base_repo).get("full_name") == target.repository
    )


def _open_draft(token: SecretStr, target: Target) -> None:
    text: dict[str, object] = {"body": target.text} if target.text else {}
    created = _use(
        token,
        f"/repos/{target.repository}/pulls",
        "POST",
        text
        | dict[str, object](
            draft=True,
            title="Outpost task",
            head=target.ref.removeprefix("refs/heads/"),
            base=target.default,
        ),
    )
    if isinstance(created, dict) and _draft_ok(cast(dict[str, Any], created), target):
        return
    if isinstance(created, dict):
        number = cast(dict[str, Any], created).get("number")
        if type(number) is int:
            with suppress(OSError, InstallationStop):
                _close(token, f"/repos/{target.repository}", number)
    raise OSError("GitHub did not confirm the draft")


_MAX_TEXT = 65_536  # GitHub refuses a longer text of a pull request.


def _update_text(token: SecretStr, target: Target) -> bool:
    """Send only the text. GitHub cannot make this depend on the text just read."""
    assert target.draft is not None and target.text is not None
    path = f"/repos/{target.repository}/pulls/{target.draft.number}"
    pull = _use(token, path)
    if not isinstance(pull, dict) or not _draft_ok(cast(dict[str, Any], pull), target):
        raise OSError("Publication changed")
    old = cast(dict[str, Any], pull).get("body")
    new = place(old if isinstance(old, str) else None, target.text)
    if new is None or len(new) > _MAX_TEXT:
        return False
    if new != old:
        _use(token, path, "PATCH", {"body": new})
    return True


@contextmanager
def _workspace() -> Generator[Path]:
    with TemporaryDirectory() as folder:
        path = Path(folder)
        git(path, "init", "--bare", "--template=", "--object-format=sha1")
        yield path


def _download(path: Path, token: SecretStr, repository: str, *commits: str) -> None:
    """Fetch exact commits, so a branch that moves meanwhile does not matter.

    Try twice. Git may learn of a new token later, and a worker asks only once.
    Raise HistoryTooLarge if the time ran out while much data was coming.
    """
    source = f"https://github.com/{repository}.git"
    options = ("--no-tags", "--no-recurse-submodules", "--no-write-fetch-head")
    for last in (False, True):
        before = _received(path)
        try:
            _network(path, token, "fetch", *options, source, *commits)
            return
        except _TimedOut:
            if _received(path) - before > _LARGE_BYTES:
                raise HistoryTooLarge from None
            if last:
                raise
        except OSError:
            if last:
                raise
        time.sleep(2)


def _received(path: Path) -> int:
    """Git keeps what arrived in a temporary pack, also after it was stopped."""
    return sum(pack.stat().st_size for pack in path.glob("objects/pack/*"))


def _network(path: Path, token: SecretStr, *args: str) -> None:
    """Pass the token in the environment, which other users cannot read."""
    basic = b64encode(("x-access-token:" + token.get_secret_value()).encode()).decode()
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(path),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "https",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.extraHeader",
        "GIT_CONFIG_VALUE_0": "Authorization: Basic " + basic,
    }
    try:
        subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "http.followRedirects=false",
                "-c",  # Always store a pack, which shows how much arrived.
                "fetch.unpackLimit=1",
                *args,
            ],
            cwd=path,
            env=env,
            input=b"",
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=_TRANSFER_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise _TimedOut("Git transfer unavailable") from None
    except (OSError, subprocess.SubprocessError):
        raise OSError("Git transfer unavailable") from None


@contextmanager
def installation(
    installation_id: int,
    app_id: int,
    key: Path,
    repository: str,
    repository_id: int,
    rules: Rules,
) -> Generator[GitHubApp]:
    """Serve one repository. The rules decide what may happen to it."""
    transport = _Transport(installation_id, app_id, key, repository_id, rules)
    with transport.reading(repository, _READ):
        pass  # Refuse a wrong App before the core starts.
    try:
        yield GitHubApp(installation_id, transport)
    finally:
        transport.end()
