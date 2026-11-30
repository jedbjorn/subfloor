"""Closed owner transfers and the Mac's fail-stopped selector."""
from __future__ import annotations

import io
import os
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / ".super-coder" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS.parent / "api"))
import browser
import cli_entry
import darwin_docker_runtime
import darwin_docker_state
import darwin_state_control
import engine_ops
import host_auth
import instance_state
import runtime
import state_relocation as relocation
import state_switch
import state_transfer
import web_search


def darwin_sys():
    return SimpleNamespace(**(vars(sys) | {"platform": "darwin"}))


class OwnerTransferTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.engine = self.root / "fork #1?" / ".super-coder"
        self.engine.mkdir(parents=True)
        self.config = self.engine / "instance.json"
        self.native_home = self.root / "Mac # state?"
        self.native = instance_state.resolve(
            instance_config=self.config, state_home=self.native_home,
        )
        self.linux = instance_state.resolve(
            instance_config=self.config, state_home=self.root / "linux",
        )
        self.control = state_switch.SwitchControl(self.native)
        self.control.initialize()
        self.binding = state_switch.DockerBinding(
            context="desktop-linux", endpoint="unix:///fixture/docker.sock",
            daemon="fixture-daemon", volume=f"subfloor-state-{self.native.instance_id}",
            image="sha256:" + "1" * 64,
        )
        with closing(sqlite3.connect(self.native.database)) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("CREATE TABLE fixture (id INTEGER PRIMARY KEY)")
            connection.execute("INSERT INTO fixture VALUES (1)")
            connection.commit()

    def begin(self):
        return self.control.begin("native", "docker", self.binding, previous=None)

    def ready_docker_receipt(self):
        with self.control.fence(exclusive=True):
            record = self.begin()
            with relocation.exclusive_maintenance(self.native, command="fixture"):
                manifest = state_transfer.capture(self.native, self.control.archive(record))
            record = self.control.advance(record, "staged", manifest=manifest)
            record = self.control.advance(record, "publishing")
            record = self.control.advance(record, "published")
            return self.control.advance(record, "ready")

    def test_runtime_command_resumes_a_pending_switch_without_reading_the_active_owner(self):
        with (
            mock.patch.object(runtime, "INSTANCE", self.config),
            mock.patch.object(runtime, "sys", darwin_sys()),
            mock.patch.object(runtime, "read_mode", side_effect=AssertionError("pending selector")),
            mock.patch.object(darwin_state_control, "select_runtime") as select,
        ):
            self.assertEqual(runtime.main(["set", "sandbox"]), 0)
        select.assert_called_once_with(self.engine, "sandbox")

    def test_native_cli_keeps_both_leases_until_the_database_is_closed(self):
        def run():
            with self.assertRaises(relocation.MaintenanceBusy), self.control.fence(exclusive=True):
                self.fail("the switch acquired an exclusive fence during a native DB command")
            with self.assertRaises(relocation.MaintenanceBusy), relocation.exclusive_maintenance(
                self.native, command="fixture-competing-owner"
            ):
                self.fail("maintenance acquired a lease during a native DB command")
            with closing(sqlite3.connect(self.native.database)) as con:
                self.assertEqual(con.execute("SELECT id FROM fixture").fetchall(), [(1,)])
            return 0

        with (
            mock.patch.object(instance_state, "sys", darwin_sys()),
            mock.patch.object(cli_entry, "sys", darwin_sys()),
            mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.native_home)}),
        ):
            self.assertEqual(cli_entry.run_cli(run, native_database=self.engine), 0)
            self.ready_docker_receipt()
            with self.assertRaisesRegex(SystemExit, "Docker owns this engine's state"):
                cli_entry.run_cli(run, native_database=self.engine)

    def test_release_and_rollback_fence_activation_until_the_receipt_is_finished(self):
        owner = self.ready_docker_receipt()
        previous, target = "1" * 40, "2" * 40
        with self.control.fence(exclusive=True):
            release = self.control.begin_release(previous, target, owner.transfer, owner.manifest)
            with self.assertRaisesRegex(relocation.MaintenanceBusy, "release is updating"):
                self.control.read()
            reopened = state_switch.SwitchControl(self.native)
            self.assertEqual(reopened.read_release(), release)
            self.assertEqual(reopened.read(resume_release=True), owner)

            ready = reopened.finish_release(release)
            self.assertEqual(reopened.read().active, "docker")
            with self.assertRaisesRegex(relocation.RelocationError, "stale"):
                reopened.finish_release(release)
            with self.assertRaisesRegex(relocation.RelocationError, "distinct archive"):
                reopened.begin_release_rollback(ready, owner.transfer, owner.manifest)
            pending = reopened.begin_release_rollback(ready, "c" * 32, owner.manifest)
            with self.assertRaisesRegex(relocation.MaintenanceBusy, "release is rolling-back"):
                reopened.read()
            rolled_back = reopened.finish_release(pending)
            self.assertEqual(rolled_back.archive_id, owner.transfer)
            self.assertEqual(rolled_back.later_archive_id, "c" * 32)
            self.assertEqual(reopened.read().active, "docker")

    def test_mac_sandbox_cannot_edit_the_runtime_selector(self):
        with (
            mock.patch.dict(os.environ, {"SC_SANDBOX": "1", "SC_DARWIN_VOLUME_STATE": "1"}),
            mock.patch.object(runtime, "write_mode") as write,
            self.assertRaisesRegex(SystemExit, "Mac host's main checkout"),
        ):
            runtime.main(["host"])
        write.assert_not_called()

    def test_runtime_backup_reports_a_valid_restore_identifier(self):
        archive_id = "a" * 32
        archive = self.control.archive_path(archive_id)
        with (
            mock.patch.object(runtime, "INSTANCE", self.config),
            mock.patch.object(runtime, "sys", darwin_sys()),
            mock.patch.object(darwin_state_control, "backup_owner", return_value=archive),
            mock.patch.object(darwin_state_control, "restore_missing_volume") as restore,
            mock.patch("sys.stdout", new_callable=io.StringIO) as output,
        ):
            self.assertEqual(runtime.main(["backup"]), 0)
            reported_id = output.getvalue().split()[3]
            self.assertEqual(reported_id, archive_id)
            self.assertEqual(runtime.main(["restore", reported_id]), 0)
        restore.assert_called_once_with(self.engine, archive_id)

    def test_removal_clears_stale_native_db_without_opening_it_or_deleting_operator_files(self):
        record = self.ready_docker_receipt()
        archive = self.control.archive(record)
        cache = self.native.root / "browser-token"
        cache.write_text("operator fixture")
        self.native.database.write_text("inactive database must not be opened")
        with self.control.fence(exclusive=True):
            pending = self.control.begin_archive_action(record, "remove", record.transfer, record.manifest)
            self.control.advance(pending, "removed")
        with (
            mock.patch.object(darwin_state_control, "sys", darwin_sys()),
            mock.patch.object(instance_state, "sys", darwin_sys()),
            mock.patch.object(darwin_state_control, "_refuse_loaded_review"),
            mock.patch.object(relocation, "refuse_live_database_owners"),
            mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.native_home)}),
        ):
            self.assertEqual(darwin_state_control.clear_removed_native_state(self.engine), self.native.root)
        self.assertFalse(self.native.database.exists())
        self.assertEqual(cache.read_text(), "operator fixture")
        state_transfer.verify_archive(archive, self.native.instance_id, expected=record.manifest)

    def test_live_backup_captures_committed_wal_without_switching_owners(self):
        relocation.ensure_database_generation(self.native)
        self.native.snapshot.write_text("an older snapshot")
        archive = self.control.archive_path("a" * 32)
        with relocation.shared_runtime(self.native, command="fixture-runtime"):
            with closing(sqlite3.connect(self.native.database)) as writer:
                writer.execute("INSERT INTO fixture VALUES (2)")
                writer.commit()
                writer.execute("INSERT INTO fixture VALUES (3)")
                with relocation.shared_runtime(self.native, command="fixture-backup"):
                    manifest = state_transfer.capture_running_backup(self.native, archive)
                self.assertTrue(writer.in_transaction)
        state_transfer.verify_archive(archive, self.native.instance_id, expected=manifest)
        self.assertEqual(set(manifest["files"]), {state_transfer.DATABASE, state_transfer.GENERATION})
        with closing(sqlite3.connect(archive / state_transfer.DATABASE)) as backup:
            self.assertEqual(backup.execute("SELECT id FROM fixture ORDER BY id").fetchall(), [(1,), (2,)])

    def test_release_rollback_recovers_closed_owner_wal_only_after_archiving_its_rows(self):
        before = self.control.archive_path("a" * 32)
        later = self.control.archive_path("b" * 32)
        stage = self.native.root / "staged"
        with relocation.exclusive_maintenance(self.native, command="fixture-backup"):
            original = state_transfer.capture(self.native, before)
        subprocess.run(
            [sys.executable, "-c", "import os, sqlite3, sys\n"
             "con = sqlite3.connect(sys.argv[1])\n"
             "con.execute('INSERT INTO fixture VALUES (2)')\n"
             "con.commit()\n"
             "os._exit(0)\n", str(self.native.database)],
            check=True,
        )
        wal = self.native.database.with_suffix(".db-wal")
        self.assertTrue(wal.is_file())
        with relocation.exclusive_maintenance(self.native, command="fixture-rollback"):
            archived = state_transfer.capture(self.native, later)
            state_transfer.stage(before, stage, self.native.instance_id, expected=original)
            with self.assertRaisesRegex(relocation.RelocationError, "differs.*rollback archive"):
                state_transfer.publish(self.native, stage, expected=original, replaced_archive=original)
            self.assertTrue(wal.is_file())
            state_transfer.publish(self.native, stage, expected=original, replaced_archive=archived)
            state_transfer.verify_published(self.native, expected=original)
        self.assertFalse(wal.exists())
        state_transfer.verify_archive(later, self.native.instance_id, expected=archived)
        with closing(sqlite3.connect(later / state_transfer.DATABASE)) as con:
            self.assertEqual(con.execute("SELECT id FROM fixture ORDER BY id").fetchall(), [(1,), (2,)])

    def test_switch_publication_refuses_live_or_unverified_destination_sidecars(self):
        archive = self.control.archive_path("a" * 32)
        stage = self.native.root / "staged"
        with relocation.exclusive_maintenance(self.native, command="switch"):
            manifest = state_transfer.capture(self.native, archive)
            state_transfer.stage(archive, stage, self.native.instance_id, expected=manifest)
            with subprocess.Popen(
                [sys.executable, "-c", "import sqlite3, sys\n"
                 "con = sqlite3.connect(sys.argv[1])\n"
                 "con.execute('SELECT * FROM fixture').fetchall()\n"
                 "print('ready', flush=True)\n"
                 "sys.stdin.read()\n", str(self.native.database)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            ) as peer:
                try:
                    self.assertEqual(peer.stdout.readline(), b"ready\n")
                    with self.assertRaises(relocation.MaintenanceBusy):
                        state_transfer.publish(self.native, stage, expected=manifest)
                finally:
                    peer.stdin.close()
            wal = self.native.database.with_suffix(".db-wal")
            wal.unlink(missing_ok=True)
            wal.symlink_to(archive / state_transfer.DATABASE)
            with self.assertRaisesRegex(instance_state.InstanceStateError, "database artifact"):
                state_transfer.publish(self.native, stage, expected=manifest)
            self.assertTrue(wal.is_symlink())
            state_transfer.verify_archive(archive, self.native.instance_id, expected=manifest)

    def test_pending_owner_migration_fences_runtime_until_verified_restore_finishes(self):
        ready = self.ready_docker_receipt()
        with self.control.fence(exclusive=True):
            pending = self.control.begin_migration(ready.transfer, "a" * 64, ready.manifest)
            with self.assertRaisesRegex(relocation.MaintenanceBusy, "migration is pending"):
                self.control.read()
            self.assertEqual(self.control.read(resume_migration=True), ready)
            restoring = self.control.begin_migration_restore(pending)
            self.assertEqual(self.control.pending_migration(), restoring)
            self.assertEqual(restoring["phase"], "restoring")
            with self.assertRaisesRegex(relocation.RelocationError, "changed during maintenance"):
                self.control.finish_migration(pending)
            self.control.finish_migration(restoring)
            self.assertEqual(self.control.read(), ready)

    def test_switch_back_resumes_publication_to_each_closed_wal_owner(self):
        def docker_run(operation, *arguments, source=None, destination=None):
            with (
                mock.patch.object(darwin_docker_state, "VOLUME_ROOT", self.root / "linux"),
                mock.patch.object(sys, "stdin", SimpleNamespace(buffer=source)),
                mock.patch.object(sys, "stdout", SimpleNamespace(buffer=destination)),
            ):
                darwin_docker_state._worker(self.native.instance_id, operation, list(arguments))

        docker = SimpleNamespace(instance_id=self.native.instance_id, run=docker_run)
        with (
            self.control.fence(exclusive=True),
            relocation.exclusive_maintenance(self.native, command="switch"),
        ):
            record = darwin_state_control._advance(self.native, docker, self.control, self.begin())
            for row, old_owner, new_owner, source, target in (
                (2, "docker", "native", self.linux, self.native),
                (3, "native", "docker", self.native, self.linux),
            ):
                with self.subTest(destination=new_owner):
                    with closing(sqlite3.connect(source.database)) as connection:
                        connection.execute("PRAGMA journal_mode=WAL")
                        connection.execute("INSERT INTO fixture VALUES (?)", (row,))
                        connection.commit()

                    # Seed the actual SQLite read-only side effect, including
                    # where the local SQLite build cleans up on its own.
                    if not target.database.with_suffix(".db-wal").exists():
                        target.database.with_suffix(".db-wal").touch()
                    record = self.control.begin(old_owner, new_owner, self.binding, previous=record)

                    with (
                        mock.patch.object(state_transfer, "publish", side_effect=OSError("interrupted publication")),
                        self.assertRaisesRegex(OSError, "interrupted"),
                    ):
                        darwin_state_control._advance(self.native, docker, self.control, record)
                    pending = self.control.read()
                    self.assertEqual(pending.phase, "publishing")
                    record = darwin_state_control._advance(self.native, docker, self.control, pending)
                    self.assertEqual(record.active, new_owner)
                    state_transfer.verify_published(target, expected=record.manifest)

        with closing(sqlite3.connect(self.linux.database)) as connection:
            self.assertEqual(connection.execute("SELECT id FROM fixture ORDER BY id").fetchall(), [(1,), (2,), (3,)])

    def test_closed_transfer_excludes_host_artifacts_and_survives_partial_publication(self):
        self.native.snapshot.write_text("snapshot at native owner")
        (self.native.root / "web_search.json").write_text("fixture Tavily key")
        (self.native.root / "browser").mkdir()
        (self.native.root / "browser" / "extension-token.json").write_text("fixture browser token")
        with self.control.fence(exclusive=True):
            record = self.begin()
            archive = self.control.archive(record)
            with relocation.exclusive_maintenance(self.native, command="switch"):
                manifest = state_transfer.capture(self.native, archive)
            self.assertEqual(
                {path.name for path in archive.iterdir()},
                {"manifest.json", "shell_db.db", "database-generation", "content.sql"},
            )
            staged = self.linux.root / "staged"
            state_transfer.stage(archive, staged, self.native.instance_id, expected=manifest)
            record = self.control.advance(record, "staged", manifest=manifest)
            record = self.control.advance(record, "publishing")
            real_replace = os.replace

            def fail_after_database(source, destination):
                if destination == self.linux.database_generation:
                    raise OSError("interrupted after publishing database")
                return real_replace(source, destination)

            with relocation.exclusive_maintenance(self.linux, command="switch"):
                with (
                    mock.patch.object(os, "replace", side_effect=fail_after_database),
                    self.assertRaisesRegex(OSError, "interrupted"),
                ):
                    state_transfer.publish(self.linux, staged, expected=manifest)
                self.assertTrue(self.linux.database.is_file())
                self.assertFalse(self.linux.database_generation.exists())
                with self.assertRaises(instance_state.MaintenanceCutoverRequired):
                    _ = self.control.read().active
                state_transfer.publish(self.linux, staged, expected=manifest)
                state_transfer.verify_published(self.linux, expected=manifest)
            record = self.control.advance(record, "published")
            with self.assertRaises(instance_state.MaintenanceCutoverRequired):
                _ = record.active
            self.assertEqual(self.control.advance(record, "ready").active, "docker")
        self.assertTrue((self.native.root / "web_search.json").is_file())
        self.assertFalse((self.linux.root / "web_search.json").exists())
        self.assertFalse((self.linux.root / "browser").exists())
        with closing(sqlite3.connect(self.linux.database)) as connection:
            self.assertEqual(connection.execute("SELECT id FROM fixture").fetchall(), [(1,)])
        state_transfer.verify_archive(archive, self.native.instance_id, expected=manifest)

    def test_no_snapshot_and_changed_archive_are_handled_explicitly(self):
        with self.control.fence(exclusive=True):
            archive = self.control.archive(self.begin())
            with relocation.exclusive_maintenance(self.native, command="switch"):
                manifest = state_transfer.capture(self.native, archive)
            self.assertNotIn("content.sql", manifest["files"])
            stage = self.linux.root / "staged"
            state_transfer.stage(archive, stage, self.native.instance_id, expected=manifest)
            self.linux.snapshot.write_text("old snapshot")
            with relocation.exclusive_maintenance(self.linux, command="switch"):
                state_transfer.publish(self.linux, stage, expected=manifest)
            self.assertFalse(self.linux.snapshot.exists())
            (archive / "web_search.json").touch()
            with self.assertRaisesRegex(relocation.RelocationError, "unexpected files"):
                state_transfer.verify_archive(archive, self.native.instance_id, expected=manifest)

    def test_managed_mac_refuses_fallback_to_inactive_or_unknown_database(self):
        instance_state.update_bound_instance_config(
            self.config, {instance_state.DARWIN_OWNER_MANAGED: True, "runtime": "host"},
        )
        with (
            mock.patch.object(instance_state, "sys", darwin_sys()),
            mock.patch.object(runtime, "sys", darwin_sys()),
            mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.native_home)}),
        ):
            with self.assertRaisesRegex(instance_state.InstanceStateError, "state switch receipt"):
                instance_state.active_database_path(self.engine)
            with self.control.fence(exclusive=True):
                record = self.begin()
                with self.assertRaisesRegex(instance_state.MaintenanceCutoverRequired, "preparing"):
                    instance_state.maintenance_database_path(self.engine)
                with self.assertRaisesRegex(instance_state.MaintenanceCutoverRequired, "preparing"):
                    runtime.read_mode(self.config)
                with relocation.exclusive_maintenance(self.native, command="switch"):
                    manifest = state_transfer.capture(self.native, self.control.archive(record))
                record = self.control.advance(record, "staged", manifest=manifest)
                record = self.control.advance(record, "publishing")
                record = self.control.advance(record, "published")
                self.control.advance(record, "ready")
            self.assertEqual(runtime.read_mode(self.config), runtime.SANDBOX)
            for resolver in (
                instance_state.active_database_path, instance_state.maintenance_database_path,
                instance_state.maintenance_state,
            ):
                with self.assertRaisesRegex(instance_state.MaintenanceCutoverRequired, "Docker owns"):
                    resolver(self.engine)
            self.assertEqual(instance_state.host_artifact_root(self.engine), self.native.root)
            with (
                mock.patch.dict(os.environ, {instance_state.DARWIN_VOLUME_STATE_ENV: "1"}),
                self.assertRaisesRegex(instance_state.InstanceStateError, "Mac host"),
            ):
                instance_state.host_artifact_root(self.engine)

    def test_first_switch_receipt_fences_native_before_config_write(self):
        with (
            mock.patch.object(instance_state, "sys", darwin_sys()),
            mock.patch.object(darwin_state_control, "sys", darwin_sys()),
            mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.native_home)}),
            mock.patch.object(darwin_state_control, "_refuse_loaded_review"),
            mock.patch.object(relocation, "refuse_live_database_owners"),
            # Never ask the host's Docker: a runner that exports DOCKER_HOST is
            # refused before the switch under test begins.
            mock.patch.object(darwin_state_control, "selected_context", return_value="default"),
            mock.patch.object(darwin_state_control.DockerOwner, "discover") as discover,
            mock.patch.object(instance_state, "update_bound_instance_config", side_effect=OSError("write failed")),
        ):
            discover.return_value.binding = self.binding
            discover.return_value.volume_exists.return_value = False
            with self.assertRaisesRegex(OSError, "write failed"):
                darwin_state_control.switch_owner(self.engine, "docker", image=self.binding.image)
            record = self.control.read()
            self.assertEqual(record.phase, "preparing")
            self.assertTrue(record.provision)
            discover.return_value.initialize_volume.assert_not_called()
            with self.assertRaisesRegex(instance_state.MaintenanceCutoverRequired, "preparing"):
                instance_state.active_database_path(self.engine)
            with self.assertRaisesRegex(relocation.RelocationError, "pending switch to docker"):
                darwin_state_control.switch_owner(self.engine, "native")

    def test_mac_host_access_keeps_authentication_and_operator_artifacts_separate(self):
        owner = self.ready_docker_receipt()
        instance_state.update_bound_instance_config(self.config, {instance_state.DARWIN_OWNER_MANAGED: True})
        store = self.native.root / web_search.STORE_NAME
        with (
            mock.patch.object(instance_state, "sys", darwin_sys()),
            mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.native_home)}),
            mock.patch.object(engine_ops, "ENGINE", self.engine),
            mock.patch.object(host_auth, "ENGINE_DB", None),
            mock.patch.object(browser, "ENGINE", self.engine),
            mock.patch.object(web_search, "ENGINE", self.engine),
            mock.patch.object(instance_state, "active_database_path") as database_path,
        ):
            with self.assertRaisesRegex(engine_ops.StateError, "Docker owns this engine's state"):
                host_auth.engine_users()
            engine_ops.sandbox_visible_roots()
            database_path.assert_not_called()
            self.assertEqual(browser.private(), self.native.root / "browser")
            self.assertEqual(web_search.store_path(), store)
            self.assertTrue(web_search.write("fixture-only-key")["configured"])
            archive = self.control.archive(owner)
            state_transfer.verify_archive(archive, self.native.instance_id, expected=owner.manifest)
            self.assertFalse((archive / web_search.STORE_NAME).exists())
            with mock.patch.dict(os.environ, {"SC_SANDBOX": "1", instance_state.DARWIN_VOLUME_STATE_ENV: "1"}):
                with self.assertRaisesRegex(ValueError, "unsupported seat"):
                    browser.private()
                with self.assertRaisesRegex(web_search.WebSearchError, "Mac host"):
                    web_search.status()

    def test_native_maintenance_holds_both_locks_before_first_switch(self):
        with (
            mock.patch.object(instance_state, "sys", darwin_sys()),
            mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.native_home)}),
        ):
            with relocation.native_maintenance(self.engine, command="fixture"):
                with (
                    self.assertRaisesRegex(relocation.MaintenanceBusy, "switch fence is busy"),
                    self.control.fence(exclusive=True),
                ):
                    self.fail("concurrent switch acquired its fence during native maintenance")
                with (
                    self.assertRaisesRegex(relocation.MaintenanceBusy, "exclusive maintenance"),
                    relocation.shared_runtime(self.native, command="fixture runtime"),
                ):
                    self.fail("runtime acquired the owner lease during native maintenance")
            with self.control.fence(exclusive=True):
                self.begin()
            with (
                self.assertRaisesRegex(instance_state.MaintenanceCutoverRequired, "preparing"),
                relocation.native_maintenance(self.engine, command="fixture recovery"),
            ):
                self.fail("ordinary maintenance admitted while the switch was pending")

    def test_restore_requires_missing_volume_and_verified_archive(self):
        ready = self.ready_docker_receipt()
        with (
            mock.patch.object(instance_state, "sys", darwin_sys()),
            mock.patch.object(darwin_state_control, "sys", darwin_sys()),
            mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.native_home)}),
            mock.patch.object(darwin_state_control, "_refuse_loaded_review"),
            mock.patch.object(relocation, "refuse_live_database_owners"),
            mock.patch.object(darwin_state_control, "DockerOwner") as docker_owner,
        ):
            docker = docker_owner.return_value
            docker.volume_exists.return_value = True
            with self.assertRaisesRegex(relocation.RelocationError, "volume to be missing"):
                darwin_state_control.restore_missing_volume(self.engine, ready.transfer)
            docker.volume_exists.return_value = False
            (self.control.archive(ready) / "manifest.json").write_text("{}")
            with self.assertRaisesRegex(relocation.RelocationError, "transfer identity or generation"):
                darwin_state_control.restore_missing_volume(self.engine, ready.transfer)
            self.assertEqual(self.control.read(), ready)
            docker.initialize_volume.assert_not_called()

    def test_mac_launch_arguments_use_only_bound_volume_and_quoted_checkout_path(self):
        checkout = self.engine.parent.parent / 'a checkout, with "quotes"'
        self.engine.joinpath("scripts").mkdir()
        owner = darwin_docker_state.DockerOwner(self.engine, self.native.instance_id, self.binding)
        arguments = darwin_docker_runtime.docker_arguments(
            ["--restart", "unless-stopped", "-e", "HOME=/Users/jed", "-w", str(checkout),
             "-v", f"{checkout}:{checkout}", "sandbox-image"],
            checkout, owner, image="sandbox-image", user="jed",
        )
        self.assertIn(owner.volume_mount, arguments)
        self.assertIn('"source=' + str(checkout).replace('"', '""') + '"', arguments[-2])
        self.assertIn("XDG_STATE_HOME=/var/lib/subfloor-state", arguments)
        self.assertIn("HOME=/home/jed", arguments)
        self.assertEqual(arguments[arguments.index("--network") + 1], owner.network)
        self.assertEqual(arguments[arguments.index("--restart") + 1], "no")
        self.assertEqual(arguments[-1], self.binding.image)
        self.assertNotIn(str(self.native.root), "\n".join(arguments))
        with self.assertRaisesRegex(relocation.RelocationError, "installation's private Docker network"):
            darwin_docker_runtime.docker_arguments(
                ["--network", "foreign", "--restart", "no", "-e", "HOME=/Users/jed",
                 "-v", f"{checkout}:{checkout}", "sandbox-image"],
                checkout, owner, image="sandbox-image", user="jed",
            )

    def test_stream_preserves_archive_and_refuses_non_state_entries(self):
        with self.control.fence(exclusive=True):
            archive = self.control.archive(self.begin())
            with relocation.exclusive_maintenance(self.native, command="switch"):
                manifest = state_transfer.capture(self.native, archive)
            stream = io.BytesIO()
            state_transfer.write_stream(archive, self.native.instance_id, stream)
            stream.seek(0)
            target = self.linux.root / "received"
            self.assertEqual(state_transfer.read_stream(
                stream, target, self.native.instance_id, expected=manifest,
            ), manifest)
            invalid = io.BytesIO()
            with tarfile.open(fileobj=invalid, mode="w|") as archive_stream:
                file = tarfile.TarInfo("web_search.json")
                archive_stream.addfile(file, io.BytesIO())
            invalid.seek(0)
            rejected = self.linux.root / "rejected"
            with self.assertRaisesRegex(relocation.RelocationError, "unrecognized entry"):
                state_transfer.read_stream(invalid, rejected, self.native.instance_id)
            self.assertFalse(rejected.exists())


if __name__ == "__main__":
    unittest.main()
