"""Narrow the pinned OpenCode tools to one edit and one foreground test."""

import hashlib
import json
from typing import Any, cast

from outpost.kernel.chat import unique_fields
from outpost.worker.repository import (
    MAX_REQUEST,
    MODEL,
    TEST,
    TEST_COMMAND,
    file_instructions,
)

# SHA-256 of the tool definitions that the pinned OpenCode sends.
_RECORDED = "dda1157303961168fcf0b86e2a55c3a5997d2c5bbeb8f5b6880e6e5b22ed8048"


def function_tool(
    name: str, about: str, **fields: dict[str, object]
) -> dict[str, object]:
    properties = {key: {"type": "string"} | more for key, more in fields.items()}
    parameters = {
        "type": "object",
        "properties": properties,
        "required": list(fields),
        "additionalProperties": False,
    }
    return {
        "type": "function",
        "function": {"name": name, "description": about, "parameters": parameters},
    }


TOOLS = json.dumps(
    [
        function_tool(
            "edit",
            "Replace one exact passage in one existing file.",
            path={"description": "File path as listed, relative to the repository"},
            oldString={"description": "Exact current text, found once in the file"},
            newString={"description": "Replacement text"},
        ),
        function_tool("shell", "Run the test.", command={"enum": [TEST_COMMAND]}),
    ],
    sort_keys=True,
)


def recorded_chat(body: bytes) -> dict[str, Any]:
    """Parse a request that still has the recorded model name and tools."""
    try:
        parsed = json.loads(body, object_pairs_hook=unique_fields)
    except (ValueError, TypeError):
        raise ValueError("Unexpected OpenCode request") from None
    if not isinstance(parsed, dict):
        raise ValueError("Unexpected OpenCode request")
    chat = cast(dict[str, Any], parsed)
    recorded = json.dumps(chat.get("tools"), sort_keys=True).encode()
    if chat.get("model") != MODEL or hashlib.sha256(recorded).hexdigest() != _RECORDED:
        raise ValueError("Unexpected OpenCode request")
    return chat


def live_chat(body: bytes, model: str) -> bytes:
    """Address the approved model and offer it only the narrowed tools."""
    chat = recorded_chat(body)
    messages: list[dict[str, Any]] = chat.get("messages", [])
    for previous, current in zip(messages, messages[1:], strict=False):
        match previous:
            case {"tool_calls": [{"function": {"name": "shell"}}]} if (
                current.get("content") != "PASS"
            ):
                raise ValueError("Unexpected shell output")
            case _:
                pass
    chat.update(model=model, tools=json.loads(TOOLS))
    data = json.dumps(chat, allow_nan=False, ensure_ascii=False).encode()
    if len(data) > MAX_REQUEST:
        raise ValueError("Model request too large")
    return data


def instructions(prompt: str, files: dict[str, bytes]) -> str:
    """Show every file, since the model has no tool to read one."""
    listing = "".join(
        f"--- {name}\n{text}" + ("" if text.endswith("\n") else "\n")
        for name, text in (
            (name, data.decode()) for name, data in sorted(files.items())
        )
    )
    text = (
        f"{prompt}\n\nMake one edit call that completes the task in one existing "
        f"file. Then make one shell call with {TEST_COMMAND}. Send one tool call per "
        f"turn. Then finish with a one-line summary. Do not change {TEST}.\n\n"
        f"{file_instructions('The test')}\n\n"
        f"The repository contains only these files:\n{listing}"
    )
    if len(json.dumps(text, ensure_ascii=False).encode()) > MAX_REQUEST - (8 << 10):
        raise ValueError("Task prompt and repository are too large")
    return text
