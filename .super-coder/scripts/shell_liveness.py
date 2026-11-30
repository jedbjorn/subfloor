#!/usr/bin/env python3
"""Shell-liveness snapshot — which shells have a LIVE harness session right now,
read straight from the OS in one pass from a single vantage. The read-side
companion to git_cleanup: before the admin touches another shell's worktree it
must know that shell is dormant.

Why the OS and not the DB: there is no liveness flag in shell_db.db
(shell_memory_archives carries only a date), and run.py ends in
`os.chdir(work_dir); os.execvpe(...)` — the launcher BECOMES the harness, cwd
pinned to the shell's worktree, leaving no exit hook to clear a bool. A persisted
flag would go stale on `kill -9` or reboot. That same exec hands us a clean,
self-cleaning signal instead: a live harness process is one whose cwd sits inside
a worktree. The process dies → the signal vanishes. No cron, no persistence, no
staleness window. The scan is reporting only, by design — like git_hygiene.py,
it surfaces state and never mutates. The one mutating verb, `release`, kills
the exact holders an operator has already been shown and confirmed.

Mechanism (Linux): scan /proc/<pid>/{comm,cwd}. A process whose comm is one of the
fork's harness comm values (adapters/*/adapter.json `launch[0]`,
`headless.launch[0]`, and `comm_aliases` — see harness_binaries) and whose cwd is
under THIS repo is a live shell session:
  • cwd == repo root            → the admin itself (the one shell that boots in
                                  root, not a worktree)
  • cwd under .sc-worktrees/<n> → the shell whose shortname.lower() == <n>

The admin runs this (directly or as a child of its own harness), and its OWN
session is positively identified only when the PPID walk finds a harness
ancestor whose cwd is the repo root. Host launchers may hide that ancestor; in
that case admin presence is indeterminate and cleanup fails closed. When Admin
is positively present, the gate is about OTHER shells.

Permissions: /proc/<pid>/cwd is readable only for same-user processes. A harness
owned by another OS user is counted but unreadable → `indeterminate`. When
`indeterminate > 0` the admin must NOT assume all-clear — surface instead. A
ZOMBIE harness is excluded before that question is asked: it kept its comm but
has already exited, so counting it would pin `indeterminate` — and with it the
cleanup gate — on a process that is gone.

Orphans: closing a terminal window does not reliably kill the harness on every
host — the session survives, holds its shell's one-session slot, and blocks
every headless boot of that shell until someone kills it by hand. Each process
is therefore classified (`orphaned`): 'tty-gone' (had a controlling terminal;
the pty vanished — the window closed under it), 'detached' (no controlling
TTY and reparented to init — its spawning session is gone), 'client-gone' (its
enter lease was released — the `docker exec` client that attached it is gone),
or None (normal).
"Vanished" is asked in the PROCESS's mount namespace (/proc/<pid>/root<tty>),
never the scanner's: a container-hosted session's pty lives in the container's
devpts, so testing the bare path from the host answers about a different device
and turns live work into a false orphan.
'client-gone' exists because a sandbox `enter` session is invisible to both
lineage signals (issue #1599): its parent is the containerd shim, never init,
and the shim keeps the container's pty open after the `docker exec` client
disconnects, so the device never vanishes. The host client therefore holds a
flock on a lease file in the shared checkout (dispatch.sh sc_enter_lease) and
names it in the session's SC_ENTER_LEASE; the kernel drops that lock the moment
the client dies, from any vantage that shares the bind mount.
Classification is reporting only — an orphan may still be mid-work (a merge,
a suite), so the scan never kills on a verdict. A busy slot is released only by
an operator who was warned and confirmed there is no running work: the GUI's
shell-release call and the interactive boot prompt both call `release` with
the pid + start-ticks identities they displayed.

Launch claims (spec #76 H-25): lineage cannot answer for a generic headless
shell. It is detached from birth — no controlling TTY, launcher gone — so
'detached' describes how it was STARTED, not whether it is working, and between
relaunches no process holds the worktree at all. `run.record_launch` therefore
records the pid each headless boot is about to become (`shell_launch_records`),
and this scan tests THAT pid — identity by pid + start ticks, plus its worktree
hold — never its parentage. A claimed pid is never an orphan; `orphan` now means
a pid holding a worktree that no launch record claims, i.e. a true remnant. A
claim whose process is gone is `expected_absent`, which is not `available`:
the difference between "nobody launched anything here" and "a launch claimed
this shell and its worker is missing".

Browser turns: the engine launches its own harness process for a GUI
conversation — a child of the API server, cwd in the shell's worktree, i.e.
indistinguishable from a CLI session by cwd alone. Joined against
`active_shell_chats` and `conversation_runs` by pid + start ticks it becomes a
NAMED hold (`browser_conversation`, `browser_sessions`, and `session_state`'s
'browser'), so a consumer can point at the conversation instead of refusing the
shell with nothing to show. `lingering` marks the process whose run already
finished — alive past its own terminal.

Darwin gets the same process identity, command name and cwd from libproc.
An adopted process without a controlling terminal is a detached candidate.

Run standalone:
    python3 .super-coder/scripts/shell_liveness.py            # JSON
    python3 .super-coder/scripts/shell_liveness.py --text     # human table
"""
from __future__ import annotations

import fcntl
import json
import os
import select
import signal
import sqlite3
import sys
import time
from pathlib import Path

import instance_state
import process_identity

ENGINE = Path(__file__).resolve().parents[1]
REPO_ROOT = ENGINE.parent
ADAPTERS = ENGINE / "adapters"
DB_PATH = instance_state.active_database_path(ENGINE)
PROC = Path("/proc")

_FALLBACK_BINS = {"claude", "codex", "opencode", "vibe", "kimi"}

# A conversation run in one of these states is finished; a process still holding
# its identity is LINGERING — alive after its run's terminal.
_TERMINAL_RUN_STATES = ("succeeded", "failed", "cancelled", "unknown")


def harness_binaries() -> set[str]:
    """The comm values a live harness of this fork can present, from
    adapters/*/adapter.json: `launch[0]`, `headless.launch[0]`, and the optional
    `comm_aliases` list.

    Why aliases: comm is the RUNTIME name, which a harness may set for itself
    (PR_SET_NAME) rather than inherit from its launch binary. `kimi` execs
    /usr/local/bin/kimi and then renames itself `kimi-code`, so matching launch
    names alone made a live kimi worker invisible — and an invisible worker
    projects as "available", the wrong failure direction for a badge whose job
    is to stop the operator double-booking a shell.

    /proc/<pid>/comm is truncated to 15 chars, so the expected set is truncated
    to match: a longer declared alias still compares against what the kernel
    actually reports. Duplicate aliases across adapters are harmless — this is a
    set. An adapter dir with no adapter.json contributes nothing, leaving the
    fallback set as the floor exactly as before."""
    bins: set[str] = set()
    if ADAPTERS.is_dir():
        for d in ADAPTERS.iterdir():
            cfg = d / "adapter.json"
            if not cfg.is_file():
                continue
            try:
                spec = json.loads(cfg.read_text())
            except (json.JSONDecodeError, OSError):
                continue
            launches = [spec.get("launch") or [],
                        (spec.get("headless") or {}).get("launch") or []]
            for launch in launches:
                if launch:
                    bins.add(Path(launch[0]).name)
            for alias in spec.get("comm_aliases") or []:
                if alias:
                    bins.add(Path(alias).name)
    bins |= _FALLBACK_BINS
    return {b[:15] for b in bins}


def _read(p: Path) -> str:
    try:
        return p.read_text()
    except (OSError, UnicodeDecodeError):
        return ""


def _stat_fields(pid: int) -> "list[str]":
    """Fields of /proc/<pid>/stat after comm. comm (field 2) may contain spaces
    and parens, so split after the final ')': state, ppid, ... follow."""
    data = _read(PROC / str(pid) / "stat")
    rp = data.rfind(")")
    if rp == -1:
        return []
    return data[rp + 2:].split()


def _ppid(pid: int) -> int | None:
    if process_identity.DARWIN:
        try:
            return process_identity.read(pid).ppid
        except OSError:
            return None
    rest = _stat_fields(pid)
    try:
        return int(rest[1])              # rest[0]=state, rest[1]=ppid
    except (IndexError, ValueError):
        return None


def _is_zombie(pid: int) -> bool:
    """Has this process already exited, waiting only on a reaper?

    A zombie keeps its comm — so a finished `claude`/`kimi-code` worker still
    LOOKS like a harness — but it holds no worktree, runs no code, and its cwd
    link is empty. Counted, it lands in `indeterminate` and pins
    `safe_to_clean_all` False forever on the word of a process that ended. The
    unreadable-cwd honesty gap this scan does own is about LIVE processes; a
    zombie is not that case. Container PID 1 is often not a reaper (here it is
    the engine server), so these accumulate and never clear on their own."""
    if process_identity.DARWIN:
        try:
            return process_identity.read(pid).zombie
        except OSError:
            return False
    rest = _stat_fields(pid)
    return bool(rest) and rest[0] == "Z"


def _tty_nr(pid: int) -> int | None:
    rest = _stat_fields(pid)
    try:
        return int(rest[4])              # rest[4]=tty_nr; 0 = no controlling TTY
    except (IndexError, ValueError):
        return None


def _start_ticks(pid: int) -> int | None:
    """Field 22 of /proc/<pid>/stat — when this process started. Pairs with the
    pid to form an identity a recycled pid number cannot inherit. None for a
    pid that is gone, which is the answer a stale claim needs."""
    if process_identity.DARWIN:
        return process_identity.start_ticks(pid)
    rest = _stat_fields(pid)
    try:
        return int(rest[19])             # rest[0]=state (field 3) → rest[19]=field 22
    except (IndexError, ValueError):
        return None


def _tty_fd(pid: int) -> str | None:
    """The terminal device behind the process's stdio, from /proc/<pid>/fd/0..2 —
    the first fd whose link target is a tty device. A vanished pty keeps the
    link but readlink may append ' (deleted)'. None when no stdio fd is a tty
    (fully redirected) or the fds are unreadable (foreign user)."""
    for n in ("0", "1", "2"):
        try:
            target = os.readlink(PROC / str(pid) / "fd" / n)
        except OSError:
            continue
        base = target.removesuffix(" (deleted)")
        if base.startswith("/dev/pts/") or base.startswith("/dev/tty"):
            return target
    return None


def _tty_exists(pid: int, tty_fd: "str | None") -> "bool | None":
    """Does this process's terminal device still exist — asked in the process's
    OWN mount namespace, via /proc/<pid>/root<tty_fd>.

    Testing the bare path instead asks the SCANNER's namespace, which is a
    different question whenever the two disagree. A containerized session holds
    a pty from the container's devpts; scanned from the host, `/dev/pts/3` names the
    HOST's pts 3 — a device that is absent, or worse, belongs to some unrelated
    terminal. The live session then read as `tty-gone`, the rail projected
    `unreconciled` with a recovery affordance instead of `working`, and the
    scan's own advice invited killing work in progress — the exact inversion
    decision #45 exists to prevent.

    None when the answer cannot be obtained (no tty_fd, or /proc/<pid>/root is
    unreadable — a foreign user, or the process exited mid-scan). The caller
    turns that into no verdict: never call an orphan on missing data.

    Deliberately os.stat and not os.path.exists: exists() folds PermissionError
    into False, so an unreadable namespace would come back as "the pty is gone"
    — a confident orphan verdict derived from our own lack of access. Only a
    FileNotFoundError, reached THROUGH a root we could stat, means gone."""
    if not tty_fd:
        return None
    root = PROC / str(pid) / "root"
    try:
        os.stat(root)                    # can we see this pid's namespace at all?
    except OSError:
        return None                      # foreign user, or the process is gone
    try:
        os.stat(root / tty_fd.lstrip("/"))
    except FileNotFoundError:
        return False                     # the device really is not there
    except OSError:
        return None                      # unreadable → no verdict, not an orphan
    return True


def _enter_lease(pid: int) -> str | None:
    """The SC_ENTER_LEASE path this process was started with, from
    /proc/<pid>/environ. None when absent or unreadable (foreign user)."""
    try:
        environ = (PROC / str(pid) / "environ").read_bytes()
    except OSError:
        return None
    for item in environ.split(b"\0"):
        if item.startswith(b"SC_ENTER_LEASE="):
            return item.split(b"=", 1)[1].decode(errors="replace") or None
    return None


def _lease_held(lease: str | None) -> bool | None:
    """Does the client that attached this session still hold its enter lease?

    Probed with a non-blocking SHARED flock that is released on close: it
    conflicts only with the client's exclusive lock, never with another probe.
    A missing lease file inside a present lease directory was pruned by a later
    enter, which prunes only a lease it could lock — its client is gone. Every
    other failure is no verdict (None), never an orphan."""
    if not lease:
        return None
    path = Path(lease)
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False if path.parent.is_dir() else None
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return None
    finally:
        os.close(fd)
    return False


def classify_orphan(tty_nr: "int | None", ppid: "int | None",
                    tty_fd: "str | None",
                    tty_exists: "bool | None" = None,
                    lease_held: "bool | None" = None) -> "str | None":
    """Orphan verdict for one harness process — pure, injectable for tests.

    'tty-gone'  — has (had) a controlling TTY but the pty device is gone: the
                  terminal window closed under the session.
    'detached'  — no controlling TTY and reparented to init: whatever spawned
                  it (a headless boot's parent, a dead terminal's shell) is
                  gone. A NORMAL headless session still has a live parent, so
                  ppid==1 is the discriminator.
    'client-gone' — its enter lease was released: the `docker exec` client
                  that attached it is gone, though the shim keeps its pty and
                  parentage looking normal. Positive evidence, so it is asked
                  first.
    None        — attached and normal, or not enough signal to say otherwise
                  (conservative: never call an orphan on missing data).

    `tty_exists` is supplied by the caller (see _tty_exists) because only the
    caller knows the pid, and the question is namespace-scoped to that pid.
    Unknown (None) is therefore a real answer here — no verdict — not an
    invitation to go and test the path in whatever namespace we happen to
    occupy, which is the bug this signature now forecloses.
    """
    if lease_held is False:
        return "client-gone"
    if tty_nr is None:
        return None
    if tty_nr == 0:
        return "detached" if ppid == 1 else None
    if tty_fd is None:
        return None
    if tty_fd.endswith(" (deleted)"):
        return "tty-gone"
    if tty_exists is None:
        return None
    return None if tty_exists else "tty-gone"


def _orphan_verdict(pid: int) -> "str | None":
    """One process's orphan state, reading every input from /proc for that pid.
    The seam that keeps classify_orphan pure and namespace-blind."""
    if process_identity.DARWIN:
        try:
            process = process_identity.read(pid)
        except OSError:
            return None
        return classify_orphan(process.tty, process.ppid, None)
    tty_fd = _tty_fd(pid)
    return classify_orphan(_tty_nr(pid), _ppid(pid), tty_fd,
                           _tty_exists(pid, tty_fd),
                           _lease_held(_enter_lease(pid)))


def _self_harness_pid(harness_pids: set[int]) -> int | None:
    """Walk the PPID chain from this process up to the first harness ancestor —
    that is the admin's own session driving this scan."""
    pid: int | None = os.getpid()
    seen: set[int] = set()
    while pid and pid not in seen and pid > 1:
        seen.add(pid)
        if pid in harness_pids:
            return pid
        pid = _ppid(pid)
    return None


def _shell_labels() -> dict[str, dict]:
    """shortname.lower() → {shortname, flavor, display_name} from the DB, for
    friendlier output. Best-effort: missing/locked DB just means no labels."""
    if not DB_PATH.exists() or DB_PATH.stat().st_size == 0:
        return {}
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=2)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT shortname, flavor, display_name FROM shells "
            "WHERE COALESCE(is_deleted,0)=0 AND shortname IS NOT NULL").fetchall()
        con.close()
    except sqlite3.Error:
        return {}
    return {r["shortname"].lower(): dict(r) for r in rows}


def _launch_claims() -> dict[str, dict]:
    """shortname.lower() → this shell's current launch claim (spec #76 H-25).

    `run.record_launch` writes one row per shell at every HEADLESS boot, naming
    the pid it is about to become. Best-effort like _shell_labels: no DB, a
    locked DB, or an un-migrated fork with no such table all mean "no claims",
    and the scan falls back to lineage exactly as it did before the record
    existed."""
    if not DB_PATH.exists() or DB_PATH.stat().st_size == 0:
        return {}
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=2)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT s.shortname, r.pid, r.start_ticks, r.worktree, r.launched_at "
            "FROM shell_launch_records r JOIN shells s ON s.shell_id=r.shell_id "
            "WHERE s.shortname IS NOT NULL "
            "AND COALESCE(s.is_deleted,0)=0").fetchall()
        con.close()
    except sqlite3.Error:
        return {}
    return {r["shortname"].lower(): dict(r) for r in rows}


def _browser_processes() -> dict[tuple[int, int], dict]:
    """(pid, start_ticks) → {conversation_id, lingering} for every process the
    engine itself launched for a browser conversation.

    A GUI turn is a harness child of the API server whose cwd is the shell's
    worktree, so the scan above counts it as an anonymous CLI session and every
    consumer refuses the shell with nothing to name. The registry (the one
    active chat per shell) and the run rows (any state — a LINGERING process
    belongs to a run that already finished) both carry the pid + start_ticks
    identity, which is what makes the answer safe against a recycled pid.

    Best-effort exactly like _launch_claims: no DB, a locked DB, or a fork
    without these tables all mean "nothing is browser-owned", and the scan
    reads as it did before."""
    if not DB_PATH.exists() or DB_PATH.stat().st_size == 0:
        return {}
    con = None
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=2)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT chat_id AS conversation_id, process_pid AS pid, "
            "process_start_ticks AS start_ticks, NULL AS state "
            "FROM active_shell_chats WHERE process_pid IS NOT NULL "
            "UNION ALL "
            "SELECT conversation_id, process_pid, process_start_ticks, state "
            "FROM conversation_runs WHERE process_pid IS NOT NULL").fetchall()
    except sqlite3.Error:
        return {}
    finally:
        if con is not None:
            con.close()
    tagged: dict[tuple[int, int], dict] = {}
    working: set[tuple[int, int]] = set()
    for r in rows:
        key = (int(r["pid"]), int(r["start_ticks"]))
        entry = tagged.setdefault(key, {"conversation_id": str(r["conversation_id"]),
                                        "lingering": False})
        if r["state"] is None:
            continue
        if r["state"] in _TERMINAL_RUN_STATES:
            entry["lingering"] = True
        else:
            working.add(key)         # a live run on this pid — not lingering
    for key in working:
        tagged[key]["lingering"] = False
    return tagged


def _cwd(pid: int) -> str:
    if process_identity.DARWIN:
        return process_identity.cwd(pid)
    return os.readlink(PROC / str(pid) / "cwd")


def claim_live(claim: dict) -> bool:
    """Is the process a launch claim names still the one that was launched, and
    does it still hold that shell's worktree?

    PARENTAGE IS NEVER ASKED — that is the whole of H-25. A headless shell is
    reparented to init the moment its launcher exits, so every
    lineage-shaped question ('detached', 'a NORMAL headless session still has a
    live parent') answers about the launch style rather than about the work.

    Identity is pid + start ticks, so a recycled pid number cannot inherit a
    dead worker's claim, and a zombie — which keeps both — is excluded before
    the question is asked, exactly as the main scan does.

    The worktree hold only REFUTES on a positive mismatch. An unreadable cwd is
    missing data (foreign user, or the process exiting mid-scan), and turning
    missing data into "the worker is gone" is the failure direction this
    requirement exists to remove."""
    pid = claim.get("pid")
    if not pid or _is_zombie(pid):
        return False
    ticks = _start_ticks(pid)
    if ticks is None or ticks != claim.get("start_ticks"):
        return False
    worktree = claim.get("worktree")
    if not worktree:
        return True
    try:
        cwd = Path(_cwd(pid)).resolve()
    except OSError:
        return True                      # unreadable → no refutation
    try:
        cwd.relative_to(Path(worktree).resolve())
    except ValueError:
        return False
    return _start_ticks(pid) == ticks


def _harness_processes(bins: set[str], root: Path) -> list[tuple[int, str, int | None]]:
    if process_identity.DARWIN:
        processes = []
        for pid in process_identity.pids():
            try:
                process = process_identity.read(pid)
            except OSError:
                continue
            if process.zombie:
                continue
            comm = process.comm
            if comm[:15] not in bins:
                # Darwin reports the resolved basename as comm. A launch
                # through ~/.local/bin/claude can therefore look like 2.1.332.
                # Ask for the launch path only for processes in this checkout.
                try:
                    if not Path(_cwd(pid)).resolve().is_relative_to(root):
                        continue
                    comm = process_identity.darwin_launch_name(pid)
                except OSError:
                    continue
            if comm[:15] in bins:
                processes.append((pid, comm, process.start_ticks))
        return processes
    processes = []
    for entry in PROC.iterdir():
        if not entry.name.isdigit():
            continue
        comm = _read(entry / "comm").strip()
        pid = int(entry.name)
        if comm in bins and not _is_zombie(pid):
            processes.append((pid, comm, _start_ticks(pid)))
    return processes


def compute() -> dict:
    """Live shell-liveness snapshot. Pure read — never mutates."""
    if not process_identity.DARWIN and not PROC.is_dir():
        return {
            "supported": False,
            "note": "/proc unavailable (non-Linux) — fall back to "
                    "`lsof -a +D <worktree>` / `ps`.",
            "repo": {"name": REPO_ROOT.name, "root": str(REPO_ROOT)},
        }

    bins = harness_binaries()
    root = REPO_ROOT.resolve()
    labels = _shell_labels()
    claims = _launch_claims()
    live_claims = {name: c for name, c in claims.items() if claim_live(c)}
    browser = _browser_processes()

    # First pass: every harness process and its raw pid/comm (cwd resolved next).
    raw = _harness_processes(bins, root)
    self_pid = _self_harness_pid({pid for pid, _, _ in raw})

    processes: list[dict] = []
    worktree_sessions: dict[str, list[int]] = {}
    browser_sessions_by_shell: dict[str, list[dict]] = {}
    indeterminate_pids: list[int] = []
    admin_root_pids: list[int] = []

    for pid, comm, ticks in raw:
        try:
            cwd = _cwd(pid)
        except OSError:
            indeterminate_pids.append(pid)                    # foreign user / gone
            continue
        if _start_ticks(pid) != ticks:
            indeterminate_pids.append(pid)
            continue
        cwdp = Path(cwd).resolve()
        try:
            rel = cwdp.relative_to(root)                      # in THIS repo?
        except ValueError:
            continue                                          # another repo — ignore
        parts = rel.parts
        tag = browser.get((pid, ticks))
        if len(parts) >= 2 and parts[0] == ".sc-worktrees":
            shortname = parts[1]                              # worktree dir = shortname.lower()
            region = "worktree"
            worktree_sessions.setdefault(shortname, []).append(pid)
            if tag:
                browser_sessions_by_shell.setdefault(shortname, []).append(
                    {"pid": pid, **tag})
        else:
            shortname = None                                  # repo root (or a subdir of it)
            region = "root"
            admin_root_pids.append(pid)
        processes.append({
            "pid": pid,
            "start_ticks": ticks,
            "comm": comm,
            "cwd": str(cwdp),
            "region": region,
            "shortname": shortname,
            "display_name": (labels.get(shortname or "", {}).get("display_name")),
            "is_self": pid == self_pid,
            # H-25: a pid a live launch record claims is not a remnant, whatever
            # its lineage says. `orphaned` keeps reporting the raw lineage read;
            # `claimed` is what every verdict below consults alongside it.
            "claimed": live_claims.get(shortname or "", {}).get("pid") == pid,
            "orphaned": (None if pid == self_pid
                         else _orphan_verdict(pid)),
            # The engine's own browser turn, named rather than anonymous.
            "browser_conversation": (tag or {}).get("conversation_id"),
            "lingering": bool((tag or {}).get("lingering")),
        })

    active_other = sorted(worktree_sessions)
    indeterminate = len(indeterminate_pids)
    orphaned_pids = [p["pid"] for p in processes
                     if p["orphaned"] and not p["claimed"]]
    admin_present = self_pid is not None and self_pid in admin_root_pids
    admin_presence = "present" if admin_present else "indeterminate"
    return {
        "supported": True,
        "repo": {"name": REPO_ROOT.name, "root": str(REPO_ROOT)},
        "harness_binaries": sorted(bins),
        "self_pid": self_pid,
        "admin_presence": admin_presence,
        "processes": processes,
        "worktree_sessions": worktree_sessions,
        "browser_sessions": browser_sessions_by_shell,
        "active_other_shells": active_other,
        "admin_root_pids": admin_root_pids,
        "indeterminate": indeterminate,
        "indeterminate_pids": indeterminate_pids,
        "orphaned_pids": orphaned_pids,
        # The launch record's two answers (H-25), for consumers that must
        # distinguish "nobody launched anything here" from "a launch claimed
        # this shell and its process is gone".
        "claimed_pids": {name: c["pid"] for name, c in live_claims.items()},
        "claimed_absent": sorted(set(claims) - set(live_claims)),
        # The gate: Admin is positively present, no other shell is live, and
        # every harness cwd was readable.
        "safe_to_clean_all": admin_present and not active_other and indeterminate == 0,
    }


def is_active(shortname: str, snap: dict | None = None) -> bool:
    """Convenience for the admin gate: is THIS shell's worktree live right now?"""
    snap = snap or compute()
    return shortname.lower() in {s.lower() for s in snap.get("active_other_shells", [])}


def orphan_split(shortname: str, snap: dict) -> "tuple[list[int], list[int]]":
    """(all pids, orphaned pids) for one shell's worktree sessions — the shape
    the `sc run` guard needs: every-session-orphaned means the slot is held by
    survivors of closed terminals / dead parents, not by a working session.

    A CLAIMED pid is never in the orphan half (H-25). The consumer of this list
    is advice to kill, and a detached headless shell is the one process that
    reads as a remnant by lineage while being the healthiest thing on the box."""
    procs = [p for p in snap.get("processes", [])
             if (p.get("shortname") or "").lower() == shortname.lower()]
    return ([p["pid"] for p in procs],
            [p["pid"] for p in procs
             if p.get("orphaned") and not p.get("claimed")])


def cli_holders(shortname: str, snap: dict) -> list[dict]:
    """[{pid, start_ticks, orphaned, claimed}] for every non-browser process
    holding one shell's worktree — what a refusal must NAME and what `release`
    may kill. `orphaned` is None for a claimed pid, exactly as orphan_split
    reads it. Browser turns are excluded: they belong to a conversation, and
    their way out is that chat's Stop or close."""
    return [{"pid": p["pid"],
             "start_ticks": p.get("start_ticks"),
             "orphaned": None if p.get("claimed") else p.get("orphaned"),
             "claimed": bool(p.get("claimed"))}
            for p in snap.get("processes", [])
            if (p.get("shortname") or "").lower() == shortname.lower()
            and not p.get("browser_conversation")]


class HoldersChanged(Exception):
    """The slot is held by a process the operator was not shown."""

    def __init__(self, holders: list[dict]):
        super().__init__("shell holders changed since they were confirmed")
        self.holders = holders


def _exists(pidfd: int) -> bool:
    """Does the process this pidfd names still own its pid number? True for a
    live process or an unreaped zombie; a reaped one raises ESRCH, whatever
    process the number now belongs to."""
    try:
        signal.pidfd_send_signal(pidfd, 0)
    except ProcessLookupError:
        return False
    return True


def _bind(pid: int, *, start_ticks: int | None = None,
          pgrp: int | None = None) -> int | None:
    """A pidfd for `pid`, returned only if the process it pins matches.

    The pidfd is opened FIRST and /proc read after, then the pidfd is asked
    whether its process still exists: if it does, the pid number cannot have
    been reused in between, so the read described the pinned process. Every
    later signal goes through that pidfd — never the number (#954: a recycled
    pid turned a group kill onto a stranger). None when the process is gone
    or is not the one asked for. Other failures (no pidfd support, a foreign
    user) propagate: release fails closed rather than signal by number."""
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return None
    rest = _stat_fields(pid)
    try:
        matches = ((start_ticks is None or int(rest[19]) == start_ticks)
                   and (pgrp is None or int(rest[2]) == pgrp))
    except (IndexError, ValueError):
        matches = False
    if matches and _exists(fd):
        return fd
    os.close(fd)
    return None


def _group_members(leader_fd: int, pgid: int, known: set[int]) -> list[int]:
    """Pidfds for the other processes in the group a harness leads — its tool
    children — excluding pids already pinned in `known`.

    Group ids are pid numbers too, so membership is proven, not read: each
    candidate is bound with pgrp == pgid, and only then is the LEADER checked.
    A leader that still exists (even as a zombie) still holds number `pgid`,
    so the group every bound read saw was the leader's group, not a later one
    that reused the number. Once the leader is reaped, nothing new is enrolled."""
    members: list[int] = []
    for entry in PROC.iterdir():
        if not entry.name.isdigit() or int(entry.name) in known:
            continue
        fd = _bind(int(entry.name), pgrp=pgid)
        if fd is None:
            continue
        if not _exists(leader_fd):
            os.close(fd)
            break
        members.append(fd)
        known.add(int(entry.name))
    return members


def _send(pidfd: int, sig: int) -> None:
    try:
        signal.pidfd_send_signal(pidfd, sig)
    except ProcessLookupError:
        pass                             # exited (and maybe reaped) — nothing to do


def _wait_exit(pidfds: list[int], grace: float) -> list[int]:
    """The pidfds whose process has not exited within `grace` seconds. A pidfd
    turns readable when its process exits, so this waits on the kernel rather
    than polling a pid number."""
    pending = list(pidfds)
    deadline = time.monotonic() + grace
    while pending:
        ready = select.select(pending, [], [],
                              max(0.0, deadline - time.monotonic()))[0]
        pending = [fd for fd in pending if fd not in ready]
        if not ready or time.monotonic() >= deadline:
            break
    return pending


def release(shortname: str, confirmed: list[dict], *,
            term_grace: float = 3.0, kill_grace: float = 1.0) -> list[int]:
    """Kill one shell's CLI holders after an operator confirmed them. Returns
    the pids still alive afterwards (empty = released).

    `confirmed` carries the {pid, start_ticks} identities the operator was
    shown. A fresh scan must hold nothing outside that set, or HoldersChanged
    is raised and nothing is signalled: a session that started after the
    warning was never confirmed. A confirmed identity that already exited is
    simply released; a recycled pid never matches its start ticks."""
    wanted = {(int(h["pid"]), int(h["start_ticks"])) for h in confirmed}
    current = cli_holders(shortname, compute())
    if any((h["pid"], h["start_ticks"]) not in wanted for h in current):
        raise HoldersChanged(current)
    return terminate([(h["pid"], h["start_ticks"]) for h in current],
                     term_grace=term_grace, kill_grace=kill_grace)


def terminate(identities: list[tuple[int, int]], *,
              term_grace: float = 3.0, kill_grace: float = 1.0) -> list[int]:
    """SIGTERM each (pid, start_ticks) process, then SIGKILL whatever outlives
    `term_grace`. Returns the pids still alive afterwards.

    Each process is bound to a pidfd (see _bind) before any signal, and its tool
    children are reached through their own pidfds (see _group_members) rather
    than killpg — so an exit and pid/pgid reuse at the signal boundary signals
    nobody. The group is walked only when the process leads it (a `docker
    exec`, `./sc enter`, or browser-turn process does), never a group it merely
    belongs to, which could be the operator's own terminal shell. An identity
    that already exited is skipped."""
    if process_identity.DARWIN:
        return process_identity.terminate_darwin(
            identities, term_grace=term_grace, kill_grace=kill_grace)
    opened: list[int] = []
    try:
        leaders: dict[int, tuple[int, int]] = {}     # pidfd -> (pid, start_ticks)
        known: set[int] = set()
        for pid, ticks in identities:
            fd = _bind(pid, start_ticks=ticks)
            if fd is not None:
                opened.append(fd)
                leaders[fd] = (pid, ticks)
                known.add(pid)
        members: list[int] = []

        def enroll() -> None:
            for fd, (pid, ticks) in leaders.items():
                leads = _bind(pid, start_ticks=ticks, pgrp=pid)
                if leads is None:
                    continue
                os.close(leads)
                enrolled = _group_members(fd, pid, known)
                opened.extend(enrolled)
                members.extend(enrolled)

        enroll()
        for fd in (*members, *leaders):
            _send(fd, signal.SIGTERM)
        if _wait_exit([*members, *leaders], term_grace):
            enroll()                     # children forked during the grace
            for fd in _wait_exit([*members, *leaders], 0):
                _send(fd, signal.SIGKILL)
        return [leaders[fd][0] for fd in _wait_exit(list(leaders), kill_grace)]
    finally:
        for fd in opened:
            os.close(fd)


def browser_sessions(shortname: str, snap: dict) -> list[dict]:
    """This shell's browser-owned worktree processes —
    [{pid, conversation_id, lingering}] — for a caller that must NAME them.
    The snapshot keys these by worktree directory; shortnames are compared
    case-insensitively, exactly as orphan_split does."""
    for name, sessions in snap.get("browser_sessions", {}).items():
        if name.lower() == shortname.lower():
            return sessions
    return []


def session_state(shortname: str, snap: dict) -> "str | None":
    """One shell's slot verdict, the shape the picker annotation needs:
    'busy' (a working CLI session holds the worktree), 'browser' (every live
    session is a turn the engine itself launched for a GUI conversation),
    'orphan' (EVERY session pid is an orphan — closed terminal / dead parent
    still holding the slot), or None (dormant, or liveness unsupported). A
    single live session among orphans wins: someone is working there.

    'browser' is not an all-clear — the slot is still held — but it is a
    NAMED hold: the caller can point at the conversation and the pid, and the
    operator has a way out that does not involve hunting a pid by hand."""
    if not snap.get("supported"):
        return None
    pids, orphans = orphan_split(shortname, snap)
    if not pids:
        return None
    if len(orphans) == len(pids):
        return "orphan"
    live = set(pids) - set(orphans)
    owned = {s["pid"] for s in browser_sessions(shortname, snap)}
    return "browser" if live <= owned else "busy"


def record_state(shortname: str, snap: dict) -> "str | None":
    """The launch RECORD's verdict for one shell (spec #76 H-25) — asked only
    after session_state() found no process holding the worktree.

    'working'         — the claimed pid is live and still holds the worktree.
                        Reachable even when the process scan saw nothing: the
                        claim is comm-blind, so a harness that renames itself
                        out of the expected set stays visible.
    'expected_absent' — a launch claimed this shell and that process is gone.
                        The distinction the rail could not previously draw:
                        between headless launches a shell held no
                        process at all and read as a bare 'available'.
    None              — no claim was ever made, or liveness is unsupported."""
    if not snap.get("supported"):
        return None
    name = shortname.lower()
    if name in snap.get("claimed_pids", {}):
        return "working"
    if name in snap.get("claimed_absent", []):
        return "expected_absent"
    return None


def _print_text(d: dict) -> None:
    if not d.get("supported"):
        print(f"{d['repo']['name']}: liveness unsupported — {d.get('note','')}")
        return
    print(f"{d['repo']['name']}   harnesses={','.join(d['harness_binaries'])}"
          f"   self_pid={d['self_pid']}"
          f"   admin_presence={d['admin_presence']}")
    print("\nLIVE HARNESS SESSIONS")
    if not d["processes"]:
        print("  (none — no harness cwd'd inside this repo)")
    for p in d["processes"]:
        who = (f"{p['display_name']} ({p['shortname']})" if p["shortname"]
               else "admin / repo root")
        tags = []
        if p["is_self"]:
            tags.append("SELF")
        if p.get("claimed"):
            tags.append("CLAIMED")
        if p["orphaned"] and not p.get("claimed"):
            tags.append(f"ORPHAN:{p['orphaned']}")
        tag = f"  [{', '.join(tags)}]" if tags else ""
        print(f"  pid {p['pid']:<7} {p['comm']:<9} {p['region']:<9} {who}{tag}")
        print(f"            {p['cwd']}")
    if d["indeterminate"]:
        print(f"\n⚠ {d['indeterminate']} harness process(es) with unreadable cwd "
              f"(other OS user?): pids {d['indeterminate_pids']} — liveness "
              f"INDETERMINATE; do not assume all-clear.")
    if d.get("orphaned_pids"):
        print(f"\n⚠ {len(d['orphaned_pids'])} orphaned session(s): pids "
              f"{d['orphaned_pids']} — terminal or client gone / parent gone. Each "
              f"holds its shell's one-session slot. Verify idle "
              f"(`ps -o etime=,stat= -p <pid>`; no busy children), then "
              f"`kill <pid>`. An orphan can still be mid-work — never kill "
              f"unverified.")
    if d.get("claimed_absent"):
        print(f"\n⚠ {len(d['claimed_absent'])} shell(s) EXPECTED BUT ABSENT: "
              f"{', '.join(d['claimed_absent'])} — a headless launch claimed "
              f"each one and that process is gone. Not a remnant to kill; the "
              f"opposite. Whether an absence is a fault belongs to the "
              f"caller, never this scan.")
    print("\nVERDICT")
    if d["active_other_shells"]:
        print(f"  Live OTHER shells: {', '.join(d['active_other_shells'])}"
              f"  → surface those worktrees; do NOT act on them.")
        if not d["indeterminate"]:
            print("  All other worktrees are dormant → safe to clean.")
    elif d["admin_presence"] != "present":
        print("  Admin presence is indeterminate — current harness identity "
              "was not positively matched to the repo root; cleanup remains unsafe.")
    elif d["indeterminate"]:
        print("  No live other shells seen, but indeterminate>0 → surface, "
              "do not assume safe.")
    else:
        print("  Admin is the only live shell → safe to clean ALL worktrees.")


def main(argv: list[str]) -> int:
    d = compute()
    if "--text" in argv:
        _print_text(d)
    else:
        print(json.dumps(d, indent=2))
    return 0


if __name__ == "__main__":
    from cli_entry import run_cli

    raise SystemExit(run_cli(main, sys.argv[1:], native_database=ENGINE))
