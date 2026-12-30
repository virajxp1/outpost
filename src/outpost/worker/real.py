"""Rules for a session in a real repository.

The agent reads files on demand over many turns. OpenCode's requests must match
the calls that the model made, and only the files left behind become the result.
"""

import json
from dataclasses import dataclass, field
from typing import Any

from outpost.adapters.compute.devcontainer import Snapshot
from outpost.adapters.git import MAX_CHANGE_BYTES, MAX_CHANGED_FILES, MAX_FILE_BYTES
from outpost.kernel.chat import parse_chat, unique_fields
from outpost.kernel.images import IMAGES, Environment
from outpost.kernel.spending import REAL_REPOSITORY
from outpost.kernel.stops import NAME_RULE, Stop, Stopped
from outpost.worker import opencode
from outpost.worker.opencode import COMMAND_SECONDS
from outpost.worker.repository import (
    Base,
    file_instructions,
)
from outpost.worker.tools import function_tool, recorded_chat

LISTING_BYTES = 16 << 10
OUTPUT_BYTES = 16 << 10
# OpenCode moves a command to the background after its timeout. The worker's own
# wait must end first, since a background command outlives its turn.
_SHELL_MILLISECONDS = (COMMAND_SECONDS + 60) * 1000
_DAY = 86_400
_CLOCK_MARGIN = 600
_PATH: dict[str, object] = {"description": "File path, relative to the repository"}

TOOLS = json.dumps(
    [
        function_tool(
            "edit",
            "Replace one exact passage in one existing file.",
            path=_PATH,
            oldString={"description": "Exact current text, found once in the file"},
            newString={"description": "Replacement text"},
        ),
        function_tool(
            "write",
            "Create a file or replace all of its contents.",
            path=_PATH,
            content={"description": "The whole new contents"},
        ),
        function_tool(
            "shell",
            "Run one command with sh in the repository and return its output.",
            command={"description": "For example ls, grep, sed or cat"},
        ),
    ],
    sort_keys=True,
)


def config() -> dict[str, object]:
    limits = REAL_REPOSITORY
    return opencode.config() | {
        "agents": {"build": {"system": "Complete the requested change."}},
        # The container is the boundary. This list only selects the tools.
        "permissions": [
            {"action": "*", "resource": "*", "effect": "deny"},
            *(
                {"action": action, "resource": "*", "effect": "allow"}
                for action in ("edit", "shell", "external_directory")
            ),
        ],
        # OpenCode would send its own summary beside the agent's requests.
        "compaction": {"auto": False},
        "tool_output": {"max_bytes": OUTPUT_BYTES},
        "providers": opencode.providers(
            limits.request_bytes + limits.output_tokens, limits.output_tokens
        ),
    }


def steady_zone(now: float, longest: float) -> str | None:
    """Name a time zone without a midnight in the next `longest` seconds.

    OpenCode adds a message when the date changes, which the core refuses. A
    container uses UTC. Twelve hours behind it, a late evening is a morning.
    """
    left = _DAY - now % _DAY
    return None if left > longest + _CLOCK_MARGIN else "Etc/GMT+12"


def _tools(environment: Environment) -> str:
    text = f"{IMAGES[environment.image].tools} are available."
    if not environment.folders:
        return text
    places = ", ".join(
        "the root folder" if folder == "." else folder for folder in environment.folders
    )
    return (
        f"{text} The packages of package-lock.json are already installed in: {places}. "
        "Their install scripts did not run. You cannot install others."
    )


def _names(snapshot: Snapshot, links: frozenset[str]) -> str:
    lines: list[str] = []
    room = LISTING_BYTES
    names = {name: "\n" for name, _, _ in snapshot.files}
    names |= dict.fromkeys(links, " (symbolic link, left out)\n")
    for name, end in sorted(names.items()):
        room -= len((name + end).encode())
        if room < 0:
            break
        lines.append(name + end)
    rest = len(names) - len(lines)
    return "".join(lines) + (f"({rest} more, use ls)\n" if rest else "")


def instructions(prompt: str, base: Base, environment: Environment) -> str:
    """Name the files. The agent reads their contents with its shell."""
    limits = REAL_REPOSITORY
    parts = [
        prompt,
        "Work in the current directory. Read files with shell commands such as ls, "
        "grep, sed and cat. Make the change with edit or write. Then finish with a "
        "one-line summary.",
        f"Limits: {limits.calls} model calls with one tool call each, "
        f"{limits.output_tokens} tokens per reply and "
        f"{limits.request_bytes >> 10} KiB for the whole conversation, so read only "
        f"what you need. A command may run for {COMMAND_SECONDS // 60} minutes and "
        f"shows at most {OUTPUT_BYTES >> 10} KiB. There is no network.",
        _tools(environment),
        f"Edit, add or delete at most {MAX_CHANGED_FILES} files. Each one you write "
        f"must be plain text of at most {MAX_FILE_BYTES >> 10} KiB, and all of them "
        f"together at most {MAX_CHANGE_BYTES >> 20} MiB. Before you finish, delete "
        "build output and scratch files that the repository does not ignore. A path "
        f"may have {NAME_RULE}.",
        "New files that the repository ignores are left out of the change, and so are "
        "installed packages in node_modules, .venv and venv. Outpost refuses any other "
        "change to a package folder that has files in Git.",
        "Outpost refuses a change to dependencies, lockfiles, AGENTS.md, dotfiles and "
        "the settings of CI, hosting, editors or agents. If the task needs one, say so "
        "and stop.",
        file_instructions("Your commands"),
        "When you finish, Outpost runs these commands on your change. Each one starts "
        "in a fresh container and must exit with 0:\n" + "\n".join(environment.checks),
        "The repository's AGENTS.md:\n" + base.rules.decode(errors="replace")
        if base.rules
        else "",
        "Files:\n" + _names(base.snapshot, base.links),
    ]
    text = "\n\n".join(part for part in parts if part)
    # Leave half of the conversation for the work itself.
    if len(json.dumps(text)) > limits.request_bytes // 2:
        raise Stopped(Stop.PROMPT)
    return text


@dataclass(frozen=True)
class _Call:
    id: str
    name: str
    written: str  # The model's own argument text.
    run: dict[str, object]  # What OpenCode was given.


@dataclass
class Conversation:
    """Translate between OpenCode and the core for one session."""

    model: str
    calls: list[_Call] = field(default_factory=list[_Call])

    def request(self, body: bytes) -> bytes:
        """Return the exact text that the core measures and counts."""
        try:
            chat = recorded_chat(body)
            self._restore(chat["messages"])
            chat.update(model=self.model, tools=json.loads(TOOLS))
            encoded = parse_chat(chat, TOOLS)[2]
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            raise Stopped(Stop.REQUEST) from None
        if len(encoded) > REAL_REPOSITORY.request_bytes:
            raise Stopped(Stop.SIZE)
        return encoded.encode()

    def _restore(self, messages: list[dict[str, Any]]) -> None:
        """Require every earlier call in order, then undo the worker's timeout."""
        rows: list[list[dict[str, Any]]] = [
            row.get("tool_calls") or [] for row in messages
        ]
        found = [call for calls in rows for call in calls]
        for call, known in zip(found, self.calls, strict=True):
            function = call["function"]
            ran = json.loads(function["arguments"], object_pairs_hook=unique_fields)
            if (call["id"], function["name"], ran) != (known.id, known.name, known.run):
                raise ValueError
            function["arguments"] = known.written

    def reply(self, stream: str) -> bytes:
        """Remember the model's call and give each command a fixed timeout."""
        first, separator, rest = stream.partition("\n")
        try:
            event = json.loads(first.removeprefix("data: "))
            delta = event["choices"][0]["delta"]
            if "tool_calls" not in delta:
                return stream.encode()
            (call,) = delta["tool_calls"]
            function = call["function"]
            written = function["arguments"]
            run = json.loads(written, object_pairs_hook=unique_fields)
            if function["name"] == "shell":
                if run.keys() != {"command"}:
                    raise ValueError
                run["timeout"] = _SHELL_MILLISECONDS
                function["arguments"] = json.dumps(run)
            self.calls.append(_Call(call["id"], function["name"], written, run))
        except (
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            AttributeError,
            RecursionError,
        ):
            raise Stopped(Stop.REPLY) from None
        return f"data: {json.dumps(event)}{separator}{rest}".encode()


# Include every process that a command left behind. The first one is the
# container's own, which the kernel spares.
STOP_ALL = ("sh", "-c", "kill -9 -1; true")
