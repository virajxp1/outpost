"""Opt-in capture of a long session. See docs/architecture/opencode.md."""

import json
import re
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from outpost.adapters.compute.devcontainer import launch
from outpost.kernel.chat import unique_fields
from outpost.kernel.images import Environment
from outpost.kernel.spending import REAL_REPOSITORY
from outpost.worker import real
from outpost.worker.main import real_environment
from outpost.worker.opencode import VERSION, server
from outpost.worker.repository import checkout_real

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from support_long import commit, steps, turn, used  # noqa: E402

TRACE = ROOT / "tests/fixtures/opencode/long.json"
# Longer than the two minutes after which OpenCode moves a command away.
SLOW = "sleep 130"
NODE = Environment(image="node-22-alpine", checks=("true",))


def normalize(messages):
    """Remove the date and OpenCode's random file names."""
    text = json.dumps(messages, ensure_ascii=False)
    text = re.sub(r"Today's date: [^\\\"]+", "Today's date: <date>", text)
    return json.loads(re.sub(r"sh_[0-9A-Za-z]{10,}", "sh_<id>", text))


def record(worker, base):
    """Keep the last request, since each earlier one must be its beginning."""
    script = steps(SLOW)
    chat = real.Conversation("synthetic")
    requests, responses = [], []

    def reply(body):
        requests.append(json.loads(body, object_pairs_hook=unique_fields))
        chat.request(body)  # Fail on any shape that the worker refuses.
        index = len(responses)
        responses.append(turn(index, script[index], used=used(index)))
        return chat.reply(responses[-1])

    settings, environment = real.config(), real_environment()
    with server(
        worker, settings=settings, environment=environment, libraries=False
    ) as agent:
        prompt = real.instructions("Fix the price.", base, NODE)
        agent.converse(prompt, reply, REAL_REPOSITORY.calls)
    last = requests[-1]
    messages = last.pop("messages")
    lengths = []
    for request in requests[:-1]:
        earlier = request.pop("messages")
        lengths.append(len(earlier))
        if request != last or earlier != messages[: len(earlier)]:
            raise RuntimeError("A later request rewrote the history")
    tools = last.pop("tools")
    recorded = json.loads((TRACE.parent / "trace.json").read_text())["tools"]
    if tools != recorded:
        raise RuntimeError("Tools differ from the short recording")
    trace = {
        "version": VERSION,
        "request": last,
        "messages": normalize(messages),
        "lengths": [*lengths, len(messages)],
        "responses": responses,
    }
    return json.dumps(trace, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        root = Path(directory)
        base, bundle = commit(root / "source")
        found = checkout_real(root / "objects.git", bundle, base)
        with launch(found.snapshot, image=NODE.image) as container:
            recording = record(container, found)
    if TRACE.exists() and TRACE.read_text() != recording:
        raise SystemExit(
            "Recording differs from the pinned fixture. Refusing overwrite"
        )
    TRACE.write_text(recording)
    print(f"OpenCode {VERSION} for Linux: a long session OK. No network.")
