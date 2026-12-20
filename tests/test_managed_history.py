"""Private synthetic fixtures for the detached conversation retention lifecycle."""

from __future__ import annotations

import json
import os
import sqlite3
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
