"""Owner-run checks of the two live services. Each runs alone and needs --live.

model   Send one paid OpenRouter request. Save its stream as a test fixture.
github  Open one draft on the disposable repository, then remove it.
"""

import argparse
import json
import secrets
import sys
from base64 import b64encode
from pathlib import Path
from threading import Event
from urllib.parse import quote

from outpost.adapters.github_live import installation_token, request, retire
from outpost.adapters.openrouter import pinned
from outpost.adapters.openrouter_live import LiveRouter, check_key, check_route
from outpost.kernel.chat import check_delta
from outpost.surfaces.cli.client import read_token

MODEL = "anthropic/claude-haiku-5.5"
PROVIDER = "amazon-bedrock"
PRICES = (10, 50)  # USD cents per million input and output tokens.
EDIT = {
    "type": "function",
    "function": {
        "name": "edit",
        "description": "Replace text in a file.",
        "parameters": {
            "type": "object",
            "properties": {
                name: {"type": "string"} for name in ("path", "oldString", "newString")
            },
            "required": ["path", "oldString", "newString"],
            "additionalProperties": False,
        },
    },
}
REQUEST = {
    "model": MODEL,
    "max_completion_tokens": 256,
    "stream": True,
    "stream_options": {"include_usage": True},
    "messages": [
        {"role": "system", "content": "Make the requested edit with one tool call."},
        {"role": "user", "content": "In answer.txt replace wrong with right."},
    ],
    "tools": [EDIT],
}
# Keep these strings. Replace every other one, as it could identify the account.
_KEEP = {"object", "model", "provider", "role", "type", "name", "service_tier"}
_KEEP |= {"content", "arguments", "finish_reason", "native_finish_reason"}


def _clean(value, ids, name=""):
    if isinstance(value, dict):
        return {key: _clean(item, ids, key) for key, item in value.items()}
    if isinstance(value, list):
        return [_clean(item, ids, name) for item in value]
    if name == "created":
        return 0
    if name == "id" and isinstance(value, str):
        return ids.setdefault(value, f"id-{len(ids) + 1}")
    if isinstance(value, str) and name not in _KEEP:
        return "redacted"
    return value


def sanitize(events):
    """Keep the framing and field shapes. Drop identifiers and unknown text."""
    ids = {}
    for event in events:
        for line in event.splitlines():
            if not line.startswith("data: "):
                if line in ("", ": OPENROUTER PROCESSING"):
                    yield line + "\n"
                else:
                    yield ": redacted line\n"
                continue
            try:
                data = json.loads(line[6:])
            except ValueError:
                data = None
            if isinstance(data, dict):
                yield "data: " + json.dumps(_clean(data, ids)) + "\n"
            elif line == "data: [DONE]":
                yield line + "\n"
            else:
                yield ": redacted line\n"


def _called_edit(chunks):
    """A failed or cut-off reply also reports a cost and ends normally."""
    name = call_id = arguments = ""
    finish = None
    for chunk in chunks:
        if not isinstance(chunk, dict) or "error" in chunk:
            return False
        choices = chunk.get("choices", [])
        if type(choices) is not list:
            return False
        for choice in choices:
            if not isinstance(choice, dict) or "error" in choice:
                return False
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                return False
            calls = delta.get("tool_calls") or []
            if type(calls) is not list:
                return False
            for call in calls:
                function = call.get("function") if isinstance(call, dict) else None
                if not isinstance(function, dict):
                    return False
                if function.get("name"):
                    if name and function["name"] != name:
                        return False
                    name = function["name"]
                if isinstance(call.get("id"), str) and call["id"]:
                    call_id = call["id"]
                part = function.get("arguments")
                if part is not None:
                    if not isinstance(part, str):
                        return False
                    arguments += part
            reason = choice.get("finish_reason")
            if reason is not None:
                if not isinstance(reason, str) or (finish and reason != finish):
                    return False
                finish = reason
    if name != "edit" or finish != "tool_calls" or not call_id:
        return False
    try:
        check_delta(
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": call_id,
                        "type": "function",
                        "function": {"name": name, "arguments": arguments},
                    }
                ],
            },
            finish,
            {"edit"},
        )
    except (ValueError, RecursionError):
        return False
    return True


def model(args):
    if args.out.exists():
        raise FileExistsError(f"{args.out} exists. Choose a new file")
    try:
        key = read_token(args.key_file)
    except ValueError:
        raise ValueError(
            f"{args.key_file} must hold the OpenRouter key and be readable only "
            "by you (chmod 600)"
        ) from None
    check_key(key)
    check_route(key, MODEL, PROVIDER)
    body = json.dumps(REQUEST | {"provider": pinned(PROVIDER)})
    # Claim the file first, so a paid reply always has a place to go.
    with args.out.open("x") as out:
        events = []
        try:
            events.extend(LiveRouter(key, *PRICES)(body, Event()))
        finally:
            out.writelines(sanitize(events))
            if not events:  # Nothing was delivered, so allow the same command.
                args.out.unlink()
    chunks = [json.loads(e[6:]) for e in events if e.startswith("data: {")]
    costs = [c["usage"]["cost"] for c in chunks if c.get("usage")]
    if not costs or events[-1] != "data: [DONE]\n\n":
        raise ValueError("The stream has no reported cost or no end marker")
    if not _called_edit(chunks):
        raise ValueError(f"The model did not complete an edit call. See {args.out}")
    print(f"PASS model: {len(chunks)} chunks, {costs[-1]} USD, saved {args.out}")


def _base(token, repository):
    root = f"/repos/{repository}"
    default = request(token, root)["default_branch"]
    base = request(token, f"{root}/branches/{quote(default, safe='')}")
    if base["protected"] is not True:
        raise ValueError("Protect the default branch first")
    return default, base["commit"]["sha"]


def _create(token, repository, branch, default, sha):
    """Commit one new text file on a new branch and open a draft for it."""
    root = f"/repos/{repository}"
    ref = {"ref": f"refs/heads/{branch}", "sha": sha}
    request(token, f"{root}/git/refs", "POST", ref)
    file = {
        "message": "Check draft creation",
        "content": b64encode(b"Disposable draft check\n").decode(),
        "branch": branch,
    }
    name = f"outpost-smoke-{secrets.token_hex(8)}.txt"
    commit = request(token, f"{root}/contents/{name}", "PUT", file)
    draft = {"title": "Outpost smoke check", "head": branch, "base": default}
    pull = request(token, f"{root}/pulls", "POST", draft | {"draft": True})
    if pull["draft"] is not True or pull["head"]["sha"] != commit["commit"]["sha"]:
        raise ValueError("GitHub opened a different pull request")
    return pull["number"]


def github(args):
    repository = args.repo
    if repository.lower() == "virajxp1/outpost":
        raise ValueError("Outpost is never a target")
    # Real tasks use small numbers. No one else can hold a random name.
    branch = f"outpost/{2**64 + secrets.randbits(96)}"
    app = (args.installation_id, args.app_id, args.private_key_file)
    with installation_token(*app, repository) as token:
        base = _base(token, repository)
        print(f"Using branch {branch} on {repository}", flush=True)
        number, failure = None, None
        try:
            number = _create(token, repository, branch, *base)
        except Exception as error:
            failure = error
        finally:
            try:
                retire(token, repository, branch, number=number)
            except Exception as error:
                raise ValueError(
                    f"Delete branch {branch} on {repository} yourself. "
                    f"Cleanup failed: {error}. First error: {failure}"
                ) from None
        if failure is not None:
            raise failure
    url = f"https://github.com/{repository}/pull/{number}"
    print(f"PASS github: {url} opened as a draft, closed, branch deleted")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(required=True)
    paid = commands.add_parser("model", help="one paid OpenRouter request")
    paid.set_defaults(run=model)
    paid.add_argument("--key-file", type=Path, required=True)
    paid.add_argument("--out", type=Path, required=True, help="new fixture file")
    draft = commands.add_parser("github", help="one draft on the test repository")
    draft.set_defaults(run=github)
    draft.add_argument("--repo", required=True, metavar="OWNER/REPO")
    draft.add_argument("--app-id", type=int, required=True)
    draft.add_argument("--installation-id", type=int, required=True)
    draft.add_argument("--private-key-file", type=Path, required=True)
    for command in (paid, draft):
        command.add_argument(
            "--live", action="store_true", required=True, help="approve the real call"
        )
    args = parser.parse_args(argv)
    try:
        args.run(args)
    except Exception as error:
        sys.exit(f"FAIL {type(error).__name__}: {error}")


if __name__ == "__main__":
    main()
