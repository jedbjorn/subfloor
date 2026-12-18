#!/usr/bin/env python3
"""The Cartographer flavor is gone.

Fresh installs never create one, migration 0300 deletes existing ones and
strips their flavor, and nothing can create, select or grant to the flavor.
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

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / ".super-coder"
SCHEMA = ENGINE / "schema.sql"
MIGRATIONS = ENGINE / "migrations"
RETIREMENT = "0300_retire_cartographer.sql"
for sub in ("scripts", "render"):
    sys.path.insert(0, str(ENGINE / sub))

import compose  # noqa: E402
import run  # noqa: E402
import shell_factory  # noqa: E402
import skill as skill_mod  # noqa: E402


def full_build(path: Path | str = ":memory:") -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA.read_text())
    for migration in sorted(MIGRATIONS.glob("*.sql")):
        con.executescript(migration.read_text())
    con.commit()
    return con


def install_with_cartographer() -> sqlite3.Connection:
    """A current install one release back: every migration before 0300 and a
    seeded Cartographer that other shells have messaged."""
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA.read_text())
    for migration in sorted(MIGRATIONS.glob("*.sql")):
        if migration.name >= RETIREMENT:
            break
        con.executescript(migration.read_text())
    con.execute("INSERT INTO users (user_id, username, is_active) VALUES (1,'T',1)")
    con.execute(
        "INSERT INTO shells (shell_id, display_name, shortname, flavor, "
        "system_prompt, user_id) VALUES (2,'Cartographer','CART1','cartographer','sp',1)")
    con.execute(
        "INSERT INTO shells (shell_id, display_name, shortname, flavor, "
        "system_prompt, user_id) VALUES (3,'Dev-01','DEV1','dev','sp',1)")
    con.execute(
        "INSERT INTO shell_messages (from_shell_id, to_shell_id, body) "
        "VALUES (3,2,'map gap')")
    con.commit()
    return con


class FreshParityTest(unittest.TestCase):
    def test_fresh_build_carries_no_cartographer_state(self):
        con = full_build()
        self.addCleanup(con.close)
        self.assertIsNone(con.execute(
            "SELECT 1 FROM sqlite_master WHERE name='trg_singleton_cartographer'"
        ).fetchone())
        for table in ("flavor_defaults", "flavor_skills"):
            with self.subTest(table=table):
                self.assertEqual(con.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE flavor='cartographer'"
                ).fetchone()[0], 0)
        self.assertNotIn("cartographer", {t["flavor"] for t in shell_factory.flavors()})
        self.assertFalse((ENGINE / "templates/shells/cartographer.json").exists())
        self.assertFalse((ENGINE / "templates/shells/cartographer.md").exists())

    def test_fresh_roster_is_nine_shells(self):
        import init_fork
        import install

        with tempfile.TemporaryDirectory() as raw:
            db = Path(raw) / "shell_db.db"
            full_build(db).close()
            with mock.patch.object(init_fork, "DB_PATH", db), \
                    mock.patch("sys.stdin", io.StringIO("")), \
                    redirect_stdout(io.StringIO()) as out:
                self.assertEqual(init_fork.main(["--username", "T"]), 0)
            con = sqlite3.connect(db)
            try:
                rows = con.execute(
                    "SELECT flavor, COUNT(*) FROM shells "
                    "WHERE COALESCE(is_deleted,0)=0 GROUP BY flavor ORDER BY flavor"
                ).fetchall()
                total = con.execute("SELECT COUNT(*) FROM shells").fetchone()[0]
            finally:
                con.close()
        self.assertEqual(rows, [("admin", 1), ("dev", 4), ("planner", 2), ("reviewer", 2)])
        self.assertEqual(total, 9)
        self.assertEqual(install.STARTING_TEAM_SIZE, len(init_fork.TEAM_ROSTER))
        self.assertIn("seeded a 9-shell team", out.getvalue())
        self.assertNotIn("artographer", out.getvalue())

    def test_flavor_cannot_be_created_or_chosen_as_primary(self):
        con = full_build()
        self.addCleanup(con.close)
        with self.assertRaisesRegex(ValueError, "unknown flavor 'cartographer'"):
            shell_factory.create_shell(con, flavor="cartographer", name="Cart")
        self.assertEqual(con.execute(
            "SELECT COUNT(*) FROM shells WHERE flavor='cartographer'").fetchone()[0], 0)
        import init_fork

        with tempfile.TemporaryDirectory() as raw:
            db = Path(raw) / "shell_db.db"
            full_build(db).close()
            with mock.patch.object(init_fork, "DB_PATH", db), \
                    mock.patch("sys.stdin", io.StringIO("")), \
                    self.assertRaisesRegex(SystemExit, "unknown flavor 'cartographer'"):
                init_fork.main(["--username", "T", "--flavor", "cartographer"])


class RemovalMigrationTest(unittest.TestCase):
    def setUp(self):
        self.con = install_with_cartographer()
        self.addCleanup(self.con.close)
        self.con.executescript((MIGRATIONS / RETIREMENT).read_text())

    def test_cartographer_shell_is_deleted_and_its_flavor_is_gone(self):
        con = self.con
        self.assertEqual(
            tuple(con.execute(
                "SELECT is_deleted, flavor FROM shells WHERE shell_id=2").fetchone()),
            (1, None))
        self.assertEqual(
            tuple(con.execute(
                "SELECT is_deleted, flavor FROM shells WHERE shell_id=3").fetchone()),
            (0, "dev"))
        self.assertEqual(con.execute(
            "SELECT COUNT(*) FROM shells WHERE flavor='cartographer'").fetchone()[0], 0)
        for table in ("flavor_defaults", "flavor_skills"):
            self.assertEqual(con.execute(
                f"SELECT COUNT(*) FROM {table} WHERE flavor='cartographer'"
            ).fetchone()[0], 0, table)
        self.assertIsNone(con.execute(
            "SELECT 1 FROM sqlite_master WHERE name='trg_singleton_cartographer'"
        ).fetchone())
        self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_no_eligible_shell_or_flavor_remains(self):
        con = self.con
        self.assertEqual({r["shortname"] for r in run.list_shells(con, 1)}, {"DEV1"})
        with self.assertRaises(SystemExit):
            run.pick_shell(run.list_shells(con, 1), "CART1", False)
        self.assertNotIn("cartographer", skill_mod.known_flavors(con))
        # The update's prompt refresh no longer meets a templateless flavor.
        self.assertEqual(shell_factory.refresh_standard_prompts(con, repo="demo"), 1)

    def test_update_regrant_does_not_recreate_the_pack(self):
        import update

        with tempfile.TemporaryDirectory() as raw:
            db = Path(raw) / "shell_db.db"
            disk = sqlite3.connect(db)
            self.con.backup(disk)
            disk.close()
            with mock.patch.object(update, "DB_PATH", db):
                update.regrant()
            disk = sqlite3.connect(db)
            try:
                self.assertEqual(disk.execute(
                    "SELECT COUNT(*) FROM flavor_skills WHERE flavor='cartographer'"
                ).fetchone()[0], 0)
            finally:
                disk.close()


class RenderedGuidanceTest(unittest.TestCase):
    def test_boot_names_no_cartographer_for_any_shipped_flavor(self):
        con = full_build()
        self.addCleanup(con.close)
        con.execute("INSERT INTO users (user_id, username, is_active) VALUES (1,'T',1)")
        user = con.execute("SELECT * FROM users WHERE user_id=1").fetchone()
        for flavor in ("admin", "planner", "dev", "reviewer", "devops", None):
            shell_id = con.execute(
                "INSERT INTO shells (display_name, shortname, flavor, mandate, "
                "system_prompt, user_id, bootstrapped) VALUES (?,?,?,'m','sp',1,0)",
                (f"S-{flavor}", f"S{flavor}", flavor)).lastrowid
            shell = con.execute("SELECT * FROM shells WHERE shell_id=?", (shell_id,)).fetchone()
            with self.subTest(flavor=flavor):
                text = compose.compose_boot(con, shell, user, "0001", 1, launch_mode="host")
                self.assertNotIn("artographer", text)
                self.assertNotIn("{{", text)
        for path in (ENGINE / "templates").rglob("*"):
            if path.is_file() and path.suffix in {".md", ".json", ".py"}:
                with self.subTest(template=str(path.relative_to(ENGINE))):
                    self.assertNotIn("artographer", path.read_text())
        self.assertNotIn("artographer", shell_factory.BESPOKE_TEMPLATE["focus"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
