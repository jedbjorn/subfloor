#!/usr/bin/env python3
"""Render DB content to disk on demand.

Wraps `render/flat.py`. The boot launcher (`run.py`) calls the render functions
directly for the chosen shell; this CLI is the standalone entry the sc dispatcher and
the dispatcher uses.

Usage:
    python3 .super-coder/scripts/render.py flat              # local ignored _sc files
    python3 .super-coder/scripts/render.py skills <shortname> # .claude/skills/ for a shell
    python3 .super-coder/scripts/render.py all <shortname>    # both
"""
from __future__ import annotations

import sys
from pathlib import Path

ENGINE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ENGINE / "render"))
sys.path.insert(0, str(ENGINE / "scripts"))
import artifact_policy
import db_driver
import flat
import instance_state
import skill_projection
from _serialize_guard import require_admin
from seed_skills import sync_engine_skills

# Resolved when a render opens the DB, never at import: `sc skill` imports
# this module from seats that cannot read the private state root
# (#1493). Tests may pin it.
DB_PATH: Path | None = None


def _db_path() -> Path:
    if DB_PATH is not None:
        return DB_PATH
    return instance_state.active_database_path(ENGINE)


def _open():
    db_path = _db_path()
    if not db_path.exists() or db_path.stat().st_size == 0:
        sys.exit(f"render: no usable DB at {db_path} — run `./sc rebuild` first.")
    return db_driver.connect(db_path)


def _resolve_shell(con, shortname: str):
    row = con.execute(
        "SELECT shell_id, shortname, flavor FROM shells "
        "WHERE shortname=? AND COALESCE(is_deleted,0)=0",
        (shortname,),
    ).fetchone()
    if row is None:
        sys.exit(f"render: no shell '{shortname}'")
    return row


def _heal_fresh(con) -> None:
    """Self-heal stale engine skills BEFORE rendering the local mirror.

    Rendering from a DB whose engine skills lag assets/skills/ is exactly how a
    shipped skill body silently gets deleted from the local `_sc` mirror.
    Rather than refuse, we repair the cache from assets first (the same heal the
    launcher runs at boot), so the mirror is always rendered from current engine
    skills. Project-local skills are untouched. A no-op on a fresh DB."""
    healed = sync_engine_skills(con)
    if healed:
        print(f"render: self-healed {len(healed)} stale engine skill(s) "
              f"from assets/skills/ → {', '.join(healed)}")


def _report(label: str, summary: dict) -> None:
    w, s = len(summary["written"]), len(summary["skipped"])
    print(f"render {label}: {w} changed, {s} unchanged")
    for p in summary["written"]:
        marker = "+" if p.exists() else "-"
        print(f"  {marker} {p.relative_to(flat.REPO_ROOT)}")


def persist_visibility(con) -> dict:
    """Persist the ignored flat DB projection for an authorized mutation."""
    artifact_policy.prepare_local_state()
    return flat.render_visibility(con)


def main(argv: list[str]) -> int:
    if not argv:
        sys.exit(__doc__)
    mode = argv[0]
    if mode in ("flat", "all"):
        # Refuse before opening the shared DB, not after.
        require_admin("render flat")
    con = _open()
    try:
        if mode == "flat":
            _heal_fresh(con)
            _report("flat", persist_visibility(con))
        elif mode in ("skills", "all"):
            if len(argv) < 2:
                sys.exit(f"render: `{mode}` needs a shell shortname")
            if mode == "all":
                _heal_fresh(con)
                _report("flat", persist_visibility(con))
            shell = _resolve_shell(con, argv[1])
            checkout = skill_projection.shell_checkout(
                shell["shortname"], shell["flavor"]
            )
            if not checkout.is_dir():
                sys.exit(
                    f"render: shell checkout {checkout} does not exist — launch "
                    f"{shell['shortname']} once before rendering its skills"
                )
            summary = skill_projection.reconcile_shell(
                con,
                shell["shell_id"],
                checkout,
                ensure_dirs=skill_projection.managed_skill_dirs(),
                seats=skill_projection.live_seat_resolver()(
                    shell["shortname"], shell["flavor"]
                ),
            )
            _report(f"skills[{argv[1]}]", summary)
        else:
            sys.exit(f"render: unknown mode '{mode}' (flat | skills <shell> | all <shell>)")
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    from cli_entry import run_cli

    raise SystemExit(run_cli(main, sys.argv[1:], native_database=ENGINE))
