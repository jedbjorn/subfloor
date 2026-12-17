#!/usr/bin/env python3
"""Pin the boot skill listing's usable one-sentence summaries."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / ".super-coder"
sys.path.insert(0, str(ENGINE / "render"))
sys.path.insert(0, str(ENGINE / "scripts"))
import compose  # noqa: E402


SKILL_SUMMARY_FLOOR = 40


class BootSkillSummaryTest(unittest.TestCase):
    def test_boot_skill_listing_keeps_a_usable_summary_for_every_shipped_skill(self):
        # Some harnesses get no native skill listing, so the boot line is the
        # only trigger: it keeps the whole first sentence, never a fragment.
        import seed_skills

        self.assertEqual(
            compose._skill_summary("Admin work — run when X happens. More detail."),
            "Admin work — run when X happens",
        )
        roots = (ENGINE / "assets" / "skills", ENGINE / "assets" / "seed" / "skills")
        paths = sorted(p for r in roots if r.exists() for p in r.glob("*/SKILL.md"))
        self.assertTrue(paths)
        for path in paths:
            with self.subTest(skill=path.parent.name):
                summary = compose._skill_summary(
                    seed_skills.parse_skill(path)["description"]
                )
                self.assertGreaterEqual(len(summary), SKILL_SUMMARY_FLOOR, summary)
                self.assertLessEqual(len(summary), compose.SKILL_SUMMARY_CHARS + 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
