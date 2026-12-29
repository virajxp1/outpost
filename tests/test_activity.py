from pathlib import Path

import pytest
from test_core_api import wired
from test_files import clients, inert
from test_publication import Remote

from outpost.features.files import FileLimits

ROOT = "/tasks/1/activity"
EDIT = dict(
    kind="edit", path="a.txt", added=1, removed=0, diff="+hello", truncated=False
)
TEST = dict(
    kind="test", command="sh test.sh", passed=True, output="PASS", truncated=False
)


# ACT-1 ACT-2 PANEL-12
def test_activity(tmp_path: Path) -> None:
    path = tmp_path / "db"
    owner, worker, route = clients(path)
    url = route.removesuffix("files") + "activity"
    before = owner.get("/tasks/1/events").json()
    assert owner.get(ROOT, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert worker.post(url.replace("/1/", "/2/"), json=EDIT).status_code == 401
    for entry in [EDIT, EDIT, TEST]:
        assert worker.post(url, json=entry).is_success
    response = owner.get(ROOT)
    inert(response.headers)
    assert response.json() == {
        "source": "worker",
        "entries": [EDIT, TEST],
        "limited": False,
        "dropped": False,
        "expired": False,
    }
    assert owner.get("/tasks/2/activity").json()["entries"] == []
    assert owner.get("/tasks/1/events").json() == before
    assert owner.post("/tasks/1/cancel").is_success
    assert worker.post(url, json=TEST).status_code == 401
    assert wired(path, Remote())[2].get(ROOT).json() == response.json()
    reopened = wired(path, Remote(), file_limits=FileLimits(retention_days=0))[2]
    assert reopened.get(ROOT).json() == {
        "source": "worker",
        "entries": [],
        "limited": False,
        "dropped": False,
        "expired": True,
    }
    # Task 2 never ran and has not ended, so nothing of it can have expired.
    assert reopened.get("/tasks/2/activity").json()["expired"] is False


# ACT-1
def test_reject(tmp_path: Path) -> None:
    owner, worker, route = clients(tmp_path / "db")
    url = route.removesuffix("files") + "activity"
    for entry in [
        EDIT | {"added": True},
        EDIT | {"removed": -1},
        TEST | {"passed": 1},
        TEST | {"kind": "other"},
        TEST | {"extra": 1},
        {},
        TEST | {"output": "X" * 2049},
    ]:
        assert worker.post(url, json=entry).status_code == 400
    assert worker.post(url, content=b'{"kind":"test","kind":"edit"}').status_code == 400
    assert worker.post(url, content=b"x" * 16385).status_code == 413
    assert owner.get(ROOT).json()["entries"] == []
    assert worker.post(
        url, json=TEST | {"output": "\x1b[31msk-abcdefgh\x00\r"}
    ).is_success
    assert owner.get(ROOT).json()["entries"][0]["output"] == "<redacted>"


# ACT-2
def test_full(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner, worker, route = clients(tmp_path / "db")
    monkeypatch.setattr("outpost.features.activity.MAX_ROWS", 1)
    url = route.removesuffix("files") + "activity"
    assert worker.post(url, json=EDIT).is_success
    assert worker.post(url, json=TEST).is_success
    assert owner.get(ROOT).json() == {
        "source": "worker",
        "entries": [EDIT],
        "limited": True,
        "dropped": True,
        "expired": False,
    }


# ACT-2
def test_truncated(tmp_path: Path) -> None:
    from outpost.worker import activity

    owner, worker, route = clients(tmp_path / "db")
    url = route.removesuffix("files") + "activity"

    def post(action: str, data: bytes) -> bytes:
        assert action == "activity"
        assert len(data) <= 16384
        assert worker.post(url, content=data).is_success
        return b""

    activity.edit(post, ["dir/" * 70 + "a"], _repo(tmp_path, b"x" * 4096, b"y" * 4096))
    activity.result(post, b"x" * 3000, False)
    feed = owner.get(ROOT).json()
    assert feed["limited"]
    edit, test = feed["entries"]
    assert edit["added"] == edit["removed"] == 1
    assert edit["truncated"] and test["truncated"]
    assert len(test["output"]) == 2048


def test_controls(tmp_path: Path) -> None:
    from outpost.worker import activity

    owner, worker, route = clients(tmp_path / "db")
    url = route.removesuffix("files") + "activity"

    def post(action: str, data: bytes) -> bytes:
        assert b"sk-abcdefgh" not in data
        assert worker.post(url, content=data).is_success
        return b""

    diff = "-return False\n+\treturn False\ntoken\tsk-abcdefgh"
    assert worker.post(url, json=EDIT | {"diff": diff}).is_success
    entry = owner.get(ROOT).json()["entries"][0]
    assert "sk-abcdefgh" not in entry["diff"]
    assert "+\\treturn False" in entry["diff"]
    activity.result(post, b"token\x1b[31msk-abcdefgh\x1b[0m", False)
    assert "<redacted>" in owner.get(ROOT).json()["entries"][1]["output"]


def test_marker() -> None:
    from outpost.worker import main

    assert main.test_output(b"real\n[exit failure]\n0") == (
        b"real\n[exit failure]",
        False,
    )
    assert main.test_output(b"PASS\n1") == (b"PASS", False)
    assert main.test_output(b"PASS\n0") == (b"PASS", True)


def test_repeated_lines(tmp_path: Path) -> None:
    import json

    from outpost.worker import activity

    reports: list[bytes] = []

    def post(action: str, data: bytes) -> bytes:
        reports.append(data)
        return b""

    lines = b"pass\n" * 100
    activity.edit(post, ["a"], _repo(tmp_path, lines * 3, lines + b"x=1\n" + lines * 2))
    edit = json.loads(reports[0])
    assert (edit["added"], edit["removed"]) == (1, 0)
    assert "+x=1" in edit["diff"]


def test_styled_token(tmp_path: Path) -> None:
    from outpost.worker import activity

    owner, worker, route = clients(tmp_path / "db")
    url = route.removesuffix("files") + "activity"
    styled = "sk-abcdefgh\x1b[31mSECRET123"
    assert worker.post(url, json=EDIT | {"diff": styled}).is_success
    assert "SECRET123" not in owner.get(ROOT).text

    def post(action: str, data: bytes) -> bytes:
        assert b"SECRET123" not in data
        assert worker.post(url, content=data).is_success
        return b""

    activity.result(post, styled.encode(), False)
    assert owner.get(ROOT).json()["entries"][1]["output"] == "<redacted>"


def _repo(root: Path, before: bytes, after: bytes) -> Path:
    from outpost.adapters.git import git
    from outpost.worker.repository import proposal

    repo = root / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "a").write_bytes(before)
    git(repo, "add", "a")
    git(
        repo,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.org",
        "commit",
        "-m",
        "base",
    )
    proposal(repo, git(repo, "rev-parse", "HEAD").decode().strip(), after, "a")
    return repo


def test_hunk_heading(tmp_path: Path) -> None:
    import json

    from outpost.worker import activity

    reports: list[bytes] = []

    def post(action: str, data: bytes) -> bytes:
        reports.append(data)
        return b""

    context = b"x" * 70 + b" sk-abcdefghijklmnop\n\n\n\n"
    before = context + b"old\n" + b"\n" * 4 + context + b"old\n"
    activity.edit(post, ["a"], _repo(tmp_path, before, before.replace(b"old", b"new")))
    diff = json.loads(reports[0])["diff"]
    assert "sk-" not in diff
    assert diff.count("@@ -") == diff.count("-old\n+new") == 2
