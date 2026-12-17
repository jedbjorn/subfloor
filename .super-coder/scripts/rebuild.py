#!/usr/bin/env python3
"""Rebuild the Subfloor DB from public system text + instance state.

  1. apply schema.sql            (the v1 baseline)
  2. apply migrations/*.sql      (ordered deltas, ledger-tracked)
  3. load the active snapshot   (per-instance content + memory)

The .db file is gitignored and disposable. Public migrations plus the active
tracked/local instance serialization are the reconstruction source.

Usage:
    python3 .super-coder/scripts/rebuild.py [--no-backup]
"""
from __future__ import annotations

import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ENGINE = Path(__file__).resolve().parents[1]
REPO_ROOT = ENGINE.parent
SCHEMA_SQLITE = ENGINE / "schema.sql"
SNAPSHOT_LEGACY = ENGINE / "snapshot" / "content.sql"
sys.path.insert(0, str(ENGINE / "scripts"))
import artifact_policy  # noqa: E402
import backfill_shell_api_keys  # noqa: E402  (re-provision api_keys post-rebuild)
import db_backup as db_backup_mod  # noqa: E402
import db_driver  # noqa: E402
import flavor_retirement  # noqa: E402  (retired flavors after snapshot load)
import instance_state  # noqa: E402
import state_relocation  # noqa: E402
import map_repo  # noqa: E402
import migrate as migrate_mod  # noqa: E402
import seed_skills  # noqa: E402  (re-assert the fork retire list post-seed)

DB_PATH = instance_state.maintenance_database_path(ENGINE)

# Compatibility/readability constant: the historical preferred location.
# Writes resolve dynamically through backup_dir() so a restricted host seat can
# fall through to SC_DB_BACKUP_DIR or the repo-local gitignored destination.
try:
    BACKUP_DIR = db_backup_mod.preferred_home_dir(REPO_ROOT)
except instance_state.MaintenanceCutoverRequired:
    # Update imports rebuild before it can recover a publishing receipt.
    BACKUP_DIR = instance_state.resolve(
        instance_config=ENGINE / "instance.json", create=False
    ).backups
# Recovery-safe equivalent of ``artifact_policy.content_path()``. Importing
# update during ``publishing`` must not invoke the ordinary selector early.
SNAPSHOT = instance_state.maintenance_snapshot_path(REPO_ROOT)


def bind_state_targets(*, database: Path, snapshot: Path) -> None:
    """Bind canonical targets after an in-process relocation cutover."""
    global DB_PATH, SNAPSHOT
    DB_PATH = Path(database)
    SNAPSHOT = Path(snapshot)


def latest_preupdate_backup(repo_root: Path) -> Path | None:
    return db_backup_mod.latest_backup(repo_root, "shell_db.preupdate.*.db")


class PreupdateBackupMismatch(state_relocation.RelocationError):
    """Rollback cannot select the backup just made for this update."""


def _require_preupdate_backup(new: Path) -> None:
    selected = latest_preupdate_backup(REPO_ROOT)
    if selected != new:
        raise PreupdateBackupMismatch(
            "rollback would not select the new pre-update database backup.\n"
            f"  new backup: {new}\n"
            f"  selected backup: {selected or 'none'}"
        )


def _promote_legacy_update_restore_point(target: Path) -> None:
    """Bridge one update launched by the pre-prefix engine.

    The update process imports its old ``rebuild`` module before materializing
    this release, so that first adoption still writes a ``prerebuild`` backup.
    Before a later verify can create a newer backup with the same legacy class,
    preserve the existing latest row as the engine-paired ``preupdate`` point.
    """
    engine_ref_prev = REPO_ROOT / ".sc-state" / "engine.ref.prev"
    if not engine_ref_prev.exists():
        return
    if latest_preupdate_backup(REPO_ROOT):
        return
    legacy = db_backup_mod.latest_backup(REPO_ROOT, "shell_db.prerebuild.*.db")
    if legacy is None:
        return
    promoted_name = legacy.name.replace(
        "shell_db.prerebuild.", "shell_db.preupdate.", 1
    )
    promoted = target / promoted_name
    if not promoted.exists():
        backup_db(promoted, src=legacy)
        print(
            "rebuild: preserved legacy update restore point -> "
            f"{promoted}"
        )
    prune_backups("shell_db.preupdate", target)


def snapshot_path() -> Path:
    artifact_policy.prepare_local_state()
    if SNAPSHOT.exists():
        return SNAPSHOT
    tracked = REPO_ROOT / ".sc-state" / "content.sql"
    return tracked if tracked.exists() else SNAPSHOT_LEGACY


def display_path(path: Path) -> str:
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def read_existing_keys(db_path: Path | None = None) -> dict:
    """shell_id -> (api_key, api_key_rotated_at) from the outgoing DB.

    content.sql never serializes api_key (runtime credential), so
    without a carry-over every rebuild re-minted all keys — orphaning the
    SC_API_TOKEN run.py injected into each live session at boot and 401-ing
    every mem call engine-wide until the sessions re-entered (#265). Read the
    keys before the old DB is deleted; restore_keys() puts them back after the
    content load.

    Only the shapes that GENUINELY mean "no keys to carry" yield empty: a
    missing DB, or a pre-0027 one (no shells table / no api_key column). Any
    other read failure ABORTS the rebuild while the outgoing DB still exists —
    a `database is locked` here (a >5s exclusive lock: VACUUM, a checkpoint,
    a CLI transaction racing `sc verify`) used to be swallowed into {}, which
    silently rotated every key and 401'd all live sessions (#279). A rebuild
    that cannot read the keys it is about to destroy must not proceed."""
    path = db_path or DB_PATH
    if not path.exists():
        print("rebuild: no outgoing DB — every shell will be minted a fresh key.")
        return {}
    con = None
    try:
        con = db_driver.connect(path)
        rows = con.execute(
            "SELECT shell_id, api_key, api_key_rotated_at FROM shells "
            "WHERE api_key IS NOT NULL"
        ).fetchall()
        keys = {r[0]: (r[1], r[2]) for r in rows}
    except db_driver.OperationalError as e:
        msg = str(e)
        if "no such column" in msg or "no such table" in msg:
            print(f"rebuild: outgoing DB pre-dates api keys ({msg}) — "
                  "every shell will be minted a fresh key.")
            return {}
        sys.exit(
            f"rebuild: cannot read shell api_keys from the outgoing DB ({msg}) "
            "— aborting while it still exists. Proceeding would silently "
            "rotate every key and 401 every live session (#279). Free the DB "
            "(close writers, let VACUUM/checkpoints finish) and retry.")
    finally:
        if con is not None:
            con.close()
    # Always name the branch taken — a carry of 0 used to be indistinguishable
    # from a working carry in the rebuild log, which is what made #279 opaque.
    print(f"rebuild: carrying {len(keys)} shell api_key(s) across the rebuild.")
    return keys


def restore_keys(keys: dict, db_path: Path | None = None) -> int:
    """Re-attach carried keys to the rebuilt shells. Guarded on api_key IS
    NULL so a loaded value (should content.sql ever carry one) is never
    clobbered; a shell_id absent from the new content matches nothing and its
    key is dropped with it."""
    if not keys:
        return 0
    con = db_driver.connect(db_path or DB_PATH)
    try:
        restored = 0
        for sid, (key, rotated) in keys.items():
            cur = con.execute(
                "UPDATE shells SET api_key=?, api_key_rotated_at=? "
                "WHERE shell_id=? AND api_key IS NULL",
                (key, rotated, sid),
            )
            restored += cur.rowcount
        con.commit()
        return restored
    finally:
        con.close()


KEEP_BACKUPS = 5


def backup_dir() -> Path:
    return db_backup_mod.select_backup_dir(REPO_ROOT)


def prune_backups(prefix: str, directory: Path | None = None) -> None:
    target = directory or backup_dir()
    backups = list(target.glob(f"{prefix}.*.db"))
    if prefix == "shell_db.preupdate":
        # Match db_backup.latest_backup even if the clock moved backwards.
        backups.sort(key=lambda path: (path.stat().st_mtime_ns, path.name))
    else:
        backups.sort()
    for old in backups[:-KEEP_BACKUPS]:
        old.unlink(missing_ok=True)


def backup_db(dst: Path, src: Path | None = None) -> None:
    """WAL-safe snapshot via sqlite3's online-backup API. A plain file copy of
    a live WAL database misses every un-checkpointed page (they live in the
    -wal sidecar), so a copy2 restore point could silently drop the most
    recent writes — the exact rows it exists to protect."""
    src_con = sqlite3.connect(src or DB_PATH)
    dst_con = sqlite3.connect(dst)
    try:
        with dst_con:
            src_con.backup(dst_con)
    finally:
        dst_con.close()
        src_con.close()


def backup_existing(prefix: str = "prerebuild") -> Path | None:
    """Back up the live DB under the lifecycle-specific restore-point class.

    Direct rebuild/verify backups are diagnostics and must not outrank the
    pre-update DB that pairs with ``engine.ref.prev`` during rollback.
    """
    if not DB_PATH.exists():
        return None
    if prefix not in {"prerebuild", "preupdate"}:
        raise ValueError(f"unsupported DB backup prefix: {prefix}")
    target = backup_dir()
    if prefix == "prerebuild":
        _promote_legacy_update_restore_point(target)
    # Recovery may have just rejected a damaged backup from this same second.
    stamp = "%Y%m%d_%H%M%S_%f" if prefix == "preupdate" else "%Y%m%d_%H%M%S"
    ts = datetime.now().strftime(stamp)
    dst = target / f"shell_db.{prefix}.{ts}.db"
    backup_db(dst)
    # Refuse conflicts before pruning and confirm selection before migration.
    if prefix == "preupdate":
        _require_preupdate_backup(dst)
    prune_backups(f"shell_db.{prefix}", target)
    if prefix == "preupdate":
        _require_preupdate_backup(dst)
    print(f"rebuild: backed up existing DB -> {dst}")
    return dst


def _remove_database(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)


def validate_foreign_keys(path: Path) -> None:
    """Refuse a candidate with the exact first orphan named."""
    con = db_driver.connect(path)
    try:
        violations = con.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            table, rowid, parent, fk_id = violations[0]
            raise SystemExit(
                "rebuild: foreign-key check failed: "
                f"table {table} row {rowid} references {parent} (fk {fk_id}) "
                "— outgoing DB and backup preserved")
        # Make the candidate main file self-contained before its atomic rename.
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    finally:
        con.close()


USAGE = "usage: ./sc rebuild [--no-backup]"

HELP = f"""{USAGE}

Rebuild the engine DB from schema.sql + migrations/ + the active snapshot.
The outgoing DB is backed up first, then atomically replaced by a validated
candidate.

  --no-backup  skip the pre-rebuild backup of the outgoing DB
  -h, --help   print this help and exit without reading or writing any state"""


def parse_args(argv: list[str]) -> bool:
    """Return no_backup, print help, or reject — touching NO state.

    Spec #67: rebuild used to interpret arguments only after it had read the
    schema, carried the outgoing keys and taken a
    backup, so `./sc rebuild --help` and every typo ran a real rebuild. The
    whole argument contract lives here, ahead of all of it, and this function
    opens no database and touches no path.

    Help wins over any action flag and over an unknown token (req 7): it
    asserts nothing about the instance, so there is no state in which it can
    fail — and nothing it prints can degrade into a rebuild.
    """
    if "-h" in argv or "--help" in argv:
        print(HELP)
        raise SystemExit(0)
    unknown = [arg for arg in argv if arg != "--no-backup"]
    if unknown:
        print(f"rebuild: unknown argument '{unknown[0]}' ({USAGE})",
              file=sys.stderr)
        raise SystemExit(2)
    return "--no-backup" in argv


def _main_under_lease(no_backup: bool) -> int:

    schema = SCHEMA_SQLITE
    if not schema.exists():
        sys.exit(f"rebuild: missing {schema}")

    keys = read_existing_keys()
    if not no_backup:
        backup_existing()

    candidate = Path(str(DB_PATH) + ".rebuild")
    _remove_database(candidate)
    try:
        con = db_driver.connect(candidate)
        try:
            con.executescript(schema.read_text())
            con.commit()
            print("rebuild: schema.sql applied")
        finally:
            con.close()

        migrate_mod.migrate(str(candidate))

        snap = snapshot_path()
        if snap.exists():
            con = db_driver.connect(candidate)
            try:
                con.executescript(snap.read_text())
                con.commit()
                print(f"rebuild: loaded {display_path(snap)}")
            finally:
                con.close()
        else:
            print(f"rebuild: no {display_path(SNAPSHOT)} — built empty "
                  "(no per-instance content).")

        # A snapshot from before immutable governing bodies omits the new
        # columns.  Its rows load into the legacy lane; recover a body only
        # when the loaded document still proves the bound hash.
        con = db_driver.connect(candidate)
        try:
            migrate_mod.reconcile_governing_revision_evidence(con)
            con.commit()
        finally:
            con.close()

        # A downstream snapshot may predate the tombstone registry and reinsert
        # retired rows after the cleanup migration was stamped. Validate the
        # authored namespace, then reconcile the loaded candidate before any
        # retire-list, key, FK, or publication step.
        con = db_driver.connect(candidate)
        try:
            seed_skills.validate_upstream_skill_namespace(
                seed_skills.seeded_skill_names())
            dev_kit_upgraded = seed_skills.reconcile_dev_kit_starter(con)
            reconciled = seed_skills.reconcile_tombstoned_skills(con)
            flipped = seed_skills.apply_retired(con)
            pack_changes = seed_skills.reconcile_standard_flavor_packs(con)
            # An older snapshot can reload shells and role configuration of a
            # flavor retired after it was written (migration 0300 already ran
            # on the empty candidate). Re-apply the same soft retirement.
            retired = flavor_retirement.retire_flavors(con)
            con.commit()
        finally:
            con.close()
        if any(retired.values()):
            print(f"rebuild: retired flavors converged ({retired})")
        if reconciled.changed_names:
            print(
                "rebuild: tombstoned skills removed "
                f"({', '.join(reconciled.changed_names)}; "
                f"{reconciled.grant_count} grant(s))"
            )
        if dev_kit_upgraded:
            print("rebuild: upgraded untouched legacy dev_kit starter")
        if flipped:
            print(f"rebuild: fork retire list applied ({', '.join(flipped)})")
        if pack_changes:
            print(f"rebuild: standard flavor grants reconciled ({pack_changes})")

        # Re-attach carried keys and mint only what remains absent on the
        # candidate. The outgoing DB stays untouched until every load and
        # integrity check has succeeded.
        restored = restore_keys(keys, candidate)
        if restored:
            print(f"rebuild: preserved {restored} shell api_key(s)")
        backfill_shell_api_keys.backfill(str(candidate))
        validate_foreign_keys(candidate)
    except BaseException:
        _remove_database(candidate)
        raise

    # The candidate is closed, checkpointed, and valid. Remove stale sidecars
    # belonging to the outgoing inode, then atomically replace only now.
    for suffix in ("-wal", "-shm"):
        Path(str(DB_PATH) + suffix).unlink(missing_ok=True)
    candidate.replace(DB_PATH)
    for suffix in ("-wal", "-shm"):
        Path(str(candidate) + suffix).unlink(missing_ok=True)

    private_state = instance_state._bound_private_state(ENGINE)
    if private_state is not None and DB_PATH == private_state.database:
        state_relocation.ensure_database_generation(private_state)

    try:
        map_repo.main()
    except SystemExit as e:
        print(f"rebuild: map skipped ({e}) — run `./sc map` once the repo is ready")
    except Exception as e:  # noqa: BLE001
        print(f"rebuild: map failed ({e}) — run `./sc map`")

    size_kb = DB_PATH.stat().st_size / 1024
    print(f"rebuild: done -> {display_path(DB_PATH)} ({size_kb:.0f} KB)")
    return 0


def main(argv: list[str], *, lease_held: bool = False) -> int:
    no_backup = parse_args(argv)
    try:
        state_relocation.require_bound_sandbox_state(ENGINE, creating=True)
    except state_relocation.RelocationError as exc:
        sys.exit(f"rebuild: {exc}")
    # Rebuild is not relocation recovery: it must never publish a third DB
    # while a verified relocation candidate awaits adoption.
    instance_state.active_database_path(ENGINE)
    if lease_held:
        state_relocation.refuse_live_database_owners(DB_PATH)
        return _main_under_lease(no_backup)
    state = instance_state.maintenance_state(ENGINE)
    with state_relocation.exclusive_maintenance(state, command="rebuild"):
        state_relocation.refuse_live_database_owners(DB_PATH)
        return _main_under_lease(no_backup)


if __name__ == "__main__":
    from cli_entry import run_cli

    raise SystemExit(run_cli(main, sys.argv[1:]))
