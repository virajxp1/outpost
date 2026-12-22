"""Rehearse the live check with real Docker workers and both services in memory."""

import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import check_live_cli

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from support_live import GitHub, live_folder, rehearsal  # noqa: E402


def main():
    remote = GitHub()
    with TemporaryDirectory() as directory, rehearsal(remote) as model:
        folder = live_folder(Path(directory), remote)
        check_live_cli.main([str(folder), "--live"])
        assert not model.replies and list(remote.refs) == [remote.default]
        assert [pull["state"] for pull in remote.pulls] == ["closed"]
    print("PASS rehearsal. Nothing left this computer")


if __name__ == "__main__":
    main()
