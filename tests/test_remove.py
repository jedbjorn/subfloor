"""Safety and end-to-end coverage for ``./sc remove``."""

from __future__ import annotations

import io
import json
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".super-coder" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import install
import launchd_services as launchd
import make_cleanup
import remove as remove_mod


def git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )


class RemoveFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "host-project"
        self.repo.mkdir()
        git(self.repo, "init", "-b", "main")
        git(self.repo, "config", "user.name", "Remove Test")
        git(self.repo, "config", "user.email", "remove@noreply.local")

        self.engine = self.repo / ".super-coder"
        (self.engine / "hooks").mkdir(parents=True)
        (self.engine / "scripts").mkdir()
        (self.engine / "engine.manifest").write_text("{}\n")
        (self.engine / "instance.json").write_text('{"installed_at":"2026-07-31"}\n')
        (self.repo / "sc").write_text("#!/bin/sh\nexit 0\n")
        (self.repo / "README.md").write_text("# keep me\n")
        (self.repo / "CLAUDE.md").write_text("generated\n")
        (self.repo / ".agents/skills/sample").mkdir(parents=True)
        (self.repo / ".agents/skills/sample/SKILL.md").write_text("generated\n")
        (self.repo / ".opencode/skills/sample").mkdir(parents=True)
        (self.repo / ".opencode/skills/sample/SKILL.md").write_text("generated\n")
        (self.repo / "docs_sc").mkdir()
        (self.repo / "docs_sc" / "generated.md").write_text("generated\n")
        (self.repo / "shared").mkdir()
        (self.repo / "shared" / "user-notes.txt").write_text("preserve\n")
        workflow = self.repo / ".github/workflows/subfloor-visual-qa.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_text(
            "# managed-by: subfloor — visual-qa shim v3\nname: visual qa\n"
        )

        state = self.repo / ".sc-state"
        state.mkdir()
        (state / "engine.ref").write_text("a" * 40 + "\n")
        (state / "content.sql").write_text("generated\n")
        (self.repo / ".gitignore").write_text("*.keep\n" + install._GITIGNORE_BLOCK)
        (self.repo / "Makefile").write_text(
            "test:\n\t@echo host\n" + make_cleanup.APPENDED_ALIASES_BLOCK
        )
        git(self.repo, "config", "core.hooksPath", str(self.engine / "hooks"))
        git(
            self.repo,
            "remote",
            "add",
            "super-coder",
            "https://github.com/jedbjorn/subfloor.git",
        )
        git(
            self.repo,
            "remote",
            "add",
            "mirror",
            "https://example.com/acme/project.git",
        )

        self.db = self.engine / "shell_db.db"
        self.writer = sqlite3.connect(self.db)
        self.writer.execute("PRAGMA journal_mode=WAL")
        self.writer.execute("PRAGMA wal_autocheckpoint=0")
        self.writer.execute("CREATE TABLE kept (value INTEGER)")
        self.writer.execute("INSERT INTO kept VALUES (42)")
        self.writer.commit()

        self.patchers = [
            mock.patch.object(remove_mod, "REPO_ROOT", self.repo),
            mock.patch.object(remove_mod, "ENGINE", self.engine),
            mock.patch.object(remove_mod, "STATE_DIR", state),
            mock.patch.object(
                remove_mod,
                "BACKUP_ROOT",
                state / "db_backups" / "removal",
            ),
            mock.patch.object(remove_mod, "validate_target", return_value=self.repo),
            mock.patch.object(remove_mod, "managed_worktrees", return_value=[]),
            mock.patch.object(remove_mod, "engine_drift", return_value=({}, [])),
            mock.patch.object(remove_mod, "quiesce_runtime"),
            mock.patch.object(
                remove_mod.sc_wrapper,
                "unregister_install",
                return_value="removed fixture registration",
            ),
        ]
        for patcher in self.patchers:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in reversed(self.patchers):
            patcher.stop()
        self.writer.close()
        self.tmp.cleanup()

    def removal_dir(self) -> Path:
        roots = list((self.repo / ".sc-state/db_backups/removal").iterdir())
        self.assertEqual(len(roots), 1)
        return roots[0]


class EndToEndRemoveTest(RemoveFixture):
    def test_verified_wal_backup_and_repo_cleanup(self) -> None:
        (self.repo / ".sc-worktrees").mkdir()
        backup_impl = remove_mod.db_backup.backup_database
        with (
            mock.patch.object(
                remove_mod.instance_state,
                "active_database_path",
                return_value=self.db,
            ) as resolve_database,
            mock.patch.object(
                remove_mod.db_backup,
                "backup_database",
                wraps=backup_impl,
            ) as backup_database,
        ):
            self.assertEqual(remove_mod.main(["--yes"]), 0)
        resolve_database.assert_called_once_with(self.engine)
        self.assertEqual(backup_database.call_args.args[0], self.db)

        destination = self.removal_dir()
        backup = next(destination.glob("shell_db.removal.*.db"))
        con = sqlite3.connect(backup)
        try:
            self.assertEqual(con.execute("SELECT value FROM kept").fetchall(), [(42,)])
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            con.close()

        manifest = json.loads((destination / "manifest.json").read_text())
        self.assertEqual(manifest["status"], "removed")
        self.assertEqual(manifest["database"]["integrity_check"], "ok")
        self.assertEqual(len(manifest["database"]["sha256"]), 64)
        self.assertEqual(manifest["engine_ref"], "a" * 40)
        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertEqual(
            stat.S_IMODE((destination / "manifest.json").stat().st_mode), 0o600
        )

        self.assertFalse(self.engine.exists())
        self.assertFalse((self.repo / "sc").exists())
        self.assertFalse((self.repo / "CLAUDE.md").exists())
        self.assertFalse((self.repo / ".agents/skills").exists())
        self.assertFalse((self.repo / ".opencode/skills").exists())
        self.assertFalse((self.repo / "docs_sc").exists())
        self.assertFalse(
            (self.repo / ".github/workflows/subfloor-visual-qa.yml").exists()
        )
        self.assertEqual((self.repo / "README.md").read_text(), "# keep me\n")
        self.assertEqual(
            (self.repo / "shared/user-notes.txt").read_text(), "preserve\n"
        )

        makefile = (self.repo / "Makefile").read_text()
        self.assertIn("echo host", makefile)
        self.assertNotIn("aliases.mk", makefile)
        gitignore = (self.repo / ".gitignore").read_text()
        self.assertEqual(
            gitignore,
            "*.keep\n"
            f"{remove_mod.BACKUP_IGNORE_COMMENT}\n"
            f"{remove_mod.BACKUP_IGNORE}\n",
        )

        hooks = subprocess.run(
            ["git", "config", "--get", "core.hooksPath"],
            cwd=self.repo,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(hooks.returncode, 0)
        self.assertNotIn("super-coder", git(self.repo, "remote").stdout.splitlines())
        self.assertIn("mirror", git(self.repo, "remote").stdout.splitlines())
        remove_mod.sc_wrapper.unregister_install.assert_called_once_with(self.repo)

    def test_removal_preserves_project_placeholder_and_removes_only_installer_scaffold(self):
        shared = self.repo / "shared"
        (shared / "user-notes.txt").unlink()
        keep = shared / ".gitkeep"
        for tracked in (False, True):
            with self.subTest(tracked=tracked):
                keep.write_text("project placeholder" if tracked else "")
                if tracked:
                    git(self.repo, "add", "-f", "shared/.gitkeep")
                    git(self.repo, "commit", "-m", "project placeholder")
                install.create_shared_scaffolds(self.repo)
                install.create_shared_scaffolds(self.repo)
                self.assertEqual(remove_mod.cleanup_shared_scaffolds(self.repo), ["shared/redlines"])
                self.assertEqual(keep.read_text(), "project placeholder" if tracked else "")
        self.assertEqual(git(self.repo, "diff", "--", "shared").stdout, "")

    def test_removal_preserves_legacy_and_modified_scaffold(self):
        shared = self.repo / "shared"
        (shared / "user-notes.txt").unlink()
        (shared / ".gitkeep").touch()
        self.assertEqual(remove_mod.cleanup_shared_scaffolds(self.repo), [])
        install.create_shared_scaffolds(self.repo)
        keep = shared / "redlines/.gitkeep"
        keep.write_text("project notes")
        self.assertEqual(remove_mod.cleanup_shared_scaffolds(self.repo), [])
        self.assertEqual(keep.read_text(), "project notes")

    def test_no_database_is_reported_truthfully(self) -> None:
        self.writer.close()
        self.writer = sqlite3.connect(":memory:")
        for suffix in ("", "-wal", "-shm"):
            (Path(str(self.db) + suffix)).unlink(missing_ok=True)

        self.assertEqual(remove_mod.main(["--yes"]), 0)
        manifest = json.loads((self.removal_dir() / "manifest.json").read_text())
        self.assertEqual(manifest["status"], "removed")
        self.assertIsNone(manifest["database"])

    def test_dry_run_changes_nothing(self) -> None:
        self.assertEqual(remove_mod.main(["--dry-run"]), 0)
        self.assertTrue(self.engine.exists())
        self.assertTrue((self.repo / "sc").exists())
        self.assertFalse((self.repo / ".sc-state/db_backups/removal").exists())
        remove_mod.quiesce_runtime.assert_not_called()


class RemoveSafetyGateTest(RemoveFixture):
    def test_malformed_sentinel_refuses_before_any_mutation(self) -> None:
        original = (
            "*.keep\n"
            f"{install._GITIGNORE_BEGIN}\n"
            "/.super-coder/\n"
        )
        (self.repo / ".gitignore").write_text(original)
        stderr = io.StringIO()

        with redirect_stderr(stderr):
            self.assertEqual(remove_mod.main(["--yes"]), 1)

        self.assertEqual((self.repo / ".gitignore").read_text(), original)
        self.assertFalse((self.repo / ".sc-state/db_backups").exists())
        remove_mod.quiesce_runtime.assert_not_called()
        self.assertEqual(
            stderr.getvalue(),
            "remove: malformed subfloor managed ignore sentinels: "
            "begin lines 2; end lines none; expected exactly one ordered pair\n",
        )

    def test_ambiguous_legacy_range_refuses_before_any_mutation(self) -> None:
        original = (
            f"{install._LEGACY_GITIGNORE_MARKER}\n"
            "/.super-coder/\n"
            "host-owned/\n"
            f"{install._LEGACY_GITIGNORE_TOPUP}\n"
            "/.agents/skills/\n"
        )
        (self.repo / ".gitignore").write_text(original)
        stderr = io.StringIO()

        with redirect_stderr(stderr):
            self.assertEqual(remove_mod.main(["--yes"]), 1)

        self.assertEqual((self.repo / ".gitignore").read_text(), original)
        self.assertFalse((self.repo / ".sc-state/db_backups").exists())
        remove_mod.quiesce_runtime.assert_not_called()
        self.assertEqual(
            stderr.getvalue(),
            "remove: ambiguous legacy subfloor ignore range: "
            "line 3: host-owned/\n",
        )

    def test_dirty_worktree_refuses_before_quiesce(self) -> None:
        worktree = self.repo / ".sc-worktrees/dev1"
        worktree.mkdir(parents=True)
        with (
            mock.patch.object(remove_mod, "managed_worktrees", return_value=[worktree]),
            mock.patch.object(remove_mod, "dirty_worktrees", return_value=[worktree]),
        ):
            self.assertEqual(remove_mod.main(["--yes"]), 1)
        self.assertTrue(self.engine.exists())
        remove_mod.quiesce_runtime.assert_not_called()

    def test_unwritable_backup_refuses_before_quiesce(self) -> None:
        with mock.patch.object(
            remove_mod,
            "new_backup_dir",
            side_effect=PermissionError("read-only fixture"),
        ):
            self.assertEqual(remove_mod.main(["--yes"]), 1)
        self.assertTrue(self.engine.exists())
        remove_mod.quiesce_runtime.assert_not_called()

    def test_runtime_shutdown_failure_keeps_live_installation(self) -> None:
        remove_mod.quiesce_runtime.side_effect = remove_mod.RemoveError(
            "runtime fixture stayed live"
        )
        self.assertEqual(remove_mod.main(["--yes"]), 1)
        self.assertTrue(self.engine.exists())
        self.assertTrue(self.db.exists())
        self.assertTrue((self.repo / "sc").exists())

    def test_backup_failure_after_shutdown_keeps_live_installation(self) -> None:
        with mock.patch.object(
            remove_mod,
            "backup_database",
            side_effect=sqlite3.OperationalError("backup fixture failed"),
        ):
            self.assertEqual(remove_mod.main(["--yes"]), 1)
        remove_mod.quiesce_runtime.assert_called_once_with(self.repo, container_check=True)
        self.assertTrue(self.engine.exists())
        self.assertTrue(self.db.exists())
        self.assertTrue((self.repo / "sc").exists())

    def test_cleanup_failure_marks_verified_backup_partial(self) -> None:
        with mock.patch.object(
            remove_mod,
            "remove_installation",
            side_effect=OSError("cleanup fixture failed"),
        ):
            self.assertEqual(remove_mod.main(["--yes"]), 1)
        manifest = json.loads((self.removal_dir() / "manifest.json").read_text())
        self.assertEqual(manifest["status"], "partial")
        self.assertIn("cleanup fixture failed", manifest["errors"])
        self.assertTrue(self.engine.exists())

    def test_symlink_is_unlinked_without_following_target(self) -> None:
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        (outside / "keep").write_text("safe\n")
        link = self.repo / "linked-generated"
        link.symlink_to(outside, target_is_directory=True)

        self.assertTrue(remove_mod._remove_path(link, self.repo))
        self.assertFalse(link.exists())
        self.assertEqual((outside / "keep").read_text(), "safe\n")


class DockerDaemonUnreachableTest(RemoveFixture):
    """Flag #801: a Docker CLI with no daemon behind it."""

    ENDPOINT = "ssh://operator@build-host.example"
    REASON = f"Cannot connect to the Docker daemon at {ENDPOINT}. Is the docker daemon running?"

    def setUp(self) -> None:
        super().setUp()
        real_which = remove_mod.shutil.which
        self.docker_present = True
        which = mock.patch.object(
            remove_mod.shutil, "which",
            side_effect=lambda name, *a, **k: (
                ("/fixture/bin/docker" if self.docker_present else None)
                if name == "docker" else real_which(name, *a, **k)
            ),
        )
        self.cleanup = mock.patch.object(
            remove_mod.sandbox_devkit, "cleanup_owned_resources",
            return_value=["docker volume fixture-volume"],
        )
        self.owned = self.cleanup.start()
        which.start()
        self.patchers += [self.cleanup, which]
        self.configure(runtime="host")

    def configure(self, **fields) -> None:
        """An install whose instance.json holds `fields` (plus installed_at)."""
        (self.engine / "instance.json").write_text(
            json.dumps({"installed_at": "2026-07-31", **fields}) + "\n"
        )

    def record_sandbox_launch(self) -> None:
        """What `./sc launch` on the sandbox runtime leaves in the checkout."""
        (self.repo / ".sc-state/local/runtime-flags").mkdir(parents=True)
        root = self.repo / ".sc-state/local/dev-kit/0123456789abcdef0123"
        root.mkdir(parents=True)
        (root / "status.json").write_text('{"selected_tag": "super-coder-base:fixture"}\n')

    def remove(self, *argv: str, daemon) -> tuple[int, str, str]:
        """Run remove with the daemon probe answering `daemon` (a reason or None)."""
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(remove_mod, "docker_daemon_problem", return_value=daemon) as probe,
            redirect_stdout(out), redirect_stderr(err),
        ):
            code = remove_mod.main(list(argv))
        self.probe = probe
        return code, out.getvalue(), err.getvalue()

    def manifest(self) -> dict:
        return json.loads((self.removal_dir() / "manifest.json").read_text())

    def assert_untouched(self) -> None:
        """Refused before anything was stopped, backed up or deleted."""
        remove_mod.quiesce_runtime.assert_not_called()
        self.owned.assert_not_called()
        self.assertTrue(self.engine.exists())
        self.assertTrue((self.repo / "sc").exists())
        self.assertFalse((self.repo / ".sc-state/db_backups").exists())

    # ── no sign of Docker use: removal goes on and says what it left out ──

    def test_install_that_never_used_docker_is_removed_and_reports_three_skipped_checks(self) -> None:
        checks = remove_mod.skipped_docker_checks(self.repo)  # named from the checkout, which removal deletes
        self.assertEqual(remove_mod.docker_use_evidence(self.repo), [])
        code, out, err = self.remove("--yes", daemon=self.REASON)

        self.assertEqual((code, err), (0, ""))
        self.assertEqual(len(checks), 3)
        self.assertIn("→ Docker checks NOT performed: the Docker daemon is not reachable", out)
        self.assertIn(self.REASON, out)
        for step, command in checks:
            self.assertIn(step, out)
            self.assertIn(command, out)
        self.assertIn("the check that no sc-host-project or sc-pg-host-project container remains", out)
        self.assertIn("docker ps -a --format '{{.Names}}' | grep -x -e sc-host-project -e sc-pg-host-project", out)
        remove_mod.quiesce_runtime.assert_called_once_with(self.repo, container_check=False)
        self.owned.assert_not_called()
        manifest = self.manifest()
        self.assertEqual(manifest["status"], "removed")
        self.assertEqual(len(manifest["skipped"]), 3)
        for (step, command), entry in zip(checks, manifest["skipped"], strict=True):
            self.assertIn(step, entry)
            self.assertIn(command, entry)
        self.assertFalse([item for item in manifest["removed"] if item.startswith("docker ")])
        self.assertEqual(manifest["database"]["integrity_check"], "ok")
        self.assertFalse(self.engine.exists())
        self.assertFalse((self.repo / "sc").exists())

    def test_manifest_does_not_record_the_docker_endpoint(self) -> None:
        self.assertEqual(self.remove("--yes", daemon=self.REASON)[0], 0)
        text = (self.removal_dir() / "manifest.json").read_text()
        self.assertNotIn(self.ENDPOINT, text)
        self.assertNotIn("operator@", text)
        self.assertIn("the Docker daemon did not answer", text)

    def test_reachable_daemon_is_checked_and_cleaned_up_as_before(self) -> None:
        code, out, _err = self.remove("--yes", daemon=None)

        self.assertEqual(code, 0)
        remove_mod.quiesce_runtime.assert_called_once_with(self.repo, container_check=True)
        self.owned.assert_called_once_with(self.engine, runner=subprocess.run)
        self.assertNotIn("NOT performed", out)
        self.assertNotIn("  docker     :", out)
        manifest = self.manifest()
        self.assertIn("docker volume fixture-volume", manifest["removed"])
        self.assertEqual(manifest["skipped"], [])

    def test_no_docker_cli_is_unchanged(self) -> None:
        self.docker_present = False
        out = io.StringIO()
        with (
            mock.patch.object(remove_mod.subprocess, "run", wraps=subprocess.run) as run,
            redirect_stdout(out),
        ):
            self.assertEqual(remove_mod.main(["--yes"]), 0)

        self.assertFalse([call for call in run.call_args_list if "docker" in str(call.args[0][0])])
        self.owned.assert_not_called()
        self.assertNotIn("docker", out.getvalue().replace("install-owned", "").lower())
        manifest = self.manifest()
        self.assertEqual((manifest["status"], manifest["skipped"]), ("removed", []))

    # ── any sign of Docker use: refused, before anything is touched ──

    def test_sandbox_launch_then_runtime_flipped_to_host_is_refused(self) -> None:
        # The reviewer's scenario: launched on the sandbox, `./sc runtime host`
        # without the sandbox-mode `./sc down`, daemon stopped. The container
        # is still there and would come back against a checkout with no engine.
        self.configure(runtime="host")
        self.record_sandbox_launch()
        code, out, err = self.remove("--yes", daemon=self.REASON)

        self.assertEqual(code, 1)
        self.assertIn("  docker     : removal will be refused: the Docker daemon is not reachable", out)
        self.assertIn("remove: the Docker daemon is not reachable", err)
        self.assertIn("a sandbox image step has run (.sc-state/local/runtime-flags)", err)
        self.assertIn("sandbox image or provisioning records exist (.sc-state/local/dev-kit)", err)
        self.assertIn("Start Docker, then retry.", err)
        self.assertNotIn("NOT performed", out)
        self.assert_untouched()

    def test_each_kind_of_docker_evidence_refuses_removal(self) -> None:
        def records() -> None:
            (self.repo / ".sc-state/local/dev-kit/0123456789abcdef0123").mkdir(parents=True)

        cases = {
            "the sandbox runtime is selected": lambda: self.configure(runtime="sandbox"),
            "the sandbox runtime is selected ": lambda: self.configure(),  # an absent key means sandbox
            "a Postgres sidecar is configured": lambda: self.configure(runtime="host", pg={}),
            "a sandbox memory limit is configured": lambda: self.configure(
                runtime="host", sandbox_resources={"memory": "8g"}),
            "a Docker state owner is bound": lambda: self.configure(
                runtime="host", darwin_owner_managed=True),
            # What a --no-build launch of an undeclared fork leaves: one empty directory.
            "a sandbox image step has run": lambda: (
                self.repo / ".sc-state/local/runtime-flags").mkdir(parents=True),
            "sandbox image or provisioning records exist": records,
            "a shell has entered the sandbox": lambda: (
                self.engine / "run/enter-leases").mkdir(parents=True),
        }
        for expected, arrange in cases.items():
            with self.subTest(evidence=expected.strip()):
                self.configure(runtime="host")
                shutil.rmtree(self.repo / ".sc-state/local", ignore_errors=True)
                shutil.rmtree(self.engine / "run", ignore_errors=True)
                arrange()
                code, _out, err = self.remove("--yes", daemon=self.REASON)
                self.assertEqual(code, 1)
                self.assertIn(expected.strip(), err)
                self.assert_untouched()

    def test_what_a_host_runtime_install_keeps_is_not_evidence(self) -> None:
        # The host runtime writes these too; none of them shows Docker use.
        local = self.repo / ".sc-state/local"
        (local / "devkit-logs/test").mkdir(parents=True)
        (local / "runtime-flags.token").write_text("fixture\n")
        (self.engine / "run").mkdir(exist_ok=True)
        (self.engine / "run/server.log").write_text("fixture\n")
        self.assertEqual(remove_mod.docker_use_evidence(self.repo), [])

    def test_doubt_counts_as_evidence(self) -> None:
        (self.engine / "instance.json").write_text("{not json")
        self.assertEqual(
            remove_mod.docker_use_evidence(self.repo),
            ["instance.json cannot be read, so its runtime is unknown"],
        )
        self.configure(runtime="host")
        records = self.repo / ".sc-state/local/dev-kit"
        records.parent.mkdir(parents=True)
        records.symlink_to(Path(self.tmp.name) / "elsewhere")  # dangling
        self.assertEqual(len(remove_mod.docker_use_evidence(self.repo)), 1)

    def test_sandbox_runtime_is_refused_before_anything_is_stopped(self) -> None:
        self.configure(runtime="sandbox")
        code, out, err = self.remove("--yes", daemon=self.REASON)

        self.assertEqual(code, 1)
        self.assertIn("  docker     : removal will be refused", out)
        self.assertIn("the sandbox runtime is selected", err)
        self.assert_untouched()

    # ── the plan ──

    def test_dry_run_says_what_the_real_run_will_do(self) -> None:
        _code, skipped_plan, _err = self.remove("--dry-run", daemon=self.REASON)
        self.assertIn("dry-run: no services stopped and no files changed", skipped_plan)
        self.assertIn("  docker     : Docker checks NOT performed", skipped_plan)
        self.assertIn(self.REASON, skipped_plan)
        for step, command in remove_mod.skipped_docker_checks(self.repo):
            self.assertIn(step, skipped_plan)
            self.assertIn(command, skipped_plan)

        self.record_sandbox_launch()
        code, refused_plan, err = self.remove("--dry-run", daemon=self.REASON)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("  docker     : removal will be refused: the Docker daemon is not reachable", refused_plan)
        self.assertIn("a sandbox image step has run", refused_plan)
        self.assertIn("Start Docker, then retry.", refused_plan)
        self.assertNotIn("NOT performed", refused_plan)

        _code, quiet_plan, _err = self.remove("--dry-run", daemon=None)
        self.assertNotIn("  docker     :", quiet_plan)
        self.assert_untouched()

    # ── the pieces ──

    def test_probe_reads_one_line_from_the_docker_cli(self) -> None:
        def docker(returncode, stdout="", stderr=""):
            return mock.patch.object(
                remove_mod.subprocess, "run",
                return_value=subprocess.CompletedProcess([], returncode, stdout, stderr),
            )

        with docker(0, "29.10.1\n") as run:
            self.assertIsNone(remove_mod.docker_daemon_problem(self.repo))
        self.assertEqual(
            run.call_args.args[0],
            ["/fixture/bin/docker", "version", "--format", "{{.Server.Version}}"],
        )
        self.assertEqual(run.call_args.kwargs["timeout"], remove_mod.DOCKER_PROBE_SECONDS)
        with docker(1, "", f"{self.REASON}\nmore detail\n"):
            self.assertEqual(remove_mod.docker_daemon_problem(self.repo), self.REASON)
        with docker(1):
            self.assertEqual(remove_mod.docker_daemon_problem(self.repo), "docker version exited 1")
        with mock.patch.object(
            remove_mod.subprocess, "run", side_effect=subprocess.TimeoutExpired("docker", 20),
        ):
            self.assertIn("did not answer within 20 seconds", remove_mod.docker_daemon_problem(self.repo))
        self.docker_present = False
        with docker(1) as run:
            self.assertIsNone(remove_mod.docker_daemon_problem(self.repo))
        run.assert_not_called()


class ContainerCheckTest(unittest.TestCase):
    """quiesce_runtime never passes over its container check in silence."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / "host-project"
        (self.repo / ".super-coder/scripts").mkdir(parents=True)

    def quiesce(self, listing: subprocess.CompletedProcess, **kwargs) -> list[list[str]]:
        calls: list[list[str]] = []

        def run(*args, cwd, check=False):
            calls.append(list(args))
            if args[1:3] == ("ps", "-a"):
                return listing
            return subprocess.CompletedProcess(args, 0 if args[-1] == "down" else 1, "", "")

        with (
            mock.patch.object(remove_mod.shutil, "which", return_value="/fixture/bin/docker"),
            mock.patch.object(remove_mod, "_run", side_effect=run),
            mock.patch.object(remove_mod, "stop_running_jobs"),
            mock.patch.object(remove_mod.sys, "platform", "linux"),
        ):
            remove_mod.quiesce_runtime(self.repo, **kwargs)
        return calls

    def test_a_failed_container_listing_is_a_refusal(self) -> None:
        down = subprocess.CompletedProcess([], 1, "", "Cannot connect to the Docker daemon\nmore\n")
        with self.assertRaisesRegex(
            remove_mod.RemoveError,
            r"cannot list Docker containers to prove the runtime is stopped: "
            r"Cannot connect to the Docker daemon\. Start Docker, then retry",
        ):
            self.quiesce(down)

    def test_a_remaining_container_is_still_refused(self) -> None:
        listed = subprocess.CompletedProcess([], 0, "other\nsc-host-project\n", "")
        with self.assertRaisesRegex(remove_mod.RemoveError, "left container.*sc-host-project"):
            self.quiesce(listed)

    def test_the_decided_skip_does_not_ask_docker_at_all(self) -> None:
        down = subprocess.CompletedProcess([], 1, "", "Cannot connect to the Docker daemon\n")
        calls = self.quiesce(down, container_check=False)
        self.assertFalse([call for call in calls if call[1:3] == ["ps", "-a"]])


class ManagedMacProviderDownTest(RemoveFixture):
    """A Mac install that owns a Docker state volume needs its provider to be removed."""

    DOWN = "Docker context failed: context \"fixture\": cannot connect to the provider socket"

    def setUp(self) -> None:
        super().setUp()
        import state_switch

        binding = state_switch.DockerBinding(
            context="fixture", endpoint="unix:///fixture/docker.sock", daemon="daemon-id",
            volume="subfloor-state-" + "c" * 32, image="sha256:" + "d" * 64,
        )
        # Selected the sandbox once, switched back to the host runtime since:
        # the volume and its binding are still this install's.
        self.record = state_switch.SwitchReceipt(
            instance_id="c" * 32, transfer="t" * 32, source="docker", destination="native",
            phase="ready", binding=binding, manifest=None,
        )
        control = mock.Mock(root=Path(self.tmp.name) / "state-switch")
        (self.engine / "instance.json").write_text(
            json.dumps({"installed_at": "2026-07-31", "runtime": "host", "instance_id": "c" * 32}) + "\n"
        )
        managed = mock.patch.object(
            remove_mod, "inspect_mac_removal", return_value=(control, self.record)
        )
        self.owner = mock.patch.object(
            remove_mod, "backup_and_remove_mac_owner",
            side_effect=remove_mod.RemoveError("fixture stops after the provider gate"),
        )
        self.skip_probe = mock.patch.object(remove_mod, "docker_daemon_problem")
        native = mock.patch.object(
            remove_mod.instance_state, "_bound_private_state",
            return_value=mock.Mock(
                instance_id="c" * 32, database=Path(self.tmp.name) / "private" / "shell_db.db",
            ),
        )
        native.start()
        self.patchers.append(native)
        managed.start()
        self.archive_and_remove = self.owner.start()
        self.unbound_probe = self.skip_probe.start()
        self.patchers += [managed, self.owner, self.skip_probe]

    def remove(self, *argv: str, provider) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(remove_mod, "mac_provider_problem", return_value=provider) as probe,
            mock.patch.object(remove_mod, "new_backup_dir", return_value=Path(self.tmp.name) / "backup"),
            redirect_stdout(out), redirect_stderr(err),
        ):
            code = remove_mod.main(list(argv))
        probe.assert_called_once_with(self.engine, self.record)
        return code, out.getvalue(), err.getvalue()

    def test_real_run_refuses_before_anything_is_stopped(self) -> None:
        code, out, err = self.remove("--yes", provider=self.DOWN)

        self.assertEqual(code, 1)
        self.assertIn("  docker     : removal will be refused: the Docker provider bound to this install", out)
        self.assertIn("remove: the Docker provider bound to this install is not reachable", err)
        self.assertIn("docker --context fixture info", err)
        self.assertIn(self.record.binding.volume, err)
        remove_mod.quiesce_runtime.assert_not_called()
        self.archive_and_remove.assert_not_called()
        self.assertTrue(self.engine.exists())
        self.assertFalse((self.repo / ".sc-state/db_backups").exists())

    def test_host_runtime_selection_does_not_make_the_volume_skippable(self) -> None:
        # The install is on the host runtime, and the unbound-install skip is
        # never consulted: its Docker state volume is data, not a cache.
        code, out, _err = self.remove("--yes", provider=self.DOWN)

        self.assertEqual(code, 1)
        self.assertNotIn("NOT performed", out)
        self.unbound_probe.assert_not_called()

    def test_dry_run_says_removal_will_be_refused(self) -> None:
        code, out, err = self.remove("--dry-run", provider=self.DOWN)

        self.assertEqual((code, err), (0, ""))
        self.assertIn("  docker     : removal will be refused: the Docker provider bound to this install", out)
        self.assertIn("Start that provider, check `docker --context fixture info`, then retry.", out)
        self.assertIn("dry-run: no services stopped and no files changed", out)
        remove_mod.quiesce_runtime.assert_not_called()

    def test_a_reachable_provider_goes_on_to_the_archive_and_volume_removal(self) -> None:
        code, out, err = self.remove("--yes", provider=None)

        self.assertEqual(code, 1)  # the fixture's own stop, after the gate
        self.assertIn("fixture stops after the provider gate", err)
        self.assertNotIn("  docker     :", out)
        remove_mod.quiesce_runtime.assert_called_once_with(self.repo, mac_phase="ready")
        self.archive_and_remove.assert_called_once()

    def test_probe_asks_the_bound_daemon_and_reports_one_line(self) -> None:
        import darwin_docker_state

        failure = remove_mod.state_relocation.RelocationError("Docker info failed: cannot connect\nsecond line")
        with mock.patch.object(
            darwin_docker_state.DockerOwner, "validate_backend", side_effect=failure,
        ) as validate:
            self.assertEqual(
                remove_mod.mac_provider_problem(self.engine, self.record),
                "Docker info failed: cannot connect",
            )
        validate.assert_called_once_with(require_image=False)
        with mock.patch.object(
            darwin_docker_state.DockerOwner, "validate_backend",
            side_effect=subprocess.TimeoutExpired("docker", 20),
        ):
            self.assertIn("timed out", remove_mod.mac_provider_problem(self.engine, self.record))
        with mock.patch.object(darwin_docker_state.DockerOwner, "validate_backend"):
            self.assertIsNone(remove_mod.mac_provider_problem(self.engine, self.record))


class TargetValidationTest(unittest.TestCase):
    def test_source_repo_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw) / "source"
            repo.mkdir()
            git(repo, "init", "-b", "main")
            git(
                repo,
                "remote",
                "add",
                "origin",
                "https://github.com/jedbjorn/subfloor.git",
            )
            with self.assertRaises(remove_mod.RemoveError):
                remove_mod.validate_target(repo)

    def test_linked_worktree_marker_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw) / "linked"
            repo.mkdir()
            (repo / ".git").write_text("gitdir: elsewhere\n")
            with self.assertRaises(remove_mod.RemoveError):
                remove_mod.validate_target(repo)


class RuntimeQuiescenceTest(unittest.TestCase):
    def test_loaded_broker_with_missing_plist_blocks_removal(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw).resolve()
            down = subprocess.CompletedProcess(["sc", "down"], 0, "", "")
            with (
                mock.patch.object(remove_mod.sys, "platform", "darwin"),
                mock.patch.object(remove_mod, "stop_running_jobs"),
                mock.patch.object(remove_mod, "_run", return_value=down),
                mock.patch.object(remove_mod.shutil, "which", return_value=None),
                mock.patch.object(launchd, "ROOT", repo),
                mock.patch.object(launchd, "ENGINE", repo / ".super-coder"),
                mock.patch.object(launchd, "persistent_path", lambda kind: repo / f"{kind}.plist"),
            ):
                broker = launchd.Job("ts-broker")
                loaded = subprocess.CompletedProcess(
                    [], 0, f"\tpath = {broker.persistent}\n\tpid = 999\n", ""
                )
                with (
                    mock.patch.object(launchd, "command", return_value=loaded) as launchctl,
                    self.assertRaisesRegex(remove_mod.RemoveError, "Restore the original plist"),
                ):
                    remove_mod.quiesce_runtime(repo)

                launchctl.assert_called_once_with(launchd.LAUNCHCTL, "print", broker.target)

    def test_quiescence_stops_only_owned_repo_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            repo = root / "repo"
            repo.mkdir()
            external = root / "home" / ".user-state" / "sessions" / "keep.json"
            external.parent.mkdir(parents=True)
            external.write_bytes(b'{"owned":"user"}\n')
            results = [
                subprocess.CompletedProcess(["sc", "down"], 0, "stopped\n", ""),
                subprocess.CompletedProcess(["ports.py", "port"], 0, "8837\n", ""),
            ]
            with (
                mock.patch.dict(remove_mod.os.environ, {"HOME": str(root / "home")}),
                mock.patch.object(remove_mod, "stop_running_jobs"),
                mock.patch.object(remove_mod, "_run", side_effect=results) as run,
                mock.patch.object(remove_mod.shutil, "which", return_value=None),
                mock.patch.object(
                    remove_mod.socket,
                    "create_connection",
                    side_effect=ConnectionRefusedError,
                ),
            ):
                remove_mod.quiesce_runtime(repo)

            self.assertEqual(external.read_bytes(), b'{"owned":"user"}\n')

        self.assertEqual(run.call_args_list[0].args, (str(repo / "sc"), "down"))
        self.assertEqual(len(run.call_args_list), 2)

    def test_foreground_listener_blocks_removal_after_down(self) -> None:
        repo = Path("/tmp/remove-runtime-fixture")
        results = [
            subprocess.CompletedProcess(["sc", "down"], 0, "stopped\n", ""),
            subprocess.CompletedProcess(["ports.py", "port"], 0, "8837\n", ""),
        ]
        connection = mock.Mock()
        with (
            mock.patch.object(remove_mod, "stop_running_jobs"),
            mock.patch.object(remove_mod, "_run", side_effect=results),
            mock.patch.object(remove_mod.shutil, "which", return_value=None),
            mock.patch.object(
                remove_mod.socket, "create_connection", return_value=connection
            ),
            self.assertRaises(remove_mod.RemoveError),
        ):
            remove_mod.quiesce_runtime(repo)
        connection.close.assert_called_once_with()

    def test_no_docker_host_without_pg_can_prove_quiescence_by_listener(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw)
            engine = repo / ".super-coder"
            engine.mkdir()
            (engine / "instance.json").write_text("{}\n")
            results = [
                subprocess.CompletedProcess(["sc", "down"], 1, "", "no docker"),
                subprocess.CompletedProcess(["ports.py", "port"], 0, "8837\n", ""),
            ]
            with (
                mock.patch.object(remove_mod, "stop_running_jobs"),
                mock.patch.object(remove_mod, "_run", side_effect=results),
                mock.patch.object(remove_mod.shutil, "which", return_value=None),
                mock.patch.object(
                    remove_mod.socket,
                    "create_connection",
                    side_effect=ConnectionRefusedError,
                ),
            ):
                remove_mod.quiesce_runtime(repo)

    def test_no_docker_host_with_pg_stays_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw)
            engine = repo / ".super-coder"
            engine.mkdir()
            (engine / "instance.json").write_text('{"pg": {}}\n')
            result = subprocess.CompletedProcess(["sc", "down"], 1, "", "no docker")
            with (
                mock.patch.object(remove_mod, "stop_running_jobs"),
                mock.patch.object(remove_mod, "_run", return_value=result),
                mock.patch.object(remove_mod.shutil, "which", return_value=None),
                self.assertRaises(remove_mod.RemoveError),
            ):
                remove_mod.quiesce_runtime(repo)


class GitignoreLifecycleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.gitignore = self.repo / ".gitignore"

    def test_removal_preserves_host_duplicate_outside_managed_range(self) -> None:
        before = "/.super-coder/\n# host prefix\n"
        after = "# host suffix\n/.agents/skills/\n"
        self.gitignore.write_text(before + install._GITIGNORE_BLOCK + after)

        self.assertTrue(remove_mod.cleanup_gitignore(self.repo))

        self.assertEqual(
            self.gitignore.read_text(),
            before
            + after
            + remove_mod.BACKUP_IGNORE_COMMENT
            + "\n"
            + remove_mod.BACKUP_IGNORE
            + "\n",
        )

    def test_install_remove_repetition_converges_without_debris(self) -> None:
        expected_removed = (
            "host-prefix/\n"
            f"{remove_mod.BACKUP_IGNORE_COMMENT}\n"
            f"{remove_mod.BACKUP_IGNORE}\n"
        )
        self.gitignore.write_text("host-prefix/\n")

        for _ in range(2):
            self.assertTrue(install.ensure_gitignore(self.repo))
            installed = self.gitignore.read_text()
            self.assertEqual(installed.count(install._GITIGNORE_BEGIN), 1)
            self.assertEqual(installed.count(install._GITIGNORE_END), 1)
            self.assertTrue(remove_mod.cleanup_gitignore(self.repo))
            self.assertEqual(self.gitignore.read_text(), expected_removed)

        removed = self.gitignore.read_text()
        self.assertNotIn(install._LEGACY_GITIGNORE_MARKER, removed)
        self.assertNotIn(install._LEGACY_GITIGNORE_TOPUP, removed)
        self.assertNotIn(install._GITIGNORE_BEGIN, removed)
        self.assertEqual(removed.count(remove_mod.BACKUP_IGNORE), 1)

class WiringTest(unittest.TestCase):
    def test_dispatcher_verbs_are_public_and_make_alias_is_retired(self) -> None:
        dispatcher = (ROOT / ".super-coder" / "scripts" / "dispatch.sh").read_text()
        self.assertIn('remove)       if sc_help_form "$@"; then', dispatcher)
        self.assertIn('exec "$PY" "$S/remove.py" "$@"', dispatcher)
        self.assertIn('exec "$PY" "$S/shell_alias.py" "$@" ;;', dispatcher)
        self.assertIn('make-cleanup) sc_help_form "$@" || sc_refuse_linked make-cleanup "$ROOT/Makefile"', dispatcher)
        self.assertIn('exec "$PY" "$S/make_cleanup.py" "$@" ;;', dispatcher)
        self.assertFalse((ROOT / ".super-coder/aliases.mk").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
