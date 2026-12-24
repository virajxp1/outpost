"""Private Discord smoke with a disposable offline engine and synthetic draft."""

import argparse
import os
import sys
from getpass import getpass
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from outpost.kernel.tasks import Signal, State
from outpost.surfaces.discord import Discord, transport


def exercise(folder: Path, owner: str, channel: str, call) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
    from support import accept, core
    from support_validation import _CLI

    docker = folder / "docker"
    docker.write_text(f"#!{sys.executable}\n{_CLI}")
    docker.chmod(0o700)
    os.environ.update(PATH=f"{folder}:{os.environ['PATH']}", DOCKER_HOST="unix:///fake")
    engine = core(folder / "tasks.db", 1)
    bot = Discord(engine, owner, channel, "org/repo", call)
    after = int(
        bot._write("POST", bot.path, content="Discord test · synthetic draft only")
    )
    print("Send !start first, then send the !cancel command shown on its receipt.")
    deadline = monotonic() + 300
    cancelled = False
    while monotonic() < deadline:
        sleep(3)
        after = bot.poll(after)
        routes = engine.inbox.routes(bot.prefix)
        if not cancelled and routes and engine.get(1).state == State.CANCELLED:
            cancelled = True
            print("Cancellation confirmed. Send !start second")
        if cancelled and len(routes) == 2:
            break
    else:
        raise SystemExit("No matching commands within five minutes")
    task = engine.claim()
    if not task or task.number != 2 or not task.session_id:
        raise SystemExit("Unexpected task")
    engine.signal(2, task.session_id, Signal.READY)
    accept(engine, 2, task.session_id)
    url = "https://github.com/org/repo/pull/1"
    engine.finish_publication(2, url)
    bot.deliver()
    bot.deliver()
    page = call("GET", bot.path + "?limit=100", {})
    matches = [m["id"] for m in page if m["content"] == url]
    if not engine.get(2).delivered or matches != [task.origin.split(":")[-1]]:
        raise SystemExit("Expected exactly one matching draft on the second receipt")
    print("Cancellation and one synthetic draft verified")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.parse_args()
    owner = input("Discord owner user ID: ").strip()
    channel = input("Approved private test channel ID: ").strip()
    with TemporaryDirectory() as tmp:
        exercise(Path(tmp), owner, channel, transport(getpass("Bot token: ")))
