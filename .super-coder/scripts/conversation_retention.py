"""Rolling UTC retention for engine-owned browser conversation content.

All mutation helpers operate on explicitly supplied database/root paths. The
native harness and backup owners use cutoff() and retired_sessions() as their
policy/ownership interface.
"""

from __future__ import annotations

import threading
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

MAX_AGE = timedelta(days=30)
BATCH_SIZE = 32
SWEEP_SECONDS = 60
EXPIRED_BODY = "[Expired conversation content]"
EXPIRED_CODE = "CONVERSATION_CONTENT_EXPIRED"


def utcnow() -> datetime:
    return datetime.now(UTC)


def cutoff(now: datetime | None = None) -> datetime:
    now = utcnow() if now is None else now
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("retention requires a timezone-aware clock")
    return now.astimezone(UTC) - MAX_AGE


def cutoff_stamp(now: datetime | None = None) -> str:
    return cutoff(now).isoformat()


def age_sql(column: str) -> str:
    # Matches the migration's partial expression indexes. Invalid or missing
    # historical timestamps cannot prove that content is still within policy.
    return f"COALESCE(julianday({column}),0)"


def dispatch_fresh_sql(message: str, chat: str, boundary: str) -> str:
    """SQL predicate for a new native dispatch, including leased recovery.

    The caller binds boundary to cutoff_stamp() within the claim transaction.
    A stale session/boot waits for the retention worker to retire it.
    """
    return (
        f"{message}.content_expired_at IS NULL AND "
        f"{age_sql(message + '.created_at')}>julianday({boundary}) AND "
        f"({chat}.harness_session_ref IS NULL OR "
        f"COALESCE(julianday({chat}.session_bound_at),julianday({chat}.created_at),0)"
        f">julianday({boundary})) AND NOT EXISTS ("
        "SELECT 1 FROM conversation_boot_snapshots boot "
        f"WHERE boot.conversation_id={chat}.conversation_id AND "
        f"{age_sql('boot.bound_at')}<=julianday({boundary})) "
        "AND NOT EXISTS (SELECT 1 FROM conversation_upload_sweeps upload "
        f"WHERE upload.conversation_id={chat}.conversation_id)"
    )


def message_is_fresh(con, message_id: int, *, now: datetime | None = None) -> bool:
    return (
        con.execute(
            "SELECT 1 FROM conversation_messages WHERE message_id=? "
            "AND content_expired_at IS NULL AND "
            + age_sql("created_at")
            + ">julianday(?)",
            (message_id, cutoff_stamp(now)),
        ).fetchone()
        is not None
    )


def quiescent_sql(
    chat_id: str, *, unstarted_lease: int | None = None, native_indexes: bool = False
) -> str:
    """DB-only fence: leave live and lingering native work to its owner.

    Only the broker's checked, unstarted lease may be excluded when retiring
    its own expired binding. Process identities always remain protective.
    """
    live_state = "live.state IN ('leased','starting','running')"
    if unstarted_lease is not None:
        live_state += (
            f" AND NOT (live.run_id={int(unstarted_lease)} AND live.state='leased' "
            "AND live.started_at IS NULL)"
        )
    # Native sweeps require migration 0307. Keep their live-turn lookup on
    # the partial index even when ANALYZE estimates every historical turn
    # belongs to the same conversation.
    live_index = " INDEXED BY idx_native_retention_chat_busy" if native_indexes else ""
    active_index = (
        " INDEXED BY sqlite_autoindex_active_shell_chats_1" if native_indexes else ""
    )
    return (
        f"NOT EXISTS (SELECT 1 FROM conversation_runs live{live_index} "
        f"WHERE live.conversation_id={chat_id} AND "
        f"(({live_state}) OR live.process_pid IS NOT NULL)) "
        f"AND NOT EXISTS (SELECT 1 FROM active_shell_chats active{active_index} "
        f"WHERE active.chat_id={chat_id} AND active.process_pid IS NOT NULL)"
    )


def retired_sessions(con):
    """Ownership manifest for the harness-specific cleaners.

    The ref is retired atomically with removing it from the dispatch pointer.
    Cleaners must still prove native path ownership and check live references
    across the entire store before deleting it. Historical run columns retain
    session refs and transcript paths for that purpose.
    """
    return con.execute(
        "SELECT r.conversation_id,c.harness,c.worktree,r.session_ref,r.retired_at "
        "FROM conversation_retired_sessions r JOIN conversations c USING(conversation_id)"
    )


# Table, identity, age expression, and eligibility predicate. Each query uses
# the corresponding partial index; redacted rows leave that index permanently.
_TARGETS = {
    "messages": (
        "conversation_messages",
        "message_id",
        age_sql("created_at"),
        "content_expired_at IS NULL",
    ),
    "events": (
        "conversation_events",
        "event_id",
        age_sql("created_at"),
        "content_expired_at IS NULL",
    ),
    "titles": (
        "conversations",
        "conversation_id",
        "COALESCE(julianday(title_created_at),julianday(created_at),0)",
        "title IS NOT NULL",
    ),
    "sessions": (
        "conversations",
        "conversation_id",
        "COALESCE(julianday(session_bound_at),julianday(created_at),0)",
        "harness_session_ref IS NOT NULL",
    ),
    "boot_sessions": (
        "conversation_boot_snapshots",
        "conversation_id",
        age_sql("bound_at"),
        (
            "EXISTS (SELECT 1 FROM conversations c "
            "WHERE c.conversation_id=conversation_boot_snapshots.conversation_id "
            "AND c.harness_session_ref IS NOT NULL)"
        ),
    ),
    "boot": (
        "conversation_boot_snapshots",
        "conversation_id",
        age_sql("bound_at"),
        "1",
    ),
    "run_errors": (
        "conversation_runs",
        "run_id",
        age_sql("ended_at"),
        "errors_expired_at IS NULL AND (error_detail IS NOT NULL OR error_code IS NOT NULL) AND ended_at IS NOT NULL",
    ),
    "outbox_errors": (
        "conversation_outbox",
        "outbox_id",
        age_sql("COALESCE(dispatched_at,created_at)"),
        "last_error IS NOT NULL",
    ),
    "steer_details": (
        "conversation_steers",
        "message_id",
        age_sql("COALESCE(resolved_at,created_at)"),
        "detail IS NOT NULL",
    ),
}


def _candidate_sql(target: str, *, safe: bool) -> str:
    table, _, age, predicate = _TARGETS[target]
    where = f"FROM {table} WHERE {predicate} AND {age}<=julianday(?)"
    if safe:
        if target != "titles":
            where += " AND " + quiescent_sql(f"{table}.conversation_id")
        if target == "boot":
            # Never discard the exact boot bytes while a resumable session
            # still points at them. Session retirement comes first.
            where += (
                " AND NOT EXISTS (SELECT 1 FROM conversations c "
                "WHERE c.conversation_id=conversation_boot_snapshots.conversation_id "
                "AND c.harness_session_ref IS NOT NULL)"
            )
    return where


def dry_run(con, *, now: datetime | None = None) -> dict[str, dict[str, int]]:
    """Read-only counts, including currently deferred rows, with no content."""
    boundary = cutoff_stamp(now)
    counts = {}
    own_transaction = not con.in_transaction
    if own_transaction:
        con.execute("BEGIN")
    try:
        for target in _TARGETS:
            total = con.execute(
                "SELECT count(*) " + _candidate_sql(target, safe=False), (boundary,)
            ).fetchone()[0]
            ready = con.execute(
                "SELECT count(*) " + _candidate_sql(target, safe=True), (boundary,)
            ).fetchone()[0]
            counts[target] = {"due": total, "ready": ready, "deferred": total - ready}
    finally:
        if own_transaction:
            con.rollback()
    return counts


def _expire_message(con, message_id: int, chat_id: str, stamp: str) -> None:
    from conversation_compaction import settle_cancelled_requests

    cancelled = con.execute(
        "UPDATE conversation_messages SET state='cancelled',completed_at=? "
        "WHERE message_id=? AND state IN ('accepted','queued','running')",
        (stamp, message_id),
    ).rowcount
    if cancelled:
        con.execute(
            "UPDATE conversation_outbox SET state='cancelled',claim_owner=NULL,"
            "claimed_at=NULL,lease_expires_at=NULL,last_error=NULL "
            "WHERE message_id=? AND state IN ('pending','claimed')",
            (message_id,),
        )
        con.execute(
            "UPDATE conversation_steers SET state='unknown',resolved_at=?,detail=NULL "
            "WHERE message_id=? AND state IN ('sending','acknowledged')",
            (stamp, message_id),
        )
        settle_cancelled_requests(
            con,
            chat_id,
            [message_id],
            error_code=EXPIRED_CODE,
        )
        con.execute(
            "UPDATE conversations SET state='idle',version=version+1 "
            "WHERE conversation_id=? AND state='queued' AND NOT EXISTS ("
            "SELECT 1 FROM conversation_messages m WHERE m.conversation_id=? "
            "AND m.state IN ('accepted','queued','running'))",
            (chat_id, chat_id),
        )
    con.execute(
        "UPDATE runs SET wake_state='blocked',last_error=? WHERE wake_state<>'consumed' "
        "AND message_id IN (SELECT message_id FROM engine_wake_receipts "
        "WHERE conversation_message_id=? AND settled_at IS NULL)",
        (EXPIRED_CODE, message_id),
    )
    con.execute(
        "UPDATE engine_wake_receipts SET settled_at=?,retry_at=NULL,"
        "blocked_reason=?,last_error=? WHERE conversation_message_id=? AND settled_at IS NULL",
        (stamp, EXPIRED_CODE, EXPIRED_CODE, message_id),
    )
    con.execute(
        "UPDATE engine_wake_receipts SET "
        "blocked_reason=CASE WHEN blocked_reason IS NOT NULL THEN ? END,"
        "last_error=CASE WHEN last_error IS NOT NULL THEN ? END "
        "WHERE conversation_message_id=? AND settled_at IS NOT NULL "
        "AND (blocked_reason IS NOT NULL OR last_error IS NOT NULL)",
        (EXPIRED_CODE, EXPIRED_CODE, message_id),
    )
    con.execute(
        "UPDATE conversation_messages SET body=?,content_expired_at=? WHERE message_id=?",
        (EXPIRED_BODY, stamp, message_id),
    )


def retire_native_session_in_transaction(
    con,
    chat_id: str,
    session_ref: str,
    *,
    now: datetime | None = None,
    native_indexes: bool = False,
) -> bool:
    """Compare-and-retire a proven native ref inside a caller's write transaction.

    This is also the native cleaners' seam when their own creation evidence
    reaches the boundary before the engine's. False means no permission to
    delete was acquired: the pointer changed or a run/process still owns it.
    """
    return _retire_session(
        con, chat_id, session_ref, now=now, native_indexes=native_indexes
    )


def _retire_session(
    con,
    chat_id: str,
    session_ref: str,
    *,
    now: datetime | None,
    unstarted_lease: int | None = None,
    native_indexes: bool = False,
) -> bool:
    if not con.in_transaction:
        raise RuntimeError("native retirement requires a write transaction")
    now = utcnow() if now is None else now
    cutoff(now)  # Validate the shared UTC clock.
    stamp = now.astimezone(UTC).isoformat()
    changed = con.execute(
        "UPDATE conversations SET harness_session_ref=NULL,version=version+1,"
        "retired_through_sequence=(SELECT COALESCE(MAX(sequence),0) "
        "FROM conversation_events WHERE conversation_id=?) "
        "WHERE conversation_id=? AND harness_session_ref=? AND "
        + quiescent_sql(
            "conversations.conversation_id",
            unstarted_lease=unstarted_lease,
            native_indexes=native_indexes,
        ),
        (chat_id, chat_id, session_ref),
    ).rowcount
    if changed:
        con.execute(
            "INSERT OR IGNORE INTO conversation_retired_sessions "
            "(conversation_id,session_ref,retired_at) VALUES (?,?,?)",
            (chat_id, session_ref, stamp),
        )
    return changed == 1


def refresh_unstarted_lease_in_transaction(
    con, run_id: int, owner: str, *, now: datetime
) -> bool:
    """Retry a fresh trigger whose native binding crossed the cutoff.

    The lease, message and outbox identity remain intact. Only retire an
    expired native binding/boot once every other live or lingering process
    has relinquished it; otherwise the broker can defer this same lease.
    """
    if not con.in_transaction:
        raise RuntimeError("lease retirement requires a write transaction")
    row = con.execute(
        "SELECT r.conversation_id,r.trigger_message_id,c.harness_session_ref,"
        "COALESCE(julianday(c.session_bound_at),julianday(c.created_at),0)<=julianday(:cutoff) "
        "AS session_due,EXISTS(SELECT 1 FROM conversation_boot_snapshots boot "
        "WHERE boot.conversation_id=c.conversation_id AND "
        + age_sql("boot.bound_at")
        + "<=julianday(:cutoff)) AS boot_due,"
        + quiescent_sql("c.conversation_id", unstarted_lease=run_id)
        + " AS safe FROM conversation_runs r JOIN conversations c USING(conversation_id) "
        "WHERE r.run_id=:run_id AND r.lease_owner=:owner AND r.state='leased' "
        "AND r.started_at IS NULL AND r.process_pid IS NULL AND r.runner_ref IS NULL "
        "AND r.harness_session_after IS NULL AND c.state='running' "
        "AND NOT EXISTS (SELECT 1 FROM conversation_events stop WHERE stop.run_id=r.run_id "
        "AND stop.event_type='run.interrupt.requested')",
        {"cutoff": cutoff_stamp(now), "run_id": run_id, "owner": owner},
    ).fetchone()
    if row is None or not message_is_fresh(con, row["trigger_message_id"], now=now):
        return False
    if row["safe"] and (row["session_due"] or row["boot_due"]):
        chat = row["conversation_id"]
        if row["harness_session_ref"] is not None:
            if not _retire_session(
                con, chat, row["harness_session_ref"], now=now, unstarted_lease=run_id
            ):
                raise RuntimeError("leased native binding lost its retirement fence")
            con.execute(
                "UPDATE conversation_runs SET harness_session_before=NULL WHERE run_id=?",
                (run_id,),
            )
        if row["boot_due"]:
            con.execute(
                "DELETE FROM conversation_boot_snapshots WHERE conversation_id=?",
                (chat,),
            )
    return True


def _expire_target(con, target: str, row, stamp: str) -> None:
    key, chat = row
    if target == "messages":
        _expire_message(con, key, chat, stamp)
    elif target in ("sessions", "boot_sessions"):
        session_ref = con.execute(
            "SELECT harness_session_ref FROM conversations WHERE conversation_id=?",
            (chat,),
        ).fetchone()[0]
        if not retire_native_session_in_transaction(
            con, chat, session_ref, now=datetime.fromisoformat(stamp)
        ):
            raise RuntimeError("selected native session lost its retirement fence")
    elif target == "events":
        con.execute(
            "UPDATE conversation_events SET content_expired_at=?,payload=("
            "SELECT payload FROM conversation_retention_event_metadata WHERE event_id=?) "
            "WHERE event_id=?",
            (stamp, key, key),
        )
    elif target == "run_errors":
        # A few stable error codes drive wake recovery. Adapter error fields
        # can otherwise be arbitrary stderr or provider response text.
        con.execute(
            "UPDATE conversation_runs SET error_detail=NULL,errors_expired_at=?,"
            "error_code=CASE WHEN error_code IS NULL OR error_code IN "
            "('SHELL_BUSY','CLI_SEAT_WAKE','CONVERSATION_RUN_REAPED') THEN error_code ELSE ? END "
            "WHERE run_id=?",
            (stamp, EXPIRED_CODE, key),
        )
    else:
        statement = {
            "titles": "UPDATE conversations SET title=NULL,version=version+1 WHERE conversation_id=?",
            "boot": "DELETE FROM conversation_boot_snapshots WHERE conversation_id=?",
            "outbox_errors": "UPDATE conversation_outbox SET last_error=NULL WHERE outbox_id=?",
            "steer_details": "UPDATE conversation_steers SET detail=NULL WHERE message_id=?",
        }[target]
        con.execute(statement, (key,))


def run_batch(
    con, *, now: datetime | None = None, limit: int = BATCH_SIZE
) -> dict[str, int]:
    """One bounded, restartable SQLite transaction. No filesystem IO inside it."""
    import conversation_events
    import db_driver

    if limit <= 0 or limit > BATCH_SIZE:
        raise ValueError(f"batch limit must be between 1 and {BATCH_SIZE}")
    now = utcnow() if now is None else now
    boundary = cutoff_stamp(now)
    stamp = now.astimezone(UTC).isoformat()
    counts = {}
    changed_chats = set()
    con.execute("PRAGMA secure_delete=ON")
    with db_driver.write_transaction(con, "conversation.retention", max_wait_seconds=1):
        for target, (_, identity, age, _) in _TARGETS.items():
            rows = con.execute(
                f"SELECT {identity},conversation_id "
                + _candidate_sql(target, safe=True)
                + f" ORDER BY {age},{identity} LIMIT ?",
                (boundary, limit),
            ).fetchall()
            for row in rows:
                _expire_target(con, target, row, stamp)
                changed_chats.add(row[1])
            counts[target] = len(rows)
    for chat in changed_chats:
        conversation_events.notify(chat)
    return counts


class RetentionService(threading.Thread):
    """Sweep immediately after bind, then periodically. Yield between batches."""

    def __init__(self, db_path: Path, repo_root: Path):
        super().__init__(name="conversation-retention", daemon=True)
        self.db_path = db_path
        self.repo_root = repo_root
        self.stopping = threading.Event()
        from owned_history_scheduler import OwnedHistoryScheduler

        self.owned_history = OwnedHistoryScheduler(db_path, repo_root, self.stopping)

    def stop(self) -> None:
        self.stopping.set()

    def run(self) -> None:
        self.owned_history.start_copies(utcnow)
        try:
            self._run_sweeps()
        finally:
            self.owned_history.close()

    def _run_sweeps(self) -> None:
        import db_driver
        from conversation_broker import notify_commit
        from conversation_uploads import sweep
        from native_session_retention import NativeStores, legacy_deferrals

        next_native_audit = 0.0
        while not self.stopping.is_set():
            sweep_started = time.monotonic()
            owned_ticked = False
            try:
                totals = dict.fromkeys(_TARGETS, 0)
                with closing(db_driver.connect(self.db_path)) as con:
                    while not self.stopping.is_set():
                        counts = run_batch(con)
                        for target, count in counts.items():
                            totals[target] += count
                        if any(counts.values()):
                            notify_commit()
                        if max(counts.values()) < BATCH_SIZE:
                            break
                        self.stopping.wait(0.1)
                        # A long chat backlog must not indefinitely postpone
                        # the independent agent, analytics and copy owners.
                        if time.monotonic() - sweep_started >= SWEEP_SECONDS:
                            self.owned_history.tick(utcnow())
                            owned_ticked = True
                            sweep_started = time.monotonic()
                    # Scrub committed SQLite pages, then attempt to remove the
                    # old WAL frames. Active readers may delay truncation.
                    con.execute("PRAGMA busy_timeout=0")
                    checkpoint = tuple(
                        con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    )
                    con.execute("PRAGMA busy_timeout=1000")
                    uploads = sweep(
                        con, self.repo_root, now=utcnow(), stop=self.stopping
                    )
                    # The native owner has its own indexed queue and may defer
                    # shared stores. Keep failures isolated from engine expiry.
                    if not self.stopping.is_set():
                        try:
                            native = NativeStores.for_worker(self.repo_root, self.db_path)
                            counts = native.sweep(con, now=utcnow(), limit=4) if native else {}
                            if time.monotonic() >= next_native_audit:
                                audit = legacy_deferrals(con, native, now=utcnow())
                                counts.update(audit)
                                next_native_audit = time.monotonic() + (SWEEP_SECONDS if audit.get("index_lock_busy") else 86400)
                            if any(counts.values()):
                                print(f"native-retention: {counts}", flush=True)
                        except Exception as exc:  # noqa: BLE001 - independent maintenance owner
                            print(f"native-retention: sweep failed ({type(exc).__name__})", flush=True)
                if (
                    any(totals.values())
                    or uploads["removed"]
                    or uploads["errors"]
                    or checkpoint[0]
                ):
                    print(
                        f"conversation-retention: {totals} uploads={uploads} wal={checkpoint}",
                        flush=True,
                    )
            except Exception as exc:  # noqa: BLE001 - keep the maintenance worker alive
                # Exceptions may contain SQL values or paths. Log only class.
                print(
                    f"conversation-retention: sweep failed ({type(exc).__name__})",
                    flush=True,
                )
            if not owned_ticked or time.monotonic() - sweep_started >= SWEEP_SECONDS:
                self.owned_history.tick(utcnow())
            self.owned_history.wait_for_next_sweep(SWEEP_SECONDS, utcnow)


_SERVICE: RetentionService | None = None
_SERVICE_LOCK = threading.Lock()


def start_service(db_path: Path, repo_root: Path) -> RetentionService:
    global _SERVICE
    with _SERVICE_LOCK:
        if _SERVICE is None or not _SERVICE.is_alive():
            _SERVICE = RetentionService(db_path, repo_root)
            _SERVICE.start()
        return _SERVICE


def stop_service() -> None:
    global _SERVICE
    with _SERVICE_LOCK:
        if _SERVICE is not None:
            _SERVICE.stop()
            _SERVICE.join()
            _SERVICE = None
