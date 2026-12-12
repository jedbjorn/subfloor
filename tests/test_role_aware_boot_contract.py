"""Role/repo-aware control-plane guidance and prompt convergence."""

from __future__ import annotations

import importlib
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / ".super-coder"
sys.path[:0] = [str(ENGINE / "render"), str(ENGINE / "scripts")]

compose = importlib.import_module("compose")
seed_skills = importlib.import_module("seed_skills")
shell_factory = importlib.import_module("shell_factory")


WORKER_FORBIDDEN = (
    "shell_db.db",
    "schema.sql",
    "engine migrations",
    "snapshot",
    "sc sql",
    "SC_ROOT",
    "SC_ENGINE_DIR",
    "private instance state",
)


class EnforcementTruthTest(unittest.TestCase):
    """Decision #428 / Feature #91 G6: boot rules describe only what is
    enforced. The branch rails are bypassable reminders, the Landlock view is
    retired, and SC_ADMIN no longer exists."""

    RETIRED_CLAIMS = (
        "enforced, not just asked",
        "no bypass",
        "engine-state view",
        "execution view",
        "landlock",
        "sc_admin",
        "masked",
        "restricted view",
    )

    def test_boot_template_and_rendered_slots_claim_no_retired_enforcement(self):
        texts = {"boot.md": compose.TEMPLATE_PATH.read_text()}
        texts["fork"] = compose.PROJECT_VS_ENGINE_FORK
        texts["source"] = compose.PROJECT_VS_ENGINE_SOURCE
        for flavor in ("dev", "planner", "reviewer", "cartographer", "admin"):
            for source in (False, True):
                texts[f"{flavor}/{source}"] = compose.render_data_boundaries(
                    flavor, source, "host", database_path="/x/shell_db.db")
        for name, text in texts.items():
            for claim in self.RETIRED_CLAIMS:
                with self.subTest(surface=name, claim=claim):
                    self.assertNotIn(claim, text.lower())

    def test_role_procedures_claim_no_retired_enforcement(self):
        for flavor in ("dev", "planner", "reviewer", "cartographer", "admin", "devops"):
            body = shell_factory.load_procedure(flavor).lower()
            for claim in self.RETIRED_CLAIMS:
                with self.subTest(flavor=flavor, claim=claim):
                    self.assertNotIn(claim, body)

    def test_cartographer_names_the_real_snapshot_gate_and_map_subject(self):
        flat = " ".join(shell_factory.load_procedure("cartographer").split())
        self.assertNotIn("it is refused.", flat)
        self.assertIn("Serializing the shared instance is an Admin step gated on "
                      "token identity", flat)
        # decision #429: the catalogue's subject is the live root, not the worktree
        self.assertIn("scan and check the live root", flat)
        self.assertIn("how far it is behind upstream", flat)
        self.assertIn("no fetch runs", flat)
        self.assertIn("ask Admin to fast-forward main", flat)
        self.assertIn("absolute `<live root>/.super-coder/hooks`", flat)
        self.assertIn("`<live root>/.super-coder/templates/map_extractors/`", flat)

    def test_version_control_names_the_rails_and_their_bypass(self):
        body = compose.TEMPLATE_PATH.read_text()
        section = body.split("## VERSION CONTROL", 1)[1].split("\n---", 1)[0]
        flat = " ".join(section.split())
        self.assertIn("pre-commit hook refuses the commit on every harness", flat)
        self.assertIn("on Claude, Codex, and OpenCode an edit hook refuses a file-tool "
                      "edit earlier (shell writes are not seen; vibe and kimi have no "
                      "edit hook)", flat)
        self.assertIn("`--no-verify` skips the commit hook; `SC_SHELL_FLAVOR=admin`, an "
                      "environment flag anyone can set, skips both. They are reminders, "
                      "not a gate", flat)
        # the matchers the sentence summarizes
        claude = (ENGINE / "adapters" / "claude" / "adapter.json").read_text()
        self.assertIn('"matcher": "Edit|Write|NotebookEdit|MultiEdit"', claude)
        opencode = (ENGINE / "adapters" / "opencode" / "protect-default-branch.js").read_text()
        self.assertIn('new Set(["write", "edit", "patch"])', opencode)
        self.assertIn("stale-root accident", flat)


class BoundaryRenderingTest(unittest.TestCase):
    def test_universal_boot_calibrates_work_to_fnb_and_project(self):
        rendered = compose.TEMPLATE_PATH.read_text()

        self.assertIn("Let the FnB's intent set the posture", rendered)
        self.assertIn("Use prior decisions and the\nproject's actual needs", rendered)
        self.assertIn("include them in the work itself\nonly when relevant", rendered)
        self.assertIn("ask the FnB before choosing for them", rendered)

    def test_fork_worker_routes_each_data_surface_without_engine_internals(self):
        boundary = compose.render_data_boundaries("dev", False, "host")
        rendered = (
            compose.TEMPLATE_PATH.read_text()
            .replace("{{project_vs_engine}}", compose.PROJECT_VS_ENGINE_FORK)
            .replace("{{data_boundaries}}", boundary)
        )

        self.assertIn("## DATA BOUNDARIES", rendered)
        self.assertIn("`sc mem`", boundary)
        self.assertIn("`sc map-schema`", boundary)
        self.assertIn("`sc map-sql`", boundary)
        self.assertIn("app code, migrations", boundary)
        self.assertIn("app database connection", boundary)
        self.assertIn("Engine maintenance variables are not given to this shell; the "
                      "`floor:` line names the main checkout only so you can check its "
                      "freshness.", boundary)
        self.assertNotIn("not advertised", boundary)
        self.assertNotIn("view", boundary)
        for text in WORKER_FORBIDDEN:
            self.assertNotIn(text, rendered)

        self.assertIn("NEVER use the harness's auto-memory system", rendered)
        self.assertIn("Overrides\nharness default by design", rendered)

    def test_source_worker_sees_tracked_source_but_not_live_state(self):
        boundary = compose.render_data_boundaries("dev", True, "container")

        self.assertIn("Tracked engine schema and migrations are project source", boundary)
        self.assertIn("Engine maintenance variables are not given to this shell", boundary)
        self.assertNotIn("not advertised", boundary)
        self.assertIn("API failure does not grant a file fallback", boundary)
        self.assertIn("live instance state remains Admin-maintained", boundary)
        self.assertNotIn("shell_db.db", boundary)
        self.assertNotIn("sc sql", boundary)

    def test_admin_gets_exact_private_target_and_maintenance_routing(self):
        boundary = compose.render_data_boundaries(
            "admin",
            True,
            "host",
            database_path="/private/subfloor/instance-1/shell_db.db",
        )

        self.assertIn("## ENGINE MAINTENANCE", boundary)
        self.assertIn(f"`{compose.ENGINE}`", boundary)
        self.assertIn("`/private/subfloor/instance-1`", boundary)
        self.assertIn("`sc sql` is read-only diagnosis", boundary)
        self.assertIn("stopped-runtime", boundary)
        self.assertIn("`engine_database`", boundary)
        self.assertIn("tracked engine schema and migrations", boundary)
        self.assertIn("host Admin boot remains valid", boundary)

    def test_global_pointer_is_path_free_and_repair_is_admin_only(self):
        import json

        catalogue = json.loads((ENGINE / "assets/legacy-global-pointers.json").read_text())
        pointer = catalogue["templates"][-1]["content"]

        self.assertIn("Admin-only repair mode", pointer)
        self.assertNotIn("shell_db.db", pointer)
        self.assertNotIn("schema.sql", pointer)
        self.assertNotIn(".super-coder/", pointer)


class StandardPromptRefreshTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_overlays = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_overlays.cleanup)
        self.con = sqlite3.connect(":memory:")
        self.con.execute(
            "CREATE TABLE shells ("
            "shell_id INTEGER PRIMARY KEY, display_name TEXT, role TEXT, "
            "mandate TEXT, flavor TEXT, system_prompt TEXT, is_deleted INTEGER DEFAULT 0)"
        )
        self.con.execute(
            "INSERT INTO shells VALUES (1,'Dev One','Custom Dev Role',"
            "'Preserve this mandate','dev','legacy physical prompt',0)"
        )
        self.con.execute(
            "INSERT INTO shells VALUES (2,'Bespoke One','Bespoke Role',"
            "'Bespoke mandate',NULL,'authored bespoke prompt',0)"
        )

    def tearDown(self) -> None:
        self.con.close()

    def test_refresh_updates_standard_only_and_is_idempotent(self):
        self.con.execute(
            "INSERT INTO shells VALUES (3,'Reviewer','Review shell',"
            "'Review this project','reviewer','old review guidance',0)"
        )
        self.assertEqual(
            shell_factory.refresh_standard_prompts(self.con, repo="sample-app"),
            2,
        )
        standard = self.con.execute(
            "SELECT role, mandate, system_prompt FROM shells WHERE shell_id=1"
        ).fetchone()
        bespoke = self.con.execute(
            "SELECT system_prompt FROM shells WHERE shell_id=2"
        ).fetchone()[0]

        self.assertEqual(standard[0], "Custom Dev Role")
        self.assertEqual(standard[1], "Preserve this mandate")
        # The flavor procedure body renders into the prompt (F72: boot-first
        # placement); the retired CONTROL-PLANE MEMORY block moved to boot.
        self.assertIn("## SPEC EXECUTION", standard[2])
        self.assertIn("## TESTING POSTURE", standard[2])
        self.assertIn("## MANDATE", standard[2])
        self.assertNotIn("## CONTROL-PLANE MEMORY", standard[2])
        self.assertNotIn("{{", standard[2])
        self.assertIn("Preserve this mandate", standard[2])
        for text in WORKER_FORBIDDEN:
            self.assertNotIn(text, standard[2])
        self.assertEqual(bespoke, "authored bespoke prompt")
        reviewer = self.con.execute(
            "SELECT system_prompt FROM shells WHERE shell_id=3"
        ).fetchone()[0]
        self.assertIn("residual risk", reviewer)
        self.assertIn("explicit guarantees still block", reviewer)
        self.assertEqual(
            shell_factory.refresh_standard_prompts(self.con, repo="sample-app"),
            0,
        )

    def test_fork_focus_overlay_keeps_engine_procedure(self):
        overlays = Path(self.tmp_overlays.name)
        (overlays / "dev.json").write_text('{"focus": "Fork-specific focus."}')
        with mock.patch.object(shell_factory, "FORK_FLAVOR_OVERLAYS", overlays):
            tpl = shell_factory.load_flavor("dev")
            prompt = shell_factory.render_prompt(
                "Dev One", tpl["role"], "sample-app", tpl["focus"],
                tpl["mandate"], shell_factory.load_procedure("dev"),
            )
        self.assertIn("Fork-specific focus.", prompt)
        self.assertIn("## SPEC EXECUTION", prompt)
        self.assertIn("## CODE CRAFT", prompt)
        self.assertEqual(shell_factory.load_procedure(None), "")
        bespoke = shell_factory.render_prompt(
            "B", "Bespoke shell", "sample-app", "focus", "mandate", ""
        )
        self.assertNotIn("{{", bespoke)
        self.assertNotIn("\n\n\n", bespoke)

    def test_every_standard_flavor_has_a_procedure_body(self):
        for flavor in ("dev", "reviewer", "planner", "admin", "cartographer", "devops"):
            with self.subTest(flavor=flavor):
                body = shell_factory.load_procedure(flavor)
                self.assertTrue(body.startswith("## "), flavor)
        # Worker flavors never see engine internals; admin and cartographer own
        # snapshot/source-repository terms by mandate.
        for flavor in ("dev", "reviewer", "planner", "devops"):
            body = shell_factory.load_procedure(flavor)
            for text in WORKER_FORBIDDEN:
                self.assertNotIn(text, body, flavor)

    def test_planner_and_reviewer_prompts_use_proportionate_judgment(self):
        planner = shell_factory.load_flavor("planner")
        reviewer = shell_factory.load_flavor("reviewer")

        self.assertIn("keep the plan proportionate", planner["focus"])
        self.assertNotIn("Interrogate every objective", planner["focus"])
        self.assertNotIn("edge cases are named", planner["mandate"])

        self.assertIn("Match review depth and skepticism", reviewer["focus"])
        self.assertIn("optional hardening or personal preference", reviewer["focus"])
        self.assertNotIn("adversarial by default", reviewer["mandate"].lower())
        self.assertNotIn("three axes, every time", reviewer["focus"])

    def test_planner_acceptance_criteria_must_be_resourced(self):
        # Acceptance is a promise the team can keep: the proof path (Developer
        # during implementation, Dev/alpha after deploy, browser driving or a
        # VM seat) is settled with the FnB before implementation, never left
        # for the Developer to discover mid-Sprint.
        # The boot keeps the non-negotiable rule and names `spec_authoring`;
        # the five-question walk lives in that skill.
        body = shell_factory.load_procedure("planner")
        flat = " ".join(body.split())
        self.assertIn("## ACCEPTANCE FEASIBILITY", body)
        self.assertIn("testable and achievable", flat)
        self.assertIn("a named seat, a named action, an observable result", flat)
        self.assertIn("prerequisite to raise with the FnB", flat)
        self.assertIn("label inference as proof", flat)
        self.assertIn("`spec_authoring`", body)
        skill = ENGINE / "assets" / "skills" / "spec_authoring" / "SKILL.md"
        detail = skill.read_text()
        self.assertIn("surface and discuss with the FnB", detail)
        self.assertIn("`drive_browser`", detail)
        self.assertIn("`remote_seats`", detail)
        self.assertIn("Dev or an alpha production", detail)

    def test_role_triggers_name_their_skill_under_every_moved_heading(self):
        planner = shell_factory.load_procedure("planner")
        for heading in ("FEATURES, SPECS, AND DOCS", "POSTURE, THEN CHALLENGE",
                        "ACCEPTANCE FEASIBILITY", "THE SPEC CONTRACT",
                        "REVISE, FREEZE, DOCUMENT"):
            with self.subTest(heading=heading):
                block = planner.split(f"## {heading}\n", 1)[1].split("\n## ", 1)[0]
                self.assertIn("`spec_authoring`", block)
        dev = shell_factory.load_procedure("dev")
        for heading in ("SPEC EXECUTION", "TESTING POSTURE"):
            with self.subTest(heading=heading):
                block = dev.split(f"## {heading}\n", 1)[1].split("\n## ", 1)[0]
                self.assertIn("`spec_execution`", block)


class AdaptivePostureMigrationTest(unittest.TestCase):
    def test_exact_legacy_mandates_converge_without_touching_custom_rows(self):
        con = sqlite3.connect(":memory:")
        con.execute(
            "CREATE TABLE shells ("
            "shell_id INTEGER PRIMARY KEY, flavor TEXT, mandate TEXT, "
            "system_prompt TEXT)"
        )
        con.execute(
            "CREATE TABLE skills ("
            "skill_id INTEGER PRIMARY KEY, name TEXT UNIQUE, description TEXT, "
            "category TEXT, command TEXT, common INTEGER, content TEXT, "
            "is_deleted INTEGER DEFAULT 0)"
        )
        old_planner = (
            "Turn objectives into specs and sequenced plans for sample-app. "
            "Own the roadmap; decide before building. A spec ships only when "
            "the workflow is defined end to end, the edge cases are named, "
            "and the open questions are answered — not assumed."
        )
        old_reviewer = (
            "Review changes, specs, and decisions in sample-app. Adversarial by "
            "default: assume a defect is present until you have verified it is "
            "not. Find the bug the author missed, the edge case no one handled, "
            "and the gap between the spec and the diff."
        )
        con.executemany(
            "INSERT INTO shells VALUES (?,?,?,?)",
            (
                (1, "planner", old_planner, f"prefix\n{old_planner}\nsuffix"),
                (2, "reviewer", old_reviewer, f"prefix\n{old_reviewer}\nsuffix"),
                (3, "planner", "Custom planning mandate", "custom prompt"),
            ),
        )

        con.executescript(
            "CREATE TABLE shell_skills (shell_id INTEGER, skill_id INTEGER);"
            "CREATE TABLE flavor_skills (flavor TEXT, skill_id INTEGER, "
            "PRIMARY KEY (flavor, skill_id));"
        )
        con.executescript(
            (ENGINE / "migrations" / "0246_adaptive_shell_posture.sql").read_text()
        )
        # F72: the review skill 0246 reseeded is retired by the trailing
        # reconciliation; mandates still converge and custom rows stay intact.
        con.executescript(
            (ENGINE / "migrations" / "0257_guidance_reconciliation.sql").read_text()
        )

        planner = con.execute(
            "SELECT mandate,system_prompt FROM shells WHERE shell_id=1"
        ).fetchone()
        reviewer = con.execute(
            "SELECT mandate,system_prompt FROM shells WHERE shell_id=2"
        ).fetchone()
        custom = con.execute(
            "SELECT mandate,system_prompt FROM shells WHERE shell_id=3"
        ).fetchone()
        review = con.execute("SELECT 1 FROM skills WHERE name='review'").fetchone()
        con.close()

        self.assertIn("materially affect what should be built", planner[0])
        self.assertNotIn("edge cases are named", planner[1])
        self.assertIn("Verify consequential claims", reviewer[0])
        self.assertNotIn("Adversarial by default", reviewer[1])
        self.assertEqual(custom, ("Custom planning mandate", "custom prompt"))
        self.assertIsNone(review)


class SkillSplitTest(unittest.TestCase):
    def test_reviewer_body_uses_material_lenses_not_forced_exhaustiveness(self):
        body = (ENGINE / "templates" / "shells" / "reviewer.md").read_text()

        self.assertIn("Review what matters for this change", body)
        self.assertIn("Do not manufacture coverage to\n   complete a checklist", body)
        self.assertIn("Match skepticism to the work", body)
        self.assertNotIn("Apply every axis on every review", body)
        self.assertNotIn("Adversarial by default", body)
        self.assertNotIn("different model family", body)

    def test_common_guidance_is_api_only_and_admin_skill_owns_internals(self):
        bodies = {
            name: (ENGINE / "assets" / "skills" / name / "SKILL.md").read_text()
            for name in (
                "curate", "fork_skill_design", "git", "issue_reporting", "onboard",
                "sprint_protocol", "themed_markdown", "web_search",
            )
        }
        for flavor in ("dev", "reviewer", "planner", "devops"):
            bodies[f"{flavor}.md"] = shell_factory.load_procedure(flavor)
        bodies["boot.md"] = compose.TEMPLATE_PATH.read_text()
        for name, body in bodies.items():
            with self.subTest(skill=name):
                self.assertNotIn("shell_db.db", body)
                self.assertNotIn("SC_ROOT", body)
                self.assertNotIn("SC_ENGINE_DIR", body)
                self.assertNotIn("sc sql", body)

        admin = (
            ENGINE / "assets" / "skills" / "engine_database" / "SKILL.md"
        ).read_text()
        self.assertIn("common: false", admin)
        self.assertIn("shell_db.db", admin)
        self.assertIn("schema.sql", admin)
        self.assertIn("`sc sql`", admin)

        dispatch = (ENGINE / "scripts" / "dispatch.sh").read_text()
        self.assertNotIn('sc sql "<query>"', dispatch)
        self.assertIn('sc map-sql "<query>"', dispatch)

        dogfood = (ENGINE / "scripts" / "seed_dogfood.py").read_text()
        self.assertNotIn("shell_db.db", dogfood)
        self.assertNotIn("schema.sql", dogfood)
        extractor_help = (
            ENGINE / "templates" / "map_extractors" / "README.md"
        ).read_text()
        self.assertNotIn("SC_ROOT", extractor_help)
        self.assertNotIn("SC_ENGINE_DIR", extractor_help)
        self.assertNotIn("SC_SHELL_WORKTREE", extractor_help)


if __name__ == "__main__":
    unittest.main(verbosity=2)
