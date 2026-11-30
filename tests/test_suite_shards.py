"""The CI shards must cover the suite exactly once (tests/conftest.py)."""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Enough files that every shard of three owns at least one.
SAMPLE = sorted(str(path.relative_to(ROOT)) for path in (ROOT / "tests").glob("test_g*.py"))


def collect(*options: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
         *options, *SAMPLE],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def node_ids(*options: str) -> list[str]:
    result = collect(*options)
    if result.returncode != 0:
        raise AssertionError(result.stdout + result.stderr)
    return [line for line in result.stdout.splitlines() if "::" in line]


class SuiteShardTest(unittest.TestCase):
    def test_shards_cover_every_test_exactly_once(self) -> None:
        everything = node_ids()
        self.assertGreaterEqual(len(SAMPLE), 3)
        shards = [node_ids("--shard", f"{index}/3") for index in (1, 2, 3)]

        for shard in shards:
            self.assertTrue(shard)
        self.assertEqual(sorted(node for shard in shards for node in shard), sorted(everything))

    def test_a_file_is_never_split_across_shards(self) -> None:
        owners: dict[str, int] = {}
        for index in (1, 2, 3):
            for node in node_ids("--shard", f"{index}/3"):
                self.assertEqual(owners.setdefault(node.partition("::")[0], index), index)

    def test_a_malformed_shard_is_refused(self) -> None:
        for value in ("0/3", "4/3", "1", "a/b", "1/0"):
            with self.subTest(value=value):
                result = collect("--shard", value)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("--shard expects I/N", result.stderr)


if __name__ == "__main__":
    unittest.main()
