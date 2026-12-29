"""GitHub.com access as one App installation on one repository.

Every operation creates its own narrow tokens and revokes them.
"""

import json
import logging
import os
import subprocess
import time
from base64 import b64encode, urlsafe_b64encode
from collections.abc import Generator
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
    AccessMissing,
    GitHubApp,
    InstallationStop,
    Pull,
    RepositoryDenied,
    Snapshot,
    Target,
)
from outpost.adapters.openssl import OpenSslError, run_openssl
from outpost.kernel.validation import TASK_REF
from outpost.private import private_regular

API_VERSION = "2026-03-10"
MANY_PAGES = "GitHub returned more than one page"
# Only `outpost repo check` asks for these three so far.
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
_LIMITS = "GATE-2: expected one reviewed branch and exact write grants"
_SUCCESS = {"GET": 200, "POST": 201, "PUT": 201, "PATCH": 200, "DELETE": 204}
_REPLY_BYTES = 2 << 20
# GitHub can take a few seconds to list a change.
_DELAYS = (0, 1, 2, 4, 8, 8)
_EMPTY_LISTINGS = 3
# GitHub can refuse a new token for a few seconds.
_SETTLE = (0, 1, 2, 3)
_NOT_REVOKED = "GitHub token not revoked. Uninstall the App or wait one hour"


class Rejected(OSError):
    """GitHub answered 422 to a write, so this request changed nothing."""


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
        raise InstallationStop("Missing App private key") from None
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
        raise InstallationStop("Cannot sign with the App's private key") from None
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
    try:
        return request(_jwt(app_id, key), path, method, body)
    except InstallationStop as error:
        if not _refused(error):
            raise
    return request(_jwt(app_id, key), path, method, body)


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
            raise InstallationStop("Oversized GitHub reply")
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

    A dead token says nothing about the safeguards, so another operation may
    try again with a new one. Never repeat a write here.
    """
    for delay in _SETTLE if method == "GET" else (0,):
        time.sleep(delay)
        try:
            return request(token, path, method, body)
        except InstallationStop as error:
            if not _refused(error):
                raise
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
    if info["suspended_at"] is None and lacks_reads(grants):
        if scope | {"permissions": GRANTS} == expected:
            raise AccessMissing(
                "The App lacks agreed read access. In the App's settings set Checks, "
                "Commit statuses and Deployments to read-only and change nothing "
                "else. Then accept the change at "
                "https://github.com/settings/installations"
            )
    if info["suspended_at"] is not None or scope != expected:
        raise InstallationStop("GATE-2: unexpected installation scope")
    return scope


def check_repositories(token: SecretStr, repository: str) -> int:
    """GATE-2: require this repository and no other. Return its ID.

    Pass a token for the whole installation. A narrower one hides the others.
    """
    found = _use(token, "/installation/repositories?per_page=100")
    if not isinstance(found, dict):
        raise InstallationStop("GATE-2: malformed repository reply")
    data = cast(dict[str, Any], found)
    rows = data.get("repositories")
    if not isinstance(rows, list):
        raise InstallationStop("GATE-2: malformed repository reply")
    raw_rows = cast(list[Any], rows)
    if not all(isinstance(item, dict) for item in raw_rows):
        raise InstallationStop("GATE-2: malformed repository reply")
    try:
        rows = [
            (item["full_name"], item["id"])
            for item in cast(list[dict[str, Any]], raw_rows)
        ]
    except (KeyError, TypeError):
        raise InstallationStop("GATE-2: malformed repository reply") from None
    if data.get("total_count") != 1 or [name for name, _ in rows] != [repository]:
        raise InstallationStop("GATE-2: installation covers another repository")
    number = rows[0][1]
    if type(number) is not int:
        raise InstallationStop("GATE-2: malformed repository reply")
    return number


@contextmanager
def _listing(
    installation_id: int, app_id: int, key: Path, repository: str
) -> Generator[tuple[SecretStr, int]]:
    """Check the scope. Yield a token that can only list it and the repository's ID."""
    missing = None
    try:
        installed_scope(installation_id, app_id, key, repository)
    except AccessMissing as error:
        missing = error  # A second repository still outranks a missing read.
    with _scoped(installation_id, app_id, key, _METADATA, None) as token:
        number = check_repositories(token, repository)
        if missing is not None:
            raise missing
        yield token, number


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
    except Rejected:
        raise  # GitHub issued no token, so none was lost.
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
    repository_id: int


@dataclass
class _Transport:
    number: int
    app_id: int
    key: Path = field(repr=False)
    evidence: dict[str, Any] = field(repr=False)
    previous: Snapshot | None = None
    previous_key: tuple[str, str] | None = None
    ended: bool = False
    busy: Lock = field(default_factory=Lock, repr=False)

    @contextmanager
    def reading(
        self, repository: str, permissions: dict[str, str]
    ) -> Generator[_Reader]:
        app = (self.number, self.app_id, self.key)
        with self.busy:
            if self.ended:
                raise OSError("GitHub access has ended")
            with (
                _listing(*app, repository) as (listing, number),
                _scoped(*app, permissions, number) as token,
            ):
                yield _Reader(listing, token, number)

    def end(self) -> None:
        """Let a running operation revoke its tokens. Start no other."""
        self.ended = True
        if self.busy.acquire(timeout=_END_SECONDS):
            self.busy.release()
        else:
            logging.getLogger(__name__).error(_NOT_REVOKED)

    def inspect(self, repository: str) -> dict[str, Any]:
        with self.reading(repository, _READ) as reader:
            return self._inspect(reader, repository)

    def _inspect(self, reader: _Reader, repository: str) -> dict[str, Any]:
        token = reader.token
        installed = installed_scope(self.number, self.app_id, self.key, repository)
        check_repositories(reader.listing, repository)
        root = f"/repos/{repository}"
        repo = _use(token, root)
        reviewed = self.evidence["handoff"]
        branch = reviewed["default_branch"]
        tags = _use(token, root + "/tags?per_page=100")
        if (
            not isinstance(repo, dict)
            or not isinstance(tags, list)
            or tags != []
            or cast(dict[str, Any], repo).get("full_name") != repository
            or cast(dict[str, Any], repo).get("default_branch") != branch
        ):
            raise InstallationStop("GATE-3: repository drift")
        branches = _use(token, root + "/branches?per_page=100")
        if not isinstance(branches, list):
            raise InstallationStop("GATE-3: malformed repository reply")
        raw_branches = cast(list[Any], branches)
        if not all(isinstance(item, dict) for item in raw_branches):
            raise InstallationStop("GATE-3: malformed repository reply")
        branch_rows = cast(list[dict[str, Any]], raw_branches)
        refs: dict[str, dict[str, object]] = {}
        protected = False
        for item in branch_rows:
            name, commit = item.get("name"), item.get("commit")
            if (
                not isinstance(name, str)
                or not isinstance(commit, dict)
                or not isinstance(cast(dict[str, Any], commit).get("sha"), str)
            ):
                raise InstallationStop("GATE-3: malformed repository reply")
            refs["refs/heads/" + name] = {
                "sha": cast(dict[str, Any], commit)["sha"],
                "workflows": [],
            }
            if name == branch and item.get("protected") is True:
                protected = True
        if len(refs) != len(branch_rows) or not protected:
            raise InstallationStop("GATE-3: missing protection")
        return dict(
            self.evidence,
            handoff=dict(reviewed, refs=refs),
            installed=installed,
            installation_id=self.number,
            credential_type="installation",
        )

    def fetch(self, repository: str, branch: str) -> bytes:
        ref = f"refs/heads/{branch}"
        try:
            with _workspace() as path:
                with self.reading(repository, _READ) as reader:
                    _use(reader.token, f"/repos/{repository}")  # Wait until it works.
                    _download(path, reader.token, repository, ref)
                return git(path, "bundle", "create", "--version=2", "-", ref)
        except GitUnavailable:
            raise OSError("Git transfer unavailable") from None

    def snapshot(self, repository: str, ref: str) -> Snapshot:
        with self.reading(repository, _LIST) as reader:
            return self._snapshot(reader, repository, ref)

    def _snapshot(self, reader: _Reader, repository: str, ref: str) -> Snapshot:
        evidence = self._inspect(reader, repository)
        params = urlencode(
            dict(
                state="all",
                head=repository.split("/")[0] + ":" + ref.removeprefix("refs/heads/"),
                per_page=100,
            )
        )
        pulls = _use(reader.token, f"/repos/{repository}/pulls?{params}")
        if type(pulls) is not list:
            raise InstallationStop("GATE-3: missing pulls")
        try:
            result = tuple(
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
                for p in cast(list[dict[str, Any]], pulls)
            )
        except (KeyError, TypeError):
            raise InstallationStop("GATE-3: malformed pull reply") from None
        if evidence != self._inspect(reader, repository):
            raise OSError("Inconsistent inventory")
        self.previous = Snapshot(evidence, result)
        self.previous_key = (repository, ref)
        return self.previous

    def apply(self, target: Target, bundle: bytes | None) -> None:
        app = (self.number, self.app_id, self.key)
        writes = _DRAFT if bundle is None else _PUSH
        # Create the write token first. The last check must sit next to the write.
        with (
            self.reading(target.repository, _LIST) as reader,
            _scoped(*app, writes, reader.repository_id) as token,
        ):
            self._apply(reader, token, target, bundle)

    def _apply(
        self, reader: _Reader, token: SecretStr, target: Target, bundle: bytes | None
    ) -> None:
        previous = self.previous
        if (
            not TASK_REF.fullmatch(target.ref)
            or target.ref == "refs/heads/" + target.default
            or not previous
            or self.previous_key != (target.repository, target.ref)
            or previous.pulls != ((target.draft,) if target.draft else ())
            or (target.draft is not None and bundle is None)
            or previous != self._snapshot(reader, target.repository, target.ref)
        ):
            raise OSError("Publication changed")
        current = cast(dict[str, Any], previous.evidence)["handoff"]
        if current["refs"].get(target.ref, {}).get("sha") != target.head:
            raise OSError("Head changed")
        reviewed = self.evidence["handoff"]
        if (
            target.base != reviewed["tip"]
            or target.default != reviewed["default_branch"]
        ):
            raise InstallationStop("GATE-3: conflicting target")
        if bundle is None:
            if target.head != target.tip:
                raise InstallationStop("GATE-3: unverified draft head")
            _open_draft(token, target)
            return
        try:
            with _workspace() as path:
                header = f"# v2 git bundle\n{target.tip} {target.ref}\n\n".encode()
                if not bundle.startswith(header + b"PACK"):
                    raise InstallationStop("GATE-3: unexpected publication artifact")
                index_pack(path, bundle, len(header))
                require_commit(path, target.tip)
                require_commit(path, target.head or target.base)
                git(
                    path,
                    "merge-base",
                    "--is-ancestor",
                    target.head or target.base,
                    target.tip,
                )
                _network(
                    path,
                    token,
                    "push",
                    f"--force-with-lease={target.ref}:{target.head or ''}",
                    f"https://github.com/{target.repository}.git",
                    f"{target.tip}:{target.ref}",
                )
        except GitUnavailable:
            raise OSError("Git transfer unavailable") from None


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
    created = _use(
        token,
        f"/repos/{target.repository}/pulls",
        "POST",
        dict(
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
    raise OSError("GATE-3: unconfirmed draft")


@contextmanager
def _workspace() -> Generator[Path]:
    with TemporaryDirectory() as folder:
        path = Path(folder)
        git(path, "init", "--bare", "--template=", "--object-format=sha1")
        yield path


def _download(path: Path, token: SecretStr, repository: str, ref: str) -> None:
    """Try twice. Git may learn of a new token later, and a worker asks only once."""
    source = f"https://github.com/{repository}.git"
    options = ("--no-tags", "--no-recurse-submodules")
    try:
        _network(path, token, "fetch", *options, source, f"{ref}:{ref}")
        return
    except OSError:
        time.sleep(2)
    _network(path, token, "fetch", *options, source, f"{ref}:{ref}")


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
                *args,
            ],
            cwd=path,
            env=env,
            input=b"",
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        raise OSError("Git transfer unavailable") from None


@contextmanager
def installation(
    installation_id: int, app_id: int, key: Path, evidence: dict[str, Any]
) -> Generator[GitHubApp]:
    """The caller verifies the owner's evidence first. This adds the live limits."""
    raw = evidence.get("handoff")
    if (
        not isinstance(raw, dict)
        or raw != evidence.get("recorded")
        or raw != evidence.get("before_install")
    ):
        raise InstallationStop(_LIMITS)
    review = cast(dict[str, Any], raw)
    try:
        ref = f"refs/heads/{review['default_branch']}"
        repository = review["repository"]
        if not isinstance(repository, str) or "/" not in repository:
            raise InstallationStop(_LIMITS)
        if (
            review["refs"] != {ref: {"sha": review["tip"], "workflows": []}}
            or review["requested"]["permissions"] != GRANTS
        ):
            raise InstallationStop(_LIMITS)
        from outpost.features.repositories import RepositoryPolicy

        policy = RepositoryPolicy(repository.split("/")[0], repository)
        policy.preflight(evidence["recorded"], evidence["before_install"])
    except InstallationStop:
        raise
    except RepositoryDenied as error:
        raise InstallationStop(str(error)) from None
    except (KeyError, TypeError):
        raise InstallationStop(_LIMITS) from None
    transport = _Transport(installation_id, app_id, key, evidence)
    with transport.reading(repository, _READ):
        pass  # Refuse a wrong App before the core starts.
    try:
        yield GitHubApp(installation_id, transport)
    finally:
        transport.end()
