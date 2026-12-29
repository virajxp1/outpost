"""A long scripted session in a repository with names like a real one."""

import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from support_chat import TRACE
from support_worker import AUTHOR

from outpost.adapters.git import git

PAGE = "app/(shop)/@modal/[id]/c++.tsx"
OLD = "export const price = 1\n"
NEW = "export const price = 2\n"
FILES: dict[str, bytes] = {
    ".github/workflows/check.yml": b"on: push\n",
    ".gitignore": b"node_modules\n",
    "AGENTS.md": b"Keep prices whole.\n",
    "README.md": b"A shop.\n",
    PAGE: OLD.encode(),
    "logo.png": b"\x89PNG\0\xff",
    "large.txt": b"x" * 300_000,
    "run.sh": b"echo old\n",
}
LINK = "current"
SCRIPT = "run.sh"


def commit(root: Path) -> tuple[str, bytes]:
    root.mkdir()
    git(root, "init", "--template=", "--object-format=sha1", "-b", "base")
    for name, data in FILES.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    (root / LINK).symlink_to("README.md")
    (root / SCRIPT).chmod(0o755)
    git(root, "add", "-A")
    git(root, *AUTHOR, "commit", "-m", "base")
    base = git(root, "rev-parse", "HEAD").decode().strip()
    return base, git(root, "bundle", "create", "--version=2", "-", "refs/heads/base")


# The agent's commands must not load OpenCode's own C++ library.
LIBRARY = 'echo "library path: ${LD_LIBRARY_PATH-unset}"'

# Delete one file, add another and leave packages behind.
TIDY = (
    "rm README.md && mkdir -p lib node_modules/.bin && echo x > lib/new.ts && "
    "ln -s ../x node_modules/.bin/x"
)

type Step = tuple[str, dict[str, str]] | str


def steps(slow: str = "sleep 1") -> list[Step]:
    """Fourteen tool calls and a closing message."""
    return [
        ("shell", {"command": "ls -a"}),
        ("shell", {"command": "grep -rn price app"}),
        ("shell", {"command": f"cat '{PAGE}'"}),
        ("shell", {"command": "echo partial; exit 3"}),
        ("shell", {"command": "printf 'жж %s\\n' \"$(cat AGENTS.md)\""}),
        ("shell", {"command": f"test ! -e {LINK} && echo no link; {LIBRARY}"}),
        ("edit", {"path": PAGE, "oldString": "missing", "newString": "x"}),
        ("edit", {"path": PAGE, "oldString": "= 1", "newString": "= 3"}),
        ("write", {"path": PAGE, "content": NEW}),
        ("shell", {"command": "seq 1 20000"}),
        ("shell", {"command": f"{slow}; echo waited"}),
        ("shell", {"command": f"cat '{PAGE}'"}),
        ("edit", {"path": SCRIPT, "oldString": "old", "newString": "new"}),
        ("shell", {"command": TIDY}),
        "The price is 2.",
    ]


def turn(index: int, step: Step, model: str = "synthetic", used: int = 100) -> str:
    """One reply as the core returns it. Keep the model's own argument spacing."""
    delta: dict[str, object] = {"role": "assistant"}
    if isinstance(step, str):
        delta["content"] = step
    else:
        name, arguments = step
        function = {"name": name, "arguments": json.dumps(arguments, indent=1)}
        call = {"index": 0, "id": f"call_{index}", "type": "function"}
        delta["tool_calls"] = [call | {"function": function}]
    head = {"id": f"chatcmpl-{index}", "object": "chat.completion.chunk"}
    head |= {"created": 1, "model": model}  # pyright: ignore[reportAssignmentType]
    reason = "stop" if isinstance(step, str) else "tool_calls"
    usage = {"prompt_tokens": used, "completion_tokens": 10, "total_tokens": used + 10}
    first = head | {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
    nothing: dict[str, object] = {}
    last = head | {
        "choices": [{"index": 0, "delta": nothing, "finish_reason": reason}],
        "usage": usage | {"cost": 0.0001},
    }
    return f"data: {json.dumps(first)}\n\ndata: {json.dumps(last)}\n\ndata: [DONE]\n\n"


def events(stream: str) -> list[str]:
    """Split a reply as the provider's transport delivers it."""
    return [part + "\n\n" for part in stream.split("\n\n")[:-1]]


def used(index: int) -> int:
    """Report a nearly full context from the sixth call on."""
    return 190_000 if index >= 5 else 100


class FakeOpenCode:
    """Send requests in the shape that the recording shows."""

    def __init__(self, prompt: str = "Fix the price.") -> None:
        self.messages: list[dict[str, Any]] = [
            {"role": "system", "content": "Complete the requested change."},
            {"role": "user", "content": prompt},
        ]
        self.ran: list[dict[str, Any]] = []

    def body(self, **change: object) -> bytes:
        chat = {
            "model": "synthetic",
            "messages": self.messages,
            "stream": True,
            "stream_options": {"include_usage": True},
            "max_completion_tokens": 4096,
            "tools": TRACE["tools"],
        }
        return json.dumps(chat | change, ensure_ascii=False).encode()

    def receive(self, stream: bytes, result: str = "ok") -> bool:
        """Replay a tool call with its result. Return False on the last message."""
        delta = json.loads(stream.split(b"\n", 1)[0].removeprefix(b"data: "))
        delta = delta["choices"][0]["delta"]
        if "tool_calls" not in delta:
            return False
        (call,) = delta["tool_calls"]
        arguments = json.loads(call["function"]["arguments"])
        self.ran.append(arguments)
        call["function"]["arguments"] = json.dumps(
            arguments, ensure_ascii=False, separators=(",", ":")
        )
        del call["index"]
        self.messages += [
            {"role": "assistant", "content": None, "tool_calls": [call]},
            {"role": "tool", "tool_call_id": call["id"], "content": result},
        ]
        return True

    def converse(self, model: Callable[[bytes], bytes], limit: int = 100) -> int:
        for index in range(limit):
            if not self.receive(model(self.body())):
                return index + 1
        return limit


def sent_calls(script: Sequence[Step]) -> list[str]:
    """The exact argument text of every call the model made."""
    return [json.dumps(s[1], indent=1) for s in script if not isinstance(s, str)]
