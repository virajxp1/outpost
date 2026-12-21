"""Core-only GitHub App boundary. No network transport is installed."""

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from pydantic import SecretStr


class RepositoryDenied(Exception):
    """No base may be issued. Never forward transport diagnostics."""


class InstallationStop(RepositoryDenied):
    """Operator action required. The fixture adapter never changes an installation."""

    def __init__(self, reason: str) -> None:
        super().__init__(
            f"{reason}. "
            "Immediately withhold credentials and suspend or uninstall the App"
        )


class InspectionUnavailable(InstallationStop):
    """Transient inspection failure."""


class InstallationTransport(Protocol):
    """Authenticate both operations with the same installation credential."""

    def inspect(self, token: SecretStr, repository: str) -> object:
        """Return current, complete settings and operator evidence for this token."""
        ...

    def fetch(self, token: SecretStr, repository: str, branch: str) -> bytes:
        """Return a self-contained v2 bundle of the named branch at its current tip."""
        ...


@dataclass(frozen=True)
class GitHubApp:
    installation_id: int
    _token: SecretStr = field(repr=False)
    _transport: InstallationTransport = field(repr=False)

    def __post_init__(self) -> None:
        if (
            type(self.installation_id) is not int
            or self.installation_id <= 0
            or not self._token.get_secret_value().strip()
        ):
            raise InstallationStop("GATE-2: invalid installation credential")

    def inspect(self, repository: str) -> object:
        try:
            return self._transport.inspect(self._token, repository)
        except OSError:
            failure = InspectionUnavailable("Repository unavailable")
        except Exception:
            # Leave the handler before raising to discard credential-bearing context.
            failure = RepositoryDenied("Repository inspection failed")
        raise failure

    def fetch(self, repository: str, branch: str) -> bytes:
        try:
            return self._transport.fetch(self._token, repository, branch)
        except Exception:
            # Leave the handler before raising to discard credential-bearing context.
            pass
        raise InstallationStop("GATE-3: repository transfer failed")

    def _writer(self) -> "PublicationTransport":
        if not isinstance(self._transport, PublicationTransport):
            raise RepositoryDenied("Publication unavailable")
        return self._transport

    def proposals(self, repository: str, ref: str) -> tuple["Pull", ...]:
        try:
            return self._writer().proposals(self._token, repository, ref)
        except RepositoryDenied:
            failure: Exception = RepositoryDenied("Pull inspection denied")
        except Exception:
            failure = OSError("Pull inspection unavailable")
        raise failure

    def apply(self, target: "Target", bundle: bytes | None) -> None:
        try:
            return self._writer().apply(self._token, target, bundle)
        except RepositoryDenied:
            failure: Exception = RepositoryDenied("Publication denied")
        except Exception:
            failure = OSError("Publication unavailable")
        raise failure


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


@runtime_checkable
class PublicationTransport(Protocol):
    def proposals(
        self, token: SecretStr, repository: str, ref: str
    ) -> tuple[Pull, ...]:
        """Return all pulls for this source ref. Raise on incomplete reads."""
        ...

    def apply(self, token: SecretStr, target: Target, bundle: bytes | None) -> None:
        """Require unchanged protection, default and head, and no matching pull.

        With bytes, fast-forward only the target ref. Otherwise create one
        draft using fixed text. Raise OSError on races or ambiguous writes,
        RepositoryDenied on definitive refusal. Never retry internally.
        """
        ...
