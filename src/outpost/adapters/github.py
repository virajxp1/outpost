"""Core-only GitHub App boundary. The network transport is in github_live.

Every refusal has one of four outcomes. Its class decides which:

- TaskDenied and plain RepositoryDenied end one task.
- RepositoryPaused refuses tasks and holds finished work until a fresh check.
- InstallationStop stops every use of the credential until the owner acts.
- InspectionUnavailable and OSError retry later.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable


class RepositoryDenied(Exception):
    """No base may be issued. Never forward transport diagnostics."""


class TaskDenied(RepositoryDenied):
    """This task can never be published. Others are not affected."""

    def __init__(self, reason: str) -> None:
        self.reason = reason  # Fixed core text, which may cross the boundary.
        super().__init__(reason)


class RepositoryPaused(RepositoryDenied):
    """A rule failed or could not be read. Hold the work until it passes."""

    def __init__(self, reason: str) -> None:
        self.reason = reason  # Core text and names on GitHub, never a secret.
        super().__init__(f"Repository paused. {reason}")


class NotShown(RepositoryPaused):
    """GitHub answered 403 or 404. A single one can be an error of its own."""


class CheckNeeded(RepositoryPaused):
    """The owner's own check does not count. Its status always shows this live."""


class InstallationStop(RepositoryDenied):
    """The credential may reach more than agreed. The owner must act."""

    def __init__(self, reason: str) -> None:
        # Fixed core text, which may cross the adapter boundary.
        self.reason = reason
        super().__init__(
            f"{reason}. "
            "Immediately withhold credentials and suspend or uninstall the App"
        )


class InspectionUnavailable(InstallationStop):
    """Transient inspection or transfer failure. Never a persistent stop."""


class TransportFault(Exception):
    """The transport broke its contract. Carries only the error's type name."""


class HistoryTooLarge(InspectionUnavailable):
    """Much data came, but not all in time. A slow hour can also cause this."""

    def __init__(self) -> None:
        super().__init__("The default branch is too large to download in 30 seconds")


@dataclass(frozen=True)
class Live:
    """What GitHub shows now, after every rule passed."""

    repository: str
    repository_id: int
    default: str
    tip: str
    head: str | None  # Of the ref the caller asked about.


@dataclass(frozen=True)
class Base:
    """The commit a worker starts from."""

    ref: str  # The default branch or the task branch it belongs to.
    commit: str
    origin: str  # The first task's base, which the default branch must hold.


class InstallationTransport(Protocol):
    """Give each call its own credential for one installation, then revoke it.

    Raise RepositoryPaused if a rule fails and OSError only for a temporary
    failure.
    """

    def inspect(self, repository: str, ref: str | None) -> Live:
        """Apply every rule for starting work and return the current state."""
        ...

    def public(self, repository: str) -> None:
        """Apply only rule A0, with as few requests as possible."""
        ...

    def fetch(self, repository: str, base: Base) -> bytes:
        """Return a self-contained v2 bundle of the named ref at this commit.

        Raise TaskDenied if the default branch no longer holds the origin.
        """
        ...


@dataclass(frozen=True)
class GitHubApp:
    installation_id: int
    _transport: InstallationTransport = field(repr=False)

    def __post_init__(self) -> None:
        if type(self.installation_id) is not int or self.installation_id <= 0:
            raise InstallationStop("GATE-2: invalid installation ID")

    def _read[T](self, operation: Callable[[InstallationTransport], T]) -> T:
        try:
            return operation(self._transport)
        except InspectionUnavailable:
            raise
        except OSError:
            failure: Exception = InspectionUnavailable("Repository unavailable")
        except RepositoryDenied as error:
            failure = _clean(error)
        except Exception:
            # Leave the handler before raising to discard credential-bearing context.
            failure = RepositoryPaused("Repository inspection failed")
        raise failure

    def inspect(self, repository: str, ref: str | None = None) -> Live:
        return self._read(lambda transport: transport.inspect(repository, ref))

    def public(self, repository: str) -> None:
        self._read(lambda transport: transport.public(repository))

    def fetch(self, repository: str, base: Base) -> bytes:
        return self._read(lambda transport: transport.fetch(repository, base))

    def _writer(self) -> "PublicationTransport":
        if not isinstance(self._transport, PublicationTransport):
            raise RepositoryDenied("Publication unavailable")
        return self._transport

    def _call[T](self, operation: Callable[["PublicationTransport"], T]) -> T:
        try:
            return operation(self._writer())
        except InspectionUnavailable:
            raise
        except RepositoryDenied as error:
            failure: Exception = _clean(error)
        except OSError:
            failure = OSError("Publication unavailable")
        except Exception as error:
            failure = TransportFault(type(error).__name__)
        raise failure

    def snapshot(self, repository: str, ref: str) -> "Snapshot":
        return self._call(lambda writer: writer.snapshot(repository, ref))

    def apply(self, target: "Target", bundle: bytes | None) -> None:
        self._call(lambda writer: writer.apply(target, bundle))

    def describe(self, target: "Target") -> bool:
        return self._call(lambda writer: writer.describe(target))


def _clean(error: RepositoryDenied) -> RepositoryDenied:
    """Keep the outcome and its fixed text. Drop everything attached to it."""
    if isinstance(error, InstallationStop | RepositoryPaused | TaskDenied):
        return type(error)(error.reason)
    return RepositoryDenied("Publication denied")


@dataclass(frozen=True)
class Pull:
    """One pull against the queried repository, including closed matches."""

    head_repository: str
    ref: str
    tip: str
    base: str
    number: int
    base_repository: str
    draft: bool
    open: bool


@dataclass(frozen=True)
class Target:
    repository: str
    default: str
    base: str  # The first task's base, which the default branch must hold.
    ref: str
    head: str | None
    tip: str
    draft: Pull | None = None
    text: str | None = None  # The core's own section of the draft's text.


@dataclass(frozen=True)
class Snapshot:
    live: Live
    pulls: tuple[Pull, ...]


@runtime_checkable
class PublicationTransport(Protocol):
    def snapshot(self, repository: str, ref: str) -> Snapshot:
        """Apply every rule. Return the state and all pulls for this source ref.

        Raise OSError if the view changes during collection.
        """
        ...

    def apply(self, target: Target, bundle: bytes | None) -> None:
        """Apply every rule again right before the write, and those for the change.

        With bytes, fast-forward only the target ref. Otherwise create one
        draft using fixed text. Raise OSError on races or ambiguous writes.
        Never retry internally.
        """
        ...

    def describe(self, target: Target) -> bool:
        """Replace only the core's marked section in the text of the target's draft.

        Apply every rule as for the other writes. Return False, and write nothing,
        if the section is missing or damaged.
        """
        ...


class Rules(Protocol):
    """The repository rules that the transport applies with its own tokens."""

    def public(self, get: Callable[[str], object]) -> None: ...

    def review(self, get: Callable[[str], object], ref: str | None) -> Live: ...

    def history(self, folder: Path, origin: str, default: str) -> None:
        """Raise TaskDenied unless the default branch still holds the origin."""
        ...

    def change(self, folder: Path, target: Target, default: str) -> None:
        """Check the default tip, the target's tip and their merge result."""
        ...
