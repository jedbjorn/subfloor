"""Suite-wide pytest options."""

from __future__ import annotations

import zlib

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--shard",
        default=None,
        metavar="I/N",
        help="run only shard I of N; each test file belongs to one shard by a hash of its path",
    )


def _shard(value: str) -> tuple[int, int]:
    index, _, count = value.partition("/")
    if not (index.isdecimal() and count.isdecimal() and 1 <= int(index) <= int(count)):
        raise pytest.UsageError(f"--shard expects I/N with 1 <= I <= N, got {value!r}")
    return int(index), int(count)


def pytest_configure(config: pytest.Config) -> None:
    if config.getoption("--shard"):
        _shard(config.getoption("--shard"))


# Mixed into the path hash so the eight CI shards carry near-equal measured
# time. Any value is correct: it only moves files between shards. To retune,
# sum per-file durations from a CI run with `--durations=0 --durations-min=0`
# and pick the value with the smallest slowest shard.
SHARD_SALT = "7458"


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Keep the test files this shard owns.

    A file's shard is a hash of its path, so every file belongs to exactly one
    shard and adding or removing a file never moves another. A shard therefore
    runs the same files in the same order on every run.
    """
    value = config.getoption("--shard")
    if not value:
        return
    index, count = _shard(value)

    def owned(item: pytest.Item) -> bool:
        path = item.nodeid.partition("::")[0]
        return zlib.crc32((SHARD_SALT + path).encode()) % count == index - 1

    dropped = [item for item in items if not owned(item)]
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = [item for item in items if owned(item)]
