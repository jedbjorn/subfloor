"""Regression tests for the fresh-install shell/worktree contract."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".super-coder" / "render"))
import compose


class FreshInstallShellContractTest(unittest.TestCase):
    def test_install_is_committed_before_first_shell_worktree(self) -> None:
        for relative in ("README.md", "docs/quick-start.md"):
            text = (ROOT / relative).read_text()
            commit = text.index(
                'git commit --no-verify -m "chore: install subfloor"'
            )
            launch = text.index("subfloor launch", commit)
            enter = text.index("subfloor enter", launch)
            self.assertLess(commit, launch, relative)
            self.assertLess(launch, enter, relative)

    def test_rendered_api_guidance_uses_path_launcher(self) -> None:
        rendered = compose.render_api(8837, "configured")
        self.assertIn("`sc mem`", rendered)
        self.assertNotIn("`./sc mem`", rendered)
        boot = (
            ROOT / ".super-coder" / "templates" / "boot.md"
        ).read_text()
        self.assertNotIn("./sc", boot)
        dogfood = (
            ROOT / ".super-coder" / "scripts" / "seed_dogfood.py"
        ).read_text()
        self.assertNotIn("./sc mem", dogfood)

    def test_map_guidance_targets_canonical_local_map_state(self) -> None:
        # The Cartographer procedure is retired; the extractor reference and
        # the user guide carry the map's local-state locations instead.
        extractors = (
            ROOT / ".super-coder" / "templates" / "map_extractors" / "README.md"
        ).read_text()
        guide = (ROOT / "docs" / "README.md").read_text()
        self.assertIn("`.sc-state/map_extractors/<name>.py`", extractors)
        self.assertIn("`.sc-state/local/map/config.json`", extractors)
        self.assertIn("`.sc-state/local/map/config.json`", guide)
        self.assertNotIn("SC_ROOT", extractors)
        self.assertFalse(
            (ROOT / ".super-coder" / "templates" / "shells" / "cartographer.md").exists())

if __name__ == "__main__":
    unittest.main()
