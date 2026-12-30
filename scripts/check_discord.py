"""Private Discord smoke with a disposable offline engine and synthetic draft.

It reads the bot token from DIRECTORY/discord-token. Needs --live.
"""

import argparse
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from pydantic import TypeAdapter, ValidationError

from outpost.kernel.tasks import Signal, State
from outpost.private import private_directory
from outpost.surfaces.cli.client import read_token
from outpost.surfaces.discord import ID, Denied, Discord, Missing, transport

VIEW = 1 << 10
PERMISSIONS = VIEW | 1 << 11 | 1 << 16  # View, send and read history.
CONTENT, CONTENT_LIMITED = 1 << 18, 1 << 19


def secret(root: Path) -> str:
    try:
        if not private_directory(root):
            raise ValueError
        return read_token(root / "discord-token").get_secret_value()
    except (OSError, ValueError):
        raise SystemExit(
            f"FAIL {root.name} (chmod 700) must hold the bot token in discord-token"
            " (chmod 600)"
        ) from None


class LostReply(OSError):
    """The check discarded an accepted reply."""


def lose_replies(call):
    """Discord accepts the reply, but the bot never learns that."""

    def lossy(method: str, path: str, body: dict[str, object]) -> object:
        result = call(method, path, body)
        if "message_reference" in body:
            raise LostReply("Simulated lost response")
        return result

    return lossy


def patiently(action, *args):
    """Retry outages for a minute, so a blip does not repeat the owner's steps."""
    for left in reversed(range(20)):
        try:
            return action(*args)
        except (Denied, Missing, LostReply):
            raise
        except OSError as error:
            if not left:
                raise
            print(f"{error}. Retrying")
            sleep(3)


def require_content(call) -> tuple[str, str]:
    """Return the application and owner IDs once the bot can read commands."""
    app = call("GET", "/applications/@me", {})
    flags = app.get("flags", 0)
    if not flags & (CONTENT | CONTENT_LIMITED):
        if input("Enable Message Content Intent for this bot? [y/N] ").lower() != "y":
            raise SystemExit("The bot cannot read commands without that intent")
        manual = "Enable Message Content Intent on the portal's Bot page"
        try:
            app = call("PATCH", "/applications/@me", {"flags": flags | CONTENT_LIMITED})
        except OSError as error:
            raise SystemExit(f"FAIL {error}. {manual}, then run again") from None
        if not app.get("flags", 0) & CONTENT_LIMITED:
            raise SystemExit(f"FAIL {manual}, then run again")
    if app.get("team") or not app.get("owner"):
        return app["id"], numeric(input("Your Discord user ID: "))
    return app["id"], app["owner"]["id"]


def numeric(value: str) -> str:
    try:
        return TypeAdapter(ID).validate_python(value.strip())
    except ValidationError:
        raise SystemExit("FAIL Use the numeric ID, not a name") from None


def require_private(call, channel: str, known: tuple[str, str]) -> None:
    found = call("GET", f"/channels/{channel}", {})
    # The @everyone role shares its ID with the server.
    rules = found.get("permission_overwrites", [])
    hidden = any(
        rule["id"] == found.get("guild_id") and int(rule["deny"]) & VIEW
        for rule in rules
    )
    if found["type"] != 0 or not hidden:
        raise SystemExit("Choose a private text channel that denies @everyone access")
    print("Administrators and the server owner can view every channel.")
    others = [r["id"] for r in rules if int(r["allow"]) & VIEW and r["id"] not in known]
    if others:
        print("These role or member IDs can also view the channel:", *others)
        if input("Do they cover only you and the bot? [y/N] ").lower() != "y":
            raise SystemExit("Remove everyone else from the private channel first")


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
    marker = after = patiently(bot.listen, " · test with a synthetic draft")
    print("Send !start first, then send the !cancel command shown on its receipt.")
    deadline = monotonic() + 300

    def verify_recovery() -> None:
        lossy = Discord(engine, owner, channel, "org/repo", lose_replies(call))
        lossy.marker = bot.marker
        try:
            patiently(lossy.deliver)
        except LostReply as error:
            print(f"{error}. Retrying as after a restart")
        else:
            raise SystemExit("FAIL No accepted reply response was discarded")
        patiently(bot.deliver)

    cancelled = False
    while monotonic() < deadline:
        sleep(3)
        after = patiently(bot.poll, after)
        routes = engine.inbox.routes(bot.prefix)
        if not cancelled and routes and engine.get(1).state == State.CANCELLED:
            verify_recovery()
            cancelled = True
            print("Cancellation confirmed. Send !start second")
        if cancelled and len(routes) == 2:
            break
    else:
        raise SystemExit("No matching commands within five minutes")
    # Discord shows no notification while its app is open, so wait for the owner.
    input(
        "Close Discord on your other devices and lock your phone, then press Return"
        " here: "
    )
    task = engine.claim()
    if not task or task.number != 2 or not task.session_id:
        raise SystemExit("Unexpected task")
    engine.signal(2, task.session_id, Signal.READY)
    accept(engine, 2, task.session_id)
    url = "https://github.com/org/repo/pull/1"
    engine.finish_publication(2, url)
    verify_recovery()
    # Earlier runs leave their messages, so look only after this run's marker.
    page = patiently(call, "GET", f"{bot.path}?after={marker}&limit=100", {})
    receipts = [engine.get(number).origin.split(":")[-1] for number in (1, 2)]
    replies = [
        (m["message_reference"]["message_id"], m["content"])
        for m in reversed(page)
        if m.get("message_reference") and m["author"]["id"] == bot.bot
    ]
    if (
        not engine.get(2).delivered
        or [receipt for receipt, _ in replies] != receipts
        or not replies[0][1].endswith("cancelled")
        or not replies[1][1].endswith(f": {url}")
    ):
        raise SystemExit("FAIL Expected one reply to each receipt")
    if input("Did your phone show a notification for the draft? [y/N] ").lower() != "y":
        raise SystemExit("FAIL Check your Discord and phone notification settings")
    print("PASS cancellation, one synthetic draft and its notification")


def main(args: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Private folder with the token.")
    parser.add_argument("--live", action="store_true", required=True)
    root = parser.parse_args(args).directory.resolve()
    try:
        call = transport(secret(root))
    except ValueError as error:
        raise SystemExit(f"FAIL {error}") from None
    try:
        app, owner = require_content(call)
        print(
            "If the bot is not in your server yet, open https://discord.com/oauth2/"
            f"authorize?client_id={app}&scope=bot&permissions={PERMISSIONS}"
        )
        channel = numeric(input("Approved private test channel ID: "))
        require_private(call, channel, (app, owner))
        with TemporaryDirectory() as tmp:
            exercise(Path(tmp), owner, channel, call)
        settings = {"owner": owner, "channel": channel}
        print(
            f'To turn Discord on, add to live.json: "discord": {json.dumps(settings)}'
        )
        print(
            "A task then gets the limits of your worker. With the disposable one that "
            'is 120 seconds. For longer tasks add "time_limit_seconds": 600.'
        )
    except (Denied, Missing) as error:
        raise SystemExit(f"FAIL {error}. Check the token and bot access") from None
    except OSError as error:
        raise SystemExit(f"FAIL {error}. Run the check again") from None


if __name__ == "__main__":
    main()
