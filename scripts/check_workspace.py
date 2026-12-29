"""Copy a workspace with a real node_modules out of a container. Needs npm."""

import re
import subprocess
import sys
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from time import monotonic

import pytest

from outpost.adapters.compute.devcontainer import Snapshot, launch
from outpost.kernel.stops import Stop, Stopped
from outpost.worker import workspace
from outpost.worker.real import STOP_ALL
from outpost.worker.repository import Base

FIXTURE = Path(__file__).resolve().parents[1] / "tests/fixtures/npm"
LONG = f"src/{'long' * 30}.js"
FILES = {path.name: path.read_bytes() for path in FIXTURE.iterdir()} | {
    ".gitignore": b"/dist/\n",
    "app/(shop)/@modal/[id]/c++.js": b"old\n",
    LONG: b"same\n",
    "gone.js": b"old\n",
    "tools/node_modules/own/a.js": b"own\n",
    "logo.bin": bytes(range(256)) * 4000,
}


def installed(root):
    """Install the pinned packages without running any of their code."""
    folder = root / "installed"
    copytree(FIXTURE, folder)
    command = ("npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund")
    subprocess.run(command, cwd=folder, check=True, stdout=sys.stderr)
    links = [p for p in (folder / "node_modules").rglob("*") if p.is_symlink()]
    assert links, "expected links in node_modules/.bin"
    return subprocess.run(
        ("tar", "-cf", "-", "node_modules"),
        cwd=folder,
        check=True,
        stdout=subprocess.PIPE,
    ).stdout


def check(packages):
    base = Base(Snapshot.of(FILES))

    def refuse(worker, command, reason, undo):
        worker.run(("sh", "-ec", command))
        with pytest.raises(Stopped, match=re.escape(reason.value)):
            workspace.changes(worker, base)
        worker.run(("sh", "-ec", undo))

    with launch(base.snapshot, real=True) as worker:
        refuse(worker, "true", Stop.UNCHANGED, "true")
        worker.run(("tar", "-xf", "-"), data=packages)
        count = int(worker.run(("sh", "-c", "find node_modules ! -type d | wc -l")))
        assert count > 1000
        worker.run(
            (
                "sh",
                "-ec",
                """
rm gone.js
echo new > 'app/(shop)/@modal/[id]/c++.js'
echo new > "app/$(printf 'n%.0s' $(seq 200)).js"
mkdir -p dist lib && echo built > dist/a.js && echo new > lib/new.js
(sleep 1000 &)
""",
            )
        )
        worker.run(STOP_ALL)
        # An agent can use all of the space and all of the names in /tmp.
        fill = "cat /dev/zero > /tmp/full 2>/dev/null; ! echo x > /tmp/more"
        worker.run(("sh", "-c", f"({fill}) 2>/dev/null"))
        started = monotonic()
        changed = workspace.changes(worker, base)
        seconds = monotonic() - started
        assert changed == {
            "gone.js": None,
            "app/(shop)/@modal/[id]/c++.js": (b"new\n", False),
            f"app/{'n' * 200}.js": (b"new\n", False),
            "lib/new.js": (b"new\n", False),
        }
        own = "tools/node_modules/own/a.js"
        refuse(worker, f"echo x >> {own}", Stop.PACKAGES, f"echo own > {own}")
        refuse(worker, f"mv {own} kept", Stop.PACKAGES, f"mv kept {own}")
        more = "tools/node_modules/more.js"
        refuse(worker, f"echo x > {more}", Stop.PACKAGES, f"rm {more}")
        refuse(worker, "echo x > 'a b.js'", Stop.NAME, "rm 'a b.js'")
        refuse(worker, "mkfifo pipe", Stop.LINK, "rm pipe")
        refuse(worker, "ln -s /etc/passwd link", Stop.LINK, "rm link")
        refuse(worker, "ln lib/new.js hard", Stop.LINK, "rm hard")
        refuse(worker, "chmod 0 lib/new.js", Stop.UNREADABLE, "chmod 644 lib/new.js")
        refuse(
            worker,
            "rm -r node_modules; head -c 70000000 /dev/zero > big",
            Stop.TOTAL,
            "rm big",
        )
        refuse(
            worker, "mkdir out; cd out; seq 30 | xargs touch", Stop.FILES, "rm -r out"
        )
    print(f"workspace: {count} package files left out, copied in {seconds:.2f}s")


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        check(installed(Path(directory)))
