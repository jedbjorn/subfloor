"""Suite-wide pytest options."""

from __future__ import annotations

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--shard",
        default=None,
        metavar="I/N",
        help="run only shard I of N; test files are dealt across shards in sorted order",
    )


def _shard(value: str) -> tuple[int, int]:
    index, _, count = value.partition("/")
    if not (index.isdecimal() and count.isdecimal() and 1 <= int(index) <= int(count)):
        raise pytest.UsageError(f"--shard expects I/N with 1 <= I <= N, got {value!r}")
    return int(index), int(count)


def pytest_configure(config: pytest.Config) -> None:
    if config.getoption("--shard"):
        _shard(config.getoption("--shard"))


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Keep the test files this shard owns.

    Every collected file belongs to exactly one shard: the sorted file list is
    dealt out in turn, so the shards of one commit cover the suite with no
    overlap and no file can fall outside all of them.
    """
    value = config.getoption("--shard")
    if not value:
        return
    index, count = _shard(value)
    files = sorted({item.nodeid.partition("::")[0] for item in items})
    owned = set(files[index - 1 :: count])
    kept = [item for item in items if item.nodeid.partition("::")[0] in owned]
    dropped = [item for item in items if item.nodeid.partition("::")[0] not in owned]
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = kept
