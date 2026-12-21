"""Check the disposable repository before task admission or base transfer."""

import re
from dataclasses import dataclass
from pathlib import Path
from shutil import rmtree
from tempfile import TemporaryDirectory, mkdtemp
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from outpost.adapters.git import BundleError, git
from outpost.adapters.github import GitHubApp
from outpost.adapters.github import RepositoryDenied as RepositoryDenied
from outpost.features.bundles import MAX_BASE_BYTES

_NAME = re.compile(r"[A-Za-z0-9_.-]+")


def _name(value: str) -> bool:
    return bool(_NAME.fullmatch(value)) and value not in {".", ".."}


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


class _Scope(_Evidence):
    account: str
    selection: Literal["selected"]
    repositories: list[str]
    permissions: _Permissions


class _Protection(_Evidence):
    branch: str
    active: bool
    require_pull_request: bool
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


class _Review(_Evidence):
    repository: str
    default_branch: str
    tip: str = Field(pattern=r"^[0-9a-f]{40}$")
    reviewed_revision: str
    complete: bool
    disposable: bool
    synthetic_history: bool
    access: list[str]
    requested: _Scope
    installed: _Scope
    installation_id: int
    credential_type: Literal["installation"]
    protection: _Protection
    default_permissions: Literal["read"]
    fork_write_tokens: bool
    fork_secrets: bool
    workflows: list[_Workflow]
    repository_secrets: int
    organization_secrets: int
    environments: list[_Environment]

    def verify(self, owner: str, repository: str, installation_id: int) -> None:
        if (
            not self.complete
            or self.repository != repository
            or self.reviewed_revision != self.tip
            or self.tip == "0" * 40
        ):
            raise RepositoryDenied("Incomplete or stale repository review")
        if not self.disposable or not self.synthetic_history or self.access != [owner]:
            raise RepositoryDenied(
                "GATE-1: expected a disposable owner-only repository"
            )
        if (
            self.installation_id != installation_id
            or self.installed != self.requested
            or self.installed.account != repository.split("/")[0]
            or self.installed.repositories != [repository]
        ):
            raise RepositoryDenied("GATE-2: installation scope mismatch")
        rule = self.protection
        if (
            rule.branch != self.default_branch
            or not rule.active
            or not rule.require_pull_request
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

    def check(self, app: GitHubApp, owner: str, repository: str) -> Base:
        """Recheck all evidence without transferring history or admitting work."""
        if owner != self.owner or repository != self.repository:
            raise RepositoryDenied("Owner or repository not allowed")
        try:
            review = _Review.model_validate(app.inspect(repository))
        except ValidationError:
            raise RepositoryDenied("Missing or unsafe repository evidence") from None
        review.verify(owner, repository, app.installation_id)
        branch = review.default_branch
        if branch == "HEAD" or branch.startswith("-") or "\0" in branch:
            raise RepositoryDenied("Invalid default branch")
        try:
            # An empty directory keeps Git from discovering a nearby repository.
            with TemporaryDirectory() as empty:
                git(Path(empty), "check-ref-format", f"refs/heads/{branch}")
        except BundleError:
            raise RepositoryDenied("Invalid default branch") from None
        return Base(repository, branch, review.tip)

    def prepare(
        self, app: GitHubApp, owner: str, repository: str, root: Path
    ) -> Mirror:
        """The caller owns the returned mirror under a trusted core directory."""
        base = self.check(app, owner, repository)
        data = app.fetch(base.repository, base.branch)
        ref = f"refs/heads/{base.branch}"
        header = f"# v2 git bundle\n{base.sha} {ref}\n\n".encode()
        if (
            type(data) is not bytes
            or len(data) > MAX_BASE_BYTES
            or not data.startswith(header + b"PACK")
        ):
            raise RepositoryDenied("Expected only the reviewed default branch")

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
            # Index in file mode to reject trailing data. No credentials or
            # remote configuration ever reach this offline repository.
            pack = path / "objects/pack" / f"pack-{data[-20:].hex()}.pack"
            pack.write_bytes(data[len(header) :])
            git(path, "index-pack", "--strict", str(pack))
            if git(path, "cat-file", "-t", base.sha) != b"commit\n":
                raise RepositoryDenied("Expected a commit")
            git(path, "update-ref", ref, base.sha)
            if git(path, "fsck", "--unreachable", "--no-progress"):
                raise RepositoryDenied("Unexpected objects outside reviewed history")
            return Mirror(base, path)
        except (BundleError, RepositoryDenied, OSError):
            rmtree(path)
            raise RepositoryDenied("Invalid base transfer") from None
