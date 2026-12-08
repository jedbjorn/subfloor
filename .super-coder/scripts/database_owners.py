"""Prove on macOS that no other live process holds the engine database open.

macOS has no /proc, so the maintenance gate reads ownership from lsof. One
probe is a single instant, and three things make a single instant unreliable
beside a runtime that was stopped a moment ago:

* a service or helper that is still exiting, or a short reader, holds the
  file for a fraction of a second;
* SQLite removes the -wal and -shm sidecars when the last connection closes,
  so a sidecar listed here can be gone when lsof stats it, which lsof reports
  as an error;
* lsof exits 1 both for "nothing has these files open" and for a real error,
  and prints descriptor lines beside each pid.

The gate therefore re-probes for a short bounded period and passes only on a
probe that proves no other owner. It never treats a probe error as "no owner".
When it refuses, the message names what the last probe found.

This module stands apart from state_relocation on purpose. The first update
from an older engine keeps that engine's state_relocation loaded for the whole
run, but imports snapshot.py fresh from the new floor; snapshot.py reaches the
current gate through this module (see snapshot._refuse_live_database_owners).
"""
from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

LSOF = "/usr/sbin/lsof"
PS = "/bin/ps"
DATABASE_SUFFIXES = ("", "-wal", "-shm", "-journal")
# How long a refusal waits for a just-stopped runtime or a short reader to let
# go. A process that really owns the database is still refused after this.
SETTLE_SECONDS = 5.0
PROBE_INTERVAL = 0.25
PROBE_TIMEOUT = 10
# A framework Python alone is over 120 characters; keep the script after it.
COMMAND_LIMIT = 400


@dataclass(frozen=True)
class Probe:
    """What one lsof pass established about the database files."""

    owners: tuple[int, ...] = ()
    unproven: str | None = None

    @property
    def exclusive(self) -> bool:
        return not self.owners and self.unproven is None


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _other_owners(stdout: str) -> tuple[tuple[int, ...], str | None]:
    """Read `lsof -Fp` output: a `p<pid>` line, then that pid's `f<fd>` lines."""
    owners: list[int] = []
    seen_process = False
    for line in stdout.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            seen_process = True
            pid = int(line[1:])
            if pid != os.getpid() and pid not in owners:
                owners.append(pid)
        elif line.startswith("f") and seen_process:
            continue
        else:
            return tuple(owners), line
    return tuple(owners), None


def probe(targets: Iterable[Path]) -> Probe:
    existing = [str(path) for path in targets if path.exists()]
    if not existing:
        return Probe()
    try:
        result = subprocess.run(
            [LSOF, "-nP", "-w", "-Fp", "--", *existing],
            capture_output=True, text=True, check=False, timeout=PROBE_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return Probe(unproven=f"lsof could not run: {_one_line(str(exc))}")
    owners, unread = _other_owners(result.stdout)
    stderr = _one_line(result.stderr)
    if unread is not None:
        return Probe(owners, f"lsof exit {result.returncode} printed an unreadable line {unread!r}")
    if result.returncode not in (0, 1) or stderr:
        return Probe(owners, f"lsof exit {result.returncode}: {stderr or 'no error text'}")
    if result.returncode == 0 and not result.stdout.strip():
        # Exit 0 means every named file is open somewhere, so an empty
        # listing contradicts itself.
        return Probe(owners, "lsof exit 0 named no process")
    # Exit 1 with no error text means at least one named file is open nowhere;
    # any pid that was listed is still an owner.
    return Probe(owners)


def _command(pid: int) -> str:
    try:
        result = subprocess.run(
            [PS, "-ww", "-p", str(pid), "-o", "command="],
            capture_output=True, text=True, check=False, timeout=PROBE_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return "command unavailable"
    command = _one_line(result.stdout)
    if not command:
        return "command unavailable; the process may have exited"
    if len(command) > COMMAND_LIMIT:
        command = command[:COMMAND_LIMIT] + "…"
    return command


def describe(found: Probe) -> str:
    """The refusal text for a probe that did not prove exclusive ownership."""
    advice = "stop the repo runtime with ./sc down and retry"
    if found.owners:
        named = "; ".join(f"pid {pid}: {_command(pid)}" for pid in found.owners)
        detail = f" (the probe also reported {found.unproven})" if found.unproven else ""
        return (
            "runtime_active: a live process still owns the canonical database "
            f"({named}){detail}; {advice}"
        )
    return (
        "runtime_active: could not prove exclusive database ownership "
        f"({found.unproven}); {advice}"
    )


def refuse(
    database: Path,
    *,
    settle_seconds: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Raise MaintenanceBusy unless a probe proves no other process owns the DB."""
    # Imported here because state_relocation imports this module, and so a
    # first update from an older engine raises the class its updater catches.
    import state_relocation

    targets = tuple(Path(str(database) + suffix) for suffix in DATABASE_SUFFIXES)
    deadline = clock() + (SETTLE_SECONDS if settle_seconds is None else settle_seconds)
    while True:
        found = probe(targets)
        if found.exclusive:
            return
        if clock() >= deadline:
            raise state_relocation.MaintenanceBusy(describe(found))
        sleep(PROBE_INTERVAL)
