"""Filesystem ownership boundary for browser chat attachments."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
import threading
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import conversation_retention
import db_driver

_CHAT = re.compile(r"cv_[0-9a-f]{32}")
# Both the current upload name and the temporary name used by older builds.
_UPLOAD = re.compile(
    r"(?P<partial>\.)?[0-9a-f]{32}(?:-[A-Za-z0-9._-]{1,64})?"
    r"\.(?:png|jpg|gif|webp|pdf|docx|xlsx|pptx|txt|md|csv|tsv|json|yaml|yml|log)"
    r"(?(partial)\.[0-9a-f]{32}\.part)"
)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_LOCK = threading.Lock()


@contextmanager
def _directory(parent_fd: int, name: str, *, create: bool = False):
    if create:
        try:
            os.mkdir(name, dir_fd=parent_fd)
        except FileExistsError:
            pass
    fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _root(repo_root: Path, *, create: bool = False):
    # Every component under the trusted checkout root is opened without
    # following symlinks. Operations below use directory descriptors so a
    # concurrent rename cannot redirect cleanup through a replacement link.
    fd = os.open(repo_root, _DIR_FLAGS)
    try:
        with (
            _directory(fd, "shared", create=create) as shared,
            _directory(shared, "chat-uploads", create=create) as uploads,
        ):
            yield uploads
    finally:
        os.close(fd)


def _filename_hash(name: str) -> str:
    return hashlib.sha256(name.encode()).hexdigest()


def store(
    con, repo_root: Path, chat: str, raw: bytes, extension: str, stem: str
) -> Path:
    digest = hashlib.sha256(raw).hexdigest()[:32]
    name = f"{digest}-{stem}.{extension}" if stem else f"{digest}.{extension}"
    if not _CHAT.fullmatch(chat) or not _UPLOAD.fullmatch(name):
        raise ValueError("invalid upload identity")
    with (
        _LOCK,
        _root(repo_root, create=True) as root_fd,
        _directory(root_fd, chat, create=True) as chat_fd,
    ):
        created = False
        try:
            existing = os.stat(name, dir_fd=chat_fd, follow_symlinks=False)
        except FileNotFoundError:
            partial = f".{name}.{uuid.uuid4().hex}.part"
            try:
                fd = os.open(
                    partial,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o666,
                    dir_fd=chat_fd,
                )
                with os.fdopen(fd, "wb") as stream:
                    stream.write(raw)
                # Atomic publish without replacing an existing upload.
                try:
                    os.link(
                        partial,
                        name,
                        src_dir_fd=chat_fd,
                        dst_dir_fd=chat_fd,
                        follow_symlinks=False,
                    )
                    created = True
                except FileExistsError:
                    pass
            finally:
                try:
                    os.unlink(partial, dir_fd=chat_fd)
                except FileNotFoundError:
                    pass
            existing = os.stat(name, dir_fd=chat_fd, follow_symlinks=False)
        if not stat.S_ISREG(existing.st_mode) or existing.st_nlink != 1:
            raise OSError("upload path is not a single regular file")
        created_at = (
            conversation_retention.utcnow()
            if created
            else datetime.fromtimestamp(existing.st_mtime, UTC)
        ).isoformat()
        with db_driver.write_transaction(con, "conversation.upload.register"):
            con.execute(
                "INSERT INTO conversation_upload_records "
                "(conversation_id,filename_hash,created_at) VALUES (?,?,?) "
                "ON CONFLICT(conversation_id,filename_hash) DO UPDATE SET "
                "created_at=excluded.created_at WHERE ?",
                (chat, _filename_hash(name), created_at, created),
            )
            recorded = con.execute(
                "SELECT julianday(created_at)>julianday(?) AS fresh "
                "FROM conversation_upload_records WHERE conversation_id=? AND filename_hash=?",
                (conversation_retention.cutoff_stamp(), chat, _filename_hash(name)),
            ).fetchone()
        if not recorded["fresh"]:
            raise OSError("upload passed the retention boundary")
    return repo_root / "shared" / "chat-uploads" / chat / name


def _claim_sweep(con, chat: str, *, closed: bool) -> bool:
    # Fence a claim or recovery before deleting files, without holding the
    # SQLite writer lock while doing filesystem IO.
    with db_driver.write_transaction(
        con, "conversation.upload.claim_sweep", max_wait_seconds=1
    ):
        row = con.execute(
            "SELECT state,"
            + conversation_retention.quiescent_sql("c.conversation_id")
            + " AS quiescent FROM conversations c WHERE conversation_id=?",
            (chat,),
        ).fetchone()
        if row is None:
            return closed
        if not row["quiescent"] or (row["state"] == "closed") != closed:
            return False
        con.execute(
            "INSERT OR IGNORE INTO conversation_upload_sweeps(conversation_id) VALUES (?)",
            (chat,),
        )
        return True


def _release_sweep(con, chat: str) -> None:
    with db_driver.write_transaction(
        con, "conversation.upload.release_sweep", max_wait_seconds=1
    ):
        changed = con.execute(
            "DELETE FROM conversation_upload_sweeps WHERE conversation_id=?", (chat,)
        ).rowcount
    if changed:
        from conversation_broker import notify_commit

        notify_commit()


def _sweep_chat(
    con, chat, chat_fd, *, closed, quiescent, boundary, dry_run, counts, stop
):
    # The caller holds the local file lock. The durable fence is acquired
    # lazily on the first eligible file and released even on a failed unlink.
    claimed = False
    try:
        with os.scandir(chat_fd) as entries:
            for entry in entries:
                if stop is not None and stop.is_set():
                    break
                if not _UPLOAD.fullmatch(entry.name):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        continue
                    record = con.execute(
                        "SELECT COALESCE(julianday(created_at),0)<=julianday(?,'unixepoch') AS due "
                        "FROM conversation_upload_records WHERE conversation_id=? AND filename_hash=?",
                        (boundary, chat, _filename_hash(entry.name)),
                    ).fetchone()
                    due = boundary is not None and (
                        bool(record["due"])
                        if record is not None
                        else info.st_mtime <= boundary
                    )
                    if not closed and not due:
                        continue
                    counts["due"] += 1
                    if not quiescent:
                        counts["deferred"] += 1
                        continue
                    if dry_run:
                        continue
                    if not claimed:
                        claimed = _claim_sweep(con, chat, closed=closed)
                        if not claimed:
                            counts["deferred"] += 1
                            break
                    os.unlink(entry.name, dir_fd=chat_fd)
                    counts["removed"] += 1
                    with db_driver.write_transaction(
                        con, "conversation.upload.expire_record"
                    ):
                        con.execute(
                            "DELETE FROM conversation_upload_records "
                            "WHERE conversation_id=? AND filename_hash=?",
                            (chat, _filename_hash(entry.name)),
                        )
                except FileNotFoundError:
                    continue
                except OSError:
                    counts["errors"] += 1
    finally:
        if claimed:
            _release_sweep(con, chat)


def sweep(
    con,
    repo_root: Path,
    *,
    now: datetime | None = None,
    keep: str | None = None,
    closed_only: bool = False,
    dry_run: bool = False,
    stop: threading.Event | None = None,
) -> dict[str, int]:
    """Expire owned regular files; preserve existing eager close cleanup.

    Legacy files have no creation ledger. Their original upload mtime is the
    available age evidence; duplicate drops do not touch it. Only generated
    names in the dedicated upload tree are eligible.
    """
    counts = {"due": 0, "removed": 0, "deferred": 0, "errors": 0}
    boundary = None if closed_only else conversation_retention.cutoff(now).timestamp()
    # Only the periodic worker recovers crash-left fences. The local lock
    # covers every sweep's filesystem lifetime, including eager Close calls.
    recover = not dry_run and not closed_only
    with _LOCK:
        orphaned = (
            {
                row["conversation_id"]
                for row in con.execute(
                    "SELECT conversation_id FROM conversation_upload_sweeps"
                )
            }
            if recover
            else set()
        )
    try:
        with _root(repo_root) as root_fd, os.scandir(root_fd) as chats:
            for chat in chats:
                if stop is not None and stop.is_set():
                    break
                if not _CHAT.fullmatch(chat.name) or chat.name == keep:
                    continue
                try:
                    if not chat.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    counts["errors"] += 1
                    continue
                with _LOCK:
                    recover_chat = chat.name in orphaned
                    orphaned.discard(chat.name)
                    row = con.execute(
                        "SELECT state,"
                        + conversation_retention.quiescent_sql("c.conversation_id")
                        + " AS quiescent FROM conversations c WHERE conversation_id=?",
                        (chat.name,),
                    ).fetchone()
                    closed = row is None or row["state"] == "closed"
                    quiescent = row is None or bool(row["quiescent"])
                    if not quiescent and not dry_run:
                        continue
                    if closed_only and not closed:
                        continue
                    try:
                        errors_before = counts["errors"]
                        deferred_before = counts["deferred"]
                        with _directory(root_fd, chat.name) as chat_fd:
                            _sweep_chat(
                                con,
                                chat.name,
                                chat_fd,
                                closed=closed,
                                quiescent=quiescent,
                                boundary=boundary,
                                dry_run=dry_run,
                                counts=counts,
                                stop=stop,
                            )
                        if (
                            recover_chat
                            and counts["errors"] == errors_before
                            and counts["deferred"] == deferred_before
                            and (stop is None or not stop.is_set())
                        ):
                            _release_sweep(con, chat.name)
                        if closed and not dry_run:
                            try:
                                os.rmdir(chat.name, dir_fd=root_fd)
                            except OSError:
                                # Unknown files or a new upload may remain.
                                pass
                    except FileNotFoundError:
                        if recover_chat:
                            _release_sweep(con, chat.name)
                        continue
                    except (OSError, sqlite3.OperationalError):
                        counts["errors"] += 1
            if stop is None or not stop.is_set():
                # Unvisited directories may be absent, newly created, or
                # inaccessible. Only a verified absence releases their fence.
                with _LOCK:
                    for chat_id in orphaned:
                        try:
                            os.stat(chat_id, dir_fd=root_fd, follow_symlinks=False)
                        except FileNotFoundError:
                            _release_sweep(con, chat_id)
                        except OSError:
                            counts["errors"] += 1
    except FileNotFoundError:
        # The whole upload tree is absent. Recheck under the sweep lock, so
        # a concurrent eager sweep/store cannot turn absence into a race.
        if orphaned and (stop is None or not stop.is_set()):
            with _LOCK:
                try:
                    with _root(repo_root):
                        pass
                except FileNotFoundError:
                    for chat_id in orphaned:
                        _release_sweep(con, chat_id)
                except OSError:
                    counts["errors"] += 1
    except OSError:
        counts["errors"] += 1
    return counts
