from pathlib import Path

import pytest

from outpost.worker.opencode import binary, require_success


# WORKER-1
def test_pin_required(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "opencode"
    path.write_bytes(b"unapproved")
    monkeypatch.setenv("OPENCODE_BIN", str(path))
    with pytest.raises(OSError, match="SHA-256"):
        binary()


# WORKER-1
@pytest.mark.parametrize("exit_code", [0, 1, False])
def test_requires_tool_success(exit_code: object) -> None:
    rows: list[dict[str, object]] = [
        {"type": "idle", "outcome": "succeeded"},
        {"type": "assistant", "finish": "stop"},
        {
            "type": "assistant",
            "content": [
                {
                    "name": "shell",
                    "state": {
                        "status": "completed",
                        "input": {"command": "sh test.sh"},
                        "metadata": {"exit": exit_code, "truncated": False},
                        "content": [{"type": "text", "text": "PASS"}],
                    },
                }
            ],
        },
        {
            "type": "assistant",
            "content": [
                {
                    "name": "edit",
                    "state": {
                        "status": "completed",
                        "input": {"path": "answer.txt"},
                    },
                }
            ],
        },
        {"type": "user"},
    ]
    if type(exit_code) is not int or exit_code != 0:
        with pytest.raises(OSError):
            require_success(rows)
    else:
        require_success(rows)
    with pytest.raises(OSError):
        require_success([rows[0], rows[1], rows[-1]])
