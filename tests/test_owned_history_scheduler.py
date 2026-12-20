"""Synthetic production retention worker, detached copies and ownership fences."""
from __future__ import annotations

import json
import os
import queue
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
import tracemalloc
import unittest
from contextlib import closing
from datetime import UTC, datetime, timedelta
from fcntl import LOCK_EX, LOCK_SH, flock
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

    def test_sparse_ledger_catches_up_on_first_pass(self):
        self.con.executemany(
            "INSERT INTO runs(run_id,owner_shell_id,registration_key,kind,label,argv,cwd,state,"
            "created_at,finished_at,terminal_json,evidence_path) VALUES(?,1,?,'job','fixture','[]',"
            "'/synthetic','done',?,?,'{}','/synthetic/log')",
            ((rid, str(rid), OLD, OLD) for rid in range(1, 50_001)),
        )
        self.con.commit()
        run(self.con, self.engine, 50_001)
        scheduler = owned_history_scheduler.OwnedHistoryScheduler(self.database, self.repo, threading.Event())
        self.addCleanup(scheduler.close)
        batch = agent_evidence_retention.run_batch
        steps = 0

        def measured(con, *args, **kwargs):
            def count():
                nonlocal steps
                steps += 1
                return 0
            con.set_progress_handler(count, 1)
            try:
                return batch(con, *args, **kwargs)
            finally:
                con.set_progress_handler(None, 0)

        with mock.patch.object(agent_evidence_retention, "run_batch", side_effect=measured):
            scheduler._agents(NOW)
        expired(self.con, 50_001)
        self.assertLess(steps, 2_000)
        self.assertIsNone(scheduler.agent_ceiling)
        print(f"50,000 ordinary jobs and one agent: {steps} VM instructions", flush=True)
        # An idle repeat must not publish a cursor or rewrite a wake body.
        scheduler._agents(NOW)
        self.assertFalse((self.state.root / "agent-retention-progress.json").exists())

    def test_dense_ledger_resumes_across_restarts_and_failed_rows(self):
        for rid in range(1, 601):
            run(self.con, self.engine, rid)
        candidate = agent_evidence_retention._candidate
        failures = []

        def damaged(con, rid):
            if rid == 1:
                failures.append(rid)
                raise sqlite3.OperationalError("synthetic persistent row failure")
            return candidate(con, rid)

        progress = self.state.root / "agent-retention-progress.json"
        with mock.patch.object(agent_evidence_retention, "_candidate", side_effect=damaged):
            previous = 0
            for restart in range(20):
                scheduler = owned_history_scheduler.OwnedHistoryScheduler(self.database, self.repo, threading.Event())
                scheduler._agents(NOW)
                # Each restart adds another due row. The original ceiling stays
                # fixed so continual growth cannot prevent retrying row 1.
                last_id = 601 + restart
                run(self.con, self.engine, last_id)
                saved = json.loads(progress.read_text())
                scheduler.close()
                if saved["ceiling"] is None:
                    break
                self.assertEqual(saved["ceiling"], 600)
                self.assertGreater(saved["cursor"], previous)
                self.assertLessEqual(saved["cursor"] - previous, 256)
                expired(self.con, saved["cursor"])
                previous = saved["cursor"]
            else:
                self.fail("persisted agent pass did not complete across restarts")
            self.assertGreaterEqual(restart + 1, 3)
            self.assertEqual(failures, [1])
            expired(self.con, 600)
            self.assertEqual(body(self.con, 1), "private synthetic result")
            scheduler = owned_history_scheduler.OwnedHistoryScheduler(self.database, self.repo, threading.Event())
            self.addCleanup(scheduler.close)
            scheduler._agents(NOW)
            self.assertEqual(failures, [1, 1])
            self.assertIsNotNone(scheduler.agent_ceiling)
            # Run the production gap between ordinary sweeps with a synthetic
            # monotonic clock. Every catch-up slice waits, stays bounded, and
            # calls only agent work, preserving the ordinary sweep cadence.
            clock = [0.0]
            delays = []

            def wait(seconds):
                delays.append(seconds)
                clock[0] += seconds
                return scheduler.stop.is_set()

            with mock.patch.object(owned_history_scheduler.time, "monotonic", side_effect=lambda: clock[0]), \
                 mock.patch.object(scheduler.stop, "wait", side_effect=wait), \
                 mock.patch.object(scheduler, "_analytics") as analytics_tick, \
                 mock.patch.object(scheduler, "_copies") as copy_tick:
                scheduler.wait_for_next_sweep(60, lambda: NOW)
            self.assertEqual(clock[0], 60)
            self.assertGreater(len(delays), 1)
            self.assertTrue(all(delay >= owned_history_scheduler.AGENT_BACKLOG_DELAY for delay in delays))
            analytics_tick.assert_not_called()
            copy_tick.assert_not_called()
            self.assertIsNone(scheduler.agent_ceiling)
            expired(self.con, last_id)
        # The same failed row is retried and becomes eligible after recovery.
        scheduler._agents(NOW)
        expired(self.con, 1)

    def test_failed_page_advances_and_retries_next_pass(self):
        for rid in range(1, 71):
            run(self.con, self.engine, rid)
        scheduler = owned_history_scheduler.OwnedHistoryScheduler(self.database, self.repo, threading.Event())
        self.addCleanup(scheduler.close)
        batch = agent_evidence_retention.run_batch
        failed = []

        def broken_page(con, *args, **kwargs):
            if kwargs["after_run_id"] == 0:
                failed.append(0)
                raise sqlite3.OperationalError("synthetic persistent page failure")
            return batch(con, *args, **kwargs)

        with mock.patch.object(agent_evidence_retention, "run_batch", side_effect=broken_page):
            scheduler._agents(NOW)
            scheduler._agents(NOW)
            self.assertEqual(failed, [0, 0])
            self.assertEqual(body(self.con, 1), "private synthetic result")
            expired(self.con, 70)
        scheduler._agents(NOW)
        expired(self.con, 1)

    def test_agent_progress_survives_partial_page_shutdown_and_identity_change(self):
        for rid in range(1, 41):
            run(self.con, self.engine, rid)
        stop = threading.Event()
        scheduler = owned_history_scheduler.OwnedHistoryScheduler(self.database, self.repo, stop)
        expire = agent_evidence_retention._expire_agent

        def stop_after(con, engine, rid, boundary, counts):
            expire(con, engine, rid, boundary, counts)
            if rid == 5:
                stop.set()

        with mock.patch.object(agent_evidence_retention, "_expire_agent", side_effect=stop_after):
            scheduler._agents(NOW)
        self.assertEqual(scheduler.agent_cursor, 5)
        self.assertEqual(scheduler.agent_ceiling, 40)
        scheduler.close()
        with mock.patch.object(agent_evidence_retention, "_expire_agent", wraps=expire) as attempts:
            resumed = owned_history_scheduler.OwnedHistoryScheduler(self.database, self.repo, threading.Event())
            resumed._agents(NOW)
            self.assertEqual(attempts.call_args_list[0].args[2], 6)
            self.assertIsNone(resumed.agent_ceiling)
            expired(self.con, 40)
            resumed.close()
        # A stale hint from a different DB inode cannot skip restored rows.
        progress = self.state.root / "agent-retention-progress.json"
        saved = json.loads(progress.read_text())
        saved.update(cursor=39, ceiling=40)
        saved["identity"]["database"][1] += 1
        progress.write_text(json.dumps(saved))
        with mock.patch.object(agent_evidence_retention, "_expire_agent", wraps=expire) as attempts:
            restored = owned_history_scheduler.OwnedHistoryScheduler(self.database, self.repo, threading.Event())
            restored._agents(NOW)
            self.assertEqual(attempts.call_args_list[0].args[2], 1)
            restored.close()


    def test_worker_first_and_later_passes_fairness_and_proof(self):
        # Non-agent jobs do not consume the indexed agent page.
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
        real_copies = worker.owned_history._copies
        copy_ticks = queue.Queue()

        def observed_copy(now):
            try:
                return real_copies(now)
            finally:
                copy_ticks.put(now)

        def tick(now):
            real_tick(now)
            # The actual independent worker is deliberately scheduled with a
            # short synthetic wait. Synchronize on completion, not a race
            # between the test's accelerated clock and the background thread.
            while copy_ticks.get(timeout=5) < now:
                pass
            passes[0] += 1
            if passes[0] == 1:
                self.assertEqual(self.con.execute("SELECT title FROM session_token_usage WHERE harness_session_ref='old'").fetchone()[0], None)
                expired(self.con, 34)
            if passes[0] == 2:
                expired(self.con, 34)
                self.assertEqual(body(self.con, 35), "private synthetic result")
            if passes[0] == 12:
                clock[0] += timedelta(minutes=1)
            if passes[0] == 30:
                worker.stop()

        with mock.patch.object(worker.owned_history, "tick", side_effect=tick), \
             mock.patch.object(worker.owned_history, "_copies", side_effect=observed_copy), \
             mock.patch.object(owned_history_scheduler, "COPY_BACKLOG_DELAY", 0.01), \
             mock.patch.object(owned_history_scheduler, "COPY_IDLE_SECONDS", 0.01), \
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
            scheduler._agents(NOW)
            self.assertEqual(body(self.con, 1), "private synthetic result")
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

    def test_original_content_lock_upgrade_preserves_inode_and_ownership(self):
        run(self.con, self.engine, 1)
        self._snapshot(self.state.snapshot)
        lock = self.state.snapshot_lock
        old_umask = os.umask(0o002)
        try:
            with lock.open("a+") as original:
                flock(original.fileno(), LOCK_EX)
                self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o664)
                inode = lock.stat().st_ino
                with (self.assertRaises(BlockingIOError),
                      artifact_policy.content_write_lock(repo_root=self.repo, blocking=False)):
                    self.fail("original lock must exclude the new owner")
                self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o664)
        finally:
            os.umask(old_umask)
        with artifact_policy.content_write_lock(repo_root=self.repo):
            self.assertEqual(lock.stat().st_ino, inode)
            self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o600)
        scheduler = owned_history_scheduler.OwnedHistoryScheduler(self.database, self.repo, threading.Event())
        self.addCleanup(scheduler.close)
        self.assertTrue(scheduler._maintain("snapshot", self.state.snapshot, self.state.backups, NOW))
        with closing(sqlite3.connect(":memory:")) as restored:
            apply_schema(restored)
            snapshot.load_generated_snapshot(restored, self.state.snapshot)
            expired(restored, 1)
        # Other lock types stay strict, and links or foreign ownership may
        # never be repaired merely because the name is the content lock.
        unrelated = self.state.root / "unrelated.lock"
        unrelated.write_text("fixture")
        unrelated.chmod(0o664)
        with (self.assertRaises(ValueError), managed_history.copy_lock(unrelated, legacy_content_lock=True)):
            self.fail("unrelated lock must not be upgraded")
        lock.chmod(0o664)
        with (mock.patch.object(managed_history.os, "getuid", return_value=os.getuid() + 1),
              self.assertRaises(ValueError), artifact_policy.content_write_lock(repo_root=self.repo)):
            self.fail("foreign owner must not be upgraded")
        alias = self.state.root / "hardlink"
        os.link(lock, alias)
        with (self.assertRaises(ValueError), artifact_policy.content_write_lock(repo_root=self.repo)):
            self.fail("hardlinked lock must not be upgraded")
        self.assertEqual(stat.S_IMODE(alias.stat().st_mode), 0o664)
        alias.unlink()
        lock.unlink()
        lock.symlink_to(unrelated)
        with (self.assertRaises(OSError), artifact_policy.content_write_lock(repo_root=self.repo)):
            self.fail("symlinked lock must not be upgraded")
        self.assertEqual(stat.S_IMODE(unrelated.stat().st_mode), 0o664)
        self.assertEqual(unrelated.read_text(), "fixture")

    def test_slow_copy_finishes_beyond_old_budget_while_live_work_continues(self):
        run(self.con, self.engine, 1)
        chat = "cv_" + "4" * 32
        self.con.execute("INSERT INTO conversations(conversation_id,shell_id,owner_user_id,harness,worktree,"
                         "creation_idempotency_key,creation_request_hash,created_at) VALUES(?,1,1,'codex',?,'create','hash',?)",
                         (chat, str(self.repo), OLD))
        message = self.con.execute("INSERT INTO conversation_messages(conversation_id,sender_kind,sender_ref,message_kind,"
                                   "body,idempotency_key,request_hash,state,created_at,completed_at) "
                                   "VALUES(?,'user','1','prompt','old chat','message','hash','completed',?,?)", (chat, OLD, OLD)).lastrowid
        self.con.commit()
        owned = self.shared / "slow.db"
        self._backup(owned)
        worker = conversation_retention.RetentionService(self.database, self.repo)
        scheduler = worker.owned_history
        started, release, completed, live_done = (threading.Event() for _ in range(4))
        original_copy = managed_history.copy_bytes
        original_maintain = scheduler._maintain
        original_tick = scheduler.tick
        original_sweeps = worker._run_sweeps
        monotonic = time.monotonic
        offset = [0.0]

        def clock():
            return monotonic() + (offset[0] if threading.current_thread() is scheduler.copy_thread else 0)

        def slow_copy(source, output):
            started.set()
            if not release.wait(5):
                raise TimeoutError("synthetic copy release missing")
            offset[0] = 13.0
            original_copy(source, output)

        def observe(kind, path, local, now):
            try:
                return original_maintain(kind, path, local, now)
            finally:
                if path == owned:
                    completed.set()

        def sweeps():
            # Ensure the actual copy is paused before the ordinary worker
            # enters its production sweep loop.
            if started.wait(5):
                original_sweeps()

        def tick(now):
            original_tick(now)
            live_done.set()

        with mock.patch.object(managed_history.time, "monotonic", side_effect=clock), \
             mock.patch.object(managed_history, "copy_bytes", side_effect=slow_copy), \
             mock.patch.object(scheduler, "_maintain", side_effect=observe), \
             mock.patch.object(scheduler, "tick", side_effect=tick), \
             mock.patch.object(worker, "_run_sweeps", side_effect=sweeps), \
             mock.patch.object(conversation_retention, "utcnow", return_value=NOW):
            worker.start()
            try:
                self.assertTrue(started.wait(5))
                self.assertTrue(live_done.wait(5))
                expired(self.con, 1)
                self.assertEqual(self.con.execute("SELECT body FROM conversation_messages WHERE message_id=?", (message,)).fetchone()[0], managed_history.MARKER)
                with closing(sqlite3.connect(owned)) as saved:
                    self.assertEqual(body(saved, 1), "private synthetic result")
                release.set()
                self.assertTrue(completed.wait(5))
                with closing(sqlite3.connect(owned)) as saved:
                    expired(saved, 1)
            finally:
                release.set()
                worker.stop()
                worker.join(5)
                self.assertFalse(worker.is_alive())
        self.assertIsNotNone(db_backup.registered_backup(owned, self.database))

    def test_slow_copy_cancels_for_shutdown_and_foreground_then_retries(self):
        run(self.con, self.engine, 1)
        owned = self.shared / "cancelled.db"
        self._backup(owned)
        inode = owned.stat().st_ino
        receipt = db_backup._receipt(owned).read_bytes()
        original_copy = managed_history.copy_bytes
        def attempt_cancel(foreground):
            started, release, finished = threading.Event(), threading.Event(), threading.Event()
            scheduler = owned_history_scheduler.OwnedHistoryScheduler(self.database, self.repo, threading.Event())
            original_maintain = scheduler._maintain

            def delayed(source, output):
                started.set()
                if not release.wait(5):
                    raise TimeoutError("synthetic copy release missing")
                # Let the throttled foreground-intent probe become due.
                time.sleep(0.12)
                original_copy(source, output)

            def observe(kind, path, local, now):
                try:
                    return original_maintain(kind, path, local, now)
                finally:
                    if path == owned:
                        finished.set()

            with mock.patch.object(managed_history, "copy_bytes", side_effect=delayed), \
                 mock.patch.object(scheduler, "_maintain", side_effect=observe):
                scheduler.start_copies(lambda: NOW)
                try:
                    self.assertTrue(started.wait(5))
                    if foreground:
                        announced, acquired = threading.Event(), threading.Event()
                        intent = self.shared / ".sc-backup.lock.foreground"

                        def writer():
                            # Announce intent before the actual blocking
                            # foreground writer acquisition, as the API does.
                            with managed_history._copy_locked_file(intent, LOCK_SH):
                                announced.set()
                                with db_backup.backup_lock(self.shared):
                                    acquired.set()

                        thread = threading.Thread(target=writer)
                        thread.start()
                        try:
                            self.assertTrue(announced.wait(5))
                            self.assertFalse(acquired.is_set())
                            release.set()
                            self.assertTrue(acquired.wait(5))
                            self.assertTrue(finished.wait(5))
                        finally:
                            release.set()
                            thread.join(5)
                            self.assertFalse(thread.is_alive())
                    else:
                        scheduler.stop.set()
                        release.set()
                        self.assertTrue(finished.wait(5))
                finally:
                    release.set()
                    scheduler.close()
            self.assertEqual(owned.stat().st_ino, inode)
            self.assertEqual(db_backup._receipt(owned).read_bytes(), receipt)
            self.assertFalse(tuple(self.shared.glob(".sc-retention-*")))
            with closing(sqlite3.connect(owned)) as saved:
                self.assertEqual(body(saved, 1), "private synthetic result")
        for foreground in (False, True):
            attempt_cancel(foreground)
        retry = owned_history_scheduler.OwnedHistoryScheduler(self.database, self.repo, threading.Event())
        self.addCleanup(retry.close)
        for _ in range(10):
            retry._copies(NOW)
        with closing(sqlite3.connect(owned)) as saved:
            expired(saved, 1)

    def test_large_shared_inventory_does_not_delay_snapshot_or_known_backup(self):
        run(self.con, self.engine, 1, age=SOON)
        owned = self.shared / "owned.db"
        self._backup(owned)
        self._snapshot(self.state.snapshot)
        self.state.backups.mkdir(mode=0o700)
        local = self.state.backups / "local.db"
        self._backup(local)
        # Many unrelated entries occupy the shared scan. A previously verified
        # shared backup and separately managed snapshot/private backup must
        # still be revisited independently of the directory's end.
        for index in range(1500):
            (self.shared / f"unrelated-{index}").touch()
        scheduler = owned_history_scheduler.OwnedHistoryScheduler(self.database, self.repo, threading.Event())
        self.addCleanup(scheduler.close)
        # Prime the known shared receipt through the actual ownership check,
        # regardless of the filesystem's directory iteration order.
        scheduler._maintain("backup", owned, self.state.backups, NOW)
        for _ in range(8):
            scheduler._copies(NOW)
        with closing(sqlite3.connect(owned)) as saved:
            self.assertEqual(body(saved, 1), "private synthetic result")
        later = NOW + timedelta(minutes=1)
        for _ in range(12):
            scheduler._copies(later)
        for path in (owned, local):
            with closing(sqlite3.connect(path)) as saved:
                expired(saved, 1)
        with closing(sqlite3.connect(":memory:")) as saved:
            apply_schema(saved)
            snapshot.load_generated_snapshot(saved, self.state.snapshot)
            expired(saved, 1)
        self.assertTrue(any(getattr(stream, "path", None) == self.shared and stream.scan is not None
                            for stream in scheduler.inventory))

    def _large_document_snapshot(self):
        run(self.con, self.engine, 1)
        chat = "cv_" + "5" * 32
        self.con.execute("INSERT INTO conversations(conversation_id,shell_id,owner_user_id,harness,worktree,"
                         "creation_idempotency_key,creation_request_hash,created_at) VALUES(?,1,1,'codex',?,'create','hash',?)",
                         (chat, str(self.repo), OLD))
        prompt = self.con.execute("INSERT INTO conversation_messages(conversation_id,sender_kind,sender_ref,message_kind,"
                                   "body,idempotency_key,request_hash,state,created_at,completed_at) "
                                   "VALUES(?,'user','1','prompt','old prompt','message','hash','completed',?,?)", (chat, OLD, OLD)).lastrowid
        # Consecutive escaped quotes cross chunk boundaries. CRLF, a bare CR,
        # Unicode and SQL-looking text all belong to the unchanged literal.
        document = "x" * (17 * 1024 * 1024) + "'" * 65_537 + "\r\n-- durable; DELETE FROM runs;\r雪\nend-marker"
        doc_id = self.con.execute("INSERT INTO documents(feature_id,kind,seq,title,body,render_path) "
                                  "VALUES(NULL,'spec',1,'test',?,NULL)", (document,)).lastrowid
        self.con.commit()
        self._snapshot(self.state.snapshot)
        row = self.con.execute("SELECT * FROM documents WHERE document_id=?", (doc_id,)).fetchone()
        statement = snapshot._insert_line("documents", snapshot._table_columns(self.con, "documents"), row).encode("utf-8")
        return prompt, doc_id, document, statement

    def test_oversized_document_does_not_block_chat_or_agent_expiry(self):
        prompt, doc_id, document, statement = self._large_document_snapshot()
        self.assertTrue(statement in self.state.snapshot.read_bytes(), "document SQL statement changed")
        scheduler = owned_history_scheduler.OwnedHistoryScheduler(self.database, self.repo, threading.Event())
        self.addCleanup(scheduler.close)
        tracemalloc.start()
        try:
            scheduler._copies(NOW)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        inode = self.state.snapshot.stat().st_ino
        for tick in (NOW + timedelta(minutes=2), NOW + timedelta(minutes=4)):
            scheduler._copies(tick)
        self.assertEqual(self.state.snapshot.stat().st_ino, inode)
        self.assertTrue(statement in self.state.snapshot.read_bytes(), "document SQL statement changed")
        with closing(sqlite3.connect(":memory:")) as saved:
            apply_schema(saved)
            snapshot.load_generated_snapshot(saved, self.state.snapshot)
            expired(saved, 1)
            self.assertEqual(saved.execute("SELECT body FROM conversation_messages WHERE message_id=?", (prompt,)).fetchone()[0], managed_history.MARKER)
            self.assertEqual(saved.execute("SELECT body FROM documents WHERE document_id=?", (doc_id,)).fetchone()[0], document)
            self.assertEqual(saved.execute("PRAGMA foreign_key_check").fetchall(), [])
        print(f"17 MiB document maintenance traced peak={peak} bytes", flush=True)
        self.assertLess(peak, 8 * 1024 * 1024)

    def test_malformed_large_document_never_publishes_partial_redaction(self):
        _, doc_id, _, statement = self._large_document_snapshot()
        original = self.state.snapshot.read_bytes()
        self.assertTrue(statement in original, "document SQL statement missing")
        suffix = b"end-marker', NULL,"
        self.assertTrue(suffix in statement)
        variants = {
            "expression": (suffix, b"end-marker' || 'expression', NULL,"),
            "nul": (suffix, b"end-\x00marker', NULL,"),
            "utf8": (suffix, b"end-\xffmarker', NULL,"),
            "unterminated": (suffix, b"end-marker, NULL,"),
            "foreign-key": (f"VALUES ({doc_id}, NULL,".encode(), f"VALUES ({doc_id}, 999999,".encode()),
        }
        for name in (*variants, "trailing-sql"):
            with self.subTest(name=name):
                if name == "trailing-sql":
                    malformed = statement + b" ATTACH DATABASE ':memory:' AS forbidden;"
                else:
                    old, new = variants[name]
                    self.assertTrue(old in statement)
                    malformed = statement.replace(old, new, 1)
                content = original.replace(statement, malformed, 1)
                self.assertTrue(content != original)
                self.state.snapshot.write_bytes(content)
                before = self.state.snapshot.stat()
                entry = managed_history.OwnedCopy.attest(self.state.snapshot)
                with (managed_history.maintenance_budget(threading.Event()),
                      self.assertRaises((ValueError, sqlite3.Error))):
                    snapshot.maintain_snapshot(entry, now=NOW)
                after = self.state.snapshot.stat()
                self.assertEqual((after.st_ino, after.st_mtime_ns), (before.st_ino, before.st_mtime_ns))
                self.assertTrue(self.state.snapshot.read_bytes() == content, "failed projection changed source")
                self.assertFalse(tuple(self.state.root.glob(".sc-retention-*")))

    def test_large_document_projection_cancellation_is_atomic(self):
        self._large_document_snapshot()
        original = self.state.snapshot.read_bytes()
        initial = self.state.snapshot.stat()
        stop = threading.Event()
        feed = snapshot._ProjectedStatement.feed

        def cancel(state, *args, **kwargs):
            result = feed(state, *args, **kwargs)
            if state.projected and state.raw_size > 1024 * 1024:
                stop.set()
            return result

        with (mock.patch.object(snapshot._ProjectedStatement, "feed", cancel),
              managed_history.maintenance_budget(stop), self.assertRaises((TimeoutError, sqlite3.Error))):
            snapshot.maintain_snapshot(managed_history.OwnedCopy.attest(self.state.snapshot), now=NOW)
        self.assertTrue(stop.is_set())
        self.assertEqual(self.state.snapshot.stat().st_ino, initial.st_ino)
        self.assertTrue(self.state.snapshot.read_bytes() == original, "cancelled projection changed source")
        self.assertFalse(tuple(self.state.root.glob(".sc-retention-*")))

    def test_document_projection_refuses_schema_dependencies(self):
        with closing(sqlite3.connect(":memory:")) as con:
            apply_schema(con)
            snapshot._guard_document_projection(con)
            con.execute("CREATE INDEX document_body_dependency ON documents(body)")
            with self.assertRaises(ValueError):
                snapshot._guard_document_projection(con)

    def test_large_legacy_batched_document_projection_preserves_columns_and_rows(self):
        prompt, doc_id, document, statement = self._large_document_snapshot()
        # Legacy generated SQL accepts batched VALUES and older saved column
        # lists. Exercise a reordered body column, two literal rows and a
        # second quoted value rather than trusting a fixed modern row offset.
        cols = '("body", "document_id", "feature_id", "kind", "seq", "title", "render_path")'
        batched = (f'INSERT INTO "documents" {cols} VALUES '
                   f"({snapshot.quote(document)}, {doc_id}, NULL, 'spec', 1, 'test', NULL),\n"
                   f"('second''s body', {doc_id + 1}, NULL, 'doc', 1, 'second', NULL);").encode()
        original = self.state.snapshot.read_bytes()
        self.assertTrue(statement in original, "document SQL statement missing")
        self.state.snapshot.write_bytes(original.replace(statement, batched, 1))
        with managed_history.maintenance_budget(threading.Event()):
            counts, _ = snapshot.maintain_snapshot(managed_history.OwnedCopy.attest(self.state.snapshot), now=NOW)
        self.assertEqual(counts["conversation_messages"], 1)
        self.assertTrue(batched in self.state.snapshot.read_bytes(), "batched document SQL changed")
        with closing(sqlite3.connect(":memory:")) as saved:
            apply_schema(saved)
            snapshot.load_generated_snapshot(saved, self.state.snapshot)
            expired(saved, 1)
            self.assertEqual(saved.execute("SELECT body FROM conversation_messages WHERE message_id=?", (prompt,)).fetchone()[0], managed_history.MARKER)
            self.assertEqual(saved.execute("SELECT body FROM documents WHERE document_id=?", (doc_id,)).fetchone()[0], document)
            self.assertEqual(saved.execute("SELECT body FROM documents WHERE document_id=?", (doc_id + 1,)).fetchone()[0], "second's body")

    def test_valid_snapshot_statement_over_old_limit(self):
        run(self.con, self.engine, 1, body="x" * (9 * 1024 * 1024))
        self._snapshot(self.state.snapshot)
        scheduler = owned_history_scheduler.OwnedHistoryScheduler(self.database, self.repo, threading.Event())
        self.addCleanup(scheduler.close)
        tracemalloc.start()
        try:
            scheduler._copies(NOW)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        with closing(sqlite3.connect(":memory:")) as saved:
            apply_schema(saved)
            snapshot.load_generated_snapshot(saved, self.state.snapshot)
            expired(saved, 1)
        print(f"9 MiB statement fixture traced peak={peak} bytes", flush=True)
        self.assertLess(peak, 128 * 1024 * 1024)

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
        with artifact_policy.content_write_lock(repo_root=self.repo), self.assertRaises(BlockingIOError):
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
