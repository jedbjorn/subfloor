"""Flavor-owned skill packs and Bespoke shell regression coverage."""

from __future__ import annotations

import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / ".super-coder"
SCHEMA = ENGINE / "schema.sql"
MIGRATIONS = ENGINE / "migrations"
ROOT_ONLY_MARKER = "<!-- sc-root-only:"
RATIFIED_OPT_INS = {
    "admin": {
        "engine_database",
        "engine_migrations",
        "git_cleanup",
        "self_update",
        "snapshot",
        "wake",
    },
    "planner": {
        "cli_orchestration",
        "delegation",
        "dev_kit",
        "flag_sweep",
        "fork_skill_design",
        "git",
        "onboard",
        "spec_authoring",
        "sprint_pln",
        "sprint_prep",
        "sprint_protocol",
        "themed_markdown",
        "wake",
    },
    "dev": {
        "delegation",
        "git",
        "harness_readiness",
        "redline_review",
        "spec_execution",
        "sprint_dev",
        "sprint_protocol",
        "wake",
    },
    "reviewer": {
        "delegation", "git", "redline_review", "sprint_protocol", "sprint_rev", "wake",
    },
    "devops": {"delegation", "git", "themed_markdown", "wake"},
    "cartographer": {"delegation", "git", "wake"},
}
# The pack matrix 0241 established, proven in isolation by the 0241 fixture
# below; F72 (0257) retired twelve of these names and added two.
RATIFIED_OPT_INS_AT_0241 = {
    "admin": {
        "admin_git",
        "engine_database",
        "engine_migrations",
        "flags",
        "git_cleanup",
        "self_update",
        "snapshot",
    },
    "planner": {
        "dev_kit",
        "docs",
        "flag_sweep",
        "flags",
        "fork_skill_design",
        "git",
        "onboard",
        "sprint_close",
        "sprint_pln",
        "sprint_prep",
    },
    "dev": {
        "docs",
        "flags",
        "git",
        "harness_readiness",
        "redline_review",
        "spec",
        "sprint_dev",
    },
    "reviewer": {"flags", "git", "redline_review", "review", "sprint_rev"},
    "devops": {"docs", "flags", "git"},
    "cartographer": {"cartographer", "git"},
}

sys.path.insert(0, str(ENGINE / "scripts"))
import engine_paths  # noqa: E402
import run  # noqa: E402
import seed_skills  # noqa: E402
import shell_factory  # noqa: E402
import snapshot  # noqa: E402

sys.path.insert(0, str(ENGINE / "api"))
import review_routes  # noqa: E402
import server  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from signin_fixture import sign_in  # noqa: E402

sys.path.insert(0, str(ENGINE / "render"))
import compose  # noqa: E402
import flat  # noqa: E402


def build_db(
    *, through_0105: bool = True, before: str | None = None
) -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA.read_text())
    for path in sorted(MIGRATIONS.glob("*.sql")):
        if before is not None and path.name >= before:
            break
        if not through_0105 and path.name >= "0105_":
            break
        con.executescript(path.read_text())
    con.execute("PRAGMA foreign_keys=ON")
    return con


def add_shell(con: sqlite3.Connection, name: str, flavor: str | None) -> int:
    return con.execute(
        "INSERT INTO shells (display_name, shortname, system_prompt, flavor) "
        "VALUES (?, ?, 'prompt', ?)",
        (name, name.upper(), flavor),
    ).lastrowid


def skill_id(con: sqlite3.Connection, name: str) -> int:
    return con.execute(
        "SELECT skill_id FROM skills WHERE name=?", (name,)
    ).fetchone()[0]


def resolved_names(con: sqlite3.Connection, shell_id: int) -> set[str]:
    return {
        r[0]
        for r in con.execute(
            "SELECT s.name FROM resolved_shell_skills rs "
            "JOIN skills s ON s.skill_id=rs.skill_id "
            "WHERE rs.shell_id=? AND s.is_deleted=0",
            (shell_id,),
        )
    }


def unexplained_relative_sc(body: str) -> list[tuple[int, str]]:
    """Return worktree-relative launcher references without a root-only note."""
    findings = []
    lines = body.splitlines()
    for index, line in enumerate(lines):
        if "./sc" not in line:
            continue
        previous = lines[index - 1] if index else ""
        if ROOT_ONLY_MARKER in line or ROOT_ONLY_MARKER in previous:
            continue
        findings.append((index + 1, line.strip()))
    return findings


class HardCutoverMigrationTest(unittest.TestCase):
    def test_seeded_packs_match_common_plus_shipped_template_opt_ins(self) -> None:
        con = build_db()
        common = {
            r[0]
            for r in con.execute(
                "SELECT name FROM skills WHERE common=1 AND is_deleted=0"
            )
        }
        for path in sorted((ENGINE / "templates" / "shells").glob("*.json")):
            template = json.loads(path.read_text())
            actual = {
                r[0]
                for r in con.execute(
                    "SELECT s.name FROM flavor_skills fs "
                    "JOIN skills s ON s.skill_id=fs.skill_id "
                    "WHERE fs.flavor=? AND s.is_deleted=0",
                    (template["flavor"],),
                )
            }
            inherited = (
                common if template.get("inherit_common_skills", True) else set()
            )
            self.assertEqual(
                actual,
                inherited | set(template.get("skills", [])),
                template["flavor"],
            )

    def test_standard_opt_ins_match_ratified_packs(self) -> None:
        con = build_db()
        common = {
            row[0]
            for row in con.execute(
                "SELECT name FROM skills WHERE common=1 AND is_deleted=0"
            )
        }
        for flavor, expected in RATIFIED_OPT_INS.items():
            actual = {
                row[0]
                for row in con.execute(
                    "SELECT s.name FROM flavor_skills fs "
                    "JOIN skills s ON s.skill_id=fs.skill_id "
                    "WHERE fs.flavor=? AND s.is_deleted=0",
                    (flavor,),
                )
            }
            self.assertEqual(actual - common, expected, flavor)

    def test_admin_body_is_root_focused_not_working_shell_guidance(self) -> None:
        # F72: the admin_git skill folded into the admin flavor's procedure body.
        body = (ENGINE / "templates" / "shells" / "admin.md").read_text()
        for text in (
            "## THE ROOT CHECKOUT",
            "**Fast-forward main:**",
            "**Commit the engine pin**",
            "**Merge an approved PR**",
            "**Source repository**",
            "**Stop:**",
        ):
            self.assertIn(text, body)
        self.assertIn("git pull --ff-only origin main", body)
        self.assertIn("SC_SHELL_FLAVOR=admin git commit", body)
        self.assertIn("Never switch its branch, stash,", body)
        self.assertNotIn("git checkout -b", body)
        self.assertFalse((ENGINE / "assets" / "skills" / "admin_git").exists())

    def test_flag_sweep_is_planner_owned_and_not_a_boot_relay(self) -> None:
        body = (
            ENGINE / "assets" / "skills" / "flag_sweep" / "SKILL.md"
        ).read_text()
        self.assertIn("Planner-owned. Run periodically", body)
        self.assertIn("Do not message yourself", body)
        self.assertNotIn("Admin-only", body)
        self.assertNotIn("every-session", body)
        self.assertNotIn("sc mem message send", body)

    def test_0241_converges_packs_without_rewriting_fork_dev_kit(self) -> None:
        migration = "0241_global_skill_simplification.sql"
        con = build_db(before=migration)
        bespoke = add_shell(con, "custom", None)
        con.execute(
            "INSERT INTO skills(name,description,category,content,common) "
            "VALUES ('fork_testing_seat','local','fork','local bytes',0)"
        )
        local_id = con.execute(
            "SELECT skill_id FROM skills WHERE name='fork_testing_seat'"
        ).fetchone()[0]
        con.execute(
            "INSERT INTO shell_skills(shell_id,skill_id) VALUES (?,?)",
            (bespoke, local_id),
        )
        con.execute(
            "INSERT INTO flavor_skills(flavor,skill_id) VALUES ('dev',?)",
            (local_id,),
        )
        con.execute(
            "INSERT OR IGNORE INTO flavor_skills(flavor,skill_id) "
            "SELECT 'dev',skill_id FROM skills WHERE name='snapshot'"
        )
        custom_dev_kit = (
            "fork description",
            "fork category",
            "fork-command",
            0,
            "fork-owned dev_kit bytes",
            0,
        )
        con.execute(
            "UPDATE skills SET description=?,category=?,command=?,common=?,"
            "content=?,is_deleted=? WHERE name='dev_kit'",
            custom_dev_kit,
        )

        sql = (MIGRATIONS / migration).read_text()
        con.executescript(sql)
        con.executescript(sql)

        actual_dev_kit = con.execute(
            "SELECT description,category,command,common,content,is_deleted "
            "FROM skills WHERE name='dev_kit'"
        ).fetchone()
        self.assertEqual(tuple(actual_dev_kit), custom_dev_kit)

        common = {
            row[0]
            for row in con.execute(
                "SELECT name FROM skills WHERE common=1 AND is_deleted=0"
            )
        }
        for flavor, expected in RATIFIED_OPT_INS_AT_0241.items():
            actual = {
                row[0]
                for row in con.execute(
                    "SELECT s.name FROM flavor_skills fs "
                    "JOIN skills s ON s.skill_id=fs.skill_id "
                    "WHERE fs.flavor=? AND s.is_deleted=0",
                    (flavor,),
                )
            }
            # 0241 predates the Admin-only engine_database skill introduced by
            # 0243; this fixture proves the historical migration in isolation.
            expected_at_0241 = expected - {"engine_database"}
            if flavor == "admin":
                expected_at_0241 -= {"flags"}
            expected_with_local = expected_at_0241 | (
                {"fork_testing_seat"} if flavor == "dev" else set()
            )
            self.assertEqual(actual - common, expected_with_local, flavor)
        self.assertEqual(resolved_names(con, bespoke), {"fork_testing_seat"})
        self.assertEqual(
            tuple(con.execute(
                "SELECT description,category,content FROM skills "
                "WHERE name='fork_testing_seat'"
            ).fetchone()),
            ("local", "fork", "local bytes"),
        )

        # Historical migrations are immutable: the current harness_readiness
        # body arrives through the trailing 0282 reseed, which must also leave
        # a fork-customized dev_kit untouched.
        reseed = (MIGRATIONS / "0282_skills_dedupe_posture.sql").read_text()
        con.executescript(reseed)
        con.executescript(reseed)
        for name in ("harness_readiness",):
            expected = seed_skills.parse_skill(
                ENGINE / "assets" / "skills" / name / "SKILL.md"
            )
            actual = con.execute(
                "SELECT description,category,command,common,content,is_deleted "
                "FROM skills WHERE name=?",
                (name,),
            ).fetchone()
            self.assertEqual(
                tuple(actual),
                (
                    expected["description"],
                    expected["category"],
                    expected["command"],
                    expected["common"],
                    expected["content"],
                    0,
                ),
                name,
            )

        self.assertEqual(
            tuple(con.execute(
                "SELECT description,category,command,common,content,is_deleted "
                "FROM skills WHERE name='dev_kit'"
            ).fetchone()),
            custom_dev_kit,
        )

    def test_legacy_dev_kit_starter_replays_and_upgrades_through_later_reseeds(self) -> None:
        migration = "0241_global_skill_simplification.sql"
        con = build_db(before=migration)
        sql = (MIGRATIONS / migration).read_text()

        con.executescript(sql)
        first = tuple(con.execute(
            "SELECT description,category,command,common,content,is_deleted "
            "FROM skills WHERE name='dev_kit'"
        ).fetchone())
        con.executescript(sql)
        self.assertEqual(first, tuple(con.execute(
            "SELECT description,category,command,common,content,is_deleted "
            "FROM skills WHERE name='dev_kit'"
        ).fetchone()))

        # Historical migrations are immutable. The current starter asset may
        # advance through later reseeds (0276 adds the Runs receipt contract).
        for later in sorted(MIGRATIONS.glob("*.sql")):
            if later.name > migration:
                con.executescript(later.read_text())

        expected = seed_skills.parse_skill(
            ENGINE / "assets" / "seed" / "skills" / "dev_kit" / "SKILL.md"
        )
        actual = con.execute(
            "SELECT description,category,command,common,content,is_deleted "
            "FROM skills WHERE name='dev_kit'"
        ).fetchone()
        self.assertEqual(
            tuple(actual),
            tuple(expected[key] for key in (
                "description", "category", "command", "common", "content"
            )) + (0,),
        )

    def test_non_admin_skill_packs_use_the_canonical_sc_command(self) -> None:
        con = build_db()
        skills = {
            row[0]: row[1]
            for row in con.execute(
                "SELECT DISTINCT s.name,s.content FROM flavor_skills fs "
                "JOIN skills s ON s.skill_id=fs.skill_id "
                "WHERE fs.flavor <> 'admin' AND s.is_deleted=0"
            )
        }
        findings = {}
        for name, body in sorted(skills.items()):
            found = unexplained_relative_sc(body)
            if found:
                findings[name] = found
        self.assertEqual(
            findings,
            {},
            "non-admin shells boot in worktrees where ./sc may be absent; "
            "use bare sc, or explain an intentional root-only instruction on "
            "the preceding line with '<!-- sc-root-only: reason -->'",
        )

    def test_root_only_marker_applies_to_the_adjacent_instruction_only(self) -> None:
        body = (
            "<!-- sc-root-only: operator runs this from the main checkout -->\n"
            "./sc update\n"
            "./sc mem get roadmap\n"
        )
        self.assertEqual(
            unexplained_relative_sc(body),
            [(3, "./sc mem get roadmap")],
        )

    def test_flavored_rows_are_discarded_bespoke_rows_survive(self) -> None:
        con = build_db(through_0105=False)
        dev1 = add_shell(con, "dev1", "dev")
        dev2 = add_shell(con, "dev2", "dev")
        bespoke = add_shell(con, "custom", None)
        kid = skill_id(con, "snapshot")
        con.executemany(
            "INSERT INTO shell_skills (shell_id, skill_id) VALUES (?, ?)",
            [(dev1, kid), (bespoke, kid)],
        )

        con.executescript(
            (MIGRATIONS / "0105_flavor_skill_packs.sql").read_text()
        )

        self.assertEqual(
            con.execute(
                "SELECT COUNT(*) FROM shell_skills WHERE shell_id IN (?, ?)",
                (dev1, dev2),
            ).fetchone()[0],
            0,
        )
        self.assertNotIn("snapshot", resolved_names(con, dev1))
        self.assertEqual(resolved_names(con, dev1), resolved_names(con, dev2))
        self.assertIn("snapshot", resolved_names(con, bespoke))

    def test_stale_flavored_shell_row_is_never_effective(self) -> None:
        con = build_db()
        dev = add_shell(con, "dev", "dev")
        kid = skill_id(con, "snapshot")
        con.execute(
            "INSERT INTO shell_skills (shell_id, skill_id) VALUES (?, ?)",
            (dev, kid),
        )
        self.assertNotIn("snapshot", resolved_names(con, dev))


class GrantApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.con = build_db()
        self.dev1 = add_shell(self.con, "dev1", "dev")
        self.dev2 = add_shell(self.con, "dev2", "dev")
        self.custom1 = add_shell(self.con, "custom1", None)
        self.custom2 = add_shell(self.con, "custom2", None)
        self.kid = skill_id(self.con, "snapshot")

    def tearDown(self) -> None:
        self.con.close()

    def test_flavor_write_changes_every_sibling(self) -> None:
        ok, err = server.set_flavor_grant(
            self.con, "dev", self.kid, True
        )
        self.assertTrue(ok, err)
        self.assertIn("snapshot", resolved_names(self.con, self.dev1))
        self.assertIn("snapshot", resolved_names(self.con, self.dev2))

        ok, err = server.set_grant(self.con, self.dev1, self.kid, False)
        self.assertFalse(ok)
        self.assertIn("edit the flavor pack", err)
        self.assertIn("snapshot", resolved_names(self.con, self.dev2))

    def test_bespoke_writes_can_diverge(self) -> None:
        ok, err = server.set_grant(self.con, self.custom1, self.kid, True)
        self.assertTrue(ok, err)
        self.assertIn("snapshot", resolved_names(self.con, self.custom1))
        self.assertNotIn("snapshot", resolved_names(self.con, self.custom2))

    def test_unknown_targets_do_not_write(self) -> None:
        self.assertFalse(
            server.set_flavor_grant(
                self.con, "invented", self.kid, True
            )[0]
        )
        self.assertFalse(server.set_grant(self.con, 999999, self.kid, True)[0])
        self.assertFalse(
            server.set_flavor_grant(self.con, "dev", 999999, True)[0]
        )

    def test_catalogue_reports_flavors_and_bespoke_shells_separately(self) -> None:
        server.set_flavor_grant(self.con, "dev", self.kid, True)
        server.set_grant(self.con, self.custom1, self.kid, True)
        row = next(
            s
            for s in server.get_skills(self.con)["skills"]
            if s["skill_id"] == self.kid
        )
        self.assertIn("dev", row["granted_flavors"])
        self.assertEqual(row["granted_shells"], [self.custom1])

    def test_flavor_toggle_reconciles_the_flavor(self) -> None:
        con = mock.Mock()
        with (
            mock.patch.object(server, "db", return_value=con),
            mock.patch.object(
                server, "set_flavor_grant", return_value=(True, None)
            ) as mutate,
            mock.patch.object(
                server.skill_projection, "reconcile_flavors"
            ) as reconcile,
        ):
            status, _headers, body = server.dispatch_http(
                "PUT",
                f"/api/flavors/dev/skills/{self.kid}",
                sign_in(self, host="127.0.0.1").add_to(
                    "Host: 127.0.0.1\r\nContent-Type: application/json\r\n"
                    "Content-Length: 17\r\n"),
                b'{"granted": true}',
            )
        self.assertEqual(status, 200, body)
        mutate.assert_called_once_with(con, "dev", self.kid, True)
        reconcile.assert_called_once_with(con, ["dev"])

    def test_bespoke_toggle_reconciles_only_the_shell(self) -> None:
        con = mock.Mock()
        with (
            mock.patch.object(server, "db", return_value=con),
            mock.patch.object(server, "set_grant", return_value=(True, None)) as mutate,
            mock.patch.object(
                server.skill_projection, "reconcile_assignment_targets"
            ) as reconcile,
        ):
            status, _headers, body = server.dispatch_http(
                "PUT",
                f"/api/shells/{self.custom1}/skills/{self.kid}",
                sign_in(self, host="127.0.0.1").add_to(
                    "Host: 127.0.0.1\r\nContent-Type: application/json\r\n"
                    "Content-Length: 18\r\n"),
                b'{"granted": false}',
            )
        self.assertEqual(status, 200, body)
        mutate.assert_called_once_with(con, self.custom1, self.kid, False)
        reconcile.assert_called_once_with(con, [self.custom1])


class ShellFactoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.con = build_db()
        self.con.execute(
            "INSERT INTO users (user_id, username) VALUES (1, 'operator')"
        )

    def tearDown(self) -> None:
        self.con.close()

    def test_bespoke_shell_is_untemplated_with_its_own_common_baseline(self) -> None:
        sid = shell_factory.create_shell(
            self.con, flavor=None, name="One Off"
        )
        row = self.con.execute(
            "SELECT flavor, role, shortname FROM shells WHERE shell_id=?", (sid,)
        ).fetchone()
        self.assertIsNone(row["flavor"])
        self.assertEqual(row["role"], "Bespoke shell")
        self.assertTrue(row["shortname"].startswith("BSP"))
        self.assertEqual(
            self.con.execute(
                "SELECT COUNT(*) FROM shell_skills WHERE shell_id=?", (sid,)
            ).fetchone()[0],
            self.con.execute(
                "SELECT COUNT(*) FROM skills "
                "WHERE common=1 AND is_deleted=0"
            ).fetchone()[0],
        )

    def test_flavor_prefix_is_reserved_for_pack_references(self) -> None:
        for shortname in ("flavor:devops", " Flavor:dev "):
            with self.subTest(shortname=shortname):
                with self.assertRaisesRegex(ValueError, "flavor:"):
                    shell_factory.create_shell(
                        self.con, flavor=None, name="Odd", shortname=shortname
                    )
        self.assertEqual(
            self.con.execute(
                "SELECT COUNT(*) FROM shells WHERE shortname LIKE 'flavor:%'"
            ).fetchone()[0],
            0,
        )

    def test_standard_shell_stores_no_per_shell_grants(self) -> None:
        sid = shell_factory.create_shell(
            self.con, flavor="dev", name="Builder"
        )
        self.assertEqual(
            self.con.execute(
                "SELECT COUNT(*) FROM shell_skills WHERE shell_id=?", (sid,)
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            self.con.execute(
                "SELECT COUNT(*) FROM resolved_shell_skills WHERE shell_id=?",
                (sid,),
            ).fetchone()[0],
            self.con.execute(
                "SELECT COUNT(*) FROM flavor_skills WHERE flavor='dev'"
            ).fetchone()[0],
        )

    def test_operational_shell_has_no_personal_identity_by_default(self) -> None:
        sid = shell_factory.create_shell(
            self.con, flavor="dev", name="Developer"
        )
        row = self.con.execute(
            "SELECT lineage_seed, has_identity FROM shells WHERE shell_id=?",
            (sid,),
        ).fetchone()
        self.assertIsNone(row["lineage_seed"])
        self.assertEqual(row["has_identity"], 0)
        self.assertEqual(
            self.con.execute(
                "SELECT COUNT(*) FROM shell_identity_entries WHERE shell_id=?",
                (sid,),
            ).fetchone()[0],
            0,
        )

    def test_designated_primary_gets_lineage_and_one_genesis_seed(self) -> None:
        sid = shell_factory.create_shell(
            self.con, flavor="planner", name="Planner", seed_identity=True
        )
        row = self.con.execute(
            "SELECT lineage_seed, has_identity FROM shells WHERE shell_id=?",
            (sid,),
        ).fetchone()
        self.assertEqual(row["lineage_seed"], shell_factory.LINEAGE_SEED)
        self.assertEqual(row["has_identity"], 1)
        seeds = self.con.execute(
            "SELECT source_tag, body FROM shell_identity_entries "
            "WHERE shell_id=? AND kind='seed'",
            (sid,),
        ).fetchall()
        self.assertEqual(len(seeds), 1)
        self.assertEqual(seeds[0]["source_tag"], "fork")
        self.assertIn("planning shell", seeds[0]["body"])


class RenderAndSnapshotTest(unittest.TestCase):
    def setUp(self) -> None:
        self.con = build_db()
        self.dev = add_shell(self.con, "dev", "dev")
        self.custom = add_shell(self.con, "custom", None)
        self.kid = skill_id(self.con, "snapshot")

    def tearDown(self) -> None:
        self.con.close()

    def test_boot_and_flat_render_use_resolved_grants(self) -> None:
        self.con.execute(
            "INSERT INTO shell_skills (shell_id, skill_id) VALUES (?, ?)",
            (self.dev, self.kid),
        )
        self.con.execute(
            "INSERT INTO shell_skills (shell_id, skill_id) VALUES (?, ?)",
            (self.custom, self.kid),
        )
        self.assertNotIn("snapshot", compose.render_skills(
            self.con, self.dev
        ))
        self.assertIn("snapshot", compose.render_skills(
            self.con, self.custom
        ))
        with tempfile.TemporaryDirectory() as tmp:
            flat.render_skill_md(
                self.con, self.dev, work_dir=Path(tmp) / "dev"
            )
            flat.render_skill_md(
                self.con, self.custom, work_dir=Path(tmp) / "custom"
            )
            self.assertFalse(
                (Path(tmp) / "dev" / ".claude" / "skills"
                 / "snapshot").exists()
            )
            self.assertTrue(
                (Path(tmp) / "custom" / ".claude" / "skills"
                 / "snapshot" / "SKILL.md").exists()
            )

    def test_skill_render_supports_a_harness_native_directory(self) -> None:
        self.con.execute(
            "INSERT INTO shell_skills (shell_id, skill_id) VALUES (?, ?)",
            (self.custom, self.kid),
        )
        with tempfile.TemporaryDirectory() as tmp:
            flat.render_skill_md(
                self.con,
                self.custom,
                work_dir=Path(tmp),
                skills_dir=Path(".opencode/skills"),
            )

            self.assertTrue(
                (Path(tmp) / ".opencode" / "skills"
                 / "snapshot" / "SKILL.md").exists()
            )

    def test_codex_adapter_renders_and_prunes_native_skill_mirror(self) -> None:
        self.con.execute(
            "INSERT INTO shell_skills (shell_id, skill_id) VALUES (?, ?)",
            (self.custom, self.kid),
        )
        adapter = json.loads(
            (ENGINE / "adapters" / "codex" / "adapter.json").read_text()
        )
        self.assertEqual(
            adapter["skill_dirs"],
            [".claude/skills", ".agents/skills"],
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            summary = run.render_harness_skills(
                self.con, self.custom, root, adapter
            )
            self.assertEqual(
                summary["dirs"], [".claude/skills", ".agents/skills"]
            )
            for skill_root in (".claude", ".agents"):
                rendered = (
                    root / skill_root / "skills" / "snapshot" / "SKILL.md"
                )
                self.assertTrue(rendered.exists())
                self.assertIn("name: snapshot", rendered.read_text())

            self.con.execute(
                "DELETE FROM shell_skills WHERE shell_id=? AND skill_id=?",
                (self.custom, self.kid),
            )
            run.render_harness_skills(self.con, self.custom, root, adapter)
            for skill_root in (".claude", ".agents"):
                self.assertFalse(
                    (root / skill_root / "skills" / "snapshot").exists()
                )

    def test_kimi_adapter_renders_and_prunes_native_skill_mirror(self) -> None:
        # Kimi Code discovers project skills under `.agents/skills` (its
        # generic project root, alongside the `.kimi-code/skills` brand root),
        # resolved from the project root it finds by walking up for `.git` —
        # so a shell's linked worktree counts. Declaring the generic path
        # reuses codex's existing ignore/cleanup coverage; the brand path is
        # deliberately not declared.
        self.con.execute(
            "INSERT INTO shell_skills (shell_id, skill_id) VALUES (?, ?)",
            (self.custom, self.kid),
        )
        adapter = json.loads(
            (ENGINE / "adapters" / "kimi" / "adapter.json").read_text()
        )
        self.assertEqual(adapter["skill_dirs"], [".agents/skills"])
        self.assertNotIn(".kimi-code/skills", adapter["skill_dirs"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            summary = run.render_harness_skills(
                self.con, self.custom, root, adapter
            )
            self.assertEqual(
                summary["dirs"], [".claude/skills", ".agents/skills"]
            )
            rendered = root / ".agents" / "skills" / "snapshot" / "SKILL.md"
            self.assertTrue(rendered.exists())
            self.assertIn("name: snapshot", rendered.read_text())

            self.con.execute(
                "DELETE FROM shell_skills WHERE shell_id=? AND skill_id=?",
                (self.custom, self.kid),
            )
            run.render_harness_skills(self.con, self.custom, root, adapter)
            self.assertFalse(
                (root / ".agents" / "skills" / "snapshot").exists()
            )

    def test_review_skill_roots_match_what_the_renderer_writes(self) -> None:
        # The review view and the renderer must name the SAME roots. The view
        # used to REPLACE its default with the manifest's list, which agreed
        # only because every adapter spelled `.claude/skills` out; the first
        # manifest to declare just its native path (kimi) made the view claim
        # a root the renderer never writes and hide one it does.
        self.con.execute(
            "INSERT INTO shell_skills (shell_id, skill_id) VALUES (?, ?)",
            (self.custom, self.kid),
        )
        for adapter_dir in sorted((ENGINE / "adapters").iterdir()):
            manifest = adapter_dir / "adapter.json"
            if not manifest.is_file():
                continue
            with self.subTest(harness=adapter_dir.name):
                adapter = json.loads(manifest.read_text())
                with tempfile.TemporaryDirectory() as tmp:
                    summary = run.render_harness_skills(
                        self.con, self.custom, Path(tmp), adapter
                    )
                self.assertEqual(
                    review_routes._skill_roots(adapter_dir.name),
                    summary["dirs"],
                )
                self.assertEqual(summary["dirs"][0], ".claude/skills")

    def test_every_declared_skill_dir_is_ignored_and_removable(self) -> None:
        # A native skill root is a generated per-boot cache: it must never be
        # committed, and `./sc remove` must take it away again.
        ignore = (ROOT / ".gitignore").read_text()
        for harness in sorted(p.name for p in (ENGINE / "adapters").iterdir()):
            manifest = ENGINE / "adapters" / harness / "adapter.json"
            if not manifest.is_file():
                continue
            for declared in json.loads(manifest.read_text()).get(
                    "skill_dirs") or []:
                with self.subTest(harness=harness, skill_dir=declared):
                    self.assertIn(f"/{declared}/", ignore)
                    self.assertIn(
                        Path(declared), engine_paths.GENERATED_INSTALL_DIRS
                    )

    def test_native_only_adapter_also_renders_boot_advertised_skill_mirror(self) -> None:
        self.con.execute(
            "INSERT INTO shell_skills (shell_id, skill_id) VALUES (?, ?)",
            (self.custom, self.kid),
        )
        adapter = {"skill_dirs": [".agents/skills"]}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            summary = run.render_harness_skills(
                self.con, self.custom, root, adapter
            )

            self.assertEqual(
                summary["dirs"], [".claude/skills", ".agents/skills"]
            )
            for skill_root in (".claude", ".agents"):
                rendered = (
                    root / skill_root / "skills" / "snapshot" / "SKILL.md"
                )
                self.assertTrue(rendered.exists())
                self.assertIn("name: snapshot", rendered.read_text())

    def test_snapshot_serializes_pack_grants_by_skill_name(self) -> None:
        self.con.execute(
            "INSERT INTO shell_skills (shell_id, skill_id) VALUES (?, ?)",
            (self.dev, self.kid),
        )
        self.con.execute(
            "INSERT INTO shell_skills (shell_id, skill_id) VALUES (?, ?)",
            (self.custom, self.kid),
        )
        flavor_dump = "\n".join(snapshot.dump_flavor_skills(self.con))
        shell_dump = "\n".join(snapshot.dump_shell_skills(self.con))
        self.assertIn("DELETE FROM flavor_skills;", flavor_dump)
        self.assertIn("WHERE name='git'", flavor_dump)
        self.assertIn("DELETE FROM shell_skills;", shell_dump)
        self.assertIn(
            f"INSERT INTO shell_skills (shell_id, skill_id) "
            f"SELECT {self.custom}, skill_id FROM skills "
            "WHERE name='snapshot';",
            shell_dump,
        )
        self.assertNotIn(
            f"SELECT {self.dev}, skill_id FROM skills "
            "WHERE name='snapshot';",
            shell_dump,
        )


class OperatorOptInGrantTest(unittest.TestCase):
    """An opt-in engine skill no template lists reaches a standard pack only
    through `sc skill grant`. Every reconcile (boot and render heal, snapshot,
    rebuild, update) used to delete that grant again."""

    OPT_INS = ("remote_seats", "windows_testing")

    def setUp(self) -> None:
        import skill  # noqa: PLC0415 - the operator's grant path

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "shell_db.db"
        con = build_db()
        con.execute("VACUUM INTO ?", (str(self.db),))
        con.close()
        self.con = sqlite3.connect(self.db)
        self.addCleanup(self.con.close)
        for name in self.OPT_INS:
            skill.set_flavor_grant(self.con, "planner", skill_id(self.con, name), True)
        # A stale pack grant: a template skill on a pack whose template does
        # not list it. Pack-managed, so it still converges away.
        self.con.execute(
            "INSERT INTO flavor_skills (flavor, skill_id) VALUES ('dev', ?)",
            (skill_id(self.con, "sprint_pln"),))
        self.con.commit()

    def planner_and_dev(self) -> tuple[set[str], set[str]]:
        def names(flavor: str) -> set[str]:
            return {row[0] for row in self.con.execute(
                "SELECT s.name FROM flavor_skills fs JOIN skills s "
                "USING (skill_id) WHERE fs.flavor=?", (flavor,))}
        return names("planner"), names("dev")

    def assert_converged(self) -> None:
        planner, dev = self.planner_and_dev()
        for name in self.OPT_INS:
            self.assertIn(name, planner)
            self.assertNotIn(name, dev)
        self.assertNotIn("sprint_pln", dev)
        self.assertIn("sprint_pln", planner)

    def test_the_templates_do_not_list_the_opt_ins(self) -> None:
        for path in (ENGINE / "templates" / "shells").glob("*.json"):
            listed = set(json.loads(path.read_text()).get("skills", ()))
            self.assertFalse(listed & set(self.OPT_INS), path.name)

    def test_boot_render_heal_keeps_the_grant(self) -> None:
        with mock.patch.object(seed_skills, "apply_retired", return_value=[]):
            seed_skills.sync_engine_skills(self.con)
        self.assert_converged()

    def test_snapshot_rebuild_and_factory_reconcile_keeps_the_grant(self) -> None:
        seed_skills.reconcile_standard_flavor_packs(self.con)
        shell_factory.reconcile_flavor_pack(self.con, "planner")
        self.assert_converged()

    def test_update_reconcile_keeps_the_grant(self) -> None:
        import update  # noqa: PLC0415 - heavy import only for this test

        with mock.patch.object(update, "DB_PATH", self.db), \
                mock.patch.object(seed_skills, "apply_retired", return_value=[]), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            update.sync_skills()
            update.regrant()
        self.assert_converged()

    def test_an_opt_out_pack_stays_exact(self) -> None:
        with tempfile.TemporaryDirectory() as templates:
            (Path(templates) / "planner.json").write_text(json.dumps({
                "flavor": "planner", "skills": ["git"],
                "inherit_common_skills": False}))
            with mock.patch.object(seed_skills, "SHELL_TEMPLATES", Path(templates)):
                seed_skills.reconcile_standard_flavor_packs(self.con, ["planner"])
        planner, _dev = self.planner_and_dev()
        self.assertEqual(planner, {"git"})


if __name__ == "__main__":
    unittest.main()
