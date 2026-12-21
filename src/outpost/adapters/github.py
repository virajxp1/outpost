"""Core-only GitHub App boundary. No network transport is installed."""

from dataclasses import dataclass, field
from typing import Protocol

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
        except Exception:
            # Leave the handler before raising to discard credential-bearing context.
            pass
        raise RepositoryDenied("Repository inspection failed")

    def fetch(self, repository: str, branch: str) -> bytes:
        try:
            return self._transport.fetch(self._token, repository, branch)
        except Exception:
            # Leave the handler before raising to discard credential-bearing context.
            pass
        raise InstallationStop("GATE-3: repository transfer failed")
