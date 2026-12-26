import subprocess
import sys
from collections import Counter
from pathlib import Path


def collect(*args: str) -> list[str]:
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "src", "tests", *args],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        text=True,
        capture_output=True,
    )
    ids = [line for line in result.stdout.splitlines() if "::" in line]
    assert ids
    return ids


def test_shards() -> None:
    # CI-1
    expected = Counter(collect())
    actual = Counter(
        node
        for index in range(4)
        for node in collect("-p", "tests.shards", "--shard", str(index))
    )
    assert actual == expected
