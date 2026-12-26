"""Opt-in CI partition. Keep the assignment stable across Python processes."""

from zlib import crc32

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--shard", type=int, choices=range(4))


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    shard = config.getoption("shard")
    if shard is None:
        return
    selected: list[pytest.Item] = []
    excluded: list[pytest.Item] = []
    for item in items:
        target = selected if crc32(item.nodeid.encode()) % 4 == shard else excluded
        target.append(item)
    config.hook.pytest_deselected(items=excluded)
    items[:] = selected
