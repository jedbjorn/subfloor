"""Synthetic ledger and agent evidence; no harness or host state needed."""
import json
import os
import sqlite3
import sys
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from test_conversation_schema import MIGRATIONS, apply_schema

sys.path.insert(0, str(MIGRATIONS.parent / "scripts"))
import agent_evidence_retention as retention
import conversation_retention as policy
import migrate
import snapshot
from runs import RunStore

NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)
OLD = "2026-11-20T13:00:00+01:00"
FRESH = "2026-11-20T12:00:01+00:00"
CREATED = "2026-11-20T11:00:00Z"
FILES = {"brief.md", "log", "stderr.log", "result.md", "last-message.md"}


@pytest.fixture
def store(tmp_path, monkeypatch, request):
    engine = tmp_path.resolve() / "engine"
    with sqlite3.connect(":memory:") as con:
        con.row_factory = sqlite3.Row
        apply_schema(con, through=getattr(request, "param", None))
        con.execute("INSERT INTO users(user_id,username) VALUES(1,'synthetic')")
        con.execute("INSERT INTO shells(shell_id,user_id,display_name,shortname,flavor,system_prompt) "
                    "VALUES(1,1,'Synthetic','synthetic','dev','durable memory')")
        con.commit()
        # Every recorded incarnation is synthetic. A test may replace this
        # predicate to model a live or unverifiable process.
        monkeypatch.setattr(retention, "process_alive", lambda *args: False)
        yield RunStore(con, engine), engine


def agent(store, engine, rid, harness="codex", *, end=OLD, start=OLD,
          state="done", kind="agent", previous=None, evidence=None, wake=True):
    con = store.con
    path = engine / "run" / "runs" / str(rid)
    worktree = str(engine.parent / ".sc-worktrees" / f"agent-{previous or rid}")
    argv = json.dumps([harness, "{brief}"])
    terminal = None if state in {"registered", "running"} else json.dumps(
        {"state": state, "exit_code": 0, "finished_at": end})
    con.execute(
        "INSERT INTO runs(run_id,owner_shell_id,registration_key,kind,label,argv,cwd,state,"
        "created_at,started_at,finished_at,terminal_json,evidence_path) VALUES(?,1,?,?,?,?,?,?,?,?,?,?,?)",
        (rid, str(rid), kind, "activity label", argv, worktree, state, CREATED, start,
         end, terminal, evidence or str(path / "log")),
    )
    if kind == "agent":
        con.execute("INSERT INTO run_agents(run_id,harness,requested_model,worktree,base_commit,"
                    "session_ref,result_bytes,usage_json,continues_run_id) VALUES(?,?,?,?,?,?,?,?,?)",
                    (rid, harness, "model", worktree, "a" * 40, f"session-{previous or rid}",
                     123, '{"tokens":42}', previous))
    if wake:
        inbox_id = con.execute(
            "INSERT INTO shell_messages(from_shell_id,to_shell_id,kind,body,dedupe_key,created_at) "
            "VALUES(1,1,'result','synthetic wake body',?,?)", (f"run-{rid}-terminal", end),
        ).lastrowid
        message_id = con.execute(
            "INSERT INTO wake_message(receiver_shell_id,message_kind,body,declared_type,idempotency_key,created_at) "
            "VALUES(1,'result','synthetic wake body','re-enter',?,?)", (f"run-{rid}-terminal", end),
        ).lastrowid
        con.execute("UPDATE runs SET inbox_message_id=?,message_id=? WHERE run_id=?", (inbox_id, message_id, rid))
    con.commit()
    path.mkdir(parents=True)
    result_plan = json.loads((MIGRATIONS.parent / "adapters" / harness / "adapter.json").read_text())["headless"]["agent"]["result"]
    # A same-named unrelated file is deliberately present for non-file adapters.
    for name in FILES | {"unrelated.txt", "facts.json", "receipt.json"}:
        (path / name).write_text("synthetic " + name)
    (path / "meta.json").write_text(json.dumps({
        "run_id": rid, "kind": kind, "cwd": worktree, "cmd": json.loads(argv),
        "log": str(path / "log"), "started_at": start, "finished_at": end,
        "agent": {"harness": harness, "result": result_plan},
    }))
    return path


@pytest.mark.parametrize("harness", ["claude", "codex", "kimi", "opencode"])
def test_boundary_owned_files_and_wakes_preserve_ledger(store, harness, monkeypatch):
    ledger, engine = store
    path = agent(ledger, engine, 1, harness)
    before = ledger.get(1)
    continuation = {"continues_run_id": 1, "harness": harness, "requested_model": "model"}
    # Continuation and cleanup must use the same synthetic clock.
    monkeypatch.setattr(policy, "utcnow", lambda: NOW - timedelta(seconds=1))
    assert ledger._continued(1, continuation, frozenset())["session_ref"] == "session-1"
    monkeypatch.setattr(policy, "utcnow", lambda: NOW)
    # Fresh mtimes do not change known creation time.
    os.utime(path / "brief.md", (NOW.timestamp(), NOW.timestamp()))
    counts = retention.run_batch(ledger.con, engine, now=NOW)
    assert counts["files"] == (5 if harness == "codex" else 4)
    assert counts["wake_bodies"] == 2
    remaining = {"meta.json", "facts.json", "receipt.json", "unrelated.txt"}
    if harness != "codex":
        remaining.add("last-message.md")
    assert {p.name for p in path.iterdir()} == remaining
    assert ledger.get(1) == before
    assert not ledger.result(1, 1)["available"]
    assert ledger.result(1, 1)["result_bytes"] == 123
    # The ledger still identifies the session, but its lifetime has ended.
    with pytest.raises(ValueError, match="30-day retention boundary"):
        ledger._continued(1, continuation, frozenset())
    assert ledger.con.execute("SELECT system_prompt FROM shells").fetchone()[0] == "durable memory"
    for table in ("shell_messages", "wake_message"):
        assert "Expired conversation content" in ledger.con.execute(f"SELECT body FROM {table}").fetchone()[0]
    assert ledger.con.execute("PRAGMA foreign_key_check").fetchall() == []
    assert retention.run_batch(ledger.con, engine, now=NOW)["files"] == 0
    assert retention.run_batch(ledger.con, engine, now=NOW)["wake_bodies"] == 0


def test_creation_boundaries_and_active_continuation(store):
    ledger, engine = store
    old_brief = agent(ledger, engine, 1, end=FRESH)
    fresh = agent(ledger, engine, 2, end=FRESH, start=FRESH)
    live = agent(ledger, engine, 3, state="running", wake=False)
    prior = agent(ledger, engine, 4)
    agent(ledger, engine, 5, previous=4, state="registered", wake=False)
    command = agent(ledger, engine, 6, kind="job", wake=False)
    counts = retention.run_batch(ledger.con, engine, now=NOW)
    assert counts["files"] == 1 and counts["wake_bodies"] == 0
    assert not (old_brief / "brief.md").exists()
    assert (old_brief / "result.md").exists()
    for path in (fresh, live, prior, command):
        assert all((path / name).exists() for name in FILES)


def test_unsafe_paths_links_and_unproven_owner(store, tmp_path):
    ledger, engine = store
    wrong = agent(ledger, engine, 1, evidence=str(tmp_path / "other" / "log"))
    path = agent(ledger, engine, 2)
    target = tmp_path / "private-synthetic"
    target.write_text("private")
    (path / "log").unlink()
    (path / "log").symlink_to(target)
    (path / "result.md").unlink()
    os.link(target, path / "result.md")
    (path / "stderr.log").unlink()
    (path / "stderr.log").mkdir()
    redirected = agent(ledger, engine, 3)
    moved = tmp_path / "moved"
    redirected.rename(moved)
    redirected.symlink_to(moved, target_is_directory=True)
    unknown = agent(ledger, engine, 4)
    (unknown / "meta.json").unlink()
    # An unrelated job with the same inbox link is ambiguous ownership.
    ledger.con.execute("INSERT INTO shell_messages(from_shell_id,to_shell_id,body) VALUES(1,1,'durable inbox')")
    ledger.con.execute("UPDATE runs SET inbox_message_id=(SELECT MAX(message_id) FROM shell_messages) WHERE run_id=4")
    ledger.con.commit()
    counts = retention.run_batch(ledger.con, engine, now=NOW)
    assert counts["unsafe"] >= 7
    assert counts["files"] == 2
    assert target.read_text() == "private"
    assert (path / "log").is_symlink() and (path / "result.md").exists()
    assert (path / "stderr.log").is_dir()
    for preserved in (wrong, moved, unknown):
        assert (preserved / "brief.md").exists()
    assert ledger.con.execute("SELECT body FROM shell_messages ORDER BY message_id DESC LIMIT 1").fetchone()[0] == "durable inbox"


def test_directory_swap_between_open_and_remove(store, tmp_path, monkeypatch):
    ledger, engine = store
    path = agent(ledger, engine, 1)
    original_remove = retention.EvidenceDirectory.remove
    moved = tmp_path / "original"
    def swap(directory, name, info):
        if not moved.exists():
            path.rename(moved)
            path.mkdir()
            (path / "brief.md").write_text("substituted")
        return original_remove(directory, name, info)
    monkeypatch.setattr(retention.EvidenceDirectory, "remove", swap)
    counts = retention.run_batch(ledger.con, engine, now=NOW)
    assert counts["files"] == 0
    assert (path / "brief.md").read_text() == "substituted"
    assert all((moved / name).exists() for name in FILES)


def test_restartable_batch_and_unverified_process(store, monkeypatch):
    ledger, engine = store
    first = agent(ledger, engine, 1)
    second = agent(ledger, engine, 2)
    meta = json.loads((first / "meta.json").read_text())
    meta.update(supervisor_pid=987654, supervisor_start_ticks=1, boot_id="synthetic")
    (first / "meta.json").write_text(json.dumps(meta))
    monkeypatch.setattr(retention, "process_alive", lambda *args: None)
    counts = retention.run_batch(ledger.con, engine, now=NOW, limit=1)
    assert counts["next_after_run_id"] == 1 and counts["files"] == 0
    assert (first / "brief.md").exists()
    counts = retention.run_batch(ledger.con, engine, now=NOW, limit=1, after_run_id=1)
    assert counts["next_after_run_id"] == 2 and counts["files"] == 5
    assert not (second / "brief.md").exists()
    assert retention.run_batch(ledger.con, engine, now=NOW, after_run_id=2)["next_after_run_id"] is None
    monkeypatch.setattr(retention, "process_alive", lambda *args: False)
    assert retention.run_batch(ledger.con, engine, now=NOW)["files"] == 5


def test_wake_delivery_fence_and_independent_message_age(store):
    ledger, engine = store
    agent(ledger, engine, 1)
    con = ledger.con
    row = ledger.get(1)
    con.execute("UPDATE shell_messages SET created_at=? WHERE message_id=?", (FRESH, row["inbox_message_id"]))
    wake_id = con.execute(
        "INSERT INTO sprint_wake_outbox(receiver_shell_id,idempotency_key,state,claim_owner,claimed_at,lease_expires_at) "
        "VALUES(1,'synthetic-wake','delivering','claimer',?,?)", (OLD, FRESH),
    ).lastrowid
    con.execute("INSERT INTO sprint_wake_messages(wake_id,message_id) VALUES(?,?)", (wake_id, row["message_id"]))
    con.commit()
    counts = retention.run_batch(con, engine, now=NOW)
    assert counts["files"] == 5 and counts["wake_bodies"] == 0
    assert counts["deferred"] == 1
    con.execute("UPDATE sprint_wake_outbox SET state='delivered',delivered_at=?,claim_owner=NULL,"
                "claimed_at=NULL,lease_expires_at=NULL WHERE wake_id=?", (OLD, wake_id))
    con.commit()
    counts = retention.run_batch(con, engine, now=NOW)
    assert counts["wake_bodies"] == 1
    assert con.execute("SELECT body FROM shell_messages").fetchone()[0] == "synthetic wake body"
    assert con.execute("SELECT wake_id,message_id FROM sprint_wake_messages").fetchone()[:] == (wake_id, row["message_id"])
    assert con.execute("SELECT state FROM sprint_wake_outbox").fetchone()[0] == "delivered"


def test_lost_run_and_missing_facts(store, monkeypatch):
    ledger, engine = store
    path = agent(ledger, engine, 1, state="lost")
    meta = json.loads((path / "meta.json").read_text())
    meta.pop("finished_at")
    meta.update(supervisor_pid=987654, supervisor_start_ticks=1, boot_id="synthetic")
    (path / "meta.json").write_text(json.dumps(meta))
    unknown = agent(ledger, engine, 2)
    ledger.con.execute("DELETE FROM run_agents WHERE run_id=2")
    ledger.con.commit()
    monkeypatch.setattr(retention, "process_alive", lambda *args: True)
    assert retention.run_batch(ledger.con, engine, now=NOW)["files"] == 0
    monkeypatch.setattr(retention, "process_alive", lambda *args: False)
    assert retention.run_batch(ledger.con, engine, now=NOW)["files"] == 0
    meta.update(pid=987655, start_ticks=2)
    (path / "meta.json").write_text(json.dumps(meta))
    counts = retention.run_batch(ledger.con, engine, now=NOW)
    assert counts["files"] == 5 and counts["unsafe"] == 1
    assert (unknown / "brief.md").exists()


def test_retry_after_partial_filesystem_failure(store, monkeypatch):
    ledger, engine = store
    path = agent(ledger, engine, 1)
    original_remove = retention.EvidenceDirectory.remove

    def fail_result(directory, name, info):
        if name == "result.md":
            raise PermissionError("synthetic interrupted removal")
        return original_remove(directory, name, info)

    monkeypatch.setattr(retention.EvidenceDirectory, "remove", fail_result)
    counts = retention.run_batch(ledger.con, engine, now=NOW)
    assert counts["files"] == 4 and counts["unsafe"] == 1 and counts["wake_bodies"] == 2
    assert (path / "result.md").exists()
    monkeypatch.setattr(retention.EvidenceDirectory, "remove", original_remove)
    counts = retention.run_batch(ledger.con, engine, now=NOW)
    assert counts["files"] == 1 and counts["wake_bodies"] == 0
    assert not (path / "result.md").exists()


INBOX_INDEX_MIGRATION = "0305_run_inbox_ownership_index.sql"
LEGACY_SCHEMA = "0304_conversation_retention.sql"


@pytest.mark.parametrize("size", [10_000, 50_000])
def test_wake_lookup_plan_and_batch_instruction_bound(store, size):
    ledger, engine = store
    con = ledger.con
    agent(ledger, engine, 1)
    con.execute(
        "WITH RECURSIVE ids(id) AS (SELECT 2 UNION ALL SELECT id+1 FROM ids WHERE id<?) "
        "INSERT INTO runs(run_id,owner_shell_id,registration_key,kind,label,argv,cwd,state,evidence_path) "
        "SELECT id,1,'job-'||id,'job','synthetic','[]','/synthetic','done','/synthetic/log' FROM ids",
        (size,),
    )
    con.commit()
    row = ledger.get(1)
    for link, index in (("inbox_message_id", "idx_runs_inbox_message"), ("message_id", "idx_runs_message")):
        plan = con.execute(
            f"EXPLAIN QUERY PLAN SELECT 1 FROM runs WHERE {link}=? AND run_id<>? LIMIT 1",
            (row[link], 1),
        ).fetchall()
        assert any("SEARCH runs USING COVERING INDEX " + index in step[3] for step in plan), plan

    for expected in (2, 0):
        steps = 0
        statements = []

        def progress():
            nonlocal steps
            steps += 1
            return 0

        con.set_progress_handler(progress, 1)
        con.set_trace_callback(statements.append)
        try:
            counts = retention.run_batch(con, engine, now=NOW, limit=1)
        finally:
            con.set_progress_handler(None, 0)
            con.set_trace_callback(None)
        assert counts["wake_bodies"] == expected
        assert counts["next_after_run_id"] == 1
        # VM instructions, not wall time. A full table scan easily exceeds
        # this generous bound even on the smaller synthetic ledger.
        assert steps < 2_000, (size, steps, statements)
        writer_claims = sum(statement.upper().startswith("BEGIN IMMEDIATE") for statement in statements)
        assert writer_claims == bool(expected)
        print(f"{size} runs, {expected} expired bodies: {steps} VM instructions, {writer_claims} writer claims")


@pytest.mark.parametrize("store", [LEGACY_SCHEMA], indirect=True)
def test_inbox_index_upgrade_and_older_restore_preserve_ambiguity(store):
    ledger, engine = store
    con = ledger.con
    agent(ledger, engine, 1)
    agent(ledger, engine, 2, kind="job", wake=False)
    row = ledger.get(1)
    # The competing owner can be a non-agent job. A unique index would reject
    # this older snapshot instead of allowing the sweeper to fail safely.
    con.execute("UPDATE runs SET inbox_message_id=?,message_id=? WHERE run_id=2",
                (row["inbox_message_id"], row["message_id"]))
    con.commit()
    tables = ("users", "shells", "shell_messages", "wake_message", "runs", "run_agents")
    old_snapshot = "\n".join(line for table in tables for line in snapshot.dump_table(con, table))
    before = [tuple(item) for item in con.execute("SELECT run_id,inbox_message_id,message_id FROM runs ORDER BY run_id")]
    migrate.applied_set(con)
    con.executemany("INSERT INTO schema_migrations(filename) VALUES(?)", (
        (path.name,) for path in sorted(MIGRATIONS.glob("*.sql")) if path.name <= LEGACY_SCHEMA
    ))
    con.commit()
    assert INBOX_INDEX_MIGRATION in {path.name for path in migrate.pending(con)}
    migrate.apply(con, MIGRATIONS / INBOX_INDEX_MIGRATION)
    assert INBOX_INDEX_MIGRATION not in {path.name for path in migrate.pending(con)}
    assert con.execute("SELECT count(*) FROM schema_migrations WHERE filename=?", (INBOX_INDEX_MIGRATION,)).fetchone()[0] == 1
    assert "\n".join(line for table in tables for line in snapshot.dump_table(con, table)) == old_snapshot

    with sqlite3.connect(":memory:") as restored:
        restored.row_factory = sqlite3.Row
        apply_schema(restored)
        restored.executescript("PRAGMA foreign_keys=OFF;\n" + old_snapshot + "\nPRAGMA foreign_keys=ON;")
        for database in (con, restored):
            assert [tuple(item) for item in database.execute(
                "SELECT run_id,inbox_message_id,message_id FROM runs ORDER BY run_id"
            )] == before
            counts = retention.run_batch(database, engine, now=NOW, limit=1)
            assert counts["unsafe"] == 2 and counts["wake_bodies"] == 0
            assert database.execute("SELECT body FROM shell_messages").fetchone()[0] == "synthetic wake body"
            assert database.execute("SELECT body FROM wake_message").fetchone()[0] == "synthetic wake body"
            assert database.execute("PRAGMA foreign_key_check").fetchall() == []


def test_wake_preflight_rechecks_ambiguous_link_in_writer(store, monkeypatch):
    ledger, engine = store
    con = ledger.con
    agent(ledger, engine, 1)
    agent(ledger, engine, 2, kind="job", wake=False)
    row = ledger.get(1)
    transaction = retention.db_driver.write_transaction

    @contextmanager
    def competing_owner(connection, operation, **kwargs):
        # Model a write committed after candidate discovery and before the
        # sweeper can acquire the writer lock.
        connection.execute("UPDATE runs SET inbox_message_id=? WHERE run_id=2", (row["inbox_message_id"],))
        connection.commit()
        with transaction(connection, operation, **kwargs):
            yield

    monkeypatch.setattr(retention.db_driver, "write_transaction", competing_owner)
    counts = retention.run_batch(con, engine, now=NOW, limit=1)
    assert counts["unsafe"] == 1 and counts["wake_bodies"] == 1
    assert con.execute("SELECT body FROM shell_messages").fetchone()[0] == "synthetic wake body"
    assert "Expired conversation content" in con.execute("SELECT body FROM wake_message").fetchone()[0]
