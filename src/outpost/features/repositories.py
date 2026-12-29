"""Check the configured repository before task admission or base transfer."""

from dataclasses import dataclass
from pathlib import Path
from shutil import rmtree
from tempfile import mkdtemp

from outpost.adapters.git import (
    BundleError,
    GitUnavailable,
    TooLarge,
    git,
    index_pack,
    require_commit,
)
from outpost.adapters.github import Base as Base
from outpost.adapters.github import (
    GitHubApp,
    InspectionUnavailable,
    Live,
    Pull,
    RepositoryPaused,
    Snapshot,
    TaskDenied,
)
from outpost.adapters.github import RepositoryDenied as RepositoryDenied
from outpost.features.bundles import MAX_BASE_BYTES
from outpost.kernel.validation import SHA1_ID, TASK_REF, slug_text

_TOO_LARGE = "The repository is too large to transfer"


class RepositoryNotAllowed(RepositoryDenied):
    """The request names another repository. Says nothing about the installation."""


def _name(value: str) -> bool:
    return slug_text(value, segments=1) is not None


@dataclass(frozen=True)
class Mirror:
    base: Base
    path: Path


@dataclass(frozen=True)
class RepositoryPolicy:
    owner: str
    repository: str
    repository_id: int

    def __post_init__(self) -> None:
        account, _, name = self.repository.partition("/")
        if not (_name(self.owner) and account == self.owner and _name(name)):
            raise RepositoryDenied("Repository must be OWNER/REPO for the owner")
        if type(self.repository_id) is not int or self.repository_id <= 0:
            raise RepositoryDenied("Repository needs its numeric ID")

    def _allow(self, owner: str, repository: str) -> None:
        if owner != self.owner or repository != self.repository:
            raise RepositoryNotAllowed("Owner or repository not allowed")

    def _expect(self, live: object, ref: str | None) -> Live:
        """The transport applied the rules. Never act on a reply about another."""
        if (
            type(live) is not Live
            or live.repository != self.repository
            or live.repository_id != self.repository_id
            or not SHA1_ID.fullmatch(live.tip)
            or not int(live.tip, 16)  # Git's name for no commit.
            or ref == f"refs/heads/{live.default}"
            or (live.head is not None and not SHA1_ID.fullmatch(live.head))
        ):
            raise RepositoryPaused("GitHub sent an unusable repository state")
        return live

    def check(self, app: GitHubApp, owner: str, repository: str) -> Live:
        """Apply every rule without transferring history or admitting work."""
        self._allow(owner, repository)
        return self._expect(app.inspect(repository), None)

    def publication_head(
        self, app: GitHubApp, repository: str, ref: str
    ) -> tuple[Live, tuple[Pull, ...]]:
        """The publisher must prove the returned task head against its bundle."""
        if not TASK_REF.fullmatch(ref):
            raise RepositoryDenied("Invalid publication ref")
        self._allow(self.owner, repository)
        snapshot = app.snapshot(repository, ref)
        if type(snapshot) is not Snapshot or type(snapshot.pulls) is not tuple:
            raise RepositoryPaused("Missing publication inventory")
        return self._expect(snapshot.live, ref), snapshot.pulls

    def prepare(
        self,
        app: GitHubApp,
        owner: str,
        repository: str,
        root: Path,
        commit: str,
        *,
        continuation: tuple[str, str] | None = None,
    ) -> Mirror:
        """Transfer the pinned commit. The caller owns the returned mirror.

        A continuation names its task branch and the first task's base.
        """
        self._allow(owner, repository)
        if not SHA1_ID.fullmatch(commit):
            raise RepositoryDenied("Expected a full commit ID")
        if continuation:
            ref, origin = continuation
            if not TASK_REF.fullmatch(ref):
                raise RepositoryDenied("Unrecognized continuation")
            if self.publication_head(app, repository, ref)[0].head != commit:
                raise TaskDenied("The continued branch is missing or changed")
        else:
            ref = f"refs/heads/{self.check(app, owner, repository).default}"
            origin = commit
        base = Base(ref, commit, origin)
        data = app.fetch(repository, base)
        header = f"# v2 git bundle\n{commit} {ref}\n\n".encode()
        if type(data) is not bytes or not data.startswith(header + b"PACK"):
            raise TaskDenied("GitHub sent another base than the assigned one")
        if len(data) > MAX_BASE_BYTES:
            raise TaskDenied(_TOO_LARGE)
        return self._mirror(root, base, data, len(header))

    @staticmethod
    def _mirror(root: Path, base: Base, data: bytes, header: int) -> Mirror:
        ref, commit = base.ref, base.commit
        path = Path(mkdtemp(dir=root))
        try:
            git(
                path,
                "init",
                "--bare",
                "--template=",
                "--object-format=sha1",
                "-b",
                ref.removeprefix("refs/heads/"),
            )
            index_pack(path, data, header)
            require_commit(path, commit)
            git(path, "update-ref", ref, commit)
            if git(path, "fsck", "--unreachable", "--no-progress"):
                raise TaskDenied("Unexpected objects outside the assigned history")
            return Mirror(base, path)
        except BaseException as error:
            rmtree(path)
            if isinstance(error, GitUnavailable | OSError):
                failure: RepositoryDenied = InspectionUnavailable("Git unavailable")
            elif isinstance(error, TooLarge):
                failure = TaskDenied(_TOO_LARGE)
            elif isinstance(error, BundleError | TaskDenied):
                failure = TaskDenied("The transferred base is damaged or incomplete")
            else:
                raise
        raise failure
