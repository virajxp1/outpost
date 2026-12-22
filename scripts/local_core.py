"""Serve a disposable core with real Docker workers and a fake GitHub and model."""

import json
import logging
import secrets
import signal
import sys
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from ssl import PEM_cert_to_DER_cert
from threading import Event

from check_worker import repository
from pydantic import SecretStr
from support_chat import TRACE
from test_listeners import LOCAL, identity
from test_openrouter import events
from test_publication import Remote
from test_repositories import POLICY, REPO

from outpost.adapters.openrouter import OpenRouter
from outpost.features.local import LocalCompute
from outpost.features.tasks import TaskEngine
from outpost.service import run_core


def replay(encoded, abort):
    """Choose the recorded turn by the tool results already in the request."""
    messages = json.loads(encoded)["messages"]
    return events(sum(message["role"] == "tool" for message in messages))


def model():
    tools = json.dumps(TRACE["tools"], sort_keys=True)
    return OpenRouter("fixture", True, tools, 1024, 1000, 1000, len, replay)


def prepare(root):
    """Create the private files a core needs. Refuse to reuse a directory."""
    root.mkdir(mode=0o700)
    token = SecretStr(secrets.token_hex(32))
    path = root / "owner-token"
    path.touch(mode=0o600)
    path.write_text(token.get_secret_value() + "\n")
    TaskEngine(root / "tasks.db").set_daily_budget(500)
    cert, key, _ = identity(root)
    return token, path, cert, key


def main(root):
    token, path, cert, key = prepare(root)
    remote = repository(root / "source", Remote)
    started = Future()
    stop = Event()
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, lambda *_: stop.set())
    compute = LocalCompute(
        lambda: (LOCAL, started.result(timeout=10)[1]),
        sha256(PEM_cert_to_DER_cert(cert.read_text())).hexdigest(),
    )
    # Closing runs last, after the core stops, even if the core fails.
    with closing(compute), ThreadPoolExecutor(1) as pool:
        core = pool.submit(
            run_core,
            root / "tasks.db",
            token,
            POLICY,
            remote.app(),
            compute,
            {},
            chat_routes={"synthetic": model()},
            address=LOCAL,
            cert=cert,
            key=key,
            stop=stop,
            owner_port=0,
            worker_port=0,
            started=started,
        )
        try:
            port = started.result(timeout=30)[0]
            print(f"--core http://{LOCAL}:{port} --token-file {path}", flush=True)
            print(f"Repository {REPO}. Press Ctrl-C to stop.", flush=True)
            core.result()
        finally:
            stop.set()
    print(f"Stopped. Fake GitHub writes: {remote.writes}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: local_core.py NEW_DIRECTORY")
    logging.basicConfig()
    main(Path(sys.argv[1]).resolve())
