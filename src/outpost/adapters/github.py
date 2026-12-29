"""Core-only GitHub App boundary. The network transport is in github_live."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable


class RepositoryDenied(Exception):
    """No base may be issued. Never forward transport diagnostics."""


class InstallationStop(RepositoryDenied):
    """Operator action required. The fixture adapter never changes an installation."""

    def __init__(self, reason: str) -> None:
        # Fixed core text, which may cross the adapter boundary.
        self.reason = reason
        super().__init__(
            f"{reason}. "
            "Immediately withhold credentials and suspend or uninstall the App"
        )


class InspectionUnavailable(InstallationStop):
    """Transient inspection or transfer failure. Never a persistent stop."""


class AccessMissing(InspectionUnavailable):
    """The App lacks agreed read access. Work waits until the owner grants it."""

    def __str__(self) -> str:
        return self.reason  # Nothing to withhold, so leave out that advice.


class TransportFault(Exception):
    """The transport broke its contract. Carries only the error's type name."""


class InstallationTransport(Protocol):
    """Give each call its own credential for one installation, then revoke it."""

    def inspect(self, repository: str) -> object:
        """Return current, complete settings and operator evidence."""
        ...

    def fetch(self, repository: str, branch: str) -> bytes:
        """Return a self-contained v2 bundle of the named branch at its current tip.

        Raise OSError only for a temporary failure.
        """
        ...


@dataclass(frozen=True)
class GitHubApp:
    installation_id: int
    _transport: InstallationTransport = field(repr=False)

    def __post_init__(self) -> None:
        if type(self.installation_id) is not int or self.installation_id <= 0:
            raise InstallationStop("GATE-2: invalid installation ID")

    def inspect(self, repository: str) -> object:
        try:
            return self._transport.inspect(repository)
        except OSError:
            failure = InspectionUnavailable("Repository unavailable")
        except InspectionUnavailable:
            raise
        except InstallationStop as error:
            failure = InstallationStop(error.reason)
        except Exception:
            # Leave the handler before raising to discard credential-bearing context.
            failure = RepositoryDenied("Repository inspection failed")
        raise failure

    def fetch(self, repository: str, branch: str) -> bytes:
        try:
            return self._transport.fetch(repository, branch)
        except OSError:
            failure = InspectionUnavailable("Repository transfer unavailable")
        except InspectionUnavailable:
            raise
        except InstallationStop as error:
            failure = InstallationStop(error.reason)
        except Exception:
            # Leave the handler before raising to discard credential-bearing context.
            failure = InstallationStop("GATE-3: repository transfer failed")
        raise failure

    def _writer(self) -> "PublicationTransport":
        if not isinstance(self._transport, PublicationTransport):
            raise RepositoryDenied("Publication unavailable")
        return self._transport

    def _call[T](self, operation: Callable[["PublicationTransport"], T]) -> T:
        try:
            return operation(self._writer())
        except InspectionUnavailable:
            raise
        except InstallationStop as error:
            failure: Exception = InstallationStop(error.reason)
        except RepositoryDenied:
            failure = RepositoryDenied("Publication denied")
        except OSError:
            failure = OSError("Publication unavailable")
        except Exception as error:
            failure = TransportFault(type(error).__name__)
        raise failure

    def snapshot(self, repository: str, ref: str) -> "Snapshot":
        return self._call(lambda writer: writer.snapshot(repository, ref))

    def apply(self, target: "Target", bundle: bytes | None) -> None:
        self._call(lambda writer: writer.apply(target, bundle))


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
    base: str
    ref: str
    head: str | None
    tip: str
    draft: Pull | None = None


@dataclass(frozen=True)
class Snapshot:
    evidence: object = field(repr=False)
    pulls: tuple[Pull, ...]


@runtime_checkable
class PublicationTransport(Protocol):
    def snapshot(self, repository: str, ref: str) -> Snapshot:
        """Return coherent repository evidence and all pulls for this source ref.

        Raise OSError if the view is incomplete or changes during collection.
        """
        ...

    def apply(self, target: Target, bundle: bytes | None) -> None:
        """Require unchanged protection, default, head and expected pulls.

        With bytes, fast-forward only the target ref. Otherwise create one
        draft using fixed text. Raise OSError on races or ambiguous writes,
        RepositoryDenied on definitive refusal. Never retry internally.
        """
        ...
