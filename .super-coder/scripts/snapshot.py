#!/usr/bin/env python3
"""Serialize this fork's per-instance content + memory to text.

Dumps the per-instance tables of the live `shell_db.db` to the gitignored local
content path as a deterministic, idempotent SQL script:
each table is `DELETE`d then re-`INSERT`ed in primary-key order, so re-running
produces a byte-identical file (clean git diffs) and loading it is repeatable.

This is the *per-instance* serialization — it rebuilds THIS repo's content and
stays local. It never propagates to forks (that is migrations' job). Engine
skills are seeded from assets/ via migrations. Project-local skills are dumped
here so a fork can author its own skills without upstreaming them.

The snapshot wraps its body in PRAGMA foreign_keys=OFF/ON (outside the
transaction — SQLite ignores the pragma inside BEGIN/COMMIT) so tables can
be dumped in readability order rather than strict FK dependency order.
Needed because db_driver.connect() sets PRAGMA foreign_keys=ON on the
connection that rebuild.py uses to load the snapshot.

Usage:
    python3 .super-coder/scripts/snapshot.py
"""
from __future__ import annotations

import io
import json
import re
import shutil
import sqlite3
import sys
import tempfile
import urllib.error
import urllib.request
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import artifact_policy
import cli_credential
import database_owners
import db_driver
import instance_state
import managed_history
import ports
import seed_skills
import state_relocation
from _serialize_guard import require_admin

ENGINE = Path(__file__).resolve().parents[1]
REPO_ROOT = ENGINE.parent
# Both targets resolve when a snapshot opens them, never at import: `sc skill`
# imports this module from launched seats that cannot read the private state
# root (#1493). ``bind_state_targets`` and tests pin them.
DB_PATH: Path | None = None
# Generated instance state is always local and gitignored.
# Recovery-safe equivalent of ``artifact_policy.content_path()``; ``main``
# applies the ordinary selector before either target is opened.
OUT_PATH: Path | None = None
# One-release cleanup: if a not-yet-migrated fork still carries the old in-engine
# copy, remove it once we write the new one so it can't shadow or drift.
LEGACY_PATH = ENGINE / "snapshot" / "content.sql"


def bind_state_targets(*, database: Path, snapshot: Path) -> None:
    """Bind canonical targets after an in-process relocation cutover."""
    global DB_PATH, OUT_PATH
    DB_PATH = Path(database)
    OUT_PATH = Path(snapshot)


def _db_path() -> Path:
    if DB_PATH is not None:
        return DB_PATH
    return instance_state.maintenance_database_path(ENGINE)


def _out_path() -> Path:
    if OUT_PATH is not None:
        return OUT_PATH
    return instance_state.maintenance_snapshot_path(REPO_ROOT)


# Every durable Sprints v2 table.  Keep this as the one snapshot authority for
# the domain: tests compare it to the migrated schema so a future sprint_*
# table cannot silently fall out of rebuilds.  Generic conversations are
# listed before this group in PER_INSTANCE_TABLES because participant links,
# pointers, and wake attempts reference them.
SPRINT_INSTANCE_TABLES = [
    "sprint_spec_approvals",
    "sprints",
    "sprint_specs",
    "sprint_spec_revision_history",
    # Bindings load before participants because the latter's active-pointer
    # ownership trigger must be able to see the referenced immutable row.
    # Snapshot load has foreign_keys disabled, so the binding's participant FK
    # is reconciled when the complete snapshot is present.
    "sprint_participant_route_bindings",
    "sprint_participants",
    "sprint_participant_conversations",
    "sprint_cleanup_targets",
    "sprint_cleanup_requests",
    "sprint_work_units",
    "sprint_work_unit_tasks",
    "sprint_work_unit_dependencies",
    "wake_message",
    "sprint_wake_outbox",
    "sprint_wake_messages",
    "sprint_wake_attempts",
    "sprint_liveness_expectations",
    "sprint_registered_prs",
    "pr_subscriptions",
    "sprint_pr_work_units",
    "sprint_pr_transitions",
    "pr_subscription_transitions",
    "pr_subscription_poll_failures",
    "sprint_judgments",
    "sprint_reports",
    "sprint_events",
    "sprint_wake_recovery_messages",
]


# Per-instance tables, parents-before-children for readability.
# `schema_migrations` is excluded. Engine-authored skills are system content
# seeded from migrations; project-local skills are serialized by the special
# `skills` dumper below. Grant tables load after `skills`, so grants to local
# skill names resolve on rebuild.
PER_INSTANCE_TABLES = [
    "users",
    "shells",
    "shell_identity_entries",
    "shell_decisions",
    "shell_memory_archives",
    "roadmap",
    "documents",
    "flags",
    "spec_tasks",
    # feature_blockers is per-instance roadmap content (the blocking edges
    # between this fork's features), like roadmap/flags. Loads after `roadmap`
    # (both its FK targets), so the edges resolve on rebuild.
    "feature_blockers",
    "projects",
    "project_shells",
    "skills",
    "flavor_skills",
    "shell_skills",
    # shell_messages is per-instance memory (the inbox between this fork's
    # shells), so it survives a rebuild like flags/decisions — not a derived
    # cache. Loads after `shells` (its FK target). read_at is preserved, so an
    # unread message stays unread across a rebuild.
    "shell_messages",
    # flavor_defaults is operator-tuned launch config (the Default Models GUI:
    # model per harness + starred default harness, per flavor). Migrations seed
    # the engine's baseline; content.sql loads AFTER migrations on rebuild, so
    # the fork's edits win — without this the GUI's changes vanish on rebuild.
    "flavor_defaults",
    # chat_compaction_settings is operator-tuned like flavor_defaults (the
    # Harness tab cards' Auto and Idle compaction, Feature #95 spec #275):
    # without it a saved trigger or idle wait vanishes on rebuild and the
    # environment/defaults silently take over again.
    "chat_compaction_settings",
    # Browser-native conversations are durable instance truth: exact harness
    # refs, message queues, recovery evidence, replay events, and pending
    # outbox work must all survive update/rebuild. Parents precede
    # children so a snapshot stays readable and foreign-key-valid when loaded.
    "conversations",
    "active_shell_chats",
    "conversation_git_targets",
    # Immutable per-conversation boot snapshot: a child of conversations that
    # must survive rebuild with it, or every chat would rebind as legacy.
    "conversation_boot_snapshots",
    "conversation_retired_sessions",
    "conversation_upload_records",
    "conversation_messages",
    "conversation_runs",
    "conversation_events",
    "conversation_outbox",
    # Which running turn took a live-steered message (decision #496); a
    # child of conversation_messages and conversation_runs.
    "conversation_steers",
    # Sprints are durable orchestration truth, not a derived runtime cache.
    # This includes terminal rows and append-only evidence: numeric allocators,
    # exact approvals, active routes, retries, reports, and history must all
    # survive update/rebuild together.
    *SPRINT_INSTANCE_TABLES,
    "runs",
    # A subagent run's facts (harness, model, worktree, session) are part of
    # the run; without them a rebuilt agent row would name no harness.
    "run_agents",
    "engine_wake_receipts",
    "engine_wake_failures",
]

SNAPSHOT_ROW_FILTERS = {}


def quote(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, bytes):
        return "X'" + v.hex() + "'"
    return "'" + str(v).replace("'", "''") + "'"


def table_exists(con, name: str) -> bool:
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def engine_skill_names() -> list[str]:
    """Names the ENGINE SEED owns (seed_skills.seeded_skill_names — i.e.
    migrations/0001, upstream-materialized in a fork).

    Any live skill whose name is not in this set is project-local and belongs in
    local `content.sql`. Keyed off the seed, NOT asset-file presence (#253):
    a fork-authored skill keeps its SKILL.md under assets/skills/ as authoring
    source, and classifying by asset presence would silently drop it from
    content.sql — losing it on the next update's materialize.
    """
    return seed_skills.seeded_skill_names()


def dump_shell_skills(con) -> list[str]:
    """Bespoke grants resolved by skill NAME, not raw skill_id."""
    tombstones = seed_skills.tombstoned_skill_names()
    placeholders = ",".join("?" for _ in tombstones)
    rows = con.execute(
        "SELECT ss.shell_id, s.name FROM shell_skills ss "
        "JOIN skills s ON s.skill_id = ss.skill_id "
        "JOIN shells sh ON sh.shell_id = ss.shell_id "
        f"WHERE sh.flavor IS NULL AND s.name NOT IN ({placeholders}) "
        "ORDER BY ss.shell_id, s.name",
        tombstones,
    ).fetchall()
    lines = ["DELETE FROM shell_skills;"]
    for shell_id, name in rows:
        lines.append(
            f"INSERT INTO shell_skills (shell_id, skill_id) "
            f"SELECT {shell_id}, skill_id FROM skills WHERE name={quote(name)};")
    lines.append("")
    return lines


def dump_flavor_skills(con) -> list[str]:
    """Flavor packs resolved by skill NAME so catalogue id churn is harmless."""
    tombstones = seed_skills.tombstoned_skill_names()
    placeholders = ",".join("?" for _ in tombstones)
    rows = con.execute(
        "SELECT fs.flavor, s.name FROM flavor_skills fs "
        "JOIN skills s ON s.skill_id = fs.skill_id "
        f"WHERE s.name NOT IN ({placeholders}) ORDER BY fs.flavor, s.name",
        tombstones,
    ).fetchall()
    lines = ["DELETE FROM flavor_skills;"]
    for flavor, name in rows:
        lines.append(
            f"INSERT INTO flavor_skills (flavor, skill_id) "
            f"SELECT {quote(flavor)}, skill_id FROM skills WHERE name={quote(name)};")
    lines.append("")
    return lines


def dump_local_skills(con) -> list[str]:
    """Serialize project-local skills only, keyed by name.

    The engine seed owns active rows; the tombstone registry owns retired names.
    Everything outside both sets is fork-local content and must survive
    rebuild/update from snapshot.
    """
    engine_names = engine_skill_names()
    excluded_names = sorted(
        set(engine_names) | set(seed_skills.tombstoned_skill_names())
    )
    if engine_names:
        delete_line = (
            "DELETE FROM skills WHERE name NOT IN ("
            + ", ".join(quote(n) for n in engine_names)
            + ");"
        )
    else:
        delete_line = "DELETE FROM skills;"

    cols = [r[1] for r in con.execute("PRAGMA table_info(skills)")]
    mutable_cols = [c for c in cols if c != "skill_id"]
    insert_cols = ", ".join(mutable_cols)
    update_cols = [c for c in mutable_cols if c != "name"]
    update_clause = ", ".join(f"{c}=excluded.{c}" for c in update_cols)

    excluded_placeholders = ", ".join("?" for _ in excluded_names)
    local_where = (
        f"name NOT IN ({excluded_placeholders})" if excluded_names else "1=1"
    )
    rows = con.execute(
        f"SELECT {insert_cols} FROM skills WHERE {local_where} ORDER BY name",
        excluded_names,
    ).fetchall()

    lines = [
        "-- Project-local skills only. Engine-seeded skills come from migrations.",
        delete_line,
    ]
    for row in rows:
        vals = ", ".join(quote(v) for v in row)
        lines.append(
            f"INSERT INTO skills ({insert_cols}) VALUES ({vals}) "
            f"ON CONFLICT(name) DO UPDATE SET {update_clause};"
        )
    lines.append("")
    return lines


# Columns that must NEVER be serialized to content.sql — these are live
# credentials managed at runtime, not memory to
# preserve across a rebuild. `api_key` is (re)provisioned at rebuild time
# (rebuild.py's final backfill step) and again at server startup; `password_*`
# are launcher auth fields. Omitting them from the INSERT means they load as NULL
# on rebuild, which is correct: the key is re-minted by rebuild itself (so a
# rebuilt DB is never NULL-keyed, even under an already-running server) and they
# never enter the portable rebuild snapshot. This defense remains necessary
# even though the snapshot itself is ignored.
SENSITIVE_COLUMNS = {
    "shells": {"api_key", "api_key_rotated_at"},
    "users": {"password_hash", "password_salt"},
}


def _table_columns(con, table: str) -> list[str]:
    return [r[1] for r in con.execute(f"PRAGMA table_info({table})")]


def _insert_line(table: str, cols: list[str], row) -> str:
    vals = ", ".join(quote(v) for v in row)
    columns = ", ".join('"' + name.replace('"', '""') + '"' for name in cols)
    return f"INSERT INTO {table} ({columns}) VALUES ({vals});"


def _dependency_ordered_rows(
    rows,
    cols: list[str],
    *,
    table: str,
    identity: str,
    parent: str,
    scope: tuple[str, ...],
):
    """Order immutable self-references parent-first for trigger-safe replay."""
    identity_index = cols.index(identity)
    parent_index = cols.index(parent)
    scope_indexes = tuple(cols.index(column) for column in scope)

    def row_key(row) -> tuple:
        return tuple(row[index] for index in scope_indexes) + (row[identity_index],)

    by_key = {row_key(row): row for row in rows}
    if len(by_key) != len(rows):
        raise RuntimeError(f"snapshot: duplicate dependency identity in {table}")

    keys = [row_key(row) for row in rows]
    children: dict[tuple, list[tuple]] = {key: [] for key in keys}
    indegree = {key: 0 for key in keys}
    for key, row in zip(keys, rows):
        parent_identity = row[parent_index]
        if parent_identity is not None:
            parent_key = tuple(row[index] for index in scope_indexes) + (
                parent_identity,
            )
            if parent_key not in by_key:
                raise RuntimeError(
                    f"snapshot: missing dependency in {table}: {parent_key!r}"
                )
            children[parent_key].append(key)
            indegree[key] += 1

    ready = [key for key in keys if indegree[key] == 0]
    ordered = []
    cursor = 0
    while cursor < len(ready):
        key = ready[cursor]
        cursor += 1
        ordered.append(by_key[key])
        for child_key in children[key]:
            indegree[child_key] -= 1
            if indegree[child_key] == 0:
                ready.append(child_key)
    if len(ordered) != len(rows):
        raise RuntimeError(f"snapshot: dependency cycle in {table}")
    return ordered


def dump_dependency_ordered_table(
    con,
    table: str,
    *,
    identity: str,
    parent: str,
    scope: tuple[str, ...],
) -> list[str]:
    """Dump a self-referential table in legal immutable-insert order."""
    cols = _table_columns(con, table)
    rows = con.execute(
        f"SELECT {', '.join(cols)} FROM {table} ORDER BY rowid"
    ).fetchall()
    ordered = _dependency_ordered_rows(
        rows,
        cols,
        table=table,
        identity=identity,
        parent=parent,
        scope=scope,
    )
    lines = [f"DELETE FROM {table};"]
    lines.extend(_insert_line(table, cols, row) for row in ordered)
    lines.append("")
    return lines


def dump_sprints(con) -> list[str]:
    """Serialize lifecycle rows through their legal transition path.

    The schema correctly refuses inserting an armed/terminal Sprint directly.
    A rebuild therefore inserts the exact row as prepared (with no terminal
    outcome), then replays only the lifecycle edges needed to restore its
    projection.  All timestamps, generation identity, version, and plan fields
    are inserted at their original values and remain byte-for-byte unchanged.
    """
    table = "sprints"
    cols = _table_columns(con, table)
    rows = con.execute(
        f"SELECT {', '.join(cols)} FROM {table} ORDER BY rowid"
    ).fetchall()
    lifecycle_index = cols.index("lifecycle")
    outcome_index = cols.index("terminal_outcome")
    lines = [f"DELETE FROM {table};"]
    restores: list[tuple[str, list[str]]] = []
    for original in rows:
        row = list(original)
        lifecycle = str(row[lifecycle_index])
        outcome = row[outcome_index]
        sprint_id = row[cols.index("sprint_id")]
        if lifecycle != "prepared":
            row[lifecycle_index] = "prepared"
            row[outcome_index] = None
        lines.append(_insert_line(table, cols, row))
        transitions: list[str] = []
        if lifecycle in {"armed", "paused", "completed"}:
            transitions.append(
                f"UPDATE sprints SET lifecycle='armed' WHERE sprint_id={quote(sprint_id)};"
            )
        if lifecycle == "paused":
            transitions.append(
                f"UPDATE sprints SET lifecycle='paused' WHERE sprint_id={quote(sprint_id)};"
            )
        elif lifecycle == "completed":
            transitions.append(
                "UPDATE sprints SET lifecycle='completed', terminal_outcome="
                f"{quote(outcome)} WHERE sprint_id={quote(sprint_id)};"
            )
        elif lifecycle == "aborted":
            transitions.append(
                "UPDATE sprints SET lifecycle='aborted', terminal_outcome="
                f"{quote(outcome)} WHERE sprint_id={quote(sprint_id)};"
            )
        restores.append((lifecycle, transitions))
    # The unique partial index permits only one armed Sprint.  Restore every
    # row that finishes non-armed first, then the current armed row.  This is
    # independent of creation order (an older paused Sprint can be resumed
    # after a newer Sprint is paused).
    for lifecycle, transitions in restores:
        if lifecycle != "armed":
            lines.extend(transitions)
    for lifecycle, transitions in restores:
        if lifecycle == "armed":
            lines.extend(transitions)
    lines.append("")
    return lines


def dump_plain_table(con, table: str) -> list[str]:
    cols = _table_columns(con, table)
    cols = [c for c in cols if c not in SENSITIVE_COLUMNS.get(table, ())]
    if not cols:
        return []
    collist = ", ".join('"' + name.replace('"', '""') + '"' for name in cols)
    where = SNAPSHOT_ROW_FILTERS.get(table, "")
    rows = con.execute(
        f"SELECT {collist} FROM {table} {where} ORDER BY rowid"
    ).fetchall()
    lines = [f"DELETE FROM {table};"]
    for row in rows:
        lines.append(_insert_line(table, cols, row))
    lines.append("")
    return lines


def dump_table(con, table: str) -> list[str]:
    if table == "skills":
        return dump_local_skills(con)
    if table == "flavor_skills":
        return dump_flavor_skills(con)
    if table == "shell_skills":
        return dump_shell_skills(con)
    if table == "conversation_messages":
        return dump_dependency_ordered_table(
            con,
            table,
            identity="message_id",
            parent="caused_by_message_id",
            scope=("conversation_id",),
        )
    if table == "sprints":
        return dump_sprints(con)
    return dump_plain_table(con, table)


def _stream_table(con, table):
    if table in {"skills", "flavor_skills", "shell_skills", "sprints"}:
        yield from dump_table(con, table)
        return
    cols = [c for c in _table_columns(con, table) if c not in SENSITIVE_COLUMNS.get(table, ())]
    if not cols:
        return
    collist = ", ".join('"' + name.replace('"', '""') + '"' for name in cols)
    yield f"DELETE FROM {table};"
    if table == "conversation_messages":
        # The immutable cause trigger requires parent-first replay even if
        # legacy IDs were allocated out of order. SQLite's disk-backed sort
        # keeps Python memory independent of total conversation history.
        rows = con.execute(
            "WITH RECURSIVE ordered(id,depth) AS ("
            "SELECT message_id,0 FROM conversation_messages WHERE caused_by_message_id IS NULL "
            "UNION ALL SELECT m.message_id,o.depth+1 FROM conversation_messages m "
            "JOIN ordered o ON m.caused_by_message_id=o.id) "
            f"SELECT {collist} FROM conversation_messages JOIN ordered ON message_id=id ORDER BY depth,message_id"
        )
    else:
        where = SNAPSHOT_ROW_FILTERS.get(table, "")
        rows = con.execute(f"SELECT {collist} FROM {table} {where} ORDER BY rowid")
    count = 0
    for row in rows:
        yield _insert_line(table, cols, row)
        count += 1
    if table == "conversation_messages" and count != con.execute(
        "SELECT count(*) FROM conversation_messages"
    ).fetchone()[0]:
        raise ValueError("snapshot: missing or cyclic causal message")
    yield ""


def _instance_header(con):
    hint = managed_history.next_snapshot_check(con)
    yield from [
        "-- super-coder per-instance snapshot — GENERATED by scripts/snapshot.py.",
        "-- Idempotent: DELETE-then-INSERT per table, PK order. Loaded by rebuild.py.",
        "-- retention-next-utc: " + (hint.isoformat() if hint else "unknown"),
        "-- This file rebuilds THIS repo's content + memory; it stays local (never",
        "-- propagates to forks). Do not hand-edit — author via the shell or GUI, then",
        "-- `./sc snapshot`.",
        "", "PRAGMA foreign_keys=OFF;", "BEGIN;", "",
    ]


def _instance_lines(con, *, streaming=True):
    yield from _instance_header(con)
    for table in PER_INSTANCE_TABLES:
        if table_exists(con, table):
            yield from (_stream_table(con, table) if streaming else dump_table(con, table))
    yield from ["COMMIT;", "PRAGMA foreign_keys=ON;"]


def _snapshot_copy(con, path, *, now=None):
    if con.in_transaction:
        raise ValueError("snapshot requires a committed source connection")
    con.backup(path, pages=128)
    path.execute("PRAGMA temp_store=FILE")
    managed_history.scrub(path, now=now)


def serialize_instance(con, *, now=None) -> str:
    """Compatibility string API. Production persistence streams to disk."""
    with tempfile.TemporaryDirectory(prefix="sc-snapshot-") as scratch:
        with closing(sqlite3.connect(Path(scratch) / "copy.db")) as copy:
            _snapshot_copy(con, copy, now=now)
            return "\n".join(_instance_lines(copy)) + "\n"


def _write_snapshot(con, path):
    with path.open("x", encoding="utf-8") as handle:
        for line in _instance_lines(con):
            handle.write(line + "\n")
    path.chmod(0o600)


def persist_instance(con) -> Path:
    """Persist a coherent, scrubbed copy without changing the source DB."""
    artifact_policy.prepare_local_state()
    destination = _out_path()
    with managed_history.staging(destination) as candidate:
        with closing(sqlite3.connect(candidate.parent / "copy.db")) as copy:
            _snapshot_copy(con, copy)
            _write_snapshot(copy, candidate)
        managed_history.publish(candidate, destination, replace=destination.exists())
    return destination


# Accept the finite SQL grammar emitted by this serializer, including the
# older literal-only form. Never feed an existing file to executescript.
_IDENT = r'(?:[A-Za-z_][A-Za-z_0-9]*|"[A-Za-z_][A-Za-z_0-9]*")'
_LITERAL = r"(?:NULL|[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?|X'[0-9a-fA-F]*'|'(?:[^']++|'')*+')"
_LIST = rf"{_LITERAL}(?:\s*,\s*{_LITERAL})*"
_VALUES = rf"\({_LIST}\)(?:\s*,\s*\({_LIST}\))*"
_ASSIGNMENT = rf"(?P<lhs>[a-z_][a-z_0-9]*)\s*=\s*(?P<rhs>excluded\.[a-z_][a-z_0-9]*|{_LITERAL})"
_ASSIGNMENT_PATTERN = re.compile(_ASSIGNMENT, re.I)
# Legacy skill snapshots also used literal assignments and batched VALUES.
# Only those finite forms are accepted; no arbitrary expressions or queries.
_ASSIGNMENT_TEXT = rf"[a-z_][a-z_0-9]*\s*=\s*(?:excluded\.[a-z_][a-z_0-9]*|{_LITERAL})"
_INSERT = re.compile(
    rf"INSERT(?P<ignore> OR IGNORE)? INTO (?P<table>{_IDENT})\s*"
    rf"\((?P<cols>{_IDENT}(?:\s*,\s*{_IDENT})*)\)\s*VALUES\s*(?P<values>{_VALUES})"
    rf"(?:\s+ON CONFLICT\(name\) DO UPDATE SET (?P<upsert>{_ASSIGNMENT_TEXT}"
    rf"(?:\s*,\s*{_ASSIGNMENT_TEXT})*))?;", re.I,
)
_DELETE = re.compile(rf"DELETE FROM (?P<table>{_IDENT})(?: WHERE name NOT IN \({_LIST}\))?;", re.I)
_GRANT = re.compile(rf"INSERT(?: OR IGNORE)? INTO (shell_skills \(shell_id, skill_id\)|flavor_skills \(flavor, skill_id\)) SELECT {_LITERAL}, skill_id FROM skills WHERE name={_LITERAL};", re.I)
_SPRINT_UPDATE = re.compile(rf"UPDATE sprints SET lifecycle='(?:armed|paused|completed|aborted)'(?:, terminal_outcome={_LITERAL})? WHERE sprint_id={_LITERAL};", re.I)


def _statements(handle):
    # Group small line fragments so a multiline legacy statement cannot
    # accumulate millions of individual Python strings. Each fragment is
    # joined at most twice, preserving the normal single-row memory profile.
    blocks = []
    pieces = []
    size = 0
    quoted = False

    def append(piece):
        pieces.append(piece)
        if len(pieces) >= 256:
            blocks.append("".join(pieces))
            pieces.clear()

    for line in managed_history.snapshot_lines(handle):
        if not quoted and not size and (not line.strip() or line.lstrip().startswith("--")):
            continue
        start = 0
        for match in re.finditer("[';]", line):
            if match.group() == "'":
                quoted = not quoted
            elif not quoted:
                size += match.end() - start
                managed_history.check_statement_size(size)
                append(line[start:match.end()])
                yield "".join((*blocks, *pieces)).strip()
                blocks.clear()
                pieces.clear()
                size = 0
                start = match.end()
        remainder = line[start:]
        if quoted or size or remainder.strip():
            size += len(remainder)
            managed_history.check_statement_size(size)
            append(remainder)
    if quoted or size:
        raise ValueError("snapshot: incomplete statement")


# Only documents.body has presently been audited for this projection: it is
# unrelated durable text with no index, key, trigger or retention dependency.
# All other values and the complete reduced statement use the ordinary grammar.
_DOCUMENT_INSERT_START = re.compile(r'INSERT INTO (?:documents|"documents")\s*\(', re.IGNORECASE)
_DOCUMENT_VALUES = re.compile(
    rf'INSERT INTO (?:documents|"documents")\s*\((?P<cols>{_IDENT}(?:\s*,\s*{_IDENT})*)\)\s*VALUES\s*\(', re.IGNORECASE,
)
_SQL_TOKENS = re.compile(r"'+|[;(),]")
_SCAN_CHARS = 64 * 1024


class _ProjectedStatement:
    """Buffer bounded SQL while streaming one audited TEXT literal untouched.

    This is a lexical projection, not an SQL evaluator. Only a text quote at
    the beginning of the named document-body value is replaced. Everything
    outside its balanced, escaped literal goes through the existing full SQL
    grammar, with no executable input hidden by the projection.
    """

    def __init__(self, maximum_bytes):
        self.maximum_bytes = maximum_bytes
        self.blocks = []
        self.pieces = []
        self.size = 0
        self.start = None
        self.raw_size = 0
        self.quoted = False
        self.masking = False
        self.projected = False
        self.first_paren = True
        self.document_prefix = False
        self.body_column = None
        self.row_open = False
        self.column = 0
        self.value_blank = True

    def _append(self, text):
        self.size += len(text)
        managed_history.check_statement_size(self.size)
        self.pieces.append(text)
        if len(self.pieces) >= 256:
            self.blocks.append("".join(self.pieces))
            self.pieces.clear()

    def _sql(self):
        return "".join((*self.blocks, *self.pieces)).strip()

    def _open_row(self):
        if self.first_paren:
            self.first_paren = False
            self.document_prefix = bool(_DOCUMENT_INSERT_START.fullmatch(self._sql()))
        elif self.document_prefix:
            self.document_prefix = False
            header = _DOCUMENT_VALUES.fullmatch(self._sql())
            if header:
                columns = _insert_columns(header)
                if columns.count("body") == 1 and len(columns) == len(set(columns)):
                    self.body_column = columns.index("body")
        if self.body_column is not None and not self.row_open:
            self.row_open = True
            self.column = 0
            self.value_blank = True
        else:
            self.value_blank = False

    def feed(self, text, offset, byte_count, *, token=False):
        if self.start is None:
            if not text.strip():
                return None
            self.start = offset
        self.raw_size += byte_count
        quote = token and text.startswith("'")
        # A run of adjacent quotes can straddle read chunks. Odd runs toggle
        # SQL string state; even runs escape quotes. A nonquote after a closed
        # string ends the projection, and every such byte remains visible to
        # the ordinary SQL grammar.
        if self.masking:
            if self.quoted or quote:
                if "\x00" in text:
                    raise ValueError("snapshot: NUL in document literal")
                if quote:
                    self.quoted ^= bool(len(text) % 2)
                self._check_bytes()
                return None
            self.masking = False
        if quote:
            if (not self.quoted and self.row_open and self.column == self.body_column
                    and self.value_blank):
                self.masking = self.projected = True
                self._append("''")
            else:
                self._append(text)
            if not self.quoted:
                self.value_blank = False
            self.quoted ^= bool(len(text) % 2)
            self._check_bytes()
            return None
        self._append(text)
        self._check_bytes()
        if self.quoted:
            return None
        if token:
            if text == "(":
                self._open_row()
                return None
            if text == "," and self.row_open:
                self.column += 1
                self.value_blank = True
                return None
            if text == ")":
                self.row_open = False
            if text == ";":
                span = (self.start, self.raw_size) if self.projected else None
                return self._sql(), span
        if not text.isspace():
            self.value_blank = False
        return None

    def _check_bytes(self):
        if self.projected and self.raw_size > self.maximum_bytes:
            raise managed_history.OversizedSnapshotStatement("document INSERT exceeds SQLite replay limits")


def _projected_statements(handle, maximum_bytes):
    """Read UTF-8 in bounded chunks and retain original byte ranges for output.

    Newline translation is disabled by the caller so UTF-8 re-encoding each
    chunk measures the original on-disk bytes, including CRLF and bare CR.
    """
    offset = 0
    line_prefix = True
    comment = False
    state = _ProjectedStatement(maximum_bytes)
    while True:
        managed_history.check_budget()
        chunk = handle.readline(_SCAN_CHARS)
        if not chunk:
            break
        line_end = chunk.endswith(("\n", "\r"))
        if comment or (state.start is None and line_prefix and chunk.lstrip().startswith("--")):
            offset += len(chunk.encode("utf-8"))
            comment = not line_end
            line_prefix = line_end
            continue
        if state.start is None and line_prefix and not chunk.strip():
            offset += len(chunk.encode("utf-8"))
            continue
        start = 0
        for match in _SQL_TOKENS.finditer(chunk):
            prefix = chunk[start:match.start()]
            if prefix:
                count = len(prefix.encode("utf-8"))
                state.feed(prefix, offset, count)
                offset += count
            text = match.group()
            result = state.feed(text, offset, len(text), token=True)
            offset += len(text)  # all structural tokens are ASCII
            if result is not None:
                yield result
                state = _ProjectedStatement(maximum_bytes)
            start = match.end()
        remainder = chunk[start:]
        if remainder:
            count = len(remainder.encode("utf-8"))
            state.feed(remainder, offset, count)
            offset += count
        line_prefix = line_end
    if state.start is not None:
        raise ValueError("snapshot: incomplete statement")


_TRANSACTION_STATEMENTS = {"BEGIN;", "COMMIT;", "PRAGMA foreign_keys=OFF;", "PRAGMA foreign_keys=ON;"}
_EXPIRY_COLUMNS = {
    "conversation_messages": "content_expired_at",
    "conversation_events": "content_expired_at",
    "conversation_runs": "errors_expired_at",
}
# Only these saved rows can change during the detached retention scrub.
_REDACTED_TABLES = {
    "conversations", "conversation_messages", "conversation_events", "conversation_runs",
    "conversation_outbox", "conversation_boot_snapshots", "conversation_steers",
    "active_shell_chats", "engine_wake_receipts", "runs", "shell_messages", "wake_message",
}


def _insert_columns(insert):
    return [col.strip().strip('"').lower() for col in insert["cols"].split(",")]


def _validated_statements(con, entry, *, project_documents=False):
    """Use exactly the same finite grammar for replay and projected rewriting."""
    schema_columns = {}
    with entry.open() as raw, io.TextIOWrapper(raw, encoding="utf-8", newline="") as handle:
        if project_documents:
            # The original statement must fit SQLite's existing limits even
            # though its audited text value never enters the candidate DB.
            maximum = min(con.getlimit(sqlite3.SQLITE_LIMIT_LENGTH),
                          con.getlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH))
            statements = _projected_statements(handle, maximum)
        else:
            statements = ((statement, None) for statement in _statements(handle))
        for statement, span in statements:
            if span is None and statement in _TRANSACTION_STATEMENTS:
                continue
            insert = _INSERT.fullmatch(statement)
            delete = _DELETE.fullmatch(statement)
            if span is not None and (not insert or insert["table"].strip('"').lower() != "documents"
                                     or _insert_columns(insert).count("body") != 1):
                raise ValueError("snapshot: invalid document projection")
            if insert:
                table = insert["table"].strip('"').lower()
                cols = set(_insert_columns(insert))
                if table not in PER_INSTANCE_TABLES:
                    raise ValueError("snapshot: unsupported table or column")
                if table not in schema_columns:
                    schema_columns[table] = set(_table_columns(con, table))
                if not cols <= schema_columns[table]:
                    raise ValueError("snapshot: unsupported table or column")
                if insert["ignore"] and table not in {"users", "shells", "shell_skills", "flavor_skills"}:
                    raise ValueError("snapshot: unsupported conflict policy")
                if insert["upsert"]:
                    if table != "skills":
                        raise ValueError("snapshot: unsupported upsert")
                    for assignment in _ASSIGNMENT_PATTERN.finditer(insert["upsert"]):
                        lhs = assignment["lhs"].lower()
                        rhs = assignment["rhs"].lower()
                        if lhs not in cols or (rhs.startswith("excluded.") and rhs != "excluded." + lhs):
                            raise ValueError("snapshot: unsupported upsert")
            elif delete:
                table = delete["table"].strip('"').lower()
                if table not in PER_INSTANCE_TABLES or (" WHERE " in statement.upper() and table != "skills"):
                    raise ValueError("snapshot: unsupported delete")
            elif not (_GRANT.fullmatch(statement) or _SPRINT_UPDATE.fullmatch(statement)):
                raise ValueError("snapshot: unsupported generated statement")
            yield statement, insert, delete, span


def load_generated_snapshot(con, path: Path, *, ownership=None):
    """Replay only known generated statements into an isolated rebuild DB."""
    _load_generated_snapshot(con, path, ownership=ownership)


def _load_generated_snapshot(con, path: Path, *, ownership=None, project_documents=False):
    """Replay and record the saved projection for snapshot maintenance."""
    entry = ownership or managed_history.OwnedCopy.attest(path)
    if entry.path != path.absolute():
        raise ValueError("snapshot: ownership does not match source")
    if con.in_transaction:
        raise ValueError("snapshot load requires a committed candidate")
    projection = {}
    unmarked = set()
    legacy_title = legacy_session = False
    con.execute("PRAGMA foreign_keys=OFF")
    con.execute("BEGIN")
    try:
        for statement, insert, delete, _ in _validated_statements(con, entry, project_documents=project_documents):
            if insert:
                table = insert["table"].strip('"').lower()
                cols = _insert_columns(insert)
                if not projection.get(table):
                    projection[table] = cols
                if table in _EXPIRY_COLUMNS and _EXPIRY_COLUMNS[table] not in cols:
                    unmarked.add(table)
                if table == "conversations":
                    legacy_title |= "title_created_at" not in cols
                    legacy_session |= "session_bound_at" not in cols
            elif delete:
                projection.setdefault(delete["table"].strip('"').lower(), None)
            con.execute(statement)
        # Infer historical ages after all historical events/runs are present.
        for needed, name in ((legacy_title, "title_created_at"), (legacy_session, "session_bound_at")):
            if needed and name in _table_columns(con, "conversations"):
                sql = managed_history._migration_sql("0304_conversation_retention.sql", rf"UPDATE conversations\s+SET {name}=.*?;")
                con.execute(sql)
        con.commit()
        return projection, unmarked
    finally:
        if con.in_transaction:
            con.rollback()
        con.execute("PRAGMA foreign_keys=ON")


def _restore_legacy_markers(con, unmarked, now):
    """Recognize already-redacted legacy rows only in the detached candidate.

    Their original schema cannot serialize a marker. A repeat sweep must not
    rewrite the same safe rows indefinitely. Pending work remains eligible for
    the ordinary scrub, even when its body is already a placeholder.
    """
    params = {"boundary": managed_history.policy.cutoff_stamp(now),
              "stamp": now.astimezone(UTC).isoformat(), "marker": managed_history.MARKER,
              "code": managed_history.CODE}
    if "conversation_messages" in unmarked:
        con.execute("""
            UPDATE conversation_messages SET content_expired_at=:stamp
            WHERE content_expired_at IS NULL AND body=:marker
              AND COALESCE(julianday(created_at),0)<=julianday(:boundary)
              AND state IN ('completed','failed','cancelled')
              AND NOT EXISTS (SELECT 1 FROM conversation_outbox o WHERE o.message_id=conversation_messages.message_id AND o.state IN ('pending','claimed'))
              AND NOT EXISTS (SELECT 1 FROM conversation_runs r WHERE r.trigger_message_id=conversation_messages.message_id AND (r.state IN ('leased','starting','running') OR r.process_pid IS NOT NULL))
              AND NOT EXISTS (SELECT 1 FROM conversation_steers s WHERE s.message_id=conversation_messages.message_id AND s.state IN ('sending','acknowledged'))
              AND NOT EXISTS (SELECT 1 FROM engine_wake_receipts w WHERE w.conversation_message_id=conversation_messages.message_id AND w.settled_at IS NULL)
        """, params)
    if "conversation_events" in unmarked:
        # Reuse the canonical one-way event expiry writer. Keyset batches
        # over immutable event IDs avoid holding history in Python or changing
        # a cursor's eligibility while it is being consumed.
        after = -(2 ** 63)
        while after <= 2 ** 63 - 1:
            rows = con.execute("""
                SELECT event_id,conversation_id FROM conversation_events
                WHERE event_id>=:after AND content_expired_at IS NULL
                  AND COALESCE(julianday(created_at),0)<=julianday(:boundary)
                  AND payload=(SELECT payload FROM conversation_retention_event_metadata WHERE event_id=conversation_events.event_id)
                ORDER BY event_id LIMIT :limit
            """, {**params, "after": after, "limit": managed_history.policy.BATCH_SIZE}).fetchall()
            if not rows:
                break
            for row in rows:
                managed_history.policy._expire_target(con, "events", row, params["stamp"])
            after = rows[-1][0] + 1
    if "conversation_runs" in unmarked:
        con.execute("""
            UPDATE conversation_runs SET errors_expired_at=:stamp
            WHERE errors_expired_at IS NULL AND error_detail IS NULL
              AND error_code IN ('SHELL_BUSY','CLI_SEAT_WAKE','CONVERSATION_RUN_REAPED',:code)
              AND COALESCE(julianday(COALESCE(ended_at,started_at,(SELECT created_at FROM conversation_messages m WHERE m.message_id=conversation_runs.trigger_message_id))),0)<=julianday(:boundary)
        """, params)
    con.commit()


def _projected_rows(con, table, insert, keys):
    """Read scrubbed values for the exact saved row keys and columns."""
    cols = _insert_columns(insert)
    if not keys or not set(keys) <= set(cols):
        raise ValueError("snapshot: redaction requires original primary keys")
    indices = [cols.index(key) for key in keys]
    selection = ",".join(f'"{col}"' for col in cols)
    predicate = " AND ".join(f'"{key}" IS ?' for key in keys)
    # The VALUES text comes from the restricted literal-only INSERT grammar.
    # SQLite parses the literals without executing any statement from the file.
    for row in con.execute("VALUES " + insert["values"]):
        refreshed = con.execute(f"SELECT {selection} FROM {table} WHERE {predicate}", tuple(row[index] for index in indices)).fetchone()
        if refreshed is not None:
            yield _insert_line(table, cols, refreshed)
        elif table != "conversation_boot_snapshots":
            raise ValueError("snapshot: saved row missing during redaction")


def _copy_statement(source, output, span):
    start, remaining = span
    source.seek(start)
    while remaining:
        managed_history.check_budget()
        chunk = source.read(min(128 * 1024, remaining))
        if not chunk:
            raise ValueError("snapshot: original document statement truncated")
        output.write(chunk)
        remaining -= len(chunk)
    output.write(b"\n")


def _write_projected_snapshot(con, entry, candidate, projection):
    """Rewrite only redacted rows, keeping original table and column lists."""
    primary_keys = {}
    with entry.open() as source, candidate.open("xb") as handle:
        def write_line(line):
            handle.write((line + "\n").encode("utf-8"))

        for line in _instance_header(con):
            write_line(line)
        for statement, insert, _, span in _validated_statements(con, entry, project_documents=True):
            table = insert["table"].strip('"').lower() if insert else None
            if table in _REDACTED_TABLES:
                if span is not None:
                    raise ValueError("snapshot: cannot project a redaction target")
                if table not in primary_keys:
                    primary_keys[table] = [row[1] for row in sorted(con.execute(f"PRAGMA table_info({table})"), key=lambda row: row[5]) if row[5]]
                for line in _projected_rows(con, table, insert, primary_keys[table]):
                    write_line(line)
            elif span is not None:
                _copy_statement(source, handle, span)
            else:
                write_line(statement)
        # A modern snapshot may have saved an empty retirement table. Add
        # newly retired refs only when that table was represented in its floor.
        if "conversation_retired_sessions" in projection:
            cols = projection["conversation_retired_sessions"] or ["conversation_id", "session_ref", "retired_at"]
            selection = ",".join(f'"{col}"' for col in cols)
            for row in con.execute(f"SELECT {selection} FROM conversation_retired_sessions r WHERE NOT EXISTS (SELECT 1 FROM temp.saved_retired_refs s WHERE s.conversation_id=r.conversation_id AND s.session_ref=r.session_ref) ORDER BY conversation_id,session_ref"):
                write_line(_insert_line("conversation_retired_sessions", cols, row))
        handle.write(b"COMMIT;\nPRAGMA foreign_keys=ON;\n")
    candidate.chmod(0o600)


def next_maintenance_check(entry: managed_history.OwnedCopy):
    """Read the advisory deadline from a known current generated snapshot.

    Legacy/unknown snapshots return None and need a full pass. The job must
    refresh its attested identity after any write before using this hint.
    """
    with entry.open() as handle:
        for _ in range(3):
            line = handle.readline(512).decode("utf-8")
            if line.startswith("-- retention-next-utc: "):
                value = line.removeprefix("-- retention-next-utc: ").strip()
                try:
                    deadline = datetime.fromisoformat(value)
                    return deadline if deadline.tzinfo is not None else None
                except ValueError:
                    return None
    return None


def _guard_document_projection(con):
    """Fail closed if a trusted migration changes the body dependency contract.

    The synthetic replay preserves every document key and field except this
    nullable plain TEXT value. Its schema has no constraint or index on body,
    and retention must neither read that value nor modify the document table.
    """
    body = next((row for row in con.execute("PRAGMA table_xinfo(documents)") if row[1] == "body"), None)
    if body is None or tuple(body[2:]) != ("TEXT", 0, None, 0, 0) or "documents" in _REDACTED_TABLES:
        raise ValueError("snapshot: document projection schema changed")
    schema, = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='documents'").fetchone()
    # The sole body reference is its column declaration. An inline CHECK,
    # generated field, expression or self-reference would invalidate the mask.
    if len(re.findall(r"\bbody\b", schema, re.IGNORECASE)) != 1:
        raise ValueError("snapshot: document body has schema dependencies")
    for kind, table, sql in con.execute("SELECT type,tbl_name,sql FROM sqlite_master WHERE type IN ('index','trigger') AND sql IS NOT NULL"):
        if (table == "documents" and kind == "trigger"
                or (table == "documents" or kind == "trigger" and re.search(r"\bdocuments\b", sql, re.IGNORECASE))
                and re.search(r"\bbody\b", sql, re.IGNORECASE)):
            raise ValueError("snapshot: document body has schema dependencies")


def _protect_projected_documents(con, *, replay):
    # Additional runtime fence against a future retention query that depends
    # on the masked value, or attempts to modify unrelated document data.
    def authorize(action, table, column, database, trigger):
        if table == "documents" and (action == sqlite3.SQLITE_READ and column == "body"
                or action == sqlite3.SQLITE_UPDATE
                or not replay and action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE)):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    con.set_authorizer(authorize)


def _load_snapshot_copy(con, entry, now):
    managed_history.configure_maintenance(con)
    con.executescript((ENGINE / "schema.sql").read_text())
    for migration in sorted((ENGINE / "migrations").glob("*.sql")):
        managed_history.check_budget()
        con.executescript(migration.read_text())
    _guard_document_projection(con)
    _protect_projected_documents(con, replay=True)
    projection, unmarked = _load_generated_snapshot(con, entry.path, ownership=entry, project_documents=True)
    _protect_projected_documents(con, replay=False)
    _restore_legacy_markers(con, unmarked, now)
    if "conversation_retired_sessions" in projection:
        con.execute("CREATE TEMP TABLE saved_retired_refs AS SELECT conversation_id,session_ref FROM conversation_retired_sessions")
        con.execute("CREATE UNIQUE INDEX temp.saved_retired_ref_keys ON saved_retired_refs(conversation_id,session_ref)")
    return projection


def copy_generated_snapshot(source: Path, destination: Path, *, now=None):
    """Localize a historical generated snapshot without publishing old content."""
    entry = managed_history.OwnedCopy.attest(source)
    now = managed_history.policy.utcnow() if now is None else now
    original = entry.check()
    with managed_history.staging(destination) as candidate:
        with closing(sqlite3.connect(candidate.parent / "copy.db", cached_statements=0)) as con:
            projection = _load_snapshot_copy(con, entry, now)
            counts = managed_history.scrub(con, now=now)
            if con.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("snapshot: foreign-key check failed")
            if any(counts.values()):
                _write_projected_snapshot(con, entry, candidate, projection)
            else:
                with entry.open() as handle, candidate.open("xb") as output:
                    shutil.copyfileobj(handle, output, length=128 * 1024)
                candidate.chmod(0o600)
        _check_snapshot_unchanged(entry, original)
        managed_history.publish(candidate, destination)


def _check_snapshot_unchanged(entry, original):
    current = entry.check()
    if (current.st_size, current.st_mtime_ns, current.st_ctime_ns) != (original.st_size, original.st_mtime_ns, original.st_ctime_ns):
        raise ValueError("snapshot: source changed during maintenance")


def maintain_snapshot(entry: managed_history.OwnedCopy, *, now=None, dry_run=False, checked_until=None):
    """One inventoried generated snapshot, without opening the live DB."""
    original = entry.check()
    now = managed_history.policy.utcnow() if now is None else now
    with managed_history.staging(entry.path) as candidate:
        with closing(sqlite3.connect(candidate.parent / "copy.db", cached_statements=0)) as con:
            projection = _load_snapshot_copy(con, entry, now)
            counts = managed_history.scrub(con, now=now, dry_run=dry_run)
            if checked_until is not None and not dry_run:
                checked_until(managed_history.next_snapshot_check(con))
            if dry_run or not any(counts.values()):
                _check_snapshot_unchanged(entry, original)
                return counts, entry
            if con.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("snapshot: foreign-key check failed")
            _write_projected_snapshot(con, entry, candidate, projection)
        managed_history.check_budget()
        _check_snapshot_unchanged(entry, original)
        managed_history.publish(candidate, entry.path, replace=True)
    return counts, managed_history.OwnedCopy.attest(entry.path)


def _main_under_lease() -> int:
    copied = artifact_policy.prepare_local_state()
    if copied:
        print(f"snapshot: localized {len(copied)} existing artifact(s)")
    db_path = _db_path()
    if not db_path.exists():
        raise SystemExit(f"snapshot: no live DB at {db_path} — run `./sc rebuild` first.")
    con = db_driver.connect(db_path)
    try:
        reconciled = seed_skills.reconcile_tombstoned_skills(con)
        pack_changes = seed_skills.reconcile_standard_flavor_packs(con)
        persist_instance(con)
    finally:
        con.close()
    if reconciled.changed_names:
        print(
            "snapshot: removed tombstoned skills "
            f"({', '.join(reconciled.changed_names)}; "
            f"{reconciled.grant_count} grant(s))"
        )
    if pack_changes:
        print(f"snapshot: standard flavor grants reconciled ({pack_changes})")
    # Older generated snapshots may be distinct restore points. The copy
    # owner inventories and maintains them through maintain_snapshot().
    try:
        displayed = _out_path().relative_to(REPO_ROOT)
    except ValueError:
        displayed = _out_path()
    print(f"snapshot: wrote {displayed}")
    return 0


def _main_runtime_owned() -> int:
    """Serialize a coherent read view while the healthy API owns the runtime."""
    copied = artifact_policy.prepare_local_state()
    if copied:
        print(f"snapshot: localized {len(copied)} existing artifact(s)")
    db_path = _db_path()
    if not db_path.exists():
        raise SystemExit(f"snapshot: no live DB at {db_path} — run `./sc rebuild` first.")
    con = db_driver.connect(db_path)
    try:
        persist_instance(con)
    finally:
        con.close()
    try:
        displayed = _out_path().relative_to(REPO_ROOT)
    except ValueError:
        displayed = _out_path()
    print(f"snapshot: wrote {displayed}")
    return 0


def _runtime_health(base: str) -> dict | None:
    """Read the identity a runtime publishes, or None when none answers."""
    try:
        with urllib.request.urlopen(base + "/api/health", timeout=10) as response:
            payload = json.loads(response.read())
    except (urllib.error.URLError, OSError, ValueError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


def _owns_this_checkout(health: dict) -> bool:
    """True unless the runtime answering our port names a different repo.

    An engine older than this field cannot be checked, so it is accepted: that
    is exactly the pre-existing behaviour, and `./sc update` serializes through
    the live runtime it is about to replace. Refusing there would break the
    update it is meant to protect.
    """
    root = health.get("repo_root")
    if not isinstance(root, str) or not root:
        return True
    return Path(root) == REPO_ROOT


def _snapshot_via_runtime_api() -> str | None:
    """Ask this repo's healthy runtime to serialize; None when it is absent.

    The target is always the port THIS repo resolves — never the ambient
    ``SC_API_BASE``. Inside a launched shell that variable names the runtime of
    the installation that booted the seat, so an install or update run from
    such a seat handed its serialize command to a foreign instance: that
    instance re-dumped its own DB and the new checkout was left with no
    content.sql. The port is checked too, because a non-sibling fork with the
    same derived offset is invisible to the sibling registry and can already be
    answering on it.
    """
    port = ports.resolve(persist=False).get("port")
    if not isinstance(port, int):
        return None
    base = f"http://127.0.0.1:{port}"
    health = _runtime_health(base)
    if health is None:
        return None
    if not _owns_this_checkout(health):
        served = health.get("repo_root") or health.get("repo") or "unknown"
        print(
            f"snapshot: {base} is serving {served}, not {REPO_ROOT} — "
            "serializing this checkout offline instead"
        )
        return None
    # The review API answers `/api/*` only to a signed-in browser or to a
    # credential it accepts (Feature #94). This verb presents the engine CLI
    # credential THIS checkout's runtime published for the port being called,
    # never another port's and never an ambient `SC_API_TOKEN`, which may
    # belong to another installation (see above).
    # No credential on disk means a runtime from before sign-in, which asks
    # for none.
    request = urllib.request.Request(
        base + "/api/scripts/snapshot", data=b"", method="POST",
        headers=cli_credential.authorization(port),
    )
    try:
        with urllib.request.urlopen(request, timeout=185) as response:
            raw_payload = response.read()
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise SystemExit(
                "snapshot: " + cli_credential.refused(port, exc.code)
            ) from exc
        try:
            payload = json.loads(exc.read())
            detail = payload.get("output") or payload.get("error") or str(exc)
        except (ValueError, AttributeError):
            detail = str(exc)
        raise SystemExit(f"snapshot: runtime-owned serialization failed: {detail}") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ConnectionRefusedError):
            return None
        raise SystemExit(
            f"snapshot: runtime API request failed: {exc.reason}"
        ) from exc
    except ConnectionRefusedError:
        return None
    except OSError as exc:
        raise SystemExit(f"snapshot: runtime API request failed: {exc}") from exc
    try:
        payload = json.loads(raw_payload)
    except (ValueError, TypeError) as exc:
        raise SystemExit("snapshot: runtime API returned an invalid response") from exc
    if not payload.get("ok"):
        raise SystemExit(
            "snapshot: runtime-owned serialization failed: "
            + str(payload.get("output") or "unknown API failure")
        )
    return str(payload.get("output") or "snapshot: runtime-owned serialization complete")


def _refuse_live_database_owners() -> None:
    """Run the current ownership gate, also beside an older updater.

    The first update from an older engine imports this module fresh from the
    new floor while that updater's own state_relocation stays loaded, so the
    call below would run the old engine's Mac probe. That probe refused on any
    lsof error and on its own process's descriptor lines without saying what
    it found. A state_relocation that predates database_owners is that case:
    go to the current probe directly.
    """
    if sys.platform == "darwin" and not hasattr(state_relocation, "database_owners"):
        database_owners.refuse(_db_path())
        return
    state_relocation.refuse_live_database_owners(_db_path())


def main(*, lease_held: bool = False, runtime_owned: bool = False) -> int:
    instance_state.active_database_path(ENGINE)
    if not lease_held:
        # An in-process caller already holding the exclusive maintenance lease
        # (update's cutover) passed the maintenance gate to acquire it; its
        # ambient shell identity must not decide a mid-cutover serialization.
        require_admin("snapshot")
    if runtime_owned:
        return _main_runtime_owned()
    if not lease_held:
        runtime_output = _snapshot_via_runtime_api()
        if runtime_output is not None:
            print(runtime_output)
            return 0
    if lease_held:
        _refuse_live_database_owners()
        return _main_under_lease()
    state = instance_state.maintenance_state(ENGINE)
    with state_relocation.exclusive_maintenance(state, command="snapshot"):
        _refuse_live_database_owners()
        return _main_under_lease()


if __name__ == "__main__":
    from cli_entry import run_cli

    def cli_main(argv: list[str]) -> int:
        if argv == ["--runtime-owned"]:
            return main(runtime_owned=True)
        if argv:
            raise SystemExit("usage: snapshot.py")
        return main()

    raise SystemExit(run_cli(cli_main, sys.argv[1:]))
