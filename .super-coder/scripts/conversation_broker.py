#!/usr/bin/env python3
"""Durable, event-driven browser conversation broker.

The API commits messages and transactional outbox intents; this service is
notified only after that commit.  It leases the oldest eligible turn, holds the
database-enforced per-shell mutation lock, delegates one native turn to the
harness adapter, and commits normalized events in conversation order.

The recovery rule is intentionally conservative: a leased run has not crossed
the native-dispatch boundary and is safe to start, while a starting/running run
is inspected by exact native session/run reference.  An outcome that cannot be
proved is recorded as unknown and is never replayed.
"""

from __future__ import annotations

import json
import os
import queue
import socket
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any

import active_chat_registry
import compaction_settings
import conversation_compaction
import conversation_events
import conversation_git_targets
import conversation_retention
import db_driver
import route_transport
import run_processes
from conversation_adapters import (
    AdapterError,
    ConversationAdapter,
    ConversationContext,
    NativeTurn,
    NormalizedEvent,
    adapter_for,
)
from conversation_adapters.base import (
    STEER_ACCEPTED,
    STEER_DECLINED,
    STEER_DEFERRED,
    STEER_UNCERTAIN,
    TERMINAL_EVENTS,
    SteerResult,
    SteerTaken,
    TurnInputs,
    terminal_outcome,
)
from conversation_state import require_transition

LIVE_RUN_STATES = frozenset({"leased", "starting", "running"})
TERMINAL_RUN_STATES = frozenset({"succeeded", "failed", "cancelled", "unknown"})
TERMINAL_MESSAGE_STATES = frozenset({"completed", "failed", "cancelled"})
# A lingering process that only reports usage or its session is not new work.
CONVERSATION_EVENT_TYPES = conversation_events.CONVERSATION_EVENT_TYPES
QUIET_EVENTS = frozenset({"usage", "session.started"})
DEFAULT_LEASE_SECONDS = 30
DEFAULT_HEARTBEAT_SECONDS = 10
DEFAULT_RECOVERY_SECONDS = 5
DEFAULT_RECONCILE_ATTEMPTS = 3
DEFAULT_MAX_WORKERS = 8
DEFAULT_EVENT_BATCH_SIZE = 64
DEFAULT_EVENT_BACKLOG_SIZE = 1024
DEFAULT_EVENT_FLUSH_SECONDS = 0.1
DEFAULT_BUSY_RETRY_ATTEMPTS = 6
DEFAULT_LINGER_GRACE_SECONDS = 3.0
DEFAULT_MAX_DEFERRALS = 120
# Live steering (decision #496): queued messages offered to one running turn
# per pass, so one pass never holds its worker for an unbounded queue.
STEER_PASS_LIMIT = 16
STEER_UNKNOWN = "HARNESS_STEER_UNKNOWN"
_STREAM_END = object()

# The run that may take a live steer: running under this broker's lease as
# the exact native turn, not stopping, not a compaction, in an open chat that
# is the shell's active chat on a non-Admin shell (decisions #424, #496).
_STEER_HOST_SQL = (
    "SELECT r.run_id,r.conversation_id,r.trigger_message_id,c.shell_id,"
    "s.shortname,s.flavor FROM conversation_runs r "
    "JOIN conversations c ON c.conversation_id=r.conversation_id "
    "JOIN shells s ON s.shell_id=c.shell_id "
    "JOIN active_shell_chats active "
    " ON active.shell_id=c.shell_id AND active.chat_id=c.conversation_id "
    "JOIN conversation_messages trigger_message "
    " ON trigger_message.message_id=r.trigger_message_id "
    "WHERE r.run_id=:run_id AND r.state='running' AND r.lease_owner=:owner "
    "AND r.runner_ref=:run_ref AND c.state='running' "
    "AND COALESCE(s.flavor,'')<>'admin' "
    "AND NOT "
    + conversation_compaction.manual_compact_sql("trigger_message")
    + " AND NOT EXISTS (SELECT 1 FROM conversation_events stop "
    " WHERE stop.run_id=r.run_id "
    " AND stop.event_type='run.interrupt.requested') "
    "AND NOT EXISTS ("
    " SELECT 1 FROM conversation_events closing "
    " WHERE closing.conversation_id=c.conversation_id "
    " AND closing.event_type='conversation.close.requested'"
    " AND closing.sequence>COALESCE(("
    "  SELECT MAX(reopened.sequence) "
    "  FROM conversation_events reopened "
    "  WHERE reopened.conversation_id=closing.conversation_id "
    "  AND reopened.event_type='conversation.reopened'),0))"
)

# An engine turn is steered only when every fact it carries is a job or run
# outcome from the runs ledger, still open and not on a busy retry: the
# provenance is the ledger row, never the text. PR event notices and every
# other wake wait for the turn boundary (decision #458).
_STEERABLE_ENGINE_SQL = (
    "EXISTS (SELECT 1 FROM engine_wake_receipts e "
    " WHERE e.conversation_message_id=m.message_id) "
    "AND NOT EXISTS (SELECT 1 FROM engine_wake_receipts e "
    " JOIN wake_message w ON w.message_id=e.message_id "
    " WHERE e.conversation_message_id=m.message_id AND ("
    "  e.settled_at IS NOT NULL OR e.retry_at IS NOT NULL "
    "  OR e.busy_attempts>0 OR w.sprint_id IS NOT NULL "
    "  OR w.message_kind<>'result' "
    "  OR NOT EXISTS (SELECT 1 FROM runs ledger "
    "   WHERE ledger.message_id=w.message_id)))"
)


# A PR event notice from the PR watcher, known by the wake facts the engine
# message carries, never by its text: every fact is a notification the
# watcher keyed ``pr-transition:`` (sprint_pr_watcher). It waits for the turn
# boundary (decision #458) without holding later messages back.
_PR_NOTICE_PREFIX = "pr-transition:"
_PR_NOTICE_SQL = (
    "(m.sender_kind='engine' AND m.sender_ref='sprint-runtime' "
    "AND m.message_kind='prompt' "
    "AND EXISTS (SELECT 1 FROM engine_wake_receipts e "
    " WHERE e.conversation_message_id=m.message_id) "
    "AND NOT EXISTS (SELECT 1 FROM engine_wake_receipts e "
    " JOIN wake_message w ON w.message_id=e.message_id "
    " WHERE e.conversation_message_id=m.message_id AND ("
    "  w.message_kind<>'notification' OR w.sprint_id IS NOT NULL "
    "  OR substr(COALESCE(w.idempotency_key,''),1,"
    + str(len(_PR_NOTICE_PREFIX))
    + ")<>'"
    + _PR_NOTICE_PREFIX
    + "')))"
)

def unexpected_error_code(exc: Exception) -> str:
    """Classify an internal exception without persisting its message."""
    return f"BROKER_RUN_{type(exc).__name__.upper()}"[:255]


class BrokerError(RuntimeError):
    """Stable broker failure for the API boundary."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class BrokerInvariantError(BrokerError):
    """Durable state contradicts the exact native identity contract."""


@dataclass(frozen=True)
class BrokerRun:
    run_id: int
    conversation_id: str
    message_id: int
    shell_id: int
    harness: str
    provider: str | None
    model: str | None
    effort: str | None
    worktree: Path
    title: str | None
    body: str
    session_before: str | None
    session_after: str | None
    runner_ref: str | None
    state: str
    interrupt_requested: bool = False
    route_contract_version: int = 1
    route_binding: Mapping[str, Any] | None = None
    binding_digest: str | None = None
    lifecycle_epoch: int = 1
    process_pid: int | None = None
    process_start_ticks: int | None = None
    process_group_id: int | None = None
    transcript_path: str | None = None
    transcript_offset: int | None = None
    # True when the trigger is the engine's manual compact request: the run
    # asks the harness to compact the stored session instead of sending a
    # message (Feature #95).
    compaction: bool = False

    def context(self) -> ConversationContext:
        # Browser conversations run with worktree command access.
        # Each adapter chooses its native mechanism; there is no shared
        # requirement for a literal --sandbox flag.
        return ConversationContext(
            worktree=self.worktree,
            provider=self.provider,
            model=self.model,
            effort=self.effort,
            permission_mode="unrestricted",
            title=self.title,
            route_binding=self.route_binding,
            binding_digest=self.binding_digest,
            conversation_id=self.conversation_id,
            lifecycle_epoch=self.lifecycle_epoch,
        )


@dataclass(frozen=True)
class SteerCandidate:
    """The next queued message a running turn may take (decision #496)."""

    message_id: int
    body: str
    engine: bool
    shortname: str
    flavor: str | None


@dataclass(frozen=True)
class OpenSteer:
    """A message sent into a run whose turn has not ended yet."""

    message_id: int
    body: str
    state: str
    client_ref: str


@dataclass(frozen=True)
class SteerRead:
    """The running turn read a steered message (decision #496).

    Kept in the run's ordered persistence queue with the stream's events, so
    the ``message.steered`` line is committed before, or in the same
    transaction as, anything the turn said after reading it.
    """

    run_id: int
    message_id: int
    evidence: str = "turn input"


@dataclass(frozen=True)
class CompactionState:
    """What one chat's event log says about its context, read at dispatch."""

    # Sequence of a ``context.compacted`` event no dispatched message has
    # been re-grounded for yet, or None when there is nothing to say.
    pending_compaction: int | None = None
    context_tokens: int | None = None
    context_window: int | None = None
    # The harness's auto-compaction trigger in effect for this turn (saved,
    # then environment, then default; None when auto compaction is off or
    # the harness has no settings). Read at each dispatch: no restart.
    trigger_tokens: int | None = None


@dataclass
class _ActiveRun:
    run: BrokerRun
    adapter: ConversationAdapter | None = None
    turn: NativeTurn | None = None
    interrupt_requested: bool = False
    interrupt_sent: bool = False
    continuation_run_id: int | None = None
    # Live steering (decision #496). ``steer_wanted`` is raised by every
    # commit wake and read by this run's own worker; ``steer_closed`` ends
    # steering for the rest of the turn after a refusal or an unknown answer,
    # so a refusal can never become a retry loop.
    steer_wanted: bool = True
    steer_closed: bool = False
    steer_retry_at: float = 0.0
    # Client reference -> message id for inputs this worker steered, so the
    # stream's ``SteerTaken`` marker names its message.
    steer_refs: dict[str, int] = field(default_factory=dict)
    # Client references sent into the turn whose read this worker has not
    # yet consumed from the stream. The process still owes the run that
    # work, so a held result cannot finish it early (``_lingers``).
    steer_unread: set[str] = field(default_factory=set)
    # What this worker proved each steered message's fate to be (message id
    # -> read). Kept until the run ends, which applies any the store could
    # not yet write (busy writer), so a proof is never lost to contention.
    steer_verdicts: dict[int, bool] = field(default_factory=dict)
    # The turn's own record shows it read its trigger's prompt: a wake the
    # prompt carries is consumed by this run, settled when the run ends.
    host_consumed: bool = False
    context: ConversationContext | None = None
    # The native run reference the run row currently names. A harness that
    # learns its turn id only after dispatch (a Codex manual compaction)
    # changes ``turn.run_ref``; the row follows so recovery finds the turn.
    runner_ref: str | None = None

    @property
    def run_id(self) -> int:
        """The run this worker writes to: the continuation once one is open."""
        return self.continuation_run_id or self.run.run_id


def _with_exit_code(event: NormalizedEvent, exit_code: Any) -> NormalizedEvent:
    """Stamp the verified process exit onto the terminal the stream carried."""
    if not isinstance(exit_code, int) or "exit_code" in event.payload:
        return event
    return NormalizedEvent(
        event.type,
        {**dict(event.payload), "exit_code": exit_code},
        event.native_type,
        event.interrupt_evidence,
    )


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class BrokerStore:
    """Short SQLite transactions for the broker state machine."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        connect: Callable[[], Any] | None = None,
        clock: Callable[[], datetime] = _utcnow,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
    ) -> None:
        self.db_path = str(db_path)
        self._connect = connect
        self.clock = clock
        self.lease_seconds = lease_seconds

    def connect(self):
        return (
            self._connect()
            if self._connect is not None
            else db_driver.connect(self.db_path)
        )

    def _times(self) -> tuple[str, str]:
        now = self.clock()
        return _stamp(now), _stamp(now + timedelta(seconds=self.lease_seconds))

    @staticmethod
    def _payload(payload: Mapping[str, Any] | None) -> str:
        encoded = json.dumps(
            dict(payload or {}),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        if len(encoded.encode()) > 262144:
            raise BrokerError(
                "CONVERSATION_EVENT_TOO_LARGE",
                "normalized event payload exceeds 262144 bytes",
            )
        return encoded

    @staticmethod
    def _append_event(
        con,
        *,
        conversation_id: str,
        event_type: str,
        payload: Mapping[str, Any] | None,
        message_id: int | None,
        run_id: int | None,
    ) -> int:
        sequence = con.execute(
            "SELECT COALESCE(MAX(sequence),0)+1 "
            "FROM conversation_events WHERE conversation_id=?",
            (conversation_id,),
        ).fetchone()[0]
        con.execute(
            "INSERT INTO conversation_events "
            "(conversation_id,sequence,event_type,payload,message_id,run_id) "
            "VALUES (?,?,?,?,?,?)",
            (
                conversation_id,
                sequence,
                conversation_events.require_event_type(event_type),
                BrokerStore._payload(payload),
                message_id,
                run_id,
            ),
        )
        return int(sequence)

    @staticmethod
    def _compaction_recorded(con, conversation_id: str, event) -> bool:
        """True when this exact compaction is already in the chat's log.

        A harness that names its compaction (Claude's boundary ``uuid``) is
        seen twice when a turn is recovered: once on the pipe before the
        restart and again when the transcript is replayed from the turn's
        start. The second reading is dropped so the chat shows one marker.
        A compaction request's cost that names its record (Kimi's
        ``usage_ref``) is kept once in the same way.
        """
        key = {
            "context.compacted": "compaction_ref",
            "usage": "usage_ref",
        }.get(event.type)
        if key is None:
            return False
        ref = event.payload.get(key)
        if not isinstance(ref, str) or not ref:
            return False
        rows = con.execute(
            "SELECT payload FROM conversation_events "
            "WHERE conversation_id=? AND event_type=? "
            "ORDER BY sequence DESC LIMIT 50",
            (conversation_id, event.type),
        ).fetchall()
        for row in rows:
            try:
                recorded = json.loads(row["payload"])
            except (TypeError, ValueError):
                continue
            if isinstance(recorded, dict) and recorded.get(key) == ref:
                return True
        return False

    @staticmethod
    def _route_from_row(
        row,
    ) -> tuple[int, dict[str, Any] | None, str | None]:
        contract_version = int(row["route_contract_version"])
        if contract_version == 1:
            return contract_version, None, None
        if contract_version not in {
            route_transport.route_bindings.V2_CONTRACT_VERSION,
            route_transport.route_bindings.LIVE_NATIVE_CONTRACT_VERSION,
        }:
            raise BrokerInvariantError(
                "CONVERSATION_ROUTE_INVALID",
                f"unsupported conversation route contract: {contract_version}",
            )
        try:
            binding = json.loads(row["route_binding"])
        except (TypeError, json.JSONDecodeError) as exc:
            raise BrokerInvariantError(
                "CONVERSATION_ROUTE_INVALID",
                "versioned conversation route binding is not valid JSON",
            ) from exc
        if not isinstance(binding, dict):
            raise BrokerInvariantError(
                "CONVERSATION_ROUTE_INVALID",
                "versioned conversation route binding must be an object",
            )
        try:
            route_transport.route_bindings.validate_binding(binding)
        except (
            TypeError,
            route_transport.route_bindings.RouteResolutionError,
        ) as exc:
            raise BrokerInvariantError(
                "CONVERSATION_ROUTE_INVALID",
                "versioned conversation route binding is invalid",
            ) from exc
        return (
            contract_version,
            binding,
            route_transport.route_bindings.digest_json(binding),
        )

    @staticmethod
    def _run_from_row(row) -> BrokerRun:
        contract_version, binding, binding_digest = BrokerStore._route_from_row(row)
        return BrokerRun(
            run_id=int(row["run_id"]),
            conversation_id=row["conversation_id"],
            message_id=int(row["trigger_message_id"]),
            shell_id=int(row["shell_id"]),
            harness=row["harness"],
            provider=row["provider"],
            model=row["model"],
            effort=row["effort"],
            worktree=Path(row["worktree"]),
            title=row["title"],
            body=row["body"],
            session_before=row["harness_session_before"],
            session_after=row["harness_session_after"],
            runner_ref=row["runner_ref"],
            state=row["run_state"],
            interrupt_requested=bool(row["interrupt_requested"]),
            route_contract_version=contract_version,
            route_binding=binding,
            binding_digest=binding_digest,
            lifecycle_epoch=int(row["lifecycle_epoch"]),
            process_pid=row["process_pid"],
            process_start_ticks=row["process_start_ticks"],
            process_group_id=row["process_group_id"],
            transcript_path=row["transcript_path"],
            transcript_offset=row["transcript_offset"],
            compaction=bool(row["manual_compaction"]),
        )

    @staticmethod
    def _run_select() -> str:
        return (
            "SELECT r.run_id,r.conversation_id,r.trigger_message_id,r.shell_id,"
            "r.harness_session_before,r.harness_session_after,r.runner_ref,"
            "r.process_pid,r.process_start_ticks,r.process_group_id,"
            "r.transcript_path,r.transcript_offset,"
            "r.state AS run_state,c.harness,c.provider,c.model,c.effort,"
            "c.route_contract_version,c.route_binding,"
            "c.worktree,c.title,m.body,"
            + conversation_compaction.manual_compact_sql("m")
            + " AS manual_compaction,"
            "1+(SELECT COUNT(*) FROM conversation_events reopened "
            " WHERE reopened.conversation_id=r.conversation_id "
            " AND reopened.event_type='conversation.reopened') AS lifecycle_epoch,"
            "EXISTS(SELECT 1 FROM conversation_events ie "
            " WHERE ie.run_id=r.run_id "
            " AND ie.event_type='run.interrupt.requested') "
            "AS interrupt_requested "
            "FROM conversation_runs r "
            "JOIN conversations c ON c.conversation_id=r.conversation_id "
            "JOIN conversation_messages m "
            " ON m.message_id=r.trigger_message_id "
        )

    def claim_next(self, owner: str) -> BrokerRun | None:
        """Atomically turn the oldest eligible outbox intent into a leased run.

        The earlier-message predicate provides per-conversation ordering.  The
        live-run indexes are the final shell/conversation mutation fences.
        """
        con = self.connect()
        now, expires = self._times()
        try:
            with db_driver.write_transaction(con, "conversation.broker.claim"):
                row = con.execute(
                    "SELECT o.outbox_id,o.conversation_id,o.message_id,o.attempts,"
                    "c.shell_id,c.harness,c.provider,c.model,c.effort,"
                    "c.route_contract_version,c.route_binding,c.worktree,"
                    "CASE WHEN COALESCE(julianday(c.title_created_at),julianday(c.created_at),0)"
                    ">julianday(:cutoff) THEN c.title END AS title,"
                    "c.harness_session_ref,m.body,m.state AS message_state,"
                    + conversation_compaction.manual_compact_sql("m")
                    + " AS manual_compaction,"
                    "1+(SELECT COUNT(*) FROM conversation_events reopened "
                    " WHERE reopened.conversation_id=c.conversation_id "
                    " AND reopened.event_type='conversation.reopened') AS lifecycle_epoch "
                    "FROM conversation_outbox o "
                    "JOIN conversations c "
                    " ON c.conversation_id=o.conversation_id "
                    "JOIN active_shell_chats active "
                    " ON active.shell_id=c.shell_id "
                    " AND active.chat_id=c.conversation_id "
                    "JOIN conversation_messages m ON m.message_id=o.message_id "
                    "WHERE o.state='pending' AND c.state='queued' "
                    "AND NOT EXISTS ("
                    " SELECT 1 FROM conversation_events closing "
                    " WHERE closing.conversation_id=c.conversation_id "
                    " AND closing.event_type='conversation.close.requested'"
                    " AND closing.sequence>COALESCE(("
                    "  SELECT MAX(reopened.sequence) "
                    "  FROM conversation_events reopened "
                    "  WHERE reopened.conversation_id=closing.conversation_id "
                    "  AND reopened.event_type='conversation.reopened'),0)"
                    ") "
                    "AND m.state IN ('accepted','queued') AND "
                    + conversation_retention.dispatch_fresh_sql("m", "c", ":cutoff")
                    + " "
                    "AND NOT EXISTS ("
                    " SELECT 1 FROM conversation_messages earlier "
                    " WHERE earlier.conversation_id=m.conversation_id "
                    " AND earlier.message_id<m.message_id "
                    " AND earlier.state IN ('accepted','queued','running')) "
                    "AND NOT EXISTS ("
                    " SELECT 1 FROM conversation_runs live "
                    " WHERE live.shell_id=c.shell_id "
                    " AND live.state IN ('leased','starting','running')) "
                    "ORDER BY o.outbox_id LIMIT 1",
                    {"cutoff": conversation_retention.cutoff_stamp(self.clock())},
                ).fetchone()
                if row is None:
                    return None

                updated = con.execute(
                    "UPDATE conversation_outbox SET state='claimed',claim_owner=?,"
                    "claimed_at=?,lease_expires_at=?,attempts=attempts+1 "
                    "WHERE outbox_id=? AND state='pending'",
                    (owner, now, expires, row["outbox_id"]),
                ).rowcount
                if updated != 1:
                    return None

                attempt = int(row["attempts"]) + 1
                if row["message_state"] == "accepted":
                    require_transition("message", "accepted", "queued")
                    con.execute(
                        "UPDATE conversation_messages SET state='queued' "
                        "WHERE message_id=?",
                        (row["message_id"],),
                    )
                require_transition("message", "queued", "running")
                con.execute(
                    "UPDATE conversation_messages SET state='running' "
                    "WHERE message_id=?",
                    (row["message_id"],),
                )

                cur = con.execute(
                    "INSERT INTO conversation_runs "
                    "(conversation_id,shell_id,trigger_message_id,attempt,"
                    "harness_session_before,state,lease_owner,lease_expires_at,"
                    "heartbeat_at) VALUES (?,?,?,?,?,'leased',?,?,?)",
                    (
                        row["conversation_id"],
                        row["shell_id"],
                        row["message_id"],
                        attempt,
                        row["harness_session_ref"],
                        owner,
                        expires,
                        now,
                    ),
                )
                run_id = int(cur.lastrowid)
                require_transition("outbox", "claimed", "dispatched")
                con.execute(
                    "UPDATE conversation_outbox SET state='dispatched',run_id=?,"
                    "dispatched_at=? WHERE outbox_id=?",
                    (run_id, now, row["outbox_id"]),
                )
                require_transition("conversation", "queued", "running")
                con.execute(
                    "UPDATE conversations SET state='running',"
                    "last_activity_at=?,version=version+1 "
                    "WHERE conversation_id=?",
                    (now, row["conversation_id"]),
                )
                contract_version, binding, binding_digest = self._route_from_row(row)
                return BrokerRun(
                    run_id=run_id,
                    conversation_id=row["conversation_id"],
                    message_id=int(row["message_id"]),
                    shell_id=int(row["shell_id"]),
                    harness=row["harness"],
                    provider=row["provider"],
                    model=row["model"],
                    effort=row["effort"],
                    worktree=Path(row["worktree"]),
                    title=row["title"],
                    body=row["body"],
                    session_before=row["harness_session_ref"],
                    session_after=None,
                    runner_ref=None,
                    state="leased",
                    route_contract_version=contract_version,
                    route_binding=binding,
                    binding_digest=binding_digest,
                    lifecycle_epoch=int(row["lifecycle_epoch"]),
                    compaction=bool(row["manual_compaction"]),
                )
        except db_driver.IntegrityError as exc:
            # A second broker can race the eligibility read. BEGIN IMMEDIATE
            # serializes normal SQLite writers; the unique live-run indexes
            # remain the final fail-closed fence.
            detail = str(exc)
            if (
                "conversation_runs.shell_id" in detail
                or "conversation_runs.conversation_id" in detail
            ):
                return None
            raise
        finally:
            con.close()

    def adopt_recoverable(
        self,
        owner: str,
        *,
        startup: bool,
        limit: int,
    ) -> list[BrokerRun]:
        """Adopt bounded live runs from an expired broker lease.

        ``startup`` names the reconciliation trigger for callers and tests; it
        deliberately does not weaken the lease predicate. A second API process
        can reach startup before losing the listener bind race, so process
        startup alone is not proof that the current lease owner is dead.
        """
        if limit <= 0:
            return []
        con = self.connect()
        now, expires = self._times()
        try:
            with db_driver.write_transaction(con, "conversation.broker.adopt"):
                selected = con.execute(
                    self._run_select()
                    + "WHERE r.state IN ('leased','starting','running') "
                    "AND (r.process_pid IS NULL OR EXISTS ("
                    " SELECT 1 FROM active_shell_chats active "
                    " WHERE active.process_pid=r.process_pid "
                    " AND active.process_start_ticks=r.process_start_ticks"
                    ")) "
                    "AND r.lease_expires_at<=? ORDER BY r.run_id LIMIT ?",
                    (now, limit),
                ).fetchall()
                adopted: list[BrokerRun] = []
                for row in selected:
                    changed = con.execute(
                        "UPDATE conversation_runs SET lease_owner=?,"
                        "lease_expires_at=?,heartbeat_at=? "
                        "WHERE run_id=? AND state IN "
                        "('leased','starting','running')",
                        (owner, expires, now, row["run_id"]),
                    ).rowcount
                    if changed:
                        adopted.append(self._run_from_row(row))
                return adopted
        finally:
            con.close()

    def requeue_expired_claims(self) -> int:
        """Repair only pre-run claims; dispatched runs recover separately."""
        con = self.connect()
        now, _ = self._times()
        try:
            with db_driver.write_transaction(con, "conversation.broker.requeue"):
                count = con.execute(
                    "UPDATE conversation_outbox SET state='pending',"
                    "claim_owner=NULL,claimed_at=NULL,lease_expires_at=NULL,"
                    "last_error='expired before durable run creation' "
                    "WHERE state='claimed' AND lease_expires_at<=? "
                    "AND run_id IS NULL AND NOT EXISTS ("
                    " SELECT 1 FROM conversation_steers steer "
                    " WHERE steer.message_id=conversation_outbox.message_id "
                    " AND steer.state IN ('sending','acknowledged'))",
                    (now,),
                ).rowcount
                return int(count)
        finally:
            con.close()

    def _dispatch_row(self, con, run_id: int):
        return con.execute(
            "SELECT r.state,r.lease_owner,"
            + conversation_retention.dispatch_fresh_sql("m", "c", ":cutoff")
            + " AS fresh FROM conversation_runs r JOIN conversations c USING(conversation_id) "
            "JOIN conversation_messages m ON m.message_id=r.trigger_message_id "
            "WHERE r.run_id=:run_id",
            {"cutoff": conversation_retention.cutoff_stamp(self.clock()), "run_id": run_id},
        ).fetchone()

    def check_dispatch_age(self, run_id: int) -> None:
        con = self.connect()
        try:
            row = self._dispatch_row(con, run_id)
            if row is None:
                raise BrokerError("CONVERSATION_RUN_NOT_FOUND", str(run_id))
            if not row["fresh"]:
                raise BrokerError(
                    conversation_retention.EXPIRED_CODE,
                    "dispatch content or native session passed the retention boundary",
                )
        finally:
            con.close()

    def mark_starting(self, run_id: int, owner: str) -> None:
        con = self.connect()
        now, expires = self._times()
        try:
            with db_driver.write_transaction(
                con,
                "conversation.broker.mark_starting",
            ):
                row = self._dispatch_row(con, run_id)
                if row is None:
                    raise BrokerError("CONVERSATION_RUN_NOT_FOUND", str(run_id))
                require_transition("run", row["state"], "starting")
                if not row["fresh"]:
                    raise BrokerError(
                        conversation_retention.EXPIRED_CODE,
                        "dispatch content or native session passed the retention boundary",
                    )
                changed = con.execute(
                    "UPDATE conversation_runs SET state='starting',started_at=?,"
                    "heartbeat_at=?,lease_expires_at=? "
                    "WHERE run_id=? AND lease_owner=? AND state='leased'",
                    (now, now, expires, run_id, owner),
                ).rowcount
                if changed != 1:
                    raise BrokerError(
                        "CONVERSATION_RUN_LEASE_LOST",
                        f"run {run_id} is not leased by this broker",
                    )
        finally:
            con.close()

    def retry_retention_boundary(self, run_id: int, owner: str, seconds: float) -> bool:
        """Defer this same fresh, unstarted intent after retiring its old context."""
        con = self.connect()
        now = self.clock()
        try:
            con.execute("PRAGMA secure_delete=ON")
            with db_driver.write_transaction(con, "conversation.broker.retry_retention"):
                row = con.execute(
                    "SELECT conversation_id,trigger_message_id,archive_id,state,lease_owner "
                    "FROM conversation_runs WHERE run_id=?",
                    (run_id,),
                ).fetchone()
                if row is None or row["state"] != "leased" or row["lease_owner"] != owner:
                    # An adoption or terminal commit won the race. This
                    # worker must leave the current owner's run alone.
                    return True
                if not conversation_retention.refresh_unstarted_lease_in_transaction(
                    con, run_id, owner, now=now
                ):
                    return False
                con.execute(
                    "UPDATE conversation_runs SET lease_expires_at=?,heartbeat_at=? "
                    "WHERE run_id=?",
                    (_stamp(now + timedelta(seconds=seconds)), _stamp(now), run_id),
                )
                if con.execute(
                    "SELECT 1 FROM conversation_events WHERE run_id=? AND event_type='run.deferred' "
                    "AND json_extract(payload,'$.reason')='RETENTION_BINDING_EXPIRED' LIMIT 1",
                    (run_id,),
                ).fetchone() is None:
                    self._append_event(
                        con, conversation_id=row["conversation_id"], event_type="run.deferred",
                        payload={"reason": "RETENTION_BINDING_EXPIRED", "archive_id": row["archive_id"]},
                        message_id=int(row["trigger_message_id"]), run_id=run_id,
                    )
        finally:
            con.close()
        conversation_events.notify(row["conversation_id"])
        return True

    def bind_archive(self, run_id: int, owner: str, archive_id: int) -> None:
        """Attach the canonical shell session archive before native dispatch."""
        con = self.connect()
        try:
            with db_driver.write_transaction(
                con,
                "conversation.broker.bind_archive",
            ):
                changed = con.execute(
                    "UPDATE conversation_runs SET archive_id=? "
                    "WHERE run_id=? AND lease_owner=? AND state='leased' "
                    "AND (archive_id IS NULL OR EXISTS (SELECT 1 FROM conversation_events e "
                    "WHERE e.run_id=conversation_runs.run_id AND e.event_type='run.deferred' "
                    "AND json_extract(e.payload,'$.reason')='RETENTION_BINDING_EXPIRED'))",
                    (archive_id, run_id, owner),
                ).rowcount
                if changed != 1:
                    raise BrokerError(
                        "CONVERSATION_RUN_LEASE_LOST",
                        f"run {run_id} is not an unbound lease owned by this broker",
                    )
        finally:
            con.close()

    def mark_native_started(
        self,
        run_id: int,
        owner: str,
        turn: NativeTurn,
    ) -> None:
        """Capture exact native identity before consuming the event stream."""
        # Filesystem normalization is external preparation, never writer-lock
        # work. Conversation creation stores an already-resolved absolute path.
        actual_worktree = Path(turn.worktree).resolve()
        process = active_chat_registry.process_details(turn.process_ref)
        process_pid = process.pid if process is not None else None
        process_start_ticks = process.start_ticks if process is not None else None
        process_group_id = (
            process.process_group_id if process is not None else None
        )
        con = self.connect()
        now, expires = self._times()
        try:
            with db_driver.write_transaction(
                con,
                "conversation.broker.mark_native_started",
            ):
                row = con.execute(
                    "SELECT r.state,r.conversation_id,r.shell_id,r.trigger_message_id,"
                    "c.harness_session_ref,"
                    "c.harness,c.worktree "
                    "FROM conversation_runs r JOIN conversations c "
                    "ON c.conversation_id=r.conversation_id WHERE r.run_id=?",
                    (run_id,),
                ).fetchone()
                if row is None:
                    raise BrokerError("CONVERSATION_RUN_NOT_FOUND", str(run_id))
                if turn.harness != row["harness"]:
                    raise BrokerInvariantError(
                        "HARNESS_IDENTITY_MISMATCH",
                        f"conversation uses {row['harness']}, "
                        f"adapter returned {turn.harness}",
                    )
                if not turn.session_ref or not turn.run_ref:
                    raise BrokerInvariantError(
                        "HARNESS_IDENTITY_MISSING",
                        "adapter returned an empty native session or run reference",
                    )
                expected_worktree = Path(row["worktree"])
                if actual_worktree != expected_worktree:
                    raise BrokerInvariantError(
                        "HARNESS_WORKTREE_MISMATCH",
                        f"conversation is bound to {expected_worktree}, "
                        f"adapter returned {actual_worktree}",
                    )
                current_session = row["harness_session_ref"]
                if (
                    current_session is not None
                    and current_session != turn.session_ref
                ):
                    raise BrokerInvariantError(
                        "HARNESS_SESSION_MISMATCH",
                        f"conversation is bound to {current_session}, "
                        f"adapter returned {turn.session_ref}",
                    )
                if current_session is None and con.execute(
                    "SELECT 1 FROM conversation_retired_sessions "
                    "WHERE conversation_id=? AND session_ref=?",
                    (row["conversation_id"], turn.session_ref),
                ).fetchone() is not None:
                    raise BrokerInvariantError(
                        "HARNESS_SESSION_RETIRED",
                        "adapter returned a retired session reference for a fresh dispatch",
                    )
                require_transition("run", row["state"], "running")
                transcript_offset = turn.metadata.get("transcript_offset")
                changed = con.execute(
                    "UPDATE conversation_runs SET state='running',"
                    "harness_session_after=?,runner_ref=?,heartbeat_at=?,"
                    "lease_expires_at=?,process_pid=?,process_start_ticks=?,"
                    "process_group_id=?,transcript_path=?,transcript_offset=? "
                    "WHERE run_id=? AND lease_owner=? "
                    "AND state='starting'",
                    (
                        turn.session_ref,
                        turn.run_ref,
                        now,
                        expires,
                        process_pid,
                        process_start_ticks,
                        process_group_id,
                        turn.metadata.get("transcript_path"),
                        (
                            transcript_offset
                            if isinstance(transcript_offset, int)
                            else None
                        ),
                        run_id,
                        owner,
                    ),
                ).rowcount
                if changed != 1:
                    raise BrokerError(
                        "CONVERSATION_RUN_LEASE_LOST",
                        f"run {run_id} lost its starting lease",
                    )
                con.execute(
                    "UPDATE conversations SET harness_session_ref=?,"
                    "session_bound_at=CASE WHEN harness_session_ref IS NULL THEN "
                    "(SELECT created_at FROM conversation_messages WHERE message_id=?) "
                    "ELSE session_bound_at END,"
                    "last_activity_at=?,version=version+1 WHERE conversation_id=?",
                    (turn.session_ref, row["trigger_message_id"], now, row["conversation_id"]),
                )
                active_chat_registry.set_process(
                    con,
                    shell_id=int(row["shell_id"]),
                    chat_id=str(row["conversation_id"]),
                    pid=process_pid,
                    start_ticks=process_start_ticks,
                )
        finally:
            con.close()

    def compaction_state(
        self,
        conversation_id: str,
        harness: str | None = None,
    ) -> CompactionState:
        """Read one chat's compaction and meter state for the next dispatch.

        A compaction is pending while its event is newer than the last
        ``message.reground``: the line is owed once per compaction, however
        many compactions happened since the last dispatched message. With
        ``harness``, the harness's trigger in effect is read too.
        """
        con = self.connect()
        trigger: int | None = None
        try:
            if harness is not None:
                trigger = compaction_settings.effective_trigger(con, harness)
            row = con.execute(
                "SELECT "
                "(SELECT MAX(sequence) FROM conversation_events "
                " WHERE conversation_id=? AND event_type='context.compacted' "
                " AND sequence>(SELECT retired_through_sequence FROM conversations "
                "WHERE conversation_id=conversation_events.conversation_id)) "
                "AS compacted,"
                "(SELECT MAX(sequence) FROM conversation_events "
                " WHERE conversation_id=? AND event_type='message.reground') "
                "AS regrounded",
                (conversation_id, conversation_id),
            ).fetchone()
            meter = conversation_compaction.read_meter(con, conversation_id)
        finally:
            con.close()
        compacted = row["compacted"] if row is not None else None
        regrounded = row["regrounded"] if row is not None else None
        pending = (
            int(compacted)
            if compacted is not None
            and (regrounded is None or int(compacted) > int(regrounded))
            else None
        )
        return CompactionState(
            pending_compaction=pending,
            context_tokens=meter["context_tokens"],
            context_window=meter["context_window"],
            trigger_tokens=trigger,
        )

    def record_reground(self, run_id: int, compaction_sequence: int) -> int:
        """Record that this run's dispatched text carried the re-ground line.

        The stored message body is never changed: this event is the record
        that the engine, not the operator, added the line.
        """
        con = self.connect()
        try:
            with db_driver.write_transaction(
                con,
                "conversation.broker.record_reground",
            ):
                row = con.execute(
                    "SELECT conversation_id,trigger_message_id "
                    "FROM conversation_runs WHERE run_id=?",
                    (run_id,),
                ).fetchone()
                if row is None:
                    raise BrokerError("CONVERSATION_RUN_NOT_FOUND", str(run_id))
                sequence = self._append_event(
                    con,
                    conversation_id=row["conversation_id"],
                    event_type="message.reground",
                    payload={
                        "added_by": "engine",
                        "text": conversation_compaction.REGROUND_LINE,
                        "compaction_sequence": int(compaction_sequence),
                    },
                    message_id=row["trigger_message_id"],
                    run_id=run_id,
                )
                conversation_id = row["conversation_id"]
        finally:
            con.close()
        conversation_events.notify(conversation_id)
        return sequence

    def append_event(
        self,
        run_id: int,
        event: NormalizedEvent,
    ) -> int:
        # A compaction already in the log is not written twice; 0 says so.
        sequences = self.append_events(run_id, [event])
        return sequences[0] if sequences else 0

    def append_events(
        self,
        run_id: int,
        events: Sequence[NormalizedEvent | SteerRead],
    ) -> list[int]:
        """Commit one ordered batch of non-terminal native events.

        A ``SteerRead`` in the batch records its steer's delivery at its
        place in the order, in the same transaction.
        """
        if not events:
            return []
        for event in events:
            if isinstance(event, SteerRead):
                continue
            if event.type in TERMINAL_EVENTS:
                raise BrokerError(
                    "CONVERSATION_TERMINAL_EVENT_REQUIRES_FINISH",
                    event.type,
                )
        con = self.connect()
        now, _ = self._times()
        try:
            with db_driver.write_transaction(
                con,
                "conversation.broker.append_events",
            ):
                row = con.execute(
                    "SELECT r.conversation_id,r.trigger_message_id,r.state,"
                    "c.shell_id,c.harness,c.provider,c.model,c.title,c.created_at,"
                    "c.harness_session_ref,"
                    + conversation_compaction.manual_compact_sql("m")
                    + " AS manual_compaction FROM conversation_runs r "
                    "JOIN conversations c ON c.conversation_id=r.conversation_id "
                    "JOIN conversation_messages m "
                    " ON m.message_id=r.trigger_message_id "
                    "WHERE r.run_id=?",
                    (run_id,),
                ).fetchone()
                if row is None:
                    raise BrokerError("CONVERSATION_RUN_NOT_FOUND", str(run_id))
                if row["state"] not in LIVE_RUN_STATES:
                    raise BrokerError(
                        "CONVERSATION_RUN_TERMINAL",
                        f"run {run_id} is already {row['state']}",
                    )
                manual = bool(row["manual_compaction"])
                # An engine request's marker carries the request's cause; a
                # compaction the harness made on its own is ``harness``.
                request = (
                    conversation_compaction.request_record(
                        con, row["conversation_id"], int(row["trigger_message_id"])
                    )
                    if manual and any(
                        isinstance(event, NormalizedEvent)
                        and event.type == "context.compacted"
                        for event in events
                    )
                    else None
                )
                sequences = []
                for event in events:
                    if isinstance(event, SteerRead):
                        _deliver_steer_in(
                            con,
                            event.run_id,
                            event.message_id,
                            evidence=event.evidence,
                            now=now,
                        )
                        continue
                    if manual and event.type not in (
                        conversation_compaction.MANUAL_COMPACT_RUN_EVENTS
                    ):
                        # A manual compaction records that the harness
                        # compacted, never the summary it streamed.
                        continue
                    if self._compaction_recorded(
                        con, row["conversation_id"], event
                    ):
                        continue
                    payload = dict(event.payload)
                    if manual and event.type == "usage":
                        # The summarising request's tokens are a cost of the
                        # chat, kept under their own scope so they never read
                        # as the size of its context.
                        payload = conversation_compaction.compaction_usage_payload(
                            payload
                        )
                        if payload is None:
                            continue
                    if event.native_type:
                        payload["native_type"] = event.native_type
                    if event.interrupt_evidence:
                        payload["interrupt_evidence"] = event.interrupt_evidence
                    marker = manual and event.type == "context.compacted"
                    if marker:
                        # The engine asked for this one, whatever the harness
                        # states. It is recorded on the chat, not on the
                        # request's run: the transcript lists operator turns,
                        # and the marker has to show without one.
                        payload["trigger"] = "manual"
                        payload["request_message_id"] = int(
                            row["trigger_message_id"]
                        )
                        payload.update(request or {})
                    elif event.type == "context.compacted":
                        payload["cause"] = conversation_compaction.CAUSE_HARNESS
                    sequences.append(
                        self._append_event(
                            con,
                            conversation_id=row["conversation_id"],
                            event_type=event.type,
                            payload=payload,
                            message_id=(
                                None if marker else row["trigger_message_id"]
                            ),
                            run_id=None if marker else run_id,
                        )
                    )
                con.execute(
                    "UPDATE conversations SET last_activity_at=?,"
                    "version=version+1 WHERE conversation_id=?",
                    (now, row["conversation_id"]),
                )
                conversation_id = row["conversation_id"]
        finally:
            con.close()
        conversation_events.notify(conversation_id)
        return sequences

    def finish_run(
        self,
        run_id: int,
        outcome: str,
        *,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
        error_code: str | None = None,
        error_detail: str | None = None,
        exit_code: int | None = None,
        keep_process_link: bool = False,
        process_exited: bool = False,
        steer_verdicts: Mapping[int, bool] | None = None,
        host_consumed: bool = False,
    ) -> bool:
        """Commit terminal event and release every durable lock atomically.

        ``steer_verdicts`` and ``host_consumed`` are what the worker proved
        from the turn's own record (outside any transaction): each steered
        message read or not, and whether the trigger's prompt was read. They
        are applied here, so a busy writer earlier never loses them.

        ``keep_process_link`` finishes a run whose native process is still
        alive (a lingering turn): the reply becomes visible, but the registry
        keeps naming the process so nothing alive is invisible.
        ``process_exited`` is the opposite evidence: the caller watched the
        native process exit, so the run row stops naming a pid nothing can
        find.  A finish without either claim leaves identity to the reaper.
        """
        if outcome not in TERMINAL_RUN_STATES:
            raise BrokerError(
                "CONVERSATION_OUTCOME_INVALID",
                f"unsupported terminal outcome: {outcome}",
            )
        con = self.connect()
        now, _ = self._times()
        notify_ids: set[str] = set()
        try:
            evidence = (
                run_processes.termination_evidence(run_processes.last_snapshot(con, run_id))
                if process_exited else None
            )
            with db_driver.write_transaction(
                con,
                "conversation.broker.finish_run",
            ):
                row = con.execute(
                    "SELECT r.state,r.conversation_id,r.trigger_message_id,"
                    "c.state AS conversation_state,c.shell_id,"
                    "(SELECT "
                    + conversation_compaction.manual_compact_sql("m")
                    + " FROM conversation_messages m "
                    " WHERE m.message_id=r.trigger_message_id) "
                    "AS manual_compaction,"
                    "EXISTS(SELECT 1 FROM conversation_events closing "
                    " WHERE closing.conversation_id=r.conversation_id "
                    " AND closing.event_type='conversation.close.requested' "
                    " AND closing.sequence>COALESCE(("
                    "  SELECT MAX(reopened.sequence) "
                    "  FROM conversation_events reopened "
                    "  WHERE reopened.conversation_id=closing.conversation_id "
                    "  AND reopened.event_type='conversation.reopened'),0)) "
                    "AS close_requested "
                    "FROM conversation_runs r JOIN conversations c "
                    "ON c.conversation_id=r.conversation_id "
                    "WHERE r.run_id=?",
                    (run_id,),
                ).fetchone()
                if row is None:
                    raise BrokerError("CONVERSATION_RUN_NOT_FOUND", str(run_id))
                if row["state"] in TERMINAL_RUN_STATES:
                    return False
                run_processes.append_termination(con, run_id, evidence)
                require_transition("run", row["state"], outcome)
                message_state = {
                    "succeeded": "completed",
                    "failed": "failed",
                    "cancelled": "cancelled",
                    "unknown": "failed",
                }[outcome]
                message_current = con.execute(
                    "SELECT state FROM conversation_messages WHERE message_id=?",
                    (row["trigger_message_id"],),
                ).fetchone()[0]
                # A continuation finishes a message its lingering predecessor
                # already closed. The message machine has no exit from a
                # terminal state, so that first close stands for the turn.
                message_closed = message_current in TERMINAL_MESSAGE_STATES
                if not message_closed:
                    require_transition("message", message_current, message_state)
                # Messages this turn took mid-run end with it; a delivery
                # still in doubt is failed, never queued again (#496).
                settle_steers_in_transaction(
                    con, run_id, message_state, now=now, verdicts=steer_verdicts
                )
                if host_consumed:
                    from run_wakes import record_consumed_in_transaction

                    record_consumed_in_transaction(
                        con,
                        shell_id=row["shell_id"],
                        run_id=run_id,
                        conversation_message_id=int(row["trigger_message_id"]),
                        body=con.execute(
                            "SELECT body FROM conversation_messages "
                            "WHERE message_id=?",
                            (row["trigger_message_id"],),
                        ).fetchone()[0],
                    )
                close_after = bool(row["close_requested"])
                if close_after:
                    queued_ids = [
                        int(item["message_id"])
                        for item in con.execute(
                            "SELECT DISTINCT message_id FROM conversation_outbox "
                            "WHERE conversation_id=? "
                            "AND state IN ('pending','claimed')",
                            (row["conversation_id"],),
                        ).fetchall()
                    ]
                    if queued_ids:
                        marks = ",".join("?" for _ in queued_ids)
                        con.execute(
                            "UPDATE conversation_messages SET state='cancelled',"
                            "completed_at=? "
                            f"WHERE message_id IN ({marks}) "
                            "AND state IN ('accepted','queued','running')",
                            (now, *queued_ids),
                        )
                        con.execute(
                            "UPDATE conversation_outbox SET state='cancelled',"
                            "claim_owner=NULL,claimed_at=NULL,"
                            "lease_expires_at=NULL "
                            f"WHERE message_id IN ({marks}) "
                            "AND state IN ('pending','claimed')",
                            queued_ids,
                        )
                        conversation_compaction.settle_cancelled_requests(
                            con,
                            str(row["conversation_id"]),
                            queued_ids,
                            error_code="CONVERSATION_CLOSING",
                        )
                pending = (
                    con.execute(
                        "SELECT 1 FROM conversation_outbox "
                        "WHERE conversation_id=? "
                        "AND state IN ('pending','claimed') LIMIT 1",
                        (row["conversation_id"],),
                    ).fetchone()
                    is not None
                )
                manual = bool(row["manual_compaction"])
                # A manual compaction that failed leaves the session as it
                # was: the chat is not in error, it just was not compacted.
                conversation_target = (
                    "error"
                    if outcome in {"failed", "unknown"} and not manual
                    else "queued"
                    if pending
                    else "idle"
                )
                already_closed = row["conversation_state"] == "closed"
                if not already_closed:
                    require_transition(
                        "conversation",
                        row["conversation_state"],
                        conversation_target,
                    )
                con.execute(
                    "UPDATE conversation_runs SET state=?,ended_at=?,"
                    "exit_code=?,error_code=?,error_detail=?"
                    + (
                        ",process_pid=NULL,process_start_ticks=NULL,"
                        "process_group_id=NULL"
                        if process_exited
                        else ""
                    )
                    + " WHERE run_id=?",
                    (
                        outcome,
                        now,
                        exit_code,
                        error_code,
                        (error_detail or "")[:16384] or None,
                        run_id,
                    ),
                )
                if not keep_process_link:
                    active_chat_registry.clear_process(
                        con,
                        shell_id=int(row["shell_id"]),
                        chat_id=str(row["conversation_id"]),
                    )
                if not message_closed:
                    con.execute(
                        "UPDATE conversation_messages SET state=?,completed_at=? "
                        "WHERE message_id=?",
                        (message_state, now, row["trigger_message_id"]),
                    )
                if not already_closed:
                    con.execute(
                        "UPDATE conversations SET state=?,last_activity_at=?,"
                        "version=version+1 WHERE conversation_id=?",
                        (conversation_target, now, row["conversation_id"]),
                    )
                terminal_payload = dict(payload or {})
                terminal_payload.setdefault("outcome", outcome)
                self._append_event(
                    con,
                    conversation_id=row["conversation_id"],
                    event_type=event_type,
                    payload=terminal_payload,
                    message_id=row["trigger_message_id"],
                    run_id=run_id,
                )
                if manual:
                    self._append_compaction_outcome(
                        con,
                        conversation_id=row["conversation_id"],
                        message_id=int(row["trigger_message_id"]),
                        outcome=outcome,
                        error_code=error_code,
                        error_detail=error_detail,
                    )
                if close_after and not already_closed:
                    require_transition(
                        "conversation",
                        conversation_target,
                        "closed",
                    )
                    con.execute(
                        "UPDATE conversations SET state='closed',closed_at=?,"
                        "last_activity_at=?,version=version+1 "
                        "WHERE conversation_id=?",
                        (now, now, row["conversation_id"]),
                    )
                    self._append_event(
                        con,
                        conversation_id=row["conversation_id"],
                        event_type="conversation.closed",
                        payload={"state": "closed", "recovered": True},
                        message_id=None,
                        run_id=run_id,
                    )
                # Any turn that ends, failed and unproven ones included,
                # is checked; an operator's Stop (cancelled) is not.
                if (
                    outcome in ("succeeded", "failed", "unknown")
                    and not manual
                    and not close_after
                    and not already_closed
                ):
                    self._threshold_compaction(
                        con,
                        str(row["conversation_id"]),
                        run_id=run_id,
                        trigger_message_id=int(row["trigger_message_id"]),
                    )
                notify_ids.add(str(row["conversation_id"]))
                conversation_id = row["conversation_id"]
        finally:
            con.close()
        for notify_id in notify_ids or {str(conversation_id)}:
            conversation_events.notify(notify_id)
        conversation_git_targets.safely_observe_and_persist(
            self.db_path,
            str(conversation_id),
        )
        return True

    @staticmethod
    def _threshold_compaction(
        con,
        conversation_id: str,
        *,
        run_id: int,
        trigger_message_id: int,
    ) -> None:
        """The between-turn check (spec #275 "Threshold compaction").

        Runs inside the transaction that ends the turn, so the request is
        queued before anything else can be: the compaction runs next, while
        the cache is warm. A failure here is logged and undone on its own;
        it never fails the turn's end.
        """
        con.execute("SAVEPOINT threshold_compaction")
        try:
            conversation_compaction.threshold_compaction(
                con,
                conversation_id,
                run_id=run_id,
                trigger_message_id=trigger_message_id,
            )
        except Exception as exc:  # noqa: BLE001 - the turn's end must commit
            con.execute("ROLLBACK TO threshold_compaction")
            print(
                f"conversation-broker: run {run_id} threshold compaction "
                f"check failed: {exc}",
                flush=True,
            )
        finally:
            con.execute("RELEASE threshold_compaction")

    @staticmethod
    def _append_compaction_outcome(
        con,
        *,
        conversation_id: str,
        message_id: int,
        outcome: str,
        error_code: str | None,
        error_detail: str | None,
    ) -> int | None:
        """Close one manual compact request with exactly one visible result.

        The marker (``context.compacted``) is written while the run streams.
        When the run ends without one, this writes the other result: the
        error line for a run that did not succeed, or the notice that the
        harness finished without reporting a compaction. Both sit on the
        chat, not on the request's run, like the marker. Nothing is written
        when a result is already in the log, so a request has one.
        """
        requested = con.execute(
            "SELECT COALESCE(MAX(sequence),0) FROM conversation_events "
            "WHERE conversation_id=? AND message_id=? AND event_type=?",
            (
                conversation_id,
                message_id,
                conversation_compaction.COMPACTION_REQUESTED,
            ),
        ).fetchone()[0]
        settled = con.execute(
            "SELECT 1 FROM conversation_events "
            "WHERE conversation_id=? AND sequence>? "
            "AND event_type IN ('context.compacted',?,?) LIMIT 1",
            (
                conversation_id,
                int(requested),
                conversation_compaction.COMPACTION_FAILED,
                conversation_compaction.COMPACTION_NOT_REPORTED,
            ),
        ).fetchone()
        if settled is not None:
            return None
        if outcome == "succeeded":
            event_type = conversation_compaction.COMPACTION_NOT_REPORTED
            payload: dict[str, Any] = {}
        else:
            event_type = conversation_compaction.COMPACTION_FAILED
            payload = {"outcome": outcome}
            if error_code:
                payload["error"] = error_code
            if error_detail:
                payload["detail"] = error_detail[:2000]
        payload["request_message_id"] = message_id
        # The outcome names its request's cause, as the marker does.
        payload.update(
            conversation_compaction.request_record(con, conversation_id, message_id)
        )
        return BrokerStore._append_event(
            con,
            conversation_id=conversation_id,
            event_type=event_type,
            payload=payload,
            message_id=None,
            run_id=None,
        )

    def open_continuation(self, run_id: int, owner: str) -> int | None:
        """Reopen a lingering turn as the next attempt of the same message.

        A lingering finish closed the run while its native process kept
        working, so later output still belongs to that trigger message: the
        continuation copies the finished run's native and process identity
        under ``attempt+1``.  The conversation walks idle -> queued -> running
        because neither this module's table nor migration 0132's trigger has a
        direct idle -> running edge, and both steps are legal.  The trigger
        message keeps the terminal state its lingering finish committed.
        Returns None for a closed conversation, which takes no new work.
        """
        con = self.connect()
        now, expires = self._times()
        try:
            with db_driver.write_transaction(
                con,
                "conversation.broker.open_continuation",
            ):
                row = con.execute(
                    "SELECT r.conversation_id,r.shell_id,r.trigger_message_id,"
                    "r.harness_session_before,r.harness_session_after,"
                    "r.runner_ref,r.archive_id,r.process_pid,"
                    "r.process_start_ticks,r.process_group_id,"
                    "c.state AS conversation_state "
                    "FROM conversation_runs r JOIN conversations c "
                    "ON c.conversation_id=r.conversation_id WHERE r.run_id=?",
                    (run_id,),
                ).fetchone()
                if row is None:
                    raise BrokerError("CONVERSATION_RUN_NOT_FOUND", str(run_id))
                if row["conversation_state"] == "closed":
                    return None
                attempt = con.execute(
                    "SELECT MAX(attempt)+1 FROM conversation_runs "
                    "WHERE trigger_message_id=?",
                    (row["trigger_message_id"],),
                ).fetchone()[0]
                continuation_id = int(
                    con.execute(
                        "INSERT INTO conversation_runs "
                        "(conversation_id,shell_id,trigger_message_id,attempt,"
                        "harness_session_before,harness_session_after,"
                        "runner_ref,archive_id,state,lease_owner,"
                        "lease_expires_at,started_at,heartbeat_at,process_pid,"
                        "process_start_ticks,process_group_id) "
                        "VALUES (?,?,?,?,?,?,?,?,'running',?,?,?,?,?,?,?)",
                        (
                            row["conversation_id"],
                            row["shell_id"],
                            row["trigger_message_id"],
                            attempt,
                            row["harness_session_after"]
                            or row["harness_session_before"],
                            row["harness_session_after"],
                            row["runner_ref"],
                            row["archive_id"],
                            owner,
                            expires,
                            now,
                            now,
                            row["process_pid"],
                            row["process_start_ticks"],
                            row["process_group_id"],
                        ),
                    ).lastrowid
                )
                self._append_event(
                    con,
                    conversation_id=row["conversation_id"],
                    event_type="run.resumed",
                    payload={"continues_run_id": run_id, "status": "running"},
                    message_id=int(row["trigger_message_id"]),
                    run_id=continuation_id,
                )
                if row["conversation_state"] != "running":
                    require_transition(
                        "conversation",
                        row["conversation_state"],
                        "queued",
                    )
                    con.execute(
                        "UPDATE conversations SET state='queued' "
                        "WHERE conversation_id=?",
                        (row["conversation_id"],),
                    )
                    require_transition("conversation", "queued", "running")
                    con.execute(
                        "UPDATE conversations SET state='running',"
                        "last_activity_at=?,version=version+1 "
                        "WHERE conversation_id=?",
                        (now, row["conversation_id"]),
                    )
                conversation_id = str(row["conversation_id"])
        finally:
            con.close()
        conversation_events.notify(conversation_id)
        return continuation_id

    def set_runner_ref(self, run_id: int, runner_ref: str) -> bool:
        """Name the native turn a live run turned out to be."""
        con = self.connect()
        try:
            with db_driver.write_transaction(
                con,
                "conversation.broker.set_runner_ref",
            ):
                changed = con.execute(
                    "UPDATE conversation_runs SET runner_ref=? "
                    "WHERE run_id=? AND state IN ('starting','running')",
                    (runner_ref, run_id),
                ).rowcount
                return changed == 1
        finally:
            con.close()

    def release_process_link(self, run_id: int) -> bool:
        """Clear the registry link a lingering finish deliberately kept.

        The process is verifiably gone, so the whole turn — the lingering run
        and every continuation of its trigger message — stops naming it.
        """
        con = self.connect()
        conversation_id = None
        try:
            evidence = run_processes.termination_evidence(run_processes.last_snapshot(con, run_id))
            with db_driver.write_transaction(
                con,
                "conversation.broker.release_process_link",
            ):
                row = con.execute(
                    "SELECT shell_id,conversation_id,trigger_message_id "
                    "FROM conversation_runs WHERE run_id=?",
                    (run_id,),
                ).fetchone()
                if row is None:
                    raise BrokerError("CONVERSATION_RUN_NOT_FOUND", str(run_id))
                conversation_id = row["conversation_id"]
                run_processes.append_termination(con, run_id, evidence)
                con.execute(
                    "UPDATE conversation_runs SET process_pid=NULL,"
                    "process_start_ticks=NULL,process_group_id=NULL "
                    "WHERE trigger_message_id=? AND process_pid IS NOT NULL",
                    (row["trigger_message_id"],),
                )
                return active_chat_registry.clear_process(
                    con,
                    shell_id=int(row["shell_id"]),
                    chat_id=str(row["conversation_id"]),
                )
        finally:
            con.close()
            if conversation_id is not None:
                conversation_events.notify(conversation_id)

    def defer_run(
        self,
        run_id: int,
        owner: str,
        seconds: float,
        *,
        reason: str,
        detail: str,
    ) -> bool:
        """Hold a leased run back without spending its outbox intent.

        The shell's previous native process is still alive, which is not this
        turn's failure: the run keeps its lease row and its queued message,
        and the ordinary expiry/adoption path re-dispatches it once the lease
        it is given here runs out.
        """
        con = self.connect()
        now = self.clock()
        try:
            with db_driver.write_transaction(
                con,
                "conversation.broker.defer_run",
            ):
                row = con.execute(
                    "SELECT conversation_id,trigger_message_id,state "
                    "FROM conversation_runs WHERE run_id=?",
                    (run_id,),
                ).fetchone()
                if row is None:
                    raise BrokerError("CONVERSATION_RUN_NOT_FOUND", str(run_id))
                if row["state"] != "leased":
                    raise BrokerError(
                        "CONVERSATION_RUN_NOT_LEASED",
                        f"run {run_id} is {row['state']}",
                    )
                changed = con.execute(
                    "UPDATE conversation_runs SET lease_owner=?,"
                    "lease_expires_at=?,heartbeat_at=? "
                    "WHERE run_id=? AND state='leased'",
                    (
                        owner,
                        _stamp(now + timedelta(seconds=seconds)),
                        _stamp(now),
                        run_id,
                    ),
                ).rowcount
                if changed != 1:
                    return False
                first = (
                    con.execute(
                        "SELECT 1 FROM conversation_events "
                        "WHERE run_id=? AND event_type='run.deferred'",
                        (run_id,),
                    ).fetchone()
                    is None
                )
                if first:
                    self._append_event(
                        con,
                        conversation_id=row["conversation_id"],
                        event_type="run.deferred",
                        payload={"reason": reason, "detail": detail[:16384]},
                        message_id=int(row["trigger_message_id"]),
                        run_id=run_id,
                    )
                conversation_id = str(row["conversation_id"])
        finally:
            con.close()
        if first:
            conversation_events.notify(conversation_id)
        return True

    def renew_runs(self, owner: str, run_ids: list[int]) -> int:
        if not run_ids:
            return 0
        con = self.connect()
        now, expires = self._times()
        marks = ",".join("?" for _ in run_ids)
        try:
            with db_driver.write_transaction(
                con,
                "conversation.broker.renew_runs",
            ):
                changed = con.execute(
                    "UPDATE conversation_runs SET heartbeat_at=?,"
                    "lease_expires_at=? WHERE lease_owner=? "
                    f"AND state IN ('leased','starting','running') "
                    f"AND run_id IN ({marks})",
                    (now, expires, owner, *run_ids),
                ).rowcount
                return int(changed)
        finally:
            con.close()

    def note_reconcile_error(
        self,
        run_id: int,
        owner: str,
        detail: str,
    ) -> None:
        con = self.connect()
        now, expires = self._times()
        try:
            with db_driver.write_transaction(
                con,
                "conversation.broker.note_reconcile_error",
            ):
                con.execute(
                    "UPDATE conversation_runs SET heartbeat_at=?,"
                    "lease_expires_at=?,error_detail=? "
                    "WHERE run_id=? AND lease_owner=? "
                    "AND state IN ('starting','running')",
                    (now, expires, detail[:16384], run_id, owner),
                )
        finally:
            con.close()

    def request_interrupt(self, run_id: int) -> bool:
        """Persist interrupt intent once; the active/recovery worker delivers it."""
        con = self.connect()
        now, _ = self._times()
        try:
            with db_driver.write_transaction(
                con,
                "conversation.broker.request_interrupt",
            ):
                created, conversation_id = self.request_interrupt_in_transaction(
                    con,
                    run_id,
                    requested_at=now,
                )
        finally:
            con.close()
        if created:
            conversation_events.notify(conversation_id)
        return created

    @staticmethod
    def request_interrupt_in_transaction(
        con,
        run_id: int,
        *,
        requested_at: str,
    ) -> tuple[bool, str]:
        """Persist one interrupt intent inside an existing owner transaction."""
        if not con.in_transaction:
            raise RuntimeError("interrupt intent requires an active transaction")
        row = con.execute(
            "SELECT conversation_id,trigger_message_id,state "
            "FROM conversation_runs WHERE run_id=?",
            (run_id,),
        ).fetchone()
        if row is None:
            raise BrokerError("CONVERSATION_RUN_NOT_FOUND", str(run_id))
        if row["state"] not in LIVE_RUN_STATES:
            raise BrokerError(
                "CONVERSATION_RUN_NOT_ACTIVE",
                f"run {run_id} is {row['state']}",
            )
        exists = con.execute(
            "SELECT 1 FROM conversation_events "
            "WHERE run_id=? AND event_type='run.interrupt.requested'",
            (run_id,),
        ).fetchone()
        if exists is None:
            BrokerStore._append_event(
                con,
                conversation_id=row["conversation_id"],
                event_type="run.interrupt.requested",
                payload={"requested_at": requested_at},
                message_id=row["trigger_message_id"],
                run_id=run_id,
            )
            con.execute(
                "UPDATE conversations SET last_activity_at=?,"
                "version=version+1 WHERE conversation_id=?",
                (requested_at, row["conversation_id"]),
            )
        return exists is None, str(row["conversation_id"])

    # ── Live steering (decision #496) ──────────────────────────────────────

    @staticmethod
    def _steer_candidate_in(
        con,
        run_id: int,
        owner: str,
        run_ref: str,
        cutoff: str,
    ) -> SteerCandidate | None:
        """The next queued message the running turn may take, in order.

        Messages are read oldest first. Two kinds are passed over: one this
        turn already holds (``acknowledged``: it is ahead in the turn's own
        input), and a PR event notice, which waits for the turn boundary
        (decision #458) and is delivered there in its own order. Any other
        message that may not be steered (a compact request, a message
        refused or returned before, a delivery in doubt, a wake that is not
        a job result) holds every later one back, so the queue keeps its
        order. A compaction the chat has not been re-grounded for yet holds
        the queue too: that line is added only to a message that starts a
        turn.
        """
        host = con.execute(
            _STEER_HOST_SQL + " AND "
            + conversation_retention.dispatch_fresh_sql("trigger_message", "c", ":cutoff"),
            {"run_id": run_id, "owner": owner, "run_ref": run_ref, "cutoff": cutoff},
        ).fetchone()
        if host is None:
            return None
        regrounded = con.execute(
            "SELECT "
            "(SELECT MAX(sequence) FROM conversation_events "
            " WHERE conversation_id=? AND event_type='context.compacted' "
            " AND sequence>(SELECT retired_through_sequence FROM conversations "
            "WHERE conversation_id=conversation_events.conversation_id)) "
            "AS compacted,"
            "(SELECT MAX(sequence) FROM conversation_events "
            " WHERE conversation_id=? AND event_type='message.reground') "
            "AS regrounded",
            (host["conversation_id"], host["conversation_id"]),
        ).fetchone()
        if regrounded["compacted"] is not None and (
            regrounded["regrounded"] is None
            or int(regrounded["compacted"]) > int(regrounded["regrounded"])
        ):
            return None
        # Passed-over rows are filtered before the limit, so no number of
        # waiting notices can push the next message out of reach.
        row = con.execute(
            "SELECT * FROM ("
            "SELECT m.message_id,m.body,m.sender_kind,o.state AS outbox_state,"
            "m.content_expired_at IS NULL AND "
            + conversation_retention.age_sql("m.created_at")
            + ">julianday(?) AS fresh,"
            "EXISTS (SELECT 1 FROM conversation_steers held "
            " WHERE held.message_id=m.message_id AND held.run_id=? "
            " AND held.state='acknowledged') AS held,"
            + _PR_NOTICE_SQL
            + " AS pr_notice,"
            "(m.message_kind='prompt' AND NOT "
            + conversation_compaction.manual_compact_sql("m")
            + " AND NOT EXISTS (SELECT 1 FROM conversation_steers seen "
            "  WHERE seen.message_id=m.message_id) AND ("
            "  (m.sender_kind='user') OR "
            "  (m.sender_kind='engine' AND m.sender_ref='sprint-runtime' AND "
            + _STEERABLE_ENGINE_SQL
            + "))) AS steerable "
            "FROM conversation_messages m "
            "LEFT JOIN conversation_outbox o ON o.message_id=m.message_id "
            "WHERE m.conversation_id=? AND m.state IN ('accepted','queued')"
            ") WHERE NOT held "
            "AND NOT (pr_notice AND COALESCE(outbox_state,'')='pending') "
            "ORDER BY message_id LIMIT 1",
            (cutoff, run_id, host["conversation_id"]),
        ).fetchone()
        if (
            row is None
            or not row["fresh"]
            or int(row["message_id"]) <= int(host["trigger_message_id"])
            or row["outbox_state"] != "pending"
            or not row["steerable"]
        ):
            return None
        return SteerCandidate(
            message_id=int(row["message_id"]),
            body=row["body"],
            engine=row["sender_kind"] == "engine",
            shortname=str(host["shortname"]),
            flavor=host["flavor"],
        )

    def steer_candidate(
        self,
        run_id: int,
        owner: str,
        run_ref: str,
    ) -> SteerCandidate | None:
        """Read-only look at the next message the running turn may take."""
        con = self.connect()
        try:
            return self._steer_candidate_in(
                con, run_id, owner, run_ref, conversation_retention.cutoff_stamp(self.clock())
            )
        finally:
            con.close()

    def claim_steer(
        self,
        run_id: int,
        owner: str,
        run_ref: str,
        message_id: int,
        client_ref: str,
    ) -> SteerCandidate | None:
        """Hold one queued message for a steer before anything is sent.

        From here until the answer is recorded the delivery is in doubt: the
        outbox row stays claimed (lease expiry never re-queues it) and the
        steer row says ``sending``, so a crash leaves a record the turn's end
        resolves instead of a silent resend.
        """
        con = self.connect()
        now, expires = self._times()
        try:
            with db_driver.write_transaction(con, "conversation.broker.claim_steer"):
                candidate = self._steer_candidate_in(
                    con, run_id, owner, run_ref, conversation_retention.cutoff_stamp(self.clock())
                )
                if candidate is None or candidate.message_id != message_id:
                    return None
                changed = con.execute(
                    # ``attempts`` counts turns started for the message; a
                    # steer is not one, so a refused steer's later turn is
                    # still attempt 1.
                    "UPDATE conversation_outbox SET state='claimed',claim_owner=?,"
                    "claimed_at=?,lease_expires_at=? "
                    "WHERE message_id=? AND state='pending'",
                    (owner, now, expires, message_id),
                ).rowcount
                if changed != 1:
                    return None
                con.execute(
                    "UPDATE conversation_messages SET state='queued' "
                    "WHERE message_id=? AND state='accepted'",
                    (message_id,),
                )
                con.execute(
                    "INSERT INTO conversation_steers "
                    "(message_id,conversation_id,run_id,state,client_ref) "
                    "SELECT ?,conversation_id,?,'sending',? "
                    "FROM conversation_runs WHERE run_id=?",
                    (message_id, run_id, client_ref, run_id),
                )
                return candidate
        finally:
            con.close()

    def acknowledge_steer(self, run_id: int, message_id: int) -> bool:
        """The harness accepted the message for the running turn.

        That reserves it and nothing more: it stays ``queued`` and held
        until the turn shows it read it (``mark_steer_delivered``) or the
        finished turn's complete record shows it never did (``return_steer``).
        """
        con = self.connect()
        now, _ = self._times()
        try:
            with db_driver.write_transaction(
                con, "conversation.broker.steer_acknowledged"
            ):
                return (
                    con.execute(
                        "UPDATE conversation_steers SET state='acknowledged',"
                        "resolved_at=? WHERE message_id=? AND run_id=? "
                        "AND state='sending'",
                        (now, message_id, run_id),
                    ).rowcount
                    == 1
                )
        finally:
            con.close()

    def mark_steer_delivered(
        self,
        run_id: int,
        message_id: int,
        *,
        evidence: str,
    ) -> bool:
        """Record that the running turn read the message.

        The message joins the run: it is ``running`` until the run ends and
        then takes the run's outcome. It is never queued or sent again. A
        message the chat's close already cancelled keeps that end.
        """
        con = self.connect()
        now, _ = self._times()
        conversation_id = None
        try:
            with db_driver.write_transaction(
                con, "conversation.broker.steer_delivered"
            ):
                if con.execute(
                    "SELECT 1 FROM conversation_runs WHERE run_id=? "
                    "AND state IN ('leased','starting','running')",
                    (run_id,),
                ).fetchone() is None:
                    return False
                conversation_id = _deliver_steer_in(
                    con, run_id, message_id, evidence=evidence, now=now
                )
                if conversation_id is None:
                    return False
        finally:
            con.close()
        conversation_events.notify(conversation_id)
        return True

    def return_steer(self, run_id: int, message_id: int, detail: str) -> bool:
        """The turn did not take the message: it waits for the next turn.

        For a refusal, or a finished turn whose complete record lacks it.
        The steer row stays as ``declined`` so the message is never offered
        to a running turn again; the ordinary queue delivers it once. A
        message the chat's close already cancelled stays cancelled.
        """
        con = self.connect()
        now, _ = self._times()
        try:
            with db_driver.write_transaction(con, "conversation.broker.steer_declined"):
                return _return_steer_in(con, run_id, message_id, detail, now=now)
        finally:
            con.close()

    def release_steer(self, run_id: int, message_id: int) -> bool:
        """Undo a claim the harness was never sent (``deferred``).

        Nothing reached the turn, so the steer row is removed rather than
        declined: the message is offered again when the turn can take it,
        in its place in the queue. A claim already answered, or a message
        the chat's close cancelled, is left as it is.
        """
        con = self.connect()
        try:
            with db_driver.write_transaction(con, "conversation.broker.steer_released"):
                if (
                    con.execute(
                        "DELETE FROM conversation_steers WHERE message_id=? "
                        "AND run_id=? AND state='sending'",
                        (message_id, run_id),
                    ).rowcount
                    != 1
                ):
                    return False
                require_transition("outbox", "claimed", "pending")
                con.execute(
                    "UPDATE conversation_outbox SET state='pending',"
                    "claim_owner=NULL,claimed_at=NULL,lease_expires_at=NULL "
                    "WHERE message_id=? AND state='claimed'",
                    (message_id,),
                )
                return True
        finally:
            con.close()

    def open_steers(self, run_id: int) -> list[OpenSteer]:
        """Messages sent into ``run_id`` whose fate the turn's end settles."""
        con = self.connect()
        try:
            rows = con.execute(
                "SELECT st.message_id,m.body,st.state,st.client_ref "
                "FROM conversation_steers st "
                "JOIN conversation_messages m ON m.message_id=st.message_id "
                "WHERE st.run_id=? AND (st.state IN ('sending','acknowledged') "
                "OR (st.state='delivered' AND m.state='running')) "
                "ORDER BY st.message_id",
                (run_id,),
            ).fetchall()
        finally:
            con.close()
        return [
            OpenSteer(
                int(row["message_id"]),
                row["body"],
                row["state"],
                str(row["client_ref"]),
            )
            for row in rows
        ]

    def heartbeat_service(self, interval_seconds: int) -> None:
        con = self.connect()
        try:
            with db_driver.write_transaction(
                con,
                "conversation.broker.heartbeat",
            ):
                con.execute(
                    "INSERT INTO daemon_heartbeats (name,beat_at,interval_s) "
                    "VALUES ('conversation-broker',datetime('now'),?) "
                    "ON CONFLICT(name) DO UPDATE SET beat_at=excluded.beat_at,"
                    "interval_s=excluded.interval_s",
                    (interval_seconds,),
                )
        finally:
            con.close()


def _deliver_steer_in(
    con,
    run_id: int,
    message_id: int,
    *,
    evidence: str,
    now: str,
) -> str | None:
    """Inside a write transaction: the turn of ``run_id`` read the message.

    Returns the chat id, or None when the steer is no longer open.
    """
    row = con.execute(
        "SELECT st.conversation_id,m.state AS message_state "
        "FROM conversation_steers st "
        "JOIN conversation_messages m ON m.message_id=st.message_id "
        "WHERE st.message_id=? AND st.run_id=? "
        "AND st.state IN ('sending','acknowledged')",
        (message_id, run_id),
    ).fetchone()
    if row is None:
        return None
    conversation_id = str(row["conversation_id"])
    con.execute(
        "UPDATE conversation_steers SET state='delivered',"
        "resolved_at=?,detail=? WHERE message_id=?",
        (now, evidence[:2000], message_id),
    )
    con.execute(
        "UPDATE conversation_outbox SET state='cancelled',"
        "claim_owner=NULL,claimed_at=NULL,lease_expires_at=NULL,"
        "last_error=? WHERE message_id=? AND state='claimed'",
        (f"delivered into the running turn of run {run_id}", message_id),
    )
    if row["message_state"] in {"accepted", "queued"}:
        require_transition("message", row["message_state"], "running")
        con.execute(
            "UPDATE conversation_messages SET state='running' WHERE message_id=?",
            (message_id,),
        )
        BrokerStore._append_event(
            con,
            conversation_id=conversation_id,
            event_type="message.steered",
            payload={"run_id": run_id, "evidence": evidence},
            message_id=message_id,
            run_id=run_id,
        )
    con.execute(
        "UPDATE conversations SET last_activity_at=?,"
        "version=version+1 WHERE conversation_id=?",
        (now, conversation_id),
    )
    return conversation_id


def _return_steer_in(
    con,
    run_id: int,
    message_id: int,
    detail: str,
    *,
    now: str,
) -> bool:
    """Inside a write transaction: the message goes back to the queue."""
    changed = con.execute(
        "UPDATE conversation_steers SET state='declined',"
        "resolved_at=?,detail=? "
        "WHERE message_id=? AND run_id=? "
        "AND state IN ('sending','acknowledged')",
        (now, (detail or "declined")[:2000], message_id, run_id),
    ).rowcount
    if changed != 1:
        return False
    require_transition("outbox", "claimed", "pending")
    con.execute(
        "UPDATE conversation_outbox SET state='pending',"
        "claim_owner=NULL,claimed_at=NULL,lease_expires_at=NULL "
        "WHERE message_id=? AND state='claimed' AND EXISTS ("
        " SELECT 1 FROM conversation_messages m "
        " WHERE m.message_id=conversation_outbox.message_id "
        " AND m.state IN ('accepted','queued'))",
        (message_id,),
    )
    return True


STEER_READ_EVIDENCE = "turn record"
STEER_UNREAD_DETAIL = "the finished turn's record shows it was never read"


def settle_steers_in_transaction(
    con,
    run_id: int,
    message_state: str,
    *,
    now: str,
    verdicts: Mapping[int, bool] | None = None,
) -> list[int]:
    """End every message steered into ``run_id`` with the run (decision #496).

    Called inside the transaction that makes the run terminal. ``verdicts``
    carries what the broker proved from the turn (message id -> read) but
    may not have managed to write before, under writer contention; it is
    applied here first, atomically with the end. A delivered message takes
    the run's message outcome. One proven unread goes back to the queue. A
    delivery still in doubt (``sending``, or ``acknowledged`` with no
    verdict) is failed and never resent: an unproven send is not replayed.
    Returns the steered message ids.
    """
    for message_id, read in sorted((verdicts or {}).items()):
        if read:
            _deliver_steer_in(
                con, run_id, message_id, evidence=STEER_READ_EVIDENCE, now=now
            )
        else:
            _return_steer_in(con, run_id, message_id, STEER_UNREAD_DETAIL, now=now)
    rows = con.execute(
        "SELECT st.message_id,st.state,st.conversation_id,m.state AS message_state,"
        "m.body,c.shell_id FROM conversation_steers st "
        "JOIN conversation_messages m ON m.message_id=st.message_id "
        "JOIN conversations c ON c.conversation_id=st.conversation_id "
        "WHERE st.run_id=? AND st.state IN ('sending','acknowledged','delivered')",
        (run_id,),
    ).fetchall()
    settled = []
    for row in rows:
        message_id = int(row["message_id"])
        current = row["message_state"]
        if row["state"] == "delivered":
            # The turn read it, so its wake facts are consumed by this run:
            # recorded with the run's end, in the same transaction, so a
            # busy writer cannot leave a read wake looking unread.
            import run_wakes

            run_wakes.record_consumed_in_transaction(
                con,
                shell_id=int(row["shell_id"]),
                run_id=run_id,
                conversation_message_id=message_id,
                body=row["body"],
            )
            if current == "running":
                require_transition("message", current, message_state)
                con.execute(
                    "UPDATE conversation_messages SET state=?,completed_at=? "
                    "WHERE message_id=?",
                    (message_state, now, message_id),
                )
                settled.append(message_id)
            continue
        con.execute(
            "UPDATE conversation_steers SET state='unknown',resolved_at=?,"
            "detail=COALESCE(detail,?) WHERE message_id=?",
            (now, "the turn ended before its record showed it read", message_id),
        )
        con.execute(
            "UPDATE conversation_outbox SET state='cancelled',claim_owner=NULL,"
            "claimed_at=NULL,lease_expires_at=NULL,last_error=? "
            "WHERE message_id=? AND state IN ('pending','claimed')",
            ("live steer delivery could not be proven; not resent", message_id),
        )
        if current not in TERMINAL_MESSAGE_STATES:
            require_transition("message", current, "failed")
            con.execute(
                "UPDATE conversation_messages SET state='failed',completed_at=? "
                "WHERE message_id=?",
                (now, message_id),
            )
            BrokerStore._append_event(
                con,
                conversation_id=row["conversation_id"],
                event_type="message.steer.failed",
                payload={
                    "run_id": run_id,
                    "error": STEER_UNKNOWN,
                    "detail": "delivery to the running turn could not be "
                    "proven; the message was not resent",
                },
                message_id=message_id,
                run_id=run_id,
            )
        settled.append(message_id)
    return settled


class ConversationBroker(threading.Thread):
    """Commit-woken dispatcher plus bounded lease reconciliation."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        store: BrokerStore | None = None,
        adapter_factory: Callable[[str], ConversationAdapter] = adapter_for,
        launch_preparer: (
            Callable[[BrokerRun], tuple[ConversationContext, int]] | None
        ) = None,
        owner: str | None = None,
        max_workers: int = DEFAULT_MAX_WORKERS,
        heartbeat_seconds: int = DEFAULT_HEARTBEAT_SECONDS,
        recovery_seconds: int = DEFAULT_RECOVERY_SECONDS,
        reconcile_attempts: int = DEFAULT_RECONCILE_ATTEMPTS,
        event_batch_size: int = DEFAULT_EVENT_BATCH_SIZE,
        event_backlog_size: int = DEFAULT_EVENT_BACKLOG_SIZE,
        event_flush_seconds: float = DEFAULT_EVENT_FLUSH_SECONDS,
        busy_retry_attempts: int = DEFAULT_BUSY_RETRY_ATTEMPTS,
        linger_grace_seconds: float = DEFAULT_LINGER_GRACE_SECONDS,
        seat_probe: Callable[[str], Any] | None = None,
    ) -> None:
        super().__init__(name="conversation-broker", daemon=True)
        # Reads a shell's live harness seats (decision #424) before an engine
        # wake is steered; the default scans this instance's processes.
        self.seat_probe = seat_probe
        self.store = store or BrokerStore(db_path)
        self.adapter_factory = adapter_factory
        self.launch_preparer = launch_preparer
        self.owner = owner or (
            f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:12]}"
        )
        self.max_workers = max_workers
        self.heartbeat_seconds = heartbeat_seconds
        self.recovery_seconds = recovery_seconds
        self.reconcile_attempts = reconcile_attempts
        if event_batch_size <= 0:
            raise ValueError("event_batch_size must be positive")
        if event_backlog_size <= 0:
            raise ValueError("event_backlog_size must be positive")
        if event_flush_seconds <= 0:
            raise ValueError("event_flush_seconds must be positive")
        if busy_retry_attempts <= 0:
            raise ValueError("busy_retry_attempts must be positive")
        if linger_grace_seconds <= 0:
            raise ValueError("linger_grace_seconds must be positive")
        self.linger_grace_seconds = linger_grace_seconds
        self.event_batch_size = event_batch_size
        self.event_backlog_size = event_backlog_size
        self.event_flush_seconds = event_flush_seconds
        self.busy_retry_attempts = busy_retry_attempts
        self._wake = threading.Event()
        self._stop_event = threading.Event()
        self._active: dict[int, _ActiveRun] = {}
        self._deferrals: dict[int, int] = {}
        # Harnesses whose running process answered that it has no steering
        # at all; their queues wait for the turn boundary from then on.
        self._steer_unsupported: set[str] = set()
        self._active_lock = threading.Lock()
        self._started_once = threading.Event()

    def notify(self) -> None:
        """Commit notification: call only after message/outbox commit."""
        self._wake.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake.set()

    def active_run_ids(self) -> list[int]:
        with self._active_lock:
            return sorted(active.run_id for active in self._active.values())

    def wait_started(self, timeout: float = 5.0) -> bool:
        return self._started_once.wait(timeout)

    def wait_idle(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.active_run_ids():
                return True
            time.sleep(0.01)
        return not self.active_run_ids()

    def interrupt(self, run_id: int) -> bool:
        """Persist and, when possible, immediately deliver an interrupt."""
        with self._active_lock:
            active = next(
                (
                    item
                    for item in self._active.values()
                    if run_id in {item.run.run_id, item.run_id}
                ),
                None,
            )
            if active is not None:
                active.interrupt_requested = True
        try:
            self.store.request_interrupt(
                active.run_id if active is not None else run_id
            )
        except BrokerError as exc:
            # A lingering finish closed the run row while its native process
            # kept working; the live worker still owns that signal.
            if active is None or exc.code != "CONVERSATION_RUN_NOT_ACTIVE":
                raise
        if active is not None:
            self._deliver_interrupt(active)
        self.notify()
        return True

    def _request_steers(self) -> None:
        """A commit may have queued a message for a running turn.

        Only a flag is raised here: each run's own worker reads the queue
        and talks to its harness, so this loop never waits on one shell.
        """
        with self._active_lock:
            for active in self._active.values():
                active.steer_wanted = True

    def _capacity(self) -> int:
        with self._active_lock:
            return max(0, self.max_workers - len(self._active))

    def _activate(self, run: BrokerRun) -> bool:
        with self._active_lock:
            if run.run_id in self._active or len(self._active) >= self.max_workers:
                return False
            active = _ActiveRun(
                run=run,
                interrupt_requested=run.interrupt_requested,
            )
            self._active[run.run_id] = active
        threading.Thread(
            target=self._execute,
            args=(active,),
            name=f"conversation-run-{run.run_id}",
            daemon=True,
        ).start()
        return True

    def _deactivate(self, run_id: int) -> None:
        with self._active_lock:
            self._active.pop(run_id, None)
        # A terminal commit may have moved this conversation back to queued.
        self.notify()

    def _dispatch(self) -> int:
        count = 0
        while self._capacity() > 0 and not self._stop_event.is_set():
            run = self.store.claim_next(self.owner)
            if run is None:
                break
            if not self._activate(run):
                break
            count += 1
        return count

    def _recover(self, *, startup: bool) -> int:
        capacity = self._capacity()
        if capacity <= 0:
            return 0
        runs = self.store.adopt_recoverable(
            self.owner,
            startup=startup,
            limit=capacity,
        )
        return sum(1 for run in runs if self._activate(run))

    @staticmethod
    def _close_adapter(adapter: ConversationAdapter | None) -> None:
        close = getattr(adapter, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass

    def _deliver_interrupt(self, active: _ActiveRun) -> None:
        with self._active_lock:
            if active.interrupt_sent or not active.interrupt_requested:
                return
            adapter, turn = active.adapter, active.turn
            if adapter is None or turn is None:
                return
            active.interrupt_sent = True
        try:
            result = adapter.interrupt(turn)
        except Exception:
            # Durable intent remains for reconciliation; interruption failure
            # never asserts a terminal state.
            with self._active_lock:
                active.interrupt_sent = False
            return
        if not result.acknowledged:
            with self._active_lock:
                active.interrupt_sent = False

    @staticmethod
    def _terminal_event(outcome: str) -> str:
        return {
            "succeeded": "run.completed",
            "failed": "run.failed",
            "cancelled": "run.interrupted",
            "unknown": "run.unknown",
        }[outcome]

    def _retry_busy(
        self,
        action: Callable[[], Any],
        *,
        wait: bool,
    ) -> tuple[bool, Any]:
        """Retry only exhausted SQLite writer acquisition, never native work."""
        attempts = 0
        while not self._stop_event.is_set():
            attempts += 1
            try:
                return True, action()
            except Exception as exc:
                if not db_driver.is_busy_error(exc):
                    raise
                if not wait or attempts >= self.busy_retry_attempts:
                    return False, None
                self._stop_event.wait(min(1.0, self.recovery_seconds))
        return False, None

    def _flush_events(
        self,
        run_id: int,
        pending: list[NormalizedEvent | SteerRead],
        *,
        wait: bool,
    ) -> bool:
        if not pending:
            return True
        batch = list(pending[: self.event_batch_size])
        persisted, _result = self._retry_busy(
            partial(self.store.append_events, run_id, batch),
            wait=wait,
        )
        if persisted:
            del pending[: len(batch)]
        return persisted

    @staticmethod
    def _produce_stream(
        source: Callable[[], Any],
        items: queue.Queue[object],
        stopped: threading.Event,
    ) -> None:
        """Drain one native event source into its bounded per-run queue.

        The iterator runs to exhaustion: a terminal line is the harness
        reporting a result, not proof the process is gone, and abandoning the
        iterator early leaves the child unobserved and unwaited.
        """
        try:
            for event in source():
                while not stopped.is_set():
                    try:
                        items.put(event, timeout=0.1)
                        break
                    except queue.Full:
                        continue
                if stopped.is_set():
                    break
        except Exception as exc:
            while not stopped.is_set():
                try:
                    items.put(exc, timeout=0.1)
                    break
                except queue.Full:
                    continue
        finally:
            while not stopped.is_set():
                try:
                    items.put(_STREAM_END, timeout=0.1)
                    break
                except queue.Full:
                    continue

    def _flush_all(
        self,
        active: _ActiveRun,
        pending: list[NormalizedEvent | SteerRead],
    ) -> bool:
        while pending:
            if not self._flush_events(active.run_id, pending, wait=True):
                return False
        return True

    def _lingers(
        self,
        active: _ActiveRun,
        adapter: ConversationAdapter,
        turn: NativeTurn,
        silent_since: float,
    ) -> bool:
        """True when the harness reported a result but its process runs on.

        Not while input steered into the turn may still be read: the process
        then still owes this run that work (a Claude steer written as the
        turn's last request began runs as one more native turn). Judged on
        the reads this worker consumed, which the adapter's own reader may
        be ahead of, and on the adapter's view.
        """
        if time.monotonic() - silent_since < self.linger_grace_seconds:
            return False
        if active.steer_unread:
            return False
        steer_pending = getattr(adapter, "steer_pending", None)
        if callable(steer_pending) and steer_pending(turn):
            return False
        process = turn.opaque
        return process is not None and process.poll() is None

    @staticmethod
    def _attach_metadata(run: BrokerRun) -> dict[str, Any]:
        """The recovery evidence for a turn whose process is still the same."""
        if run.process_pid is None or run.process_start_ticks is None:
            return {}
        if active_chat_registry.process_identity(str(run.process_pid)) != (
            run.process_pid,
            run.process_start_ticks,
        ):
            return {}
        return {
            "process_pid": run.process_pid,
            "process_start_ticks": run.process_start_ticks,
            "process_group_id": run.process_group_id,
            "transcript_path": run.transcript_path,
            "transcript_offset": run.transcript_offset or 0,
        }

    @staticmethod
    def _transcript_metadata(run: BrokerRun) -> dict[str, Any]:
        """Where the run's own transcript entries begin, live process or not.

        Reconcile needs this most when the process is gone: without the
        offset a transcript-reading adapter cannot tell this run's reply from
        the previous turn's.
        """
        if run.transcript_path is None:
            return {}
        return {
            "transcript_path": run.transcript_path,
            "transcript_offset": run.transcript_offset or 0,
        }

    def _open_continuation(self, active: _ActiveRun) -> int | None:
        persisted, continuation_id = self._retry_busy(
            partial(self.store.open_continuation, active.run_id, self.owner),
            wait=True,
        )
        if not persisted or continuation_id is None:
            return None
        active.continuation_run_id = continuation_id
        return continuation_id

    def _defer_run(self, run: BrokerRun, exc: Exception) -> bool:
        """Wait out this chat's own lingering process instead of failing.

        The refusal describes the shell, not the turn, so the message stays
        queued and its lease is re-armed for the ordinary adoption path.  The
        bound keeps a permanently occupied shell from deferring forever.
        """
        with self._active_lock:
            deferrals = self._deferrals.get(run.run_id, 0) + 1
            self._deferrals[run.run_id] = deferrals
            if deferrals > DEFAULT_MAX_DEFERRALS:
                del self._deferrals[run.run_id]
                return False
        persisted, deferred = self._retry_busy(
            partial(
                self.store.defer_run,
                run.run_id,
                self.owner,
                self.recovery_seconds,
                reason="SHELL_LINGERING",
                detail=str(getattr(exc, "detail", exc)),
            ),
            wait=True,
        )
        return bool(persisted and deferred)

    def _defer_retention_boundary(self, run: BrokerRun) -> bool:
        persisted, deferred = self._retry_busy(
            partial(
                self.store.retry_retention_boundary,
                run.run_id, self.owner, self.recovery_seconds,
            ),
            wait=True,
        )
        # If writer acquisition remains busy, the lease expiry path can
        # retry. No native dispatch occurred, so don't fail the fresh prompt.
        return not persisted or bool(deferred)

    def _release_process_link(self, active: _ActiveRun) -> None:
        self._retry_busy(
            partial(self.store.release_process_link, active.run_id),
            wait=True,
        )

    def _steerable(
        self,
        active: _ActiveRun,
        adapter: ConversationAdapter,
        turn: NativeTurn,
        source: Callable[[], Any] | None,
    ) -> bool:
        """Whether this run's turn may take queued messages at all.

        Only a turn this worker started and streams on its own pipe: never a
        recovered or re-attached turn, a continuation of a lingering one, a
        compaction, or a turn being stopped.
        """
        return (
            source is None
            and bool(getattr(adapter, "live_steering", False))
            and adapter.harness not in self._steer_unsupported
            and not active.run.compaction
            and active.continuation_run_id is None
            and not active.interrupt_requested
            and not turn.metadata.get("recovered")
            and not turn.metadata.get("compaction")
            and not active.steer_closed
        )

    def _cli_recipient(self, candidate: SteerCandidate) -> bool:
        """Decision #424: an engine wake never enters a CLI recipient's turn."""
        import wake_seat

        try:
            return (
                wake_seat.seat_of(
                    candidate.flavor, candidate.shortname, self.seat_probe
                )
                is not None
            )
        except Exception:  # noqa: BLE001 - an unreadable seat is not a GUI one
            return True

    def _steer_later(self, active: _ActiveRun) -> None:
        active.steer_wanted = True
        active.steer_retry_at = time.monotonic() + self.recovery_seconds

    def _steer_queued(
        self,
        active: _ActiveRun,
        adapter: ConversationAdapter,
        turn: NativeTurn,
    ) -> None:
        """Offer queued messages, oldest first, to the exact running turn.

        Every decision is re-read from the database and the message is held
        before the harness is asked, outside any transaction. An accepted
        message stays held and queued until the turn shows it read it; a
        refused one waits for the next turn as it always did, and so does
        everything behind it; an answer that was lost leaves the delivery
        in doubt until the turn's end reads the harness's record.
        """
        active.steer_wanted = False
        for _ in range(STEER_PASS_LIMIT):
            if (
                self._stop_event.is_set()
                or active.steer_closed
                or active.interrupt_requested
                or turn.metadata.get("terminal")
            ):
                return
            if not adapter.steer_window(turn):
                # Nothing is claimed while the turn cannot take input; the
                # next opening offers the same message.
                active.steer_wanted = True
                return
            persisted, candidate = self._retry_busy(
                partial(
                    self.store.steer_candidate,
                    active.run_id,
                    self.owner,
                    turn.run_ref,
                ),
                wait=False,
            )
            if not persisted:
                self._steer_later(active)
                return
            if candidate is None:
                return
            if candidate.engine and self._cli_recipient(candidate):
                active.steer_closed = True
                return
            client_ref = adapter.steer_ref(candidate.message_id)
            persisted, claim = self._retry_busy(
                partial(
                    self.store.claim_steer,
                    active.run_id,
                    self.owner,
                    turn.run_ref,
                    candidate.message_id,
                    client_ref,
                ),
                wait=False,
            )
            if not persisted:
                self._steer_later(active)
                return
            if claim is None:
                return
            active.steer_refs[client_ref] = claim.message_id
            try:
                result = adapter.steer(turn, claim.body, client_ref=client_ref)
            except Exception as exc:  # noqa: BLE001 - the send may have happened
                result = SteerResult(STEER_UNCERTAIN, type(exc).__name__)
            if result.outcome in {STEER_ACCEPTED, STEER_UNCERTAIN}:
                active.steer_unread.add(client_ref)
            if result.outcome == STEER_ACCEPTED:
                persisted, recorded = self._retry_busy(
                    partial(
                        self.store.acknowledge_steer,
                        active.run_id,
                        claim.message_id,
                    ),
                    wait=True,
                )
                if persisted and recorded:
                    continue
                # Still ``sending`` (the turn's end resolves it) or settled
                # by someone else: nothing more is offered to this turn.
                active.steer_closed = True
                return
            if result.outcome == STEER_DEFERRED:
                # Nothing was sent: the window closed between the check and
                # the send. The claim is undone and the turn may still take
                # the message at its next opening.
                active.steer_refs.pop(client_ref, None)
                persisted, released = self._retry_busy(
                    partial(
                        self.store.release_steer,
                        active.run_id,
                        claim.message_id,
                    ),
                    wait=True,
                )
                if persisted and released:
                    active.steer_wanted = True
                    return
                # Still ``sending``: the turn's end proves it unread.
                active.steer_closed = True
                return
            active.steer_closed = True
            if result.outcome == STEER_DECLINED:
                if result.unsupported:
                    self._steer_unsupported.add(adapter.harness)
                self._retry_busy(
                    partial(
                        self.store.return_steer,
                        active.run_id,
                        claim.message_id,
                        result.detail or "declined",
                    ),
                    wait=True,
                )
            return
        # More than one pass's worth is queued: continue on the next pass.
        active.steer_wanted = True

    def _steer_read(
        self,
        active: _ActiveRun,
        taken: SteerTaken,
        pending: list[NormalizedEvent | SteerRead],
    ) -> bool:
        """The stream showed the turn reading a steered input.

        The read joins the ordered persistence queue: no later event is
        committed before it, however long a busy writer delays it, and the
        run's end applies it if it never could be written.
        """
        active.steer_unread.discard(taken.client_ref)
        message_id = active.steer_refs.get(taken.client_ref)
        if message_id is None:
            return False
        active.steer_verdicts[message_id] = True
        pending.append(SteerRead(active.run.run_id, message_id))
        return True

    @staticmethod
    def _steer_evidence(
        run: BrokerRun,
        record: TurnInputs | None,
        steers: list[OpenSteer],
    ) -> dict[int, bool | None]:
        """What the turn's own record says of each steered message.

        True: the exact turn holds an input with the steer's client id.
        False: the turn is over and its record is complete enough that the
        absence is proof it never read the input. None: no evidence either
        way (no record, the turn still running or not the latest, a summary
        view, an input without a client id, the trigger missing or not
        first, or the id recorded by some other turn), so it is never
        replayed.
        """
        found: dict[int, bool | None] = {}
        taken = {
            ref for ref, _text in (record.inputs if record else ()) if ref
        }
        ours = {steer.client_ref for steer in steers}
        complete = bool(
            record is not None
            and record.status in {"completed", "interrupted", "failed"}
            and record.full
            and record.latest
            and record.inputs
            and all(ref for ref, _text in record.inputs)
            # The turn's own trigger comes first: a record that starts with
            # a steered input (even one whose text equals the trigger's) is
            # missing its beginning.
            and record.inputs[0][0] not in ours
            and record.inputs[0][1].startswith(run.body.rstrip())
        )
        for steer in steers:
            if steer.client_ref in taken:
                found[steer.message_id] = True
            elif (
                complete
                and record is not None
                and steer.client_ref not in record.elsewhere
            ):
                found[steer.message_id] = False
            else:
                found[steer.message_id] = None
        return found

    def _settle_steers(
        self,
        active: _ActiveRun,
        adapter: ConversationAdapter,
        turn: NativeTurn,
    ) -> None:
        """Resolve this turn's steers from its record before it finishes.

        An input the record holds was read: its message ends with this
        turn. One the complete record lacks was never read (a Stop before
        the turn's next model request): it goes back to the queue, once.
        With no usable record it stays in doubt and the finish fails it.
        The finish settles the wake facts of every message the turn read.
        """
        self._observe_host(active, adapter, turn)
        persisted, steers = self._retry_busy(
            partial(self.store.open_steers, active.run.run_id),
            wait=True,
        )
        if not persisted or not steers:
            return
        context = active.context or active.run.context()
        try:
            record = adapter.turn_inputs(turn, context)
        except Exception:  # noqa: BLE001 - no record is no evidence
            record = None
        found = self._steer_evidence(active.run, record, steers)
        for steer in steers:
            verdict = found.get(steer.message_id)
            if steer.state == "delivered" or verdict is None:
                continue
            # Kept first: a write lost to a busy writer is applied by the
            # run's end instead of leaving the steer in doubt.
            active.steer_verdicts.setdefault(steer.message_id, verdict)
            if active.steer_verdicts[steer.message_id]:
                self._retry_busy(
                    partial(
                        self.store.mark_steer_delivered,
                        active.run.run_id,
                        steer.message_id,
                        evidence=STEER_READ_EVIDENCE,
                    ),
                    wait=True,
                )
            else:
                self._retry_busy(
                    partial(
                        self.store.return_steer,
                        active.run.run_id,
                        steer.message_id,
                        STEER_UNREAD_DETAIL,
                    ),
                    wait=True,
                )

    @staticmethod
    def _observe_host(
        active: _ActiveRun,
        adapter: ConversationAdapter,
        turn: NativeTurn,
    ) -> None:
        """Read whether the turn's own record holds its trigger's wake.

        Evidence only, outside any transaction; the run's end records it.
        """
        if active.host_consumed or active.continuation_run_id is not None:
            return
        from run_wakes import native_consumed

        try:
            active.host_consumed = native_consumed(active.run, adapter, turn)
        except Exception as exc:  # noqa: BLE001 - no record is no evidence
            print(
                f"conversation-broker: run {active.run.run_id} wake evidence "
                f"not read: {exc}",
                flush=True,
            )

    def _consume_stream(
        self,
        active: _ActiveRun,
        adapter: ConversationAdapter,
        turn: NativeTurn,
        *,
        source: Callable[[], Any] | None = None,
    ) -> bool:
        """Persist one stream with real flush deadlines and bounded batches.

        The native process, not the first terminal line, ends a run: a
        terminal is held pending and superseded by any later one.  The run
        finishes on stream end, or, once the process lingers silently past
        the grace window, early while keeping its registry process link.
        Output after a lingering finish opens a continuation run.
        """
        items: queue.Queue[object] = queue.Queue(
            maxsize=self.event_backlog_size
        )
        stopped = threading.Event()
        threading.Thread(
            target=self._produce_stream,
            args=(source or partial(adapter.stream, turn), items, stopped),
            name=f"conversation-stream-{active.run.run_id}",
            daemon=True,
        ).start()
        # Events and steer reads, in the order the turn produced them.
        pending: list[NormalizedEvent | SteerRead] = []
        pending_since: float | None = None
        pending_terminal: NormalizedEvent | None = None
        silent_since = time.monotonic()
        lingering = False
        retry_after = 0.0
        stream_error: Exception | None = None
        try:
            while not self._stop_event.is_set():
                now = time.monotonic()
                flush_at = None
                if pending_since is not None:
                    flush_at = max(
                        pending_since + self.event_flush_seconds,
                        retry_after,
                    )
                timeout = 0.1
                if flush_at is not None:
                    timeout = min(timeout, max(0.0, flush_at - now))
                if (
                    len(pending) >= self.event_batch_size
                    and now >= retry_after
                ):
                    timeout = 0.0
                try:
                    item = items.get(timeout=timeout)
                except queue.Empty:
                    item = None

                if (
                    active.runner_ref is not None
                    and turn.run_ref != active.runner_ref
                ):
                    # The harness named the turn after dispatch. A failed
                    # write is retried on the next pass.
                    adopted = turn.run_ref
                    persisted, _changed = self._retry_busy(
                        partial(
                            self.store.set_runner_ref, active.run_id, adopted
                        ),
                        wait=False,
                    )
                    if persisted:
                        active.runner_ref = adopted

                if isinstance(item, SteerTaken):
                    # Read after a result: one more native turn in the same
                    # process, so that result is not this run's end. Its
                    # own result, or the exit without one, ends it.
                    pending_terminal = None
                    # What the turn said before reading the input lands
                    # first; the input then joins the transcript.
                    silent_since = time.monotonic()
                    if self._steer_read(active, item, pending):
                        if pending_since is None:
                            pending_since = time.monotonic()
                        if not lingering and self._flush_all(active, pending):
                            pending_since = None
                    item = None
                if isinstance(item, NormalizedEvent):
                    silent_since = time.monotonic()
                    if item.type in TERMINAL_EVENTS:
                        # The last result wins; the process ends the run.
                        pending_terminal = item
                        item = None
                    else:
                        if lingering and item.type not in QUIET_EVENTS:
                            if self._open_continuation(active) is None:
                                return True
                            lingering = False
                        if not pending:
                            pending_since = time.monotonic()
                        pending.append(item)
                elif isinstance(item, Exception):
                    stream_error = item
                    break
                elif item is _STREAM_END:
                    break

                if lingering:
                    # Nothing may be written until a continuation run exists.
                    continue
                if pending_terminal is not None and self._lingers(
                    active,
                    adapter,
                    turn,
                    silent_since,
                ):
                    if not self._flush_all(active, pending):
                        return False
                    # The turn is over: its record settles what it read.
                    self._settle_steers(active, adapter, turn)
                    if not self._finish_adapter_event(
                        active,
                        pending_terminal,
                        keep_process_link=True,
                    ):
                        return False
                    pending_since = None
                    pending_terminal = None
                    lingering = True
                    continue

                if (
                    active.steer_wanted
                    and pending_terminal is None
                    and time.monotonic() >= active.steer_retry_at
                    and self._steerable(active, adapter, turn, source)
                    and adapter.steer_window(turn)
                ):
                    # What the turn said before the message lands first.
                    if self._flush_all(active, pending):
                        pending_since = None
                        self._steer_queued(active, adapter, turn)
                    else:
                        self._steer_later(active)

                now = time.monotonic()
                deadline_reached = (
                    pending_since is not None
                    and now >= pending_since + self.event_flush_seconds
                )
                meaningful_event = (
                    isinstance(item, NormalizedEvent)
                    and item.type != "assistant.delta"
                )
                batch_ready = len(pending) >= self.event_batch_size
                force_backpressure = (
                    len(pending) >= self.event_backlog_size
                )
                should_flush = (
                    meaningful_event
                    or batch_ready
                    or deadline_reached
                    or force_backpressure
                )
                if not should_flush:
                    continue
                if now < retry_after and not force_backpressure:
                    continue
                if self._flush_events(
                    active.run_id,
                    pending,
                    wait=force_backpressure,
                ):
                    pending_since = time.monotonic() if pending else None
                    retry_after = 0.0
                else:
                    retry_after = now + self.recovery_seconds

            # The subprocess runner already owns group cleanup. Wait for its
            # bounded ladder before describing descendants as terminated; do
            # not add a second signaling path or wait on a live harness.
            cleanup_done = getattr(turn.opaque, "_sc_conversation_cleanup_done", None)
            if isinstance(cleanup_done, threading.Event) and turn.opaque.poll() is not None:
                cleanup_done.wait(timeout=2.0)
            if lingering:
                # Verified exit with no continuation: only quiet events can
                # still be buffered, and the process no longer needs naming.
                self._release_process_link(active)
                return True
            if not self._flush_all(active, pending):
                return False
            if pending_terminal is not None and (
                stream_error is None or not active.steer_unread
            ):
                # A broken stream after a held result settles nothing while
                # an input sent into the turn is unread: the process may
                # have started it as a later turn. Reconcile decides.
                self._settle_steers(active, adapter, turn)
                returncode = turn.metadata.get("returncode")
                return self._finish_adapter_event(
                    active,
                    _with_exit_code(pending_terminal, returncode),
                    process_exited=(
                        isinstance(returncode, int)
                        or bool(turn.metadata.get("process_exited"))
                    ),
                )
            if (
                isinstance(stream_error, AdapterError)
                and stream_error.code.startswith("HARNESS_SUBMISSION_")
            ):
                # A synchronous submission failure is precise evidence.
                # Other stream failures remain uncertain and reconcile the
                # exact native turn instead of abandoning in-flight work.
                raise stream_error
            return False
        finally:
            stopped.set()

    def _finish_adapter_event(
        self,
        active: _ActiveRun,
        event: NormalizedEvent,
        *,
        keep_process_link: bool = False,
        process_exited: bool = False,
    ) -> bool:
        if event.type == "run.failed" and active.interrupt_requested:
            event = NormalizedEvent(
                "run.interrupted",
                {
                    **dict(event.payload),
                    "status": "cancelled",
                    "adapter_terminal": "run.failed",
                },
                event.native_type,
                "operator",
            )
        outcome = terminal_outcome(event.type)
        error = event.payload.get("error")
        detail = event.payload.get("detail")
        exit_code = event.payload.get("exit_code")
        persisted, _result = self._retry_busy(
            partial(
                self.store.finish_run,
                active.run_id,
                outcome,
                event_type=event.type,
                payload={
                    **dict(event.payload),
                    **(
                        {"native_type": event.native_type}
                        if event.native_type
                        else {}
                    ),
                    **(
                        {"interrupt_evidence": event.interrupt_evidence}
                        if event.interrupt_evidence
                        else {}
                    ),
                },
                error_code=str(error)[:255] if error else None,
                error_detail=(
                    str(detail)[:16384]
                    if detail is not None
                    else str(error) if error else None
                ),
                exit_code=exit_code if isinstance(exit_code, int) else None,
                keep_process_link=keep_process_link,
                process_exited=process_exited,
                **self._turn_evidence(active),
            ),
            wait=True,
        )
        return persisted

    @staticmethod
    def _turn_evidence(active: _ActiveRun) -> dict[str, Any]:
        """What the turn's record proved, for the run being finished.

        Only the turn's own run took steers and its trigger, never a
        continuation. Every terminal path passes it, an error included.
        """
        if active.continuation_run_id is not None:
            return {}
        return {
            "steer_verdicts": dict(active.steer_verdicts) or None,
            "host_consumed": active.host_consumed,
        }

    def _finish_error(
        self,
        active: _ActiveRun,
        exc: Exception,
        *,
        proven: bool,
    ) -> None:
        code = getattr(exc, "code", unexpected_error_code(exc))
        detail = getattr(exc, "detail", str(exc))
        outcome = "failed" if proven else "unknown"
        self._retry_busy(
            partial(
                self.store.finish_run,
                active.run_id,
                outcome,
                event_type=self._terminal_event(outcome),
                payload={"error": str(code), "detail": str(detail)},
                error_code=str(code)[:255],
                error_detail=str(detail),
                **self._turn_evidence(active),
            ),
            wait=True,
        )

    def _record_recovered_events(
        self,
        active: _ActiveRun,
        adapter: ConversationAdapter,
        turn: NativeTurn,
        context: ConversationContext,
    ) -> None:
        recover = getattr(adapter, "recovered_events", None)
        if not callable(recover):
            return
        try:
            events = [
                event
                for event in recover(turn, context)
                if event.type not in TERMINAL_EVENTS
            ]
            if events:
                self._retry_busy(
                    partial(self.store.append_events, active.run_id, events),
                    wait=True,
                )
        except Exception as exc:
            # The run is finished either way; without the marker its result
            # line says the compaction was not reported.
            print(
                f"conversation-broker: run {active.run_id} recovered events "
                f"not recorded: {exc}",
                flush=True,
            )

    def _reconcile_loop(
        self,
        active: _ActiveRun,
        context: ConversationContext,
    ) -> None:
        adapter = active.adapter
        turn = active.turn
        if adapter is None or turn is None:
            self._finish_error(
                active,
                BrokerError(
                    "HARNESS_IDENTITY_NOT_CAPTURED",
                    "native dispatch crossed the starting boundary without "
                    "a durable exact session/run reference",
                ),
                proven=False,
            )
            return

        failures = 0
        while not self._stop_event.is_set():
            self._deliver_interrupt(active)
            try:
                result = adapter.reconcile(turn, context)
            except Exception as exc:
                failures += 1
                reconcile_detail = f"reconcile attempt {failures}: {exc}"
                persisted, _result = self._retry_busy(
                    partial(
                        self.store.note_reconcile_error,
                        active.run_id,
                        self.owner,
                        reconcile_detail,
                    ),
                    wait=True,
                )
                if not persisted:
                    return
                if failures >= self.reconcile_attempts:
                    self._finish_error(active, exc, proven=False)
                    return
                self._stop_event.wait(self.recovery_seconds)
                continue

            if result.outcome == "running" and result.proven:
                failures = 0
                persisted, _result = self._retry_busy(
                    partial(
                        self.store.renew_runs,
                        self.owner,
                        [active.run_id],
                    ),
                    wait=True,
                )
                if not persisted:
                    return
                self._stop_event.wait(self.recovery_seconds)
                continue
            outcome = result.outcome if result.proven else "unknown"
            self._settle_steers(active, adapter, turn)
            if active.run.compaction:
                # A reconciled manual compaction was never streamed, so its
                # marker has to be read back before the run is finished and
                # its result line decided.
                self._record_recovered_events(active, adapter, turn, context)
            terminal_payload = {
                "reconciled": True,
                "proven": result.proven,
                "detail": result.detail,
                **(
                    {"interrupt_evidence": result.interrupt_evidence}
                    if result.interrupt_evidence
                    else {}
                ),
            }
            error_code = (
                "HARNESS_OUTCOME_UNKNOWN" if outcome == "unknown" else None
            )
            error_detail = (
                result.detail if outcome in {"failed", "unknown"} else None
            )
            self._retry_busy(
                partial(
                    self.store.finish_run,
                    active.run_id,
                    outcome,
                    event_type=self._terminal_event(outcome),
                    payload=terminal_payload,
                    error_code=error_code,
                    error_detail=error_detail,
                    **self._turn_evidence(active),
                ),
                wait=True,
            )
            return

    def _execute(self, active: _ActiveRun) -> None:
        run = active.run
        adapter: ConversationAdapter | None = None
        try:
            context = run.context()
            if run.state == "leased":
                try:
                    # Validate failures here are proven pre-dispatch.
                    self.store.check_dispatch_age(run.run_id)
                    if self.launch_preparer is not None:
                        context, archive_id = self.launch_preparer(run)
                        self.store.bind_archive(
                            run.run_id,
                            self.owner,
                            archive_id,
                        )
                    context.checked_worktree()
                    compaction = self.store.compaction_state(
                        run.conversation_id, run.harness
                    )
                    context = replace(
                        context,
                        # The trigger reaches only a harness that takes a
                        # token count (Claude, Codex); the others are
                        # compacted by the engine between turns.
                        compact_window=(
                            compaction.trigger_tokens
                            if conversation_compaction.compact_window_native(
                                run.harness
                            )
                            else None
                        ),
                        context_window=compaction.context_window,
                        context_tokens=compaction.context_tokens,
                    )
                    adapter = self.adapter_factory(run.harness)
                    active.adapter = adapter
                    if run.compaction and not run.session_before:
                        raise BrokerError(
                            "COMPACTION_NO_SESSION",
                            "this chat has no harness session to compact yet",
                        )
                except Exception as exc:
                    # A fresh prompt may have outlived its native binding
                    # while the lease was pending. Retry the same intent.
                    if (
                        getattr(exc, "code", None) == conversation_retention.EXPIRED_CODE
                        and self._defer_retention_boundary(run)
                    ):
                        return
                    # A shell still running this chat's previous process has
                    # not failed this turn; every other refusal here is proven.
                    if getattr(
                        exc, "code", None
                    ) == "SHELL_LINGERING" and self._defer_run(run, exc):
                        return
                    self._finish_error(active, exc, proven=True)
                    return
                with self._active_lock:
                    self._deferrals.pop(run.run_id, None)
                active.context = context

                # A resumed session that was compacted since its last message
                # is told once to re-read its durable state. The line goes on
                # the dispatched text only; ``run.body`` is the stored message.
                # A manual compact request is not a message: nothing is added
                # to it and no line is spent on it, so the first real message
                # after it still carries the re-ground line.
                reground = (
                    compaction.pending_compaction
                    if run.session_before and not run.compaction
                    else None
                )
                dispatched = (
                    conversation_compaction.with_reground(run.body)
                    if reground is not None
                    else run.body
                )
                try:
                    self.store.mark_starting(run.run_id, self.owner)
                except BrokerError as exc:
                    if exc.code != conversation_retention.EXPIRED_CODE:
                        raise
                    if self._defer_retention_boundary(run):
                        return
                    self._finish_error(active, exc, proven=True)
                    return
                try:
                    if run.compaction:
                        turn = adapter.compact(run.session_before, context)
                    else:
                        turn = (
                            adapter.resume(
                                run.session_before, context, dispatched
                            )
                            if run.session_before
                            else adapter.start(context, dispatched)
                        )
                except Exception as exc:
                    # The adapter may have sent the prompt before its transport
                    # failed. Starting is the explicit uncertain crash window.
                    self._finish_error(active, exc, proven=False)
                    return
                active.turn = turn
                self.store.mark_native_started(run.run_id, self.owner, turn)
                active.runner_ref = turn.run_ref
                if reground is not None:
                    try:
                        self.store.record_reground(run.run_id, reground)
                    except Exception as exc:
                        # The turn is already running; a missed record only
                        # means the next message repeats the line.
                        print(
                            f"conversation-broker: run {run.run_id} re-ground "
                            f"record failed: {exc}",
                            flush=True,
                        )
                self._deliver_interrupt(active)

                if self._consume_stream(active, adapter, turn):
                    return
                self._reconcile_loop(active, context)
                return

            # Startup/expiry recovery for a native-dispatch window.
            adapter = self.adapter_factory(run.harness)
            active.adapter = adapter
            session_ref = run.session_after or run.session_before
            if run.state == "starting" or not session_ref or not run.runner_ref:
                self._finish_error(
                    active,
                    BrokerError(
                        "HARNESS_IDENTITY_NOT_CAPTURED",
                        "no exact native session/run reference survived the "
                        "dispatch crash window",
                    ),
                    proven=False,
                )
                return
            attach = self._attach_metadata(run)
            # The turn's steers, live process or not: an attach reports the
            # reads it finds in order and resumes past those already
            # recorded; a reconcile needs a reply after each recorded read.
            persisted, found = self._retry_busy(
                partial(self.store.open_steers, run.run_id),
                wait=True,
            )
            steers: list[OpenSteer] = found if persisted and found else []
            active.steer_refs.update(
                {steer.client_ref: steer.message_id for steer in steers}
            )
            active.turn = NativeTurn(
                harness=run.harness,
                session_ref=session_ref,
                run_ref=run.runner_ref,
                worktree=run.worktree.resolve(),
                process_ref=str(run.process_pid) if attach else None,
                metadata={
                    "recovered": True,
                    # A recovered manual compaction is still one: the adapter
                    # reads its outcome differently from a turn's reply.
                    **({"compaction": True} if run.compaction else {}),
                    **self._transcript_metadata(run),
                    **attach,
                    **(
                        {
                            "attach_steers": {
                                steer.client_ref: steer.state == "delivered"
                                for steer in steers
                            }
                        }
                        if steers
                        else {}
                    ),
                },
            )
            active.runner_ref = run.runner_ref
            self._deliver_interrupt(active)
            recovery = getattr(self.launch_preparer, "recovery", None)
            context = recovery(run) if callable(recovery) else run.context()
            active.context = context
            # The transcript is the durable channel the harness writes with or
            # without a pipe. Adapters that cannot tail it raise
            # HARNESS_ATTACH_UNSUPPORTED and reconcile as before.
            if (
                attach
                and callable(getattr(adapter, "attach", None))
                and self._consume_stream(
                    active,
                    adapter,
                    active.turn,
                    source=partial(adapter.attach, active.turn),
                )
            ):
                return
            self._reconcile_loop(active, context)
        except Exception as exc:
            # Store failures are loud in service stderr, but try to close the
            # durable run if its state still permits a conservative terminal.
            try:
                self._finish_error(active, exc, proven=False)
            except Exception as finish_exc:
                print(
                    f"conversation-broker: run {run.run_id} failed: {exc}; "
                    f"terminal commit also failed: {finish_exc}",
                    flush=True,
                )
        finally:
            self._close_adapter(adapter)
            self._deactivate(run.run_id)

    def run(self) -> None:  # pragma: no cover - loop behavior tested through seams
        try:
            repaired = self.store.requeue_expired_claims()
            recovered = self._recover(startup=True)
            self.store.heartbeat_service(self.heartbeat_seconds)
            self._dispatch()
            if repaired or recovered:
                print(
                    "conversation-broker: startup "
                    f"requeued={repaired} recovered={recovered}",
                    flush=True,
                )
        except Exception as exc:
            # The API remains available for inspection/retry; the daemon keeps
            # trying instead of taking the localhost server down.
            print(f"conversation-broker: startup error ({exc})", flush=True)
            self._wake.set()
        self._started_once.set()

        next_heartbeat = time.monotonic() + self.heartbeat_seconds
        next_recovery = time.monotonic() + self.recovery_seconds
        while not self._stop_event.is_set():
            due = min(next_heartbeat, next_recovery)
            signalled = self._wake.wait(max(0.0, due - time.monotonic()))
            if signalled:
                # Only consume a wake this cycle will dispatch. A commit can
                # notify after a timer wait times out, before we get here.
                self._wake.clear()
            now = time.monotonic()
            try:
                if now >= next_heartbeat:
                    self.store.renew_runs(self.owner, self.active_run_ids())
                    self.store.heartbeat_service(self.heartbeat_seconds)
                    next_heartbeat = now + self.heartbeat_seconds
                if now >= next_recovery:
                    self.store.requeue_expired_claims()
                    self._recover(startup=False)
                    next_recovery = now + self.recovery_seconds
                # Routine dispatch only follows startup, a post-commit notify,
                # or a worker's terminal notify. Timer maintenance is not the
                # ordinary queue transport.
                if signalled:
                    self._dispatch()
                    self._request_steers()
            except Exception as exc:
                print(f"conversation-broker: cycle error ({exc})", flush=True)
                # Preserve the commit wake across transient DB contention.
                # Back off first so a persistent fault cannot busy-loop.
                self._stop_event.wait(min(1.0, self.recovery_seconds))
                self._wake.set()


_SERVICE_LOCK = threading.Lock()
_SERVICE: ConversationBroker | None = None


def start_service(
    db_path: str | Path,
    **kwargs: Any,
) -> ConversationBroker:
    """Install the process-wide service used by API commit notifications."""
    global _SERVICE
    with _SERVICE_LOCK:
        if _SERVICE is not None and _SERVICE.is_alive():
            return _SERVICE
        _SERVICE = ConversationBroker(db_path, **kwargs)
        _SERVICE.start()
        return _SERVICE


def service() -> ConversationBroker | None:
    return _SERVICE


def notify_commit() -> bool:
    broker = service()
    if broker is None or not broker.is_alive():
        return False
    broker.notify()
    return True


def interrupt_run(run_id: int) -> bool:
    broker = service()
    if broker is None or not broker.is_alive():
        raise BrokerError(
            "CONVERSATION_BROKER_UNAVAILABLE",
            "conversation broker is not running",
        )
    return broker.interrupt(run_id)
