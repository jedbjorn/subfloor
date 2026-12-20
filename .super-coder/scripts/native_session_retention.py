"""Retention of exclusively allocated native session stores.

A native reference in the engine ledger identifies a session, but cannot prove
which filesystem (host/container), native home, or index owns its bytes. This
module only removes a freshly allocated, instance-private store for one session
family, including its descendants, indexes, archives and sidecars. It never
opens a harness's shared home or edits its database.

Launch owners must route all of a family's native persistence into that store
and hold its lease for every writer (including lingering children). See the
runtime runbook for the provenance contract and legacy deferrals.
"""

from __future__ import annotations

import fcntl
import os
import re
import sqlite3
import stat
import time
import uuid
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import conversation_retention as policy
import db_driver
import instance_state

# Exact builds checked by the shipped harness adapters. Unknown builds must
# establish their storage and launch contract before a store is disposable.
VERSIONS = {
    "claude": frozenset({"2.1.322", "2.1.352"}),
    "codex": frozenset({"0.155.1"}),
    "kimi": frozenset({"0.33.0", "2.5.3"}),
    "vibe": frozenset({"2.22.0"}),
    "opencode": frozenset({"1.18.9"}),
}
SURFACES = frozenset({"conversation", "agent", "terminal", "headless"})
_STORE_ID = re.compile(r"[0-9a-f]{32}")
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_MAX_ENTRIES = 4096
_MAX_DEPTH = 32
_RETRY_SECONDS = 3600
_LEDGER_QUERY_SECONDS = 0.25


class StoreRefusal(ValueError):
    """A content-free reason why ownership, identity or liveness is ambiguous."""


@dataclass(frozen=True)
class Lease:
    store_id: str
    path: Path
    fd: int

    # Pass fd in Popen(pass_fds=(lease.fd,)) if the child can outlive its
    # supervisor. Closing this descriptor never unlocks an inherited copy.


@contextmanager
def _directory(path: Path):
    """Open every component without following links, including ancestors."""
    if not path.is_absolute() or ".." in path.parts:
        raise StoreRefusal("unsafe_path")
    fd = os.open("/", _DIR)
    try:
        for part in path.parts[1:]:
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


def _mount(fd: int) -> str:
    # st_dev alone misses bind mounts of the same filesystem. Linux exposes
    # the actual mount of an opened descriptor. Fail closed elsewhere.
    with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as stream:
        for line in stream:
            if line.startswith("mnt_id:"):
                return line.split()[1]
    raise StoreRefusal("mount_identity_unavailable")


def _walk(fd: int, mount: str, budget: list[int], depth: int, *, remove: bool) -> None:
    if depth > _MAX_DEPTH:
        raise StoreRefusal("store_too_large")
    with os.scandir(fd) as entries:
        for entry in entries:
            budget[0] -= 1
            if budget[0] < 0:
                raise StoreRefusal("store_too_large")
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
                child = os.open(entry.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=fd)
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


def _native_path(lease: Lease, harness: str, ref: str, path: Path) -> str:
    """Verify the observed primary native artifact is inside the minted home.

    The producer supplies the path from the launch, not from a cwd search.
    The family can subsequently move between native archives or add children
    because the entire dedicated store has the same lifetime and lease.
    """
    try:
        rel = path.relative_to(lease.path)
    except ValueError:
        raise StoreRefusal("native_path_outside_store") from None
    parts = rel.parts
    if not parts or ".." in parts or not re.fullmatch(r"[A-Za-z0-9_-]+", ref):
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
        valid = parts == ("logs", "session", ref, "meta.json")
    else:  # OpenCode private XDG_DATA_HOME, one family in its own database.
        valid = parts == ("opencode", "opencode.db")
    if not valid:
        raise StoreRefusal("unknown_native_layout")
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
        fd = os.open(parts[-1], os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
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


def _opencode_family(lease: Lease, ref: str) -> None:
    """Check the private native DB contains exactly the bound session family."""
    parent = os.open("opencode", _DIR, dir_fd=lease.fd)
    try:
        # A read-only native DB connection can see committed WAL frames. No
        # direct row deletion, checkpoint or shared-store database mutation.
        path = Path(f"/proc/self/fd/{parent}/opencode.db")
        with closing(
            sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
        ) as con:
            rows = con.execute(
                "SELECT id,parent_id FROM session LIMIT ?", (_MAX_ENTRIES + 1,)
            ).fetchall()
        if len(rows) > _MAX_ENTRIES:
            raise StoreRefusal("store_too_large")
        children = {}
        roots = []
        for session, ancestor in rows:
            if ancestor is None:
                roots.append(session)
            else:
                children.setdefault(ancestor, []).append(session)
        if roots != [ref]:
            raise StoreRefusal("conflicting_opencode_family")
        pending = [ref]
        visited = set()
        while pending:
            current = pending.pop()
            if current in visited:
                raise StoreRefusal("conflicting_opencode_family")
            visited.add(current)
            pending.extend(children.get(current, ()))
        if len(visited) != len(rows):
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
    status TEXT NOT NULL DEFAULT 'owned' CHECK(status IN ('owned','retiring','removed')),
    retry_at REAL NOT NULL DEFAULT 0,
    deferral TEXT
);
CREATE INDEX IF NOT EXISTS stores_due ON stores(retry_at,created_at)
    WHERE status<>'removed';
CREATE INDEX IF NOT EXISTS stores_age ON stores(created_at) WHERE status<>'removed';
CREATE INDEX IF NOT EXISTS stores_reference ON stores(harness,session_ref);
PRAGMA user_version=1;
"""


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
            with _directory(self.root) as root:
                _private(root)
                created_index = False
                if create:
                    try:
                        fd = os.open(
                            self.index.name,
                            os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                            0o600,
                            dir_fd=root,
                        )
                        os.close(fd)
                        created_index = True
                    except FileExistsError:
                        pass
                # The private directory is created exclusively for this
                # module. Refuse replaced, linked or foreign index files.
                for name in (
                    self.index.name,
                    self.index.name + "-journal",
                    self.index.name + "-wal",
                    self.index.name + "-shm",
                ):
                    try:
                        info = os.stat(name, dir_fd=root, follow_symlinks=False)
                    except FileNotFoundError:
                        if name == self.index.name:
                            raise
                        continue
                    if (
                        not stat.S_ISREG(info.st_mode)
                        or info.st_nlink != 1
                        or info.st_uid != os.geteuid()
                        or info.st_mode & 0o077
                    ):
                        raise StoreRefusal("unsafe_index")
                with closing(
                    sqlite3.connect(
                        Path(f"/proc/self/fd/{root}/{self.index.name}").as_uri()
                        + ("?mode=ro" if read_only else "?mode=rw"),
                        uri=True,
                        timeout=1,
                    )
                ) as con:
                    con.row_factory = sqlite3.Row
                    if created_index:
                        con.executescript(_SCHEMA)
                    if con.execute("PRAGMA user_version").fetchone()[0] != 1:
                        raise StoreRefusal("unknown_index_version")
                    yield con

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
            if row["status"] != "owned" or row["created_at"] <= boundary:
                raise StoreRefusal("session_retired")
            with self._locked(row) as lease:
                row = self._row(con, store_id)
                if row["status"] != "owned" or row["created_at"] <= boundary:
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
            if not row["allocated_at"] <= created_at.timestamp() <= now.timestamp():
                raise StoreRefusal("invalid_creation_evidence")
            relative = _native_path(lease, row["harness"], session_ref, native_path)
            if row["harness"] == "opencode":
                _walk(lease.fd, _mount(lease.fd), [_MAX_ENTRIES], 0, remove=False)
                _opencode_family(lease, session_ref)
            changed = con.execute(
                "UPDATE stores SET session_ref=?,native_path=?,created_at=?,retry_at=? "
                "WHERE store_id=? AND status='owned' AND launched=1 AND "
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
        if not ref or not row["native_path"]:
            return "missing_native_reference"
        # A conflicting reference is ambiguous even if its owner is currently
        # idle: it may be a separate store with a colliding native identifier.
        chats = engine.execute(
            "SELECT c.conversation_id,c.harness_session_ref,"
            + policy.quiescent_sql("c.conversation_id")
            + " AS quiet "
            "FROM conversations c WHERE c.harness=? AND (c.harness_session_ref=? OR EXISTS ("
            "SELECT 1 FROM conversation_retired_sessions t WHERE t.conversation_id=c.conversation_id AND t.session_ref=?) OR EXISTS ("
            "SELECT 1 FROM conversation_runs r WHERE r.conversation_id=c.conversation_id AND "
            "(r.harness_session_before=? OR r.harness_session_after=?))) LIMIT 2",
            (harness, ref, ref, ref, ref),
        ).fetchall()
        if chats and (
            surface != "conversation" or len(chats) != 1 or chats[0][0] != owner
        ):
            return "conflicting_conversation_reference"
        agents = engine.execute(
            "SELECT a.run_id FROM run_agents a WHERE a.harness=? AND a.session_ref=? LIMIT 2",
            (harness, ref),
        ).fetchall()
        if surface != "agent" and agents:
            return "conflicting_agent_reference"
        if surface == "agent":
            # Include registered continuations whose session_ref has not yet
            # been reported, and every descendant of the original run.
            try:
                root_id = int(owner)
            except ValueError:
                return "invalid_agent_owner"
            chain = "WITH RECURSIVE family(id) AS (SELECT ? UNION SELECT a.run_id FROM run_agents a JOIN family f ON a.continues_run_id=f.id) "
            root = engine.execute(
                "SELECT harness,session_ref,continues_run_id FROM run_agents WHERE run_id=?",
                (root_id,),
            ).fetchone()
            if root is None or tuple(root) != (harness, ref, None):
                return "missing_agent_provenance"
            if engine.execute(
                chain
                + "SELECT 1 FROM run_agents a WHERE a.harness=? AND a.session_ref=? AND a.run_id NOT IN family LIMIT 1",
                (root_id, harness, ref),
            ).fetchone():
                return "conflicting_agent_reference"
            if engine.execute(
                chain
                + "SELECT 1 FROM run_agents a JOIN family f ON a.run_id=f.id WHERE a.session_ref IS NOT NULL AND (a.harness<>? OR a.session_ref<>?) LIMIT 1",
                (root_id, harness, ref),
            ).fetchone():
                return "changed_agent_reference"
            if engine.execute(
                chain
                + "SELECT 1 FROM runs r JOIN family f ON r.run_id=f.id WHERE r.state IN ('registered','running') LIMIT 1",
                (root_id,),
            ).fetchone():
                return "live_agent_run"
        if surface == "conversation":
            if not chats:
                return "missing_conversation_provenance"
            if not chats[0][2]:
                return "live_conversation_run"
            if chats[0][1] == ref:
                if not dry_run and not policy.retire_native_session_in_transaction(
                    engine, owner, ref, now=now
                ):
                    return "lost_retirement_fence"
            elif not engine.execute(
                "SELECT 1 FROM conversation_retired_sessions WHERE conversation_id=? AND session_ref=?",
                (owner, ref),
            ).fetchone():
                return "missing_retired_reference"
        return None

    def _process(self, engine, index, row, *, now, dry_run: bool) -> str:
        row = self._row(index, row["store_id"])
        if row["status"] == "removed":
            return "removed"
        if index.execute(
            "SELECT 1 FROM stores WHERE harness=? AND session_ref=? AND store_id<>? LIMIT 1",
            (row["harness"], row["session_ref"], row["store_id"]),
        ).fetchone():
            return "conflicting_store_reference"
        with self._locked(row) as lease:
            row = self._row(index, row["store_id"])
            if row["status"] == "removed":
                return "removed"
            # Validate the whole bounded tree before retiring anything. The
            # lock protects it from every launch using this provenance contract.
            mount = _mount(lease.fd)
            _walk(lease.fd, mount, [_MAX_ENTRIES], 0, remove=False)
            if (
                row["harness"] == "opencode"
                and row["status"] == "owned"
                and row["session_ref"]
            ):
                _opencode_family(lease, row["session_ref"])
            # Old ledgers may lack native-reference lookup indexes. Bound
            # even a full metadata scan and defer rather than hold the writer.
            deadline = time.monotonic() + _LEDGER_QUERY_SECONDS
            engine.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            try:
                if dry_run:
                    return self._fence(engine, row, now=now, dry_run=True) or "ready"
                with db_driver.write_transaction(
                    engine, "native.retention", max_wait_seconds=1
                ):
                    reason = self._fence(engine, row, now=now, dry_run=False)
                    if reason:
                        return reason
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT:
                    return "ledger_query_budget"
                raise
            finally:
                engine.set_progress_handler(None, 0)
            if row["surface"] == "conversation":
                from conversation_broker import notify_commit

                notify_commit()
            index.execute(
                "UPDATE stores SET status='retiring' WHERE store_id=?",
                (row["store_id"],),
            )
            index.commit()
            # A crash during removal leaves a durable tombstone and the same
            # locked directory identity; retry removes only remaining entries.
            _walk(lease.fd, mount, [_MAX_ENTRIES], 0, remove=True)
            os.fsync(lease.fd)
            index.execute(
                "UPDATE stores SET status='removed',deferral=NULL WHERE store_id=?",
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
                if dry_run:
                    counts["total_due"] = index.execute(
                        "SELECT COUNT(*) FROM stores WHERE status<>'removed' AND created_at<=?",
                        (boundary,),
                    ).fetchone()[0]
                    rows = index.execute(
                        "SELECT * FROM stores WHERE status<>'removed' AND created_at<=? "
                        "ORDER BY created_at LIMIT ?",
                        (boundary, limit),
                    ).fetchall()
                else:
                    rows = index.execute(
                        "SELECT * FROM stores WHERE status<>'removed' AND retry_at<=? AND created_at<=? "
                        "ORDER BY retry_at,created_at LIMIT ?",
                        (now.timestamp(), boundary, limit),
                    ).fetchall()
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
                    if result not in {"ready", "removed"}:
                        counts["deferred"] += 1
                        if not dry_run:
                            index.execute(
                                "UPDATE stores SET retry_at=?,deferral=? WHERE store_id=?",
                                (
                                    now.timestamp() + _RETRY_SECONDS,
                                    result,
                                    row["store_id"],
                                ),
                            )
                            index.commit()
        except FileNotFoundError:
            pass  # No isolated stores have been allocated on this instance.
        except (OSError, sqlite3.Error, StoreRefusal):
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
        for chat, harness, _worktree, ref, _retired in policy.retired_sessions(engine):
            if not _registered(index, harness, ref, "conversation", chat):
                counts[
                    f"{harness if harness in VERSIONS else 'unknown'}_conversation_missing_provenance"
                ] += 1
        for run, harness, ref in engine.execute(
            "SELECT a.run_id,a.harness,a.session_ref FROM run_agents a JOIN runs r USING(run_id) "
            "WHERE a.session_ref IS NOT NULL AND a.continues_run_id IS NULL AND "
            "julianday(COALESCE(r.started_at,r.created_at))<=julianday(?)",
            (boundary,),
        ):
            if not _registered(index, harness, ref, "agent", str(run)):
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
            except (OSError, sqlite3.Error, StoreRefusal):
                pass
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
