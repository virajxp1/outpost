"""Check the disposable repository before task admission or base transfer."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from shutil import rmtree
from tempfile import TemporaryDirectory, mkdtemp
from types import MappingProxyType
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from outpost.adapters.git import (
    BundleError,
    GitUnavailable,
    TooLarge,
    git,
    index_pack,
    require_commit,
)
from outpost.adapters.github import (
    GitHubApp,
    InspectionUnavailable,
    InstallationStop,
    Pull,
    Snapshot,
)
from outpost.adapters.github import RepositoryDenied as RepositoryDenied
from outpost.features.bundles import MAX_BASE_BYTES
from outpost.kernel.validation import SHA1_PATTERN, TASK_REF, slug_text

Published = Mapping[str, tuple[str, ...]]
_TOO_LARGE = "The repository is too large to transfer"
_NONE: Published = MappingProxyType({})


class RepositoryNotAllowed(RepositoryDenied):
    """The request names another repository. Says nothing about the installation."""


def _name(value: str) -> bool:
    return slug_text(value, segments=1) is not None


class _Evidence(BaseModel):
    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        hide_input_in_errors=True,
        revalidate_instances="always",
    )


class _Permissions(_Evidence):
    contents: Literal["read", "write"]
    pull_requests: Literal["read", "write"]
    metadata: Literal["read"]
    checks: Literal["read"]
    statuses: Literal["read"]
    deployments: Literal["read"]


class _Scope(_Evidence):
    account: str
    selection: Literal["selected"]
    repositories: list[str]
    permissions: _Permissions


class _Protection(_Evidence):
    branch: str
    active: bool
    require_pull_request: bool
    # Contents write can merge, but the App cannot approve its own pull request.
    required_approvals: int
    # Otherwise it could add a commit after the owner's approval, then merge.
    dismiss_stale_approvals: bool
    force_pushes: bool
    deletions: bool
    bypass_actors: list[str]


class _Workflow(_Evidence):
    events: list[Literal["push", "pull_request"]] = Field(min_length=1)
    permissions: Literal["read", "none"]
    jobs: list[Literal["read", "none"]] = Field(min_length=1)


class _Selection(_Evidence):
    branches: list[str]
    tags: list[str]


class _Environment(_Evidence):
    secrets: int = Field(ge=0)
    selection: _Selection | None


class _Ref(_Evidence):
    sha: str = Field(pattern=SHA1_PATTERN)
    workflows: list[_Workflow]


class _Snapshot(_Evidence):
    repository: str
    default_branch: str
    tip: str = Field(pattern=SHA1_PATTERN)
    reviewed_revision: str
    complete: bool
    disposable: bool
    synthetic_history: bool
    access: list[str]
    requested: _Scope
    protection: _Protection
    default_permissions: Literal["read"]
    fork_write_tokens: bool
    fork_secrets: bool
    refs: dict[str, _Ref]
    repository_secrets: int
    organization_secrets: int
    environments: list[_Environment]

    def verify(self, owner: str, repository: str) -> None:
        if (
            not self.complete
            or self.repository != repository
            or self.reviewed_revision != self.tip
            or self.tip == "0" * 40
        ):
            raise RepositoryDenied("GATE-1 through GATE-6: incomplete or stale review")
        if not self.disposable or not self.synthetic_history or self.access != [owner]:
            raise RepositoryDenied(
                "GATE-1: expected a disposable owner-only repository"
            )
        self.verify_refs()
        rule = self.protection
        if (
            rule.branch != self.default_branch
            or not rule.active
            or not rule.require_pull_request
            or rule.required_approvals < 1
            or not rule.dismiss_stale_approvals
            or rule.force_pushes
            or rule.deletions
            or rule.bypass_actors
        ):
            raise RepositoryDenied("GATE-3: unsafe default branch")
        # The workflow and job allowlists above also enforce GATE-4 and GATE-6.
        if self.fork_write_tokens or self.fork_secrets:
            raise RepositoryDenied("GATE-4: unsafe fork settings")
        restricted = _Selection(branches=[self.default_branch], tags=[])
        if (
            self.repository_secrets
            or self.organization_secrets
            or any(
                env.secrets and env.selection != restricted for env in self.environments
            )
        ):
            raise RepositoryDenied("GATE-5: exposed secrets")

    def verify_refs(self) -> None:
        default = self.refs.get(f"refs/heads/{self.default_branch}")
        if default is None or default.sha != self.tip:
            raise RepositoryDenied("GATE-3: default branch missing or stale")
        with TemporaryDirectory() as empty:
            for name, ref in self.refs.items():
                if (
                    not name.startswith(("refs/heads/", "refs/tags/"))
                    or name == "refs/heads/HEAD"
                    or name.startswith("refs/heads/-")
                    or "\0" in name
                    or ref.sha == "0" * 40
                ):
                    raise RepositoryDenied("GATE-4/6: invalid ref inventory")
                try:
                    git(Path(empty), "check-ref-format", name)
                except GitUnavailable:
                    raise InspectionUnavailable("Git unavailable") from None
                except BundleError:
                    raise RepositoryDenied("GATE-4/6: invalid ref name") from None


class _Preflight(_Evidence):
    recorded: _Snapshot
    before_install: _Snapshot

    def verify(self, owner: str, repository: str) -> None:
        self.recorded.verify(owner, repository)
        if self.recorded != self.before_install:
            raise RepositoryDenied("GATE-1 through GATE-6: pre-install drift")
        request = self.recorded.requested
        if request.account != owner or request.repositories != [repository]:
            raise RepositoryDenied("GATE-2: incorrect requested scope")


class _Review(_Preflight):
    handoff: _Snapshot
    installed: _Scope
    installation_id: int
    credential_type: Literal["installation"]

    def expected(
        self,
        ref: str | None,
        final: bool,
        published: Published,
    ) -> tuple[_Snapshot, str | None]:
        """Only the assigned branch and exact published tips may differ.

        The caller verifies the assigned branch's ancestry.
        """
        current = self.handoff.refs
        reviewed = self.recorded.refs
        ours = {
            name: current[name]
            for name, tips in published.items()
            if name in current
            and current[name].sha in tips
            and (name not in reviewed or reviewed[name].sha != current[name].sha)
        }
        expected = self.recorded.model_copy(update={"refs": {**reviewed, **ours}})
        head = None
        if ref is not None:
            grants = self.installed.permissions
            if grants.contents != "write" or (
                final and grants.pull_requests != "write"
            ):
                raise RepositoryDenied("GATE-2: publication permission missing")
            if ref == f"refs/heads/{expected.default_branch}":
                raise RepositoryDenied("Cannot publish to default")
            if ref in current:
                head = current[ref].sha
                if ref not in reviewed or reviewed[ref].sha != head:
                    expected.refs[ref] = current[ref]
        return expected, head


@dataclass(frozen=True)
class Base:
    repository: str
    branch: str
    sha: str


@dataclass(frozen=True)
class Mirror:
    base: Base
    path: Path


@dataclass(frozen=True)
class RepositoryPolicy:
    owner: str
    repository: str

    def __post_init__(self) -> None:
        account, _, name = self.repository.partition("/")
        if not (_name(self.owner) and account == self.owner and _name(name)):
            raise RepositoryDenied("Repository must be OWNER/REPO for the owner")

    def preflight(self, recorded: object, before_install: object) -> None:
        """Check operator evidence before any installation or credential exists."""
        try:
            checks = _Preflight.model_validate(
                {"recorded": recorded, "before_install": before_install}
            )
            checks.verify(self.owner, self.repository)
            return
        except ValidationError:
            reason = "GATE-1 through GATE-6: incomplete or unsafe evidence"
        except RepositoryDenied as error:
            reason = str(error)
        raise RepositoryDenied(
            f"{reason}. Leave the App uninstalled; if it is already installed, "
            "withhold credentials and suspend or uninstall it"
        )

    def check(
        self,
        app: GitHubApp,
        owner: str,
        repository: str,
        published: Published = _NONE,
    ) -> Base:
        """Recheck all evidence without transferring history or admitting work.

        `published` maps each Outpost ref to the exact tips Outpost may have pushed.
        """
        return self._review(app, owner, repository, None, False, published)[0]

    def publication_head(
        self,
        app: GitHubApp,
        repository: str,
        ref: str,
        *,
        final: bool,
        published: Published,
    ) -> tuple[Base, str | None, tuple[Pull, ...]]:
        """The publisher must prove the returned task head against its bundle."""
        if not TASK_REF.fullmatch(ref):
            raise RepositoryDenied("Invalid publication ref")
        return self._review(app, self.owner, repository, ref, final, published)

    def _review(
        self,
        app: GitHubApp,
        owner: str,
        repository: str,
        ref: str | None,
        final: bool,
        published: Published,
    ) -> tuple[Base, str | None, tuple[Pull, ...]]:
        """Read the default and ref inventory from the same gated snapshot."""
        if owner != self.owner or repository != self.repository:
            raise RepositoryNotAllowed("Owner or repository not allowed")
        try:
            snapshot = (
                Snapshot(app.inspect(repository), ())
                if ref is None
                else app.snapshot(repository, ref)
            )
            if type(snapshot) is not Snapshot or type(snapshot.pulls) is not tuple:
                raise RepositoryDenied("Missing publication inventory")
            review = _Review.model_validate(snapshot.evidence)
            review.verify(owner, repository)
            expected, head = review.expected(ref, final, published)
            if review.handoff != expected:
                raise RepositoryDenied("GATE-1 through GATE-6: handoff drift")
            if (
                review.installation_id != app.installation_id
                or review.installed != review.recorded.requested
            ):
                raise RepositoryDenied("GATE-2: installation scope mismatch")
            return (
                Base(repository, review.handoff.default_branch, review.handoff.tip),
                head,
                snapshot.pulls,
            )
        except ValidationError:
            reason = "GATE-1 through GATE-6: incomplete or unsafe evidence"
        except InspectionUnavailable:
            raise
        except InstallationStop as error:
            reason = error.reason
        except RepositoryDenied as error:
            reason = str(error)
        raise InstallationStop(reason)

    def prepare(
        self,
        app: GitHubApp,
        owner: str,
        repository: str,
        root: Path,
        published: Published = _NONE,
        *,
        continuation: tuple[str, str] | None = None,
    ) -> Mirror:
        """The caller owns the returned mirror under a trusted core directory."""
        if continuation:
            branch_ref, tip = continuation
            if owner != self.owner or tip not in published.get(branch_ref, ()):
                raise RepositoryDenied("Unrecognized continuation")
            _, head, _ = self.publication_head(
                app, repository, branch_ref, final=True, published=published
            )
            if head != tip:
                raise RepositoryDenied("Missing or changed continuation branch")
            base = Base(repository, branch_ref.removeprefix("refs/heads/"), tip)
        else:
            base = self.check(app, owner, repository, published)
        data = app.fetch(base.repository, base.branch)
        ref = f"refs/heads/{base.branch}"
        header = f"# v2 git bundle\n{base.sha} {ref}\n\n".encode()
        if type(data) is not bytes or not data.startswith(header + b"PACK"):
            if continuation:
                # Anyone with access may move a task branch during the transfer.
                raise RepositoryDenied("Continuation branch transfer refused")
            raise InstallationStop("GATE-3: expected only the reviewed default branch")
        if len(data) > MAX_BASE_BYTES:
            raise RepositoryDenied(_TOO_LARGE)

        path = Path(mkdtemp(dir=root))
        try:
            git(
                path,
                "init",
                "--bare",
                "--template=",
                "--object-format=sha1",
                "-b",
                base.branch,
            )
            index_pack(path, data, len(header))
            require_commit(path, base.sha)
            git(path, "update-ref", ref, base.sha)
            if git(path, "fsck", "--unreachable", "--no-progress"):
                raise RepositoryDenied("Unexpected objects outside reviewed history")
            return Mirror(base, path)
        except TooLarge:
            rmtree(path)
            raise RepositoryDenied(_TOO_LARGE) from None
        except (BundleError, RepositoryDenied, OSError):
            rmtree(path)
            raise InstallationStop("GATE-3: invalid base transfer") from None
