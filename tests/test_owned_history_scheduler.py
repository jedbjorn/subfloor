"""Synthetic production retention worker, detached copies and ownership fences."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import tempfile
import threading
import time
import tracemalloc
import unittest
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from test_conversation_schema import apply_schema

import agent_evidence_retention
import artifact_policy
import conversation_retention
import db_backup
import db_driver
import instance_state
import managed_history
import owned_history_scheduler
import snapshot
import rollback

NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)
OLD = (NOW - timedelta(days=30)).isoformat()
SOON = (NOW - timedelta(days=30) + timedelta(seconds=2)).isoformat()
EARLIER = NOW - timedelta(seconds=10)


def seed(con):
    con.execute("INSERT INTO users(user_id,username) VALUES(1,'synthetic')")
    con.execute("INSERT INTO shells(shell_id,user_id,display_name,shortname,flavor,system_prompt) "
                "VALUES(1,1,'Synthetic','synthetic','dev','durable memory')")
    con.execute("INSERT INTO shell_messages(from_shell_id,to_shell_id,kind,body,created_at) "
                "VALUES(1,1,'shell','unrelated inbox',?)", (OLD,))
    con.commit()


def run(con, engine, rid, *, kind="agent", age=OLD, wake=True, body="private synthetic result"):
    worktree = str(engine.parent / f"agent-{rid}")
    path = engine / "run" / "runs" / str(rid)
    argv = json.dumps(["codex", "{brief}"])
    con.execute("INSERT INTO runs(run_id,owner_shell_id,registration_key,kind,label,argv,cwd,state,"
                "created_at,finished_at,terminal_json,evidence_path) VALUES(?,1,?,?, 'fixture',?,?,"
                "'done',?,?,'{}',?)", (rid, str(rid), kind, argv, worktree, age, age, str(path / "log")))
    if kind == "agent":
        con.execute("INSERT INTO run_agents(run_id,harness,requested_model,worktree,base_commit,"
                    "result_bytes,usage_json) VALUES(?,'codex','model',?,'commit',123,'{}')", (rid, worktree))
    if wake:
        key = f"run-{rid}-terminal"
        inbox = con.execute("INSERT INTO shell_messages(from_shell_id,to_shell_id,kind,body,dedupe_key,created_at) "
                            "VALUES(1,1,'result',?,?,?)", (body, key, age)).lastrowid
        message = con.execute("INSERT INTO wake_message(receiver_shell_id,message_kind,body,declared_type,idempotency_key,created_at) "
                              "VALUES(1,'result',?,'re-enter',?,?)", (body, key, age)).lastrowid
        con.execute("UPDATE runs SET inbox_message_id=?,message_id=? WHERE run_id=?", (inbox, message, rid))
    con.commit()
    return path


def body(con, rid, table="shell_messages"):
    link = "inbox_message_id" if table == "shell_messages" else "message_id"
    return con.execute(f"SELECT body FROM {table} JOIN runs ON {table}.message_id=runs.{link} WHERE run_id=?", (rid,)).fetchone()[0]


def expired(con, rid):
    for table in ("shell_messages", "wake_message"):
        assert body(con, rid, table) == f"Run {rid} (done): {managed_history.MARKER}"


class ScheduledHistoryTest(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(prefix="synthetic-retention-")
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        self.repo = self.root / "checkout"
        self.engine = self.repo / ".super-coder"
        self.engine.mkdir(parents=True)
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.env = mock.patch.dict(os.environ, {"HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state"),
                                              "SC_DB_BACKUP_DIR": str(self.root / "shared")})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.state = instance_state.resolve(instance_config=self.engine / "instance.json", id_factory=lambda: "b" * 32)
        self.database = self.state.database
        self.shared = self.root / "shared"
        self.shared.mkdir()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.con = db_driver.connect(self.database)
        self.addCleanup(self.con.close)
        apply_schema(self.con)
        seed(self.con)
        quiet = mock.patch.object(agent_evidence_retention, "process_alive", return_value=False)
        quiet.start()
        self.addCleanup(quiet.stop)

    def _snapshot(self, destination, con=None):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(snapshot.serialize_instance(con or self.con, now=EARLIER))

    def _backup(self, destination):
        with mock.patch.object(managed_history.policy, "utcnow", return_value=EARLIER):
            db_backup.write_backup(self.database, destination)

    def test_worker_first_and_later_passes_fairness_and_proof(self):
        # A non-agent page must advance. Newly appended IDs cannot keep the
        # old deferred page from being revisited.
        for rid in range(1, 34):
            run(self.con, self.engine, rid, kind="job", wake=False)
        evidence = run(self.con, self.engine, 34)
        evidence.mkdir(parents=True)
        (evidence / "log").write_text("synthetic old log")
        (evidence / "brief.md").write_text("synthetic old brief")
        (evidence / "unrelated.txt").write_text("durable unrelated evidence")
        (evidence / "meta.json").write_text(json.dumps({
            "run_id": 34, "kind": "agent", "cwd": str(self.repo / "agent-34"),
            "log": str(evidence / "log"), "cmd": ["codex", "{brief}"],
            "started_at": OLD, "finished_at": OLD,
            "agent": {"harness": "codex", "result": {"source": "file"}},
        }))
        run(self.con, self.engine, 35, age=SOON)
        run(self.con, self.engine, 36, kind="job")
        self.con.execute("INSERT INTO session_token_usage(harness,harness_session_ref,model,title,started_at,input_tokens,parser_version) "
                         "VALUES('codex','old','model','expired analytics',?,99,'2'),"
                         "('codex','soon','model','later analytics',?,101,'2')", (OLD, SOON))
        self.con.commit()
        self.state.backups.mkdir(mode=0o700)
        owned = self.shared / "owned.db"
        self._backup(owned)
        owned_mtime = owned.stat().st_mtime_ns
        foreign = self.shared / "foreign.db"
        with mock.patch.object(managed_history.policy, "utcnow", return_value=EARLIER):
            db_backup.write_backup(self.database, foreign, owner=self.root / "foreign-owner.db")
        unknown = self.shared / "shell_db.preupdate.20261220_120000.db"
        unknown.write_bytes(b"not an engine restore point")
        foreign_before = foreign.read_bytes()
        self._snapshot(self.state.snapshot)
        legacy = self.repo / ".sc-state" / "content.sql"
        self._snapshot(legacy)
        tracked = self.engine / "snapshot" / "content.sql"
        self._snapshot(tracked)
        subprocess.run(["git", "-C", str(self.repo), "add", "--", str(tracked)], check=True)
        tracked_before = tracked.read_bytes()
        # A marked stage for a registered destination is recoverable.
        stage = self.shared / ".sc-retention-abandoned"
        stage.mkdir(mode=0o700)
        info = stage.stat()
        (stage / ".sc-staging-owner").write_text(json.dumps({"destination": str(owned), "device": info.st_dev, "inode": info.st_ino}))
        (stage / owned.name).write_text("synthetic interrupted copy")
        # Canonical lock protects the API's snapshot/render pair.
        worker = conversation_retention.RetentionService(self.database, self.repo)
        clock = [NOW]
        passes = [0]
        real_tick = worker.owned_history.tick

        def tick(now):
            real_tick(now)
            passes[0] += 1
            if passes[0] == 1:
                self.assertEqual(self.con.execute("SELECT title FROM session_token_usage WHERE harness_session_ref='old'").fetchone()[0], None)
                self.assertEqual(body(self.con, 34), "private synthetic result")
            if passes[0] == 2:
                expired(self.con, 34)
                self.assertEqual(body(self.con, 35), "private synthetic result")
            if passes[0] == 12:
                clock[0] += timedelta(seconds=3)
            if passes[0] == 30:
                worker.stop()

        with mock.patch.object(worker.owned_history, "tick", side_effect=tick), \
             mock.patch.object(conversation_retention, "utcnow", side_effect=lambda: clock[0]), \
             mock.patch.object(worker.stopping, "wait", return_value=False):
            worker.run()
        self.assertEqual(passes[0], 30)
        self.assertFalse((evidence / "log").exists())
        self.assertFalse((evidence / "brief.md").exists())
        self.assertEqual((evidence / "unrelated.txt").read_text(), "durable unrelated evidence")
        expired(self.con, 34)
        expired(self.con, 35)
        self.assertEqual(body(self.con, 36), "private synthetic result")
        self.assertEqual(self.con.execute("SELECT sum(input_tokens) FROM session_token_usage").fetchone()[0], 200)
        self.assertEqual(self.con.execute("SELECT count(title) FROM session_token_usage").fetchone()[0], 0)
        self.assertEqual(self.con.execute("SELECT system_prompt FROM shells WHERE shell_id=1").fetchone()[0], "durable memory")
        self.assertEqual(self.con.execute("SELECT body FROM shell_messages WHERE message_id=1").fetchone()[0], "unrelated inbox")
        with closing(sqlite3.connect(owned)) as con:
            expired(con, 34)
            expired(con, 35)
            self.assertEqual(body(con, 36), "private synthetic result")
        for path in (self.state.snapshot, legacy):
            with closing(sqlite3.connect(":memory:")) as con:
                apply_schema(con)
                snapshot.load_generated_snapshot(con, path)
                expired(con, 34)
                expired(con, 35)
        self.assertEqual(owned.stat().st_mtime_ns, owned_mtime)
        self.assertIsNotNone(db_backup.registered_backup(owned, self.database))
        self.assertFalse(stage.exists())
        self.assertEqual(foreign.read_bytes(), foreign_before)
        self.assertEqual(tracked.read_bytes(), tracked_before)
        self.assertEqual(unknown.read_bytes(), b"not an engine restore point")
        self.assertIsNone(worker.owned_history.inventory)

    def test_detached_current_and_legacy_redaction_projection_and_idempotence(self):
        for floor in (None, "0303_conversation_live_steers.sql"):
            with self.subTest(floor=floor), closing(sqlite3.connect(":memory:")) as con:
                apply_schema(con, through=floor)
                seed(con)
                run(con, self.engine, 1)
                run(con, self.engine, 2, kind="job")
                run(con, self.engine, 3, age=SOON)
                run(con, self.engine, 4)
                run(con, self.engine, 5, kind="job", wake=False)
                # Ambiguous link and non-agent messages retain their content.
                con.execute("UPDATE runs SET inbox_message_id=(SELECT inbox_message_id FROM runs WHERE run_id=4),"
                            "message_id=(SELECT message_id FROM runs WHERE run_id=4) WHERE run_id=5")
                con.commit()
                path = self.root / f"snapshot-{floor}.sql"
                self._snapshot(path, con)
                mutations = set()

                def record(action, table, column, database, trigger):
                    if database == "main" and action in (sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE, sqlite3.SQLITE_INSERT):
                        mutations.add(table)
                    return sqlite3.SQLITE_OK

                con.set_authorizer(record)
                counts = managed_history.scrub(con, now=NOW)
                con.set_authorizer(None)
                self.assertEqual(counts["shell_messages"], 1)
                self.assertEqual(counts["wake_message"], 1)
                # Guard the snapshot's exact-PK projection against every SQL
                # mutation made by the detached scrub (including triggers).
                self.assertLessEqual(mutations & set(snapshot.PER_INSTANCE_TABLES),
                                     snapshot._REDACTED_TABLES | {"conversation_retired_sessions"})
                expired(con, 1)
                self.assertEqual(body(con, 2), "private synthetic result")
                self.assertEqual(body(con, 4), "private synthetic result")
                self.assertFalse(any(managed_history.scrub(con, now=NOW).values()))
                counts, entry = snapshot.maintain_snapshot(managed_history.OwnedCopy.attest(path), now=NOW)
                self.assertEqual(counts["wake_message"], 1)
                before = path.stat().st_ino
                counts, unchanged = snapshot.maintain_snapshot(entry, now=NOW)
                self.assertFalse(any(counts.values()))
                self.assertEqual(unchanged, entry)
                self.assertEqual(before, path.stat().st_ino)
                with closing(sqlite3.connect(":memory:")) as restored:
                    apply_schema(restored, through=floor)
                    snapshot.load_generated_snapshot(restored, path)
                    expired(restored, 1)
                    self.assertEqual(body(restored, 2), "private synthetic result")
                    self.assertEqual(body(restored, 4), "private synthetic result")
                    self.assertEqual(restored.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_live_lock_and_deferred_page_retry_with_wal_reader(self):
        run(self.con, self.engine, 1)
        worktree = str(self.repo / "agent-1")
        self.con.execute("INSERT INTO runs(run_id,owner_shell_id,registration_key,kind,label,argv,cwd,state,"
                         "created_at,evidence_path) VALUES(2,1,'continuation','agent','fixture','[]',?,'registered',?,?)",
                         (worktree, OLD, str(self.engine / "run" / "runs" / "2" / "log")))
        self.con.execute("INSERT INTO run_agents(run_id,harness,requested_model,worktree,base_commit,continues_run_id) "
                         "VALUES(2,'codex','model',?,'commit',1)", (worktree,))
        self.con.commit()
        scheduler = owned_history_scheduler.OwnedHistoryScheduler(self.database, self.repo, threading.Event())
        self.addCleanup(scheduler.close)
        scheduler.tick(NOW)
        self.assertEqual(body(self.con, 1), "private synthetic result")
        self.con.execute("UPDATE runs SET state='done',finished_at=?,terminal_json='{}' WHERE run_id=2", (OLD,))
        self.con.commit()
        # A writer lock is a bounded deferral, and the next page retry can
        # expire content even if an old reader temporarily pins WAL frames.
        self.con.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        try:
            with self.assertRaises(sqlite3.OperationalError):
                scheduler._agents(NOW)
        finally:
            self.con.rollback()
        self.assertLess(time.monotonic() - started, 4)
        with closing(sqlite3.connect(self.database)) as reader:
            reader.execute("BEGIN")
            self.assertEqual(body(reader, 1), "private synthetic result")
            scheduler.tick(NOW)
            expired(self.con, 1)
            self.assertEqual(body(reader, 1), "private synthetic result")
            reader.rollback()
        scheduler.tick(NOW)
        wal = Path(str(self.database) + "-wal")
        self.assertTrue(not wal.exists() or wal.stat().st_size == 0)

    def test_backup_creation_restore_and_legacy_adoption_recovery(self):
        scheduler = owned_history_scheduler.OwnedHistoryScheduler(self.database, self.repo, threading.Event())
        self.addCleanup(scheduler.close)
        self.state.backups.mkdir(mode=0o700)
        for floor in (None, "0303_conversation_live_steers.sql"):
            with self.subTest(floor=floor):
                source = self.root / f"source-{floor}.db"
                with closing(sqlite3.connect(source)) as con:
                    apply_schema(con, through=floor)
                    seed(con)
                    run(con, self.engine, 1)
                    run(con, self.engine, 2, age=SOON)
                    con.execute("INSERT OR IGNORE INTO schema_migrations(filename) VALUES('0303_conversation_live_steers.sql')")
                    con.commit()
                created = self.shared / f"created-{floor}.db"
                with mock.patch.object(managed_history.policy, "utcnow", return_value=NOW):
                    db_backup.write_backup(source, created, owner=self.database)
                with closing(sqlite3.connect(created)) as con:
                    expired(con, 1)
                    self.assertEqual(body(con, 2), "private synthetic result")
                # No live or detached scheduler has to run before restore.
                restored_path = self.root / f"restored-{floor}.db"
                with mock.patch.object(rollback, "DB_PATH", restored_path),                      mock.patch.object(managed_history.policy, "utcnow", return_value=NOW + timedelta(seconds=3)):
                    rollback.restore_db(created)
                with closing(sqlite3.connect(restored_path)) as con:
                    expired(con, 1)
                    expired(con, 2)
                    self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])
                    self.assertEqual("content_expired_at" in managed_history.columns(con, "conversation_messages"), floor is None)
                # A legacy, unsigned copy in the validated private instance
                # namespace carries an engine migration ledger.
                legacy = self.state.backups / ("shell_db.prerebuild.20261120_120000.db" if floor else "shell_db.prerebuild.20261120_120001.db")
                with closing(sqlite3.connect(source)) as con, closing(sqlite3.connect(legacy)) as dest:
                    con.backup(dest)
                original_mtime = legacy.stat().st_mtime_ns
                with db_backup.backup_lock(legacy.parent):
                    with self.assertRaises(BlockingIOError):
                        scheduler._maintain("backup", legacy, self.state.backups, NOW)
                self.assertIsNone(db_backup.registered_backup(legacy, self.database))
                self.assertTrue(scheduler._maintain("backup", legacy, self.state.backups, NOW))
                entry = db_backup.registered_backup(legacy, self.database)
                self.assertIsNotNone(entry)
                # Interrupt after both old/new identities are durable but
                # before the DB replacement. The old identity must still work.
                real_publish = managed_history.publish

                def interrupted(candidate, destination, **kwargs):
                    if destination == legacy:
                        raise OSError("synthetic interrupted publication")
                    return real_publish(candidate, destination, **kwargs)

                with mock.patch.object(managed_history, "publish", side_effect=interrupted):
                    with self.assertRaises(OSError):
                        db_backup.maintain_backup(entry, self.database, now=NOW + timedelta(seconds=3))
                self.assertEqual(db_backup.registered_backup(legacy, self.database), entry)
                counts, updated = db_backup.maintain_backup(entry, self.database, now=NOW + timedelta(seconds=3))
                self.assertEqual(counts["wake_message"], 1)
                self.assertEqual(legacy.stat().st_mtime_ns, original_mtime)
                self.assertEqual(db_backup.registered_backup(legacy, self.database), updated)
                with closing(sqlite3.connect(legacy)) as con:
                    expired(con, 1)
                    expired(con, 2)
                receipt = db_backup._receipt(legacy).read_bytes()
                counts, same = db_backup.maintain_backup(updated, self.database, now=NOW + timedelta(seconds=3))
                self.assertFalse(any(counts.values()))
                self.assertEqual(same, updated)
                self.assertEqual(db_backup._receipt(legacy).read_bytes(), receipt)

    def test_copy_lock_contention_and_bounded_streaming(self):
        # 12 MiB of expired payload, kept on disk and streamed by the actual
        # scheduled snapshot maintenance path.
        run(self.con, self.engine, 1, body="x" * (128 * 1024))
        for rid in range(2, 49):
            run(self.con, self.engine, rid, body="x" * (128 * 1024))
        self._snapshot(self.state.snapshot)
        scheduler = owned_history_scheduler.OwnedHistoryScheduler(self.database, self.repo, threading.Event())
        self.addCleanup(scheduler.close)
        before = self.state.snapshot.stat().st_ino
        with artifact_policy.content_write_lock(repo_root=self.repo):
            with self.assertRaises(BlockingIOError):
                scheduler._maintain("snapshot", self.state.snapshot, self.state.backups, NOW)
        self.assertEqual(before, self.state.snapshot.stat().st_ino)
        start = time.monotonic()
        tracemalloc.start()
        try:
            with managed_history.maintenance_budget(scheduler.stop, 30):
                self.assertTrue(scheduler._maintain("snapshot", self.state.snapshot, self.state.backups, NOW))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        print(f"synthetic snapshot maintenance elapsed={time.monotonic() - start:.3f}s traced_peak={peak} bytes", flush=True)
        self.assertLess(peak, 8 * 1024 * 1024)
        self.assertNotEqual(before, self.state.snapshot.stat().st_ino)
        self.assertFalse(scheduler._maintain("snapshot", self.state.snapshot, self.state.backups, NOW))


if __name__ == "__main__":
    unittest.main()
