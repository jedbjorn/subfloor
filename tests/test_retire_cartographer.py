#!/usr/bin/env python3
"""The retired Cartographer flavor: fresh parity, upgrade, rebuild, usability.

The engine no longer ships a Cartographer. Fresh installs never create one,
existing ones are soft-deleted (rows and history kept), nothing can create,
select, launch or address one, and the repository map keeps working with no
owning shell.
"""
from __future__ import annotations

import io
import json
import sqlite3
import subprocess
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

import artifact_policy  # noqa: E402
import compose  # noqa: E402
import flavor_retirement  # noqa: E402
import map_db  # noqa: E402
import map_finalize  # noqa: E402
import map_repo  # noqa: E402
import migrate  # noqa: E402
import rebuild  # noqa: E402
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


def pre_retirement_db(path: Path) -> None:
    """An installation one release back: every migration before 0300 stamped,
    a seeded Cartographer with history, and a map-reading Developer."""
    con = sqlite3.connect(path)
    con.executescript(SCHEMA.read_text())
    con.commit()
    for migration in sorted(MIGRATIONS.glob("*.sql")):
        if migration.name >= RETIREMENT:
            break
        migrate.apply(con, migration)
    con.execute("INSERT INTO users (user_id, username, is_active) VALUES (1,'T',1)")
    con.execute(
        "INSERT INTO shells (shell_id, display_name, shortname, flavor, "
        "system_prompt, user_id) VALUES (2,'Cartographer','CART1','cartographer','sp',1)")
    con.execute(
        "INSERT INTO shells (shell_id, display_name, shortname, flavor, "
        "system_prompt, user_id) VALUES (3,'Dev-01','DEV1','dev','sp',1)")
    con.execute(
        "INSERT INTO shell_identity_entries (shell_id, kind, body) "
        "VALUES (2,'lns','Sections curated for src/')")
    con.execute(
        "INSERT INTO shell_messages (from_shell_id, to_shell_id, body) "
        "VALUES (3,2,'shape: API landed — paths: src/; ref: PR #1')")
    con.commit()
    con.close()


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

    def test_fresh_roster_is_nine_shells_without_a_map_owner(self):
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

    def test_a_stale_template_left_on_disk_never_resurfaces_the_flavor(self):
        import seed_skills

        con = full_build()
        self.addCleanup(con.close)
        with tempfile.TemporaryDirectory() as raw:
            templates = Path(raw)
            for name in ("dev.json", "dev.md"):
                (templates / name).write_text(
                    (ENGINE / "templates" / "shells" / name).read_text())
            (templates / "cartographer.json").write_text(json.dumps(
                {"flavor": "cartographer", "abbr": "CART", "role": "r",
                 "mandate": "m", "focus": "f", "skills": ["git"]}))
            with mock.patch.object(shell_factory, "SHELL_TEMPLATES", templates), \
                    mock.patch.object(seed_skills, "SHELL_TEMPLATES", templates):
                self.assertEqual([t["flavor"] for t in shell_factory.flavors()], ["dev"])
                seed_skills.reconcile_standard_flavor_packs(con)
                with self.assertRaisesRegex(ValueError, "retired"):
                    shell_factory.create_shell(con, flavor="cartographer", name="C")
        self.assertEqual(con.execute(
            "SELECT COUNT(*) FROM flavor_skills WHERE flavor='cartographer'"
        ).fetchone()[0], 0)

    def test_retired_flavor_cannot_be_created_or_chosen_as_primary(self):
        con = full_build()
        self.addCleanup(con.close)
        with self.assertRaisesRegex(ValueError, "retired"):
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


class UpgradeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "shell_db.db"
        pre_retirement_db(self.db)

    def connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db)
        con.row_factory = sqlite3.Row
        self.addCleanup(con.close)
        return con

    def test_migration_soft_retires_and_keeps_history(self):
        before = self.connect()
        self.assertIsNotNone(before.execute(
            "SELECT 1 FROM sqlite_master WHERE name='trg_singleton_cartographer'"
        ).fetchone())
        self.assertGreater(before.execute(
            "SELECT COUNT(*) FROM flavor_defaults WHERE flavor='cartographer'"
        ).fetchone()[0], 0)
        before.close()

        with redirect_stdout(io.StringIO()) as out:
            migrate.migrate(str(self.db))
        self.assertIn(f"applied {RETIREMENT}", out.getvalue())

        con = self.connect()
        cart = con.execute("SELECT * FROM shells WHERE shell_id=2").fetchone()
        self.assertEqual((cart["shortname"], cart["flavor"], cart["is_deleted"]),
                         ("CART1", "cartographer", 1))
        self.assertEqual(con.execute(
            "SELECT is_deleted FROM shells WHERE shell_id=3").fetchone()[0], 0)
        self.assertEqual(con.execute(
            "SELECT body FROM shell_identity_entries WHERE shell_id=2").fetchone()[0],
            "Sections curated for src/")
        self.assertEqual(con.execute(
            "SELECT COUNT(*) FROM shell_messages WHERE to_shell_id=2").fetchone()[0], 1)
        self.assertIsNone(con.execute(
            "SELECT 1 FROM sqlite_master WHERE name='trg_singleton_cartographer'"
        ).fetchone())
        for table in ("flavor_defaults", "flavor_skills"):
            self.assertEqual(con.execute(
                f"SELECT COUNT(*) FROM {table} WHERE flavor='cartographer'"
            ).fetchone()[0], 0, table)
        self.assertEqual(con.execute(
            "SELECT COUNT(*) FROM schema_migrations WHERE filename=?", (RETIREMENT,)
        ).fetchone()[0], 1)
        con.close()

        # Re-running is a no-op, and replaying the file body changes nothing.
        with redirect_stdout(io.StringIO()) as again:
            migrate.migrate(str(self.db))
        self.assertIn("nothing pending", again.getvalue())
        con = self.connect()
        snapshot = con.execute("SELECT shell_id, is_deleted FROM shells ORDER BY 1").fetchall()
        con.executescript((MIGRATIONS / RETIREMENT).read_text())
        self.assertEqual(
            con.execute("SELECT shell_id, is_deleted FROM shells ORDER BY 1").fetchall(),
            snapshot)

    def test_retired_shell_is_not_selectable_launchable_or_addressable(self):
        with redirect_stdout(io.StringIO()):
            migrate.migrate(str(self.db))
        con = self.connect()
        launchable = {row["shortname"] for row in run.list_shells(con, 1)}
        self.assertEqual(launchable, {"DEV1"})
        with self.assertRaises(SystemExit):
            run.pick_shell(run.list_shells(con, 1), "CART1", False)
        self.assertNotIn("cartographer", skill_mod.known_flavors(con))
        # A prompt refresh never trips over the history-only row.
        self.assertEqual(shell_factory.refresh_standard_prompts(con, repo="demo"), 1)

    def test_update_reconcile_converges_a_reloaded_row_without_regranting(self):
        import update

        with redirect_stdout(io.StringIO()):
            migrate.migrate(str(self.db))
        con = self.connect()
        # Simulate a stale row reintroduced after the ledger stamp.
        con.execute("UPDATE shells SET is_deleted=0 WHERE shell_id=2")
        con.execute(
            "INSERT INTO flavor_defaults (flavor, harness, model, is_default) "
            "VALUES ('cartographer','claude','m',1)")
        con.commit()
        con.close()
        projections = {"written": [], "skipped": [], "checkouts": [], "complete": True}
        with mock.patch.object(update, "DB_PATH", self.db), \
                mock.patch.object(update, "sync_skills"), \
                mock.patch.object(update, "reconcile_skill_projections",
                                  return_value=projections), \
                redirect_stdout(io.StringIO()) as out:
            update.reconcile_database()
        self.assertIn("retired flavors converged (1 shell(s)", out.getvalue())
        con = self.connect()
        self.assertEqual(con.execute(
            "SELECT is_deleted FROM shells WHERE shell_id=2").fetchone()[0], 1)
        for table in ("flavor_defaults", "flavor_skills"):
            self.assertEqual(con.execute(
                f"SELECT COUNT(*) FROM {table} WHERE flavor='cartographer'"
            ).fetchone()[0], 0, table)
        self.assertEqual(con.execute(
            "SELECT COUNT(*) FROM shell_messages WHERE to_shell_id=2").fetchone()[0], 1)


@mock.patch.dict("os.environ", SC_SANDBOX="")
class RebuildFromOlderSnapshotTest(unittest.TestCase):
    def test_old_snapshot_reloads_history_but_not_an_active_cartographer(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            outgoing = tmp / "shell_db.db"
            snapshot = tmp / "content.sql"
            full_build(outgoing).close()
            snapshot.write_text(
                "BEGIN;\n"
                "INSERT INTO users (user_id, username, is_active) VALUES (1,'T',1);\n"
                "INSERT INTO shells (shell_id, display_name, shortname, flavor, "
                "system_prompt, user_id, is_deleted) VALUES "
                "(1,'Admin','ADM1','admin','sp',1,0),"
                "(2,'Cartographer','CART1','cartographer','sp',1,0);\n"
                "INSERT INTO shell_messages (from_shell_id, to_shell_id, body) "
                "VALUES (1,2,'keep me');\n"
                "INSERT OR REPLACE INTO flavor_defaults (flavor, harness, model, is_default) "
                "VALUES ('cartographer','claude','m',1);\n"
                "INSERT OR IGNORE INTO flavor_skills (flavor, skill_id) "
                "SELECT 'cartographer', skill_id FROM skills WHERE name='git';\n"
                "COMMIT;\n"
            )
            with mock.patch.multiple(
                rebuild,
                ENGINE=tmp / ".super-coder",
                DB_PATH=outgoing,
                REPO_ROOT=tmp,
                SNAPSHOT=snapshot,
                SNAPSHOT_LEGACY=tmp / "missing-content.sql",
            ), mock.patch.object(rebuild.map_repo, "main"), \
                    redirect_stdout(io.StringIO()) as out:
                self.assertEqual(rebuild.main(["--no-backup"]), 0)
            self.assertIn("retired flavors converged", out.getvalue())
            con = sqlite3.connect(outgoing)
            try:
                self.assertEqual(con.execute(
                    "SELECT shortname, is_deleted FROM shells ORDER BY shell_id"
                ).fetchall(), [("ADM1", 0), ("CART1", 1)])
                self.assertEqual(con.execute(
                    "SELECT body FROM shell_messages WHERE to_shell_id=2").fetchone()[0],
                    "keep me")
                for table in ("flavor_defaults", "flavor_skills"):
                    self.assertEqual(con.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE flavor='cartographer'"
                    ).fetchone()[0], 0, table)
            finally:
                con.close()

    def test_retire_flavors_is_idempotent_and_tolerates_an_empty_db(self):
        empty = sqlite3.connect(":memory:")
        self.addCleanup(empty.close)
        self.assertEqual(flavor_retirement.retire_flavors(empty),
                         {"shells": 0, "flavor_defaults": 0, "flavor_skills": 0})
        con = full_build()
        self.addCleanup(con.close)
        self.assertEqual(flavor_retirement.retire_flavors(con),
                         {"shells": 0, "flavor_defaults": 0, "flavor_skills": 0})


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
            with self.subTest(flavor=flavor), \
                    mock.patch.object(compose, "open_map_ro", return_value=None):
                text = compose.compose_boot(con, shell, user, "0001", 1, launch_mode="host")
                self.assertNotIn("artographer", text)
                self.assertNotIn("{{", text)
                self.assertIn("not mapped — `sc map` builds it", text)
                self.assertIn("automated hooks keep the map fresh", text)
        for path in (ENGINE / "templates").rglob("*"):
            if path.is_file() and path.suffix in {".md", ".json", ".py"}:
                with self.subTest(template=str(path.relative_to(ENGINE))):
                    self.assertNotIn("artographer", path.read_text())
        self.assertNotIn("artographer", shell_factory.BESPOKE_TEMPLATE["focus"])


class MapStillUsableTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.live = root / "live"
        (self.live / "src").mkdir(parents=True)
        (self.live / "README.md").write_text("# demo\n")
        (self.live / "src" / "app.py").write_text("print('hi')\n")
        for command in (["git", "init", "-q", "-b", "main"],
                        ["git", "add", "."],
                        ["git", "-c", "user.name=T", "-c", "user.email=t@x.invalid",
                         "commit", "-qm", "init"]):
            subprocess.run(command, cwd=self.live, check=True)
        state = root / "state" / ".sc-state"
        local = state / "local"
        # Every map path points into the temp tree; the legacy engine-DB
        # section import is stubbed so no instance database is even read.
        for patch in (mock.patch.object(map_repo, "MAP_ROOT", self.live),
                      mock.patch.object(artifact_policy, "STATE_DIR", state),
                      mock.patch.object(artifact_policy, "LOCAL_DIR", local),
                      mock.patch.object(map_db, "MAP_DB_PATH", local / "map" / "map.db"),
                      mock.patch.object(map_db, "MAP_CONTENT", local / "map" / "content.sql"),
                      mock.patch.object(map_db, "_legacy_sections", return_value=[])):
            patch.start()
            self.addCleanup(patch.stop)

    def test_map_refresh_keeps_authored_rows_and_finalize_needs_no_owner(self):
        with redirect_stdout(io.StringIO()):
            first = map_repo.refresh()
        self.assertEqual(first.files, 2)
        con = sqlite3.connect(artifact_policy.map_db_path())
        try:
            con.execute("UPDATE dr_filepath SET desc='Prints a greeting' WHERE path='src/app.py'")
            con.execute("UPDATE dr_section SET description='Application source' "
                        "WHERE path_prefix='src/'")
            con.commit()
        finally:
            con.close()
        with redirect_stdout(io.StringIO()):
            second = map_repo.refresh()
        con = sqlite3.connect(artifact_policy.map_db_path())
        try:
            self.assertEqual(con.execute(
                "SELECT desc FROM dr_filepath WHERE path='src/app.py'").fetchone()[0],
                "Prints a greeting")
            self.assertEqual(con.execute(
                "SELECT description FROM dr_section WHERE path_prefix='src/'").fetchone()[0],
                "Application source")
        finally:
            con.close()
        with mock.patch.dict("os.environ", {}, clear=True):
            rows = map_finalize.build_report(second, None)
        payload = json.loads(map_finalize.render_json(rows))
        self.assertEqual(
            [row["key"] for row in payload["rows"]],
            ["live_map", "authored_sections", "extractor_install",
             "extractor_source", "admin_handoff"])
        self.assertNotIn("FAIL", [row["status"] for row in payload["rows"]])


if __name__ == "__main__":
    unittest.main(verbosity=2)
