"""Prove on macOS that no other live process holds the engine database open.

macOS has no /proc, so the maintenance gate reads ownership from lsof. One
probe is a single instant, which is unreliable in two ways beside a runtime
that was stopped a moment ago:

* a service or helper that is still exiting holds the file for a moment more;
* SQLite removes the -wal and -shm sidecars when the last connection closes,
  so a sidecar listed here can be gone when lsof stats it, which lsof reports
  as an error.

The gate therefore re-probes for a short bounded period. What it guarantees:

* It passes only when the latest probe shows no other owner AND every process
  that any probe in this call named has exited. A process that was seen
  holding the database and is still running is a live owner even if it has
  let go for the moment: one that reopens the file every few hundred
  milliseconds is refused, never waited out.
* A probe error, an unknown lsof status or unreadable output is never read as
  "no owner". It is probed again, and refused if it lasts.
* A refusal names each live owner by pid and command, or the probe's status
  and error text. A pass that had to wait says on stderr what it waited for.

Only the executable and first argument of another process are printed, with
the home directory shown as ~: later arguments can carry secrets.

This module stands apart from state_relocation on purpose. The first update
from an older engine keeps that engine's state_relocation loaded for the whole
run, but imports snapshot.py fresh from the new floor; snapshot.py reaches the
current gate through this module (see snapshot._refuse_live_database_owners).
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

LSOF = "/usr/sbin/lsof"
PS = "/bin/ps"
DATABASE_SUFFIXES = ("", "-wal", "-shm", "-journal")
# How long the gate waits for a just-stopped process to exit, or for a probe
# error to clear, before it refuses.
SETTLE_SECONDS = 5.0
PROBE_INTERVAL = 0.25
PROBE_TIMEOUT = 10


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


def _without_home(text: str) -> str:
    home = os.path.expanduser("~")
    return text.replace(home, "~") if len(home) > 1 else text


def _command(pid: int) -> str:
    """The executable and at most the first argument of `pid`."""
    try:
        result = subprocess.run(
            [PS, "-ww", "-p", str(pid), "-o", "command="],
            capture_output=True, text=True, check=False, timeout=PROBE_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return "command unavailable"
    words = result.stdout.split()
    if not words:
        return "command unavailable"
    return _without_home(" ".join(words[:2]))


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        # Not ours to signal, or not knowable: it has not been shown to exit.
        return True
    return True


def _refusal(found: Probe, named: list[int], commands: dict[int, str]) -> str:
    advice = "stop the repo runtime with ./sc down and retry"
    if named:
        owners = "; ".join(
            f"pid {pid}: {commands[pid]}, "
            + (
                "holding it open at the last probe"
                if pid in found.owners
                else "not holding it at the last probe but still running"
            )
            for pid in named
        )
        detail = (
            f" (the last probe also reported {found.unproven})" if found.unproven else ""
        )
        return (
            "runtime_active: a live process still owns the canonical database "
            f"({owners}){detail}; {advice}"
        )
    return (
        "runtime_active: could not prove exclusive database ownership "
        f"({found.unproven}); {advice}"
    )


def _settled(waited: float, commands: dict[int, str], error: str | None) -> str:
    saw = [f"pid {pid} ({command}) held it and has exited" for pid, command in commands.items()]
    if error is not None:
        saw.append(f"a probe reported {error}")
    return (
        f"database ownership: proven after waiting {waited:.1f}s; " + "; ".join(saw)
    )


def refuse(
    database: Path,
    *,
    settle_seconds: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Raise MaintenanceBusy unless no other live process owns the database."""
    # Imported here because state_relocation imports this module, and so a
    # first update from an older engine raises the class its updater catches.
    import state_relocation

    targets = tuple(Path(str(database) + suffix) for suffix in DATABASE_SUFFIXES)
    started = clock()
    deadline = started + (SETTLE_SECONDS if settle_seconds is None else settle_seconds)
    # Every pid a probe named, with the command it had when first seen.
    commands: dict[int, str] = {}
    error: str | None = None
    while True:
        found = probe(targets)
        for pid in found.owners:
            if pid not in commands:
                commands[pid] = _command(pid)
        if found.unproven is not None:
            error = _without_home(found.unproven)
            found = Probe(found.owners, error)
        running = [pid for pid in commands if pid in found.owners or _alive(pid)]
        if found.exclusive and not running:
            if commands or error is not None:
                print(_settled(clock() - started, commands, error), file=sys.stderr)
            return
        if clock() >= deadline:
            raise state_relocation.MaintenanceBusy(_refusal(found, running, commands))
        sleep(PROBE_INTERVAL)
