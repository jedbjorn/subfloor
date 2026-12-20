"""Content retention shared by engine analytics and the Manager cache.

Session creation is a conservative lower bound on title creation. Never
extend a title's lifetime using activity, collection time or file mtime.
"""
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

RETENTION_DAYS = 30
# The parser pins certify that prompt time was checked against session start.
# Earlier versions did not record or validate the originating prompt time.
PROMPT_VERSIONS = {"claude": "3", "codex": "2"}


def utc_now():
    return datetime.now(UTC)


def timestamp(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def cutoff(at):
    return at - timedelta(days=RETENTION_DAYS)


def fresh(started_at, at):
    start = timestamp(started_at)
    return start is not None and cutoff(at) < start <= at


def retained_title(row, at):
    """New parser rows include the originating prompt time where available."""
    start = timestamp(row.get("started_at"))
    created = timestamp(row.get("title_at", row.get("started_at")))
    if start is None or created is None or not cutoff(at) < start <= created <= at:
        return None
    return row.get("title")


def prompt_provenance(alias):
    return (
        f"({alias}.harness NOT IN ('claude','codex') OR "
        + " OR ".join(f"({alias}.harness='{h}' AND {alias}.parser_version='{v}')"
                      for h, v in PROMPT_VERSIONS.items())
        + ")"
    )


def title_projection(alias, *, engine=False):
    """Read-time protection even between scheduled storage cleanups."""
    provenance = f"AND {prompt_provenance(alias)} " if engine else ""
    return (
        f"CASE WHEN julianday({alias}.started_at) > julianday('now', '-{RETENTION_DAYS} days') "
        f"AND julianday({alias}.started_at) <= julianday('now') "
        f"{provenance}THEN {alias}.title END"
    )


def expire_titles(con, table, at, *, engine=False):
    """Clear content in-place, preserving the usage ledger and its keys."""
    con.execute("PRAGMA secure_delete=ON")
    unverified = f" OR {prompt_provenance('u')} IS NOT TRUE" if engine else ""
    return con.execute(
        f"UPDATE {table} AS u SET title=NULL WHERE title IS NOT NULL AND "
        "(julianday(started_at) IS NULL OR julianday(started_at) <= julianday(?) "
        f"OR julianday(started_at) > julianday(?){unverified})",
        (cutoff(at).isoformat(), at.isoformat()),
    ).rowcount


def checkpoint_content(con):
    """Retry reclamation of a nonempty WAL, even when expiry changed no rows.

    The WAL itself is the retry signal, including across process restarts.
    Follow SQLite's connected main filename so aliases share the same WAL.
    Clean databases cost one metadata query and a stat, and a busy reader
    gets no wait budget.
    """
    database = next((filename for _, name, filename in con.execute("PRAGMA database_list")
                     if name == "main"), None)
    if not database:
        return
    try:
        if Path(f"{database}-wal").stat().st_size == 0:
            return
    except FileNotFoundError:
        return
    timeout = con.execute("PRAGMA busy_timeout").fetchone()[0]
    con.execute("PRAGMA busy_timeout=0")
    try:
        con.execute("PRAGMA main.wal_checkpoint(TRUNCATE)").fetchone()
    except sqlite3.OperationalError as exc:
        if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
            raise
    finally:
        con.execute(f"PRAGMA busy_timeout={timeout}")
