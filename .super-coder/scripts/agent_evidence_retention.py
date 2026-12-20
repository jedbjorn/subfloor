"""Bounded expiry of engine-owned headless agent evidence.

The caller supplies the engine directory and ledger connection. Native sessions,
managed restore points and browser conversation messages have separate owners.
"""
from __future__ import annotations

import json
import os
import stat
import time
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path

import conversation_retention
import db_driver
from runs import TERMINAL, process_alive

BATCH_SIZE = 32
META_MAX = 128 * 1024
# These names are written by job._launch_agent / supervise_agent. The Codex
# last-message file is only owned when the recorded spawn plan specifies it.
STREAM_FILES = ("log", "stderr.log", "result.md")


def _stamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None


def _identity(info):
    return info.st_dev, info.st_ino


def _file_version(info):
    return _identity(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns


class UnsafeEvidence(ValueError):
    pass


class EvidenceDirectory:
    """Pin every path component without following links, including the root."""

    def __init__(self, path: Path, stack: ExitStack):
        if not path.is_absolute() or ".." in path.parts:
            raise UnsafeEvidence()
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        self.fd = os.open(path.anchor, flags)
        stack.callback(os.close, self.fd)
        self.parents = []
        for name in path.parts[1:]:
            parent = self.fd
            self.fd = os.open(name, flags, dir_fd=parent)
            stack.callback(os.close, self.fd)
            self.parents.append((parent, name, self.fd))

    def check_path(self):
        for parent, name, child in self.parents:
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if _identity(current) != _identity(os.fstat(child)):
                raise UnsafeEvidence()

    def regular(self, name):
        info = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise UnsafeEvidence()
        return info

    def metadata(self):
        info = self.regular("meta.json")
        fd = os.open("meta.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
        with os.fdopen(fd, "rb") as handle:
            opened = os.fstat(handle.fileno())
            if _file_version(info) != _file_version(opened) or opened.st_nlink != 1:
                raise UnsafeEvidence()
            raw = handle.read(META_MAX + 1)
        if len(raw) > META_MAX:
            raise UnsafeEvidence()
        meta = json.loads(raw)
        if not isinstance(meta, dict):
            raise UnsafeEvidence()
        return meta, info

    def remove(self, name, meta_info):
        try:
            info = self.regular(name)
        except FileNotFoundError:
            return False
        self.check_path()
        if _file_version(self.regular("meta.json")) != _file_version(meta_info):
            raise UnsafeEvidence()
        if _file_version(self.regular(name)) != _file_version(info):
            raise UnsafeEvidence()
        # unlinkat never follows the final component, even if it is replaced
        # by a link after the check. No file is opened for writing/truncation.
        os.unlink(name, dir_fd=self.fd)
        return True


def _quiet(row):
    for pid, ticks in (("pid", "start_ticks"), ("supervisor_pid", "supervisor_start_ticks")):
        if row.get(pid) is not None and process_alive(
            row[pid], row.get(ticks), row.get("boot_id")
        ) is not False:
            return False
    return True


def _files(row, engine, boundary, counts):
    path = engine / "run" / "runs" / str(row["run_id"])
    if row["evidence_path"] != str(path / "log"):
        counts["unsafe"] += 1
        return
    try:
        with ExitStack() as stack:
            try:
                directory = EvidenceDirectory(path, stack)
            except FileNotFoundError:
                return  # run never created its directory, or it is already gone
            meta, meta_info = directory.metadata()
            if (
                meta.get("run_id") != row["run_id"] or meta.get("kind") != "agent"
                or meta.get("cwd") != row["cwd"] or meta.get("log") != row["evidence_path"]
                or meta.get("cmd") != json.loads(row["argv"])
                or not isinstance(meta.get("agent"), dict)
                or meta["agent"].get("harness") != row["harness"]
            ):
                raise UnsafeEvidence()
            if not _quiet(meta):
                counts["deferred"] += 1
                return
            # The brief is written before the supervisor starts. The stream
            # and final message may contain content up through finalization.
            # Ledger times and final metadata are creation upper bounds, so
            # copying/touching files cannot extend their retention lifetime.
            finished = _stamp(row["finished_at"])
            local_finished = _stamp(meta.get("finished_at"))
            if local_finished is None:
                # A lost supervisor can die before recording its child. Both
                # incarnations must be known and proven gone for an unfinished
                # directory to be safe. A terminal ledger alone cannot prove
                # that its harness stopped.
                if row["state"] != "lost" or not all(
                    row[key] or meta.get(key) for key in ("pid", "supervisor_pid")
                ):
                    counts["deferred"] += 1
                    return
                local_finished = finished
            created = _stamp(row["created_at"])
            if created is None or min(finished, local_finished) < created:
                raise UnsafeEvidence()
            brief_time = max(created, _stamp(meta.get("started_at")) or local_finished)
            names = []
            if brief_time <= boundary:
                names.append("brief.md")
            if max(finished, local_finished) <= boundary:
                names.extend(STREAM_FILES)
                if meta["agent"].get("result", {}).get("source") == "file":
                    names.append("last-message.md")
            for name in names:
                try:
                    counts["files"] += directory.remove(name, meta_info)
                except (OSError, UnsafeEvidence):
                    counts["unsafe"] += 1
    except (OSError, ValueError, TypeError, AttributeError):
        counts["unsafe"] += 1


# The same link and sender/receiver/dedupe proof is used for live and detached
# content. A standalone result must belong to exactly one ledger row.
WAKE_OWNERSHIP = (
    ("shell_messages", "inbox_message_id",
     "m.from_shell_id=r.owner_shell_id AND m.to_shell_id=r.owner_shell_id "
     "AND m.kind='result' AND m.dedupe_key='run-'||r.run_id||'-terminal'"),
    ("wake_message", "message_id",
     "m.sender_shell_id IS NULL AND m.receiver_shell_id=r.owner_shell_id "
     "AND m.sprint_id IS NULL AND m.message_kind='result' "
     "AND m.idempotency_key='run-'||r.run_id||'-terminal'"),
)


def detached_wake_rows(con):
    """SQL-only ownership inventory. Captured process/delivery state is stale.

    Group all links (including non-agent rows) once, even on pre-0305 floors
    lacking the inbox index. The caller uses disk-backed temporary storage.
    Yield only body candidates, with normalized timestamps and placeholders.
    """
    def normalized(value):
        stamp = _stamp(value)
        return stamp.astimezone(UTC).isoformat(timespec="microseconds") if stamp else None

    con.create_function("agent_retention_stamp", 1, normalized, deterministic=True)
    for table, link, ownership in WAKE_OWNERSHIP:
        required = {
            "runs": {"run_id", "kind", "cwd", "state", "terminal_json", "finished_at", "owner_shell_id", link},
            "run_agents": {"run_id", "harness", "worktree"},
            table: {"message_id", "body", "created_at"} | (
                {"from_shell_id", "to_shell_id", "kind", "dedupe_key"} if table == "shell_messages"
                else {"sender_shell_id", "receiver_shell_id", "sprint_id", "message_kind", "idempotency_key"}),
        }
        if any(not cols <= {row[1] for row in con.execute(f"PRAGMA table_info({name})")}
               for name, cols in required.items()):
            continue
        placeholder = "'Run '||r.run_id||' ('||r.state||'): '||?"
        terminal = ",".join("'" + state + "'" for state in sorted(TERMINAL))
        sql = f"""
            SELECT m.message_id,agent_retention_stamp(m.created_at) AS age,
                   {placeholder} AS replacement
            FROM (SELECT min(run_id) AS run_id FROM runs WHERE {link} IS NOT NULL
                  GROUP BY {link} HAVING count(*)=1) owned
            JOIN runs r USING(run_id) JOIN run_agents a USING(run_id)
            JOIN {table} m ON m.message_id=r.{link}
            WHERE r.kind='agent' AND r.state IN ({terminal}) AND r.terminal_json<>''
              AND agent_retention_stamp(r.finished_at) IS NOT NULL
              AND a.harness<>'' AND a.worktree=r.cwd AND {ownership}
              AND m.body<>replacement AND age IS NOT NULL
        """
        yield table, sql, (conversation_retention.EXPIRED_BODY,)


def _wake_candidates(con, row, boundary, counts):
    """Find due standalone payloads with unambiguous ownership and delivery."""
    rid, owner = row["run_id"], row["owner_shell_id"]
    placeholder = f"Run {rid} ({row['state']}): {conversation_retention.EXPIRED_BODY}"
    candidates = []
    for table, link, ownership in WAKE_OWNERSHIP:
        message_id = row[link]
        if message_id is None:
            continue
        message = con.execute(
            f"SELECT m.body=?,m.created_at FROM {table} m JOIN runs r ON r.run_id=? "
            f"WHERE m.message_id=? AND {ownership}",
            (placeholder, rid, message_id),
        ).fetchone()
        if message is None:
            counts["unsafe"] += 1
            continue
        if message[0]:
            continue
        created = _stamp(message[1])
        if created is None:
            counts["unsafe"] += 1
            continue
        if created > boundary:
            continue
        # Both links have non-unique partial indexes. Any other run (including
        # a non-agent job) sharing this message makes ownership ambiguous.
        if con.execute(
            f"SELECT 1 FROM runs WHERE {link}=? AND run_id<>? LIMIT 1", (message_id, rid)
        ).fetchone():
            counts["unsafe"] += 1
            continue
        if table == "wake_message" and (
            con.execute(
                "SELECT 1 FROM sprint_wake_outbox WHERE receiver_shell_id=? AND state='delivering'",
                (owner,),
            ).fetchone() or con.execute(
                "SELECT 1 FROM engine_wake_receipts WHERE message_id=? AND settled_at IS NULL",
                (message_id,),
            ).fetchone()
        ):
            counts["deferred"] += 1
            continue
        candidates.append((table, message_id, placeholder))
    return candidates


def _expire_wakes(con, row, boundary, counts):
    """Recheck eligibility under the writer lock before updating any body."""
    for table, message_id, placeholder in _wake_candidates(con, row, boundary, counts):
        counts["wake_bodies"] += con.execute(
            f"UPDATE {table} SET body=? WHERE message_id=?", (placeholder, message_id)
        ).rowcount


def _candidate(con, rid):
    result = con.execute(
        "SELECT r.*,a.harness,a.worktree,a.session_ref FROM runs r "
        "LEFT JOIN run_agents a USING(run_id) WHERE r.run_id=? AND r.kind='agent'", (rid,)
    )
    row = result.fetchone()
    return dict(zip((column[0] for column in result.description), row)) if row else None


def _has_live_continuation(con, row):
    return con.execute(
        "SELECT 1 FROM runs r INDEXED BY idx_runs_pending CROSS JOIN run_agents a USING(run_id) "
        "WHERE r.state IN ('registered','running') AND (a.worktree=? OR "
        "(a.harness=? AND a.session_ref=?)) LIMIT 1",
        (row["worktree"], row["harness"], row["session_ref"]),
    ).fetchone() is not None


def _expire_agent(con, engine, rid, boundary, counts):
    row = _candidate(con, rid)
    if row is None or not row["harness"] or row["cwd"] != row["worktree"]:
        counts["unsafe"] += 1
        return
    if row["state"] not in TERMINAL or not row["terminal_json"] or not _stamp(row["finished_at"]):
        counts["deferred"] += 1
        return
    if not _quiet(row):
        counts["deferred"] += 1
        return
    preflight = {"unsafe": 0, "deferred": 0}
    # Keep the terminal-row and continuation fence in one read snapshot,
    # even when there is no body to update. File IO remains outside it.
    con.execute("BEGIN")
    try:
        if _candidate(con, rid) != row or _has_live_continuation(con, row):
            counts["deferred"] += 1
            return
        candidates = _wake_candidates(con, row, boundary, preflight)
    finally:
        con.rollback()
    if candidates:
        # Read-only preflight avoids a writer lock for repeat sweeps and
        # fresh or deferred payloads. Its results cannot authorize writes.
        wake_counts = {"unsafe": 0, "deferred": 0, "wake_bodies": 0}
        with db_driver.write_transaction(con, "agent_evidence.retention", max_wait_seconds=1):
            if _candidate(con, rid) != row or _has_live_continuation(con, row):
                counts["deferred"] += 1
                return
            _expire_wakes(con, row, boundary, wake_counts)
        for key, count in wake_counts.items():
            counts[key] += count
    else:
        for key, count in preflight.items():
            counts[key] += count
    # The terminal row is immutable. A subsequent continue uses only the
    # ledger session/worktree and its own new directory, never these files.
    _files(row, engine, boundary, counts)


def agent_page(con, after_run_id, through_run_id, limit=BATCH_SIZE):
    """The bounded production keyset, also used to advance a failed page."""
    return con.execute(
        "SELECT run_id,'agent' FROM run_agents WHERE run_id>? AND run_id<=? ORDER BY run_id LIMIT ?",
        (after_run_id, through_run_id, limit),
    ).fetchall()


def run_batch(con, engine: Path, *, now=None, after_run_id=0, limit=BATCH_SIZE,
              through_run_id=None, agent_only=False, continue_on_error=False, stop=None, deadline=None):
    """Scan at most limit ledger rows, returning counts and a cursor.

    The production scheduler uses agent_only to seek the run_agents primary
    key directly. The default retains the diagnostic all-ledger paging API.

    Pass next_after_run_id back on the next call. None means end of this pass;
    start a new pass at 0 to retry deferred or failed rows. Repeating a page is
    safe. Missing agent facts cannot authorize retention. With continue_on_error
    enabled, an individual failure advances the cursor so it cannot starve the
    rest of the pass.
    Caller owns scheduling and WAL checkpointing. No implicit DB/root lookup.
    """
    if not 1 <= limit <= BATCH_SIZE or after_run_id < 0:
        raise ValueError("invalid agent retention batch bounds")
    boundary = conversation_retention.cutoff(now)
    engine = Path(engine)
    if not engine.is_absolute() or ".." in engine.parts:
        raise ValueError("agent retention requires an absolute engine directory")
    if con.in_transaction:
        raise RuntimeError("agent retention requires its own transaction")
    ceiling = through_run_id if through_run_id is not None else 2**63 - 1
    if agent_only:
        page = agent_page(con, after_run_id, ceiling, limit)
    else:
        page = con.execute(
            "SELECT run_id,kind FROM runs WHERE run_id>? AND run_id<=? ORDER BY run_id LIMIT ?",
            (after_run_id, ceiling, limit),
        ).fetchall()
    counts = {
        "scanned": 0, "files": 0, "wake_bodies": 0, "deferred": 0, "unsafe": 0,
        "failed": 0, "next_after_run_id": None,
    }
    con.execute("PRAGMA secure_delete=ON")
    cursor = after_run_id
    for rid, kind in page:
        if ((stop is not None and stop.is_set())
                or (deadline is not None and time.monotonic() >= deadline)):
            counts["next_after_run_id"] = cursor
            return counts
        if kind == "agent":
            try:
                _expire_agent(con, engine, rid, boundary, counts)
            except Exception:  # noqa: BLE001 - retry this row on the next full pass
                if con.in_transaction:
                    con.rollback()
                if not continue_on_error:
                    raise
                counts["failed"] += 1
        counts["scanned"] += 1
        cursor = rid
    if len(page) == limit:
        counts["next_after_run_id"] = cursor
    return counts
