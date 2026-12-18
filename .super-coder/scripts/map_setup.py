#!/usr/bin/env python3
"""Update seam kept under its old filename: finish the update, wire git hooks.

The repository map is gone; this file no longer maps anything. It survives
because ``sc update`` runs the updater already installed in a fork, and every
updater since the map shipped launches the freshly materialized
``map_setup.py`` as a fresh process near the end of the update. That launch is
the one place newly materialized code runs inside an old update, so this file
keeps exactly two jobs:

    1. completes any one-time legacy update bridge materialized by an older
       updater process (``update_compat.py``)
    2. points ``core.hooksPath`` at .super-coder/hooks/ and makes the hooks
       executable, so the branch guard, commit attribution and preview hooks
       keep firing (idempotent)

It has no ``sc`` verb. ``./sc install`` and ``./sc update`` run it.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

ENGINE = Path(__file__).resolve().parents[1]
HOME_ROOT = ENGINE.parent
HOOKS_DIR = ENGINE / "hooks"
# core.hooksPath must be ABSOLUTE. Git interprets a relative hooksPath against
# the *current working directory* — which in a linked worktree is the worktree
# root, where a fork's gitignored .super-coder/ does NOT exist. So a relative
# value made every git hook (pre-commit guard, post-commit preview URL, the
# prepare-commit-msg attribution) silently no-op in exactly the shell
# worktrees they target. core.hooksPath is a per-clone setting (.git/config,
# uncommitted) re-applied by this script on every install/update, so an absolute
# host path costs nothing in portability and resolves from every worktree.
HOOKS_ABS = str(HOOKS_DIR)

sys.path.insert(0, str(ENGINE / "scripts"))

# Updaters before #1905 import this module after materializing and call
# `map_setup.map_repo.main()` on their macOS Docker release path. Nothing maps
# any more; answering success lets that old update finish.
map_repo = SimpleNamespace(main=lambda: 0)


def run_update_compat() -> None:
    """Run the newly materialized update bridge before hook wiring.

    A fork updates by executing its currently installed ``update.py`` and then
    replacing the engine files beneath that process. The parent Python module
    therefore cannot execute update logic introduced by the release it just
    materialized. Legacy updaters already launch ``map_setup.py`` as a fresh
    process near the end of every update, making this the compatibility seam
    where newly materialized code can finish that first adoption run.

    The bridge reconciles owner-private engine state and host registrations.
    Other shells only need hook wiring. Whether the caller
    maintains the instance is resolved from its bearer token by
    ``engine_identity`` (the check engine SQL and serialization share):
    install, update and the host operator carry no shell token and run the
    bridge, as does Admin; any other launched shell skips it, and says so.
    """
    if os.environ.get("SC_SANDBOX"):
        print("map-setup: skipped the owner update bridge — it reconciles "
              "host-owned engine state, which the sandbox does not hold; "
              "hook wiring continues.")
        return
    if os.environ.get("SC_API_TOKEN"):
        import engine_identity

        if not engine_identity.resolve().maintains_instance:
            print("map-setup: skipped the owner update bridge — it reconciles "
                  "owner-private engine state that only Admin or the host "
                  "operator maintains, and this launched shell is neither; "
                  "hook wiring continues.")
            return
    script = ENGINE / "scripts" / "update_compat.py"
    if not script.is_file():
        return
    result = subprocess.run([sys.executable, str(script)], check=False)
    if result.returncode != 0:
        raise SystemExit("map-setup: legacy update compatibility phase failed")


def _is_git_repo() -> bool:
    return subprocess.run(
        ["git", "-C", str(HOME_ROOT), "rev-parse", "--is-inside-work-tree"],
        capture_output=True, text=True).returncode == 0


def wire_hooks() -> bool:
    """Point git at the tracked hooks dir + ensure the hooks are executable.
    Returns True if the wiring is in place, False if it couldn't be (not a git
    repo / no hooks dir)."""
    if not HOOKS_DIR.is_dir():
        print(f"map-setup: no hooks dir at {HOOKS_ABS} — skipping hook wiring")
        return False
    hooks = sorted(p for p in HOOKS_DIR.iterdir() if p.is_file())
    for h in hooks:
        os.chmod(h, os.stat(h).st_mode | 0o111)
    if not _is_git_repo():
        print("map-setup: not a git repo — hooks left unwired")
        return False
    subprocess.run(
        ["git", "-C", str(HOME_ROOT), "config", "core.hooksPath", HOOKS_ABS],
        check=True)
    print(f"map-setup: core.hooksPath -> {HOOKS_ABS} "
          f"({len(hooks)} hook(s): {', '.join(h.name for h in hooks)})")
    return True


USAGE = ("usage: map_setup.py — finish the update bridge and wire the git hooks "
         "(core.hooksPath); install and update run it")


def main(argv: list[str]) -> int:
    # Decide help and typos before any setup phase is reachable (issue #1659).
    if argv in (["-h"], ["--help"]):
        print(USAGE)
        return 0
    if argv:
        print(f"map-setup: unknown argument '{argv[0]}' (-h for usage)", file=sys.stderr)
        return 2
    run_update_compat()
    wire_hooks()
    return 0


if __name__ == "__main__":
    from cli_entry import run_cli

    raise SystemExit(run_cli(main, sys.argv[1:]))
