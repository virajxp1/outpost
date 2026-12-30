"""Why a worker for a real repository gave up. The owner sees this exact text."""

from enum import StrEnum

from outpost.kernel.images import MAX_CHECKS

NAME_RULE = (
    "only A-Z, a-z, 0-9 and _ . @ + ( ) [ ] - in each part, "
    "without a - at the start of a part and without a part named .git"
)


class Stop(StrEnum):
    INTAKE = "the repository has over 2,000 files or 32 MiB"
    BASE = (
        "the core could not supply the repository, for example because its history "
        "is over 16 MiB, 50,000 objects or 64 MiB unpacked"
    )
    TRACKED = (
        "Git tracks files in a node_modules folder where Outpost installs packages, so "
        "remove them from the repository first"
    )
    DOWNLOAD = "the core could not supply the packages now, so try again later"
    LOCKFILE = (
        "package.json and package-lock.json do not match, so run npm install and "
        "commit the lockfile"
    )
    SPACE = "the packages need more space than the container has"
    INSTALL = "npm could not install the packages without a network"
    HISTORY = "the repository's history leaves no room for a change within 16 MiB"
    MODULE = "the repository has a submodule"
    NAME = f"a file name breaks the rule: {NAME_RULE}"
    RULES = "AGENTS.md is a link that does not lead to a text file in the repository"
    PROMPT = "the task and AGENTS.md are too long for one request"
    CALLS = "the agent used all 40 model calls"
    COMMAND = "a command ran for more than five minutes"
    SIZE = "the conversation grew over 192 KiB"
    REQUEST = "the agent sent a request that Outpost does not know"
    REFUSED = (
        "the core refused a model call, for example because its reply was over "
        "4,096 tokens or had several tool calls"
    )
    PROVIDER = "the model provider or the core did not answer"
    REPLY = "the core returned a reply that Outpost does not know"
    AGENT = "the agent stopped before it finished"
    UNCHANGED = (
        "the agent finished without a change, for example because the task needs a "
        "protected file"
    )
    FILES = (
        "the agent changed over 20 files, which can include build output that the "
        "repository does not ignore"
    )
    TOTAL = "the changed files hold over 1 MiB"
    LINK = "the agent added or replaced a link or a special file"
    PACKAGES = (
        "the agent changed a node_modules, .venv or venv folder that has files in Git"
    )
    UNREADABLE = "the agent's files could not be copied out of the container"
    CHECKS = (
        "the checks and their packages took over 15 minutes, so set fewer or faster "
        "checks"
    )
    TIME = "the container reached its limit of 60 minutes"
    FAILED = "the worker, its container or a check by the core failed"


class Fault(StrEnum):
    """How one of the owner's checks can end badly."""

    FAILED = "failed"
    SLOW = "ran out of time"
    NOISY = "printed over 1 MiB"


def check_text(number: int, fault: Fault, *, base: bool) -> str:
    """Name a check by its place in the owner's settings, never by its output."""
    if base:
        return f"check {number} {fault} before any change, so fix that first"
    return f"check {number} {fault} on the change, so nothing was published"


CHECK_TEXTS = tuple(
    check_text(number, fault, base=base)
    for number in range(1, MAX_CHECKS + 1)
    for fault in Fault
    for base in (True, False)
)


def missing_image(reference: str) -> str:
    """The owner pulls each image once. Outpost never does."""
    return f"a container image is missing. Run: docker pull {reference}"


class Stopped(OSError):
    """End the session with a fixed reason. Never quote the repository."""

    def __init__(self, reason: str) -> None:
        super().__init__(str(reason))
