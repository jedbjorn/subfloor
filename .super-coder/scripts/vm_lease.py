#!/usr/bin/env python3
"""Host-wide lease for a libvirt test domain shared by several forks.

Every fork's VM broker runs on the same host. Brokers that target the same
domain share one lease file, so only one fork at a time can change the guest.
A fork claims the lease with its first mutating verb and each later verb
extends it. `sc vm stop`, `sc vm reset --off` and `sc vm lease give` release
it. An idle lease expires, so a crashed session blocks other forks for its
remaining time at most.

The owner is the fork's directory name, decided on the host. A sandbox names
an action, never an owner. Other host tools may share the same file format:

    {"guest", "owner", "task", "since", "expires"}   (ISO 8601, UTC)

The directory is $SC_VM_LEASE_DIR, else $XDG_STATE_HOME/subfloor/vm-lease.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import re
from pathlib import Path

import ports

IDLE_MINUTES = 60       # a mutating verb keeps the lease at least this long
SESSION_MINUTES = 120   # mcp up and an explicit take without --for
LONGEST_MINUTES = 480
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def directory() -> Path:
    if os.environ.get("SC_VM_LEASE_DIR"):
        return Path(os.environ["SC_VM_LEASE_DIR"])
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(state) / "subfloor" / "vm-lease"


def fork_owner() -> str:
    """The fork's directory name: rst-c, find-it, dos-arch."""
    return re.sub(r"[^a-z0-9._-]", "-", ports.REPO_ROOT.name.lower())[:40] or "fork"


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(microsecond=0)


def _path(domain: str) -> Path:
    if not _NAME.fullmatch(domain or ""):
        raise ValueError("domain name is not a plain libvirt name")
    return directory() / f"{domain}.lease"


@contextlib.contextmanager
def _mutex():
    folder = directory()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(folder / ".mutex", "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _log(action: str, owner: str, task: str, note: str = "") -> None:
    fields = [_now().isoformat(), action, owner, task, note]
    line = "\t".join(" ".join(str(x).split()) for x in fields)
    with open(directory() / "lease.log", "a") as handle:
        handle.write(line + "\n")


def _write(domain: str, lease: dict) -> None:
    path = _path(domain)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(lease) + "\n")
    os.replace(temp, path)


def read(domain: str) -> dict | None:
    try:
        lease = json.loads(_path(domain).read_text())
    except FileNotFoundError:
        return None
    lease["expired"] = dt.datetime.fromisoformat(lease["expires"]) <= _now()
    return lease


def describe(lease: dict) -> str:
    until = dt.datetime.fromisoformat(lease["expires"]).astimezone()
    return f"{lease['owner']} ({lease['task']}, until {until:%H:%M %Z})"


def claim(domain: str, owner: str, task: str, minutes: int = IDLE_MINUTES,
          replace_task: bool = False) -> tuple[bool, dict]:
    """Take a free or expired lease, or extend our own. Never shorten it.

    Returns (True, lease) or (False, the other holder's lease).
    """
    minutes = max(1, min(int(minutes), LONGEST_MINUTES))
    task = " ".join(str(task).split())[:200] or "sc vm"
    with _mutex():
        current = read(domain)
        if current and not current["expired"] and current["owner"] != owner:
            return False, current
        until = _now() + dt.timedelta(minutes=minutes)
        if current and not current["expired"]:
            mine = current
            mine["expires"] = max(
                dt.datetime.fromisoformat(mine["expires"]), until
            ).isoformat()
            if replace_task:
                mine["task"] = task
        else:
            if current:
                _log("expired", current["owner"], current["task"], f"taken by {owner}")
            mine = {"guest": domain, "owner": owner, "task": task,
                    "since": _now().isoformat(), "expires": until.isoformat()}
            _log("take", owner, task, f"until {mine['expires']}")
        mine.pop("expired", None)
        _write(domain, mine)
        return True, mine


def give(domain: str, owner: str, note: str = "") -> bool:
    """Release our lease. False when another owner holds it."""
    with _mutex():
        current = read(domain)
        if not current:
            return True
        if current["owner"] != owner and not current["expired"]:
            return False
        _path(domain).unlink()
        _log("give", owner, current["task"], note or "released")
        return True
