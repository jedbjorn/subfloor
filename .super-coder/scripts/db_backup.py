#!/usr/bin/env python3
"""Select and create WAL-safe engine DB backups.

Selection is ordered and fail-closed:

1. ``SC_DB_BACKUP_DIR`` when set and writable.
2. ``~/db_backups/<repo>`` when writable.
3. The gitignored repo-local ``.sc-state/db_backups`` directory.

Every candidate is created and write-probed before it is returned.  Callers
that are about to stop supervised processes can therefore resolve the
destination first and know a predictable permission failure cannot strand the
fork offline.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime
from pathlib import Path

import instance_state
import managed_history

KEEP_BACKUPS = 5


class BackupDestinationError(RuntimeError):
    """No configured backup destination can be written."""


def preferred_home_dir(
    repo_root: Path, environ: Mapping[str, str] | None = None
) -> Path:
    return instance_state.active_backup_paths(repo_root, environ).home


def candidate_dirs(
    repo_root: Path, environ: Mapping[str, str] | None = None
) -> list[Path]:
    return list(instance_state.active_backup_paths(repo_root, environ).candidates)


def _probe_writable(directory: Path) -> None:
    managed_history.safe_directory(directory)
    directory.mkdir(parents=True, exist_ok=True)
    probe = directory / f".sc-write-probe-{os.getpid()}-{time.time_ns()}"
    fd: int | None = None
    try:
        fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.write(fd, b"ok")
    finally:
        if fd is not None:
            os.close(fd)
        probe.unlink(missing_ok=True)


def select_backup_dir(
    repo_root: Path, environ: Mapping[str, str] | None = None
) -> Path:
    failures: list[str] = []
    for candidate in candidate_dirs(repo_root, environ):
        try:
            _probe_writable(candidate)
        except (OSError, ValueError) as exc:
            failures.append(f"{candidate}: {exc}")
            continue
        return candidate
    detail = "\n  - ".join(failures)
    raise BackupDestinationError(
        "no writable DB backup destination; tried:\n  - "
        f"{detail}\nSet SC_DB_BACKUP_DIR to a writable directory and retry."
    )


def latest_backup(
    repo_root: Path,
    pattern: str,
    environ: Mapping[str, str] | None = None,
    *,
    owner: Path | None = None,
) -> Path | None:
    """Find the newest non-foreign candidate across the configured locations.

    Ownership is used only to exclude a proved foreign file in a shared
    directory. An unknown or damaged candidate must remain in the ranking so
    the restore-owner gate can refuse it instead of restoring an older DB.
    Receipt timestamps also protect missing or backdated damaged candidates.
    """
    paths = instance_state.active_backup_paths(repo_root, environ)
    selected = None
    selected_key = None
    for directory in paths.candidates:
        try:
            managed_history.safe_directory(directory)
            candidates = set(directory.glob(pattern))
            if owner is not None:
                candidates.update(
                    receipt.with_name(receipt.name.removesuffix(".sc-owner"))
                    for receipt in directory.glob(pattern + ".sc-owner")
                )
        except (OSError, ValueError):
            continue
        for path in candidates:
            if owner is None:
                if path.is_symlink() or not path.is_file():
                    continue
                stamp = path.stat().st_mtime_ns
            else:
                stamp = _restore_rank(path, owner, shared=directory != paths.local)
                if stamp is None:
                    continue
            key = (stamp, path.name)
            if selected_key is None or key > selected_key:
                selected, selected_key = path, key
    return selected


def _receipt(path: Path) -> Path:
    return path.with_name(path.name + ".sc-owner")


def _identity(path: Path) -> dict:
    info = managed_history.safe_file(path)
    return {"device": info.st_dev, "inode": info.st_ino,
            "size": info.st_size, "mtime_ns": info.st_mtime_ns}


def _read_receipt(path: Path) -> dict:
    receipt = _receipt(path)
    if managed_history.safe_file(receipt).st_size > 4096:
        raise ValueError("oversized backup receipt")
    with managed_history.OwnedCopy.attest(receipt).open() as handle:
        raw = handle.read(4097)
    if len(raw) > 4096:
        raise ValueError("oversized backup receipt")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("invalid backup receipt")
    owner = data.get("owner")
    identities = data.get("identities")
    if (not isinstance(owner, str) or "\x00" in owner or not Path(owner).is_absolute()
            or not isinstance(identities, list) or not 1 <= len(identities) <= 2
            or any(not isinstance(identity, dict)
                   or set(identity) != {"device", "inode", "size", "mtime_ns"}
                   or any(type(value) is not int for value in identity.values())
                   or any(identity[key] < 0 for key in ("device", "inode", "size"))
                   for identity in identities)):
        raise ValueError("invalid backup receipt")
    saved_state = data.get("owner_state")
    if "owner_state" in data and (
            not isinstance(saved_state, dict)
            or set(saved_state) != {"instance_id", "device", "inode"}
            or not instance_state._valid_instance_id(saved_state["instance_id"])
            or saved_state["instance_id"] != instance_state.private_database_instance_id(Path(owner))
            or any(type(saved_state[key]) is not int or saved_state[key] < 0 for key in ("device", "inode"))):
        raise ValueError("invalid backup owner state identity")
    return data


def _owner_state(owner: Path):
    """Prove the current private state leaf without opening its database."""
    try:
        state = instance_state.validated_database_state(owner)
        if state is None:
            return None, None
        info = state.root.lstat()
        return state, {"instance_id": state.instance_id, "device": info.st_dev, "inode": info.st_ino}
    except (OSError, instance_state.InstanceStateError):
        return None, None


def _owner_relation(path: Path, data: dict, owner: Path) -> str:
    """Compare receipt ownership using only the explicitly supplied current state.

    Never resolve or open a state path supplied by a foreign receipt. A bound
    private state leaf has the same filesystem identity across supported bind
    mounts, even though its host and sandbox path spellings differ.
    """
    recorded = Path(data["owner"])
    saved_state = data.get("owner_state")
    current_id = instance_state.private_database_instance_id(owner)
    if saved_state is None and recorded == owner.absolute() and current_id is None:
        return "same"
    recorded_id = instance_state.private_database_instance_id(recorded)
    if current_id is None or recorded_id != current_id:
        return "foreign" if recorded != owner.absolute() else "unknown"
    state, identity = _owner_state(owner)
    if identity is None:
        return "unknown"
    if saved_state is not None:
        return "same" if saved_state == identity else "unknown"
    # Old receipts lack leaf identity evidence. Accept the current canonical
    # path or a spelling under the explicitly configured, resolved anchor.
    if recorded == state.database or recorded == owner.absolute():
        return "same"
    try:
        anchor = instance_state._state_home(os.environ)
        if (instance_state._canonical_state_anchor(anchor) == state.root.parents[2]
                and recorded == instance_state.private_database_at_anchor(anchor, state.instance_id)):
            return "same"
        # The launcher binds this validated instance leaf into the sandbox's
        # default HOME state namespace, even on a custom host XDG_STATE_HOME.
        # That known spelling is evidence only for a receipt inside the leaf.
        default_anchor = instance_state._state_home({"HOME": os.environ.get("HOME", "")})
        if (path.parent.absolute() == state.backups
                and recorded == instance_state.private_database_at_anchor(default_anchor, state.instance_id)):
            return "same"
    except instance_state.InstanceStateError:
        pass
    return "unknown"


def _registered_identity(path: Path, data: dict) -> managed_history.OwnedCopy | None:
    """Check only the copy's inode receipt, never the recorded owner path."""
    try:
        entry = managed_history.OwnedCopy.attest(path)
        info = entry.check()
        identity = {"device": info.st_dev, "inode": info.st_ino,
                    "size": info.st_size, "mtime_ns": info.st_mtime_ns}
        return entry if identity in data["identities"] else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _write_receipt(path: Path, owner: Path, identities: list[dict]) -> None:
    receipt = _receipt(path)
    owner_key = str(owner.absolute())
    if receipt.exists() or receipt.is_symlink():
        if _owner_relation(path, _read_receipt(path), owner) != "same":
            raise ValueError("backup receipt belongs to a different or unproved owner")
    payload = {"owner": owner_key, "identities": identities}
    _, owner_identity = _owner_state(owner)
    if owner_identity is not None:
        payload["owner_state"] = owner_identity
    with managed_history.staging(receipt) as candidate:
        candidate.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(candidate, 0o600)
        managed_history.publish(candidate, receipt, replace=receipt.exists())


def register_backup(entry: managed_history.OwnedCopy, owner: Path) -> None:
    """Record lifecycle provenance from the creator or an attested inventory."""
    entry.check()
    _write_receipt(entry.path, owner, [_identity(entry.path)])


def registered_backup(path: Path, owner: Path) -> managed_history.OwnedCopy | None:
    try:
        data = _read_receipt(path)
        entry = _registered_identity(path, data)
        return entry if entry is not None and _owner_relation(path, data, owner) == "same" else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _restore_rank(path: Path, owner: Path, *, shared: bool) -> int | None:
    """Return the chronological rank, or None for a proved foreign copy."""
    try:
        info = path.lstat()
        stamp = info.st_mtime_ns
    except FileNotFoundError:
        # A published receipt without its DB is a failed or missing restore
        # point. It must not silently enable a fallback to an older floor.
        stamp = None
    try:
        data = _read_receipt(path)
        identities = data["identities"]
    except (OSError, ValueError, KeyError, TypeError):
        # An invalid receipt cannot establish foreign ownership. If its DB is
        # missing too, use the receipt's own ordering evidence.
        try:
            receipt_stamp = _receipt(path).lstat().st_mtime_ns
        except FileNotFoundError:
            if stamp is None:
                raise
            return stamp
        return receipt_stamp if stamp is None else max(stamp, receipt_stamp)
    entry = _registered_identity(path, data)
    if entry is not None:
        relation = _owner_relation(path, data, owner)
        if shared and relation == "foreign":
            return None
        if relation == "same":
            return entry.check().st_mtime_ns
    recorded_stamp = max(identity["mtime_ns"] for identity in identities)
    return recorded_stamp if stamp is None else max(stamp, recorded_stamp)


def require_restore_owner(path: Path, owner: Path, repo_root: Path) -> managed_history.OwnedCopy:
    entry = registered_backup(path, owner)
    if entry is not None:
        return entry
    paths = instance_state.active_backup_paths(repo_root)
    # The canonical instance-owned backup directory is distinct from a
    # configured shared override or the historical name-keyed home store.
    if (path.parent.absolute() == paths.local.absolute()
            and not _receipt(path).exists() and not _receipt(path).is_symlink()):
        entry = managed_history.OwnedCopy.attest(path)
        entry.check()
        return entry
    raise BackupDestinationError(
        "restore point ownership is unproved; attest the existing copy through "
        "the managed backup inventory before restoring"
    )


def backup_lock(directory: Path, *, blocking=True):
    return managed_history.copy_lock(directory / ".sc-backup.lock", blocking=blocking, foreground_priority=True)


def prune_owned(directory: Path, prefix: str, owner: Path, keep: int) -> None:
    if keep < 1:
        raise ValueError("keep must preserve at least one backup")
    if not directory.exists():
        return
    with backup_lock(directory):
        backups = [path for path in directory.glob(f"{prefix}.*.db")
                   if registered_backup(path, owner) is not None]
        backups.sort(key=lambda path: (path.stat().st_mtime_ns, path.name))
        for path in backups[:-keep]:
            if registered_backup(path, owner) is not None:
                path.unlink()
                _receipt(path).unlink(missing_ok=True)


def write_backup(src: Path, dst: Path, *, owner: Path | None = None) -> None:
    """WAL-safe, scrubbed copy, published only after SQLite closes it."""
    managed_history.safe_file(src)
    managed_history.safe_directory(dst.parent)
    dst.parent.mkdir(parents=True, exist_ok=True)
    with backup_lock(dst.parent):
        if dst.exists() or dst.is_symlink() or _receipt(dst).exists() or _receipt(dst).is_symlink():
            raise FileExistsError(f"backup destination already exists: {dst.name}")
        with managed_history.staging(dst) as candidate:
            with closing(sqlite3.connect(src.absolute().as_uri() + "?mode=ro", uri=True)) as con:
                managed_history.copy_connection(con, candidate)
            # Install the creation receipt before publishing the DB. A crash can
            # leave a receipt without a file, but cannot leave an unsigned copy.
            _write_receipt(dst, owner or src, [_identity(candidate)])
            managed_history.publish(candidate, dst)


def maintain_backup(entry: managed_history.OwnedCopy, owner: Path, *, now=None,
                    dry_run=False, compact=False, checked_until=None):
    """Maintain a single registered or independently attested restore point."""
    def before_publish(candidate):
        # Both identities are valid across a crash between receipt and DB
        # publication. The next successful maintenance compacts the receipt.
        _write_receipt(entry.path, owner, [_identity(entry.path), _identity(candidate)])

    counts, updated = managed_history.maintain_database(
        entry, now=now, dry_run=dry_run, compact=compact,
        before_publish=before_publish, checked_until=checked_until,
    )
    if not dry_run and (updated != entry or registered_backup(entry.path, owner) is None):
        register_backup(updated, owner)
    return counts, updated


def backup_database(
    src: Path,
    directory: Path,
    prefix: str,
    *,
    keep: int = KEEP_BACKUPS,
) -> Path | None:
    """Create a WAL-safe SQLite online backup and prune owned same-prefix files."""
    if not src.exists():
        return None
    if not prefix or not prefix.isascii() or not prefix.replace("-", "").isalnum():
        raise ValueError("invalid backup prefix")
    _probe_writable(directory)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    dst = directory / f"shell_db.{prefix}.{stamp}.db"
    write_backup(src, dst)
    prune_owned(directory, f"shell_db.{prefix}", src, keep)
    return dst


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[0] not in {"select", "backup"}:
        print(
            "usage: db_backup.py select <repo-root> | "
            "backup <db> <repo-root> <prefix> [destination]",
            file=sys.stderr,
        )
        return 2
    command = argv[0]
    try:
        if command == "select" and len(argv) == 2:
            print(select_backup_dir(Path(argv[1]).resolve()))
            return 0
        if command == "backup" and len(argv) in {4, 5}:
            src = Path(argv[1])
            repo_root = Path(argv[2]).resolve()
            destination = Path(argv[4]) if len(argv) == 5 else select_backup_dir(repo_root)
            result = backup_database(src, destination, argv[3])
            if result is None:
                print("→ no DB yet — nothing to back up")
            else:
                print(f"→ DB backed up -> {result}")
            return 0
    except (BackupDestinationError, instance_state.InstanceStateError, OSError, sqlite3.Error, ValueError) as exc:
        print(f"backup: {exc}", file=sys.stderr)
        return 1
    print("db_backup.py: invalid arguments", file=sys.stderr)
    return 2


if __name__ == "__main__":
    from cli_entry import run_cli

    raise SystemExit(run_cli(main, sys.argv[1:]))
