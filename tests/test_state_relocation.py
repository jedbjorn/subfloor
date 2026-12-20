"""Relocation lifecycle, recovery, exclusion, and selector coverage."""
from __future__ import annotations

import contextlib
import io
import json
import multiprocessing
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".super-coder" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import install
import instance_state
import migrate
import rebuild
import rollback
import snapshot
import state_relocation
import update
sys.path.insert(0, str(ROOT / ".super-coder" / "api"))
import server


def _hold_open(path: str, ready, release) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        ready.set()
        release.wait(timeout=10)
    finally:
        os.close(descriptor)


class RelocationFixture(unittest.TestCase):
    def setUp(self) -> None:
        # The suite often runs inside a sandbox; these tests model the host.
        environ = mock.patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        os.environ.pop("SC_SANDBOX", None)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.repo = self.base / "repo"
        self.engine = self.repo / ".super-coder"
        self.engine.mkdir(parents=True)
        self.config = self.engine / "instance.json"
        self.state_home = self.base / "state"
        self.instance_id = "a" * 32
        self.state = instance_state.resolve(
            instance_config=self.config,
            state_home=self.state_home,
            id_factory=lambda: self.instance_id,
        )
        self.legacy = self.engine / "shell_db.db"

    def create_database(self, path: Path | None = None, value: str = "kept") -> Path:
        target = path or self.legacy
        target.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(target)
        try:
            connection.execute("CREATE TABLE schema_migrations (filename TEXT)")
            connection.execute(
                "INSERT INTO schema_migrations VALUES ('0001_fixture.sql')"
            )
            connection.execute("CREATE TABLE payload (value TEXT)")
            connection.execute("INSERT INTO payload VALUES (?)", (value,))
            connection.execute("PRAGMA user_version=7")
            connection.commit()
        finally:
            connection.close()
        return target

    def relocate(self, **kwargs):
        return state_relocation.relocate_legacy_state(
            self.engine,
            state=self.state,
            proc_root=self.base / "empty-proc",
            **kwargs,
        )


class UpdateRestorePointTests(RelocationFixture):
    def setUp(self):
        super().setUp()
        os.environ["XDG_STATE_HOME"] = str(self.state_home)
        os.environ.pop("SC_DB_BACKUP_DIR", None)
        self.enterContext(mock.patch.multiple(
            update, ENGINE=self.engine, REPO_ROOT=self.repo, DB_PATH=self.legacy,
            stop_docker_review_server=mock.Mock(return_value=None),
            stop_pm2_review_server=mock.Mock(return_value=None),
            stop_host_review_server=mock.Mock(return_value=None),
            restart_review_servers=mock.Mock(),
        ))
        self.enterContext(mock.patch.multiple(
            rebuild, REPO_ROOT=self.repo, DB_PATH=self.legacy, SNAPSHOT=self.state.snapshot
        ))
        self.enterContext(mock.patch.multiple(
            snapshot, DB_PATH=self.legacy, OUT_PATH=self.state.snapshot
        ))
        self.enterContext(mock.patch.object(rollback, "REPO_ROOT", self.repo))
        self.enterContext(mock.patch.object(state_relocation, "refuse_live_database_owners"))
        self.migrate = self.enterContext(mock.patch.object(migrate, "migrate"))
        self.backup = self.enterContext(mock.patch.object(
            rebuild, "backup_existing", wraps=rebuild.backup_existing
        ))

    def assert_cutover(self, *, ordinary_backup: bool):
        update.migrate_with_service_cutover()
        self.migrate.assert_called_once_with(str(self.state.database), backup=False)
        self.assertFalse(self.legacy.exists())
        restore = rollback.latest_db_restore_point()
        self.assertIsNotNone(restore)
        with contextlib.closing(sqlite3.connect(restore.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("SELECT value FROM payload").fetchone(), ("current",))
        if ordinary_backup:
            self.backup.assert_called_once_with(prefix="preupdate")
        else:
            self.backup.assert_not_called()
            self.assertEqual(list(self.state.backups.glob("shell_db.preupdate.*.db")), [restore])

    def test_fresh_relocation_supplies_the_only_backup(self):
        self.create_database(value="current")
        self.assert_cutover(ordinary_backup=False)

    def test_regular_private_update_takes_one_backup(self):
        self.create_database(self.state.database, "current")
        self.assert_cutover(ordinary_backup=True)

    def advance_private(self):
        with contextlib.closing(sqlite3.connect(self.state.database)) as db, db:
            db.execute("UPDATE payload SET value='current'")

    def test_private_receipt_without_stray_needs_a_new_backup(self):
        self.create_database(value="old")
        self.relocate()
        self.advance_private()
        self.assert_cutover(ordinary_backup=True)

    def test_discarding_blank_stray_needs_a_new_backup(self):
        self.create_database(value="old")
        self.relocate()
        self.advance_private()
        sqlite3.connect(self.legacy).close()
        self.assert_cutover(ordinary_backup=True)

    def test_retry_after_auxiliary_failure_needs_a_new_backup(self):
        self.create_database(value="old")
        with mock.patch.object(
            state_relocation, "_relocate_auxiliary_state", side_effect=OSError("interrupted")
        ), self.assertRaisesRegex(OSError, "interrupted"):
            self.relocate()
        self.assertTrue(self.legacy.exists())
        self.advance_private()
        self.assert_cutover(ordinary_backup=True)

    def test_conflicting_stray_stops_before_backup_and_migration(self):
        self.create_database(value="old")
        self.relocate()
        self.advance_private()
        self.create_database(value="unrelated")
        with self.assertRaisesRegex(SystemExit, "conflicting complete"):
            update.migrate_with_service_cutover()
        self.assertTrue(self.legacy.exists())
        self.backup.assert_not_called()
        self.migrate.assert_not_called()

    def interrupt_publication(self):
        self.create_database(value="current")
        with self.assertRaisesRegex(state_relocation.RelocationError, "after relocation receipt"):
            self.relocate(failpoint="after_receipt")
        return Path(json.loads(self.state.relocation_receipt.read_text())["backup"])

    def test_publishing_recovery_can_import_update(self):
        self.interrupt_publication()
        for name in ("scripts", "render"):
            shutil.copytree(ROOT / ".super-coder" / name, self.engine / name)
        result = subprocess.run(
            [sys.executable, "-c", "import update"], cwd=self.engine / "scripts",
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_publishing_reuses_verified_backup_even_without_legacy(self):
        self.interrupt_publication()
        self.legacy.unlink()
        self.assert_cutover(ordinary_backup=False)

    def test_publishing_reuses_verified_backup_with_legacy(self):
        self.interrupt_publication()
        self.assert_cutover(ordinary_backup=False)

    def test_publishing_with_missing_backup_takes_a_new_one(self):
        self.interrupt_publication().unlink()
        self.assert_cutover(ordinary_backup=True)

    def test_publishing_with_stale_backup_takes_a_new_one(self):
        backup = self.interrupt_publication()
        with contextlib.closing(sqlite3.connect(backup)) as db, db:
            db.execute("UPDATE payload SET value='old'")
        self.assert_cutover(ordinary_backup=True)

    def test_publishing_with_corrupt_backup_takes_a_new_one(self):
        self.interrupt_publication().write_bytes(b"corrupt")
        self.assert_cutover(ordinary_backup=True)

    def test_publishing_backup_superseded_in_rollback_selection(self):
        os.utime(self.interrupt_publication(), ns=(1, 1))
        stale = self.create_database(self.state.backups / "shell_db.preupdate.other.db", "old")
        os.utime(stale, ns=(2, 2))
        self.assert_cutover(ordinary_backup=True)

    def test_preupdate_retention_keeps_current_backup_after_clock_rollback(self):
        self.create_database(self.state.database, "current")
        old = [
            self.state.backups / f"shell_db.preupdate.20990101_0123{i:02d}.db"
            for i in range(rebuild.KEEP_BACKUPS)
        ]
        for path in reversed(old):
            self.create_database(path, "old")
            os.utime(path, (10, 10))
            rebuild.db_backup_mod.register_backup(
                rebuild.managed_history.OwnedCopy.attest(path), self.state.database
            )

        self.assert_cutover(ordinary_backup=True)
        retained = set(self.state.backups.glob("shell_db.preupdate.*.db"))
        self.assertEqual(len(retained), rebuild.KEEP_BACKUPS)
        self.assertEqual(set(old) - retained, {old[0]})

    def test_shadowed_new_backup_refuses_before_migration(self):
        self.create_database(self.state.database, "current")
        stale = self.create_database(self.state.backups / "shell_db.preupdate.old.db", "old")
        future = stale.stat().st_mtime + 3600
        os.utime(stale, (future, future))
        self.assertEqual(rollback.latest_db_restore_point(), stale)
        with self.assertRaisesRegex(SystemExit, "rollback would not select") as refused:
            update.migrate_with_service_cutover()
        self.migrate.assert_not_called()
        update.restart_review_servers.assert_not_called()
        self.assertEqual(rollback.latest_db_restore_point(), stale)
        (new,) = set(self.state.backups.glob("shell_db.preupdate.*.db")) - {stale}
        for path, expected in ((stale, "old"), (new, "current")):
            with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                self.assertEqual(db.execute("SELECT value FROM payload").fetchone(), (expected,))
        message = str(refused.exception)
        self.assertNotIn("./sc rollback", message)
        self.assertIn(f"new backup: {new}", message)
        self.assertIn(f"selected backup: {stale}", message)
        self.assertIn("runtime remains stopped", message)
        self.assertIn("database migration has not started", message)
        self.assertIn("Inspect backup timestamps", message)
        self.assertIn("./sc update", message)

    def test_retention_cannot_remove_a_shadowing_backup_to_pass_the_check(self):
        self.create_database(self.state.database, "current")
        stale = self.create_database(self.state.backups / "shell_db.preupdate.0000.db", "old")
        future = stale.stat().st_mtime + 3600
        os.utime(stale, (future, future))
        with mock.patch.object(rebuild, "KEEP_BACKUPS", 1), self.assertRaisesRegex(
            SystemExit, "rollback would not select"
        ):
            update.migrate_with_service_cutover()
        self.assertEqual(rollback.latest_db_restore_point(), stale)
        self.migrate.assert_not_called()
        update.restart_review_servers.assert_not_called()

    def test_missing_preupdate_selection_reports_none_without_rollback_hint(self):
        self.create_database(self.state.database, "current")
        with mock.patch.object(rebuild, "latest_preupdate_backup", return_value=None), \
                self.assertRaises(SystemExit) as refused:
            update.migrate_with_service_cutover()
        self.migrate.assert_not_called()
        update.restart_review_servers.assert_not_called()
        (new,) = self.state.backups.glob("shell_db.preupdate.*.db")
        message = str(refused.exception)
        self.assertIn(f"new backup: {new}", message)
        self.assertIn("selected backup: none", message)
        self.assertNotIn("./sc rollback", message)


class SandboxMaintenanceTests(RelocationFixture):
    def setUp(self):
        super().setUp()
        os.environ.update(SC_SANDBOX="1", XDG_STATE_HOME=str(self.state_home))
        self.mountinfo = self.base / "mountinfo"
        self.enterContext(mock.patch.object(
            state_relocation, "_MOUNTINFO", self.mountinfo
        ))
        self.enterContext(mock.patch.object(sys, "platform", "linux"))
        self.enterContext(mock.patch.object(os.path, "ismount", return_value=False))

    def mount(self, path):
        if isinstance(path, Path):
            path = path.resolve()
        self.mountinfo.write_text(f"99 42 8:1 /source {path} rw shared:1 - ext4 /dev/test rw\n")

    def test_same_filesystem_bind_with_escaped_path(self):
        home = self.base / "a b\tc\nd\\040"
        state = instance_state.resolve(instance_config=self.config, state_home=home)
        escaped = str(self.base.resolve()) + r"/a\040b\011c\012d\134040/" + str(state.root.relative_to(home))
        self.mount(escaped)
        self.create_database()
        state_relocation.require_bound_sandbox_state(self.engine, state=state)

    def test_only_exact_mount_target_counts(self):
        self.create_database()
        root = self.state.root
        for target in (root.parent, str(root) + "-other", root / "child"):
            with self.subTest(target=target):
                self.mount(target)
                with self.assertRaises(state_relocation.RelocationError):
                    state_relocation.require_bound_sandbox_state(self.engine)
        for record in (
            f"99 42 8:1 {root} /other rw - ext4 /dev/test rw\n",
            f"99 42 8:1 /source {root} rw\n",
            f"invalid mount record /source {root} rw - ext4 /dev/test rw\n",
        ):
            self.mountinfo.write_text(record)
            with self.assertRaises(state_relocation.RelocationError):
                state_relocation.require_bound_sandbox_state(self.engine)

    def test_bound_sandbox_allows_force_install_without_legacy(self):
        self.mount(self.state.root)
        with mock.patch.multiple(
            install, ENGINE=self.engine, REPO_ROOT=self.repo,
            report_host_runtime=mock.Mock(), is_source_repo=mock.Mock(return_value=False),
        ), mock.patch.object(install.ports_mod, "CONFIG", self.config), mock.patch(
            "sc_wrapper.check_install", side_effect=RuntimeError("reached wrapper")
        ), self.assertRaisesRegex(RuntimeError, "reached wrapper"):
            install.main(["--force"])

    def test_unbound_rebuild_refuses_before_lease_or_mutation(self):
        for legacy, held in ((False, False), (False, True), (True, False)):
            with self.subTest(legacy=legacy, lease_held=held):
                if legacy:
                    self.create_database()
                with mock.patch.multiple(
                    rebuild, ENGINE=self.engine, REPO_ROOT=self.repo,
                    DB_PATH=self.legacy if legacy else self.state.database,
                ), mock.patch.object(rebuild, "_main_under_lease") as run, self.assertRaisesRegex(
                    SystemExit, "rebuild: .*host"
                ):
                    rebuild.main(["--no-backup"], lease_held=held)
                run.assert_not_called()
                self.assertFalse(self.state.maintenance_lock.exists())
                self.assertFalse(self.state.database.exists())
                self.assertEqual(self.legacy.exists(), legacy)

    def test_bound_sandbox_allows_rebuild_without_legacy(self):
        self.mount(self.state.root)
        with mock.patch.multiple(
            rebuild, ENGINE=self.engine, REPO_ROOT=self.repo, DB_PATH=self.state.database,
        ), mock.patch.object(rebuild, "_main_under_lease", return_value=0) as run:
            self.assertEqual(rebuild.main([]), 0)
        run.assert_called_once_with(False)


class StateRelocationTests(RelocationFixture):
    def test_verified_move_activates_private_state_and_cleans_legacy_artifacts(self):
        self.create_database()
        snapshot = self.repo / ".sc-state" / "local" / "content.sql"
        snapshot.parent.mkdir(parents=True)
        snapshot.write_text("snapshot\n")
        old_backup = self.repo / ".sc-state" / "db_backups" / "old.db"
        old_backup.parent.mkdir(parents=True)
        old_backup.write_bytes(b"backup")

        result = self.relocate()

        self.assertTrue(result.relocated)
        self.assertEqual(result.database, self.state.database)
        self.assertFalse(self.legacy.exists())
        self.assertFalse(Path(str(self.legacy) + "-wal").exists())
        self.assertEqual(
            instance_state.active_database_path(
                self.engine, private_state=self.state
            ),
            self.state.database,
        )
        self.assertEqual(instance_state.active_snapshot_path(
            self.repo, private_state=self.state), self.state.snapshot)
        self.assertEqual(self.state.snapshot.read_text(), "snapshot\n")
        self.assertEqual((self.state.backups / "legacy" / "old.db").read_bytes(), b"backup")
        receipt = json.loads(self.state.relocation_receipt.read_text())
        self.assertEqual(receipt["status"], "private")
        self.assertEqual(receipt["instance_id"], self.instance_id)
        self.assertEqual(len(receipt["database"]["logical_sha256"]), 64)
        self.assertTrue(Path(receipt["backup"]).is_file())
        self.assertEqual(len(self.state.database_generation.read_text().strip()), 32)
        connection = sqlite3.connect(self.state.database)
        try:
            self.assertEqual(
                connection.execute("SELECT value FROM payload").fetchone()[0],
                "kept",
            )
        finally:
            connection.close()

    def test_unbound_sandbox_refuses_before_any_write(self):
        # Flag #793: before the DB is private the sandbox has no bound state
        # directory, so a move there would publish into the container layer.
        self.create_database()
        with mock.patch.dict(os.environ, {"SC_SANDBOX": "1"}), \
                self.assertRaisesRegex(
                    state_relocation.RelocationError, "Run ./sc update on the host"
                ):
            self.relocate()

        self.assertTrue(self.legacy.exists())
        self.assertFalse(self.state.database.exists())
        self.assertFalse(self.state.relocation_receipt.exists())
        self.assertFalse(self.state.backups.exists())
        self.assertFalse(self.state.database_generation.exists())

    def test_unbound_sandbox_check_creates_no_private_state(self):
        self.create_database()
        missing = self.base / "other-state"
        with mock.patch.dict(
            os.environ, {"SC_SANDBOX": "1", "XDG_STATE_HOME": str(missing)}
        ), self.assertRaises(state_relocation.RelocationError):
            state_relocation.require_bound_sandbox_state(self.engine)
        self.assertFalse(missing.exists())

    def test_bound_sandbox_state_relocates_normally(self):
        self.create_database()
        with mock.patch.dict(os.environ, {"SC_SANDBOX": "1"}), \
                mock.patch.object(state_relocation, "_is_mount", return_value=True):
            result = self.relocate()

        self.assertTrue(result.relocated)
        self.assertFalse(self.legacy.exists())
        self.assertTrue(self.state.database.exists())

    def test_sandbox_without_legacy_database_is_not_refused(self):
        with mock.patch.dict(os.environ, {"SC_SANDBOX": "1"}):
            state_relocation.require_bound_sandbox_state(self.engine)

    def test_retry_is_idempotent_after_private_publication(self):
        self.create_database()
        first = self.relocate()
        first_receipt = self.state.relocation_receipt.read_bytes()
        first_fingerprint = state_relocation.database_fingerprint(first.database)

        second = self.relocate()

        self.assertTrue(second.relocated)
        self.assertFalse(second.recovered)
        self.assertEqual(self.state.relocation_receipt.read_bytes(), first_receipt)
        self.assertEqual(
            state_relocation.database_fingerprint(second.database), first_fingerprint
        )
        self.assertEqual(len(list(self.state.backups.glob("shell_db.preupdate.*.db"))), 1)

    def test_private_receipt_allows_normal_database_writes_before_next_update(self):
        self.create_database()
        self.relocate()
        connection = sqlite3.connect(self.state.database)
        try:
            connection.execute("UPDATE payload SET value='advanced'")
            connection.commit()
        finally:
            connection.close()

        result = self.relocate()

        self.assertTrue(result.relocated)
        connection = sqlite3.connect(self.state.database)
        try:
            self.assertEqual(
                connection.execute("SELECT value FROM payload").fetchone()[0],
                "advanced",
            )
        finally:
            connection.close()

    def test_pre_publication_failure_leaves_legacy_authoritative(self):
        self.create_database()
        with self.assertRaisesRegex(
            state_relocation.RelocationError, "after candidate"
        ):
            self.relocate(failpoint="after_candidate")

        self.assertTrue(self.legacy.exists())
        self.assertFalse(self.state.database.exists())
        self.assertFalse(self.state.relocation_receipt.exists())
        self.assertEqual(
            instance_state.active_database_path(
                self.engine, private_state=self.state
            ),
            self.legacy,
        )

    def test_retry_recovers_after_publishing_receipt(self):
        self.create_database()
        with self.assertRaisesRegex(
            state_relocation.RelocationError, "after relocation receipt"
        ):
            self.relocate(failpoint="after_receipt")

        self.assertEqual(
            json.loads(self.state.relocation_receipt.read_text())["status"],
            "publishing",
        )
        with self.assertRaisesRegex(
            instance_state.MaintenanceCutoverRequired,
            "relocation_incomplete.*./sc update",
        ):
            instance_state.active_database_path(
                self.engine, private_state=self.state
            )
        self.assertEqual(
            instance_state.maintenance_database_path(
                self.engine, private_state=self.state
            ),
            self.state.database,
        )
        result = self.relocate()
        self.assertTrue(result.recovered)
        self.assertFalse(self.legacy.exists())
        self.assertTrue(self.state.database.exists())
        self.assertEqual(
            json.loads(self.state.relocation_receipt.read_text())["status"],
            "private",
        )
        connection = sqlite3.connect(self.state.database)
        try:
            self.assertEqual(
                connection.execute("SELECT value FROM payload").fetchone()[0],
                "kept",
            )
        finally:
            connection.close()

    def test_publishing_refuses_launch_rebuild_migrate_and_snapshot(self):
        self.create_database()
        with self.assertRaisesRegex(
            state_relocation.RelocationError, "after relocation receipt"
        ):
            self.relocate(failpoint="after_receipt")

        environment = {"XDG_STATE_HOME": str(self.state_home)}
        with mock.patch.dict(os.environ, environment), mock.patch.object(
            server, "ENGINE", self.engine
        ), mock.patch.object(
            server.ports_mod, "resolve", return_value={"port": 8800}
        ), self.assertRaisesRegex(SystemExit, "relocation_incomplete"):
            server.main([])

        with mock.patch.dict(os.environ, environment), mock.patch.object(
            rebuild, "ENGINE", self.engine
        ), mock.patch.object(rebuild, "_main_under_lease") as mutate, \
                self.assertRaisesRegex(
                    rebuild.instance_state.MaintenanceCutoverRequired,
                    "relocation_incomplete",
                ):
            rebuild.main(["--no-backup"])
        mutate.assert_not_called()

        with mock.patch.dict(os.environ, environment), mock.patch.object(
            migrate, "ENGINE", self.engine
        ), mock.patch.object(migrate, "migrate") as mutate, \
                self.assertRaisesRegex(
                    migrate.instance_state.MaintenanceCutoverRequired,
                    "relocation_incomplete",
                ):
            migrate.cli_main([str(self.state.database)])
        mutate.assert_not_called()

        with mock.patch.dict(os.environ, environment), mock.patch.object(
            snapshot, "ENGINE", self.engine
        ), mock.patch.object(snapshot, "_main_under_lease") as mutate, \
                self.assertRaisesRegex(
                    snapshot.instance_state.MaintenanceCutoverRequired,
                    "relocation_incomplete",
                ):
            snapshot.main()
        mutate.assert_not_called()
        self.assertTrue(self.legacy.exists())
        self.assertFalse(self.state.database.exists())
        self.assertFalse(Path(str(self.state.database) + ".rebuild").exists())

    def test_retry_recovers_after_database_publish_before_final_receipt(self):
        self.create_database()
        with self.assertRaisesRegex(
            state_relocation.RelocationError, "after private publication"
        ):
            self.relocate(failpoint="after_publish")

        self.assertTrue(self.legacy.exists())
        self.assertTrue(self.state.database.exists())
        with self.assertRaisesRegex(
            instance_state.MaintenanceCutoverRequired, "relocation_incomplete"
        ):
            instance_state.active_database_path(
                self.engine, private_state=self.state
            )
        result = self.relocate()
        self.assertTrue(result.recovered)
        self.assertFalse(self.legacy.exists())

    def test_conflicting_complete_databases_fail_closed(self):
        self.create_database(value="legacy")
        self.create_database(self.state.database, value="private")

        with self.assertRaisesRegex(
            state_relocation.RelocationError, "conflicting complete"
        ):
            self.relocate()
        self.assertTrue(self.legacy.exists())
        self.assertTrue(self.state.database.exists())
        self.assertFalse(self.state.relocation_receipt.exists())

    def create_blank_database(self, path: Path | None = None) -> Path:
        # What `sqlite3.connect()` leaves behind when nothing was ever created:
        # a header-only file with an empty sqlite_master.
        target = path or self.legacy
        target.parent.mkdir(parents=True, exist_ok=True)
        sqlite3.connect(target).close()
        Path(str(target) + "-wal").write_bytes(b"")
        return target

    def test_blank_legacy_file_is_discarded_when_private_state_is_live(self):
        self.create_database(self.state.database, value="private")
        self.create_blank_database()
        self.assertTrue(state_relocation.is_blank_database(self.legacy))

        with contextlib.redirect_stderr(io.StringIO()) as err:
            result = self.relocate()

        self.assertFalse(result.relocated)
        self.assertEqual(result.database, self.state.database)
        self.assertFalse(self.legacy.exists())
        self.assertFalse(Path(str(self.legacy) + "-wal").exists())
        self.assertIn("discarded blank legacy database file", err.getvalue())
        connection = sqlite3.connect(self.state.database)
        try:
            self.assertEqual(
                "private",
                connection.execute("SELECT value FROM payload").fetchone()[0],
            )
        finally:
            connection.close()

    def test_blank_legacy_file_is_discarded_after_private_publication(self):
        self.create_database(value="legacy")
        first = self.relocate()
        self.assertTrue(first.relocated)
        self.assertTrue(self.state.relocation_receipt.exists())
        self.create_blank_database()

        with contextlib.redirect_stderr(io.StringIO()):
            again = self.relocate()

        self.assertEqual(again.database, self.state.database)
        self.assertFalse(self.legacy.exists())
        self.assertTrue(self.state.relocation_receipt.exists())

    def test_populated_legacy_is_never_treated_as_blank(self):
        self.create_database(value="legacy")
        self.assertFalse(state_relocation.is_blank_database(self.legacy))
        self.create_database(self.state.database, value="private")
        with self.assertRaisesRegex(
            state_relocation.RelocationError, "conflicting complete"
        ):
            self.relocate()
        self.assertTrue(self.legacy.exists())

    def test_blank_legacy_without_private_state_follows_the_ordinary_path(self):
        self.create_blank_database()
        self.assertFalse(self.state.database.exists())
        # No private DB means nothing is authoritative yet; the guard stays out
        # of the way and the ordinary relocation decides, as before.
        result = self.relocate()
        self.assertTrue(result.relocated)
        self.assertFalse(self.legacy.exists())
        self.assertTrue(self.state.database.exists())

    def test_fresh_install_uses_private_state_without_a_relocation_receipt(self):
        self.assertEqual(
            instance_state.active_database_path(
                self.engine, private_state=self.state
            ),
            self.state.database,
        )
        result = self.relocate()
        self.assertFalse(result.relocated)
        self.assertFalse(self.state.relocation_receipt.exists())
        self.assertTrue(self.state.database_generation.exists())

    def test_legacy_fd_owner_refuses_before_backup_or_candidate(self):
        self.create_database()
        context = multiprocessing.get_context("fork")
        ready = context.Event()
        release = context.Event()
        holder = context.Process(
            target=_hold_open, args=(str(self.legacy), ready, release)
        )
        holder.start()
        self.addCleanup(lambda: holder.kill() if holder.is_alive() else None)
        self.assertTrue(ready.wait(timeout=5))
        try:
            with self.assertRaisesRegex(
                state_relocation.MaintenanceBusy, "runtime_active"
            ):
                state_relocation.relocate_legacy_state(
                    self.engine, state=self.state
                )
        finally:
            release.set()
            holder.join(timeout=5)
        self.assertTrue(self.legacy.exists())
        self.assertFalse(self.state.database.exists())
        self.assertFalse(self.state.relocation_receipt.exists())
        self.assertFalse(self.state.backups.exists())

    def test_exclusive_maintenance_lease_has_one_winner(self):
        with state_relocation.exclusive_maintenance(
            self.state, command="first"
        ), self.assertRaisesRegex(
            state_relocation.MaintenanceBusy, "maintenance_busy"
        ), state_relocation.exclusive_maintenance(
            self.state, command="second"
        ):
            self.fail("second lease owner entered")

    def test_live_runtime_blocks_maintenance(self):
        with state_relocation.shared_runtime(
            self.state, command="api"
        ), self.assertRaisesRegex(
            state_relocation.MaintenanceBusy, "maintenance_busy"
        ), state_relocation.exclusive_maintenance(
            self.state, command="update"
        ):
            self.fail("maintenance entered while runtime owned the DB")

    def test_maintenance_blocks_runtime_start(self):
        with state_relocation.exclusive_maintenance(
            self.state, command="update"
        ), self.assertRaisesRegex(
            state_relocation.MaintenanceBusy, "maintenance_busy"
        ), state_relocation.shared_runtime(
            self.state, command="api"
        ):
            self.fail("runtime entered while maintenance owned the DB")

    def test_rollback_to_old_floor_reconstructs_verified_legacy_pair(self):
        self.create_database()
        snapshot = self.repo / ".sc-state" / "local" / "content.sql"
        snapshot.parent.mkdir(parents=True)
        snapshot.write_text("snapshot\n")
        self.relocate()

        restored = state_relocation.restore_legacy_for_old_floor(
            self.engine,
            state=self.state,
            proc_root=self.base / "empty-proc",
        )

        self.assertEqual(restored, self.legacy)
        self.assertTrue(self.legacy.exists())
        self.assertFalse(self.state.database.exists())
        self.assertEqual(
            json.loads(self.state.relocation_receipt.read_text())["status"],
            "legacy",
        )
        self.assertEqual(
            instance_state.active_database_path(
                self.engine, private_state=self.state
            ),
            self.legacy,
        )
        self.assertEqual(snapshot.read_text(), "snapshot\n")

    def test_remove_deletes_only_claimed_live_root_after_external_backup(self):
        self.create_database()
        self.relocate()
        archive = (
            state_relocation.prepare_removal_archive(self.state)
            / "removal"
            / "fixture.db"
        )
        state_relocation._sqlite_backup(self.state.database, archive)

        state_relocation.remove_private_state(
            self.state,
            verified_backup=archive,
            proc_root=self.base / "empty-proc",
        )

        self.assertFalse(self.state.root.exists())
        self.assertTrue(archive.exists())
        self.assertEqual(
            state_relocation.database_fingerprint(archive)["integrity"], "ok"
        )


if __name__ == "__main__":
    unittest.main()
