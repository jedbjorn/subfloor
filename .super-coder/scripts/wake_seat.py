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

    Exactly once is guarded by the wake's own state inside the caller's
    transaction, never by a ``shell_messages.dedupe_key`` lookup: client keys
    share that index, so a key match proves nothing about who wrote the row.
    A message not yet handed to a chat must still be undelivered; one that
    was handed to a chat must still hold an unsettled engine receipt. A
    message that fails its guard was already handled and is skipped.

    A run outcome already has its inbox row (``runs.inbox_message_id``), so
    only its wake is settled; any other message gets one new inbox row
    (no dedupe key). Returns the inbox message ids handed over now.
    """
    if not con.in_transaction:
        raise RuntimeError("divert_to_inbox_in_transaction requires a transaction")
    inbox_ids: list[int] = []
    note = f"{INBOX_NOTE} ({seat} seat)"
    for message_id in message_ids:
        message = con.execute(
            "SELECT message_id,sprint_id,sender_shell_id,receiver_shell_id,"
            "message_kind,body,delivered_at FROM wake_message WHERE message_id=?",
            (message_id,),
        ).fetchone()
        if message is None or message["sprint_id"] is not None:
            raise ValueError(f"wake message {message_id} is not an engine-wide wake")
        receipt = con.execute(
            "SELECT settled_at FROM engine_wake_receipts WHERE message_id=?",
            (message_id,),
        ).fetchone()
        if receipt is not None:
            if receipt["settled_at"] is not None:
                continue
        elif message["delivered_at"] is not None:
            continue
        run = con.execute(
            "SELECT inbox_message_id FROM runs WHERE message_id=?", (message_id,)
        ).fetchone()
        inbox_id = run["inbox_message_id"] if run is not None else None
        if inbox_id is None:
            receiver = int(message["receiver_shell_id"])
            sender = message["sender_shell_id"]
            inbox_id = con.execute(
                "INSERT INTO shell_messages(from_shell_id,to_shell_id,kind,body) "
                "VALUES(?,?,?,?)",
                (
                    int(sender) if sender is not None else receiver,
                    receiver,
                    "result" if message["message_kind"] == "result" else "shell",
                    message["body"],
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
            "UPDATE engine_wake_receipts SET settled_at=datetime('now'),"
            "retry_at=NULL,blocked_reason=NULL,last_error=? "
            "WHERE message_id=? AND settled_at IS NULL",
            (note, message_id),
        )
    return inbox_ids


def withdraw_engine_turn_in_transaction(con, conversation_message_id: int) -> str | None:
    """Cancel one engine wake turn that no broker has claimed yet.

    Only a queued engine wake prompt whose outbox row is still ``pending`` is
    withdrawn; a claimed, dispatched or finished turn is work already handed
    to the browser and is preserved. A chat left ``queued`` with nothing else
    to send returns to ``idle``. Returns the chat id when withdrawn.
    """
    if not con.in_transaction:
        raise RuntimeError("withdraw_engine_turn_in_transaction requires a transaction")
    turn = con.execute(
        "SELECT m.conversation_id,m.sender_kind,m.sender_ref,m.state,"
        "o.state AS outbox_state FROM conversation_messages m "
        "JOIN conversation_outbox o ON o.message_id=m.message_id "
        "WHERE m.message_id=?",
        (conversation_message_id,),
    ).fetchone()
    if (
        turn is None
        or turn["sender_kind"] != "engine"
        or turn["sender_ref"] != "sprint-runtime"
        or turn["state"] != "queued"
        or turn["outbox_state"] != "pending"
    ):
        return None
    if con.execute(
        "UPDATE conversation_outbox SET state='cancelled' "
        "WHERE message_id=? AND state='pending'",
        (conversation_message_id,),
    ).rowcount != 1:
        return None
    con.execute(
        "UPDATE conversation_messages SET state='cancelled',completed_at=datetime('now') "
        "WHERE message_id=? AND state='queued'",
        (conversation_message_id,),
    )
    chat = str(turn["conversation_id"])
    con.execute(
        "UPDATE conversations SET state='idle',last_activity_at=datetime('now'),"
        "version=version+1 WHERE conversation_id=? AND state='queued' "
        "AND NOT EXISTS (SELECT 1 FROM conversation_outbox WHERE conversation_id=? "
        "AND state IN ('pending','claimed')) "
        "AND NOT EXISTS (SELECT 1 FROM conversation_runs WHERE conversation_id=? "
        "AND state IN ('leased','starting','running'))",
        (chat, chat, chat),
    )
    return chat


# Pre-dispatch refusals: the turn never reached a harness process.
_UNSTARTED_ERRORS = (LAUNCH_REFUSAL, "SHELL_BUSY")


def release_unused_wake_chat_in_transaction(con, conversation_id: str) -> bool:
    """Close a chat the engine opened for a wake that never ran, once its
    wakes went to the inbox, so it no longer holds the CLI's session slot.

    Released only when every fact proves it unused: the engine created it for
    a wake (``shell:<id>:wake:<n>``), it is no Sprint chat, every message in
    it is an engine wake turn whose wake is settled (or a turn withdrawn or
    superseded by its busy retry), every run was refused
    before dispatch and named no process, nothing is queued, running or
    registered as live, and the chat is idle or in error. Anything else (a
    pre-existing or user chat, user messages, a turn that ran) is kept.
    """
    if not con.in_transaction:
        raise RuntimeError("release_unused_wake_chat_in_transaction requires a transaction")
    chat = con.execute(
        "SELECT conversation_id,shell_id,state,creation_idempotency_key "
        "FROM conversations WHERE conversation_id=?",
        (conversation_id,),
    ).fetchone()
    if chat is None or chat["state"] not in {"idle", "error"}:
        return False
    key = str(chat["creation_idempotency_key"] or "")
    prefix = f"shell:{int(chat['shell_id'])}:wake:"
    if not key.startswith(prefix) or not key[len(prefix):].isdecimal():
        return False
    if con.execute(
        "SELECT 1 FROM sprint_participant_conversations WHERE conversation_id=?",
        (conversation_id,),
    ).fetchone():
        return False
    # An engine turn without a receipt is unused when it was withdrawn
    # (cancelled, never dispatched) or superseded by a later busy retry of the
    # same prompt, which took over its receipt; the run checks below prove it
    # never reached a process.
    foreign = con.execute(
        "SELECT 1 FROM conversation_messages m WHERE m.conversation_id=? AND ("
        "m.sender_kind<>'engine' OR m.sender_ref<>'sprint-runtime' "
        "OR m.state IN ('queued','running') OR (m.state<>'cancelled' AND NOT EXISTS ("
        "SELECT 1 FROM engine_wake_receipts e WHERE e.conversation_message_id="
        "m.message_id) AND NOT EXISTS (SELECT 1 FROM conversation_messages retry "
        "WHERE retry.conversation_id=m.conversation_id "
        "AND retry.message_id>m.message_id AND retry.sender_kind='engine' "
        "AND retry.sender_ref='sprint-runtime' AND retry.body=m.body "
        "AND retry.idempotency_key GLOB 'engine-wake:*:busy:*')) "
        "OR EXISTS (SELECT 1 FROM engine_wake_receipts e "
        "WHERE e.conversation_message_id=m.message_id AND e.settled_at IS NULL)) "
        "LIMIT 1",
        (conversation_id,),
    ).fetchone()
    if foreign is not None:
        return False
    marks = ",".join("?" for _ in _UNSTARTED_ERRORS)
    ran = con.execute(
        "SELECT 1 FROM conversation_runs WHERE conversation_id=? AND ("
        f"state<>'failed' OR COALESCE(error_code,'') NOT IN ({marks}) "
        "OR process_pid IS NOT NULL OR started_at IS NOT NULL) LIMIT 1",
        (conversation_id, *_UNSTARTED_ERRORS),
    ).fetchone()
    if ran is not None:
        return False
    if con.execute(
        "SELECT 1 FROM conversation_outbox WHERE conversation_id=? "
        "AND state IN ('pending','claimed') LIMIT 1",
        (conversation_id,),
    ).fetchone():
        return False
    active = con.execute(
        "SELECT process_pid FROM active_shell_chats WHERE chat_id=?",
        (conversation_id,),
    ).fetchone()
    if active is not None and active["process_pid"] is not None:
        return False
    changed = con.execute(
        "UPDATE conversations SET state='closed',closed_at=datetime('now'),"
        "last_activity_at=datetime('now'),version=version+1 "
        "WHERE conversation_id=? AND state=?",
        (conversation_id, chat["state"]),
    ).rowcount
    if changed != 1:
        return False
    con.execute("DELETE FROM active_shell_chats WHERE chat_id=?", (conversation_id,))
    import sprint_participant_chats

    sprint_participant_chats._append_event(
        con, conversation_id, "conversation.closed",
        {"reason": "wake routed to the CLI inbox; chat never ran", "state": "closed"},
    )
    return True
