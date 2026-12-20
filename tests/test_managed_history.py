"""Private synthetic fixtures for the detached conversation retention lifecycle."""

from __future__ import annotations

import json
import os
import sqlite3
import shutil
import sys
import tracemalloc
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".super-coder" / "scripts"))

import db_backup
import managed_history
import pytest
import rollback
import snapshot
import instance_state
import state_relocation
from test_conversation_retention import (
    CHAT,
    FRESH,
    NOW,
    OLD,
    event,
    message,
    seed,
    terminal_run,
)
from test_conversation_schema import apply_schema


def make_database(path, *, legacy=False):
    with closing(sqlite3.connect(path)) as con:
        apply_schema(
            con, through="0303_conversation_live_steers.sql" if legacy else None
        )
        seed(con)
        old = message(con, "expired prompt specimen", OLD)
        fresh = message(con, "fresh prompt specimen", FRESH)
        run = terminal_run(con, old)
        event(
            con,
            1,
            "assistant.delta",
            {"text": "expired response specimen"},
            OLD,
            msg=old,
            run=run,
        )
        event(
            con,
            2,
            "usage",
            {"tokens": {"inputTokens": 123}, "detail": "expired usage specimen"},
            OLD,
            msg=old,
        )
        event(
            con,
            3,
            "assistant.delta",
            {"text": "fresh response specimen"},
            FRESH,
            msg=fresh,
        )
        con.execute(
            "INSERT INTO conversation_boot_snapshots(conversation_id,content,content_sha256,content_bytes,format_version,binding_origin,bound_at) VALUES(?, 'expired boot specimen', ?, 21,1,'new_conversation',?)",
            (CHAT, "a" * 64, OLD),
        )
        con.execute(
            "INSERT INTO session_token_usage(harness,harness_session_ref,model,title,started_at,input_tokens) VALUES('codex','old-native','model','expired analytics specimen',?,123)",
            (OLD,),
        )
        con.execute(
            "INSERT INTO analytics_parse_cache VALUES('codex','v1','expired opaque specimen',?)",
            (FRESH,),
        )
        con.commit()
    return old, fresh


def check_database(path, *, legacy=False):
    with closing(sqlite3.connect(path)) as con:
        assert con.execute(
            "SELECT body FROM conversation_messages ORDER BY message_id"
        ).fetchall() == [(managed_history.MARKER,), ("fresh prompt specimen",)]
        payloads = [
            json.loads(row[0])
            for row in con.execute(
                "SELECT payload FROM conversation_events ORDER BY sequence"
            )
        ]
        assert payloads[0]["text"] == ""
        assert payloads[1]["tokens"]["inputTokens"] == 123
        assert payloads[2]["text"] == "fresh response specimen"
        assert con.execute(
            "SELECT title,harness_session_ref,starred FROM conversations"
        ).fetchone() == (None, None, 1)
        assert (
            con.execute("SELECT count(*) FROM conversation_boot_snapshots").fetchone()[
                0
            ]
            == 0
        )
        assert (
            con.execute("SELECT error_detail FROM conversation_runs").fetchone()[0]
            is None
        )
        assert con.execute(
            "SELECT title,input_tokens FROM session_token_usage"
        ).fetchone() == (None, 123)
        assert (
            con.execute("SELECT count(*) FROM analytics_parse_cache").fetchone()[0] == 0
        )
        assert (
            con.execute("SELECT system_prompt FROM shells WHERE shell_id=1").fetchone()[
                0
            ]
            == "durable shell memory"
        )
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert (
            "content_expired_at"
            in managed_history.columns(con, "conversation_messages")
        ) != legacy
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                "UPDATE conversation_messages SET body='resurrected' WHERE message_id=1"
            )
    assert b"expired prompt specimen" not in path.read_bytes()
    assert b"expired response specimen" not in path.read_bytes()
    assert b"expired opaque specimen" not in path.read_bytes()


@pytest.mark.parametrize("legacy", [False, True])
def test_backup_and_maintenance_preserve_floor(tmp_path, legacy):
    src = tmp_path / "source.db"
    make_database(src, legacy=legacy)
    out = tmp_path / "backup.db"
    with mock.patch.object(managed_history.policy, "utcnow", return_value=NOW):
        db_backup.write_backup(src, out)
    check_database(out, legacy=legacy)
    assert b"expired prompt specimen" in src.read_bytes()
    entry = db_backup.registered_backup(out, src)
    assert entry is not None
    info = out.stat()
    counts, unchanged = db_backup.maintain_backup(entry, src, now=NOW, dry_run=True)
    assert not any(counts.values())
    assert unchanged == entry
    counts, unchanged = db_backup.maintain_backup(entry, src, now=NOW)
    assert not any(counts.values())
    assert unchanged == entry
    assert out.stat().st_ino == info.st_ino
    later = NOW.replace(day=21)
    counts, updated = db_backup.maintain_backup(entry, src, now=later)
    assert counts["conversation_messages"] == 1
    assert updated != entry
    assert out.stat().st_mtime_ns == info.st_mtime_ns
    assert db_backup.registered_backup(out, src) == updated
    assert b"fresh prompt specimen" not in out.read_bytes()
    with pytest.raises(ValueError):
        entry.check()


@pytest.mark.parametrize("legacy", [False, True])
def test_rollback_scrubs_at_restore_clock(tmp_path, legacy):
    src = tmp_path / "old-backup.db"
    make_database(src, legacy=legacy)
    dest = tmp_path / "restore.db"
    with sqlite3.connect(dest) as con:
        con.execute("CREATE TABLE original(value)")
    before = src.read_bytes()
    with (
        mock.patch.object(rollback, "DB_PATH", dest),
        mock.patch.object(managed_history.policy, "utcnow", return_value=NOW),
    ):
        rollback.restore_db(src)
    check_database(dest, legacy=legacy)
    assert src.read_bytes() == before


def test_snapshot_capture_and_expiry(tmp_path):
    src = tmp_path / "source.db"
    make_database(src)
    path = tmp_path / "content.sql"
    with (
        closing(sqlite3.connect(src)) as con,
        mock.patch.object(snapshot, "_out_path", return_value=path),
        mock.patch.object(snapshot.artifact_policy, "prepare_local_state"),
        mock.patch.object(managed_history.policy, "utcnow", return_value=NOW),
    ):
        snapshot.persist_instance(con)
    content = path.read_text()
    assert "expired prompt specimen" not in content
    assert "expired boot specimen" not in content
    assert "fresh prompt specimen" in content
    assert "durable shell memory" in content
    entry = managed_history.OwnedCopy.attest(path)
    later = NOW.replace(day=21)
    counts, same = snapshot.maintain_snapshot(entry, now=later, dry_run=True)
    assert counts["conversation_messages"] == 1
    assert same == entry and path.read_text() == content
    counts, updated = snapshot.maintain_snapshot(entry, now=later)
    assert counts["conversation_messages"] == 1
    assert updated != entry
    assert "fresh prompt specimen" not in path.read_text()
    with closing(sqlite3.connect(tmp_path / "rebuild.db")) as con:
        apply_schema(con)
        snapshot.load_generated_snapshot(con, path)
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
        assert con.execute("SELECT body FROM conversation_messages").fetchall() == [
            (managed_history.MARKER,),
            (managed_history.MARKER,),
        ]


def test_unowned_shared_files_and_failure_leave_restore_points(tmp_path):
    src = tmp_path / "source.db"
    make_database(src)
    shared = tmp_path / "shared"
    shared.mkdir()
    unrelated = shared / "shell_db.preupdate.20000101_000000.db"
    unrelated.write_bytes(b"other owner's export")
    target = tmp_path / "elsewhere"
    target.write_bytes(b"unrelated")
    (shared / "shell_db.preupdate.link.db").symlink_to(target)
    os.link(target, shared / "hardlink.db")
    with mock.patch.object(managed_history.policy, "utcnow", return_value=NOW):
        owned = db_backup.backup_database(src, shared, "preupdate", keep=1)
    assert unrelated.read_bytes() == b"other owner's export"
    with pytest.raises(ValueError):
        managed_history.OwnedCopy.attest(shared / "shell_db.preupdate.link.db")
    with pytest.raises(ValueError):
        managed_history.OwnedCopy.attest(shared / "hardlink.db")
    entry = db_backup.registered_backup(owned, src)
    before = owned.read_bytes()
    with mock.patch.object(
        managed_history, "publish", side_effect=OSError("injected publication failure")
    ):
        with pytest.raises(OSError):
            db_backup.maintain_backup(entry, src, now=NOW.replace(day=21))
    assert owned.read_bytes() == before
    assert db_backup.registered_backup(owned, src) == entry
    assert not list(shared.glob(".sc-retention-*"))


def test_snapshot_loader_rejects_non_generated_sql(tmp_path):
    path = tmp_path / "content.sql"
    path.write_text(
        "BEGIN; INSERT INTO users (username) VALUES ('synthetic'); ATTACH DATABASE ':memory:' AS evil; COMMIT;"
    )
    with closing(sqlite3.connect(tmp_path / "candidate.db")) as con:
        apply_schema(con)
        with pytest.raises(ValueError, match="unsupported generated statement"):
            snapshot.load_generated_snapshot(con, path)
        assert (
            con.execute(
                "SELECT count(*) FROM users WHERE username='synthetic'"
            ).fetchone()[0]
            == 0
        )


def test_streamed_snapshot_memory_is_bounded(tmp_path):
    src = tmp_path / "source.db"
    path = tmp_path / "content.sql"
    with closing(sqlite3.connect(src)) as con:
        apply_schema(con)
        seed(con)
        for i in range(160):
            message(con, str(i) + "x" * (128 * 1024), FRESH)
        con.commit()
        with (
            mock.patch.object(snapshot, "_out_path", return_value=path),
            mock.patch.object(snapshot.artifact_policy, "prepare_local_state"),
            mock.patch.object(managed_history.policy, "utcnow", return_value=NOW),
        ):
            tracemalloc.start()
            try:
                snapshot.persist_instance(con)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
    assert path.stat().st_size > 20 * 1024 * 1024
    print(f"snapshot output={path.stat().st_size} bytes Python peak={peak} bytes")
    assert peak < 8 * 1024 * 1024, peak
    size = path.stat().st_size
    tracemalloc.start()
    try:
        counts, _ = snapshot.maintain_snapshot(managed_history.OwnedCopy.attest(path), now=NOW.replace(day=21))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    print(f"snapshot maintenance input={size} bytes Python peak={peak} bytes")
    assert counts["conversation_messages"] == 160
    assert peak < 8 * 1024 * 1024, peak


@pytest.mark.parametrize("legacy", [False, True])
def test_old_leased_run_cannot_be_adopted_after_restore(tmp_path, legacy):
    path = tmp_path / "lease.db"
    with closing(sqlite3.connect(path)) as con:
        apply_schema(
            con, through="0303_conversation_live_steers.sql" if legacy else None
        )
        seed(con)
        msg = message(con, "old undispatched run", OLD, state="running")
        con.execute(
            "UPDATE conversations SET state='queued' WHERE conversation_id=?", (CHAT,)
        )
        con.execute(
            "UPDATE conversations SET state='running' WHERE conversation_id=?", (CHAT,)
        )
        con.execute(
            "INSERT INTO conversation_runs(conversation_id,shell_id,trigger_message_id,lease_owner,lease_expires_at,harness_session_before) VALUES(?,1,?,'broker',?,'old-native')",
            (CHAT, msg, OLD),
        )
        con.commit()
        managed_history.scrub(con, now=NOW)
        assert con.execute(
            "SELECT state,body FROM conversation_messages"
        ).fetchone() == ("cancelled", managed_history.MARKER)
        assert con.execute(
            "SELECT state,harness_session_before FROM conversation_runs"
        ).fetchone() == ("unknown", "old-native")
        assert con.execute(
            "SELECT state,harness_session_ref FROM conversations"
        ).fetchone() == ("idle", None)
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []


def test_legacy_generated_snapshot_uses_rename_age(tmp_path):
    src = tmp_path / "legacy.db"
    make_database(src, legacy=True)
    path = tmp_path / "content.sql"
    with closing(sqlite3.connect(src)) as con:
        con.execute(
            "UPDATE conversations SET title='fresh rename' WHERE conversation_id=?",
            (CHAT,),
        )
        event(con, 4, "conversation.renamed", {"title": "fresh rename"}, FRESH)
        # Exercise multiple canonical event-expiry batches on repeat maintenance.
        for sequence in range(5, 75):
            event(con, sequence, "usage", {"tokens": {"inputTokens": 1}, "detail": "old usage"}, OLD)
        con.commit()
        # Generate the pre-retention format directly from the legacy fixture.
        path.write_text("\n".join(snapshot._instance_lines(con, streaming=False)))
    localized = tmp_path / "localized.sql"
    snapshot.copy_generated_snapshot(path, localized, now=NOW)
    assert "expired prompt specimen" not in localized.read_text()
    assert "expired prompt specimen" in path.read_text()
    entry = managed_history.OwnedCopy.attest(path)
    counts, updated = snapshot.maintain_snapshot(entry, now=NOW)
    assert counts["conversation_messages"] == 1 and updated != entry
    assert "fresh rename" in path.read_text()
    assert "expired prompt specimen" not in path.read_text()
    assert snapshot.next_maintenance_check(updated) is not None

    # The original pre-0304 floor must accept both localized and maintained
    # files. Its serializer never emitted the new expiry/retirement columns.
    for saved in (localized, path):
        with closing(sqlite3.connect(":memory:")) as legacy:
            apply_schema(legacy, through="0303_conversation_live_steers.sql")
            legacy.executescript(saved.read_text())
            assert legacy.execute("PRAGMA foreign_key_check").fetchall() == []
            assert legacy.execute("SELECT title FROM conversations").fetchone()[0] == "fresh rename"
            assert legacy.execute("SELECT body FROM conversation_messages ORDER BY message_id").fetchall() == [(managed_history.MARKER,), ("fresh prompt specimen",)]
            assert legacy.execute("SELECT sum(json_extract(payload,'$.tokens.inputTokens')) FROM conversation_events WHERE event_type='usage'").fetchone()[0] == 193
    before = path.read_bytes()
    counts, same = snapshot.maintain_snapshot(updated, now=NOW)
    assert not any(counts.values()) and same == updated and path.read_bytes() == before
    counts, later = snapshot.maintain_snapshot(same, now=NOW.replace(day=21))
    assert counts["conversation_messages"] == 1 and later != same
    for through in ("0303_conversation_live_steers.sql", None):
        with closing(sqlite3.connect(":memory:")) as restored:
            apply_schema(restored, through=through)
            if through:
                restored.executescript(path.read_text())
            else:
                snapshot.load_generated_snapshot(restored, path)
                managed_history.scrub(restored, now=NOW.replace(day=21))
            assert restored.execute("PRAGMA foreign_key_check").fetchall() == []
            assert restored.execute("SELECT body FROM conversation_messages ORDER BY message_id").fetchall() == [(managed_history.MARKER,), (managed_history.MARKER,)]


def test_maintained_modern_snapshot_populates_saved_empty_retirement_table(tmp_path):
    src = tmp_path / "source.db"
    make_database(src)
    path = tmp_path / "content.sql"
    with closing(sqlite3.connect(src)) as con:
        assert con.execute("SELECT count(*) FROM conversation_retired_sessions").fetchone()[0] == 0
        path.write_text("\n".join(snapshot._instance_lines(con, streaming=False)))
    entry = managed_history.OwnedCopy.attest(path)
    _, updated = snapshot.maintain_snapshot(entry, now=NOW)
    with closing(sqlite3.connect(":memory:")) as restored:
        apply_schema(restored)
        snapshot.load_generated_snapshot(restored, path)
        assert restored.execute("PRAGMA foreign_key_check").fetchall() == []
        assert restored.execute("SELECT session_ref FROM conversation_retired_sessions").fetchall() == [("old-native",)]
        assert restored.execute("SELECT count(*) FROM conversation_boot_snapshots").fetchone()[0] == 0
    before = path.read_bytes()
    counts, same = snapshot.maintain_snapshot(updated, now=NOW)
    assert not any(counts.values()) and same == updated and path.read_bytes() == before


def test_maintenance_on_later_schema_preserves_original_projection(tmp_path):
    # A synthetic later migration is deliberately present only in this test's
    # scratch engine. The saved 0303 snapshot must not acquire its table or
    # additional columns, even when its original table had no rows.
    src = tmp_path / "source.db"
    make_database(src, legacy=True)
    path = tmp_path / "content.sql"
    with closing(sqlite3.connect(src)) as con:
        con.execute("INSERT INTO runs (run_id,owner_shell_id,registration_key,kind,label,argv,cwd,evidence_path) VALUES (41,1,'agent-key','agent','fixture','[]','/synthetic','/synthetic/evidence')")
        con.execute("INSERT INTO run_agents (run_id,harness,requested_model,worktree,base_commit) VALUES (41,'codex','model','/synthetic','base')")
        con.commit()
        path.write_text("\n".join(snapshot._instance_lines(con, streaming=False)))
    engine = tmp_path / "later-engine"
    engine.mkdir()
    shutil.copy2(snapshot.ENGINE / "schema.sql", engine / "schema.sql")
    shutil.copytree(snapshot.ENGINE / "migrations", engine / "migrations")
    (engine / "migrations" / "9999_synthetic_later_column.sql").write_text(
        "ALTER TABLE run_agents ADD COLUMN synthetic_later_agent_json TEXT;\n"
        "ALTER TABLE conversations ADD COLUMN later_example TEXT;\n"
    )
    with mock.patch.object(snapshot, "ENGINE", engine):
        _, updated = snapshot.maintain_snapshot(managed_history.OwnedCopy.attest(path), now=NOW)
    content = path.read_text()
    assert "synthetic_later_agent_json" not in content and "later_example" not in content
    assert "native_launch_json" not in content
    assert "DELETE FROM conversation_retired_sessions;" not in content
    assert "DELETE FROM run_agents;" in content
    with closing(sqlite3.connect(":memory:")) as restored:
        apply_schema(restored, through="0303_conversation_live_steers.sql")
        restored.executescript(content)
        assert restored.execute("PRAGMA foreign_key_check").fetchall() == []
        assert restored.execute("SELECT body FROM conversation_messages ORDER BY message_id").fetchone()[0] == managed_history.MARKER
        assert restored.execute("SELECT requested_model FROM run_agents WHERE run_id=41").fetchone()[0] == "model"
    with mock.patch.object(snapshot, "ENGINE", engine):
        counts, same = snapshot.maintain_snapshot(updated, now=NOW)
    assert not any(counts.values()) and same == updated
    # The converse: a genuinely saved later column remains in its original
    # INSERT, rather than disappearing in an older fixed-column dumper.
    later_path = tmp_path / "later-content.sql"
    with closing(sqlite3.connect(src)) as con:
        con.executescript((engine / "migrations" / "9999_synthetic_later_column.sql").read_text())
        con.execute("UPDATE run_agents SET synthetic_later_agent_json=? WHERE run_id=41", ('{ "synthetic": true }',))
        con.commit()
        later_path.write_text("\n".join(snapshot._instance_lines(con, streaming=False)))
    with mock.patch.object(snapshot, "ENGINE", engine):
        snapshot.maintain_snapshot(managed_history.OwnedCopy.attest(later_path), now=NOW)
    with closing(sqlite3.connect(":memory:")) as restored:
        apply_schema(restored)
        restored.executescript((engine / "migrations" / "9999_synthetic_later_column.sql").read_text())
        snapshot.load_generated_snapshot(restored, later_path)
        assert restored.execute("SELECT synthetic_later_agent_json FROM run_agents WHERE run_id=41").fetchone()[0] == '{ "synthetic": true }'
        assert restored.execute("PRAGMA foreign_key_check").fetchall() == []


def test_snapshot_maintenance_rejects_unknown_statement_before_publication(tmp_path):
    src = tmp_path / "source.db"
    make_database(src)
    path = tmp_path / "content.sql"
    with closing(sqlite3.connect(src)) as con:
        path.write_text("\n".join(snapshot._instance_lines(con, streaming=False)) + "\nATTACH DATABASE ':memory:' AS unsafe;\n")
    before = path.read_bytes()
    entry = managed_history.OwnedCopy.attest(path)
    with pytest.raises(ValueError, match="unsupported generated statement"):
        snapshot.maintain_snapshot(entry, now=NOW)
    assert path.read_bytes() == before and managed_history.OwnedCopy.attest(path) == entry


def test_abandoned_stage_requires_receipt_and_does_not_touch_destination(tmp_path):
    destination = tmp_path / "managed.db"
    destination.write_bytes(b"unique restore point")
    root = tmp_path / ".sc-retention-crash-fixture"
    root.mkdir(mode=0o700)
    raw = root / destination.name
    raw.write_bytes(b"unpublished bytes")
    with pytest.raises(OSError):
        managed_history.clean_abandoned_stage(root, destination)
    info = root.stat()
    (root / ".sc-staging-owner").write_text(
        json.dumps(
            {
                "destination": str(destination.absolute()),
                "device": info.st_dev,
                "inode": info.st_ino,
            }
        )
    )
    assert managed_history.clean_abandoned_stage(root, destination, dry_run=True)
    assert raw.exists()
    assert managed_history.clean_abandoned_stage(root, destination)
    assert not root.exists()
    assert destination.read_bytes() == b"unique restore point"


def test_receipt_allows_retry_after_interrupted_publish(tmp_path):
    src = tmp_path / "source.db"
    make_database(src)
    out = tmp_path / "backup.db"
    with mock.patch.object(managed_history.policy, "utcnow", return_value=NOW):
        db_backup.write_backup(src, out)
    entry = db_backup.registered_backup(out, src)
    original = managed_history.publish

    def fail_copy(candidate, destination, **kwargs):
        if destination == out:
            raise OSError("crash before DB publication")
        return original(candidate, destination, **kwargs)

    with mock.patch.object(managed_history, "publish", side_effect=fail_copy):
        with pytest.raises(OSError):
            db_backup.maintain_backup(entry, src, now=NOW.replace(day=21))
    assert db_backup.registered_backup(out, src) == entry
    counts, updated = db_backup.maintain_backup(entry, src, now=NOW.replace(day=21))
    assert counts["conversation_messages"] == 1
    assert db_backup.registered_backup(out, src) == updated


def test_relocation_backup_retains_verified_restore_floor(tmp_path):
    src = tmp_path / "legacy.db"
    make_database(src, legacy=True)
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    state = instance_state.InstanceState(instance_id="synthetic", root=root)
    original = state_relocation.database_fingerprint(src)
    with mock.patch.object(managed_history.policy, "utcnow", return_value=NOW):
        backup = state_relocation._verified_backup(src, state, original)
    check_database(backup, legacy=True)
    scrubbed = state_relocation.database_fingerprint(backup)
    assert original != scrubbed
    assert state_relocation.database_fingerprint(src) == original
    receipt = {"backup": str(backup), "database": original, "backup_database": scrubbed}
    assert state_relocation._recovered_backup(state, receipt) == backup
    assert db_backup.registered_backup(backup, state.database) is not None


def _registered_point(source, path, stamp):
    db_backup.write_backup(source, path)
    os.utime(path, ns=(stamp, stamp))
    db_backup.register_backup(managed_history.OwnedCopy.attest(path), source)
    return path


@pytest.mark.parametrize("prefix", ["preupdate", "prerebuild"])
def test_rollback_ranks_only_nonforeign_restore_points(tmp_path, prefix):
    repo = tmp_path / "repo"
    repo.mkdir()
    shared = tmp_path / "shared"
    shared.mkdir()
    a, b = repo / "a.db", repo / "b.db"
    for path, value in ((a, "A"), (b, "B")):
        with sqlite3.connect(path) as con:
            con.execute("CREATE TABLE durable(value)")
            con.execute("INSERT INTO durable VALUES (?)", (value,))
    own = _registered_point(a, shared / f"shell_db.{prefix}.a.db", 100)
    foreign = _registered_point(b, shared / f"shell_db.{prefix}.b.db", 200)
    # A foreign paired backup must not suppress the legacy fallback either.
    if prefix == "prerebuild":
        _registered_point(b, shared / "shell_db.preupdate.b.db", 300)
    with mock.patch.multiple(rollback, REPO_ROOT=repo, DB_PATH=a), mock.patch.dict(
        os.environ, {"SC_DB_BACKUP_DIR": str(shared), "HOME": str(tmp_path / "home")}
    ):
        assert rollback.latest_db_restore_point() == own
        entry = db_backup.require_restore_owner(own, a, repo)
        assert entry.path == own
        with mock.patch.multiple(rollback.rebuild_mod, REPO_ROOT=repo, DB_PATH=a):
            if prefix == "preupdate":
                rollback.rebuild_mod._require_preupdate_backup(own)
        rollback.restore_db(own, ownership=entry)
        with sqlite3.connect(a) as con:
            assert con.execute("SELECT value FROM durable").fetchone()[0] == "A"
    assert own.stat().st_mtime_ns == 100
    assert foreign.stat().st_mtime_ns == 200


@pytest.mark.parametrize("damage", ["missing", "backdated", "unproved", "linked", "bad-receipt-backdated"])
def test_invalid_newest_pair_does_not_fall_back(tmp_path, damage):
    repo = tmp_path / "repo"
    repo.mkdir()
    shared = tmp_path / "shared"
    shared.mkdir()
    source = repo / "a.db"
    with sqlite3.connect(source) as con:
        con.execute("CREATE TABLE durable(value)")
    older = _registered_point(source, shared / "shell_db.preupdate.older.db", 100)
    legacy = _registered_point(source, shared / "shell_db.prerebuild.legacy.db", 150)
    newest = shared / "shell_db.preupdate.newest.db"
    if damage == "unproved":
        newest.write_bytes(b"unproved")
        os.utime(newest, ns=(300, 300))
    else:
        _registered_point(source, newest, 300)
        if damage == "missing":
            newest.unlink()
        elif damage in {"backdated", "bad-receipt-backdated"}:
            newest.write_bytes(b"invalid")
            os.utime(newest, ns=(1, 1))
            if damage == "bad-receipt-backdated":
                newest.with_name(newest.name + ".sc-owner").write_text("invalid receipt")
        else:
            newest.unlink()
            newest.symlink_to(older)
    with mock.patch.multiple(rollback, REPO_ROOT=repo, DB_PATH=source), mock.patch.dict(
        os.environ, {"SC_DB_BACKUP_DIR": str(shared), "HOME": str(tmp_path / "home")}
    ):
        assert rollback.latest_db_restore_point() == newest
        with pytest.raises(db_backup.BackupDestinationError):
            db_backup.require_restore_owner(newest, source, repo)
    assert older.stat().st_mtime_ns == 100
    assert legacy.stat().st_mtime_ns == 150


def test_legacy_skill_snapshot_literal_forms_remain_restricted(tmp_path):
    path = tmp_path / "legacy.sql"
    database = tmp_path / "candidate.db"
    with sqlite3.connect(database) as con:
        con.execute("CREATE TABLE skills (skill_id INTEGER PRIMARY KEY, name TEXT UNIQUE, description TEXT, common INTEGER)")
        con.execute("CREATE TABLE users (user_id INTEGER PRIMARY KEY, username TEXT)")
        con.execute("CREATE TABLE shell_skills (shell_id INTEGER, skill_id INTEGER)")
        path.write_text("BEGIN;\nINSERT OR IGNORE INTO users (user_id, username) VALUES (1,'one'), (2,'two');\n"
                        "INSERT INTO skills (name, description, common) VALUES ('old','new',1) "
                        "ON CONFLICT(name) DO UPDATE SET description='literal, value; safe', common=0;\n"
                        "INSERT OR IGNORE INTO shell_skills (shell_id, skill_id) SELECT 1, skill_id FROM skills WHERE name='old';\nCOMMIT;\n")
        snapshot.load_generated_snapshot(con, path)
        snapshot.load_generated_snapshot(con, path)
        assert con.execute("SELECT description, common FROM skills").fetchone() == ("literal, value; safe", 0)
        assert con.execute("SELECT count(*) FROM users").fetchone()[0] == 2
        for unsafe in (
            "INSERT INTO skills (name, description, common) VALUES ('old','new',1) ON CONFLICT(name) DO UPDATE SET description=(SELECT username FROM users);",
            "INSERT OR IGNORE INTO users (user_id, username) VALUES (3,random());",
            "INSERT OR IGNORE INTO shell_skills (shell_id, skill_id) SELECT 1, skill_id FROM skills WHERE name='old' OR 1=1;",
        ):
            path.write_text(unsafe)
            with pytest.raises(ValueError):
                snapshot.load_generated_snapshot(con, path)
        assert con.execute("SELECT count(*) FROM users").fetchone()[0] == 2


def test_invalid_foreign_receipt_cannot_exclude_newest_candidate(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    shared = tmp_path / "shared"
    shared.mkdir()
    a, b = repo / "a.db", repo / "b.db"
    for path in (a, b):
        with closing(sqlite3.connect(path)) as con:
            con.execute("CREATE TABLE durable(value)")
    _registered_point(a, shared / "shell_db.preupdate.a.db", 100)
    foreign = _registered_point(b, shared / "shell_db.preupdate.b.db", 200)
    receipt = foreign.with_name(foreign.name + ".sc-owner")
    data = json.loads(receipt.read_text())
    data["identities"].append({"invalid": 1})
    receipt.write_text(json.dumps(data))
    with mock.patch.multiple(rollback, REPO_ROOT=repo, DB_PATH=a), mock.patch.dict(
        os.environ, {"SC_DB_BACKUP_DIR": str(shared), "HOME": str(tmp_path / "home")}
    ):
        assert rollback.latest_db_restore_point() == foreign
        with pytest.raises(db_backup.BackupDestinationError):
            db_backup.require_restore_owner(foreign, a, repo)
        with pytest.raises(db_backup.BackupDestinationError):
            db_backup.require_restore_owner(foreign, b, repo)


def test_restore_rejects_replaced_inode_after_owner_gate(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    shared = tmp_path / "shared"
    shared.mkdir()
    source = repo / "a.db"
    with closing(sqlite3.connect(source)) as con, con:
        con.execute("CREATE TABLE durable(value)")
        con.execute("INSERT INTO durable VALUES ('outgoing')")
    point = _registered_point(source, shared / "shell_db.preupdate.a.db", 100)
    with mock.patch.multiple(rollback, REPO_ROOT=repo, DB_PATH=source), mock.patch.dict(
        os.environ, {"SC_DB_BACKUP_DIR": str(shared), "HOME": str(tmp_path / "home")}
    ):
        entry = db_backup.require_restore_owner(point, source, repo)
        replacement = shared / "replacement.db"
        with closing(sqlite3.connect(replacement)) as con, con:
            con.execute("CREATE TABLE durable(value)")
            con.execute("INSERT INTO durable VALUES ('foreign')")
        replacement.replace(point)
        before = source.read_bytes()
        with pytest.raises(ValueError, match="identity changed"):
            rollback.restore_db(point, ownership=entry)
        assert source.read_bytes() == before


def _private_fixture(tmp_path):
    repo = tmp_path / "repo"
    config = repo / ".super-coder" / "instance.json"
    config.parent.mkdir(parents=True)
    home = tmp_path / "real-home"
    home.mkdir()
    alias = tmp_path / "home-alias"
    alias.symlink_to(home, target_is_directory=True)
    env = {"HOME": str(alias), "XDG_STATE_HOME": str(alias / ".local" / "state")}
    state = instance_state.resolve(instance_config=config, environ=env, id_factory=lambda: "b" * 32)
    return repo, config, home, alias, env, state


def test_private_state_anchor_alias_and_old_receipts_round_trip(tmp_path):
    repo, config, home, alias, env, state = _private_fixture(tmp_path)
    assert state.root == home / ".local/state/subfloor/instances" / ("b" * 32)
    with closing(sqlite3.connect(state.database)) as con, con:
        con.execute("CREATE TABLE durable(value)")
        con.execute("INSERT INTO durable VALUES ('preserved')")
    with mock.patch.dict(os.environ, env):
        assert instance_state.resolve(instance_config=config) == state
        assert instance_state.resolve(instance_config=config, state_home=alias / ".local/state", create=False) == state
        paths = instance_state.active_backup_paths(repo, env)
        assert paths.local == state.backups
        fingerprint = state_relocation.database_fingerprint(state.database)
        verified = state_relocation._verified_backup(state.database, state, fingerprint)
        old_path = alias / verified.relative_to(home)
        receipt_fingerprint = state_relocation.database_fingerprint(verified)
        assert state_relocation._recovered_backup(state, {"backup": str(old_path), "database": receipt_fingerprint, "instance_id": state.instance_id}) == verified
        backup = db_backup.backup_database(state.database, paths.local, "preupdate")
        assert db_backup.registered_backup(backup, state.database) is not None
        receipt = backup.with_name(backup.name + ".sc-owner")
        data = json.loads(receipt.read_text())
        assert data["owner_state"]["instance_id"] == state.instance_id
        # Emulate an older receipt written through the trusted alias.
        data.pop("owner_state")
        data["owner"] = str(alias / ".local/state/subfloor/instances" / state.instance_id / "shell_db.db")
        receipt.write_text(json.dumps(data))
        entry = db_backup.require_restore_owner(backup, state.database, repo)
        db_backup.register_backup(entry, state.database)
        assert json.loads(receipt.read_text())["owner"] == str(state.database)
        with closing(sqlite3.connect(backup)) as con:
            assert con.execute("SELECT value FROM durable").fetchone() == ("preserved",)
        assert db_backup.latest_backup(repo, "shell_db.preupdate.*.db", owner=state.database) == backup


def test_private_state_mount_spelling_proof_and_shared_legacy_ambiguity(tmp_path):
    repo, _, _, alias, env, state = _private_fixture(tmp_path)
    with closing(sqlite3.connect(state.database)) as con, con:
        con.execute("CREATE TABLE durable(value)")
    shared = tmp_path / "shared"
    shared.mkdir()
    backup = db_backup.backup_database(state.database, shared, "preupdate")
    receipt = backup.with_name(backup.name + ".sc-owner")
    data = json.loads(receipt.read_text())
    data["owner"] = str(tmp_path / "container-home/.local/state/subfloor/instances" / state.instance_id / "shell_db.db")
    receipt.write_text(json.dumps(data))
    with mock.patch.dict(os.environ, {**env, "SC_DB_BACKUP_DIR": str(shared)}):
        # Same validated state leaf identity as seen via a bind mount. The
        # recorded container path deliberately does not exist on this seat.
        assert db_backup.registered_backup(backup, state.database) is not None
        data.pop("owner_state")
        receipt.write_text(json.dumps(data))
        assert db_backup.registered_backup(backup, state.database) is None
        assert db_backup.latest_backup(repo, "shell_db.preupdate.*.db", owner=state.database) == backup
        with pytest.raises(db_backup.BackupDestinationError):
            db_backup.require_restore_owner(backup, state.database, repo)
        # A legacy shared receipt using the currently trusted host alias can
        # be proved without following any path from the receipt itself.
        data["owner"] = str(alias / ".local/state/subfloor/instances" / state.instance_id / "shell_db.db")
        receipt.write_text(json.dumps(data))
        assert db_backup.registered_backup(backup, state.database) is not None
        db_backup.register_backup(managed_history.OwnedCopy.attest(backup), state.database)
        data = json.loads(receipt.read_text())
        data["owner_state"]["inode"] += 1
        receipt.write_text(json.dumps(data))
        assert db_backup.registered_backup(backup, state.database) is None
        assert db_backup.latest_backup(repo, "shell_db.preupdate.*.db", owner=state.database) == backup


def test_links_below_trusted_state_anchor_and_override_still_refused(tmp_path):
    repo, config, home, alias, env, state = _private_fixture(tmp_path)
    foreign = tmp_path / "foreign"
    foreign.mkdir(mode=0o700)
    with closing(sqlite3.connect(state.database)) as con, con:
        con.execute("CREATE TABLE durable(value)")
    with mock.patch.dict(os.environ, {**env, "SC_DB_BACKUP_DIR": str(alias / "unverified-override")}):
        # An explicit override is never normalized through HOME's alias.
        assert db_backup.select_backup_dir(repo) == state.backups
        assert not (home / "unverified-override").exists()
    state.backups.rmdir()
    state.backups.symlink_to(foreign, target_is_directory=True)
    with pytest.raises(ValueError, match="linked copy directory"):
        db_backup.backup_database(state.database, state.backups, "preupdate")
    assert not list(foreign.iterdir())
    state.backups.unlink()
    state.root.rename(state.root.with_name("parked"))
    state.root.symlink_to(foreign, target_is_directory=True)
    with pytest.raises(instance_state.InstanceStateError, match="symlinked private instance-state"):
        instance_state.resolve(instance_config=config, environ=env, create=False)


def test_state_leaf_identity_survives_synthetic_mount_spelling_change(tmp_path):
    repo, config, _, _, env, state = _private_fixture(tmp_path)
    with closing(sqlite3.connect(state.database)) as con, con:
        con.execute("CREATE TABLE durable(value)")
    shared = tmp_path / "shared"
    shared.mkdir()
    backup = db_backup.backup_database(state.database, shared, "preupdate")
    other_anchor = tmp_path / "container-home" / ".local" / "state"
    namespace = other_anchor / "subfloor"
    namespace.mkdir(parents=True, mode=0o700)
    (namespace / "instances").mkdir(mode=0o700)
    new_root = namespace / "instances" / state.instance_id
    # Rename a private synthetic leaf on the same filesystem to emulate the
    # inode continuity of a bind mount, without mounting or starting anything.
    state.root.rename(new_root)
    mounted = instance_state.resolve(instance_config=config, state_home=other_anchor, create=False)
    assert db_backup.registered_backup(backup, mounted.database) is not None
    assert db_backup.registered_backup(backup, state.database) is None
    assert db_backup.require_restore_owner(backup, mounted.database, repo).path == backup


@pytest.mark.parametrize("linked_component", ["subfloor", "instances"])
def test_private_namespace_links_remain_refused_after_anchor_resolution(tmp_path, linked_component):
    config = tmp_path / "repo" / ".super-coder" / "instance.json"
    config.parent.mkdir(parents=True)
    real = tmp_path / "real-home"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    anchor = real / "state"
    anchor.mkdir()
    foreign = tmp_path / "foreign"
    foreign.mkdir(mode=0o700)
    if linked_component == "subfloor":
        (anchor / "subfloor").symlink_to(foreign, target_is_directory=True)
    else:
        (anchor / "subfloor").mkdir(mode=0o700)
        (anchor / "subfloor" / "instances").symlink_to(foreign, target_is_directory=True)
    with pytest.raises(instance_state.InstanceStateError, match="symlinked private state"):
        instance_state.resolve(instance_config=config, state_home=alias / "state", id_factory=lambda: "c" * 32)
    assert not list(foreign.iterdir())
