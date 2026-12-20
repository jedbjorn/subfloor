"""Offline native retirement of newly observed Codex 0.178.0 job roots (#854).

The deletion lane requires an exclusive instance maintenance lease and an
operator-excluded shared home. It verifies a leaf in the committed native
spawn graph immediately before the official thread/delete RPC.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import selectors
import shutil
import signal
import sqlite3
import stat
import struct
import subprocess
import time
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

import conversation_retention as policy
import instance_state
import native_session_retention as native
import state_relocation
from runs import process_alive

VERSION = "0.178.0"
MAX_ENTRIES = 4096
MAX_HEADER = 1024 * 1024
MAX_SCAN_BYTES = 16 * MAX_HEADER
MAX_RECEIPT = 16384
MAX_RPC = 2 * 1024 * 1024
MAX_WAL_BYTES = 32 * 1024 * 1024
MAX_WAL_FRAMES = 8192
RPC_SECONDS = 30
CORE_DATABASES = (
    "state_5.sqlite",
    "logs_2.sqlite",
    "goals_1.sqlite",
    "memories_1.sqlite",
    "queue_1.sqlite",
)
OPTIONAL_DATABASES = ("memories_v2_1.sqlite", "thread_history_1.sqlite")
MAINTENANCE_FEATURES = (
    "local_thread_store_compression",
    "background_paginated_rollout_migration",
    "memories",
    "external_agent_memory_import",
    "remote_control",
    "remote_plugin",
    "plugins",
    "apps",
)
_REF = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)
_OWNER = re.compile(r"[1-9][0-9]*:[0-9a-f]{64}")


def require(condition, reason):
    if not condition:
        raise native.StoreRefusal(reason)


def identity(path, *, mutable=False):
    with native._directory(path.parent) as parent:
        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "unsafe_native_file")
    value = [info.st_dev, info.st_ino]
    return (
        value if mutable else value + [info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    )


def directory_identity(path):
    with native._directory(path) as fd:
        return list(native._identity(os.fstat(fd)))


def rollout_paths(root):
    """Bound the complete filename inventory; refuse symlinks and partial scans."""
    deadline = time.monotonic() + 2
    remaining = MAX_ENTRIES
    paths = []

    def visit(fd, path, depth):
        nonlocal remaining
        require(depth <= 8, "native_inventory_depth")
        with os.scandir(fd) as entries:
            for entry in entries:
                remaining -= 1
                require(
                    remaining >= 0 and time.monotonic() < deadline,
                    "native_inventory_budget",
                )
                require(not entry.is_symlink(), "unsafe_native_inventory")
                if entry.is_dir(follow_symlinks=False):
                    child = os.open(entry.name, native._DIR, dir_fd=fd)
                    try:
                        visit(child, path / entry.name, depth + 1)
                    finally:
                        os.close(child)
                elif entry.name.startswith("rollout-"):
                    require(
                        entry.is_file(follow_symlinks=False), "unsafe_native_inventory"
                    )
                    paths.append(path / entry.name)

    with native._directory(root) as parent:
        for name in ("sessions", "archived_sessions"):
            try:
                fd = os.open(name, native._DIR, dir_fd=parent)
            except FileNotFoundError:
                continue  # Normal before the first launch.
            try:
                visit(fd, root / name, 0)
            finally:
                os.close(fd)
    return paths


def header(path, budget=None):
    with native._directory(path.parent) as parent:
        fd = os.open(path.name, native._file_flags(read=True), dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            require(
                stat.S_ISREG(info.st_mode)
                and info.st_nlink == 1
                and info.st_uid == os.geteuid(),
                "unsafe_native_header",
            )
            line = stream.readline(MAX_HEADER + 1)
    require(
        0 < len(line) <= MAX_HEADER and line.endswith(b"\n"), "unverified_native_header"
    )
    if budget is not None:
        budget[0] -= len(line)
        require(budget[0] >= 0, "native_header_budget")
    record = json.loads(line)
    require(
        record.get("type") == "session_meta"
        and isinstance(record.get("payload"), dict),
        "unverified_native_header",
    )
    return record["payload"], hashlib.sha256(line).hexdigest()


def root_birth(path, ref, cwd):
    meta, digest = header(path)
    require(
        meta.get("id") == meta.get("session_id") == ref
        and meta.get("source") == "exec"
        and meta.get("originator") == "codex_exec"
        and meta.get("cli_version") == VERSION
        and meta.get("cwd") == str(cwd)
        and meta.get("thread_source") in (None, "user")
        and not any(
            meta.get(key)
            for key in (
                "forked_from_id",
                "parent_thread_id",
                "attached_thread",
                "history_base",
            )
        ),
        "unverified_original_native_birth",
    )
    birth = datetime.fromisoformat(meta["timestamp"])
    policy.cutoff(birth)  # insists on timezone-aware clocks
    return birth, digest


def storage_files(root):
    files = {name: identity(root / name, mutable=True) for name in CORE_DATABASES}
    for name in OPTIONAL_DATABASES:
        files[name] = (
            identity(root / name, mutable=True)
            if os.path.lexists(root / name)
            else None
        )
    return files


def process_storage(pid, binary, root):
    """Observe the direct native executable and every eagerly opened DB.

    No native DB contents are opened. Alternate SQLite/log routes defer.
    The lazy history DB is identified by its pinned local-store path.
    """
    proc = Path(f"/proc/{pid}")
    require(Path(os.readlink(proc / "exe")) == binary, "native_binary_mismatch")
    require(
        list(native._identity((proc / "exe").stat())) == identity(binary, mutable=True),
        "native_binary_mismatch",
    )
    expected = storage_files(root)
    observed = set()
    deadline = time.monotonic() + 0.25
    with os.scandir(proc / "fd") as entries:
        for count, entry in enumerate(entries):
            require(
                count < MAX_ENTRIES and time.monotonic() < deadline, "native_fd_budget"
            )
            try:
                path = Path(os.readlink(entry.path))
                if path.name in expected:
                    require(
                        path == root / path.name
                        and list(native._identity(os.stat(entry.path)))
                        == expected[path.name],
                        "native_sqlite_route_unverified",
                    )
                    observed.add(path.name)
            except FileNotFoundError:
                continue
    required = set(CORE_DATABASES)
    if expected["memories_v2_1.sqlite"] is not None:
        required.add("memories_v2_1.sqlite")
    require(required <= observed, "native_sqlite_route_unverified")
    return expected


@contextmanager
def receipt_directory(stores, *, create=False):
    with native._directory(stores.state.root) as parent:
        native._private(parent)
        if create:
            try:
                os.mkdir("codex-retirement-candidates", 0o700, dir_fd=parent)
                os.fsync(parent)
            except FileExistsError:
                pass
        fd = os.open("codex-retirement-candidates", native._DIR, dir_fd=parent)
        try:
            native._private(fd)
            yield fd
        finally:
            os.close(fd)


def receipt_name(owner):
    require(
        isinstance(owner, str) and _OWNER.fullmatch(owner),
        "invalid_registration_identity",
    )
    return owner.replace(":", "-") + ".json"


class LaunchWitness:
    """Best-effort observation, independent of the existing resume/lease contract."""

    def __init__(self, stores, owner, root, cwd, binary, database):
        self.stores, self.owner, self.root, self.cwd, self.binary = (
            stores,
            owner,
            root,
            cwd,
            binary,
        )
        receipt_name(owner)
        self.binary_identity = identity(binary)
        self.database = database
        self.database_identity = identity(database, mutable=True)
        self.root_identity = directory_identity(root)
        self.before = rollout_paths(root)
        self.started = datetime.now(UTC)
        self.observe_until = time.monotonic() + 10
        self.sqlite_identity = None

    @classmethod
    def begin(cls, launch, argv, owner, engine, *, cancelled=lambda: False):
        if (
            launch.harness != "codex"
            or launch.version != VERSION
            or launch.lease
            or launch.prior
            or not launch.stores
            or argv[1:2] != ["exec"]
            or "resume" in argv
            or not Path("/proc/self/fd").is_dir()
        ):
            return None
        try:
            import native_launch

            root, _ = native_launch._shared_locations("codex", launch.env, launch.cwd)
            binary = Path(
                shutil.which(argv[0], path=launch.env.get("PATH", "")) or ""
            ).resolve(strict=True)
            # A script/wrapper can launch a different executable. This narrow
            # lane recognizes only a direct native Linux binary.
            binary_identity = identity(binary)
            with os.fdopen(
                os.open(binary, native._file_flags(read=True)), "rb"
            ) as handle:
                info = os.fstat(handle.fileno())
                require(
                    stat.S_ISREG(info.st_mode)
                    and list(native._identity(info)) == binary_identity[:2]
                    and handle.read(4) == b"\x7fELF",
                    "native_binary_unverified",
                )
            require(
                native_launch.observed_version(
                    "codex", str(binary), launch.env, launch.cwd, cancelled=cancelled
                )
                == VERSION
                and identity(binary) == binary_identity,
                "native_binary_version_changed",
            )
            database = instance_state.active_database_path(
                engine, private_state=launch.stores.state
            )
            witness = cls(
                launch.stores,
                owner,
                root,
                launch.cwd.resolve(strict=True),
                binary,
                database,
            )
            require(witness.binary_identity == binary_identity, "native_binary_changed")
            return witness
        except (OSError, ValueError, RuntimeError):
            return None

    def observe(self, pid):
        if self.sqlite_identity is None and time.monotonic() < self.observe_until:
            try:
                self.sqlite_identity = process_storage(pid, self.binary, self.root)
            except (OSError, ValueError):
                pass

    def finish(self, receipt, reported, rc):
        """Publish bounded content-free provenance only after a successful exit."""
        try:
            require(
                rc == 0
                and self.sqlite_identity is not None
                and reported
                and _REF.fullmatch(reported),
                "unverified_native_launch",
            )
            require(
                receipt["session_ref"] == reported and receipt["native_path"],
                "unverified_native_launch",
            )
            path = Path(receipt["native_path"])
            require(
                path.is_relative_to(self.root / "sessions")
                and path.name.endswith(f"-{reported}.jsonl"),
                "unverified_native_path",
            )
            require(
                not any(reported in old.name for old in self.before),
                "preexisting_native_reference",
            )
            require(
                directory_identity(self.root) == self.root_identity
                and identity(self.binary) == self.binary_identity
                and identity(self.database, mutable=True) == self.database_identity
                and storage_files(self.root) == self.sqlite_identity,
                "native_storage_changed",
            )
            file_identity = identity(path)
            birth, digest = root_birth(path, reported, self.cwd)
            # Native UUIDv7 embeds its creation millisecond. A reused/imported
            # identifier cannot obtain a fresh launch witness from age alone.
            id_ms = int(reported.replace("-", "")[:12], 16)
            require(
                int(self.started.timestamp() * 1000)
                <= id_ms
                <= round(birth.timestamp() * 1000)
                and self.started <= birth <= datetime.now(UTC)
                and identity(path) == file_identity
                and birth == datetime.fromisoformat(receipt["created_at"]),
                "unverified_creation_clock",
            )
            body = {
                "instance": self.stores.state.instance_id,
                "owner": self.owner,
                "version": VERSION,
                "root": str(self.root),
                "root_identity": self.root_identity,
                "binary": str(self.binary),
                "binary_identity": self.binary_identity,
                "sqlite_identity": self.sqlite_identity,
                "database": str(self.database),
                "database_identity": self.database_identity,
                "cwd": str(self.cwd),
                "thread_id": reported,
                "path": str(path),
                "birth": birth.isoformat(),
                "header_sha256": digest,
                "file_identity": file_identity,
            }
            encoded = json.dumps(body, sort_keys=True).encode()
            require(len(encoded) <= MAX_RECEIPT, "receipt_budget")
            with receipt_directory(self.stores, create=True) as parent:
                with os.scandir(parent) as entries:
                    for count, _ in enumerate(entries, 1):
                        require(count < MAX_ENTRIES, "receipt_budget")
                fd = os.open(
                    receipt_name(self.owner),
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=parent,
                )
                with os.fdopen(fd, "wb") as stream:
                    stream.write(encoded)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.fsync(parent)
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RecursionError,
        ):
            return False
        return True


def load_receipt(stores, owner):
    with receipt_directory(stores) as parent:
        fd = os.open(receipt_name(owner), native._file_flags(read=True), dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            require(
                stat.S_ISREG(info.st_mode)
                and info.st_nlink == 1
                and info.st_uid == os.geteuid()
                and info.st_mode & 0o077 == 0,
                "unsafe_receipt",
            )
            data = stream.read(MAX_RECEIPT + 1)
    require(len(data) <= MAX_RECEIPT, "receipt_budget")
    proof = json.loads(data)
    require(
        proof["instance"] == stores.state.instance_id
        and proof["owner"] == owner
        and proof["version"] == VERSION,
        "registration_identity_changed",
    )
    return proof


def check_ledger(con, stores, run_id, now):
    row = con.execute(
        "SELECT r.*,a.harness,a.session_ref,a.continues_run_id,a.native_launch_json "
        "FROM runs r JOIN run_agents a USING(run_id) WHERE r.run_id=?",
        (run_id,),
    ).fetchone()
    require(
        row is not None
        and row["harness"] == "codex"
        and row["kind"] == "agent"
        and row["continues_run_id"] is None
        and row["state"] == "done",
        "original_successful_run_required",
    )
    owner = native.agent_owner_ref(
        run_id, row["owner_shell_id"], row["registration_key"]
    )
    proof = load_receipt(stores, owner)
    database = Path(con.execute("PRAGMA database_list").fetchone()[2])
    require(
        str(database) == proof["database"]
        and identity(database, mutable=True) == proof["database_identity"],
        "engine_database_changed",
    )
    ref = proof["thread_id"]
    native_receipt = json.loads(row["native_launch_json"])
    require(
        row["session_ref"] == ref
        and row["cwd"] == proof["cwd"]
        and native_receipt["mode"] == "shared"
        and native_receipt["owner_ref"] == str(run_id)
        and native_receipt["created_at"] == proof["birth"]
        and native_receipt["native_path"] == proof["path"]
        and native_receipt["version"] == VERSION,
        "ledger_native_identity_changed",
    )
    birth = datetime.fromisoformat(proof["birth"])
    registered = native._registration_timestamp(row["created_at"], now)
    require(
        registered is not None and registered <= birth.timestamp(),
        "registration_identity_changed",
    )
    require(
        birth <= policy.cutoff(now),
        "native_birth_before_cutoff_required",
    )
    require(
        not con.execute(
            "SELECT 1 FROM run_agents WHERE continues_run_id=? LIMIT 1", (run_id,)
        ).fetchone(),
        "continuation_family_requires_review",
    )
    require(
        [r[0] for r in con.execute(native._AGENT_REFERENCES, ("codex", ref))]
        == [run_id]
        and not con.execute(
            native._CHAT_REFERENCES, ("codex", ref, ref, ref, ref, "codex")
        ).fetchone()
        and not native._unverified_chat_reference(con, None, ref),
        "conflicting_native_reference",
    )
    for pid, ticks in (
        ("pid", "start_ticks"),
        ("supervisor_pid", "supervisor_start_ticks"),
    ):
        require(
            process_alive(row[pid], row[ticks], row["boot_id"]) is False,
            "run_liveness_unverified",
        )
    require(not stores.reference_bound("codex", ref), "conflicting_owned_store")
    return proof


def check_disk(proof, *, deleted=False):
    root, path = Path(proof["root"]), Path(proof["path"])
    ref = proof["thread_id"]
    require(
        directory_identity(root) == proof["root_identity"]
        and storage_files(root) == proof["sqlite_identity"]
        and identity(Path(proof["binary"])) == proof["binary_identity"],
        "native_storage_changed",
    )
    if deleted:
        require(not os.path.lexists(path), "native_rollout_remains")
    else:
        require(identity(path) == proof["file_identity"], "native_storage_changed")
        birth, digest = root_birth(path, ref, Path(proof["cwd"]))
        require(
            birth.isoformat() == proof["birth"] and digest == proof["header_sha256"],
            "native_birth_changed",
        )
    # Full bounded header check, including aliases with different filenames.
    # Compressed/malformed/unknown files defeat this narrow candidate lane.
    deadline = time.monotonic() + 5
    matches = []
    budget = [MAX_SCAN_BYTES]
    for other in rollout_paths(root):
        require(
            time.monotonic() < deadline and other.suffix == ".jsonl",
            "native_family_unverified",
        )
        meta, _ = header(other, budget)
        if other != path:
            require(
                ref not in json.dumps(meta.get("source"))
                and ref not in json.dumps(meta.get("history_base")),
                "native_family_conflict",
            )
        if meta.get("id") == ref or ref in other.name:
            matches.append(other)
        require(
            ref
            not in (
                meta.get("parent_thread_id"),
                meta.get("forked_from_id"),
                meta.get("session_id"),
            )
            or other == path,
            "native_family_conflict",
        )
    require(matches == ([] if deleted else [path]), "native_family_conflict")


# SQLite WAL and Unix WAL-index format (sqlite.org/fileformat2.html#walformat,
# sqlite.org/walformat.html). A reader may recover the SHM index. Its read marks,
# change counter and backfill bookkeeping can change without changing the view.
_WAL_VERSION = 3007000
_SHM_BLOCK = 32768


def sqlite_stamp(info, *, shm=False):
    require(
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_uid == os.geteuid(),
        "unsafe_native_file",
    )
    stamp = (info.st_dev, info.st_ino, info.st_size)
    return stamp if shm else (*stamp, info.st_mtime_ns, info.st_ctime_ns)


def sqlite_at(parent, name, *, shm=False):
    try:
        return sqlite_stamp(
            os.stat(name, dir_fd=parent, follow_symlinks=False), shm=shm
        )
    except FileNotFoundError:
        return None


@contextmanager
def sqlite_reader(parent, name, stamp, *, shm=False):
    fd = os.open(name, native._file_flags(read=True), dir_fd=parent)
    with os.fdopen(fd, "rb") as handle:
        require(
            sqlite_stamp(os.fstat(handle.fileno()), shm=shm) == stamp,
            "native_checkpoint_changed",
        )
        yield handle
        require(
            sqlite_stamp(os.fstat(handle.fileno()), shm=shm) == stamp,
            "native_checkpoint_changed",
        )


def wal_checksum(data, order, prior=(0, 0)):
    first, second = prior
    for left, right in struct.iter_unpack(order + "II", data):
        first = (first + left + second) & 0xFFFFFFFF
        second = (second + right + first) & 0xFFFFFFFF
    return first, second


def wal_header(wal, wal_size, page_size):
    reason = "native_checkpoint_unverified"
    header = wal.read(32)
    require(len(header) == 32, reason)
    magic, format_version, wal_page, _, _, _, check1, check2 = struct.unpack(
        ">8I", header
    )
    require(
        magic in (0x377F0682, 0x377F0683)
        and format_version == _WAL_VERSION
        and wal_page == page_size,
        reason,
    )
    order = ">" if magic == 0x377F0683 else "<"
    checksum = wal_checksum(header[:24], order)
    require(checksum == (check1, check2), reason)
    physical, remainder = divmod(wal_size - 32, 24 + page_size)
    require(remainder == 0 and physical <= MAX_WAL_FRAMES, reason)
    return header[16:24], order, checksum, physical


def wal_frame(wal, frame, page_size, order, checksum):
    page, commit_pages = struct.unpack_from(">II", frame)
    data = wal.read(page_size)
    require(page > 0 and len(data) == page_size, "native_checkpoint_unverified")
    checksum = wal_checksum(data, order, wal_checksum(frame[:8], order, checksum))
    require(
        checksum == struct.unpack_from(">II", frame, 16), "native_checkpoint_unverified"
    )
    return page, commit_pages, checksum


def validate_wal(wal, shm, wal_size, shm_size, page_size, deadline):
    """Verify the committed prefix and the index used by SQLite's reader.

    A valid previous-epoch tail may remain after a WAL reset. An incomplete
    frame, unknown salt in the committed prefix, or current-epoch tail refuses.
    No page content is retained or interpreted outside the checksum.
    """
    reason = "native_checkpoint_unverified"
    require(
        shm_size >= _SHM_BLOCK
        and shm_size % _SHM_BLOCK == 0
        and shm_size <= _SHM_BLOCK * 4,
        reason,
    )
    raw = shm.read(136)
    require(len(raw) == 136 and raw[:48] == raw[48:96], reason)
    version, padding, _, initialized, big_endian, index_page, frames, pages, *rest = (
        struct.unpack("=IIIBBHIIIIIIII", raw[:48])
    )
    require(
        version == _WAL_VERSION
        and padding == 0
        and initialized == 1
        and big_endian in (0, 1)
        and wal_checksum(raw[:40], "=") == tuple(rest[-2:])
        and struct.unpack_from("=I", raw, 96)[0] <= frames
        and struct.unpack_from("=I", raw, 128)[0] <= frames,
        reason,
    )
    require(index_page in (0, 1 if page_size == 65536 else page_size), reason)
    if wal_size == 0:
        require(frames == 0, reason)
        return (0,)
    salt, order, checksum, physical = wal_header(wal, wal_size, page_size)
    require(frames <= physical, reason)
    if frames:
        require(
            index_page != 0 and big_endian == (order == ">") and raw[32:40] == salt,
            reason,
        )
    frame_pages = []
    commit_pages = 0
    for index in range(physical):
        require(time.monotonic() < deadline, "native_checkpoint_budget")
        frame = wal.read(24)
        require(len(frame) == 24, reason)
        if index >= frames:
            require(frame[8:16] != salt, reason)
            wal.seek(page_size, os.SEEK_CUR)
            continue
        require(frame[8:16] == salt, reason)
        page, commit_pages, checksum = wal_frame(wal, frame, page_size, order, checksum)
        frame_pages.append(page)
    if frames:
        require(
            commit_pages == pages and pages > 0 and checksum == tuple(rest[:2]), reason
        )
    # The WAL-index page map and hash tables are not covered by the header
    # checksum. Validate the active map so a corrupt index cannot hide a page.
    shm.seek(0)
    position = 0
    block = 0
    while position < frames:
        require(time.monotonic() < deadline, "native_checkpoint_budget")
        data = shm.read(_SHM_BLOCK)
        require(len(data) == _SHM_BLOCK, reason)
        offset = 136 if block == 0 else 0
        count = min((16384 - offset) // 4, frames - position)
        expected = frame_pages[position : position + count]
        require(
            tuple(expected) == struct.unpack_from(f"={count}I", data, offset), reason
        )
        hashes = [0] * 8192
        for number, page in enumerate(expected, 1):
            if number % 128 == 0:
                require(time.monotonic() < deadline, "native_checkpoint_budget")
            slot = (page * 383) % 8192
            while hashes[slot]:
                slot = (slot + 1) % 8192
            hashes[slot] = number
        require(tuple(hashes) == struct.unpack_from("=8192H", data, 16384), reason)
        position += count
        block += 1
    return (frames, pages, checksum, salt)


def validate_checkpointed_wal(
    database, wal, database_size, wal_size, page_size, budget, deadline
):
    """Prove an auxiliary WAL without SHM contains no unapplied committed pages.

    This is a raw comparison on stopped storage, not a SQLite transaction or
    recovery operation. Require a complete current-epoch committed prefix and
    match the latest frame for every recorded page to the existing main DB.
    """
    if wal_size == 0:
        return (0,)
    reason = "native_checkpoint_unverified"
    salt, order, checksum, physical = wal_header(wal, wal_size, page_size)
    latest = {}
    stale_epoch = 0
    stale_salt = None
    epoch = int.from_bytes(salt[:4], "big")
    commit_pages = 0
    frames = 0
    for _ in range(physical):
        require(time.monotonic() < deadline, "native_checkpoint_budget")
        frame = wal.read(24)
        require(len(frame) == 24, reason)
        frame_salt = frame[8:16]
        if frame_salt != salt:
            # SQLite increments salt-1 on each reset and overwrites from the
            # beginning. A stale suffix must have earlier, nonincreasing epochs;
            # salt-2 alone changing is not evidence of an older epoch.
            distance = (epoch - int.from_bytes(frame_salt[:4], "big")) & 0xFFFFFFFF
            require(
                0 < distance < 0x80000000
                and frame_salt[4:] != salt[4:]
                and distance >= stale_epoch
                and (distance != stale_epoch or frame_salt == stale_salt),
                reason,
            )
            stale_epoch, stale_salt = distance, frame_salt
            wal.seek(page_size, os.SEEK_CUR)
            continue
        require(stale_epoch == 0, reason)
        offset = wal.tell()
        page, commit_pages, checksum = wal_frame(wal, frame, page_size, order, checksum)
        latest[page] = offset
        frames += 1
    # Without a WAL index, any incomplete transaction or page outside the
    # final DB size is deliberately uncertain. Do not recover or truncate it.
    require(
        frames > 0
        and commit_pages > 0
        and database_size == commit_pages * page_size
        and all(page <= commit_pages for page in latest),
        reason,
    )
    budget[0] -= len(latest) * page_size * 2
    require(budget[0] >= 0, "native_checkpoint_budget")
    for page, offset in latest.items():
        require(time.monotonic() < deadline, "native_checkpoint_budget")
        database.seek((page - 1) * page_size)
        wal.seek(offset)
        main_data = database.read(page_size)
        require(
            len(main_data) == page_size and main_data == wal.read(page_size),
            "native_checkpoint_page_mismatch",
        )
    return (frames, commit_pages, checksum, salt)


def native_db_snapshot(proof, name, budget, deadline, *, server_started=False):
    """Observe pinned main DB and a validated WAL state."""
    root = Path(proof["root"])
    with native._directory(root) as parent:
        require(
            list(native._identity(os.fstat(parent))) == proof["root_identity"],
            "native_storage_changed",
        )

        def stamps():
            require(
                sqlite_at(parent, name + "-journal") is None,
                "native_checkpoint_unverified",
            )
            return (
                sqlite_at(parent, name),
                sqlite_at(parent, name + "-wal"),
                sqlite_at(parent, name + "-shm", shm=True),
            )

        before = stamps()
        database, wal, shm = before
        expected = proof["sqlite_identity"][name]
        require(
            (list(database[:2]) if database is not None else None) == expected,
            "native_storage_changed",
        )
        # Only stopped, known auxiliary databases may have a lone WAL. State
        # graph reads always require a paired WAL and SHM or no sidecars.
        lone_wal = wal is not None and shm is None
        require(
            (wal is None) == (shm is None)
            or (
                lone_wal
                and not server_started
                and name != "state_5.sqlite"
                and name in (*CORE_DATABASES, *OPTIONAL_DATABASES)
            ),
            "native_checkpoint_unverified",
        )
        if database is None:
            require(wal is None, "native_checkpoint_unverified")
            return None
        require(time.monotonic() < deadline, "native_checkpoint_budget")
        with sqlite_reader(parent, name, database) as handle:
            header = handle.read(100)
        require(
            len(header) == 100 and header[:16] == b"SQLite format 3\x00",
            "native_checkpoint_unverified",
        )
        page_size = int.from_bytes(header[16:18], "big")
        page_size = 65536 if page_size == 1 else page_size
        require(
            512 <= page_size <= 65536
            and page_size & (page_size - 1) == 0
            and database[2] % page_size == 0
            and header[18:20] in (b"\x01\x01", b"\x02\x02"),
            "native_checkpoint_unverified",
        )
        wal_mode = header[18:20] == b"\x02\x02"
        commit = None
        if wal is not None:
            require(wal_mode, "native_checkpoint_unverified")
            budget[0] -= wal[2] + (shm[2] if shm is not None else 0)
            require(budget[0] >= 0, "native_checkpoint_budget")
            with sqlite_reader(parent, name + "-wal", wal) as wal_file:
                if lone_wal:
                    with sqlite_reader(parent, name, database) as db_file:
                        commit = validate_checkpointed_wal(
                            db_file,
                            wal_file,
                            database[2],
                            wal[2],
                            page_size,
                            budget,
                            deadline,
                        )
                else:
                    with sqlite_reader(
                        parent, name + "-shm", shm, shm=True
                    ) as shm_file:
                        commit = validate_wal(
                            wal_file, shm_file, wal[2], shm[2], page_size, deadline
                        )
        require(stamps() == before, "native_checkpoint_changed")
        return (before, wal_mode, commit)


def check_native_databases(proof, previous=None, *, server_started=False):
    budget = [MAX_WAL_BYTES]
    deadline = time.monotonic() + 5
    snapshots = {
        name: native_db_snapshot(
            proof, name, budget, deadline, server_started=server_started
        )
        for name in proof["sqlite_identity"]
    }
    seen = set()
    for current in snapshots.values():
        if current is None:
            continue
        for stamp in current[0]:
            if stamp is not None:
                require(stamp[:2] not in seen, "unsafe_native_file")
                seen.add(stamp[:2])
    if previous is not None:
        # The official server can open a pair or remove it on clean shutdown.
        # A pair present at both observations must retain its file identities.
        for name, current in snapshots.items():
            prior = previous[name]
            if prior is not None and current is not None:
                for old, new in zip(prior[0][1:], current[0][1:]):
                    if old is not None and new is not None:
                        require(old[:2] == new[:2], "native_checkpoint_changed")
    return snapshots


def check_offline_graph(proof, *, server_started=False, deleted=False):
    """Read one committed graph snapshot, including any valid WAL frames."""
    database = Path(proof["root"]) / "state_5.sqlite"

    def snapshot():
        return native_db_snapshot(
            proof,
            database.name,
            [MAX_WAL_BYTES],
            time.monotonic() + 5,
            server_started=server_started,
        )

    before = snapshot()
    stamps, wal_mode, _ = before
    # Opening an absent WAL pair in read-only mode can create sidecars. Use
    # immutable only on stopped, verified sidecar-free WAL-mode storage. With
    # a running server the pair must already exist, or SQLite must use rollback mode.
    uri = database.as_uri() + "?mode=ro"
    if stamps[1] is None and wal_mode:
        require(not server_started, "native_checkpoint_unverified")
        uri += "&immutable=1"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as con:
        deadline = time.monotonic() + 1
        con.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        con.execute("PRAGMA query_only=ON")
        con.execute("BEGIN")
        require(
            con.execute("SELECT status FROM backfill_state WHERE id=1").fetchone()
            == ("complete",),
            "native_backfill_incomplete",
        )
        ref = proof["thread_id"]
        row = con.execute(
            "SELECT rollout_path,created_at_ms FROM threads WHERE id=?", (ref,)
        ).fetchone()
        require(
            row
            == (
                None
                if deleted
                else (
                    proof["path"],
                    round(datetime.fromisoformat(proof["birth"]).timestamp() * 1000),
                )
            ),
            "native_state_identity_changed",
        )
        require(
            not con.execute(
                "SELECT 1 FROM threads WHERE id<>? AND (rollout_path=? OR instr(rollout_path,?)>0) LIMIT 1",
                (ref, proof["path"], ref),
            ).fetchone(),
            "native_state_path_conflict",
        )
        require(
            not con.execute(
                "SELECT 1 FROM thread_spawn_edges WHERE parent_thread_id=? OR child_thread_id=? LIMIT 1",
                (ref, ref),
            ).fetchone(),
            "native_state_family_conflict",
        )
        require(snapshot() == before, "native_checkpoint_changed")
        con.rollback()
    require(snapshot() == before, "native_checkpoint_changed")
    return before


class Rpc:
    """One bounded stdio exchange; no notifications or output are retained."""

    def __init__(self, process):
        self.process = process
        self.deadline = time.monotonic() + RPC_SECONDS
        self.remaining = MAX_RPC
        self.pending = bytearray()
        self.next_id = 0

    def send(self, message):
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        self.process.stdin.flush()

    def request(self, method, params):
        require(time.monotonic() < self.deadline, "native_rpc_timeout")
        self.next_id += 1
        self.send({"id": self.next_id, "method": method, "params": params})
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout, selectors.EVENT_READ)
            while time.monotonic() < self.deadline:
                while b"\n" in self.pending:
                    line, _, self.pending = self.pending.partition(b"\n")
                    message = json.loads(line)
                    if "id" not in message:
                        # Recovery/config warnings can indicate startup changes.
                        require(
                            message.get("method") != "configWarning",
                            "native_startup_warning",
                        )
                        continue
                    require(
                        message["id"] == self.next_id
                        and "result" in message
                        and "error" not in message,
                        "native_rpc_refused",
                    )
                    return message["result"]
                if not selector.select(max(0, self.deadline - time.monotonic())):
                    break
                chunk = os.read(
                    self.process.stdout.fileno(), min(65536, self.remaining + 1)
                )
                self.remaining -= len(chunk)
                require(chunk and self.remaining >= 0, "native_rpc_output_budget")
                self.pending.extend(chunk)
        raise native.StoreRefusal("native_rpc_timeout")


def inspect_rpc(rpc, proof, verify_storage, *, apply=False):
    initialized = rpc.request(
        "initialize",
        {
            "clientInfo": {"name": "subfloor-retirement-inspection", "version": "1"},
            "capabilities": {"experimentalApi": True},
        },
    )
    require(
        initialized["codexHome"] == proof["root"]
        and initialized["platformOs"] == "linux"
        and initialized["platformFamily"] == "unix",
        "native_rpc_storage_changed",
    )
    verify_storage()
    rpc.send({"method": "initialized"})
    if apply:
        config = rpc.request("config/read", {"includeLayers": False})["config"]
        require(
            all(config["features"].get(key) is False for key in MAINTENANCE_FEATURES),
            "native_maintenance_config_unverified",
        )
        requirements = rpc.request("configRequirements/read", {})["requirements"] or {}
        features = requirements.get("featureRequirements") or {}
        require(
            not any(features.get(key) is True for key in MAINTENANCE_FEATURES),
            "native_maintenance_requirements_conflict",
        )
    ref = proof["thread_id"]
    thread = rpc.request("thread/read", {"threadId": ref, "includeTurns": False})[
        "thread"
    ]
    require(
        thread["id"] == ref
        and thread["path"] == proof["path"]
        and thread["createdAt"]
        == int(datetime.fromisoformat(proof["birth"]).timestamp())
        and thread["cliVersion"] == VERSION
        and thread["source"] == "exec"
        and thread["sessionId"] == ref
        and thread["cwd"] == proof["cwd"]
        and thread["originator"] == "codex_exec"
        and thread["ephemeral"] is False
        and thread["parentThreadId"] is None
        and thread["forkedFromId"] is None
        and thread["status"] == {"type": "notLoaded"},
        "native_rpc_identity_or_liveness_changed",
    )
    for archived in (False, True):
        for relation in ("ancestorThreadId", "attachedToThreadId"):
            page = rpc.request(
                "thread/list",
                {
                    relation: ref,
                    "archived": archived,
                    "limit": 1,
                    "useStateDbOnly": True,
                    "modelProviders": [],
                },
            )
            require(
                page["data"] == [] and page["nextCursor"] is None,
                "native_rpc_family_conflict",
            )
    loaded = rpc.request("thread/loaded/list", {"limit": 1})
    require(
        loaded["data"] == [] and loaded["nextCursor"] is None,
        "native_rpc_loaded_threads",
    )
    require(
        rpc.request("thread/read", {"threadId": ref, "includeTurns": False})["thread"]
        == thread,
        "native_rpc_identity_changed",
    )
    return thread


# Codex parser v2 in #1936/#1944 adds title provenance and explicitly
# preserves the v1 cumulative usage semantics. Unknown versions require review.
_USAGE_VERSIONS = frozenset({"1", "2"})
_USAGE_COLUMNS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)


def telemetry_ready(con, run_id, proof, *, now=None):
    """Require the actual compatible capture and its durable run aggregate."""
    now = policy.utcnow() if now is None else now
    rows = con.execute(
        "SELECT u.captured_at,u.parser_version,u.status,u.run_id,u.shell_id,r.owner_shell_id,a.usage_json,"
        + ",".join(f"u.{column}" for column in _USAGE_COLUMNS)
        + " FROM session_token_usage u JOIN runs r ON r.run_id=? JOIN run_agents a ON a.run_id=r.run_id "
        "WHERE u.harness='codex' AND u.harness_session_ref=? LIMIT 2",
        (run_id, proof["path"]),
    ).fetchall()
    if len(rows) != 1:
        return False
    captured, version, status, attributed, shell, owner, aggregate, *counts = rows[0]
    if (
        not captured
        or not aggregate
        or version not in _USAGE_VERSIONS
        or status not in ("ok", "no_usage")
        or attributed != run_id
        or shell != owner
        or any(
            value is not None and (type(value) is not int or value < 0)
            for value in counts
        )
    ):
        return False
    # Both reviewed parsers emit three required counters for an actual token
    # event. An explicit no_usage capture has NULL counters, not missing rows.
    if status == "ok":
        if any(value is None for value in counts[:3]) or counts[3] is not None:
            return False
        if counts[4] is not None and counts[4] > counts[1]:
            return False
    elif any(value is not None for value in counts):
        return False
    try:
        clock = datetime.fromisoformat(captured)
        usage = json.loads(aggregate)
        swept = datetime.fromisoformat(usage["swept_at"])
        policy.cutoff(clock)
        policy.cutoff(swept)
        elapsed = clock - datetime(1970, 1, 1, tzinfo=UTC)
        captured_ns = (
            elapsed.days * 86400 + elapsed.seconds
        ) * 1_000_000_000 + elapsed.microseconds * 1000
        if not (clock <= swept <= now and captured_ns >= proof["file_identity"][3]):
            return False
        # Match the analytics collector's run-wide aggregate, which may also
        # include other attributed usage. Attribution alone grants no ownership.
        total = con.execute(
            "SELECT "
            + ",".join(f"SUM({column})" for column in _USAGE_COLUMNS)
            + ",GROUP_CONCAT(DISTINCT model),MAX(captured_at) FROM session_token_usage WHERE run_id=?",
            (run_id,),
        ).fetchone()
        totals = {
            column: value or 0 for column, value in zip(_USAGE_COLUMNS, total[:5])
        }
        return (
            all(
                type(usage.get(column)) is int
                and usage[column] >= 0
                and usage[column] == totals[column]
                for column in _USAGE_COLUMNS
            )
            and usage.get("models")
            == sorted(model for model in (total[5] or "").split(",") if model)
            and usage["swept_at"] == total[6]
        )
    except (
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        RecursionError,
        OverflowError,
        sqlite3.Error,
    ):
        return False


def attempt_name(proof):
    return receipt_name(proof["owner"]) + ".delete-attempt"


def check_no_attempt(stores, proof):
    with receipt_directory(stores) as parent:
        try:
            os.stat(attempt_name(proof), dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return
    raise native.StoreRefusal("native_delete_already_attempted")


def record_attempt(stores, proof):
    with receipt_directory(stores) as parent:
        fd = os.open(
            attempt_name(proof),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent,
        )
        with os.fdopen(fd, "wb") as stream:
            stream.write(
                json.dumps(
                    {
                        "thread_id": proof["thread_id"],
                        "created_at": proof["birth"],
                        "attempted_at": datetime.now(UTC).isoformat(),
                    }
                ).encode()
            )
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(parent)


def inspect_candidate(
    engine, stores, run_id, *, now, offline_quiescent, env, apply=False
):
    require(offline_quiescent is True, "offline_quiescence_required")
    with state_relocation.exclusive_maintenance(
        stores.state, command="codex-native-retirement"
    ):
        database = instance_state.active_database_path(
            engine, private_state=stores.state
        )
        with closing(
            sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)
        ) as con:
            con.row_factory = sqlite3.Row
            deadline = time.monotonic() + 60
            con.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            return _inspect_candidate(
                con, stores, run_id, now=now, env=env, apply=apply
            )


def _inspect_candidate(con, stores, run_id, *, now, env, apply):
    proof = check_ledger(con, stores, run_id, now)
    if apply:
        check_no_attempt(stores, proof)
    check_disk(proof)
    snapshots = check_native_databases(proof)
    require(
        check_offline_graph(proof) == snapshots["state_5.sqlite"],
        "native_checkpoint_changed",
    )
    if apply:
        require(
            telemetry_ready(con, run_id, proof, now=now),
            "native_usage_capture_required",
        )
    binary = proof["binary"]
    root = proof["root"]
    import native_launch

    require(
        native_launch.observed_version("codex", binary, env, Path(root)) == VERSION,
        "native_binary_version_changed",
    )
    argv = [
        binary,
        "app-server",
        "--listen",
        "stdio://",
        "-c",
        f"sqlite_home={json.dumps(root)}",
        "-c",
        f"log_dir={json.dumps(root)}",
        "-c",
        "analytics.enabled=false",
    ]
    for key in MAINTENANCE_FEATURES:
        argv.extend(["-c", f"features.{key}=false"])
    server_env = {
        **env,
        "CODEX_HOME": root,
        "CODEX_INTERNAL_APP_SERVER_REMOTE_CONTROL_DISABLED": "1",
    }
    attempted = False
    with subprocess.Popen(
        argv,
        cwd=root,
        env=server_env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as child:
        try:
            rpc = Rpc(child)

            def verify_storage():
                require(
                    process_storage(child.pid, Path(binary), Path(root))
                    == proof["sqlite_identity"],
                    "native_rpc_storage_changed",
                )

            thread = inspect_rpc(rpc, proof, verify_storage, apply=apply)
            verify_storage()
            require(
                check_ledger(con, stores, run_id, now) == proof,
                "registration_identity_changed",
            )
            check_disk(proof)
            snapshots = check_native_databases(proof, snapshots, server_started=True)
            require(
                check_offline_graph(proof, server_started=True)
                == snapshots["state_5.sqlite"],
                "native_checkpoint_changed",
            )
            if apply:
                require(
                    telemetry_ready(con, run_id, proof, now=now),
                    "native_usage_capture_required",
                )
                loaded = rpc.request("thread/loaded/list", {"limit": 1})
                require(
                    loaded["data"] == [] and loaded["nextCursor"] is None,
                    "native_rpc_loaded_threads",
                )
                require(
                    rpc.request(
                        "thread/read",
                        {"threadId": proof["thread_id"], "includeTurns": False},
                    )["thread"]
                    == thread,
                    "native_rpc_identity_changed",
                )
                verify_storage()
                snapshots = check_native_databases(
                    proof, snapshots, server_started=True
                )
                graph = check_offline_graph(proof, server_started=True)
                require(
                    graph == snapshots["state_5.sqlite"], "native_checkpoint_changed"
                )
                # Record the operation before sending any destructive RPC. A
                # timeout or partial failure requires review, never a retry by ID.
                record_attempt(stores, proof)
                require(
                    check_offline_graph(proof, server_started=True) == graph,
                    "native_checkpoint_changed",
                )
                attempted = True
                require(
                    rpc.request("thread/delete", {"threadId": proof["thread_id"]})
                    == {},
                    "native_delete_response_unverified",
                )
                snapshots = check_native_databases(
                    proof, snapshots, server_started=True
                )
                require(
                    check_offline_graph(proof, server_started=True, deleted=True)
                    == snapshots["state_5.sqlite"],
                    "native_checkpoint_changed",
                )
                check_disk(proof, deleted=True)
        except (
            OSError,
            ValueError,
            RuntimeError,
            sqlite3.Error,
            KeyError,
            TypeError,
            AttributeError,
        ) as exc:
            if attempted:
                raise native.StoreRefusal(
                    "native_delete_outcome_indeterminate"
                ) from exc
            raise
        finally:
            try:
                child.stdin.close()
            except BrokenPipeError:
                pass
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait()
    require(
        child.returncode == 0,
        "native_delete_outcome_indeterminate"
        if attempted
        else "native_server_exit_unverified",
    )
    try:
        snapshots = check_native_databases(proof, snapshots)
        require(
            check_offline_graph(proof, deleted=apply) == snapshots["state_5.sqlite"],
            "native_checkpoint_changed",
        )
        check_disk(proof, deleted=apply)
        require(
            check_ledger(con, stores, run_id, now) == proof,
            "registration_identity_changed",
        )
    except (
        OSError,
        ValueError,
        RuntimeError,
        sqlite3.Error,
        KeyError,
        TypeError,
        AttributeError,
    ) as exc:
        if attempted:
            raise native.StoreRefusal("native_delete_outcome_indeterminate") from exc
        raise
    return {
        "status": "native_logical_deleted" if apply else "offline_candidate",
        "run_id": run_id,
        "thread_id": proof["thread_id"],
        "created_at": proof["birth"],
        "native_path": proof["path"],
        "deletion_authorized": apply,
        "telemetry_ready": telemetry_ready(con, run_id, proof, now=now),
        "coverage": "native_logical_only" if apply else "inspection_only",
    }
