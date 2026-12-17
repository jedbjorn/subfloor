"""Recipient seat for engine wakes: a CLI recipient never gets a browser turn.

Decision #424: the engine never injects into a terminal session, and Admin is
CLI-only. An engine wake outside a Sprint (a PR owner fact, a job or watch
completion, an FnB-directed ``--wake``) is otherwise delivered by opening or
re-entering a browser chat, which launches a harness process in the shell's
worktree. For a CLI recipient that process contends with the live terminal
session (SHELL_BUSY, retries, a chat stuck queued) or boots later as a
surprise, and it is left behind as an unexplained process.

The recipient's seat is read only from authoritative evidence:

* the shell's canonical flavor (``admin`` is always CLI);
* the ``SC_SEAT`` marker the launcher wrote into each live harness process of
  that shell (``tui`` = a terminal session), read through the same
  incarnation-checked liveness scan the GUI uses to display a shell's seat.

Never the sender's environment and never the API service's own environment.
No live process, an unmarked process, or unsupported liveness is not CLI
evidence, so genuine GUI and headless delivery keeps its existing behavior.

A CLI recipient gets the message in its inbox instead (``sc mem message
check``), which is the CLI seat's documented channel. The wake is settled as
routed to the inbox, never recorded as a chat delivery.
"""
from __future__ import annotations

import struct
from collections.abc import Callable, Iterable, Sequence

ADMIN = "admin"
TUI = "tui"
INBOX_NOTE = "routed to the CLI inbox; no browser turn"
# The stable refusal code a browser launch records for an engine wake turn
# aimed at a CLI recipient; reconciliation routes that wake to the inbox.
LAUNCH_REFUSAL = "CLI_SEAT_WAKE"

ProcessSeats = Callable[[str], Iterable["str | None"]]


_SEAT_MARKERS = ((b"SC_SEAT=tui", "tui"), (b"SC_SEAT=gui", "gui"))


def _process_seat(pid: int, ticks: int) -> str | None:
    """The SC_SEAT marker of one process incarnation; None when unmarked.

    Membership is asked through ``process_identity.environ_has``, which reads
    ``/proc/<pid>/environ`` on Linux and ``KERN_PROCARGS2`` on Darwin, so no
    environment content is kept. The start ticks are checked before and after
    the read: a pid that exited or was recycled mid-read answers nothing.
    Raises OSError when the process cannot be read.
    """
    import process_identity
    import shell_liveness

    if shell_liveness._start_ticks(pid) != ticks:
        raise ProcessLookupError(pid)
    marker = None
    for raw, seat in _SEAT_MARKERS:
        if process_identity.environ_has(pid, raw):
            marker = seat
            break
    if shell_liveness._start_ticks(pid) != ticks:
        raise ProcessLookupError(pid)
    return marker


def live_process_seats(shortname: str, snapshot: dict | None = None) -> list[str | None]:
    """SC_SEAT of each incarnation-checked live harness process of one shell.

    The liveness scan scopes processes to this instance's worktrees and
    same-user readable processes. A process without ticks, gone, recycled or
    unreadable mid-read is skipped; an unmarked one counts as None.
    """
    import shell_liveness

    snapshot = shell_liveness.compute() if snapshot is None else snapshot
    if not snapshot.get("supported"):
        return []
    seats: list[str | None] = []
    for process in snapshot.get("processes", []):
        if (process.get("shortname") or "").lower() != shortname.lower():
            continue
        ticks = process.get("start_ticks")
        if ticks is None:
            continue
        try:
            seats.append(_process_seat(int(process["pid"]), ticks))
        except (OSError, ValueError, IndexError, struct.error):
            continue
    return seats


def seat_of(flavor: str | None, shortname: str | None,
            process_seats: ProcessSeats | None = None) -> str | None:
    """'admin' or 'tui' when the shell is a CLI recipient, else None."""
    if flavor == ADMIN:
        return ADMIN
    if not shortname:
        return None
    probe = process_seats or live_process_seats
    return TUI if TUI in set(probe(shortname)) else None


def cli_seat(con, shell_id: int, *, process_seats: ProcessSeats | None = None) -> str | None:
    """The CLI seat of one shell, from its flavor and live process markers."""
    row = con.execute(
        "SELECT shortname,flavor FROM shells WHERE shell_id=?", (shell_id,)
    ).fetchone()
    if row is None:
        return None
    return seat_of(row["flavor"], row["shortname"], process_seats)


def is_admin(con, shell_id: int) -> bool:
    row = con.execute(
        "SELECT flavor FROM shells WHERE shell_id=?", (shell_id,)
    ).fetchone()
    return row is not None and row["flavor"] == ADMIN


def divert_to_inbox_in_transaction(con, message_ids: Sequence[int], seat: str) -> list[int]:
    """Give each non-Sprint wake message to its receiver's inbox, exactly once.

    A run outcome already has its inbox row (``runs.inbox_message_id``), so
    only its wake is settled. Any other message gets one ``shell_messages``
    row keyed by the wake message's own idempotency key. The wake message is
    marked handed over so no later claim, recovery or GUI chat replays it.
    Returns the inbox message ids. The caller owns the transaction.
    """
    if not con.in_transaction:
        raise RuntimeError("divert_to_inbox_in_transaction requires a transaction")
    inbox_ids: list[int] = []
    note = f"{INBOX_NOTE} ({seat} seat)"
    for message_id in message_ids:
        message = con.execute(
            "SELECT message_id,sprint_id,sender_shell_id,receiver_shell_id,"
            "message_kind,body,idempotency_key FROM wake_message WHERE message_id=?",
            (message_id,),
        ).fetchone()
        if message is None or message["sprint_id"] is not None:
            raise ValueError(f"wake message {message_id} is not an engine-wide wake")
        run = con.execute(
            "SELECT inbox_message_id FROM runs WHERE message_id=?", (message_id,)
        ).fetchone()
        inbox_id = run["inbox_message_id"] if run is not None else None
        if inbox_id is None:
            key = f"wake-inbox:{message['idempotency_key']}"
            existing = con.execute(
                "SELECT message_id FROM shell_messages WHERE dedupe_key=?", (key,)
            ).fetchone()
            if existing is not None:
                inbox_id = existing["message_id"]
            else:
                receiver = int(message["receiver_shell_id"])
                sender = message["sender_shell_id"]
                inbox_id = con.execute(
                    "INSERT INTO shell_messages(from_shell_id,to_shell_id,kind,body,dedupe_key) "
                    "VALUES(?,?,?,?,?)",
                    (
                        int(sender) if sender is not None else receiver,
                        receiver,
                        "result" if message["message_kind"] == "result" else "shell",
                        message["body"],
                        key,
                    ),
                ).lastrowid
        inbox_ids.append(int(inbox_id))
        con.execute(
            "UPDATE wake_message SET delivered_at=COALESCE(delivered_at,datetime('now')) "
            "WHERE message_id=?",
            (message_id,),
        )
        if run is not None:
            con.execute(
                "UPDATE runs SET wake_state='none',turn_run_id=NULL,last_error=NULL "
                "WHERE message_id=? AND wake_state<>'consumed'",
                (message_id,),
            )
        con.execute(
            "UPDATE engine_wake_receipts SET settled_at=COALESCE(settled_at,datetime('now')),"
            "retry_at=NULL,blocked_reason=NULL,last_error=? WHERE message_id=?",
            (note, message_id),
        )
    return inbox_ids
