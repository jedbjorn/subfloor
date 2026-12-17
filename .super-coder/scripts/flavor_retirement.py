#!/usr/bin/env python3
"""Retired shell flavors and their non-destructive convergence.

Kept dependency-free so rebuild, update and the shell factory can share it
without importing the launch stack.
"""
from __future__ import annotations

# Flavors the engine once shipped and has retired. No template exists, so no
# shell of one can be created, selected, or launched; existing shells stay as
# soft-deleted history (rows, memory, messages, conversations and worktrees are
# kept). Migration 0300 converges a migrated DB; retire_flavors() repeats that
# after a rebuild loads an older snapshot and on every update reconcile.
RETIRED_FLAVORS = frozenset({"cartographer"})


def retire_flavors(con) -> dict[str, int]:
    """Converge retired flavors: soft-delete their active shells and drop the
    role configuration (launch defaults, shared skill pack) that would
    otherwise resurface a flavor with no template. Never deletes a shell row
    or anything that hangs off one. Idempotent. Caller commits."""
    counts = {"shells": 0, "flavor_defaults": 0, "flavor_skills": 0}
    tables = {
        r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "shells" not in tables:
        return counts
    retired = sorted(RETIRED_FLAVORS)
    marks = ",".join("?" * len(retired))
    counts["shells"] = con.execute(
        f"UPDATE shells SET is_deleted=1 WHERE flavor IN ({marks}) "
        "AND COALESCE(is_deleted,0)=0", retired).rowcount
    for table in ("flavor_defaults", "flavor_skills"):
        if table in tables:
            counts[table] = con.execute(
                f"DELETE FROM {table} WHERE flavor IN ({marks})",
                retired).rowcount
    return counts
