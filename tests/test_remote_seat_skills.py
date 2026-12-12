"""Remote-seat skills, docs, and onboarding hints ship together (feature #80,
spec #230 tasks #832-#833): three opt-in engine skills as assets plus a trailing
reseed migration, the replacement runbook, the revised tailnet runbook, and
feature link hints that name the three setup commands."""

from __future__ import annotations

import re
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / ".super-coder"
SKILLS = ENGINE / "assets" / "skills"
SEED = ENGINE / "migrations" / "0001_seed_skills.sql"
WINDOWS_RESEED = ENGINE / "migrations" / "0296_dos_win_mcp_skills.sql"
RESEED = ENGINE / "migrations" / "0297_reseed_broker_host_policy_skills.sql"
README = ROOT / "docs" / "README.md"
REMOTE_SEATS_DOC = ENGINE / "docs" / "remote-seats.md"
TAILNET_DOC = ENGINE / "docs" / "tailscale-broker.md"
RETIRED_DOCS = (
    ENGINE / "docs" / "windows-test-vm.md",
    ENGINE / "docs" / "windows-vm-broker.md",
    ENGINE / "docs" / "skills",
)
NEW_SKILLS = ("remote_seats", "tailscale_diagnostics", "windows_testing")
# The trailing reseed carries only the skills the latest reseed rewrote.
RESEED_SKILLS = ("remote_seats", "tailscale_diagnostics")
# `0001_seed_skills.sql` must carry the current text of every skill: `./sc
# update` re-applies it after the migrations, so a stale 0001 reverts the
# trailing reseed on every fork (tests/test_skills_freshness.py guards the
# whole seed against assets/skills/).
SEED_SKILLS = NEW_SKILLS
RETIRED_GUIDANCE = re.compile(
    r"lease|forcecommand|sc vm test|acquire|release --force|baseline promote"
    r"|windows-test-client|windows_test_controller",
    re.IGNORECASE,
)

sys.path.insert(0, str(ENGINE / "scripts"))
import feature
import seed_skills
import services
import ts

SKILL_SCHEMA = (
    "CREATE TABLE skills ("
    "skill_id INTEGER PRIMARY KEY, name TEXT UNIQUE, description TEXT, "
    "category TEXT, command TEXT, common INTEGER, content TEXT, "
    "is_deleted INTEGER DEFAULT 0);"
    "CREATE TABLE flavor_skills (flavor TEXT, skill_id INTEGER, "
    "PRIMARY KEY(flavor, skill_id));"
)


def _flat(text: str) -> str:
    """Prose wraps at 80 columns; phrase checks compare on one line."""
    return " ".join(text.split())


def _specs() -> dict[str, dict]:
    return {
        name: seed_skills.parse_skill(SKILLS / name / "SKILL.md")
        for name in NEW_SKILLS
    }


class SkillAssetTests(unittest.TestCase):
    def test_three_skills_are_opt_in_substrate_assets(self) -> None:
        for name, spec in _specs().items():
            with self.subTest(skill=name):
                self.assertEqual(spec["name"], name)
                self.assertEqual(spec["common"], 0)
                self.assertEqual(spec["category"], "substrate")
                self.assertTrue(spec["description"])

    def test_windows_testing_is_the_windows_only_add_on(self) -> None:
        body = _specs()["windows_testing"]["content"]
        self.assertIsNone(RETIRED_GUIDANCE.search(body), RETIRED_GUIDANCE.search(body))
        for kept in ("remote_seats", "powershell", "./sc vm capture", "./sc vm mcp"):
            self.assertIn(kept, body.lower() if kept.islower() else body)

    def test_tailscale_diagnostics_carries_the_readonly_doctrine(self) -> None:
        body = _specs()["tailscale_diagnostics"]["content"]
        doctrine = body[body.index("## Read-only doctrine\n") + len("## Read-only doctrine\n"):]
        doctrine = doctrine[: doctrine.index("\n## ")].strip()
        self.assertEqual(doctrine.count("\n\n"), 0, "one paragraph")
        for phrase in (
            "never reaches a read-only host with `tailscale` or `ssh` directly",
            "on bare metal or otherwise",
            "observation means observation",
            "decision #354",
        ):
            self.assertIn(phrase, _flat(doctrine))
        self.assertIn("readonly_refused", body)
        self.assertIn("Stop.", body)

    def test_tailscale_skill_table_names_every_readonly_verb(self) -> None:
        body = _specs()["tailscale_diagnostics"]["content"]
        for verb in sorted({prefix[0] for prefix in ts.READONLY_COMMANDS}):
            with self.subTest(verb=verb):
                self.assertIn(f"`{verb}`", body)
        for character in ts.READONLY_FORBIDDEN_CHARACTERS:
            if character.strip():
                self.assertIn(character, body)
        self.assertIn("`sudo`", body)

    def test_remote_seats_names_setup_commands_and_sharing_rule(self) -> None:
        body = _specs()["remote_seats"]["content"]
        for phrase in (
            "./sc vm init", "./sc remote add", "./sc ts init", "reset --off",
            "decision #353", "decision #355",
        ):
            self.assertIn(phrase, _flat(body))
        self.assertIsNone(RETIRED_GUIDANCE.search(body), RETIRED_GUIDANCE.search(body))

    def test_remote_seats_names_who_adopts_a_vm(self) -> None:
        """Decision #487: host-side Admin adopts on the FnB's word."""
        body = _flat(_specs()["remote_seats"]["content"])
        self.assertIn("Host-side Admin links the targets, and sets up and re-adopts a VM", body)
        self.assertIn("the FnB decides when a shared baseline is refreshed", body)
        self.assertIn("decision #487", body)
        self.assertNotIn("The FnB links the targets", body)

    def test_remote_seats_carries_the_adoption_verbs_and_error_codes(self) -> None:
        """Spec #232: the posture-1 verb list and structured errors grew."""
        body = _flat(_specs()["remote_seats"]["content"])
        for phrase in (
            "./sc vm adopt", "bake", "./sc vm pull", "--running",
            "snapshot_live_unsupported", "remote_path_not_allowed",
            "adopt_sandboxed", "any `adopt_*`",
            "decision #434", "decision #101",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, body)

    def test_seat_skills_open_with_the_recoverability_posture(self) -> None:
        """Decision #434 and the owner's posture: the class of machine decides,
        test seats reset freely, and key handling is described as hygiene."""
        specs = _specs()
        for name in ("remote_seats", "tailscale_diagnostics"):
            body = _flat(specs[name]["content"])
            with self.subTest(skill=name):
                self.assertLess(body.index("## Posture"), body.index("```bash"))
                self.assertIn("a test seat reached over the tailnet is still a test seat", body)
                self.assertIn("The class of machine decides, not the route", body)
                self.assertIn("precaution against accidents, not distrust", body)
                self.assertIn("at the end of", body)
                self.assertIn("without asking", body)
                self.assertIn("decision #434", body)
                self.assertIn("hygiene, not a mechanism that confines you", body)
        windows = _flat(specs["windows_testing"]["content"])
        self.assertIn("decision #434", windows)
        self.assertIn("without asking", windows)
        # Decision #434 supersedes #372 and adds the refresh proposal.
        for name in ("remote_seats", "windows_testing"):
            body = _flat(specs[name]["content"])
            with self.subTest(skill=name, rule="refresh proposal"):
                self.assertNotIn("#372", body)
                self.assertIn("reinstalling the same dependencies", body)
                self.assertIn("instead of absorbing the cost", body)
        # One wording for the read-only exception, wherever it appears.
        exception = "unless your mandate or an explicit FnB assignment covers the change"
        self.assertEqual(_flat(specs["remote_seats"]["content"]).count(exception), 1)
        tailnet = _flat(specs["tailscale_diagnostics"]["content"])
        self.assertIn(exception, tailnet)
        self.assertIn(
            "only when your mandate or an explicit FnB assignment covers the change",
            tailnet,
        )
        self.assertNotIn("changes nothing", tailnet)
        self.assertIn(
            "Read-only applies to machines in real use",
            _flat(specs["tailscale_diagnostics"]["content"]),
        )
        for name, spec in specs.items():
            with self.subTest(skill=name, claim="no confinement claim"):
                self.assertNotIn("That is the whole access model", spec["content"])

    def test_windows_testing_carries_adoption_authority_and_mcp_recovery(self) -> None:
        """Spec #232: two-command adoption, winbox.json, authority, MCP repair."""
        body = _flat(_specs()["windows_testing"]["content"])
        for phrase in (
            "./sc vm adopt", "bootstrap.ps1", ".subfloor/winbox.json",
            "winget_manifest", "mcp_port", "C:\\SubfloorTest",
            "## Authority", "decision #434", "decision #353",
            # The GUI server is dos-win-mcp: four tools, the served API
            # reference, one caller at a time, and the service repair.
            "`observe`", "`act`", "`wait`", "`execute_script`",
            "winmcp://reference/api", "`busy`", "administrator rights",
            "Windows 10 22H2", "dos-win-mcp service start",
            "./sc vm bake", "--command-file",
            "[Convert]::ToBase64String(...)",
            # The pin lives in .sc-state (callable_floor.read_engine_ref).
            "`.sc-state/engine.ref`",
            # The service starts at sign-in: no desktop session means no
            # listener, and that is a warning on a fully adopted guest.
            "starts at sign-in",
            # Guest paths take either separator; the key never reaches a shell.
            "C:/SubfloorTest/out.bin",
            "generated on the host and never handed to a shell",
            # A declared check is a cmd.exe command line.
            "must not contain a double quote",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, body)
        for retired in (
            "the engine installs nothing",
            "never install or reconfigure a guest",
            "windows-mcp install", "windows-mcp-server", "\"mcp_port\": 8000",
            "`mcp_port` 8000",
        ):
            with self.subTest(retired=retired):
                self.assertNotIn(retired, body.lower())


class ReseedMigrationTests(unittest.TestCase):
    def test_generated_seed_lists_the_three_skills(self) -> None:
        seeded = set(seed_skills.seeded_skill_names())
        for name in NEW_SKILLS:
            self.assertIn(name, seeded)

    def test_trailing_reseed_converges_stale_rows_and_preserves_local(self) -> None:
        con = sqlite3.connect(":memory:")
        self.addCleanup(con.close)
        con.executescript(
            SKILL_SCHEMA
            + "INSERT INTO skills "
            "(skill_id,name,description,category,command,common,content,is_deleted) "
            "VALUES "
            "(40,'windows_testing','controller','substrate',NULL,1,"
            "'sc vm test acquire --owner ...',0),"
            "(41,'remote_seats','old','fork',NULL,1,'stale',1),"
            "(99,'fork_windows_lab','local','fork',NULL,0,'bespoke body',0);"
        )
        migration = WINDOWS_RESEED.read_text() + RESEED.read_text()
        con.executescript(migration)
        con.executescript(migration)

        rows = {
            row[0]: row[1:]
            for row in con.execute(
                "SELECT name,description,category,command,common,content,is_deleted "
                "FROM skills"
            )
        }
        specs = _specs()
        for name in NEW_SKILLS:
            spec = specs[name]
            with self.subTest(skill=name):
                self.assertEqual(
                    rows[name],
                    (
                        spec["description"], spec["category"], spec["command"],
                        0, spec["content"], 0,
                    ),
                )
        self.assertEqual(rows["fork_windows_lab"][4], "bespoke body")
        self.assertEqual(
            con.execute("SELECT skill_id FROM skills WHERE name='remote_seats'")
            .fetchone()[0],
            41,
            "UPSERT keeps the row identity so grants survive",
        )

    def test_seed_and_reseed_agree_with_assets(self) -> None:
        specs = _specs()
        for migration, names in (
            (SEED, SEED_SKILLS),
            (WINDOWS_RESEED, ("windows_testing",)),
            (RESEED, RESEED_SKILLS),
        ):
            con = sqlite3.connect(":memory:")
            con.executescript(SKILL_SCHEMA + migration.read_text())
            for name in names:
                spec = specs[name]
                with self.subTest(migration=migration.name, skill=name):
                    row = con.execute(
                        "SELECT content, common FROM skills WHERE name=?", (name,)
                    ).fetchone()
                    self.assertEqual(row, (spec["content"], 0))
            con.close()


# Every code the runbook must carry. The runbook is the one full vocabulary;
# the skill keeps only the codes a shell acts on and points at the runbook for
# the rest, so a code the skill names and the runbook lacks is how a shell
# ends up guessing.
ADOPT_AND_TRANSFER_CODES = (
    "adopt_sandboxed", "adopt_guest_not_found", "adopt_ssh_timeout",
    "adopt_key_install_failed", "adopt_harden_failed", "adopt_host_key_changed",
    "adopt_provision_failed", "adopt_verify_failed", "adopt_config_invalid",
    "adopt_block_write_failed", "adopt_broker_failed", "adopt_baseline_failed",
    "push_failed", "pull_failed", "pull_source_invalid",
    "pull_destination_invalid", "push_source_invalid", "scp_unsupported",
    "bake_config_write_failed", "<operation>_timeout",
)


class ErrorVocabularyTests(unittest.TestCase):
    """Spec #232: the runbook and the shell-facing skill agree, and every code
    they name is one the engine actually emits."""

    def test_runbook_holds_every_code_and_the_skill_points_at_it(self) -> None:
        doc = _flat(REMOTE_SEATS_DOC.read_text())
        skill = _specs()["remote_seats"]["content"]
        for code in ADOPT_AND_TRANSFER_CODES:
            with self.subTest(code=code):
                self.assertIn(code, doc, "missing from docs/remote-seats.md")
        self.assertIn("`.super-coder/docs/remote-seats.md`", skill)
        errors = skill[skill.index("## Structured errors"):]
        named = set(re.findall(r"`([a-z<>]+(?:_[a-z<>]+)+)`", errors))
        self.assertGreaterEqual(len(named), 10)
        # Argument errors are the shell's to correct; host configuration is
        # reported.
        flat_errors = _flat(errors)
        self.assertLess(
            flat_errors.index("Argument errors are yours to correct"),
            flat_errors.index("Host-configuration errors are reported"),
        )
        for code in ("pull_source_invalid", "remote_name_invalid",
                     "snapshot_name_invalid"):
            self.assertLess(
                flat_errors.index(f"`{code}`"),
                flat_errors.index("Host-configuration errors are reported"),
            )
        # `vm_not_linked` reaches the runbook with the seat-fix change that
        # adds the code; until then the skill is allowed to name it first.
        for code in sorted(named - {"vm_not_linked"}):
            with self.subTest(skill_code=code):
                self.assertIn(f"`{code}`", doc, "skill names a code the runbook lacks")

    def test_every_documented_code_is_emitted_by_the_engine(self) -> None:
        sources = "\n".join(
            (ENGINE / "scripts" / name).read_text()
            for name in ("vm.py", "vm_adopt.py")
        )
        for code in ADOPT_AND_TRANSFER_CODES:
            if code == "<operation>_timeout":
                # Generated per verb, so it is a format string in the source.
                self.assertIn('f"{operation}_timeout"', sources)
                continue
            with self.subTest(code=code):
                self.assertIn(f'"{code}"', sources)

    def test_the_broker_resume_line_says_the_block_is_written(self) -> None:
        """A shell that reads `adopt_broker_failed` must not re-run adoption
        believing nothing was saved."""
        for body in (
            _flat(REMOTE_SEATS_DOC.read_text()),
            _flat(_specs()["remote_seats"]["content"]),
        ):
            self.assertIn("./sc vm-broker-up", body)
            self.assertRegex(body, r"block IS written")


class DocumentationTests(unittest.TestCase):
    def test_retired_docs_and_fork_import_copy_are_gone(self) -> None:
        for path in RETIRED_DOCS:
            with self.subTest(path=path.name):
                self.assertFalse(path.exists())

    def test_remote_seats_runbook_replaces_the_two_retired_docs(self) -> None:
        body = REMOTE_SEATS_DOC.read_text()
        for needed in (
            "/remote/<name>/status", "/remote/<name>/exec",
            "/remote/<name>/push", "/remote/<name>/pull",
            "./sc vm init", "./sc remote add", "./sc ts init",
            "known_hosts_path", "decision #353", "decision #355",
            "tailscale-broker.md", "decision #356",
        ):
            self.assertIn(needed, _flat(body))
        self.assertIsNone(
            re.search(r"forcecommand|windows-test-client|acquire", body, re.IGNORECASE)
        )

    def test_remote_seats_runbook_documents_two_command_adoption(self) -> None:
        """Spec #232: onboarding, routes, block fields, limits, error codes."""
        body = _flat(REMOTE_SEATS_DOC.read_text())
        for needed in (
            "./sc vm adopt", "bootstrap.ps1", "--bootstrap-url",
            # The engine pin lives in .sc-state, not under .super-coder:
            # callable_floor.read_engine_ref is the authority.
            "`.sc-state/engine.ref`", "`main`",
            "`/bake` `{name?}`", "`/pull` `{src, dest}`",
            "`/push` `{src, dest?}`", "`{snapshot?, running}`",
            "`/snapshot/create` `{name}`", "`/snapshot/delete` `{name}`",
            "`/validate/<check>` `{vm}`",
            "`workspace`", "`known_hosts_path`", "`ssh_port`", "`mcp_port`",
            "./sc vm-bake", "snapshot_live_unsupported",
            "remote_path_not_allowed", "adopt_guest_not_found",
            "adopt_ssh_timeout", "adopt_key_install_failed",
            "adopt_provision_failed", "adopt_verify_failed", "adopt_sandboxed",
            "booted, licensed Windows 10 or 11 guest",
            # Every flag `vm adopt` accepts, on the client-verb line.
            "--libvirt-uri", "--wait SECONDS", "--json",
            # The host floor push/pull depend on.
            "OpenSSH client 8.7 or newer",
        ):
            with self.subTest(needed=needed):
                self.assertIn(needed, body)
        self.assertNotIn("the engine installs nothing", body)
        # The one surviving mention is the retirement note on `vm init`.
        self.assertEqual(body.count("--transfer-dir"), 1)
        # `vm-bake` is the host-direct escape hatch, not a plain alias.
        self.assertIn("HOST-DIRECT", body)
        self.assertNotIn("stays as a dispatcher alias", body)

    def test_tailnet_runbook_describes_the_readonly_tier(self) -> None:
        body = TAILNET_DOC.read_text()
        for needed in (
            "readonly_hosts", "readonly_refused", "./sc ts status",
            "./sc ts exec", "./sc ts init", "READONLY_COMMANDS",
            "remote-seats.md", "decision #354",
        ):
            self.assertIn(needed, _flat(body))
        self.assertNotIn("windows-vm-broker.md", body)

    def test_public_readme_links_the_replacement_runbook(self) -> None:
        readme = README.read_text()
        self.assertIn(".super-coder/docs/remote-seats.md", readme)
        for name in NEW_SKILLS:
            self.assertIn(f"`{name}`", readme)
        self.assertNotIn("windows-test-vm.md", readme)
        self.assertNotIn("windows-vm-broker.md", readme)


class OnboardingTests(unittest.TestCase):
    def test_feature_hints_name_the_setup_commands(self) -> None:
        windows = "\n".join(feature.FEATURES["windows"]["link"])
        tailnet = "\n".join(feature.FEATURES["tailnet"]["link"])
        self.assertIn("./sc vm adopt", windows)
        self.assertIn("./sc vm init", windows)
        self.assertIn("./sc remote add", windows)
        self.assertNotIn("--transfer-dir", windows)
        self.assertIn("remote-seats.md", windows)
        self.assertIn("./sc ts init", tailnet)
        self.assertIn("--readonly-host", tailnet)
        self.assertNotIn("hand-fill", windows + tailnet)

    def test_vm_broker_onboarding_names_two_command_adoption(self) -> None:
        onboarding = services.SERVICES["vm"]["onboarding"]
        self.assertIn("./sc vm adopt --domain <domain> --ssh-user <account>",
                      onboarding)
        self.assertIn("remote-seats.md", onboarding)
        self.assertNotIn("--transfer-dir", onboarding)

    def test_vm_test_is_an_unknown_verb(self) -> None:
        completed = subprocess.run(
            [sys.executable, str(ENGINE / "scripts" / "vm.py"), "client", "test", "status"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("invalid choice: 'test'", completed.stderr)


if __name__ == "__main__":
    unittest.main()
