"""Two read-only views of GitHub for the repository check. Never mix them.

The owner's login sees settings that the App must not reach. Only the App can
report what the App itself may bypass.
"""

import json
import re
import subprocess
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from outpost.adapters.github import (
    InstallationStop,
    RepositoryDenied,
    RepositoryPaused,
)
from outpost.adapters.github_live import (
    API_VERSION,
    MANY_PAGES,
    Rejected,
    metadata_token,
    read_installation,
    request,
)

_STATUS = re.compile(r"\(HTTP (\d+)\)\s*$")


class Unreadable(RepositoryDenied):
    """GitHub gave no complete answer. Holds the path and status, never the reply."""

    def __init__(self, reason: str, fix: str | None = None) -> None:
        self.fix = fix  # Set when reading again cannot help.
        super().__init__(reason)


@dataclass(frozen=True)
class OwnerView:
    """Reads as the owner's own login."""

    get: Callable[[str], object] = field(repr=False)


@dataclass(frozen=True)
class AppView:
    """Reads as the Outpost App, with access to metadata alone."""

    get: Callable[[str], object] = field(repr=False)


def read_as_owner(path: str) -> object:
    """GET through the GitHub CLI, so the login never enters this process."""
    command = ["gh", "api", "--method", "GET", "--hostname", "github.com"]
    command += ["--header", f"X-GitHub-Api-Version: {API_VERSION}", path]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        raise Unreadable(f"Cannot read {path} (no answer)") from None
    except FileNotFoundError:
        raise Unreadable(f"Cannot read {path} (install the GitHub CLI)") from None
    except (OSError, UnicodeDecodeError):
        raise Unreadable(f"Cannot read {path} (GitHub CLI failed)") from None
    if done.returncode:
        match = _STATUS.search(done.stderr)
        status = f"HTTP {match.group(1)}" if match else "no status"
        raise Unreadable(f"Cannot read {path} ({status})")
    try:
        return cast(object, json.loads(done.stdout))
    except ValueError:
        raise Unreadable(f"Cannot read {path} (incomplete answer)") from None


@contextmanager
def _readable(what: str) -> Generator[None]:
    fix = None
    try:
        yield
    except Unreadable:
        raise
    except Rejected:  # Only a token for a repository out of reach gives this.
        raise Unreadable(
            "The App is not installed on this repository (HTTP 422)",
            "Add it under Only select repositories at "
            "https://github.com/settings/installations. If outpost serve uses this "
            "App for another repository, make a separate App and folder instead, "
            "because serve would stop.",
        ) from None
    except (InstallationStop, RepositoryPaused) as error:
        reason = error.reason  # Without its advice to uninstall the App.
        if reason == MANY_PAGES:
            fix = "Delete those you no longer need until at most 100 remain."
    except OSError as error:
        # The transport raises fixed text. Errors from the system carry a number.
        reason = str(error) if error.errno is None and error.args else "no answer"
    else:
        return
    raise Unreadable(f"Cannot read {what} ({reason})", fix)


@dataclass(frozen=True)
class AppAccess:
    installation_id: int
    app_id: int
    key: Path = field(repr=False)

    def installation(self) -> object:
        with _readable("the App's installation"):
            return read_installation(self.installation_id, self.app_id, self.key)

    @contextmanager
    def view(self, repository_id: int) -> Generator[AppView]:
        """Open the App's view. Creating and revoking its token are the only writes."""
        app = (self.installation_id, self.app_id, self.key, repository_id)
        with _readable("as the App"), metadata_token(*app) as token:

            def get(path: str) -> object:
                with _readable(path):
                    return cast(object, request(token, "/" + path))

            yield AppView(get)
