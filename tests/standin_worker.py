"""The worker process of a live core, with only Docker and OpenCode replaced.

The core starts this file in place of `outpost.worker.main`. It gets the same job,
environment and connection, and runs the same code around a local folder.
"""

import json
import os
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from pathlib import Path
from tempfile import mkdtemp
from typing import Any, cast
from unittest.mock import MagicMock, patch

from support_long import FakeOpenCode
from test_real_worker import Workspace

from outpost.adapters.compute.devcontainer import Snapshot, Worker
from outpost.kernel.images import IMAGES
from outpost.worker import main, packages


class Container(Workspace):
    """A folder that takes the packages as npm would install them."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.fed: dict[str, bytes] = {}

    def feed(
        self,
        command: tuple[str, ...],
        contents: Iterable[tuple[str, bytes]],
        seconds: float,
    ) -> None:
        self.fed = dict(contents)

    def run(self, command: tuple[str, ...], **options: Any) -> bytes:
        if packages._INSTALL not in command:  # pyright: ignore[reportPrivateUsage]
            return super().run(command, **options)
        for path, digest in json.loads(self.fed["list.json"]).items():
            for folder in command[command.index("install") + 1 :]:
                target = self.root / folder / "node_modules" / path.split("/")[1]
                target.mkdir(parents=True)
                (target / "file").write_bytes(self.fed[digest])
        return b"OK"


opened: list[Path] = []


@contextmanager
def launch(snapshot: Snapshot, *, session_id: str, image: str) -> Generator[Worker]:
    assert image in IMAGES and session_id
    # The launcher gives each worker a scratch folder and removes it.
    folder = Path(mkdtemp(dir=os.environ["TMPDIR"]))
    opened.append(folder)
    space = Container(folder)
    space.load(snapshot)
    yield cast(Worker, cast(Any, space))


@contextmanager
def server(*_: object, **__: object) -> Generator[MagicMock]:
    agent = MagicMock()
    agent.exited.return_value = False

    def converse(text: str, model: Callable[[bytes], bytes], calls: int) -> None:
        chat = FakeOpenCode(text)
        while chat.receive(model(chat.body())):
            if "content" in (call := chat.ran[-1]):
                (opened[-1] / call["path"]).write_text(call["content"])

    agent.converse.side_effect = converse
    yield agent


if __name__ == "__main__":
    with patch.object(main, "launch", launch), patch.object(main, "server", server):
        main.main()
