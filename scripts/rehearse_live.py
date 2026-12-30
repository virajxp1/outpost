"""Rehearse the live core with real Docker workers and both services in memory.

First the check for the disposable worker, then one task with the real one. That one
downloads its packages from the public npm registry.
"""

import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
from unittest.mock import patch

import check_live_cli

from outpost import live
from outpost.features.tasks import TaskEngine
from outpost.kernel.tasks import FINAL, State, TaskRequest
from outpost.surfaces.cli.client import Client, read_token

TESTS = Path(__file__).resolve().parents[1] / "tests"
sys.path.insert(0, str(TESTS))
from support_live import (  # noqa: E402
    NUMBER,
    REAL_MODEL,
    REPO,
    GitHub,
    live_folder,
    rehearsal,
)
from support_long import turn  # noqa: E402

CHECK = "npx --no-install tsc --noEmit index.ts"
NEW = "export const price: number = 2\n"
STEPS = [
    ("shell", {"command": CHECK}),
    ("write", {"path": "index.ts", "content": NEW}),
    "Done.",
]
SETTINGS = {
    "worker": "real",
    "model": REAL_MODEL,
    "daily_cents": live.REAL.limits.daily_cents,
    "environment": {"image": "node-22-alpine", "folders": ["."], "checks": [CHECK]},
}


def _task(folder, url):
    """Submit one task with the limits of the real worker and wait for its end."""
    owner = Client(url, read_token(folder / live.OWNER_TOKEN))
    number = owner.submit(
        TaskRequest(
            repository=REPO,
            prompt="Set the price to 2.",
            budget_cents=live.REAL.task_cents,
            time_limit_seconds=live.REAL.task_seconds,
        )
    ).number
    deadline = monotonic() + 420
    while (task := owner.status(number)).state not in FINAL:
        if monotonic() > deadline:
            raise live.SetupError("The task did not end in time")
        sleep(0.5)
    return task


def real(root):
    """Serve the folder as the owner would, with the real worker."""
    remote, stop, ended = GitHub(), Event(), []
    files = {
        path.name: path.read_bytes() for path in (TESTS / "fixtures/npm").iterdir()
    }
    files["index.ts"] = "export const price: number = 1\n"
    folder = live_folder(root, remote, files, **SETTINGS)

    def work(url):
        try:
            ended.append(_task(folder, url))
        finally:
            stop.set()

    turns = [turn(index, step, REAL_MODEL) for index, step in enumerate(STEPS)]
    key = {"limit": live.REAL.key.usd, "limit_reset": live.REAL.key.reset}
    with rehearsal(remote, turns, **key) as model:
        live.run(folder, stop, lambda url: Thread(target=work, args=(url,)).start())
    assert ended, "the task did not end"
    task = ended[0]
    assert (task.state, task.reason) == (State.SUCCEEDED, None), task
    (pull,) = remote.pulls
    engine = TaskEngine(folder / live.QUEUE, create=False)
    assert pull["draft"] and engine.get(1).checked_tip == pull["head"]["sha"]
    assert CHECK in pull["body"] and "worker reported" in pull["body"]
    assert engine.get(1).cleaned and not model.replies and not remote.tokens


def main():
    remote = GitHub()
    served = patch.object(live, "SERVED", {(REPO, NUMBER): live.WORKERS})
    with TemporaryDirectory() as directory, served, rehearsal(remote) as model:
        folder = live_folder(Path(directory), remote)
        check_live_cli.main([str(folder), "--live"])
        assert not model.replies and list(remote.refs) == [remote.default]
        assert [pull["state"] for pull in remote.pulls] == ["closed"]
    print("PASS rehearsal of the disposable worker. Nothing left this computer")
    with TemporaryDirectory() as directory, served:
        real(Path(directory).resolve())
    print("PASS rehearsal of the real worker. Only packages came from npm")


if __name__ == "__main__":
    main()
