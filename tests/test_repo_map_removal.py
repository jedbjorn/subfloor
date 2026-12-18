#!/usr/bin/env python3
"""The repository map is gone: nothing maps, nothing schedules a remap, and
boot and skills point at the repository's own docs. Non-map hooks, the update
seam and the dependency list survive."""
from __future__ import annotations

import re
import sqlite3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / ".super-coder"
sys.path.insert(0, str(ENGINE / "scripts"))
sys.path.insert(0, str(ENGINE / "render"))
import artifact_policy  # noqa: E402
import compose  # noqa: E402
import engine_manifest  # noqa: E402
import seed_skills  # noqa: E402

MAP_WORDS = re.compile(r"sc map|map-sql|map-schema|map-setup|map-extractor|dr_[a-z]|map_repo")


class NoAutomatedMappingTest(unittest.TestCase):
    def test_no_git_hook_remaps(self):
        hooks = {path.name: path.read_text() for path in (ENGINE / "hooks").iterdir()}
        self.assertEqual(set(hooks), {"pre-commit", "prepare-commit-msg", "post-commit"})
        for name, text in hooks.items():
            with self.subTest(hook=name):
                self.assertNotIn("sc map", text)
                self.assertNotIn("map_repo", text)

    def test_no_scheduled_remap(self):
        ecosystem = (ENGINE / "ecosystem.config.cjs").read_text()
        self.assertNotIn("sc-map", ecosystem)
        self.assertNotIn("map_repo", ecosystem)
        self.assertNotIn("cron_restart", ecosystem)
        # The old schedule's script is gone, so a pm2 entry left over from an
        # earlier stack has nothing to relaunch.
        self.assertFalse((ENGINE / "scripts" / "map_repo.py").exists())

    def test_no_map_command_or_template_ships(self):
        dispatch = (ENGINE / "scripts" / "dispatch.sh").read_text()
        for verb in ("map", "map-sql", "map-sql-rw", "map-schema", "map-extractor",
                     "map-setup"):
            with self.subTest(verb=verb):
                self.assertIsNone(re.search(rf"(?m)^  {re.escape(verb)}\)", dispatch))
        self.assertIsNone(MAP_WORDS.search(dispatch))
        self.assertFalse((ENGINE / "templates" / "map_extractors").exists())
        self.assertFalse((ROOT / ".sc-state" / "map_extractors").exists())
        self.assertNotIn(".super-coder/map_schema.sql", engine_manifest.ENGINE_PATHS)

    def test_install_update_rebuild_and_snapshot_never_map(self):
        for name in ("install.py", "update.py", "rebuild.py", "snapshot.py",
                     "run.py", "artifact_policy.py", "task_context.py"):
            with self.subTest(script=name):
                text = (ENGINE / "scripts" / name).read_text()
                self.assertNotIn("import map_", text)
                self.assertNotIn("map_repo.", text)
                self.assertNotIn("snapshot_map", text)
        self.assertFalse(hasattr(artifact_policy, "map_db_path"))
        self.assertFalse(hasattr(artifact_policy, "prepare_map_state"))

    def test_api_and_gui_expose_only_the_dependency_list(self):
        server = (ENGINE / "api" / "server.py").read_text()
        self.assertNotIn('"/api/map"', server)
        self.assertNotIn("scripts/map_repo.py", server)
        self.assertIn('"/api/dependencies"', server)
        app = (ENGINE / "ui" / "app.js").read_text()
        index = (ENGINE / "ui" / "index.html").read_text()
        self.assertNotIn("renderMap", app)
        self.assertNotIn("/api/scripts/map", app)
        self.assertNotIn("re-map", app)
        self.assertNotIn('data-tab="map"', index)
        self.assertIn('<button data-tab="dependencies">Dependencies</button>', index)
        self.assertIn('dependencies: ["#view-dependencies", renderDependencies]', app)

    def test_fresh_engine_db_has_no_catalogue_tables(self):
        con = sqlite3.connect(":memory:")
        con.executescript((ENGINE / "schema.sql").read_text())
        for migration in sorted((ENGINE / "migrations").glob("*.sql")):
            con.executescript(migration.read_text())
        tables = {row[0] for row in con.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'dr\\_%' ESCAPE '\\'")}
        con.close()
        self.assertEqual(tables, set())

    def test_existing_engine_db_loses_its_catalogue_tables_on_migrate(self):
        con = sqlite3.connect(":memory:")
        con.executescript((ENGINE / "schema.sql").read_text())
        con.execute("INSERT INTO dr_section (name, path_prefix) VALUES ('src', 'src/')")
        con.executescript((ENGINE / "migrations" / "0301_remove_repo_map.sql").read_text())
        con.executescript((ENGINE / "migrations" / "0301_remove_repo_map.sql").read_text())
        left = con.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'dr\\_%' ESCAPE '\\' "
            "OR name LIKE 'idx\\_dr\\_%' ESCAPE '\\'").fetchall()
        con.close()
        self.assertEqual(left, [])


class SurvivingHooksAndUpdateTest(unittest.TestCase):
    def test_install_and_update_still_wire_the_remaining_hooks(self):
        install = (ENGINE / "scripts" / "install.py").read_text()
        update = (ENGINE / "scripts" / "update.py").read_text()
        self.assertIn('[PY, str(ENGINE / "scripts/map_setup.py")]', install)
        self.assertIn('run_script("map_setup.py", update_target_ref=target_sha)', update)
        for hook in ("pre-commit", "prepare-commit-msg", "post-commit"):
            with self.subTest(hook=hook):
                self.assertTrue((ENGINE / "hooks" / hook).is_file())

    def test_leftover_map_files_stay_ignored_on_existing_installs(self):
        import install

        ignores = install._required_ignores()
        root_ignores = (ROOT / ".gitignore").read_text().splitlines()
        for pattern in ("/.sc-state/map.db", "/.sc-state/map.db-wal",
                        "/.sc-state/map.db-shm", "/.sc-state/map_content.sql",
                        "/.sc-state/map.config.json", "/.sc-state/local/"):
            with self.subTest(pattern=pattern):
                self.assertIn(pattern, ignores)
                self.assertIn(pattern, root_ignores)


class BootAndSkillsTest(unittest.TestCase):
    def test_boot_template_and_render_carry_no_map(self):
        boot = (ENGINE / "templates" / "boot.md").read_text()
        self.assertIsNone(MAP_WORDS.search(boot))
        self.assertNotIn("CONNECTIONS", boot)
        self.assertIn("start from its README and docs", boot)
        for flavor in ("admin", "planner", "dev", "reviewer", "devops"):
            for source_mode in (False, True):
                with self.subTest(flavor=flavor, source_mode=source_mode):
                    block = compose.render_data_boundaries(flavor, source_mode, "host")
                    self.assertIsNone(MAP_WORDS.search(block))
        self.assertIsNone(MAP_WORDS.search(compose.PROJECT_VS_ENGINE_SOURCE))

    def test_rendered_boot_has_no_map_section_or_status(self):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.executescript((ENGINE / "schema.sql").read_text())
        for migration in sorted((ENGINE / "migrations").glob("*.sql")):
            con.executescript(migration.read_text())
        con.execute("INSERT INTO users (user_id, username, is_active) VALUES (1,'T',1)")
        shell_id = con.execute(
            "INSERT INTO shells (display_name, shortname, flavor, mandate, system_prompt, "
            "user_id, bootstrapped) VALUES ('Dev','DEV1','dev','m','sp',1,0)").lastrowid
        shell = con.execute("SELECT * FROM shells WHERE shell_id=?", (shell_id,)).fetchone()
        user = con.execute("SELECT * FROM users WHERE user_id=1").fetchone()
        text = compose.compose_boot(con, shell, user, "0001", 1, launch_mode="host")
        con.close()
        self.assertNotIn("## CONNECTIONS", text)
        self.assertNotIn("Repo map", text)
        self.assertIsNone(MAP_WORDS.search(text))
        self.assertIn("- **Docs:** 0 ingested", text)
        self.assertIn("its README and docs", text)

    def test_skills_use_direct_docs_discovery(self):
        for name in ("onboard", "spec_authoring"):
            with self.subTest(skill=name):
                body = (ENGINE / "assets" / "skills" / name / "SKILL.md").read_text()
                self.assertIn("git ls-files -- '*.md'", body)
        for path in (ENGINE / "assets" / "skills").glob("*/SKILL.md"):
            with self.subTest(skill=path.parent.name):
                self.assertIsNone(MAP_WORDS.search(path.read_text()))
        for path in (ENGINE / "templates" / "shells").iterdir():
            with self.subTest(template=path.name):
                self.assertIsNone(MAP_WORDS.search(path.read_text()))

    def test_rebuilt_catalogue_ends_on_the_new_skill_text(self):
        con = sqlite3.connect(":memory:")
        con.executescript((ENGINE / "schema.sql").read_text())
        for migration in sorted((ENGINE / "migrations").glob("*.sql")):
            con.executescript(migration.read_text())
        for spec in seed_skills.engine_skill_specs():
            if spec["name"] not in {"onboard", "spec_authoring", "engine_database",
                                    "fork_skill_design", "self_update", "web_search"}:
                continue
            with self.subTest(skill=spec["name"]):
                content = con.execute(
                    "SELECT content FROM skills WHERE name=?", (spec["name"],)).fetchone()[0]
                self.assertEqual(content, spec["content"])
                self.assertIsNone(MAP_WORDS.search(content))
        con.close()


if __name__ == "__main__":
    unittest.main()
