"""Engine retention on synthetic on-disk databases and upload trees."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import threading
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_conversation_schema import MIGRATIONS, apply_schema

sys.path.insert(0, str(MIGRATIONS.parent / "scripts"))
import conversation_boot
import conversation_retention as retention
import conversation_uploads
import db_driver
import snapshot
import sprint_runtime
from conversation_broker import BrokerError, BrokerStore

NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)
OLD = "2026-11-20T13:00:00+01:00"  # Exactly thirty days, in another offset.
FRESH = "2026-11-20 12:00:01"
CHAT = "cv_" + "1" * 32


def seed(con):
    con.execute("INSERT INTO users(user_id,username) VALUES(1,'synthetic')")
    con.execute(
        "INSERT INTO shells(shell_id,user_id,display_name,shortname,flavor,system_prompt) "
        "VALUES(1,1,'Retain','dev','dev','durable shell memory')"
    )
    con.execute(
        "INSERT INTO conversations(conversation_id,shell_id,owner_user_id,harness,worktree,"
        "creation_idempotency_key,creation_request_hash,title,created_at,starred,harness_session_ref) "
        "VALUES(?,1,1,'codex','/synthetic','create','hash','old title',?,1,'old-native')",
        (CHAT, OLD),
    )
    con.execute("INSERT INTO active_shell_chats(shell_id,chat_id) VALUES(1,?)", (CHAT,))
    con.commit()


@pytest.fixture
def database(tmp_path):
    with closing(db_driver.connect(tmp_path / "synthetic.db")) as con:
        apply_schema(con)
        seed(con)
        yield con


def message(con, body, date, *, state="completed", sender="user"):
    terminal = state in ("completed", "failed", "cancelled")
    digest = hashlib.sha256(body.encode()).hexdigest()
    return con.execute(
        "INSERT INTO conversation_messages(conversation_id,sender_kind,sender_ref,"
        "message_kind,body,idempotency_key,request_hash,state,created_at,completed_at) "
        "VALUES(?,?,'1','prompt',?,?,?, ?,?,?)",
        (
            CHAT,
            sender,
            body,
            "key-" + digest,
            digest,
            state,
            date,
            date if terminal else None,
        ),
    ).lastrowid


def event(con, sequence, kind, payload, date, *, msg=None, run=None):
    con.execute(
        "INSERT INTO conversation_events(conversation_id,sequence,event_type,payload,"
        "message_id,run_id,created_at) VALUES(?,?,?,?,?,?,?)",
        (CHAT, sequence, kind, json.dumps(payload), msg, run, date),
    )


def terminal_run(con, msg, date=OLD):
    return con.execute(
        "INSERT INTO conversation_runs(conversation_id,shell_id,trigger_message_id,"
        "state,lease_owner,lease_expires_at,started_at,ended_at,harness_session_after,"
        "runner_ref,transcript_path,transcript_offset,error_code,error_detail) "
        "VALUES(?,1,?,'failed','broker',?,?,?,'old-native','turn','/synthetic/native',12,"
        "'old stderr secret','old response copy')",
        (CHAT, msg, date, date, date),
    ).lastrowid


def queue(con, msg):
    con.execute(
        "INSERT INTO conversation_outbox(conversation_id,message_id) VALUES(?,?)",
        (CHAT, msg),
    )
    con.execute(
        "UPDATE conversations SET state='queued' WHERE conversation_id=?", (CHAT,)
    )


def test_legacy_migration_retains_recent_rename_and_native_ownership(tmp_path):
    with closing(db_driver.connect(tmp_path / "legacy.db")) as con:
        apply_schema(con, through="0303_conversation_live_steers.sql")
        seed(con)
        con.execute(
            "UPDATE conversations SET title='fresh rename' WHERE conversation_id=?",
            (CHAT,),
        )
        event(con, 1, "conversation.renamed", {"title": "fresh rename"}, FRESH)
        msg = message(con, "legacy prompt", OLD)
        event(con, 2, "assistant.delta", {"text": "legacy reply"}, OLD, msg=msg)
        con.commit()
        con.executescript((MIGRATIONS / "0304_conversation_retention.sql").read_text())
        assert retention.run_batch(con, now=NOW)["messages"] == 1
        assert tuple(
            con.execute(
                "SELECT title,harness_session_ref,starred FROM conversations"
            ).fetchone()
        ) == ("fresh rename", None, 1)
        assert [tuple(row) for row in retention.retired_sessions(con)] == [
            (CHAT, "codex", "/synthetic", "old-native", NOW.isoformat())
        ]
        assert con.execute("SELECT body FROM conversation_messages").fetchone()[0] == (
            "[Expired conversation content]"
        )
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []


def test_boundary_content_metadata_and_snapshot_round_trip(database, tmp_path):
    con = database
    old = message(con, "old prompt", OLD)
    fresh = message(con, "fresh prompt", FRESH)
    run = terminal_run(con, old)
    event(
        con,
        1,
        "assistant.delta",
        {"text": "old response", "nested": {"text": "old embedded"}},
        OLD,
        msg=old,
        run=run,
    )
    event(
        con,
        2,
        "usage",
        {
            "tokens": {
                "inputTokens": 84,
                "outputTokens": 12,
                "cache": "old transcript",
                "secret key": 42,
            },
            "scope": "request",
            "context_tokens": 84,
            "detail": "old usage copy",
        },
        OLD,
        msg=old,
        run=run,
    )
    event(
        con,
        3,
        "run.process.snapshot",
        {
            "pid": 42,
            "start_ticks": 12,
            "run_id": run,
            "observed_at": OLD,
            "root_alive": True,
            "processes": [
                {
                    "pid": 42,
                    "start_ticks": 12,
                    "ppid": 1,
                    "process_group_id": 42,
                    "age_s": 1.5,
                    "cmdline": "old command prompt",
                    "comm": "old prompt",
                }
            ],
        },
        OLD,
        msg=old,
        run=run,
    )
    event(con, 4, "assistant.delta", {"text": "fresh response"}, FRESH, msg=fresh)
    event(con, 5, "conversation.renamed", {"title": "old title"}, OLD)
    con.execute(
        "INSERT INTO conversation_boot_snapshots(conversation_id,content,content_sha256,"
        "content_bytes,format_version,binding_origin,bound_at) "
        "VALUES(?,?,?,?,1,'new_conversation',?)",
        (
            CHAT,
            "old boot copy",
            conversation_boot.content_digest("old boot copy"),
            13,
            OLD,
        ),
    )
    con.commit()
    assert retention.cutoff(NOW) == NOW - timedelta(days=30)
    assert retention.dry_run(con, now=NOW)["messages"] == {
        "due": 1,
        "ready": 1,
        "deferred": 0,
    }
    assert (
        con.execute(
            "SELECT body FROM conversation_messages WHERE message_id=?", (old,)
        ).fetchone()[0]
        == "old prompt"
    )

    counts = retention.run_batch(con, now=NOW)
    assert (
        counts["messages"],
        counts["events"],
        counts["titles"],
        counts["boot"],
        counts["sessions"],
        counts["run_errors"],
    ) == (1, 4, 1, 1, 1, 1)
    assert [
        tuple(row)
        for row in con.execute(
            "SELECT message_id,body,state,content_expired_at FROM conversation_messages ORDER BY message_id"
        )
    ] == [
        (old, "[Expired conversation content]", "completed", NOW.isoformat()),
        (fresh, "fresh prompt", "completed", None),
    ]
    rows = con.execute(
        "SELECT sequence,payload,run_id,message_id FROM conversation_events ORDER BY sequence"
    ).fetchall()
    assert [row["sequence"] for row in rows] == [1, 2, 3, 4, 5]
    assert json.loads(rows[0]["payload"]) == {"text": ""}
    assert json.loads(rows[1]["payload"]) == {
        "tokens": {"inputTokens": 84, "outputTokens": 12},
        "split": {},
        "scope": "request",
        "context_tokens": 84,
    }
    assert json.loads(rows[2]["payload"])["processes"] == [
        {"pid": 42, "start_ticks": 12, "ppid": 1, "process_group_id": 42, "age_s": 1.5}
    ]
    assert json.loads(rows[3]["payload"]) == {"text": "fresh response"}
    assert tuple(rows[0])[2:] == (run, old)
    assert tuple(
        con.execute(
            "SELECT trigger_message_id,harness_session_after,transcript_path,transcript_offset,"
            "error_code,error_detail FROM conversation_runs"
        ).fetchone()
    ) == (
        old,
        "old-native",
        "/synthetic/native",
        12,
        "CONVERSATION_CONTENT_EXPIRED",
        None,
    )
    assert conversation_boot.load_snapshot(con, CHAT) is None
    assert (
        con.execute("SELECT system_prompt FROM shells WHERE shell_id=1").fetchone()[0]
        == "durable shell memory"
    )
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        con.execute(
            "UPDATE conversation_messages SET body='replacement' WHERE message_id=?",
            (old,),
        )
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        con.execute("UPDATE conversation_events SET payload='{}' WHERE sequence=4")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        con.execute("DELETE FROM conversation_events WHERE sequence=1")
    con.rollback()

    tables = [
        "conversations",
        "active_shell_chats",
        "conversation_boot_snapshots",
        "conversation_retired_sessions",
        "conversation_upload_records",
        "conversation_messages",
        "conversation_runs",
        "conversation_events",
        "conversation_outbox",
        "conversation_steers",
    ]
    dump = "\n".join(
        line for table in tables for line in snapshot.dump_table(con, table)
    )
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    db_bytes = Path(con.execute("PRAGMA database_list").fetchone()[2]).read_bytes()
    for secret in (
        "old prompt",
        "old response",
        "old embedded",
        "old transcript",
        "old command prompt",
        "old stderr secret",
        "old boot copy",
        "old title",
    ):
        assert secret not in dump
        assert secret.encode() not in db_bytes
    with closing(db_driver.connect(tmp_path / "rebuilt.db")) as rebuilt:
        apply_schema(rebuilt)
        seed(rebuilt)
        rebuilt.executescript(
            "PRAGMA foreign_keys=OFF;\n" + dump + "\nPRAGMA foreign_keys=ON;"
        )
        assert rebuilt.execute("PRAGMA foreign_key_check").fetchall() == []
        assert [tuple(row) for row in retention.retired_sessions(rebuilt)] == [
            (CHAT, "codex", "/synthetic", "old-native", NOW.isoformat())
        ]
        assert retention.run_batch(rebuilt, now=NOW) == dict.fromkeys(counts, 0)
        assert (
            rebuilt.execute(
                "SELECT body FROM conversation_messages WHERE message_id=?", (fresh,)
            ).fetchone()[0]
            == "fresh prompt"
        )


def test_queued_expiry_blocks_wake_replay_and_fresh_dispatch_starts_new(database):
    con = database
    old = message(con, "stale wake", OLD, state="queued", sender="engine")
    fresh = message(con, "next turn", FRESH, state="queued")
    queue(con, old)
    queue(con, fresh)
    wake = con.execute(
        "INSERT INTO wake_message(receiver_shell_id,message_kind,body,declared_type,idempotency_key) "
        "VALUES(1,'result','durable run evidence','re-enter','wake')"
    ).lastrowid
    con.execute(
        "INSERT INTO runs(owner_shell_id,registration_key,kind,label,argv,cwd,evidence_path,"
        "state,wake_state,message_id) VALUES(1,'job','job','job','[]','/tmp','/tmp/e','done','enqueued',?)",
        (wake,),
    )
    con.execute(
        "INSERT INTO engine_wake_receipts(message_id,conversation_message_id) VALUES(?,?)",
        (wake, old),
    )
    con.commit()
    path = con.execute("PRAGMA database_list").fetchone()[2]
    broker = BrokerStore(path, clock=lambda: NOW)
    assert broker.claim_next("broker") is None
    retention.run_batch(con, now=NOW)
    assert tuple(
        con.execute(
            "SELECT m.state,o.state,m.body FROM conversation_messages m JOIN conversation_outbox o USING(message_id) "
            "WHERE m.message_id=?",
            (old,),
        ).fetchone()
    ) == ("cancelled", "cancelled", "[Expired conversation content]")
    assert tuple(
        con.execute(
            "SELECT settled_at,blocked_reason FROM engine_wake_receipts WHERE message_id=?",
            (wake,),
        ).fetchone()
    ) == (NOW.isoformat(), "CONVERSATION_CONTENT_EXPIRED")
    assert tuple(con.execute("SELECT state,wake_state FROM runs").fetchone()) == (
        "done",
        "blocked",
    )
    assert (
        con.execute(
            "SELECT body FROM wake_message WHERE message_id=?", (wake,)
        ).fetchone()[0]
        == "durable run evidence"
    )
    # A retry read before the sweep cannot create a fresh copy after it.
    assert (
        sprint_runtime.enqueue_conversation_turn(
            path,
            CHAT,
            "stale wake",
            "busy-retry",
            wake_message_ids=(wake,),
            retry_source_message_id=old,
        )
        == f"conversation-message:{old}"
    )
    assert con.execute("SELECT count(*) FROM conversation_messages").fetchone()[0] == 2
    claimed = broker.claim_next("broker")
    assert (claimed.message_id, claimed.body, claimed.session_before) == (
        fresh,
        "next turn",
        None,
    )
    broker.mark_starting(claimed.run_id, "broker")


def test_leased_recovery_boundary_and_inflight_deferral(database):
    con = database
    con.execute(
        "UPDATE conversations SET session_bound_at=? WHERE conversation_id=?",
        (FRESH, CHAT),
    )
    msg = message(con, "in flight", FRESH, state="queued")
    queue(con, msg)
    con.commit()
    clock = [NOW]
    path = con.execute("PRAGMA database_list").fetchone()[2]
    broker = BrokerStore(path, clock=lambda: clock[0])
    run = broker.claim_next("broker")
    assert run.session_before == "old-native"
    clock[0] += timedelta(seconds=2)
    assert retention.dry_run(con, now=clock[0])["messages"] == {
        "due": 1,
        "ready": 0,
        "deferred": 1,
    }
    assert retention.run_batch(con, now=clock[0])["messages"] == 0
    with pytest.raises(BrokerError, match="CONVERSATION_CONTENT_EXPIRED"):
        broker.mark_starting(run.run_id, "broker")
    broker.finish_run(
        run.run_id,
        "failed",
        event_type="run.failed",
        error_code="CONVERSATION_CONTENT_EXPIRED",
        payload={},
    )
    assert retention.run_batch(con, now=clock[0])["messages"] == 1
    assert tuple(
        con.execute("SELECT state,body FROM conversation_messages").fetchone()
    ) == ("failed", "[Expired conversation content]")
    assert (
        con.execute("SELECT harness_session_ref FROM conversations").fetchone()[0]
        is None
    )


def test_parallel_batches_and_upload_sweep_fence(database, tmp_path, monkeypatch):
    con = database
    con.execute("UPDATE conversations SET harness_session_ref=NULL")
    for number in range(5):
        message(con, f"old {number}", OLD)
    fresh = message(con, "fresh queue", FRESH, state="queued")
    queue(con, fresh)
    con.commit()
    path = con.execute("PRAGMA database_list").fetchone()[2]
    barrier = threading.Barrier(2)
    results = []
    failures = []

    def worker():
        try:
            with closing(db_driver.connect(path)) as other:
                barrier.wait(timeout=3)
                results.append(retention.run_batch(other, now=NOW, limit=2)["messages"])
        except Exception as exc:  # noqa: BLE001 - surface thread exceptions in the test
            failures.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert failures == []
    assert results == [2, 2]
    assert retention.run_batch(con, now=NOW, limit=2)["messages"] == 1
    monkeypatch.setattr(retention, "utcnow", lambda: NOW)
    upload = conversation_uploads.store(
        con, tmp_path, CHAT, b"old file", "txt", "private-name"
    )
    con.execute("UPDATE conversation_upload_records SET created_at=?", (OLD,))
    con.commit()
    # Even touching mtime cannot extend an upload with recorded provenance.
    os.utime(upload, (NOW.timestamp(), NOW.timestamp()))
    broker = BrokerStore(path, clock=lambda: NOW)
    unlink = os.unlink

    def checked_unlink(name, *, dir_fd=None):
        assert broker.claim_next("broker") is None
        return unlink(name, dir_fd=dir_fd)

    monkeypatch.setattr(conversation_uploads.os, "unlink", checked_unlink)
    assert conversation_uploads.sweep(con, tmp_path, now=NOW, dry_run=True) == {
        "due": 1,
        "removed": 0,
        "deferred": 0,
        "errors": 0,
    }
    assert upload.read_bytes() == b"old file"
    assert conversation_uploads.sweep(con, tmp_path, now=NOW)["removed"] == 1
    assert not upload.exists()
    assert broker.claim_next("broker").message_id == fresh


def test_upload_legacy_and_symlink_safety(database, tmp_path):
    con = database
    owned = tmp_path / "shared" / "chat-uploads" / CHAT
    owned.mkdir(parents=True)
    old = owned / ("a" * 32 + ".pdf")
    recent = owned / ("b" * 32 + ".pdf")
    foreign = owned / "work.txt"
    outside = tmp_path / "outside.txt"
    link = owned / ("c" * 32 + ".pdf")
    for file in (old, recent, foreign, outside):
        file.write_text(file.name)
    boundary = retention.cutoff(NOW).timestamp()
    os.utime(old, (boundary, boundary))
    os.utime(recent, (boundary + 1, boundary + 1))
    link.symlink_to(outside)
    poisoned_chat = owned.parent / ("cv_" + "2" * 32)
    poisoned_chat.symlink_to(tmp_path)
    assert conversation_uploads.sweep(con, tmp_path, now=NOW)["removed"] == 1
    assert not old.exists()
    assert recent.read_text() == recent.name
    assert foreign.read_text() == "work.txt"
    assert link.is_symlink() and outside.read_text() == "outside.txt"
    assert poisoned_chat.is_symlink()
    with pytest.raises(OSError):
        conversation_uploads.store(con, tmp_path, poisoned_chat.name, b"bad", "pdf", "")
    root_link = tmp_path / "linked-root"
    root_link.mkdir()
    (root_link / "shared").symlink_to(tmp_path / "shared")
    assert conversation_uploads.sweep(con, root_link, now=NOW)["errors"] == 1
    assert recent.exists()


def test_expired_steer_and_native_binding_age(database):
    from conversation_adapters.base import NativeTurn

    con = database
    con.execute("UPDATE conversations SET harness_session_ref=NULL")
    host = message(con, "first fresh turn", FRESH, state="queued")
    queue(con, host)
    con.commit()
    path = con.execute("PRAGMA database_list").fetchone()[2]
    broker = BrokerStore(path, clock=lambda: NOW)
    run = broker.claim_next("broker")
    broker.mark_starting(run.run_id, "broker")
    broker.mark_native_started(
        run.run_id,
        "broker",
        NativeTurn(
            harness="codex",
            session_ref="fresh-native",
            run_ref="turn",
            worktree=Path("/synthetic"),
        ),
    )
    assert (
        con.execute("SELECT session_bound_at FROM conversations").fetchone()[0] == FRESH
    )
    stale = message(con, "expired steer", OLD, state="queued")
    con.execute(
        "INSERT INTO conversation_outbox(conversation_id,message_id) VALUES(?,?)",
        (CHAT, stale),
    )
    con.commit()
    assert broker.steer_candidate(run.run_id, "broker", "turn") is None
    with db_driver.write_transaction(con, "test.retire_native"):
        assert not retention.retire_native_session_in_transaction(
            con, CHAT, "fresh-native", now=NOW
        )
    broker.finish_run(run.run_id, "succeeded", event_type="run.completed", payload={})
    assert retention.run_batch(con, now=NOW)["messages"] == 1
    assert (
        con.execute("SELECT harness_session_ref FROM conversations").fetchone()[0]
        == "fresh-native"
    )
    assert retention.run_batch(con, now=NOW + timedelta(seconds=2))["sessions"] == 1
    assert [row["session_ref"] for row in retention.retired_sessions(con)] == [
        "fresh-native"
    ]


def test_retry_keeps_original_creation_and_indexed_candidates(database, monkeypatch):
    con = database
    msg = message(con, "retry from fresh source", FRESH)
    con.commit()
    path = con.execute("PRAGMA database_list").fetchone()[2]
    monkeypatch.setattr(retention, "utcnow", lambda: NOW)
    reference = sprint_runtime.enqueue_conversation_turn(
        path, CHAT, "retry from fresh source", "retry", retry_source_message_id=msg
    )
    assert tuple(
        con.execute(
            "SELECT body,created_at FROM conversation_messages WHERE message_id=?",
            (int(reference.split(":")[1]),),
        ).fetchone()
    ) == ("retry from fresh source", FRESH)
    for target, index in (
        ("messages", "idx_retention_messages"),
        ("events", "idx_retention_events"),
    ):
        plan = con.execute(
            "EXPLAIN QUERY PLAN SELECT * "
            + retention._candidate_sql(target, safe=True),
            (retention.cutoff_stamp(NOW),),
        ).fetchall()
        assert any(index in row[3] for row in plan)


def test_service_startup_and_periodic_cleanup(database, tmp_path, monkeypatch):
    con = database
    first = message(con, "old at startup", OLD)
    second = message(con, "fresh until next sweep", FRESH)
    con.commit()
    clock = [NOW]
    monkeypatch.setattr(retention, "utcnow", lambda: clock[0])
    monkeypatch.setattr(retention, "SWEEP_SECONDS", 0.02)
    path = Path(con.execute("PRAGMA database_list").fetchone()[2])
    worker = retention.RetentionService(path, tmp_path)

    def await_expiry(message_id):
        for _ in range(150):
            row = con.execute(
                "SELECT body FROM conversation_messages WHERE message_id=?",
                (message_id,),
            ).fetchone()
            if row[0] == "[Expired conversation content]":
                return
            threading.Event().wait(0.02)
        pytest.fail("retention worker did not scrub the fixture")

    worker.start()
    try:
        await_expiry(first)
        assert (
            con.execute(
                "SELECT body FROM conversation_messages WHERE message_id=?", (second,)
            ).fetchone()[0]
            == "fresh until next sweep"
        )
        clock[0] += timedelta(seconds=2)
        await_expiry(second)
    finally:
        worker.stop()
        worker.join(timeout=3)
    assert not worker.is_alive()


def test_old_boot_retires_recent_binding_and_refuses_native_reuse(database):
    from conversation_adapters.base import NativeTurn

    con = database
    con.execute(
        "UPDATE conversations SET session_bound_at=? WHERE conversation_id=?",
        (FRESH, CHAT),
    )
    con.execute(
        "INSERT INTO conversation_boot_snapshots(conversation_id,content,content_sha256,"
        "content_bytes,format_version,binding_origin,bound_at) VALUES(?,?,?,?,1,'new_conversation',?)",
        (CHAT, "old boot", conversation_boot.content_digest("old boot"), 8, OLD),
    )
    fresh = message(con, "fresh queued", FRESH, state="queued")
    queue(con, fresh)
    con.commit()
    path = con.execute("PRAGMA database_list").fetchone()[2]
    broker = BrokerStore(path, clock=lambda: NOW)
    assert broker.claim_next("broker") is None
    counts = retention.run_batch(con, now=NOW)
    assert (counts["sessions"], counts["boot_sessions"], counts["boot"]) == (0, 1, 1)
    run = broker.claim_next("broker")
    assert run.session_before is None
    broker.mark_starting(run.run_id, "broker")
    with pytest.raises(BrokerError, match="HARNESS_SESSION_RETIRED"):
        broker.mark_native_started(
            run.run_id,
            "broker",
            NativeTurn(
                harness="codex",
                session_ref="old-native",
                run_ref="turn",
                worktree=Path("/synthetic"),
            ),
        )
    assert (
        con.execute("SELECT harness_session_ref FROM conversations").fetchone()[0]
        is None
    )
