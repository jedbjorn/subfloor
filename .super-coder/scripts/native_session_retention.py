"""Retention of exclusively allocated native session stores.

A native reference in the engine ledger identifies a session, but cannot prove
which filesystem (host/container), native home, or index owns its bytes. This
module only removes a freshly allocated, instance-private store for one session
family, including its descendants, indexes, archives and sidecars. The
retention worker never opens a harness's shared home or edits its database.

Launch owners must route all of a family's native persistence into that store
and hold its lease for every writer (including lingering children). See the
runtime runbook for the provenance contract and legacy deferrals.
"""

from __future__ import annotations

import ctypes
import fcntl
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import sys
import time
import uuid
from collections import Counter
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import conversation_retention as policy
import db_driver
import instance_state

# Exact builds checked by the shipped harness adapters. Unknown builds must
# establish their storage and launch contract before a store is disposable.
VERSIONS = {
    "claude": frozenset({"2.1.322", "2.1.352", "2.1.383"}),
    "codex": frozenset({"0.155.1", "0.178.0"}),
    "kimi": frozenset({"0.33.0", "2.5.3"}),
    "vibe": frozenset({"2.22.0"}),
    "opencode": frozenset({"1.18.9"}),
}
SURFACES = frozenset({"conversation", "agent", "terminal", "headless"})
_STORE_ID = re.compile(r"[0-9a-f]{32}")
_INDEX_STAGE = re.compile(
    r"\.ownership-init-[0-9a-f]{32}\.sqlite(?:-journal|-wal|-shm)?"
)
_INDEX_EMPTY = re.compile(r"\.ownership-empty-[0-9a-f]{32}\.sqlite")
_SQLITE_SIDECARS = ("-journal", "-wal", "-shm")
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_MAX_ENTRIES = 4096
_LAYOUT_PROOF_BUILDS = {
    "claude": {"2.1.383"},
    "codex": {"0.178.0"},
    "vibe": {"2.22.0"},
}
_HEADER_BYTES = 1024 * 1024
_PLATFORM = sys.platform
_MAX_DEPTH = 32
_RETRY_SECONDS = 3600
_MAX_RETRY_SECONDS = 86400
_INDEX_LOCK_SECONDS = 1.0
_INDEX_LOCK_RETRY_SECONDS = 0.02
_INDEX_VERSION = 4
_LEDGER_QUERY_SECONDS = 0.25


class StoreRefusal(ValueError):
    """A content-free reason why ownership, identity or liveness is ambiguous."""


def agent_owner_ref(run_id: int, owner_shell_id: int, registration_key: str) -> str:
    """The registered root identity, independent of a reused integer run ID."""
    if not isinstance(registration_key, str) or not registration_key:
        raise StoreRefusal("invalid_agent_owner")
    identity = hashlib.sha256(f"{owner_shell_id}:{registration_key}".encode()).hexdigest()
    return f"{run_id}:{identity}"


@dataclass(frozen=True)
class Lease:
    store_id: str
    path: Path
    fd: int

    # Pass fd in Popen(pass_fds=(lease.fd,)) if the child can outlive its
    # supervisor. Closing this descriptor never unlocks an inherited copy.


@dataclass(frozen=True)
class ArtifactDirectory:
    """Descriptor for metadata observation, without allocation or lease authority."""

    path: Path
    fd: int


@dataclass(frozen=True)
class Binding:
    store_id: str
    version: str
    session_ref: str | None
    native_path: str | None
    created_at: float
    status: str


@contextmanager
def _directory(path: Path, *, private_ancestors=False):
    """Open every component without following links, including ancestors."""
    if not path.is_absolute() or ".." in path.parts:
        raise StoreRefusal("unsafe_path")
    fd = os.open("/", _DIR)
    try:
        for part in path.parts[1:]:
            if private_ancestors:
                # F_GETPATH must name a hierarchy another OS user cannot
                # rename between validation and SQLite's pathname open.
                info = os.fstat(fd)
                if info.st_uid not in {0, os.geteuid()} or (
                    info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
                ):
                    raise StoreRefusal("unsafe_directory_ancestor")
            child = os.open(part, _DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _private(fd: int) -> os.stat_result:
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise StoreRefusal("foreign_directory")
    return info


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


# Darwin's 64-bit struct statfs from sys/mount.h (Apple Silicon ABI).
class _DarwinStatFS(ctypes.Structure):
    _fields_ = [
        ("bsize", ctypes.c_uint32),
        ("iosize", ctypes.c_int32),
        *[
            (name, ctypes.c_uint64)
            for name in ("blocks", "bfree", "bavail", "files", "ffree")
        ],
        ("fsid", ctypes.c_int32 * 2),
        ("owner", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("subtype", ctypes.c_uint32),
        ("fstype", ctypes.c_char * 16),
        ("mountpoint", ctypes.c_char * 1024),
        ("source", ctypes.c_char * 1024),
        ("reserved", ctypes.c_uint32 * 8),
    ]


def _darwin_mount(fd: int):
    libc = ctypes.CDLL(None, use_errno=True)
    fstatfs = getattr(libc, "fstatfs$INODE64", None) or libc.fstatfs
    fstatfs.argtypes = [ctypes.c_int, ctypes.POINTER(_DarwinStatFS)]
    fstatfs.restype = ctypes.c_int
    info = _DarwinStatFS()
    if fstatfs(fd, ctypes.byref(info)) != 0 or not info.mountpoint:
        raise StoreRefusal("mount_identity_unavailable")
    return tuple(info.fsid), bytes(info.mountpoint)


def _mount(fd: int):
    if _PLATFORM == "darwin":
        return _darwin_mount(fd)
    if _PLATFORM == "linux":
        # st_dev alone misses bind mounts of the same filesystem.
        with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as stream:
            for line in stream:
                if line.startswith("mnt_id:"):
                    return line.split()[1]
    raise StoreRefusal("mount_identity_unavailable")


def _file_flags(*, read=False):
    # O_PATH on Linux avoids opening content. Darwin's nonblocking no-follow
    # open plus fstat prevents following links or blocking on a replaced FIFO.
    if not read and _PLATFORM == "linux" and hasattr(os, "O_PATH"):
        return os.O_PATH | os.O_NOFOLLOW
    return os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def _descriptor_path(fd: int) -> Path:
    if _PLATFORM == "linux":
        return Path(f"/proc/self/fd/{fd}")
    if _PLATFORM == "darwin":
        raw = fcntl.fcntl(fd, getattr(fcntl, "F_GETPATH", 50), bytes(1024))
        path = Path(os.fsdecode(raw.split(b"\0", 1)[0]))
        with _directory(path, private_ancestors=True) as checked:
            if _identity(os.fstat(checked)) != _identity(os.fstat(fd)) or _mount(
                checked
            ) != _mount(fd):
                raise StoreRefusal("changed_directory_path")
        return path
    raise StoreRefusal("mount_identity_unavailable")


@contextmanager
def _sqlite_at(parent: int, name: str, *, read_only: bool):
    # Darwin SQLite needs a real pathname for journal/WAL siblings. The
    # containing directory is private and held by the allocation/store lease.
    # Validate all existing siblings by descriptor and recheck after connect,
    # before allowing queries or writes through this connection.
    mount = _mount(parent)

    def checked_files():
        identities = {}
        for suffix in ("", "-journal", "-wal", "-shm"):
            filename = name + suffix
            try:
                prior = os.stat(filename, dir_fd=parent, follow_symlinks=False)
                if (
                    not stat.S_ISREG(prior.st_mode)
                    or prior.st_nlink != 1
                    or prior.st_uid != os.geteuid()
                ):
                    raise StoreRefusal("unsafe_sqlite_artifact")
                fd = os.open(filename, _file_flags(), dir_fd=parent)
            except FileNotFoundError:
                if not suffix:
                    raise
                continue
            try:
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_nlink != 1
                    or info.st_uid != os.geteuid()
                    or _mount(fd) != mount
                    or _identity(prior) != _identity(info)
                ):
                    raise StoreRefusal("unsafe_sqlite_artifact")
                identities[filename] = _identity(info)
            finally:
                os.close(fd)
        return identities

    before = checked_files()
    directory = _descriptor_path(parent)
    uri = (directory / name).as_uri() + ("?mode=ro" if read_only else "?mode=rw")
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as con:
        if (
            _descriptor_path(parent) != directory
            or checked_files()[name] != before[name]
        ):
            raise StoreRefusal("changed_sqlite_path")
        yield con


class _BatchComplete(Exception):
    """The deletion batch made progress and must yield."""


def _walk(fd: int, mount: str, budget: list[int], depth: int, *, remove: bool) -> None:
    if depth > _MAX_DEPTH:
        raise StoreRefusal("store_too_large")
    with os.scandir(fd) as entries:
        for entry in entries:
            if remove:
                budget[0] -= 1
                if budget[0] < 0:
                    raise _BatchComplete
            info = entry.stat(follow_symlinks=False)
            if info.st_uid != os.geteuid():
                raise StoreRefusal("foreign_entry")
            if stat.S_ISDIR(info.st_mode):
                child = os.open(entry.name, _DIR, dir_fd=fd)
                try:
                    if (
                        _identity(os.fstat(child)) != _identity(info)
                        or _mount(child) != mount
                    ):
                        raise StoreRefusal("changed_entry_or_mount")
                    _walk(child, mount, budget, depth + 1, remove=remove)
                finally:
                    os.close(child)
                if remove:
                    if _identity(
                        os.stat(entry.name, dir_fd=fd, follow_symlinks=False)
                    ) != _identity(info):
                        raise StoreRefusal("changed_entry")
                    os.rmdir(entry.name, dir_fd=fd)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                # O_PATH checks identity and mount without reading transcript
                # bytes or hanging on an unexpected special file.
                child = os.open(entry.name, _file_flags(), dir_fd=fd)
                try:
                    actual = os.fstat(child)
                    if (
                        _identity(actual) != _identity(info)
                        or actual.st_nlink != 1
                        or _mount(child) != mount
                    ):
                        raise StoreRefusal("changed_entry_or_mount")
                    if remove:
                        current = os.stat(entry.name, dir_fd=fd, follow_symlinks=False)
                        if (
                            _identity(current) != _identity(info)
                            or current.st_nlink != 1
                        ):
                            raise StoreRefusal("changed_entry")
                        os.unlink(entry.name, dir_fd=fd)
                finally:
                    os.close(child)
            else:
                raise StoreRefusal("link_or_special_entry")


def _native_layout(harness: str, ref: str, rel: Path) -> None:
    """Check the recorded relative layout without requiring an extant file."""
    parts = rel.parts
    if (
        not parts
        or rel.is_absolute()
        or ".." in parts
        or not isinstance(ref, str)
        or len(ref) > 512
        or not re.fullmatch(r"[A-Za-z0-9_-]+", ref)
    ):
        raise StoreRefusal("invalid_native_path")
    if harness == "claude":
        valid = (
            len(parts) == 3 and parts[0] == "projects" and parts[-1] == f"{ref}.jsonl"
        )
    elif harness == "codex":
        valid = (
            parts[0] in {"sessions", "archived_sessions"}
            and parts[-1].startswith("rollout-")
            and parts[-1].endswith(f"-{ref}.jsonl")
        )
    elif harness == "kimi":
        valid = (
            len(parts) == 4
            and parts[0] == "sessions"
            and parts[1].startswith("wd_")
            and parts[2] == ref
            and parts[3] == "state.json"
        )
    elif harness == "vibe":
        # Vibe 2.22 names the directory with a prefix, creation clock and
        # shortened ID. The full ID is in meta.json, not the directory name.
        valid = (
            len(parts) == 4
            and parts[:2] == ("logs", "session")
            and parts[2] != ".last_session"
            and parts[-1] == "meta.json"
        )
    else:  # OpenCode private XDG_DATA_HOME, one family in its own database.
        valid = parts == ("opencode", "opencode.db")
    if not valid:
        raise StoreRefusal("unknown_native_layout")


def _native_path(
    lease: Lease | ArtifactDirectory, harness: str, ref: str, path: Path
) -> str:
    """Verify the observed primary native artifact is inside the minted home.

    The producer supplies the path from the launch, not from a cwd search.
    The family can subsequently move between native archives or add children
    because the entire dedicated store has the same lifetime and lease.
    """
    try:
        rel = path.relative_to(lease.path)
    except ValueError:
        raise StoreRefusal("native_path_outside_store") from None
    _native_layout(harness, ref, rel)
    parts = rel.parts
    # Descend from the leased inode, not a second resolution of its pathname.
    parent = os.dup(lease.fd)
    mount = _mount(lease.fd)
    try:
        for part in parts[:-1]:
            child = os.open(part, _DIR, dir_fd=parent)
            os.close(parent)
            parent = child
            if _mount(parent) != mount:
                raise StoreRefusal("unsafe_native_artifact")
        fd = os.open(parts[-1], _file_flags(), dir_fd=parent)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.geteuid()
                or _mount(fd) != mount
            ):
                raise StoreRefusal("unsafe_native_artifact")
        finally:
            os.close(fd)
    finally:
        os.close(parent)
    return str(rel)


def _timestamp(value, *, milliseconds=False) -> float:
    try:
        if (
            milliseconds
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
        ):
            stamp = float(value) / 1000
        else:
            parsed = datetime.fromisoformat(value)
            policy.cutoff(parsed)  # Reject timezone-less native clocks.
            stamp = parsed.timestamp()
        if not math.isfinite(stamp):
            raise ValueError
        # Millisecond clocks can be finite yet outside the representable UTC
        # range. Refuse them before receipt serialization or retention logic.
        datetime.fromtimestamp(stamp, UTC)
        return stamp
    except (ValueError, TypeError, OverflowError, OSError):
        raise StoreRefusal("invalid_creation_evidence") from None


def _metadata(
    lease: Lease | ArtifactDirectory, path: Path, harness: str, version: str,
    *, expected_cwd: Path | None = None,
) -> tuple[str, float]:
    """Read bounded primary birth metadata through the opened directory."""
    if harness == "opencode" and not isinstance(lease, Lease):
        raise StoreRefusal("shared_native_database_unavailable")
    parts = path.relative_to(lease.path).parts
    parent = os.dup(lease.fd)
    mount = _mount(lease.fd)
    try:
        for part in parts[:-1]:
            child = os.open(part, _DIR, dir_fd=parent)
            os.close(parent)
            parent = child
            if _mount(parent) != mount:
                raise StoreRefusal("unsafe_native_artifact")
        if harness == "opencode":
            with _sqlite_at(parent, parts[-1], read_only=True) as con:
                roots = con.execute(
                    "SELECT id,time_created FROM session WHERE parent_id IS NULL LIMIT 2"
                ).fetchall()
            if len(roots) != 1:
                raise StoreRefusal("conflicting_opencode_family")
            ref, stamp = roots[0]
            return ref, _timestamp(stamp, milliseconds=True)
        fd = os.open(parts[-1], _file_flags(read=True), dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.geteuid()
                or _mount(stream.fileno()) != mount
            ):
                raise StoreRefusal("unsafe_native_artifact")
            try:
                if harness in {"codex", "claude"}:
                    remaining = _HEADER_BYTES
                    for _ in range(32 if harness == "claude" else 1):
                        line = stream.readline(remaining + 1)
                        remaining -= len(line)
                        if not line or remaining < 0:
                            break
                        raw = json.loads(line)
                        if not isinstance(raw, dict):
                            break
                        if harness == "codex" and raw.get("type") == "session_meta":
                            payload = raw.get("payload")
                            if (
                                not isinstance(payload, dict)
                                or payload.get("cli_version", version) != version
                            ):
                                break
                            return payload.get("id"), _timestamp(
                                payload.get("timestamp") or raw.get("timestamp")
                            )
                        if (
                            harness == "claude"
                            and raw.get("sessionId")
                            and raw.get("timestamp")
                        ):
                            if raw.get("version", version) != version:
                                break
                            return raw["sessionId"], _timestamp(raw["timestamp"])
                else:
                    raw = stream.read(_HEADER_BYTES + 1)
                    if len(raw) <= _HEADER_BYTES:
                        meta = json.loads(raw)
                        if isinstance(meta, dict):
                            if harness == "kimi":
                                if expected_cwd is not None:
                                    # Kimi 2.5.3 local session metadata binds
                                    # both the native ID and the originating
                                    # workdir. Compare paths lexically: never
                                    # resolve an arbitrary metadata-supplied path.
                                    if meta.get("id", parts[-2]) != parts[-2] or (
                                        version == "2.5.3"
                                        and ("id" not in meta or "cwd" not in meta)
                                    ):
                                        raise StoreRefusal("unverified_native_birth")
                                    for field in ("cwd", "workDir"):
                                        if field not in meta:
                                            continue
                                        value = meta[field]
                                        if (
                                            not isinstance(value, str)
                                            or not os.path.isabs(value)
                                            or os.path.normpath(value) != str(expected_cwd)
                                        ):
                                            raise StoreRefusal("unverified_native_birth")
                                return meta.get("id", parts[-2]), _timestamp(
                                    meta.get("createdAt"), milliseconds=True
                                )
                            # The Vibe directory contains only a shortened ID.
                            # A missing full ID is never evidence of ownership.
                            return meta.get("session_id"), _timestamp(
                                meta.get("start_time")
                            )
            except (ValueError, UnicodeError, RecursionError):
                pass
        raise StoreRefusal("unverified_native_birth")
    finally:
        os.close(parent)


def _primary_candidate(harness: str, parts: tuple[str, ...]) -> bool:
    if harness == "codex":
        return (
            parts[0] in {"sessions", "archived_sessions"}
            and parts[-1].startswith("rollout-")
            and parts[-1].endswith(".jsonl")
        )
    if harness == "claude":
        return (
            len(parts) == 3 and parts[0] == "projects" and parts[-1].endswith(".jsonl")
        )
    if harness == "kimi":
        return (
            len(parts) == 4
            and parts[0] == "sessions"
            and parts[1].startswith("wd_")
            and parts[-1] == "state.json"
        )
    if harness == "vibe":
        return (
            len(parts) == 4
            and parts[:2] == ("logs", "session")
            and parts[2] != ".last_session"
            and parts[-1] == "meta.json"
        )
    return parts == ("opencode", "opencode.db")


def _recovery_artifact(lease: Lease, harness: str, *, ref=None, version=None):
    """Find a unique primary in a preflight-validated private directory.

    No cwd inference or unbounded list of entries. A successful search for an
    empty failed launch also proves there are no files to recover.
    """
    # Vibe can switch to another session within one TUI invocation. The
    # single-family index cannot authorize a subset of a multi-root store.
    if harness == "vibe":
        ref = None
    found = None
    has_files = False
    vibe_roots = 0
    mount = _mount(lease.fd)

    def visit(fd, prefix):
        nonlocal found, has_files, vibe_roots
        if len(prefix) > _MAX_DEPTH:
            raise StoreRefusal("store_too_large")
        with os.scandir(fd) as entries:
            for entry in entries:
                parts = (*prefix, entry.name)
                if entry.is_dir(follow_symlinks=False):
                    if (
                        harness == "vibe"
                        and prefix == ("logs", "session")
                        and entry.name != ".last_session"
                    ):
                        vibe_roots += 1
                        if vibe_roots > 1:
                            raise StoreRefusal("ambiguous_unbound_family")
                    child = os.open(entry.name, _DIR, dir_fd=fd)
                    try:
                        if _mount(child) != mount:
                            raise StoreRefusal("changed_entry_or_mount")
                        visit(child, parts)
                    finally:
                        os.close(child)
                else:
                    has_files = True
                    if _primary_candidate(harness, parts):
                        path = lease.path.joinpath(*parts)
                        if ref is not None:
                            if harness == "claude" and parts[-1] != f"{ref}.jsonl":
                                continue
                            if harness == "codex" and not parts[-1].endswith(
                                f"-{ref}.jsonl"
                            ):
                                continue
                            if harness == "kimi" and parts[-2] != ref:
                                continue
                            actual_ref, _ = _metadata(lease, path, harness, version)
                            if actual_ref != ref:
                                continue
                        if found is not None:
                            raise StoreRefusal("ambiguous_unbound_family")
                        found = path

    visit(lease.fd, ())
    if found is None and has_files:
        raise StoreRefusal("missing_native_reference")
    return found


def _opencode_family(lease: Lease, ref: str) -> None:
    """Check the private native DB contains exactly the bound session family."""
    parent = os.open("opencode", _DIR, dir_fd=lease.fd)
    try:
        # Count ancestry in SQLite (temporary B-trees on disk), not Python.
        # UNION terminates even if a damaged family has a cycle.
        with _sqlite_at(parent, "opencode.db", read_only=True) as con:
            con.execute("PRAGMA temp_store=FILE")
            roots, total, reachable = con.execute(
                "WITH RECURSIVE family(id) AS (SELECT id FROM session WHERE id=? AND parent_id IS NULL "
                "UNION SELECT s.id FROM session s JOIN family f ON s.parent_id=f.id) "
                "SELECT (SELECT COUNT(*) FROM session WHERE parent_id IS NULL), "
                "(SELECT COUNT(*) FROM session), (SELECT COUNT(*) FROM family)",
                (ref,),
            ).fetchone()
        if roots != 1 or not reachable or total != reachable:
            raise StoreRefusal("conflicting_opencode_family")
    finally:
        os.close(parent)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS stores (
    store_id TEXT PRIMARY KEY,
    instance_id TEXT NOT NULL,
    harness TEXT NOT NULL,
    version TEXT NOT NULL,
    surface TEXT NOT NULL,
    owner_ref TEXT NOT NULL,
    session_ref TEXT,
    native_path TEXT,
    allocated_at REAL NOT NULL,
    created_at REAL NOT NULL,
    device INTEGER NOT NULL,
    inode INTEGER NOT NULL,
    launched INTEGER NOT NULL DEFAULT 0,
    recovered INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'owned' CHECK(status IN ('owned','retiring','removed')),
    retry_at REAL NOT NULL DEFAULT 0,
    deferral TEXT,
    deferral_attempts INTEGER NOT NULL DEFAULT 0,
    orphaned INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS stores_due ON stores(retry_at,created_at)
    WHERE status<>'removed';
CREATE INDEX IF NOT EXISTS stores_age ON stores(created_at) WHERE status<>'removed';
CREATE INDEX IF NOT EXISTS stores_reference ON stores(harness,session_ref);
CREATE INDEX IF NOT EXISTS stores_instance ON stores(instance_id);
CREATE INDEX IF NOT EXISTS stores_owner_due ON stores(instance_id,(deferral IS NOT NULL),retry_at,created_at)
    WHERE status<>'removed';
CREATE INDEX IF NOT EXISTS stores_owner ON stores(surface,owner_ref);
PRAGMA user_version=4;
"""


def _index_info(parent: int, name: str) -> os.stat_result | None:
    """Check a provenance artifact by descriptor, including its mount."""
    try:
        prior = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if (
        not stat.S_ISREG(prior.st_mode)
        or prior.st_nlink != 1
        or prior.st_uid != os.geteuid()
        or prior.st_mode & 0o077
    ):
        raise StoreRefusal("unsafe_index")
    fd = os.open(name, _file_flags(), dir_fd=parent)
    try:
        actual = os.fstat(fd)
        if (
            _identity(actual) != _identity(prior)
            or actual.st_nlink != 1
            or actual.st_uid != os.geteuid()
            or actual.st_mode & 0o077
            or _mount(fd) != _mount(parent)
        ):
            raise StoreRefusal("unsafe_index")
        return actual
    finally:
        os.close(fd)


def _rename_index_noreplace(
    parent: int, source: str, target: str, *, platform=None
) -> None:
    """Publish an initialized SQLite database without ever replacing a name.

    Both APIs perform an atomic rename relative to the held directory inode.
    A hardlink/unlink sequence would leave a two-link index after a crash.
    """
    platform = sys.platform if platform is None else platform
    libc = ctypes.CDLL(None, use_errno=True)
    if platform == "linux":
        rename = getattr(libc, "renameat2", None)
        flags = 1  # RENAME_NOREPLACE
    elif platform == "darwin":
        rename = getattr(libc, "renameatx_np", None)
        flags = 4  # RENAME_EXCL
    else:
        rename = None
    if rename is None:
        raise StoreRefusal("index_publication_unavailable")
    rename.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    rename.restype = ctypes.c_int
    if rename(parent, os.fsencode(source), parent, os.fsencode(target), flags) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _initialization_namespace(
    root: int, name: str, empty: os.stat_result | None
) -> None:
    """Prove this private namespace has never acquired a published index.

    A zero-byte canonical file with no other provenance is the exact legacy
    O_EXCL-before-SQLite crash window. Existing store directories, canonical
    sidecars, unknown files, links or nonempty canonical files defeat proof.
    Staged artifacts are never opened as databases, adopted or removed.
    """
    with os.scandir(root) as entries:
        for entry in entries:
            if entry.name == name and empty is not None:
                current = _index_info(root, name)
                if (
                    current is None
                    or _identity(current) != _identity(empty)
                    or current.st_size != 0
                    or stat.S_IMODE(current.st_mode) != 0o600
                ):
                    raise StoreRefusal("unproven_index_initialization")
            elif _INDEX_STAGE.fullmatch(entry.name):
                if _index_info(root, entry.name) is None:
                    raise StoreRefusal("unproven_index_initialization")
            elif _INDEX_EMPTY.fullmatch(entry.name):
                placeholder = _index_info(root, entry.name)
                if (
                    placeholder is None
                    or placeholder.st_size != 0
                    or stat.S_IMODE(placeholder.st_mode) != 0o600
                ):
                    raise StoreRefusal("unproven_index_initialization")
            else:
                raise StoreRefusal("unproven_index_initialization")
    current = _index_info(root, name)
    if empty is None:
        if current is not None:
            raise StoreRefusal("unproven_index_initialization")
    elif (
        current is None
        or _identity(current) != _identity(empty)
        or current.st_size != 0
    ):
        raise StoreRefusal("unproven_index_initialization")


def _initialize_index(root: int, name: str, empty: os.stat_result | None) -> None:
    """Construct the provenance schema off to the side, then publish once."""
    _initialization_namespace(root, name, empty)
    stage = f".ownership-init-{uuid.uuid4().hex}.sqlite"
    fd = os.open(
        stage, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=root
    )
    try:
        os.fchmod(fd, 0o600)
        created = os.fstat(fd)
        with _sqlite_at(root, stage, read_only=False) as con:
            if con.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                raise StoreRefusal("index_publication_unavailable")
            con.execute("PRAGMA synchronous=FULL")
            # executescript on its own commits individual DDL statements.
            # Include BEGIN/COMMIT explicitly so schema and version are one
            # transaction, even if a statement or the process fails halfway.
            con.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + "\nCOMMIT;")
            if _index_version(con) != _INDEX_VERSION:
                raise StoreRefusal("unknown_index_version")
        current = _index_info(root, stage)
        if (
            current is None
            or _identity(current) != _identity(created)
            or not current.st_size
        ):
            raise StoreRefusal("changed_index_staging")
        if any(
            _index_info(root, stage + suffix) is not None for suffix in _SQLITE_SIDECARS
        ):
            raise StoreRefusal("index_staging_sidecars")
        os.fsync(fd)
        _initialization_namespace(root, name, empty)
        if empty is not None:
            # Move the proved zero-byte legacy placeholder aside without
            # deleting its inode. If it changed during publication, restore
            # the original name if free and refuse; preserve every byte.
            placeholder = f".ownership-empty-{uuid.uuid4().hex}.sqlite"
            _rename_index_noreplace(root, name, placeholder)
            moved = _index_info(root, placeholder)
            if (
                moved is None
                or _identity(moved) != _identity(empty)
                or moved.st_size != 0
            ):
                _rename_index_noreplace(root, placeholder, name)
                raise StoreRefusal("unproven_index_initialization")
            _initialization_namespace(root, name, None)
        current = _index_info(root, stage)
        if current is None or _identity(current) != _identity(created):
            raise StoreRefusal("changed_index_staging")
        _rename_index_noreplace(root, stage, name)
        published = _index_info(root, name)
        if published is None or _identity(published) != _identity(created):
            raise StoreRefusal("changed_index_staging")
        os.fsync(root)
    finally:
        os.close(fd)


def _index_version(con) -> int:
    """Recognize the shipped schema versions before any upgrade/write."""
    version = con.execute("PRAGMA user_version").fetchone()[0]
    if version not in {1, 2, 3, _INDEX_VERSION}:
        raise StoreRefusal("unknown_index_version")

    def normalized(sql):
        return re.sub(
            r"'(?:''|[^'])*'|\s+",
            lambda match: match[0] if match[0].startswith("'") else "",
            sql.replace("IF NOT EXISTS", ""),
        )

    definitions = {
        normalized(statement)
        for statement in _SCHEMA.split(";")
        if statement.strip().startswith("CREATE ")
    }
    table = next(
        definition
        for definition in definitions
        if definition.startswith("CREATETABLEstores(")
    )
    common = definitions - {table}
    v3_indexes = {
        definition
        for definition in common
        if not definition.startswith("CREATEINDEXstores_ownerON")
    }
    old_indexes = {
        definition
        for definition in v3_indexes
        if not definition.startswith(
            ("CREATEINDEXstores_instance", "CREATEINDEXstores_owner_due")
        )
    }
    v2 = table.replace(
        ",deferral_attemptsINTEGERNOTNULLDEFAULT0,orphanedINTEGERNOTNULLDEFAULT0", ""
    )
    v1 = v2.replace("recoveredINTEGERNOTNULLDEFAULT0,", "")
    migrated_v2 = v1[:-1] + ",recoveredINTEGERNOTNULLDEFAULT0)"
    migrated_v3 = (
        migrated_v2[:-1]
        + ",deferral_attemptsINTEGERNOTNULLDEFAULT0,orphanedINTEGERNOTNULLDEFAULT0)"
    )
    if version == 1:
        expected = [old_indexes | {v1}]
    elif version == 2:
        expected = [old_indexes | {v2}, old_indexes | {migrated_v2}]
    elif version == 3:
        expected = [v3_indexes | {table}, v3_indexes | {migrated_v3}]
    else:
        expected = [definitions, common | {migrated_v3}]
    actual = {
        normalized(sql)
        for (sql,) in con.execute(
            "SELECT sql FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'"
        )
        if sql is not None
    }
    if actual not in expected:
        raise StoreRefusal("unknown_index_schema")
    return version


def _index_lock(root: int) -> None:
    """Wait a bounded time for initialization/short allocations to leave."""
    deadline = time.monotonic() + _INDEX_LOCK_SECONDS
    while True:
        try:
            fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise StoreRefusal("index_lock_busy") from None
            time.sleep(min(remaining, _INDEX_LOCK_RETRY_SECONDS))


def _foreign_instance(con, instance_id: str, version: int) -> bool:
    # The v3 full index covers historical tombstones too. Two range probes
    # avoid SQLite's full scan for <> even if every row belongs to this floor.
    if version < 3:
        return (
            con.execute(
                "SELECT 1 FROM stores WHERE instance_id<>? LIMIT 1", (instance_id,)
            ).fetchone()
            is not None
        )
    return any(
        con.execute(query, (instance_id,)).fetchone() is not None
        for query in (
            "SELECT 1 FROM stores INDEXED BY stores_instance WHERE instance_id<? LIMIT 1",
            "SELECT 1 FROM stores INDEXED BY stores_instance WHERE instance_id>? LIMIT 1",
        )
    )


def _upgrade_index(con, version: int) -> None:
    with db_driver.write_transaction(con, "native.index.upgrade", max_wait_seconds=1):
        if version == 1:
            con.execute(
                "ALTER TABLE stores ADD COLUMN recovered INTEGER NOT NULL DEFAULT 0"
            )
        if version < 3:
            con.execute(
                "ALTER TABLE stores ADD COLUMN deferral_attempts INTEGER NOT NULL DEFAULT 0"
            )
            con.execute("ALTER TABLE stores ADD COLUMN orphaned INTEGER NOT NULL DEFAULT 0")
            con.execute("CREATE INDEX stores_instance ON stores(instance_id)")
            con.execute(
                "CREATE INDEX stores_owner_due ON stores(instance_id,(deferral IS NOT NULL),retry_at,created_at) WHERE status<>'removed'"
            )
        con.execute("CREATE INDEX stores_owner ON stores(surface,owner_ref)")
        con.execute("PRAGMA user_version=4")


_DUE_LANE = "SELECT * FROM stores INDEXED BY stores_owner_due WHERE status<>'removed' AND instance_id=? AND (deferral IS NOT NULL)=? AND retry_at<=? AND created_at<=? ORDER BY retry_at,created_at LIMIT ?"


def _due_batch(index, instance_id: str, now: float, boundary: float, limit: int):
    fresh, retry = (
        index.execute(_DUE_LANE, (instance_id, lane, now, boundary, limit)).fetchall()
        for lane in (0, 1)
    )
    if not fresh or not retry:
        return fresh or retry
    if limit == 1:
        return fresh if fresh[0]["retry_at"] <= retry[0]["retry_at"] else retry
    # Keep one slot for retries when both lanes have work; never let a
    # recurring deferral backlog consume every fresh/progress slot.
    selected = fresh[: limit - 1]
    return selected + retry[: limit - len(selected)]


def _retry_delay(reason: str, row) -> tuple[int, int]:
    if reason in {
        "live_lease",
        "live_agent_run",
        "live_conversation_run",
        "store_io_or_database_busy",
        "ledger_query_budget",
    }:
        return 1, _RETRY_SECONDS
    attempts = min(row["deferral_attempts"] + 1, 6) if row["deferral"] == reason else 1
    return attempts, min(_RETRY_SECONDS * 2 ** (attempts - 1), _MAX_RETRY_SECONDS)


def _positive_binding(row, now) -> bool:
    """An orphan must have a prior successful explicit native binding."""
    if (
        row["launched"] != 1
        or dict(row).get("recovered", 0)
        or not row["session_ref"]
        or not row["native_path"]
    ):
        return False
    try:
        _native_layout(row["harness"], row["session_ref"], Path(row["native_path"]))
        allocated = row["allocated_at"]
        created = row["created_at"]
        return (
            math.isfinite(allocated)
            and allocated > 0
            and math.isfinite(created)
            and math.floor(allocated) <= created <= policy.cutoff(now).timestamp()
        )
    except (TypeError, ValueError, OverflowError):
        return False


# Migration 0307 supplies the reference indexes. Pin the exact probes and
# join order because low-selectivity ANALYZE estimates can prefer scanning
# unrelated history. The UNION deduplicates references from multiple sources.
_CHAT_REFERENCES = (
    "WITH matching(conversation_id) AS ("
    "SELECT conversation_id FROM conversations INDEXED BY idx_native_retention_chat_ref WHERE harness=? AND harness_session_ref=? "
    "UNION SELECT DISTINCT conversation_id FROM conversation_retired_sessions INDEXED BY idx_native_retention_retired_ref WHERE session_ref=? "
    "UNION SELECT DISTINCT conversation_id FROM conversation_runs INDEXED BY idx_native_retention_run_before WHERE harness_session_before=? "
    "UNION SELECT DISTINCT conversation_id FROM conversation_runs INDEXED BY idx_native_retention_run_after WHERE harness_session_after=?) "
    "SELECT c.conversation_id,c.harness_session_ref,"
    + policy.quiescent_sql("c.conversation_id", native_indexes=True)
    + " AS quiet "
    "FROM matching m CROSS JOIN conversations c INDEXED BY sqlite_autoindex_conversations_1 "
    "ON c.conversation_id=m.conversation_id WHERE c.harness=? LIMIT 2"
)

# Each arm is a separate indexed probe. A missing parent makes even an
# otherwise unrelated harness unverified, so do not filter by harness.
_UNVERIFIED_CHAT_REFERENCE = (
    "SELECT 1 FROM conversation_runs r INDEXED BY idx_conversation_runs_conversation_run WHERE r.conversation_id=? AND NOT EXISTS (SELECT 1 FROM conversations c INDEXED BY sqlite_autoindex_conversations_1 WHERE c.conversation_id=r.conversation_id) "
    "UNION ALL SELECT 1 FROM conversation_runs r INDEXED BY idx_native_retention_run_before WHERE r.harness_session_before=? AND NOT EXISTS (SELECT 1 FROM conversations c INDEXED BY sqlite_autoindex_conversations_1 WHERE c.conversation_id=r.conversation_id) "
    "UNION ALL SELECT 1 FROM conversation_runs r INDEXED BY idx_native_retention_run_after WHERE r.harness_session_after=? AND NOT EXISTS (SELECT 1 FROM conversations c INDEXED BY sqlite_autoindex_conversations_1 WHERE c.conversation_id=r.conversation_id) "
    "UNION ALL SELECT 1 FROM conversation_retired_sessions t INDEXED BY sqlite_autoindex_conversation_retired_sessions_1 WHERE t.conversation_id=? AND NOT EXISTS (SELECT 1 FROM conversations c INDEXED BY sqlite_autoindex_conversations_1 WHERE c.conversation_id=t.conversation_id) "
    "UNION ALL SELECT 1 FROM conversation_retired_sessions t INDEXED BY idx_native_retention_retired_ref WHERE t.session_ref=? AND NOT EXISTS (SELECT 1 FROM conversations c INDEXED BY sqlite_autoindex_conversations_1 WHERE c.conversation_id=t.conversation_id) "
    "UNION ALL SELECT 1 FROM active_shell_chats a INDEXED BY sqlite_autoindex_active_shell_chats_1 WHERE a.chat_id=? AND NOT EXISTS (SELECT 1 FROM conversations c INDEXED BY sqlite_autoindex_conversations_1 WHERE c.conversation_id=a.chat_id) LIMIT 1"
)

_AGENT_REFERENCES = (
    "SELECT a.run_id FROM run_agents a INDEXED BY idx_native_retention_agent_ref "
    "WHERE a.harness=? AND a.session_ref=? LIMIT 2"
)


def _unverified_chat_reference(engine, owner, ref) -> bool:
    return (
        engine.execute(
            _UNVERIFIED_CHAT_REFERENCE,
            (owner, ref, ref, owner, ref, owner),
        ).fetchone()
        is not None
    )


# SQLite supplies runs.created_at at whole-second UTC precision. Require a
# separation beyond that precision from both allocation and native birth.
_REISSUE_MARGIN_SECONDS = 1.0


def _registration_timestamp(value, now):
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)?",
        value,
    ):
        return None
    try:
        created = datetime.fromisoformat(value)
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)  # SQLite datetime('now').
        stamp = created.timestamp()
        return stamp if math.isfinite(stamp) and stamp <= now.timestamp() else None
    except (ValueError, OverflowError, OSError):
        return None


# Read only the identity and linkage facts of the replacement. Its command
# may explicitly name the old ref/store even when its kind or session differs.
_REPLACEMENT_FIELDS = (
    "r.run_id,r.kind,r.created_at,a.run_id AS agent_id,a.harness,a.session_ref,a.continues_run_id,"
    "(CASE WHEN json_valid(r.argv) THEN json_type(r.argv)<>'array' OR json_array_length(r.argv)=0 OR "
    "EXISTS (SELECT 1 FROM json_each(r.argv) arg WHERE arg.type<>'text' "
    "OR instr(arg.value,?)>0 OR instr(arg.value,?)>0) ELSE 1 END OR "
    "substr(r.cwd,1,1)<>'/' OR instr(r.cwd,?)>0 OR instr(r.cwd,?)>0 OR "
    "instr(COALESCE(a.worktree,''),?)>0 OR instr(COALESCE(a.worktree,''),?)>0 OR "
    "(r.turn_run_id IS NOT NULL AND NOT EXISTS ("
    "SELECT 1 FROM conversation_runs cr CROSS JOIN conversations c INDEXED BY sqlite_autoindex_conversations_1 USING(conversation_id) "
    "WHERE cr.run_id=r.turn_run_id AND cr.harness_session_before IS NOT ? "
    "AND cr.harness_session_after IS NOT ? AND c.harness_session_ref IS NOT ? "
    "AND NOT EXISTS (SELECT 1 FROM conversation_retired_sessions t "
    "WHERE t.conversation_id=c.conversation_id AND t.session_ref=?)))) AS connected"
)

_AGENT_FAMILY = (
    "WITH RECURSIVE family(id) AS (SELECT ? UNION SELECT a.run_id FROM family f "
    "CROSS JOIN run_agents a INDEXED BY idx_run_agents_continues ON a.continues_run_id=f.id) "
)


def _distinct_replacement(engine, row, root_id, now) -> bool:
    """Prove a reissued ID belongs to an unrelated later run or agent family.

    This is only used after the old native ref has been checked across the
    engine ledgers and the private store has passed its ownership/lease fence.
    Never mutate the replacement or retire its pointer.
    """
    ref, store_id = row["session_ref"], row["store_id"]
    args = (ref, store_id, ref, store_id, ref, store_id, ref, ref, ref, ref)
    replacement = engine.execute(
        "SELECT "
        + _REPLACEMENT_FIELDS
        + " FROM runs r LEFT JOIN run_agents a USING(run_id) WHERE r.run_id=?",
        (*args, root_id),
    ).fetchone()
    if replacement is None:
        # A genuinely absent root must not have dangling agent facts/children.
        return (
            engine.execute(
                "SELECT 1 FROM run_agents WHERE run_id=? UNION ALL "
                "SELECT 1 FROM run_agents INDEXED BY idx_run_agents_continues WHERE continues_run_id=? LIMIT 1",
                (root_id, root_id),
            ).fetchone()
            is None
        )
    born = _registration_timestamp(replacement["created_at"], now)
    old = max(row["allocated_at"], row["created_at"])
    if (
        born is None
        or born <= old + _REISSUE_MARGIN_SECONDS
        or replacement["connected"] != 0
    ):
        return False
    if (
        replacement["kind"] in {"job", "devkit", "probe"}
        and replacement["agent_id"] is None
    ):
        return (
            engine.execute(
                "SELECT 1 FROM run_agents INDEXED BY idx_run_agents_continues WHERE continues_run_id=? LIMIT 1",
                (root_id,),
            ).fetchone()
            is None
        )
    replacement_ref = replacement["session_ref"]
    if (
        replacement["kind"] != "agent"
        or replacement["agent_id"] is None
        or replacement["continues_run_id"] is not None
        or replacement["harness"] not in VERSIONS
        or not isinstance(replacement_ref, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,512}", replacement_ref)
        or replacement_ref == ref
    ):
        return False
    # The later root has its own exact reference. Its descendants must have
    # the same distinct identity; a pending, dangling or contradictory child
    # is uncertainty, even when the replacement root looks unrelated.
    for child in engine.execute(
        _AGENT_FAMILY
        + "SELECT "
        + _REPLACEMENT_FIELDS
        + " FROM family f LEFT JOIN runs r ON r.run_id=f.id LEFT JOIN run_agents a ON a.run_id=f.id WHERE f.id<>?",
        (root_id, *args, root_id),
    ):
        child_born = _registration_timestamp(child["created_at"], now)
        if (
            child["kind"] != "agent"
            or child["agent_id"] is None
            or child["harness"] != replacement["harness"]
            or child["session_ref"] != replacement_ref
            or child["connected"] != 0
            or child_born is None
            or child_born <= old + _REISSUE_MARGIN_SECONDS
            or child_born < born - _REISSUE_MARGIN_SECONDS
        ):
            return False
    return True


class NativeStores:
    """Index of stores minted by the validated local instance, never imported.

    This is filesystem provenance, not a second conversation ledger. The
    durable index and tombstones live beside the instance DB, outside native
    stores. Restoring a conversation DB cannot manufacture ownership of bytes.
    """

    def __init__(self, state: instance_state.InstanceState):
        if state.instance_id == "legacy":
            raise StoreRefusal("instance_identity_unavailable")
        self.state = state
        self.root = state.root / "native-session-stores"
        self.index = self.root / "ownership.sqlite"

    @classmethod
    def for_worker(cls, repo_root: Path, db_path: Path) -> NativeStores | None:
        try:
            state = instance_state.resolve(
                instance_config=repo_root / ".super-coder" / "instance.json",
                create=False,
            )
        except instance_state.InstanceStateError:
            return None
        if (
            instance_state.active_database_path(
                repo_root / ".super-coder", private_state=state
            )
            != db_path
        ):
            return None
        return cls(state)

    @contextmanager
    def _index(self, *, create: bool = False, read_only: bool = False):
        with _directory(self.state.root) as parent:
            _private(parent)
            if create:
                try:
                    os.mkdir(self.root.name, 0o700, dir_fd=parent)
                except FileExistsError:
                    pass
                else:
                    os.fsync(parent)
            root = os.open(self.root.name, _DIR, dir_fd=parent)
            try:
                _private(root)
                with ExitStack() as stack:
                    # Serialize creation, publication, version checks and
                    # migration across processes, and the short allocation
                    # write. Ordinary readers/leases release before yielding
                    # so a launch holding a lease can bind recursively.
                    _index_lock(root)
                    locked = True
                    try:
                        info = _index_info(root, self.index.name)
                        for suffix in _SQLITE_SIDECARS:
                            _index_info(root, self.index.name + suffix)
                        if info is None:
                            # An absent DB with allocated directories or
                            # other provenance is an incident, not an empty
                            # installation. Check without inventing ownership.
                            try:
                                _initialization_namespace(root, self.index.name, None)
                            except StoreRefusal:
                                raise StoreRefusal(
                                    "missing_index_with_stores"
                                ) from None
                            if not create:
                                raise FileNotFoundError(self.index.name)
                        if not read_only and (info is None or info.st_size == 0):
                            _initialize_index(root, self.index.name, info)
                        con = stack.enter_context(
                            _sqlite_at(root, self.index.name, read_only=read_only)
                        )
                        con.row_factory = sqlite3.Row
                        version = _index_version(con)
                        # A one-time old-schema scan is allowed during upgrade;
                        # established indexes use two covering range probes.
                        if (
                            create or (version < _INDEX_VERSION and not read_only)
                        ) and _foreign_instance(con, self.state.instance_id, version):
                            raise StoreRefusal("foreign_index")
                        if version < _INDEX_VERSION and not read_only:
                            _upgrade_index(con, version)
                        if not create:
                            fcntl.flock(root, fcntl.LOCK_UN)
                            locked = False
                        yield con
                    finally:
                        if locked:
                            try:
                                stack.close()
                            finally:
                                fcntl.flock(root, fcntl.LOCK_UN)
            finally:
                os.close(root)

    def allocate(
        self, harness: str, version: str, surface: str, owner_ref: str, *, now=None
    ) -> str:
        """Mint empty storage BEFORE the first native launch.

        The caller must pass the observed CLI version and canonical engine
        owner (conversation id, root agent run id, or minted launch id). No
        adoption of an existing directory, cwd or native reference is allowed.
        """
        if version not in VERSIONS.get(harness, ()):
            raise StoreRefusal("unknown_version")
        if surface not in SURFACES or not owner_ref or len(owner_ref) > 512:
            raise StoreRefusal("invalid_owner")
        now = policy.utcnow() if now is None else now
        policy.cutoff(now)
        store_id = uuid.uuid4().hex
        with self._index(create=True) as con, _directory(self.root) as root:
            if (
                surface == "agent"
                and con.execute(
                    "SELECT 1 FROM stores INDEXED BY stores_owner WHERE surface='agent' AND owner_ref=? LIMIT 1",
                    (owner_ref,),
                ).fetchone()
            ):
                raise StoreRefusal("owner_already_allocated")
            os.mkdir(store_id, 0o700, dir_fd=root)
            with _directory(self.root / store_id) as fd:
                info = _private(fd)
                con.execute(
                    "INSERT INTO stores(store_id,instance_id,harness,version,surface,owner_ref,allocated_at,created_at,device,inode,retry_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        store_id,
                        self.state.instance_id,
                        harness,
                        version,
                        surface,
                        owner_ref,
                        now.timestamp(),
                        now.timestamp(),
                        info.st_dev,
                        info.st_ino,
                        now.timestamp() + policy.MAX_AGE.total_seconds(),
                    ),
                )
                con.commit()
        return store_id

    def _row(self, con, store_id: str):
        if not _STORE_ID.fullmatch(store_id):
            raise StoreRefusal("invalid_store_id")
        row = con.execute(
            "SELECT * FROM stores WHERE store_id=?", (store_id,)
        ).fetchone()
        if row is None or row["instance_id"] != self.state.instance_id:
            raise StoreRefusal("unowned_store")
        if row["version"] not in VERSIONS.get(row["harness"], ()):
            raise StoreRefusal("unknown_version")
        if row["surface"] not in SURFACES:
            raise StoreRefusal("invalid_owner")
        return row

    def binding(
        self,
        harness: str,
        surface: str,
        owner_ref: str,
        *,
        session_ref: str | None = None,
        initialize: bool = False,
    ) -> Binding | None:
        """Find the original owner's allocation, including retirement tombstones."""
        try:
            with self._index(create=initialize) as con:
                # Conversation owners may create a fresh family after a previous
                # one retired. An agent root registration owns one family only.
                query = (
                    "SELECT * FROM stores WHERE harness=? AND surface=? AND owner_ref=?"
                )
                args = (harness, surface, owner_ref)
                if surface == "agent":
                    query = "SELECT * FROM stores INDEXED BY stores_owner WHERE surface=? AND owner_ref=?"
                    args = (surface, owner_ref)
                elif surface == "conversation":
                    query += " AND (session_ref=? OR (session_ref IS NULL AND status='owned'))"
                    args += (session_ref,)
                rows = con.execute(query + " LIMIT 2", args).fetchall()
                if len(rows) > 1:
                    raise StoreRefusal("ambiguous_owner_allocation")
                if rows:
                    row = self._row(con, rows[0]["store_id"])
                    if row["harness"] != harness:
                        raise StoreRefusal("session_identity_mismatch")
                    return Binding(
                        *(
                            row[key]
                            for key in (
                                "store_id",
                                "version",
                                "session_ref",
                                "native_path",
                                "created_at",
                                "status",
                            )
                        )
                    )
        except FileNotFoundError:
            pass
        return None

    def reference_bound(self, harness: str, session_ref: str) -> bool:
        """An exact reference in any allocation or retirement tombstone."""
        try:
            with self._index(read_only=True) as con:
                return con.execute(
                    "SELECT 1 FROM stores INDEXED BY stores_reference WHERE harness=? AND session_ref=? LIMIT 1",
                    (harness, session_ref),
                ).fetchone() is not None
        except FileNotFoundError:
            return False

    def bind_observed(
        self, lease: Lease, session_ref: str | None, *, now=None
    ) -> Binding:
        """Identify a primary in the leased store and bind native birth metadata."""
        with self._index() as con:
            row = self._row(con, lease.store_id)
        _walk(lease.fd, _mount(lease.fd), [_MAX_ENTRIES], 0, remove=False)
        path = _recovery_artifact(
            lease, row["harness"], ref=session_ref, version=row["version"]
        )
        if path is None:
            raise StoreRefusal("missing_native_reference")
        ref, birth = _metadata(lease, path, row["harness"], row["version"])
        if session_ref is not None and ref != session_ref:
            raise StoreRefusal("session_identity_mismatch")
        self.bind(
            lease,
            ref,
            path,
            created_at=datetime.fromtimestamp(birth, UTC),
            now=now,
        )
        return Binding(
            lease.store_id,
            row["version"],
            ref,
            str(path.relative_to(lease.path)),
            birth,
            "owned",
        )

    def verify_binding(self, lease: Lease, binding: Binding, harness: str) -> Binding:
        """Verify a resume's primary still exists with its original native birth."""
        _walk(lease.fd, _mount(lease.fd), [_MAX_ENTRIES], 0, remove=False)
        path = _recovery_artifact(
            lease, harness, ref=binding.session_ref, version=binding.version
        )
        if path is None:
            raise StoreRefusal("missing_native_reference")
        ref, birth = _metadata(lease, path, harness, binding.version)
        relative = _native_path(lease, harness, ref, path)
        if (
            ref != binding.session_ref or birth != binding.created_at
            or (harness == "vibe" and relative != binding.native_path)
        ):
            raise StoreRefusal("session_identity_mismatch")
        if harness == "opencode":
            _opencode_family(lease, ref)
        return Binding(
            binding.store_id, binding.version, ref, relative, birth, binding.status
        )

    def recover_binding(self, store_id: str, session_ref: str, *, now=None) -> Binding:
        """Recover a crashed launch only when its primary agrees with the resume ID."""
        now = policy.utcnow() if now is None else now
        with self._index() as con:
            row = self._row(con, store_id)
            if (
                row["status"] != "owned"
                or row["created_at"] <= policy.cutoff(now).timestamp()
            ):
                raise StoreRefusal("session_retired")
            with self._locked(row) as lease:
                row = self._row(con, store_id)
                if row["session_ref"] is None and not row["recovered"]:
                    _walk(lease.fd, _mount(lease.fd), [_MAX_ENTRIES], 0, remove=False)
                    path = _recovery_artifact(lease, row["harness"])
                    if (
                        path is None
                        or _metadata(lease, path, row["harness"], row["version"])[0]
                        != session_ref
                    ):
                        raise StoreRefusal("session_identity_mismatch")
                    row = self._recover(con, row, lease, now=now, dry_run=False)
                if row["session_ref"] != session_ref:
                    raise StoreRefusal("session_identity_mismatch")
                return Binding(
                    *(
                        row[key]
                        for key in (
                            "store_id",
                            "version",
                            "session_ref",
                            "native_path",
                            "created_at",
                            "status",
                        )
                    )
                )

    @contextmanager
    def _locked(self, row):
        path = self.root / row["store_id"]
        with _directory(path) as fd:
            if _identity(_private(fd)) != (row["device"], row["inode"]):
                raise StoreRefusal("changed_store_identity")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise StoreRefusal("live_lease") from None
            # Never unlock explicitly: inherited descriptors retain the lease.
            yield Lease(row["store_id"], path, fd)

    @contextmanager
    def lease(
        self,
        store_id: str,
        *,
        harness: str,
        version: str,
        surface: str,
        owner_ref: str,
        session_ref: str | None = None,
        now=None,
    ):
        """Fence all launches/resumes, also across process and namespace crashes."""
        boundary = policy.cutoff(now).timestamp()
        with self._index() as con:
            row = self._row(con, store_id)
            if (
                row["status"] != "owned"
                or (row["recovered"] and row["session_ref"] is None)
                or row["created_at"] <= boundary
            ):
                raise StoreRefusal("session_retired")
            with self._locked(row) as lease:
                row = self._row(con, store_id)
                if (
                    row["status"] != "owned"
                    or (row["recovered"] and row["session_ref"] is None)
                    or row["created_at"] <= boundary
                ):
                    raise StoreRefusal("session_retired")
                if (
                    row["harness"],
                    row["version"],
                    row["surface"],
                    row["owner_ref"],
                    row["session_ref"],
                ) != (harness, version, surface, owner_ref, session_ref):
                    raise StoreRefusal("session_identity_mismatch")
                if session_ref is None:
                    if row["launched"]:
                        raise StoreRefusal("unbound_launch_already_used")
                    con.execute(
                        "UPDATE stores SET launched=1 WHERE store_id=?", (store_id,)
                    )
                    con.commit()
                yield lease

    def bind(
        self,
        lease: Lease,
        session_ref: str,
        native_path: Path,
        *,
        created_at: datetime,
        now=None,
    ) -> None:
        """Bind the exact native reference reported by the fresh launch."""
        if (
            not isinstance(session_ref, str)
            or not session_ref
            or len(session_ref) > 512
        ):
            raise StoreRefusal("invalid_session_ref")
        policy.cutoff(created_at)  # Reject a naive native creation clock.
        now = policy.utcnow() if now is None else now
        policy.cutoff(now)
        with self._index() as con:
            row = self._row(con, lease.store_id)
            if _identity(os.fstat(lease.fd)) != (row["device"], row["inode"]):
                raise StoreRefusal("changed_store_identity")
            if (
                not math.floor(row["allocated_at"])
                <= created_at.timestamp()
                <= math.ceil(now.timestamp())
            ):
                raise StoreRefusal("invalid_creation_evidence")
            relative = _native_path(lease, row["harness"], session_ref, native_path)
            if row["harness"] == "vibe":
                _walk(lease.fd, _mount(lease.fd), [_MAX_ENTRIES], 0, remove=False)
                if _recovery_artifact(lease, "vibe") != native_path:
                    raise StoreRefusal("session_identity_mismatch")
            if row["version"] in _LAYOUT_PROOF_BUILDS.get(row["harness"], ()):
                actual_ref, birth = _metadata(
                    lease, native_path, row["harness"], row["version"]
                )
                if (
                    actual_ref != session_ref
                    or abs(birth - created_at.timestamp()) >= 1
                ):
                    raise StoreRefusal("unverified_native_layout")
                # Preserve native precision, never a later caller approximation.
                created_at = datetime.fromtimestamp(birth, created_at.tzinfo)
                if (
                    not math.floor(row["allocated_at"])
                    <= birth
                    <= math.ceil(now.timestamp())
                ):
                    raise StoreRefusal("invalid_creation_evidence")
            if row["harness"] == "opencode":
                _walk(lease.fd, _mount(lease.fd), [_MAX_ENTRIES], 0, remove=False)
                _opencode_family(lease, session_ref)
            changed = con.execute(
                "UPDATE stores SET session_ref=?,native_path=?,created_at=?,retry_at=? "
                "WHERE store_id=? AND status='owned' AND launched=1 AND recovered=0 AND "
                "(session_ref IS NULL OR (session_ref=? AND native_path=? AND created_at=?))",
                (
                    session_ref,
                    relative,
                    created_at.timestamp(),
                    created_at.timestamp() + policy.MAX_AGE.total_seconds(),
                    lease.store_id,
                    session_ref,
                    relative,
                    created_at.timestamp(),
                ),
            ).rowcount
            if changed != 1:
                raise StoreRefusal("session_identity_mismatch")
            con.commit()

    def _fence(self, engine, row, *, now, dry_run: bool) -> str | None:
        """Check every engine reference; retire only the exact current binding."""
        harness, ref, owner, surface = (
            row[k] for k in ("harness", "session_ref", "owner_ref", "surface")
        )
        recovered = dict(row).get("recovered", 0)
        orphaned = dict(row).get("orphaned", 0)
        if orphaned and (
            row["status"] != "retiring" or surface not in {"conversation", "agent"}
        ):
            return "invalid_orphan_provenance"
        if (not ref or not row["native_path"]) and not recovered:
            return "missing_native_reference"
        # A conflicting reference is ambiguous even if its owner is currently
        # idle: it may be a separate store with a colliding native identifier.
        chats = engine.execute(
            _CHAT_REFERENCES, (harness, ref, ref, ref, ref, harness)
        ).fetchall()
        if chats and (
            surface != "conversation" or len(chats) != 1 or chats[0][0] != owner
        ):
            return "conflicting_conversation_reference"
        agents = engine.execute(
            _AGENT_REFERENCES,
            (harness, ref),
        ).fetchall()
        if surface != "agent" and agents:
            return "conflicting_agent_reference"
        if surface == "agent":
            # Include registered continuations whose session_ref has not yet
            # been reported, and every descendant of the original run.
            try:
                numeric_owner, separator, identity = owner.partition(":")
                root_id = int(numeric_owner)
                if (
                    not 0 < root_id <= 2**63 - 1
                    or str(root_id) != numeric_owner
                    or (separator and not re.fullmatch(r"[0-9a-f]{64}", identity))
                ):
                    return "invalid_agent_owner"
            except ValueError:
                return "invalid_agent_owner"
            chain = _AGENT_FAMILY
            root = engine.execute(
                "SELECT a.harness,a.session_ref,a.continues_run_id,r.kind,r.created_at,r.owner_shell_id,r.registration_key "
                "FROM run_agents a LEFT JOIN runs r USING(run_id) WHERE a.run_id=?",
                (root_id,),
            ).fetchone()
            matching_root = (
                root is not None
                and root[3] == "agent"
                and root[0] == harness
                and root[2] is None
                and (
                    not separator
                    or (root[6] and agent_owner_ref(root_id, root[5], root[6]) == owner)
                )
                and (root[1] == ref or (recovered and root[1] is None))
            )
            if orphaned or not matching_root:
                # A rolled back AUTOINCREMENT may reissue the owner ID. A
                # later positively distinct run or agent family is equivalent
                # to absence for this old bound store, never for its new data.
                reason = (
                    "reused_agent_owner"
                    if orphaned and root is not None
                    else "missing_agent_provenance"
                )
                if agents:
                    return "conflicting_agent_reference" if root is None else reason
                if not _positive_binding(row, now):
                    return reason
                if _unverified_chat_reference(engine, None, ref):
                    return "unverified_conversation_reference"
                if _distinct_replacement(engine, row, root_id, now):
                    return "orphan_ready"
                return reason
            if engine.execute(
                "SELECT COALESCE(julianday(?)>julianday(?, 'unixepoch'),1)",
                (root[4], row["allocated_at"]),
            ).fetchone()[0]:
                return "reused_agent_owner"
            if engine.execute(
                chain
                + "SELECT 1 FROM run_agents a INDEXED BY idx_native_retention_agent_ref WHERE a.harness=? AND a.session_ref=? AND a.run_id NOT IN family LIMIT 1",
                (root_id, harness, ref),
            ).fetchone():
                return "conflicting_agent_reference"
            if engine.execute(
                chain
                + "SELECT 1 FROM family f CROSS JOIN run_agents a ON a.run_id=f.id WHERE a.session_ref IS NOT NULL AND (a.harness<>? OR a.session_ref IS NOT ?) LIMIT 1",
                (root_id, harness, ref),
            ).fetchone():
                return "changed_agent_reference"
            if engine.execute(
                chain
                + "SELECT 1 FROM family f CROSS JOIN runs r ON r.run_id=f.id WHERE r.state IN ('registered','running') LIMIT 1",
                (root_id,),
            ).fetchone():
                return "live_agent_run"
        if surface == "conversation":
            if (
                orphaned
                and engine.execute(
                    "SELECT 1 FROM conversations WHERE conversation_id=?", (owner,)
                ).fetchone()
            ):
                return "reused_conversation_owner"
            if not chats and recovered:
                # No reference was reported before the initial launch died.
                # The minted owner must still exist and be quiescent. A
                # different current pointer stays untouched.
                chat = engine.execute(
                    "SELECT conversation_id,harness_session_ref,"
                    + policy.quiescent_sql("c.conversation_id", native_indexes=True)
                    + ",c.created_at FROM conversations c WHERE conversation_id=? AND harness=?",
                    (owner, harness),
                ).fetchone()
                if chat is None:
                    return "missing_conversation_provenance"
                if not chat[2]:
                    return "live_conversation_run"
                if engine.execute(
                    "SELECT COALESCE(julianday(?)>julianday(?, 'unixepoch'),1)",
                    (chat[3], row["allocated_at"]),
                ).fetchone()[0]:
                    return "reused_conversation_owner"
                return None
            if not chats:
                # A rolled back engine may predate the mint. Absence is
                # sufficient only together with the independent bound store
                # and the full reference/liveness fence under its lease.
                if engine.execute(
                    "SELECT 1 FROM conversations WHERE conversation_id=?", (owner,)
                ).fetchone():
                    return "missing_conversation_provenance"
                if not re.fullmatch(r"cv_[0-9a-f]{32}", owner) or not _positive_binding(
                    row, now
                ):
                    return "missing_conversation_provenance"
                if _unverified_chat_reference(engine, owner, ref):
                    return "unverified_conversation_reference"
                return "orphan_ready"
            if not chats[0][2]:
                return "live_conversation_run"
            if engine.execute(
                "SELECT COALESCE(julianday(created_at)>julianday(?, 'unixepoch'),1) FROM conversations WHERE conversation_id=?",
                (row["allocated_at"], owner),
            ).fetchone()[0]:
                return "reused_conversation_owner"
            if chats[0][1] == ref:
                if not dry_run and not policy.retire_native_session_in_transaction(
                    engine, owner, ref, now=now, native_indexes=True
                ):
                    return "lost_retirement_fence"
            elif (
                not recovered
                and not engine.execute(
                    "SELECT 1 FROM conversation_retired_sessions WHERE conversation_id=? AND session_ref=?",
                    (owner, ref),
                ).fetchone()
            ):
                return "missing_retired_reference"
        return None

    def _recover(self, index, row, lease, *, now, dry_run):
        path = _recovery_artifact(lease, row["harness"])
        ref = relative = None
        birth = row["allocated_at"]
        if path is not None:
            if not row["launched"]:
                raise StoreRefusal("unleased_native_artifact")
            ref, birth = _metadata(lease, path, row["harness"], row["version"])
            relative = _native_path(lease, row["harness"], ref, path)
            if (
                not math.floor(row["allocated_at"])
                <= birth
                <= math.ceil(now.timestamp())
            ):
                raise StoreRefusal("invalid_creation_evidence")
            if row["harness"] == "opencode":
                _opencode_family(lease, ref)
        if not dry_run:
            index.execute(
                "UPDATE stores SET recovered=1,session_ref=?,native_path=?,created_at=?,retry_at=?,deferral=NULL,deferral_attempts=0 "
                "WHERE store_id=? AND recovered=0 AND session_ref IS NULL",
                (
                    ref,
                    relative,
                    birth,
                    birth + policy.MAX_AGE.total_seconds(),
                    row["store_id"],
                ),
            )
            index.commit()
        return dict(row) | {
            "recovered": 1,
            "session_ref": ref,
            "native_path": relative,
            "created_at": birth,
        }

    def _budgeted_fence(self, engine, row, *, now, dry_run):
        deadline = time.monotonic() + _LEDGER_QUERY_SECONDS
        engine.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        try:
            return self._fence(engine, row, now=now, dry_run=dry_run)
        finally:
            engine.set_progress_handler(None, 0)

    def _process(self, engine, index, row, *, now, dry_run: bool) -> str:
        row = self._row(index, row["store_id"])
        if row["status"] == "removed":
            return "removed"
        with self._locked(row) as lease:
            row = self._row(index, row["store_id"])
            if row["status"] == "removed":
                return "removed"
            # Stream the whole tree once before retirement, with bounded
            # depth/memory and no engine write transaction. Subsequent batches
            # validate each remaining entry again before unlinking it.
            mount = _mount(lease.fd)
            if row["status"] == "owned":
                if row["harness"] == "vibe" and row["session_ref"]:
                    self.verify_binding(
                        lease,
                        Binding(
                            row["store_id"], row["version"], row["session_ref"],
                            row["native_path"], row["created_at"], row["status"],
                        ),
                        "vibe",
                    )
                else:
                    _walk(lease.fd, mount, [_MAX_ENTRIES], 0, remove=False)
            if not row["session_ref"] and not dict(row).get("recovered", 0):
                row = self._recover(index, row, lease, now=now, dry_run=dry_run)
            try:
                if not math.isfinite(row["created_at"]) or not math.isfinite(
                    row["allocated_at"]
                ):
                    return "invalid_creation_evidence"
            except TypeError:
                return "invalid_creation_evidence"
            if row["created_at"] > policy.cutoff(now).timestamp():
                return "fresh_recovered"
            if index.execute(
                "SELECT 1 FROM stores WHERE harness=? AND session_ref=? AND store_id<>? LIMIT 1",
                (row["harness"], row["session_ref"], row["store_id"]),
            ).fetchone():
                return "conflicting_store_reference"
            if (
                row["harness"] == "opencode"
                and row["status"] == "owned"
                and row["session_ref"]
            ):
                _opencode_family(lease, row["session_ref"])
            # Exact reference probes require migration 0307. Retain the query
            # budget for large matching families and defer on missing indexes.
            try:
                if dry_run:
                    reason = self._budgeted_fence(engine, row, now=now, dry_run=True)
                    return "ready" if reason in {None, "orphan_ready"} else reason
                with db_driver.write_transaction(
                    engine, "native.retention", max_wait_seconds=1
                ):
                    # Start the query budget only after acquiring the writer.
                    reason = self._budgeted_fence(engine, row, now=now, dry_run=False)
                    if reason and reason != "orphan_ready":
                        return reason
            except sqlite3.OperationalError as exc:
                if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
                    return "ledger_query_budget"
                raise
            if row["surface"] == "conversation" and reason != "orphan_ready":
                from conversation_broker import notify_commit

                notify_commit()
            index.execute(
                "UPDATE stores SET status='retiring',orphaned=MAX(orphaned,?) WHERE store_id=?",
                (int(reason == "orphan_ready"), row["store_id"]),
            )
            index.commit()
            # A crash during removal leaves a durable tombstone and the same
            # locked directory identity; retry removes only remaining entries.
            try:
                _walk(lease.fd, mount, [_MAX_ENTRIES], 0, remove=True)
            except _BatchComplete:
                os.fsync(lease.fd)
                index.execute(
                    "UPDATE stores SET retry_at=?,deferral=NULL,deferral_attempts=0 WHERE store_id=?",
                    (now.timestamp() + policy.SWEEP_SECONDS, row["store_id"]),
                )
                index.commit()
                return "progress"
            os.fsync(lease.fd)
            index.execute(
                "UPDATE stores SET status='removed',deferral=NULL,deferral_attempts=0 WHERE store_id=?",
                (row["store_id"],),
            )
            index.commit()
            return "removed"

    def sweep(
        self, engine, *, now=None, dry_run=False, limit=policy.BATCH_SIZE
    ) -> dict[str, int]:
        """One indexed bounded batch. Dry-run counts the same eligible batch."""
        if not 1 <= limit <= policy.BATCH_SIZE:
            raise ValueError("invalid native retention batch size")
        now = policy.utcnow() if now is None else now
        boundary = policy.cutoff(now).timestamp()
        counts = Counter()
        try:
            with self._index(read_only=dry_run) as index:
                version = index.execute("PRAGMA user_version").fetchone()[0]
                if _foreign_instance(index, self.state.instance_id, version):
                    # One diagnostic per mixed index. Foreign rows are never
                    # mutated and cannot occupy all local work slots.
                    counts["unowned_store"] += 1
                    counts["deferred"] += 1
                if dry_run:
                    counts["total_due"] = index.execute(
                        "SELECT COUNT(*) FROM stores WHERE status<>'removed' AND instance_id=? AND created_at<=?",
                        (self.state.instance_id, boundary),
                    ).fetchone()[0]
                    rows = index.execute(
                        "SELECT * FROM stores WHERE status<>'removed' AND instance_id=? AND created_at<=? ORDER BY created_at LIMIT ?",
                        (self.state.instance_id, boundary, limit),
                    ).fetchall()
                else:
                    rows = _due_batch(
                        index, self.state.instance_id, now.timestamp(), boundary, limit
                    )
                for row in rows:
                    counts["due"] += 1
                    try:
                        result = self._process(
                            engine, index, row, now=now, dry_run=dry_run
                        )
                    except StoreRefusal as exc:
                        result = str(exc)
                    except (OSError, sqlite3.Error):
                        result = "store_io_or_database_busy"
                    counts[result] += 1
                    if result not in {
                        "ready",
                        "removed",
                        "progress",
                        "fresh_recovered",
                    }:
                        counts["deferred"] += 1
                        if not dry_run and row["instance_id"] == self.state.instance_id:
                            attempts, delay = _retry_delay(result, row)
                            index.execute(
                                "UPDATE stores SET retry_at=?,deferral=?,deferral_attempts=? WHERE store_id=? AND status<>'removed'",
                                (
                                    now.timestamp() + delay,
                                    result,
                                    attempts,
                                    row["store_id"],
                                ),
                            )
                            index.commit()
        except FileNotFoundError:
            pass  # No isolated stores have been allocated on this instance.
        except StoreRefusal as exc:
            counts["index_unavailable"] += 1
            if str(exc) in {"index_lock_busy", "missing_index_with_stores"}:
                counts[str(exc)] += 1
        except (OSError, sqlite3.Error):
            counts["index_unavailable"] += 1
        return dict(counts)


def legacy_deferrals(
    engine, stores: NativeStores | None, *, now: datetime | None = None
) -> dict[str, int]:
    """Read-only metadata audit; no native paths, IDs or transcript contents.

    Count retired chat bindings and due agent references lacking an allocation.
    These are evidence rows, not a count of physical files or unique sessions.
    The worker calls this at a much lower cadence than its indexed sweep.
    """
    boundary = policy.cutoff_stamp(now)
    counts = Counter()
    with _optional_index(stores) as index:
        if isinstance(index, str):
            return {"legacy_audit_index_unavailable": 1, index: 1}
        for chat, harness, _worktree, ref, _retired in policy.retired_sessions(engine):
            if not _registered(index, harness, ref, "conversation", chat):
                counts[
                    f"{harness if harness in VERSIONS else 'unknown'}_conversation_missing_provenance"
                ] += 1
        for run, harness, ref, shell, key in engine.execute(
            "SELECT a.run_id,a.harness,a.session_ref,r.owner_shell_id,r.registration_key FROM run_agents a JOIN runs r USING(run_id) "
            "WHERE a.session_ref IS NOT NULL AND a.continues_run_id IS NULL AND "
            "julianday(COALESCE(r.started_at,r.created_at))<=julianday(?)",
            (boundary,),
        ):
            if not (
                _registered(index, harness, ref, "agent", str(run))
                or (key and _registered(index, harness, ref, "agent", agent_owner_ref(run, shell, key)))
            ):
                counts[
                    f"{harness if harness in VERSIONS else 'unknown'}_agent_missing_provenance"
                ] += 1
    return dict(counts)


@contextmanager
def _optional_index(stores):
    from contextlib import ExitStack

    with ExitStack() as stack:
        index = None
        if stores is not None:
            try:
                index = stack.enter_context(stores._index(read_only=True))
            except FileNotFoundError:
                pass
            except StoreRefusal as exc:
                index = (
                    str(exc)
                    if str(exc) in {"index_lock_busy", "missing_index_with_stores"}
                    else "index_unavailable"
                )
            except (OSError, sqlite3.Error):
                index = "index_unavailable"
        yield index


def _registered(index, harness, ref, surface, owner) -> bool:
    return (
        index is not None
        and index.execute(
            "SELECT 1 FROM stores WHERE harness=? AND session_ref=? AND surface=? AND owner_ref=? LIMIT 1",
            (harness, ref, surface, owner),
        ).fetchone()
        is not None
    )
