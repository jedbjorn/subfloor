"""Retention for detached engine copies, under the copy owner's authority.

Unlike the runtime worker, a saved process identity cannot defer expiry in a
restore point. SQL operates on the detached copy only, preserving its schema
floor (including pre-0304 rollback points).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import tempfile
import time
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from fcntl import LOCK_EX, LOCK_NB, LOCK_SH, LOCK_UN, flock
from pathlib import Path

import agent_evidence_retention
import conversation_retention as policy

MIGRATIONS = Path(__file__).parent.parent / "migrations"
MARKER = policy.EXPIRED_BODY
CODE = policy.EXPIRED_CODE


# Scheduled maintenance is cooperatively cancellable. Foreground creation
# and restore retain their existing ability to finish large copies.
_CANCELLED = ContextVar("copy_retention_cancelled", default=None)


@contextmanager
def maintenance_budget(stop, seconds=None):
    deadline = None if seconds is None else time.monotonic() + seconds
    token = _CANCELLED.set(lambda: stop.is_set() or (deadline is not None and time.monotonic() >= deadline))
    try:
        yield
    finally:
        _CANCELLED.reset(token)


def check_budget():
    cancelled = _CANCELLED.get()
    if cancelled is not None and cancelled():
        raise TimeoutError("copy maintenance cancelled")


def configure_maintenance(con):
    cancelled = _CANCELLED.get()
    if cancelled is not None:
        con.set_progress_handler(cancelled, 1000)
        con.execute("PRAGMA busy_timeout=0")
    con.execute("PRAGMA cache_size=-2048")
    con.execute("PRAGMA temp_store=FILE")


def copy_bytes(source, output):
    while True:
        check_budget()
        chunk = source.read(128 * 1024)
        if not chunk:
            return
        output.write(chunk)


MAX_SCHEDULED_STATEMENT_CHARS = 16 * 1024 * 1024


class OversizedSnapshotStatement(ValueError):
    pass


def check_statement_size(size):
    if _CANCELLED.get() is not None and size > MAX_SCHEDULED_STATEMENT_CHARS:
        raise OversizedSnapshotStatement("snapshot statement exceeds scheduled size limit")


def snapshot_lines(handle):
    if _CANCELLED.get() is None:
        yield from handle
        return
    # A single malformed or oversized line must not allocate the entire SQL
    # file in the background worker. Foreground recovery can still inspect it.
    while True:
        check_budget()
        line = handle.readline(MAX_SCHEDULED_STATEMENT_CHARS + 1)
        check_statement_size(len(line))
        if not line:
            return
        yield line


def columns(con, table):
    return {row[1] for row in con.execute(f"PRAGMA table_info({table})")}


def _migration_sql(name, pattern):
    return re.search(pattern, (MIGRATIONS / name).read_text(), re.S).group(0)


def _legacy_trigger(name):
    return _migration_sql(
        "0144_remove_sprint_v1.sql", rf"CREATE TRIGGER {name}\b.*?\nEND;"
    )


def _targets(con):
    """Return table, age/eligibility predicate and fixed update projection."""
    modern = "content_expired_at" in columns(con, "conversation_messages")

    def old(expr):
        return f"{policy.age_sql(expr)}<=julianday(:boundary)"

    title_age = (
        "title_created_at"
        if modern
        else "(SELECT e.created_at FROM conversation_events e WHERE e.conversation_id=conversations.conversation_id AND e.event_type IN ('conversation.created','conversation.renamed','conversation.updated') AND json_type(e.payload,'$.title')='text' ORDER BY e.sequence DESC LIMIT 1)"
    )
    session_age = (
        "session_bound_at"
        if modern
        else "(SELECT m.created_at FROM conversation_runs r JOIN conversation_messages m ON m.message_id=r.trigger_message_id WHERE r.conversation_id=conversations.conversation_id AND (r.harness_session_before=conversations.harness_session_ref OR r.harness_session_after=conversations.harness_session_ref) ORDER BY COALESCE(julianday(m.created_at),0),r.run_id LIMIT 1)"
    )
    boot = columns(con, "conversation_boot_snapshots")
    session_due = f"COALESCE(julianday({session_age}),julianday(created_at),0)<=julianday(:boundary)"
    if boot:
        session_due += (
            " OR EXISTS (SELECT 1 FROM conversation_boot_snapshots b WHERE b.conversation_id=conversations.conversation_id AND "
            + old("b.bound_at")
            + ")"
        )
    message_due = old("created_at") + (
        " AND content_expired_at IS NULL"
        if modern
        else " AND (body<>:marker OR state IN ('accepted','queued','running'))"
    )
    event_due = old("created_at") + (
        " AND content_expired_at IS NULL"
        if modern
        else " AND payload<>(SELECT payload FROM conversation_retention_event_metadata WHERE event_id=conversation_events.event_id)"
    )
    yield (
        "conversation_messages",
        message_due,
        "body=:marker,state=CASE WHEN state IN ('accepted','queued','running') THEN 'cancelled' ELSE state END,completed_at=COALESCE(completed_at,:stamp)"
        + (",content_expired_at=:stamp" if modern else ""),
    )
    yield (
        "conversation_events",
        event_due,
        "payload=(SELECT payload FROM conversation_retention_event_metadata WHERE event_id=conversation_events.event_id)"
        + (",content_expired_at=:stamp" if modern else ""),
    )
    yield (
        "conversations",
        f"title IS NOT NULL AND COALESCE(julianday({title_age}),julianday(created_at),0)<=julianday(:boundary)",
        "title=NULL,version=version+1",
    )
    yield (
        "conversations",
        f"harness_session_ref IS NOT NULL AND ({session_due})",
        "harness_session_ref=NULL,version=version+1"
        + (
            ",retired_through_sequence=(SELECT COALESCE(MAX(sequence),0) FROM conversation_events e WHERE e.conversation_id=conversations.conversation_id)"
            if modern
            else ""
        ),
    )
    if boot:
        yield "conversation_boot_snapshots", old("bound_at"), None
    run_age = "COALESCE(ended_at,started_at,(SELECT created_at FROM conversation_messages m WHERE m.message_id=conversation_runs.trigger_message_id))"
    run_errors = (
        " AND errors_expired_at IS NULL AND (error_detail IS NOT NULL OR error_code IS NOT NULL)"
        if modern else
        " AND (error_detail IS NOT NULL OR (error_code IS NOT NULL AND error_code NOT IN ('SHELL_BUSY','CLI_SEAT_WAKE','CONVERSATION_RUN_REAPED',:code)))"
    )
    yield (
        "conversation_runs",
        old(run_age) + run_errors,
        "error_detail=NULL,error_code=CASE WHEN error_code IS NULL OR error_code IN ('SHELL_BUSY','CLI_SEAT_WAKE','CONVERSATION_RUN_REAPED') THEN error_code ELSE :code END"
        + (",errors_expired_at=:stamp" if modern else ""),
    )
    yield (
        "conversation_outbox",
        "last_error IS NOT NULL AND " + old("COALESCE(dispatched_at,created_at)"),
        "last_error=NULL",
    )
    if columns(con, "conversation_steers"):
        yield (
            "conversation_steers",
            "detail IS NOT NULL AND " + old("COALESCE(resolved_at,created_at)"),
            "detail=NULL",
        )


def scrub(con, *, now=None, dry_run=False):
    """Redact a detached DB in one transaction. Return aggregate changed counts.

    No runtime notifications, process checks or IO to harness homes. The
    legacy event projection and immutable-trigger definitions come only from
    the engine's tracked migrations.
    """
    now = policy.utcnow() if now is None else now
    params = dict(
        boundary=policy.cutoff_stamp(now),
        stamp=now.astimezone(UTC).isoformat(),
        agent_boundary=policy.cutoff(now).isoformat(timespec="microseconds"),
        marker=MARKER,
        code=CODE,
    )
    if con.in_transaction:
        raise ValueError("copy retention requires a committed connection")
    con.execute("PRAGMA secure_delete=ON")
    con.execute("PRAGMA temp_store=FILE")
    modern = "content_expired_at" in columns(con, "conversation_messages")
    has_chat = bool(columns(con, "conversations"))
    counts = {}
    legacy_triggers = (
        "trg_conversation_messages_immutable",
        "trg_conversation_events_append_only_update",
    )
    con.execute("BEGIN" if dry_run else "BEGIN IMMEDIATE")
    try:
        if has_chat and not modern:
            view = _migration_sql(
                "0304_conversation_retention.sql",
                r"CREATE VIEW conversation_retention_event_metadata\b.*?\nFROM conversation_events e;",
            )
            con.execute(view.replace("CREATE VIEW", "CREATE TEMP VIEW", 1))
        targets = list(_targets(con)) if has_chat else []
        if columns(con, "session_token_usage"):
            # Native title age is conservatively anchored to session start.
            targets.append(
                (
                    "session_token_usage",
                    "title IS NOT NULL AND "
                    + policy.age_sql("started_at")
                    + "<=julianday(:boundary)",
                    "title=NULL",
                )
            )
        if columns(con, "analytics_parse_cache"):
            # The opaque per-harness payload can contain arbitrarily old
            # titles even if the last parse was recent. Usage rows survive.
            targets.append(("analytics_parse_cache", "1", None))
        for table, sql, args in agent_evidence_retention.detached_wake_rows(con):
            # Keep candidate IDs on disk, including on old floors without link
            # indexes. Never consult captured PIDs, directories or delivery locks.
            temp = f"temp.retention_{table}"
            con.execute(f"CREATE TABLE {temp}(message_id INTEGER PRIMARY KEY, age TEXT, replacement TEXT)")
            con.execute(f"INSERT INTO {temp} " + sql, args)
            targets.append((table,
                            f"message_id IN (SELECT message_id FROM {temp} WHERE age<=:agent_boundary)",
                            f"body=(SELECT replacement FROM {temp} WHERE message_id={table}.message_id)"))
        for table, predicate, _ in targets:
            count = con.execute(
                f"SELECT count(*) FROM {table} WHERE {predicate}", params
            ).fetchone()[0]
            counts[table] = counts.get(table, 0) + count
        if dry_run or not any(counts.values()):
            return counts
        if has_chat:
            if not modern:
                for name in legacy_triggers:
                    con.execute(f"DROP TRIGGER {name}")
            # Cancel pending dispatch of old prompts before changing their
            # body. Captured process/run identities remain available to reapers.
            due = (
                "SELECT message_id FROM conversation_messages WHERE "
                + policy.age_sql("created_at")
                + "<=julianday(:boundary)"
            )
            con.execute(
                f"UPDATE conversation_outbox SET state='cancelled',claim_owner=NULL,claimed_at=NULL,lease_expires_at=NULL,last_error=NULL WHERE state IN ('pending','claimed') AND message_id IN ({due})",
                params,
            )
            if columns(con, "conversation_steers"):
                con.execute(
                    f"UPDATE conversation_steers SET state='unknown',resolved_at=:stamp,detail=NULL WHERE state IN ('sending','acknowledged') AND message_id IN ({due})",
                    params,
                )
            if columns(con, "engine_wake_receipts"):
                con.execute(
                    f"UPDATE runs SET wake_state='blocked',last_error=:code WHERE wake_state<>'consumed' AND message_id IN (SELECT message_id FROM engine_wake_receipts WHERE conversation_message_id IN ({due}) AND settled_at IS NULL)",
                    params,
                )
                con.execute(
                    f"UPDATE engine_wake_receipts SET settled_at=COALESCE(settled_at,:stamp),retry_at=NULL,blocked_reason=CASE WHEN settled_at IS NULL OR blocked_reason IS NOT NULL THEN :code END,last_error=CASE WHEN settled_at IS NULL OR last_error IS NOT NULL THEN :code END WHERE conversation_message_id IN ({due})",
                    params,
                )
            _, session_predicate, _ = targets[3]
            retiring = (
                f"SELECT conversation_id FROM conversations WHERE {session_predicate}"
            )
            # A captured run which could replay expired native context cannot
            # be adopted after restore, even by a pre-retention engine. Keep
            # run IDs, archive links and historical native refs. An unstarted
            # fresh trigger can instead lease a new native session.
            con.execute(
                f"UPDATE conversation_runs SET harness_session_before=NULL WHERE state='leased' AND started_at IS NULL AND trigger_message_id NOT IN ({due}) AND conversation_id IN ({retiring})",
                params,
            )
            unsafe_run = f"(trigger_message_id IN ({due}) OR (conversation_id IN ({retiring}) AND state IN ('starting','running')))"
            if "process_pid" in columns(con, "conversation_runs"):
                con.execute(
                    f"UPDATE active_shell_chats SET process_pid=NULL,process_start_ticks=NULL WHERE EXISTS (SELECT 1 FROM conversation_runs r WHERE r.conversation_id=active_shell_chats.chat_id AND r.process_pid=active_shell_chats.process_pid AND r.process_start_ticks=active_shell_chats.process_start_ticks AND {unsafe_run})",
                    params,
                )
                con.execute(
                    f"UPDATE conversation_runs SET process_pid=NULL,process_start_ticks=NULL,process_group_id=NULL WHERE process_pid IS NOT NULL AND {unsafe_run}",
                    params,
                )
            con.execute(
                f"UPDATE conversation_messages SET state='cancelled',completed_at=:stamp WHERE state IN ('accepted','queued','running') AND message_id IN (SELECT trigger_message_id FROM conversation_runs WHERE state IN ('starting','running') AND {unsafe_run})",
                params,
            )
            con.execute(
                f"UPDATE conversation_runs SET state='unknown',ended_at=:stamp,error_code=:code,error_detail=NULL WHERE state IN ('leased','starting','running') AND {unsafe_run}",
                params,
            )
            con.execute(
                "UPDATE conversations SET state='idle',version=version+1 WHERE state='running' AND EXISTS (SELECT 1 FROM conversation_runs r WHERE r.conversation_id=conversations.conversation_id AND r.state='unknown' AND r.ended_at=:stamp AND r.error_code=:code) AND NOT EXISTS (SELECT 1 FROM conversation_runs r WHERE r.conversation_id=conversations.conversation_id AND r.state IN ('leased','starting','running'))",
                params,
            )
            # Preserve a still-pending fresh intent in the recovered chat.
            con.execute(
                "UPDATE conversations SET state='queued',version=version+1 WHERE state='idle' AND EXISTS (SELECT 1 FROM conversation_messages m JOIN conversation_outbox o USING(message_id) WHERE m.conversation_id=conversations.conversation_id AND m.state IN ('accepted','queued') AND o.state IN ('pending','claimed')) AND EXISTS (SELECT 1 FROM conversation_runs r WHERE r.conversation_id=conversations.conversation_id AND r.state='unknown' AND r.ended_at=:stamp AND r.error_code=:code)",
                params,
            )
            if modern:
                con.execute(
                    f"INSERT OR IGNORE INTO conversation_retired_sessions(conversation_id,session_ref,retired_at) SELECT conversation_id,harness_session_ref,:stamp FROM conversations WHERE {session_predicate}",
                    params,
                )
        for table, predicate, projection in targets:
            if projection is None:
                con.execute(f"DELETE FROM {table} WHERE {predicate}", params)
            else:
                con.execute(
                    f"UPDATE {table} SET {projection} WHERE {predicate}", params
                )
        if has_chat and counts.get("conversation_messages"):
            con.execute(
                "UPDATE conversations SET state='idle',version=version+1 WHERE state='queued' AND EXISTS (SELECT 1 FROM conversation_messages m WHERE m.conversation_id=conversations.conversation_id AND m.state='cancelled' AND m.completed_at=:stamp) AND NOT EXISTS (SELECT 1 FROM conversation_messages m WHERE m.conversation_id=conversations.conversation_id AND m.state IN ('accepted','queued','running'))",
                params,
            )
        if has_chat:
            if not modern:
                for name in legacy_triggers:
                    con.execute(_legacy_trigger(name))
        con.commit()
        return counts
    finally:
        if con.in_transaction:
            con.rollback()
        for table, _, _ in agent_evidence_retention.WAKE_OWNERSHIP:
            con.execute(f"DROP TABLE IF EXISTS temp.retention_{table}")
        if has_chat and not modern:
            con.execute(
                "DROP VIEW IF EXISTS temp.conversation_retention_event_metadata"
            )


def safe_directory(path: Path):
    for component in (path.absolute(), *path.absolute().parents):
        if component.is_symlink():
            raise ValueError("linked copy directory")


def safe_file(path: Path):
    """Reject symlink components, nonregular files, aliases and foreign owners."""
    path = path.absolute()
    safe_directory(path.parent)
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.getuid()
    ):
        raise ValueError("unsafe copy file")
    return info


@contextmanager
def _copy_locked_file(path: Path, flags, *, legacy_content_lock=False):
    """Use one safe advisory lock for operations on a managed destination."""
    safe_directory(path.parent)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        mode = stat.S_IMODE(info.st_mode)
        # The former content lock used open('a+'), so a normal group-sharing
        # umask could leave 0664 (or 0660). Only that established lock may
        # be tightened, and only after acquiring its original inode's lock.
        upgrade = legacy_content_lock and path.name == ".content-write.lock" and mode in {0o660, 0o664}
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or mode & 0o022 and not upgrade):
            raise ValueError("unsafe managed copy lock")
        flock(fd, flags)
        current = os.fstat(fd)
        named = path.lstat()
        mode = stat.S_IMODE(current.st_mode)
        upgrade = legacy_content_lock and path.name == ".content-write.lock" and mode in {0o660, 0o664}
        if (not stat.S_ISREG(current.st_mode) or current.st_uid != os.getuid()
                or current.st_nlink != 1 or (current.st_dev, current.st_ino) != (named.st_dev, named.st_ino)
                or mode & 0o022 and not upgrade):
            raise ValueError("managed copy lock identity changed")
        if upgrade:
            os.fchmod(fd, 0o600)
        yield fd
    finally:
        os.close(fd)



@contextmanager
def copy_lock(path: Path, *, blocking=True, legacy_content_lock=False, foreground_priority=False):
    """Serialize maintenance with foreground copy operations.

    Foreground callers announce their intention on a shared lock before
    waiting for the original destination lock. A background owner checks that
    intent cooperatively and yields its staged work; it never abandons a live
    publication or releases the destination lock mid-operation.
    """
    flags = LOCK_EX | (0 if blocking else LOCK_NB)
    if not foreground_priority:
        with _copy_locked_file(path, flags, legacy_content_lock=legacy_content_lock):
            yield
        return
    intent = path.with_name(path.name + ".foreground")
    if blocking:
        with (_copy_locked_file(intent, LOCK_SH),
              _copy_locked_file(path, flags, legacy_content_lock=legacy_content_lock)):
            yield
        return
    with (_copy_locked_file(intent, LOCK_EX | LOCK_NB) as fd,
          _copy_locked_file(path, flags, legacy_content_lock=legacy_content_lock)):
        # Foreground callers must be able to acquire shared intent while
        # waiting for the copy lock. Retain the safe descriptor to probe.
        flock(fd, LOCK_UN)
        previous = _CANCELLED.get()
        next_probe = 0.0
        foreground_waiting = False

        def cancelled():
            nonlocal next_probe, foreground_waiting
            if foreground_waiting or previous is not None and previous():
                return True
            current = time.monotonic()
            if current < next_probe:
                return False
            next_probe = current + 0.1
            try:
                flock(fd, LOCK_EX | LOCK_NB)
            except BlockingIOError:
                foreground_waiting = True
                return True
            flock(fd, LOCK_UN)
            return False

        token = _CANCELLED.set(cancelled)
        try:
            yield
        finally:
            _CANCELLED.reset(token)


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def staging(destination: Path):
    """Private staging area on the destination filesystem, removed on failure."""
    safe_directory(destination.parent)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=".sc-retention-", dir=destination.parent
    ) as scratch:
        root = Path(scratch)
        info = root.stat()
        marker = root / ".sc-staging-owner"
        with marker.open("x+", encoding="utf-8") as handle:
            flock(handle.fileno(), LOCK_EX)
            json.dump(
                {
                    "destination": str(destination.absolute()),
                    "device": info.st_dev,
                    "inode": info.st_ino,
                },
                handle,
            )
            handle.flush()
            os.fsync(handle.fileno())
            fsync_dir(root)
            fsync_dir(root.parent)
            yield root / destination.name


def clean_abandoned_stage(root: Path, destination: Path, *, dry_run=False) -> bool:
    """Remove one marked, unlocked staging directory for an inventoried target.

    False means it is active. The caller must attest destination ownership;
    directory names alone never authorize removal.
    """
    safe_directory(root)
    info = root.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
        or root.parent.absolute() != destination.parent.absolute()
    ):
        raise ValueError("unsafe staging directory")
    marker = root / ".sc-staging-owner"
    if safe_file(marker).st_size > 4096:
        raise ValueError("invalid staging receipt")
    fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "r", encoding="utf-8") as handle:
        try:
            flock(handle.fileno(), LOCK_EX | LOCK_NB)
        except BlockingIOError:
            return False
        data = json.load(handle)
        if data != {
            "destination": str(destination.absolute()),
            "device": info.st_dev,
            "inode": info.st_ino,
        }:
            raise ValueError("staging receipt does not match target")
        allowed = {marker.name, destination.name, "copy.db"}
        allowed |= {
            name + suffix for name in allowed for suffix in ("-wal", "-shm", "-journal")
        }
        for path in root.iterdir():
            if path.name not in allowed or not stat.S_ISREG(path.lstat().st_mode):
                raise ValueError("unrecognized staging artifact")
        if not dry_run:
            # Unlink only the proved staging files. A published DB hardlink
            # from an interrupted no-clobber publication remains intact.
            for path in root.iterdir():
                if path != marker:
                    path.unlink()
            marker.unlink()
            root.rmdir()
            fsync_dir(root.parent)
        return True


def publish(candidate: Path, destination: Path, *, replace=False):
    with candidate.open("rb") as handle:
        os.fsync(handle.fileno())
    if replace:
        safe_file(destination)
        os.replace(candidate, destination)
    else:
        # Atomic no-clobber publication, even for coincident backup timestamps.
        os.link(candidate, destination, follow_symlinks=False)
        candidate.unlink()
    fsync_dir(destination.parent)


def copy_connection(con, destination: Path, *, now=None):
    """Create a self-contained scrubbed SQLite copy before publication."""
    with closing(sqlite3.connect(destination)) as copy:
        copy.execute("PRAGMA cache_size=-2048")
        con.backup(copy, pages=128)
        copy.execute("PRAGMA journal_mode=DELETE")
        scrub(copy, now=now)
        # The source may contain old freelist bytes from before secure_delete.
        copy.execute("VACUUM")
    os.chmod(destination, 0o600)


@dataclass(frozen=True)
class OwnedCopy:
    """An inventory entry attested by the lifecycle owner, bound to an inode.

    Callers must establish provenance independently (creation/relocation
    receipt or operator inventory). Merely globbing names does not attest it.
    """

    path: Path
    device: int
    inode: int

    @classmethod
    def attest(cls, path: Path):
        info = safe_file(path)
        return cls(path.absolute(), info.st_dev, info.st_ino)

    def check(self):
        info = safe_file(self.path)
        if (info.st_dev, info.st_ino) != (self.device, self.inode):
            raise ValueError("owned copy identity changed")
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(self.path) + suffix)
            if sidecar.exists() or sidecar.is_symlink():
                raise ValueError(
                    "copy has SQLite sidecars; owner must recover it first"
                )
        return info

    @contextmanager
    def open(self):
        self.check()
        fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if (info.st_dev, info.st_ino) != (
                self.device,
                self.inode,
            ) or info.st_nlink != 1:
                raise ValueError("owned copy changed during open")
            yield handle


def maintain_database(
    entry: OwnedCopy, *, now=None, dry_run=False, compact=False, before_publish=None, checked_until=None
):
    """One inventoried offline backup per call. Retry independently on failure.

    The caller serializes access with other backup/restore operations. Preserve
    mtime so rollback's paired selection order never changes during retention.
    compact=True is appropriate on first adoption of an older backup.
    """
    info = entry.check()
    # The inventory owner excludes writers for the duration of this call.
    # Immutable read mode avoids creating WAL/SHM files on the saved copy.
    with closing(
        sqlite3.connect(entry.path.as_uri() + "?mode=ro&immutable=1", uri=True)
    ) as con:
        configure_maintenance(con)
        counts = scrub(con, now=now, dry_run=True)
        if checked_until is not None and not any(counts.values()) and not compact:
            checked_until(next_snapshot_check(con))
    entry.check()
    if dry_run or (not compact and not any(counts.values())):
        return counts, entry
    with staging(entry.path) as candidate:
        with entry.open() as source, candidate.open("xb") as output:
            copy_bytes(source, output)
        with closing(sqlite3.connect(candidate)) as con:
            configure_maintenance(con)
            scrub(con, now=now)
            con.execute("PRAGMA journal_mode=DELETE")
            con.execute("VACUUM")
            if checked_until is not None:
                checked_until(next_snapshot_check(con))
        os.chmod(candidate, 0o600)
        os.utime(candidate, ns=(info.st_atime_ns, info.st_mtime_ns))
        check_budget()
        entry.check()
        if before_publish is not None:
            before_publish(candidate)
        publish(candidate, entry.path, replace=True)
    return counts, OwnedCopy.attest(entry.path)


def prepare_restore_destination(path: Path):
    """Checkpoint the stopped outgoing database before replacing its inode.

    If publication fails after this step the old main file is still complete.
    Caller holds the existing exclusive maintenance authority.
    """
    if not path.exists():
        return
    safe_file(path)
    wal = Path(str(path) + "-wal")
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            safe_file(sidecar)
    journal = Path(str(path) + "-journal")
    if wal.exists() or journal.exists():
        with closing(sqlite3.connect(path)) as con:
            con.execute("PRAGMA schema_version").fetchone()
            if con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise sqlite3.OperationalError(
                    "outgoing restore destination checkpoint busy"
                )
    if wal.exists() and wal.stat().st_size:
        raise sqlite3.OperationalError("outgoing restore destination WAL is not empty")
    if journal.exists() and journal.stat().st_size:
        raise sqlite3.OperationalError("outgoing restore destination journal needs recovery")
    journal.unlink(missing_ok=True)
    for suffix in ("-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)


def next_snapshot_check(con):
    """Earliest possible expiry of content serialized into a modern snapshot.

    An inventory scheduler may use this hint only for a known generated inode.
    Restore still redacts using its own current clock.
    """
    if "content_expired_at" not in columns(con, "conversation_messages"):
        return None
    earliest = None
    for table, _, age, predicate in policy._TARGETS.values():
        value = con.execute(
            f"SELECT min({age}) FROM {table} WHERE {predicate}"
        ).fetchone()[0]
        if value is not None:
            earliest = value if earliest is None else min(earliest, value)
    # Active run errors have no ended_at yet, but can still be saved content.
    value = con.execute("""
        SELECT min(COALESCE(julianday(r.started_at),julianday(m.created_at),0))
        FROM conversation_runs r JOIN conversation_messages m ON m.message_id=r.trigger_message_id
        WHERE r.ended_at IS NULL AND (r.error_code IS NOT NULL OR r.error_detail IS NOT NULL)
    """).fetchone()[0]
    if value is not None:
        earliest = value if earliest is None else min(earliest, value)
    if columns(con, "session_token_usage"):
        value = con.execute("SELECT min(COALESCE(julianday(started_at),0)) FROM session_token_usage WHERE title IS NOT NULL").fetchone()[0]
        if value is not None:
            earliest = value if earliest is None else min(earliest, value)
    for _, sql, args in agent_evidence_retention.detached_wake_rows(con):
        value = con.execute(f"SELECT min(julianday(age)) FROM ({sql})", args).fetchone()[0]
        if value is not None:
            earliest = value if earliest is None else min(earliest, value)
    if earliest is None:
        return datetime.max.replace(tzinfo=UTC)
    if earliest <= 0:
        return datetime.min.replace(tzinfo=UTC)
    try:
        return datetime.fromtimestamp(
            int((earliest - 2440587.5) * 86400) - 1, UTC
        ) + policy.MAX_AGE
    except (OverflowError, OSError, ValueError):
        return datetime.max.replace(tzinfo=UTC)
