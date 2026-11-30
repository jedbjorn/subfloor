"""Closed SQLite state transfers between two owners of one installation."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tarfile
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import BinaryIO

import instance_state
import state_relocation as relocation

MANIFEST = "manifest.json"
ARCHIVE_VERSION = 1

# Owner metadata, lock files, and recovery receipts are local to each owner.
# Browser profiles/tokens and the Tavily key remain Mac-host artifacts.
DATABASE = "shell_db.db"
SNAPSHOT = "content.sql"
GENERATION = "database-generation"
REQUIRED_FILES = (DATABASE, GENERATION)


def _hex(value: object, length: int) -> bool:
    return isinstance(value, str) and len(value) == length and all(
        char in "0123456789abcdef" for char in value
    )


def validate_manifest(manifest: object, instance_id: str) -> None:
    if (
        not isinstance(manifest, dict)
        or manifest.get("version") != ARCHIVE_VERSION
        or manifest.get("instance_id") != instance_id
        or not _hex(manifest.get("database_generation"), relocation.GENERATION_LENGTH)
    ):
        raise relocation.RelocationError("invalid state transfer identity or generation")
    files, database = manifest.get("files"), manifest.get("database")
    if (
        not isinstance(files, dict)
        or set(files) not in (set(REQUIRED_FILES), {*REQUIRED_FILES, SNAPSHOT})
        or not all(_hex(digest, 64) for digest in files.values())
        or not isinstance(database, dict)
        or database.get("integrity") != "ok"
        or not _hex(database.get("logical_sha256"), 64)
    ):
        raise relocation.RelocationError("invalid state transfer files or database fingerprint")


def _files(root: Path) -> tuple[str, ...]:
    if (root / SNAPSHOT).exists() or (root / SNAPSHOT).is_symlink():
        return (*REQUIRED_FILES, SNAPSHOT)
    return REQUIRED_FILES


def _database_sidecars(database: Path) -> Iterator[Path]:
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = database.with_name(database.name + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            yield sidecar


def _closed_database(database: Path) -> None:
    sidecar = next(_database_sidecars(database), None)
    if sidecar is not None:
        raise relocation.RelocationError(f"cannot use a closed transfer with {sidecar.name}")


def _close_destination_database(database: Path, archived: dict | None) -> None:
    """Seal a stopped destination's SQLite sidecars before replacing its files."""
    sidecars = list(_database_sidecars(database))
    if not sidecars:
        return
    for path in (database, *sidecars):
        instance_state._lstat_owned_regular(path, "database artifact", os.geteuid())
    try:
        before = relocation.database_fingerprint(database)
        if archived is not None and before != archived:
            raise relocation.RelocationError("the live database differs from the verified rollback archive")
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=rw", uri=True, timeout=5)) as connection:
            if connection.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                raise relocation.RelocationError("could not close the destination database")
        _closed_database(database)
        if relocation.database_fingerprint(database) != before:
            raise relocation.RelocationError("closing SQLite sidecars changed the destination database")
    except sqlite3.Error as exc:
        raise relocation.RelocationError(f"could not close the destination database: {exc}") from exc


def _manifest(root: Path, instance_id: str) -> dict:
    files = {}
    for name in _files(root):
        path = root / name
        info = instance_state._lstat_owned_regular(path, "transfer artifact", os.geteuid())
        if info.st_mode & 0o077:
            raise relocation.RelocationError(f"non-private transfer artifact: {name}")
        files[name] = relocation._file_sha256(path)
    generation = (root / GENERATION).read_text().strip()
    if not _hex(generation, relocation.GENERATION_LENGTH):
        raise relocation.RelocationError("invalid transfer database generation")
    return {
        "version": ARCHIVE_VERSION,
        "instance_id": instance_id,
        "database_generation": generation,
        "files": files,
        "database": relocation.database_fingerprint(root / DATABASE),
    }


def verify_archive(root: Path, instance_id: str, *, expected: dict | None = None) -> dict:
    """Verify a closed archive against both its manifest and a known receipt."""
    relocation._ensure_private_directory(root, create=False)
    _closed_database(root / DATABASE)
    if {path.name for path in root.iterdir()} != {MANIFEST, *_files(root)}:
        raise relocation.RelocationError("unexpected files in the state transfer")
    receipt = root / MANIFEST
    info = instance_state._lstat_owned_regular(receipt, "transfer manifest", os.geteuid())
    if info.st_mode & 0o077:
        raise relocation.RelocationError("non-private transfer manifest")
    try:
        recorded = json.loads(receipt.read_text())
    except (ValueError, OSError) as exc:
        raise relocation.RelocationError("cannot read the transfer manifest") from exc
    validate_manifest(recorded, instance_id)
    actual = _manifest(root, instance_id)
    if actual != recorded or (expected is not None and actual != expected):
        raise relocation.RelocationError("state transfer does not match its verified manifest")
    _closed_database(root / DATABASE)
    return actual


@contextmanager
def _candidate(destination: Path) -> Iterator[Path]:
    relocation._ensure_private_directory(destination.parent, create=False)
    if destination.exists() or destination.is_symlink():
        raise relocation.RelocationError(f"state transfer already exists: {destination}")
    with tempfile.TemporaryDirectory(prefix=".state-transfer-", dir=destination.parent) as temporary:
        root = Path(temporary)
        yield root
        relocation._fsync_directory(root)
        os.rename(root, destination)
        relocation._fsync_directory(destination.parent)


def capture(state: instance_state.InstanceState, destination: Path) -> dict:
    """Capture a closed archive while the caller holds the source owner lease."""
    relocation.refuse_live_database_owners(state.database)
    source = relocation.database_fingerprint(state.database)
    relocation.ensure_database_generation(state)
    return _capture(state, destination, expected_db=source, metadata=_files(state.root))


def capture_running_backup(state: instance_state.InstanceState, destination: Path) -> dict:
    """Capture a point-in-time DB backup while holding the runtime's shared lease."""
    instance_state._lstat_owned_regular(state.database, "live database", os.geteuid())
    return _capture(state, destination, expected_db=None, metadata=(GENERATION,))


def _capture(
    state: instance_state.InstanceState, destination: Path, *, expected_db: dict | None,
    metadata: tuple[str, ...],
) -> dict:
    with _candidate(destination) as root:
        # SQLite's Backup API includes committed WAL pages. Convert the
        # detached copy to a standalone single-file database before transfer.
        backup = root / DATABASE
        relocation._sqlite_backup(state.database, backup)
        with closing(sqlite3.connect(backup, timeout=5)) as connection:
            if connection.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                raise relocation.RelocationError("could not seal the transfer database")
        _closed_database(backup)
        with backup.open("rb") as handle:
            os.fsync(handle.fileno())
        for name in metadata:
            if name != DATABASE:
                relocation._copy_file_verified(state.root / name, root / name)
        manifest = _manifest(root, state.instance_id)
        if expected_db is not None and manifest["database"] != expected_db:
            raise relocation.RelocationError("transfer database differs from its source")
        relocation._atomic_write_json(root / MANIFEST, manifest)
        verify_archive(root, state.instance_id, expected=manifest)
    return manifest


def stage(archive: Path, destination: Path, instance_id: str, *, expected: dict) -> None:
    """Keep one verified, immutable retry source on the destination filesystem."""
    verify_archive(archive, instance_id, expected=expected)
    if destination.exists() or destination.is_symlink():
        verify_archive(destination, instance_id, expected=expected)
        return
    with _candidate(destination) as root:
        for name in (MANIFEST, *_files(archive)):
            relocation._copy_file_verified(archive / name, root / name)
        verify_archive(root, instance_id, expected=expected)


def write_stream(archive: Path, instance_id: str, stream: BinaryIO) -> None:
    """Send only the verified, closed files to the other owner."""
    verify_archive(archive, instance_id)
    with tarfile.open(fileobj=stream, mode="w|") as output:
        for name in (MANIFEST, *_files(archive)):
            source = archive / name
            member = tarfile.TarInfo(name)
            member.size = source.stat().st_size
            with source.open("rb") as handle:
                output.addfile(member, handle)


def read_stream(
    stream: BinaryIO, destination: Path, instance_id: str, *,
    expected: dict | None = None,
) -> dict:
    """Receive files without honoring paths, permissions, or links in the stream."""
    allowed = {MANIFEST, DATABASE, GENERATION, SNAPSHOT}
    with _candidate(destination) as root, tarfile.open(fileobj=stream, mode="r|") as archive:
        written: set[str] = set()
        for member in archive:
            if member.name not in allowed or member.name in written or member.type != tarfile.REGTYPE:
                raise relocation.RelocationError("unrecognized entry in the closed state transfer")
            source = archive.extractfile(member)
            if source is None:
                raise relocation.RelocationError("state transfer entry is unreadable")
            with source, (root / member.name).open("xb") as handle:
                os.fchmod(handle.fileno(), 0o600)
                shutil.copyfileobj(source, handle)
                handle.flush()
                os.fsync(handle.fileno())
            written.add(member.name)
        return verify_archive(root, instance_id, expected=expected)


def verify_published(state: instance_state.InstanceState, *, expected: dict) -> None:
    _closed_database(state.database)
    if _manifest(state.root, state.instance_id) != expected:
        raise relocation.RelocationError("published state does not match the switch receipt")


def publish(
    state: instance_state.InstanceState, staged: Path, *, expected: dict,
    replaced_archive: dict | None = None,
) -> None:
    """Replay a publication under the destination lease and durable switch fence.

    The owner selector stays fenced across every individual rename. A crash
    can leave partial files, so the verified stage survives until activation.
    """
    verify_archive(staged, state.instance_id, expected=expected)
    relocation.refuse_live_database_owners(state.database)
    _close_destination_database(state.database, replaced_archive["database"] if replaced_archive else None)
    with tempfile.TemporaryDirectory(prefix=".owner-publish-", dir=state.root) as temporary:
        candidates = Path(temporary)
        for name in _files(staged):
            relocation._copy_file_verified(staged / name, candidates / name)
        if SNAPSHOT not in expected["files"]:
            state.snapshot.unlink(missing_ok=True)
            relocation._fsync_directory(state.root)
        for name in _files(staged):
            os.replace(candidates / name, state.root / name)
            relocation._fsync_directory(state.root)
    verify_published(state, expected=expected)
