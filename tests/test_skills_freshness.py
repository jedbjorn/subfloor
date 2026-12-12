#!/usr/bin/env python3
"""Tests for the engine-skill staleness guard (seed_skills.stale_engine_skills)
and the render-flat refusal it backs (render._guard_fresh).

Stdlib `unittest`, matching the engine's no-dependency style. Builds a throwaway
file DB shaped like the shipped engine (schema.sql + every migration), which
seeds the engine catalogue from 0001 — i.e. the DB starts FRESH, exactly current
with assets/skills/. The tests then perturb it to prove the guard:

  • fresh DB → no stale skills
  • an engine skill whose live body was rolled back → flagged (the real bug:
    a DB built before a `seed-skills` regen carries the old body)
  • a PROJECT-LOCAL skill (name absent from assets/skills/) → never flagged,
    even when its body differs from everything. This is the load-bearing
    property: admin-authored repo-local skills must be safe from a guard that
    only knows the engine catalogue.
  • the self-heal (sync_engine_skills / render._heal_fresh) repairs stale
    engine skills from assets and leaves project-local skills untouched.

Run:
    python3 tests/test_skills_freshness.py
"""
from __future__ import annotations

import io
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ENGINE = Path(__file__).resolve().parents[1] / ".super-coder"
SCHEMA = ENGINE / "schema.sql"
MIGRATIONS = ENGINE / "migrations"

sys.path.insert(0, str(ENGINE / "render"))
sys.path.insert(0, str(ENGINE / "scripts"))
import seed_skills  # noqa: E402
import render as render_mod  # noqa: E402


def build_engine_db(path: Path) -> None:
    """A throwaway file DB shaped like the shipped engine: schema + every
    migration (so 0001 seeds the engine catalogue, current with assets)."""
    con = sqlite3.connect(path)
    con.executescript(SCHEMA.read_text())
    for p in sorted(MIGRATIONS.glob("*.sql")):
        con.executescript(p.read_text())
    con.commit()
    con.close()


class SkillsFreshnessTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "shell_db.db"
        build_engine_db(self.db)
        self.con = sqlite3.connect(self.db)
        self.con.row_factory = sqlite3.Row
        # A real engine skill name to perturb (first under assets/skills/).
        self.engine_name = seed_skills.engine_skill_specs()[0]["name"]

    def tearDown(self):
        self.con.close()
        for p in sorted(self.tmp.rglob("*"), reverse=True):
            p.unlink() if p.is_file() else p.rmdir()
        self.tmp.rmdir()

    def test_fresh_db_has_no_stale_skills(self):
        self.assertEqual(seed_skills.stale_engine_skills(self.con), [])

    def test_rolled_back_engine_skill_is_flagged(self):
        # Simulate a DB built before a seed-skills regen: the body lags assets.
        self.con.execute(
            "UPDATE skills SET content = content || '\n<stale tail>' WHERE name=?",
            (self.engine_name,),
        )
        self.con.commit()
        self.assertIn(self.engine_name, seed_skills.stale_engine_skills(self.con))

    def test_missing_engine_skill_is_flagged(self):
        self.con.execute("DELETE FROM skills WHERE name=?", (self.engine_name,))
        self.con.commit()
        self.assertIn(self.engine_name, seed_skills.stale_engine_skills(self.con))

    def test_project_local_skill_never_flagged(self):
        # A fork-authored skill: name absent from assets/skills/. It has no
        # upstream to lag, so the guard must ignore it entirely — even though
        # its content matches nothing in assets.
        self.con.execute(
            "INSERT INTO skills (name, description, category, command, common, "
            "content, is_deleted) VALUES "
            "('fork_only_skill', 'local', 'fork', NULL, 0, 'bespoke body', 0)"
        )
        self.con.commit()
        stale = seed_skills.stale_engine_skills(self.con)
        self.assertNotIn("fork_only_skill", stale)
        self.assertEqual(stale, [])  # local skill didn't perturb the verdict

    def test_sync_engine_skills_is_noop_when_fresh(self):
        self.assertEqual(seed_skills.sync_engine_skills(self.con), [])

    def test_sync_engine_skills_heals_stale(self):
        self.con.execute(
            "UPDATE skills SET content = 'WRONG' WHERE name=?", (self.engine_name,)
        )
        self.con.commit()
        healed = seed_skills.sync_engine_skills(self.con)
        self.assertIn(self.engine_name, healed)
        # After healing, the DB matches assets again — nothing left stale.
        self.assertEqual(seed_skills.stale_engine_skills(self.con), [])

    def test_render_heal_fresh_repairs_and_proceeds(self):
        self.con.execute(
            "UPDATE skills SET content = 'WRONG' WHERE name=?", (self.engine_name,)
        )
        self.con.commit()
        render_mod._heal_fresh(self.con)          # heals, does not raise
        self.assertEqual(seed_skills.stale_engine_skills(self.con), [])

    def test_heal_never_touches_project_local_skill(self):
        self.con.execute(
            "INSERT INTO skills (name, description, category, command, common, "
            "content, is_deleted) VALUES "
            "('fork_only_skill', 'local', 'fork', NULL, 0, 'bespoke body', 0)"
        )
        # Force an engine skill stale so the heal actually runs.
        self.con.execute(
            "UPDATE skills SET content = 'WRONG' WHERE name=?", (self.engine_name,)
        )
        self.con.commit()
        seed_skills.sync_engine_skills(self.con)
        body = self.con.execute(
            "SELECT content FROM skills WHERE name='fork_only_skill'"
        ).fetchone()[0]
        self.assertEqual(body, "bespoke body")    # local skill survived untouched

    def test_explicit_seed_skips_nonempty_uninitialized_worktree_db(self):
        uninitialized = self.tmp / "worktree-shell.db"
        con = sqlite3.connect(uninitialized)
        con.execute("CREATE TABLE unrelated(value TEXT)")
        con.commit()
        con.close()
        output = io.StringIO()

        with mock.patch.object(seed_skills, "DB_PATH", uninitialized):
            with redirect_stdout(output):
                seed_skills._upsert_live([seed_skills.engine_skill_specs()[0]])

        self.assertIn("no initialized live DB", output.getvalue())
        con = sqlite3.connect(uninitialized)
        try:
            self.assertEqual(
                con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
                ).fetchall(),
                [("unrelated",)],
            )
        finally:
            con.close()


class SeedMatchesAssetsTest(unittest.TestCase):
    """`./sc update` re-applies 0001 AFTER the migrations (update.sync_skills),
    so the committed seed is the catalogue every fork ends an update on. A body
    edited under assets/skills/ without regenerating 0001 shipped once: the
    trailing reseed migration landed the new text and the sync in the same
    update put the old text back."""

    def test_committed_seed_is_the_rendering_of_assets(self):
        self.assertEqual(
            seed_skills.OUT.read_text(),
            seed_skills.render_seed(seed_skills.engine_skill_specs()),
            "migrations/0001_seed_skills.sql differs from assets/skills/ — "
            "run `./sc seed-skills` in the source repo and commit the result",
        )

    def test_update_sync_after_migrations_leaves_no_stale_engine_skill(self):
        import update  # noqa: PLC0415 - heavy import only for this test

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "shell_db.db"
            build_engine_db(db)
            with mock.patch.object(update, "DB_PATH", db), \
                    mock.patch.object(seed_skills, "apply_retired", return_value=[]), \
                    redirect_stdout(io.StringIO()):
                update.sync_skills()
            con = sqlite3.connect(db)
            try:
                self.assertEqual(seed_skills.stale_engine_skills(con), [])
            finally:
                con.close()


if __name__ == "__main__":
    unittest.main()
