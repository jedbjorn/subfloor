#!/usr/bin/env python3
"""Engine-wide wake messages and retryable delivery.

Every message commits its wake intent in the same SQLite transaction.  A later
worker claims the coalesced receiver wake, resolves New versus Re-enter from the
live registry, and performs the native enqueue outside database transactions.
"""
from __future__ import annotations

import dataclasses
import inspect
import json
import os
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import active_chat_registry
import conversation_events
import db_driver
import sprint_participant_chats
import wake_seat
from sprint_domain import SprintInvariantError, SprintLifecycleStore

wake_prompt = sprint_participant_chats.wake_prompt

ACTIONABLE_KINDS = frozenset({"work_assignment", "review_request", "notification"})
ACTIONABLE_KIND_ERROR = (
    "only work assignments, review requests, and notifications are actionable"
)
DECLARED_TYPES = frozenset({"force-new", "new", "re-enter"})
DECLARED_TYPE_ERROR = "wake message type must be force-new, new, or re-enter"
MESSAGE_INTENTS = frozenset(
    {"information", "handoff", "question", "blocker", "decision"}
)
REPLY_REQUIRED_INTENTS = frozenset({"question", "blocker", "decision"})
SYSTEM_IDEMPOTENCY_KEY_PREFIX = "_sc:system:"
# Results of ordinary background runs (dev-kit hooks and `sc job start`
# commands) gather per receiver across delivery pulses, so a burst wakes once
# (decision #497). A batch waits RUN_BATCH_QUIET_SECONDS after its latest
# result; while a dev-kit result is pending it also waits for the receiver's
# active background dev-kit runs. A lone job result with nothing else running
# is not held. RUN_BATCH_CAP_SECONDS after the oldest pending result the first
# pulse at or after that deadline releases the batch, so arrivals never slide it.
RUN_BATCH_QUIET_SECONDS = 10
RUN_BATCH_CAP_SECONDS = 60
RUN_BATCH_KINDS = ("devkit", "job")
# A batch header counts outcomes in this order.
_RUN_STATES = ("done", "failed", "timeout", "killed", "lost")
# runs.RunStore.terminal keys each outcome run-<id>-terminal. Matching the key
# keeps delivery free of the runs table on schemas that predate it.
RUN_OUTCOME_KEY_GLOB = "run-[0-9]*-terminal"


class ForceNewDeferred(RuntimeError):
    """A force-new lease lost a live-chat boundary race without an attempt."""


class WakeMessageIdempotencyConflict(SprintInvariantError):
    """A global wake identity is already bound to different input."""


@dataclass(frozen=True)
class MessageReceipt:
    message_id: int
    wake_id: int | None
    created: bool


@dataclass(frozen=True)
class ParticipantRelayReceipt:
    message_id: int
    wake_id: int
    message_created: bool
    wake_state: str
    conversation_id: str | None


@dataclass(frozen=True)
class WakeLease:
    wake_id: int
    sprint_id: int | None
    participant_id: int | None
    participant_role: str | None
    receiver_shell_id: int
    message_ids: tuple[int, ...]
    declared_types: tuple[str, ...]
    # One queued turn per message, so a procedure that ends its turn cannot
    # strand a message that arrived in the same wake. Consecutive run
    # outcomes are pure facts and share one turn; turn_message_ids aligns
    # each prompt with the messages it carries.
    prompts: tuple[str, ...]
    turn_message_ids: tuple[tuple[int, ...], ...]
    idempotency_key: str
    attempt_number: int
    claim_owner: str
    # Facts of this lease an earlier turn already owns (bound receipt); they
    # get no new turn.
    bound_message_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class DeliveryOutcome:
    wake_id: int
    state: str
    attempt_number: int


def _binds_membership(deliver: Callable[..., str | None]) -> bool:
    """Whether ``deliver`` takes the turn's exact facts (``wake_message_ids``)."""
    try:
        params = inspect.signature(deliver).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        param.name == "wake_message_ids" or param.kind is param.VAR_KEYWORD
        for param in params
    )


def _route_identity(messages) -> tuple[int | None, int | None]:
    """The (Sprint, participant) a claim over ``messages`` routes to, as
    claim_next picks it: an armed Sprint message first, else a shell route."""
    for message in messages:
        if message["sprint_id"] is not None and message["lifecycle"] == "armed":
            return int(message["sprint_id"]), message["to_participant_id"]
    return None, None


def _stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _parse_stamp(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(
        tzinfo=timezone.utc
    )


class SprintMessageStore:
    """One transactional producer plus Sprint acceptance conveniences."""

    def __init__(
        self,
        con: sqlite3.Connection,
    ) -> None:
        self.con = con
        self.con.row_factory = sqlite3.Row

    def send(
        self,
        sprint_id: int,
        *,
        to_participant_id: int,
        message_kind: str,
        body: str,
        idempotency_key: str,
        from_participant_id: int | None = None,
        work_unit_id: int | None = None,
        actionable: bool = False,
        declared_type: str = "re-enter",
    ) -> MessageReceipt:
        body = body.strip()
        key = idempotency_key.strip()
        if not body:
            raise ValueError("Sprint message body is empty")
        if not key:
            raise ValueError("Sprint message idempotency key is empty")
        if actionable and message_kind not in ACTIONABLE_KINDS:
            raise SprintInvariantError(ACTIONABLE_KIND_ERROR)
        with db_driver.write_transaction(self.con, "sprint.message.send"):
            return self.send_in_transaction(
                sprint_id,
                to_participant_id=to_participant_id,
                message_kind=message_kind,
                body=body,
                idempotency_key=key,
                from_participant_id=from_participant_id,
                work_unit_id=work_unit_id,
                actionable=actionable,
                declared_type=declared_type,
            )

    def send_to_shell(
        self,
        receiver_shell_id: int,
        *,
        message_kind: str,
        body: str,
        idempotency_key: str,
        sender_shell_id: int | None = None,
        declared_type: str = "re-enter",
    ) -> MessageReceipt:
        """Send an engine-wide wake message with no Sprint scope."""
        with db_driver.write_transaction(self.con, "wake.message.send"):
            return self.send_to_shell_in_transaction(
                receiver_shell_id,
                message_kind=message_kind,
                body=body,
                idempotency_key=idempotency_key,
                sender_shell_id=sender_shell_id,
                declared_type=declared_type,
            )

    def send_to_shell_in_transaction(
        self,
        receiver_shell_id: int,
        *,
        message_kind: str,
        body: str,
        idempotency_key: str,
        sender_shell_id: int | None = None,
        declared_type: str = "re-enter",
    ) -> MessageReceipt:
        """Commit an engine-wide wake through a caller-owned transaction."""
        if not self.con.in_transaction:
            raise RuntimeError(
                "send_to_shell_in_transaction requires an active transaction"
            )
        body = body.strip()
        key = idempotency_key.strip()
        if not body:
            raise ValueError("wake message body is empty")
        if not key:
            raise ValueError("wake message idempotency key is empty")
        if declared_type not in DECLARED_TYPES:
            raise ValueError(DECLARED_TYPE_ERROR)
        receiver = self.con.execute(
            "SELECT 1 FROM shells WHERE shell_id=? AND COALESCE(is_deleted,0)=0",
            (receiver_shell_id,),
        ).fetchone()
        if receiver is None:
            raise KeyError(f"unknown wake receiver shell: {receiver_shell_id}")
        existing = self.con.execute(
            "SELECT * FROM wake_message WHERE idempotency_key=?", (key,)
        ).fetchone()
        if existing is not None:
            actual = (
                existing["sprint_id"],
                existing["sender_shell_id"],
                int(existing["receiver_shell_id"]),
                str(existing["message_kind"]),
                str(existing["body"]),
                str(existing["declared_type"]),
            )
            expected = (
                None,
                sender_shell_id,
                receiver_shell_id,
                message_kind,
                body,
                declared_type,
            )
            if actual != expected:
                raise WakeMessageIdempotencyConflict(
                    "wake message idempotency key was reused with different input"
                )
            wake = self.con.execute(
                "SELECT wake_id FROM sprint_wake_messages WHERE message_id=?",
                (existing["message_id"],),
            ).fetchone()
            if wake is None:
                raise WakeMessageIdempotencyConflict(
                    "wake message has no delivery intent"
                )
            return MessageReceipt(
                int(existing["message_id"]), int(wake["wake_id"]), False
            )
        message_id = int(
            self.con.execute(
                "INSERT INTO wake_message "
                "(sender_shell_id,receiver_shell_id,message_kind,body,"
                "declared_type,actionable,idempotency_key) "
                "VALUES (?,?,?,?,?,0,?)",
                (
                    sender_shell_id,
                    receiver_shell_id,
                    message_kind,
                    body,
                    declared_type,
                    key,
                ),
            ).lastrowid
        )
        wake_id = self._coalesce_wake(
            None,
            None,
            receiver_shell_id,
            message_id,
        )
        return MessageReceipt(message_id, wake_id, True)

    def relay(
        self,
        sprint_id: int,
        *,
        from_shell_id: int,
        to_shortname: str,
        body: str,
        idempotency_key: str,
        intent: str = "information",
        requires_reply: bool = False,
        work_unit_id: int | None = None,
        sprint_level: bool = False,
        reply_to_message_id: int | None = None,
    ) -> ParticipantRelayReceipt:
        if not isinstance(body, str):
            raise TypeError("Sprint message body must be a string")
        if not isinstance(to_shortname, str):
            raise TypeError("Sprint recipient shortname must be a string")
        if not isinstance(idempotency_key, str):
            raise TypeError("Sprint message idempotency key must be a string")
        if not isinstance(intent, str):
            raise TypeError("Sprint message intent must be a string")
        if not isinstance(requires_reply, bool):
            raise TypeError("requires_reply must be a boolean")
        if not isinstance(sprint_level, bool):
            raise TypeError("sprint_level must be a boolean")
        body = body.strip()
        to_shortname = to_shortname.strip()
        idempotency_key = idempotency_key.strip()
        intent = intent.strip()
        if not body:
            raise ValueError("Sprint message body is empty")
        if len(body) > 8000:
            raise ValueError(
                f"Sprint message body is {len(body)} characters; maximum is 8000"
            )
        if not to_shortname:
            raise ValueError("Sprint recipient shortname is empty")
        if not idempotency_key:
            raise ValueError("Sprint message idempotency key is empty")
        if idempotency_key.startswith(SYSTEM_IDEMPOTENCY_KEY_PREFIX):
            raise SprintInvariantError(
                "Sprint participant idempotency keys cannot use the reserved "
                "System namespace"
            )
        if intent not in MESSAGE_INTENTS:
            raise ValueError(
                "Sprint message intent must be information, handoff, question, "
                "blocker, or decision"
            )
        if requires_reply and intent not in REPLY_REQUIRED_INTENTS:
            raise SprintInvariantError(
                "reply-requiring messages must use question, blocker, or decision intent"
            )
        if reply_to_message_id is not None and (work_unit_id is not None or sprint_level):
            raise SprintInvariantError(
                "replies inherit scope; do not supply work_unit_id or sprint_level"
            )
        if (
            reply_to_message_id is None
            and requires_reply
            and (work_unit_id is None) == (not sprint_level)
        ):
            raise SprintInvariantError(
                "reply-requiring messages need exactly one work-unit or Sprint-level scope"
            )
        with db_driver.write_transaction(self.con, "sprint.message.relay"):
            sender = self.con.execute(
                "SELECT participant_id,role FROM sprint_participants "
                "WHERE sprint_id=? AND shell_id=?",
                (sprint_id, from_shell_id),
            ).fetchone()
            if sender is None:
                raise SprintInvariantError("sender is not a Sprint participant")
            recipient = self.con.execute(
                "SELECT p.participant_id,p.role,p.shell_id FROM sprint_participants p "
                "JOIN shells sh ON sh.shell_id=p.shell_id "
                "WHERE p.sprint_id=? AND lower(sh.shortname)=lower(?)",
                (sprint_id, to_shortname),
            ).fetchone()
            if recipient is None:
                raise SprintInvariantError("recipient is not a Sprint participant")
            if int(recipient["participant_id"]) == int(sender["participant_id"]):
                raise SprintInvariantError("Sprint participants cannot relay to self")
            if reply_to_message_id is not None:
                original = self._reply_target(
                    sprint_id,
                    reply_to_message_id,
                    sender_participant_id=int(sender["participant_id"]),
                    recipient_participant_id=int(recipient["participant_id"]),
                )
                work_unit_id = (
                    int(original["work_unit_id"])
                    if original["work_unit_id"] is not None
                    else None
                )
            if work_unit_id is not None and reply_to_message_id is None:
                self._validate_unit_scope(
                    sprint_id,
                    work_unit_id,
                    sender_shell_id=from_shell_id,
                    sender_role=str(sender["role"]),
                    recipient_shell_id=int(recipient["shell_id"]),
                    recipient_role=str(recipient["role"]),
                )
            receipt = self._send(
                sprint_id,
                to_participant_id=int(recipient["participant_id"]),
                message_kind="notification",
                body=body,
                idempotency_key=idempotency_key,
                from_participant_id=int(sender["participant_id"]),
                work_unit_id=work_unit_id,
                actionable=False,
                declared_type="re-enter",
                intent=intent,
                requires_reply=requires_reply,
                reply_to_message_id=reply_to_message_id,
            )
            wake = self.con.execute(
                "SELECT state FROM sprint_wake_outbox WHERE wake_id=?",
                (receipt.wake_id,),
            ).fetchone()
            route = self.con.execute(
                "SELECT chat_id FROM active_shell_chats WHERE shell_id=("
                "SELECT shell_id FROM sprint_participants WHERE participant_id=?)",
                (recipient["participant_id"],),
            ).fetchone()
            if wake is None:
                raise SprintInvariantError("Sprint relay did not produce a deliverable wake")
            return ParticipantRelayReceipt(
                message_id=receipt.message_id,
                wake_id=int(receipt.wake_id),
                message_created=receipt.created,
                wake_state=str(wake["state"]),
                conversation_id=(str(route["chat_id"]) if route is not None else None),
            )

    def _reply_target(
        self,
        sprint_id: int,
        message_id: int,
        *,
        sender_participant_id: int,
        recipient_participant_id: int,
    ) -> sqlite3.Row:
        original = self.con.execute(
            "SELECT * FROM wake_message WHERE sprint_id=? AND message_id=?",
            (sprint_id, message_id),
        ).fetchone()
        if original is None:
            raise SprintInvariantError("reply target is not an earlier message in this Sprint")
        if not original["requires_reply"]:
            raise SprintInvariantError("reply target does not require a reply")
        if (
            int(original["to_participant_id"]) != sender_participant_id
            or int(original["from_participant_id"]) != recipient_participant_id
        ):
            raise SprintInvariantError(
                "reply sender and recipient must reverse the original message endpoints"
            )
        return original

    def _validate_unit_scope(
        self,
        sprint_id: int,
        work_unit_id: int,
        *,
        sender_shell_id: int,
        sender_role: str,
        recipient_shell_id: int,
        recipient_role: str,
    ) -> None:
        unit = self.con.execute(
            "SELECT assigned_shell_id,reviewer_shell_id FROM sprint_work_units "
            "WHERE sprint_id=? AND work_unit_id=?",
            (sprint_id, work_unit_id),
        ).fetchone()
        if unit is None:
            raise SprintInvariantError("work unit does not belong to this Sprint")
        allowed = {int(unit["assigned_shell_id"]), int(unit["reviewer_shell_id"])}
        for shell_id, role in (
            (sender_shell_id, sender_role),
            (recipient_shell_id, recipient_role),
        ):
            if role != "planner" and shell_id not in allowed:
                raise SprintInvariantError(
                    "unit-scoped message endpoint does not own this work unit"
                )

    def send_in_transaction(
        self,
        sprint_id: int,
        *,
        to_participant_id: int,
        message_kind: str,
        body: str,
        idempotency_key: str,
        from_participant_id: int | None = None,
        work_unit_id: int | None = None,
        actionable: bool = False,
        declared_type: str = "re-enter",
    ) -> MessageReceipt:
        """Commit through a caller-owned transaction.

        Deterministic producers use this seam when their evidence row and the
        resulting message+wake must either all commit or all roll back.  The
        caller must already hold the short database-only transaction.
        """
        if not self.con.in_transaction:
            raise RuntimeError("send_in_transaction requires an active transaction")
        body = body.strip()
        key = idempotency_key.strip()
        if not body:
            raise ValueError("Sprint message body is empty")
        if not key:
            raise ValueError("Sprint message idempotency key is empty")
        if actionable and message_kind not in ACTIONABLE_KINDS:
            raise SprintInvariantError(ACTIONABLE_KIND_ERROR)
        return self._send(
            sprint_id,
            to_participant_id=to_participant_id,
            message_kind=message_kind,
            body=body,
            idempotency_key=key,
            from_participant_id=from_participant_id,
            work_unit_id=work_unit_id,
            actionable=actionable,
            declared_type=declared_type,
        )

    def inbox(self, sprint_id: int, shell_id: int) -> list[sqlite3.Row]:
        # An undelivered force-new message stays invisible: its wake must
        # rotate the chat and launch a fresh run, so an older turn polling
        # the inbox ahead of delivery must not see (and then resolve) it.
        # Other declared types may be read early by a live turn — that is the
        # coalescing design their wakes exist to make unnecessary.
        return self.con.execute(
            "SELECT m.* FROM wake_message m "
            "WHERE m.sprint_id=? AND m.receiver_shell_id=? AND m.read_at IS NULL "
            "AND (m.delivered_at IS NOT NULL OR m.declared_type<>'force-new') "
            "ORDER BY m.message_id",
            (sprint_id, shell_id),
        ).fetchall()

    def mark_read(
        self,
        message_id: int,
        shell_id: int,
        *,
        sprint_id: int | None = None,
    ) -> str | None:
        """Read one message; actionable reads atomically accept it."""
        with db_driver.write_transaction(self.con, "sprint.message.read"):
            message = self._recipient_message(message_id, shell_id, sprint_id)
            accepted_now = False
            if message["actionable"]:
                if message["disposition"] == "declined":
                    return "declined"
                if message["disposition"] == "pending":
                    self.con.execute(
                        "UPDATE wake_message SET disposition='accepted',"
                        "read_at=datetime('now') WHERE message_id=?",
                        (message_id,),
                    )
                    accepted_now = True
                disposition = "accepted"
            else:
                self.con.execute(
                    "UPDATE wake_message SET read_at=COALESCE(read_at,datetime('now')) "
                    "WHERE message_id=?",
                    (message_id,),
                )
                disposition = None
            if (
                accepted_now
                and message["message_kind"] == "work_assignment"
                and message["work_unit_id"] is not None
            ):
                # A rerouted lane keeps its released disposition (active or
                # fixing); only a ready lane transitions on acceptance.
                lane = self.con.execute(
                    "SELECT disposition FROM sprint_work_units "
                    "WHERE sprint_id=? AND work_unit_id=? AND assigned_shell_id=?",
                    (
                        message["sprint_id"],
                        message["work_unit_id"],
                        shell_id,
                    ),
                ).fetchone()
                if lane is None or str(lane["disposition"]) not in {
                    "ready",
                    "active",
                    "fixing",
                }:
                    raise SprintInvariantError(
                        "work assignment no longer owns a ready editing lane"
                    )
                if str(lane["disposition"]) == "ready":
                    self.con.execute(
                        "UPDATE sprint_work_units SET disposition='active',"
                        "updated_at=datetime('now') WHERE sprint_id=? "
                        "AND work_unit_id=? AND assigned_shell_id=? "
                        "AND disposition='ready'",
                        (
                            message["sprint_id"],
                            message["work_unit_id"],
                            shell_id,
                        ),
                    )
                    self.con.execute(
                        "INSERT INTO sprint_events "
                        "(sprint_id,event_type,actor_kind,actor_shell_id,payload) "
                        "VALUES (?,'work_unit.accepted','participant',?,?)",
                        (
                            message["sprint_id"],
                            shell_id,
                            json.dumps(
                                {
                                    "message_id": message_id,
                                    "work_unit_id": int(message["work_unit_id"]),
                                },
                                sort_keys=True,
                            ),
                        ),
                    )
            self._cancel_resolved_wakes(message_id)
            return disposition

    def decline(
        self,
        message_id: int,
        shell_id: int,
        reason: str,
        *,
        sprint_id: int | None = None,
    ) -> int:
        """Resolve an actionable message and actively route the result to Planner."""
        reason = reason.strip()
        if not reason:
            raise ValueError("decline requires a reason")
        with db_driver.write_transaction(self.con, "sprint.message.decline"):
            message = self._recipient_message(message_id, shell_id, sprint_id)
            if not message["actionable"]:
                raise SprintInvariantError("informational messages cannot be declined")
            if message["disposition"] == "accepted":
                raise SprintInvariantError("accepted Sprint messages cannot be declined")
            if message["disposition"] == "pending":
                self.con.execute(
                    "UPDATE wake_message SET disposition='declined',"
                    "read_at=datetime('now'),decline_reason=? WHERE message_id=?",
                    (reason, message_id),
                )
                if message["message_kind"] == "work_assignment" and message[
                    "work_unit_id"
                ] is not None:
                    self.con.execute(
                        "UPDATE sprint_work_units SET disposition='planned',"
                        "updated_at=datetime('now') WHERE work_unit_id=? "
                        "AND disposition='ready'",
                        (message["work_unit_id"],),
                    )
            elif message["decline_reason"] != reason:
                raise SprintInvariantError(
                    "decline was already recorded with a different reason"
                )

            planner = self.con.execute(
                "SELECT participant_id FROM sprint_participants "
                "WHERE sprint_id=? AND role='planner'",
                (message["sprint_id"],),
            ).fetchone()
            if planner is None:
                raise SprintInvariantError("Sprint has no Planner participant")
            routed = self._send(
                int(message["sprint_id"]),
                to_participant_id=int(planner["participant_id"]),
                message_kind="notification",
                body=(
                    f"Participant declined {message['message_kind']} message "
                    f"#{message_id}: {reason}"
                ),
                idempotency_key=f"decline-result:{message_id}",
                from_participant_id=int(message["to_participant_id"]),
                work_unit_id=(
                    int(message["work_unit_id"])
                    if message["work_unit_id"] is not None
                    else None
                ),
                actionable=False,
                declared_type="re-enter",
            )
            self._cancel_resolved_wakes(message_id)
            return routed.message_id

    def _send(
        self,
        sprint_id: int,
        *,
        to_participant_id: int,
        message_kind: str,
        body: str,
        idempotency_key: str,
        from_participant_id: int | None,
        work_unit_id: int | None,
        actionable: bool,
        declared_type: str,
        intent: str = "information",
        requires_reply: bool = False,
        reply_to_message_id: int | None = None,
    ) -> MessageReceipt:
        if declared_type not in DECLARED_TYPES:
            raise ValueError(DECLARED_TYPE_ERROR)
        sprint = self.con.execute(
            "SELECT sprint_id FROM sprints WHERE sprint_id=?", (sprint_id,)
        ).fetchone()
        if sprint is None:
            raise KeyError(f"unknown Sprint: {sprint_id}")
        recipient = self.con.execute(
            "SELECT shell_id FROM sprint_participants "
            "WHERE sprint_id=? AND participant_id=?",
            (sprint_id, to_participant_id),
        ).fetchone()
        if recipient is None:
            raise SprintInvariantError("recipient is not a Sprint participant")
        sender_shell_id = None
        if from_participant_id is not None:
            sender = self.con.execute(
                "SELECT shell_id FROM sprint_participants "
                "WHERE sprint_id=? AND participant_id=?",
                (sprint_id, from_participant_id),
            ).fetchone()
            if sender is None:
                raise SprintInvariantError("sender is not a Sprint participant")
            sender_shell_id = int(sender["shell_id"])
        receiver_shell_id = int(recipient["shell_id"])

        existing = self.con.execute(
            "SELECT * FROM wake_message WHERE idempotency_key=?",
            (idempotency_key,),
        ).fetchone()
        if existing is not None:
            actual = (
                int(existing["sprint_id"]),
                existing["from_participant_id"],
                int(existing["to_participant_id"]),
                existing["work_unit_id"],
                str(existing["message_kind"]),
                str(existing["body"]),
                bool(existing["actionable"]),
                str(existing["declared_type"]),
                str(existing["intent"]),
                bool(existing["requires_reply"]),
                existing["reply_to_message_id"],
            )
            expected = (
                sprint_id,
                from_participant_id,
                to_participant_id,
                work_unit_id,
                message_kind,
                body,
                actionable,
                declared_type,
                intent,
                requires_reply,
                reply_to_message_id,
            )
            wake = self.con.execute(
                "SELECT wake_id FROM sprint_wake_messages WHERE message_id=?",
                (existing["message_id"],),
            ).fetchone()
            if actual != expected or wake is None:
                raise SprintInvariantError(
                    "Sprint message idempotency key was reused with different input"
                )
            return MessageReceipt(
                int(existing["message_id"]),
                int(wake["wake_id"]) if wake is not None else None,
                False,
            )

        disposition = "pending" if actionable else None
        message_id = int(
            self.con.execute(
                "INSERT INTO wake_message "
                "(sprint_id,sender_shell_id,receiver_shell_id,from_participant_id,"
                "to_participant_id,work_unit_id,message_kind,body,declared_type,"
                "actionable,disposition,idempotency_key,intent,requires_reply,"
                "reply_to_message_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    sprint_id,
                    sender_shell_id,
                    receiver_shell_id,
                    from_participant_id,
                    to_participant_id,
                    work_unit_id,
                    message_kind,
                    body,
                    declared_type,
                    1 if actionable else 0,
                    disposition,
                    idempotency_key,
                    intent,
                    1 if requires_reply else 0,
                    reply_to_message_id,
                ),
            ).lastrowid
        )
        wake_id = self._coalesce_wake(
            sprint_id,
            to_participant_id,
            receiver_shell_id,
            message_id,
        )
        return MessageReceipt(message_id, wake_id, True)

    def _coalesce_wake(
        self,
        sprint_id: int | None,
        participant_id: int | None,
        receiver_shell_id: int,
        message_id: int,
    ) -> int:
        wake = self.con.execute(
            "SELECT wake_id FROM sprint_wake_outbox "
            "WHERE receiver_shell_id=? AND state='pending'",
            (receiver_shell_id,),
        ).fetchone()
        if wake is None:
            wake_id = int(
                self.con.execute(
                    "INSERT INTO sprint_wake_outbox "
                    "(sprint_id,participant_id,receiver_shell_id,idempotency_key) "
                    "VALUES (?,?,?,?)",
                    (
                        sprint_id,
                        participant_id,
                        receiver_shell_id,
                        f"receiver:{receiver_shell_id}:wake-for-message:{message_id}",
                    ),
                ).lastrowid
            )
        else:
            wake_id = int(wake["wake_id"])
        self.con.execute(
            "INSERT INTO sprint_wake_messages (sprint_id,wake_id,message_id) "
            "VALUES (?,?,?)",
            (sprint_id, wake_id, message_id),
        )
        return wake_id

    def _recipient_message(
        self,
        message_id: int,
        shell_id: int,
        sprint_id: int | None,
    ) -> sqlite3.Row:
        scope = " AND m.sprint_id=?" if sprint_id is not None else ""
        params = (
            (message_id, shell_id, sprint_id)
            if sprint_id is not None
            else (message_id, shell_id)
        )
        row = self.con.execute(
            "SELECT m.* FROM wake_message m "
            "WHERE m.message_id=? AND m.receiver_shell_id=?" + scope,
            params,
        ).fetchone()
        if row is None:
            raise KeyError(f"Sprint message {message_id} is not addressed to shell")
        if row["delivered_at"] is None and row["declared_type"] == "force-new":
            # Resolving a force-new message ahead of delivery would cancel
            # its pending wake and swallow the rotation it exists to force;
            # the recipient acts on it only once its wake has delivered.
            raise SprintInvariantError(
                f"Sprint message {message_id} has not been delivered yet"
            )
        return row

    def _cancel_resolved_wakes(self, message_id: int) -> None:
        wake_ids = self.con.execute(
            "SELECT wake_id FROM sprint_wake_messages WHERE message_id=?",
            (message_id,),
        ).fetchall()
        for wake in wake_ids:
            unresolved = self.con.execute(
                "SELECT 1 FROM sprint_wake_messages wm "
                "JOIN wake_message m USING (message_id) "
                "WHERE wm.wake_id=? AND m.read_at IS NULL LIMIT 1",
                (wake["wake_id"],),
            ).fetchone()
            if unresolved is None:
                self.con.execute(
                    "UPDATE sprint_wake_outbox SET state='cancelled',"
                    "claim_owner=NULL,claimed_at=NULL,lease_expires_at=NULL,"
                    "quiet_since=NULL "
                    "WHERE wake_id=? AND state='pending'",
                    (wake["wake_id"],),
                )

    def resolve_in_transaction(self, message_id: int) -> None:
        """Resolve one informational message and its delivery intent.

        Deterministic producers use this when later evidence makes an
        undelivered message obsolete.  Keeping the wake cancellation here
        prevents callers from reimplementing message-store invariants.
        """
        if not self.con.in_transaction:
            raise RuntimeError("message resolution requires an active transaction")
        changed = self.con.execute(
            "UPDATE wake_message SET read_at=COALESCE(read_at,datetime('now')) "
            "WHERE message_id=?",
            (message_id,),
        ).rowcount
        if changed != 1:
            raise KeyError(f"unknown wake message: {message_id}")
        self._cancel_resolved_wakes(message_id)

    def supersede_actionable_in_transaction(
        self,
        message_id: int,
        reason: str,
    ) -> None:
        """Retire an actionable message made obsolete by newer workflow facts."""
        if not self.con.in_transaction:
            raise RuntimeError("message supersession requires an active transaction")
        changed = self.con.execute(
            "UPDATE wake_message SET disposition='declined',"
            "read_at=COALESCE(read_at,datetime('now')),decline_reason=? "
            "WHERE message_id=?",
            (reason, message_id),
        ).rowcount
        if changed != 1:
            raise KeyError(f"unknown wake message: {message_id}")
        self._cancel_resolved_wakes(message_id)

    def recall_work_assignment_in_transaction(
        self,
        sprint_id: int,
        work_unit_id: int,
        reason: str,
    ) -> tuple[int, ...]:
        """Retire obsolete assignment pickup while preserving message history."""
        if not self.con.in_transaction:
            raise RuntimeError("assignment recall requires an active transaction")
        rows = self.con.execute(
            "SELECT message_id,disposition FROM wake_message "
            "WHERE sprint_id=? AND work_unit_id=? "
            "AND message_kind='work_assignment' "
            "AND disposition IN ('pending','accepted') ORDER BY message_id",
            (sprint_id, work_unit_id),
        ).fetchall()
        message_ids = tuple(int(row["message_id"]) for row in rows)
        if not rows:
            return ()

        from sprint_liveness import SprintLivenessMonitor

        monitor = SprintLivenessMonitor(self.con)
        for row in rows:
            message_id = int(row["message_id"])
            if row["disposition"] == "pending":
                self.con.execute(
                    "UPDATE wake_message SET disposition='declined',"
                    "read_at=COALESCE(read_at,datetime('now')),decline_reason=? "
                    "WHERE message_id=? AND disposition='pending'",
                    (f"Recalled by Planner: {reason}", message_id),
                )
                self._cancel_resolved_wakes(message_id)
            monitor.resolve_in_transaction(
                message_id,
                f"work unit recalled by Planner: {reason}",
            )
        return message_ids

    def retire_route_expectations_in_transaction(
        self,
        sprint_id: int,
        work_unit_id: int,
        *,
        retirement_reason: str,
        resolution: str,
        kinds: tuple[str, ...] = ("work_assignment", "review_request"),
    ) -> tuple[int, ...]:
        """Retire one lane's open route expectations, preserving history.

        Pending expectations are declined with the Planner's reason; accepted
        ones keep their disposition (they are history) and only their liveness
        expectation is resolved.  Wake delivery intent is cancelled either way.
        """
        if not self.con.in_transaction:
            raise RuntimeError("expectation retirement requires an active transaction")
        marks = ",".join("?" for _ in kinds)
        rows = self.con.execute(
            "SELECT message_id,disposition FROM wake_message "
            "WHERE sprint_id=? AND work_unit_id=? "
            f"AND message_kind IN ({marks}) "
            "AND disposition IN ('pending','accepted') ORDER BY message_id",
            (sprint_id, work_unit_id, *kinds),
        ).fetchall()
        message_ids = tuple(int(row["message_id"]) for row in rows)
        if not rows:
            return ()

        from sprint_liveness import SprintLivenessMonitor

        monitor = SprintLivenessMonitor(self.con)
        for row in rows:
            message_id = int(row["message_id"])
            if row["disposition"] == "pending":
                self.con.execute(
                    "UPDATE wake_message SET disposition='declined',"
                    "read_at=COALESCE(read_at,datetime('now')),decline_reason=? "
                    "WHERE message_id=? AND disposition='pending'",
                    (retirement_reason, message_id),
                )
                self._cancel_resolved_wakes(message_id)
            monitor.resolve_in_transaction(message_id, resolution)
        return message_ids


class SprintWakeDeliveryService:
    """Lease wake intents and resolve their chat placement at delivery time."""

    def __init__(
        self,
        con: sqlite3.Connection,
        *,
        now: Callable[[], datetime] | None = None,
        force_new_quiet_seconds: int | None = None,
        process_seats: wake_seat.ProcessSeats | None = None,
    ) -> None:
        self.con = con
        self.con.row_factory = sqlite3.Row
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.lifecycle = SprintLifecycleStore(con)
        self.process_seats = process_seats
        if force_new_quiet_seconds is None:
            raw_quiet_seconds: str | int = os.environ.get(
                "SC_SPRINT_FORCE_NEW_QUIET_SECONDS", "10"
            )
        else:
            raw_quiet_seconds = force_new_quiet_seconds
        try:
            quiet_seconds = int(raw_quiet_seconds)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "SC_SPRINT_FORCE_NEW_QUIET_SECONDS must be a non-negative "
                "whole second value"
            ) from exc
        if quiet_seconds < 0:
            raise ValueError(
                "SC_SPRINT_FORCE_NEW_QUIET_SECONDS must be a non-negative "
                "whole second value"
            )
        self.force_new_quiet_seconds = quiet_seconds

    def requeue_expired(self) -> int:
        now = _stamp(self.now())
        with db_driver.write_transaction(self.con, "sprint.wake.recover"):
            result = self.con.execute(
                "UPDATE sprint_wake_outbox SET state='pending',available_at=?,"
                "claim_owner=NULL,"
                "claimed_at=NULL,lease_expires_at=NULL "
                "WHERE state='delivering' AND lease_expires_at<=? "
                "AND NOT EXISTS (SELECT 1 FROM sprint_wake_outbox followup "
                "WHERE followup.receiver_shell_id="
                "sprint_wake_outbox.receiver_shell_id "
                "AND followup.state='pending')",
                (now, now),
            )
        return int(result.rowcount)

    def _active_belongs_to_wake(
        self,
        active: active_chat_registry.ActiveChat,
        wake_id: int,
    ) -> bool:
        row = self.con.execute(
            "SELECT creation_idempotency_key FROM conversations "
            "WHERE conversation_id=?",
            (active.chat_id,),
        ).fetchone()
        if row is None or row["creation_idempotency_key"] is None:
            return False
        return str(row["creation_idempotency_key"]).endswith(f":wake:{wake_id}")

    def _receiver_has_force_new(self, receiver_shell_id: int) -> bool:
        return (
            self.con.execute(
                "SELECT 1 FROM wake_message "
                "WHERE receiver_shell_id=? AND delivered_at IS NULL "
                "AND declared_type='force-new' LIMIT 1",
                (receiver_shell_id,),
            ).fetchone()
            is not None
        )

    def _holds_run_batch(
        self, wake_id: int, receiver_shell_id: int, now_value: datetime
    ) -> bool:
        """Hold a pending wake made only of ordinary run results (#497).

        Later results coalesce into it and deliver as one turn. Any other
        message (an agent completion, a watcher or probe, a PR notice, a
        direct, force-new, operator or Sprint message) releases it at once.
        The runs table is read only once every message is a run outcome, so
        other wakes keep no dependency on its schema.
        """
        held = self.con.execute(
            "SELECT count(*) AS total,"
            "sum(m.idempotency_key GLOB ?) AS outcomes FROM sprint_wake_messages wm "
            "JOIN wake_message m USING (message_id) "
            "WHERE wm.wake_id=? AND m.delivered_at IS NULL",
            (RUN_OUTCOME_KEY_GLOB, wake_id),
        ).fetchone()
        if not held["total"] or held["outcomes"] != held["total"]:
            return False
        results = self.con.execute(
            "SELECT r.kind,m.created_at FROM sprint_wake_messages wm "
            "JOIN wake_message m USING (message_id) "
            "LEFT JOIN runs r ON r.message_id=m.message_id "
            "WHERE wm.wake_id=? AND m.delivered_at IS NULL",
            (wake_id,),
        ).fetchall()
        if any(row["kind"] not in RUN_BATCH_KINDS for row in results):
            return False
        stamps = [_parse_stamp(str(row["created_at"])) for row in results]
        if (now_value - min(stamps)).total_seconds() >= RUN_BATCH_CAP_SECONDS:
            return False
        active = {
            str(row[0])
            for row in self.con.execute(
                "SELECT DISTINCT kind FROM runs WHERE owner_shell_id=? "
                "AND kind IN ('devkit','job') AND foreground=0 AND inbox_only=0 "
                "AND state IN ('registered','running')",
                (receiver_shell_id,),
            )
        }
        devkit = any(row["kind"] == "devkit" for row in results)
        if devkit and "devkit" in active:
            return True
        if devkit or len(results) > 1 or active:
            quiet = (now_value - max(stamps)).total_seconds()
            return quiet < RUN_BATCH_QUIET_SECONDS
        return False

    def claim_next(self, owner: str, *, lease_seconds: int = 60) -> WakeLease | None:
        owner = owner.strip()
        if not owner:
            raise ValueError("wake claim owner is empty")
        if lease_seconds <= 0:
            raise ValueError("wake lease must be positive")
        now_value = self.now()
        now = _stamp(now_value)
        expires = _stamp(now_value + timedelta(seconds=lease_seconds))
        with db_driver.write_transaction(self.con, "sprint.wake.claim"):
            self.con.execute(
                "UPDATE sprint_wake_outbox SET state='pending',available_at=?,"
                "claim_owner=NULL,"
                "claimed_at=NULL,lease_expires_at=NULL "
                "WHERE state='delivering' AND lease_expires_at<=? "
                "AND NOT EXISTS (SELECT 1 FROM sprint_wake_outbox followup "
                "WHERE followup.receiver_shell_id="
                "sprint_wake_outbox.receiver_shell_id "
                "AND followup.state='pending')",
                (now, now),
            )
            candidates = self.con.execute(
                "SELECT w.* FROM sprint_wake_outbox w "
                "WHERE ((w.state='delivering' AND w.lease_expires_at<=?) "
                "OR (w.state='pending' AND w.available_at<=?)) "
                "AND EXISTS (SELECT 1 FROM sprint_wake_messages wm "
                "JOIN wake_message m USING (message_id) "
                "LEFT JOIN sprints message_sprint "
                "ON message_sprint.sprint_id=m.sprint_id "
                "WHERE wm.wake_id=w.wake_id AND m.delivered_at IS NULL "
                "AND (m.sprint_id IS NULL OR message_sprint.lifecycle='armed')) "
                "ORDER BY w.wake_id",
                (now, now),
            ).fetchall()
            row = None
            for candidate in candidates:
                receiver_shell_id = int(candidate["receiver_shell_id"])
                if candidate["state"] == "pending" and self._holds_run_batch(
                    int(candidate["wake_id"]), receiver_shell_id, now_value
                ):
                    continue
                if not self._receiver_has_force_new(receiver_shell_id):
                    row = candidate
                    break
                active = active_chat_registry.get(self.con, receiver_shell_id)
                if active is not None and self._active_belongs_to_wake(
                    active, int(candidate["wake_id"])
                ):
                    row = candidate
                    break
                if active is not None and active_chat_registry.has_live_process(active):
                    self.con.execute(
                        "UPDATE sprint_wake_outbox SET quiet_since=NULL "
                        "WHERE wake_id=? AND quiet_since IS NOT NULL",
                        (candidate["wake_id"],),
                    )
                    continue
                quiet_since = candidate["quiet_since"]
                if quiet_since is None:
                    self.con.execute(
                        "UPDATE sprint_wake_outbox SET quiet_since=? WHERE wake_id=?",
                        (now, candidate["wake_id"]),
                    )
                    if self.force_new_quiet_seconds > 0:
                        continue
                elif (
                    now_value - _parse_stamp(str(quiet_since))
                ).total_seconds() < self.force_new_quiet_seconds:
                    continue
                row = self.con.execute(
                    "SELECT * FROM sprint_wake_outbox WHERE wake_id=?",
                    (candidate["wake_id"],),
                ).fetchone()
                break
            if row is None:
                return None
            if row["state"] == "pending":
                result = self.con.execute(
                    "UPDATE sprint_wake_outbox SET state='delivering',claim_owner=?,"
                    "claimed_at=?,lease_expires_at=? "
                    "WHERE wake_id=? AND state='pending'",
                    (owner, now, expires, row["wake_id"]),
                )
            else:
                result = self.con.execute(
                    "UPDATE sprint_wake_outbox SET claim_owner=?,claimed_at=?,"
                    "lease_expires_at=? WHERE wake_id=? AND state='delivering' "
                    "AND lease_expires_at<=?",
                    (owner, now, expires, row["wake_id"], now),
                )
            if result.rowcount != 1:
                return None

            messages = self.con.execute(
                "SELECT m.message_id,m.sprint_id,m.to_participant_id,"
                "CASE WHEN m.declared_type='re-enter' AND EXISTS ("
                "SELECT 1 FROM sprints coordinate_sprint "
                "WHERE coordinate_sprint.lifecycle='armed' "
                "AND coordinate_sprint.coordinate_mode=1 "
                "AND coordinate_sprint.originating_planner_shell_id="
                "m.receiver_shell_id) "
                "THEN 'new' ELSE m.declared_type END AS declared_type,"
                "m.body,s.lifecycle,p.role,"
                "m.idempotency_key GLOB ? AS run_outcome,"
                "EXISTS (SELECT 1 FROM sprint_wake_messages own "
                "WHERE own.message_id=m.message_id AND own.wake_id=?) AS own "
                "FROM wake_message m LEFT JOIN sprints s "
                "ON s.sprint_id=m.sprint_id LEFT JOIN sprint_participants p "
                "ON p.sprint_id=m.sprint_id "
                "AND p.participant_id=m.to_participant_id "
                "WHERE m.receiver_shell_id=? AND m.delivered_at IS NULL "
                "ORDER BY m.message_id",
                (RUN_OUTCOME_KEY_GLOB, row["wake_id"], row["receiver_shell_id"]),
            ).fetchall()
            # A reclaimed wake whose engine facts an earlier attempt already
            # bound to a turn keeps its committed membership when later
            # arrivals would change its route: they stay on their own wake,
            # so this wake keeps the route that earlier attempt used, however
            # often it crashes between claim and finalization.
            own = [message for message in messages if message["own"]]
            if _route_identity(own) != _route_identity(messages) and (
                self._bound_to_prior_turn(
                    [
                        int(message["message_id"])
                        for message in own
                        if message["sprint_id"] is None
                    ]
                )
            ):
                messages = own
            if not messages:
                raise SprintInvariantError("claimed wake has no undelivered messages")
            route = next(
                (
                    message
                    for message in messages
                    if message["sprint_id"] is not None
                    and message["lifecycle"] == "armed"
                ),
                None,
            )
            if route is None:
                route = next(
                    (message for message in messages if message["sprint_id"] is None),
                    None,
                )
            if route is None:
                raise SprintInvariantError(
                    "claimed wake has no message-scoped routing identity"
                )
            route_sprint_id = (
                int(route["sprint_id"]) if route["sprint_id"] is not None else None
            )
            route_participant_id = (
                int(route["to_participant_id"])
                if route["to_participant_id"] is not None
                else None
            )
            route_role = str(route["role"]) if route["role"] is not None else None
            if route_sprint_id is not None and (
                route_participant_id is None or route_role is None
            ):
                raise SprintInvariantError(
                    "Sprint wake message has no participant routing identity"
                )
            if route_sprint_id is None:
                # A shell route carries engine-wide facts only. Backlog of a
                # paused Sprint is held on a pending wake, which becomes
                # claimable again when that Sprint resumes, instead of riding
                # into a shell chat while its Sprint is paused.
                held = [
                    int(message["message_id"])
                    for message in messages
                    if message["sprint_id"] is not None
                    and message["lifecycle"] == "paused"
                ]
                if held:
                    self._hold_on_pending_wake(row, held, "paused-hold")
                    messages = [
                        message
                        for message in messages
                        if int(message["message_id"]) not in held
                    ]
            self.con.execute(
                "UPDATE sprint_wake_outbox SET sprint_id=?,participant_id=? "
                "WHERE wake_id=? AND state='delivering' AND claim_owner=?",
                (
                    route_sprint_id,
                    route_participant_id,
                    row["wake_id"],
                    owner,
                ),
            )
            # On a shell route an engine receipt (open or settled) names the
            # turn that owns a fact: only facts no turn owns yet are enqueued
            # again. A Sprint route keeps its own turn identities and prompts,
            # re-enqueued idempotently under the same keys.
            bound = (
                self._bound_to_prior_turn(
                    [int(m["message_id"]) for m in messages if m["sprint_id"] is None]
                )
                if route_sprint_id is None
                else set()
            )
            sendable = [
                message for message in messages
                if int(message["message_id"]) not in bound
            ]
            message_ids = tuple(int(message["message_id"]) for message in messages)
            turns: list[list[sqlite3.Row]] = []
            for message in sendable:
                if turns and message["run_outcome"] and turns[-1][-1]["run_outcome"]:
                    turns[-1].append(message)
                else:
                    turns.append([message])
            marks = ",".join("?" for _ in message_ids)
            self.con.execute(
                "UPDATE sprint_wake_messages SET wake_id=? "
                "WHERE message_id IN (" + marks + ")",
                (row["wake_id"], *message_ids),
            )
            self.con.execute(
                "UPDATE sprint_wake_outbox SET state='cancelled',claim_owner=NULL,"
                "claimed_at=NULL,lease_expires_at=NULL,quiet_since=NULL "
                "WHERE receiver_shell_id=? AND state='pending' AND wake_id<>? "
                "AND NOT EXISTS (SELECT 1 FROM sprint_wake_messages joined "
                "WHERE joined.wake_id=sprint_wake_outbox.wake_id)",
                (row["receiver_shell_id"], row["wake_id"]),
            )
            return WakeLease(
                wake_id=int(row["wake_id"]),
                sprint_id=route_sprint_id,
                participant_id=route_participant_id,
                participant_role=route_role,
                receiver_shell_id=int(row["receiver_shell_id"]),
                message_ids=message_ids,
                declared_types=tuple(
                    str(message["declared_type"]) for message in sendable
                ),
                prompts=tuple(
                    self._delivery_prompt(
                        route_sprint_id,
                        route_role,
                        turn,
                        self._run_results_summary(turn),
                    )
                    for turn in turns
                ),
                turn_message_ids=tuple(
                    tuple(int(message["message_id"]) for message in turn)
                    for turn in turns
                ),
                idempotency_key=str(row["idempotency_key"]),
                attempt_number=int(row["attempt_count"]) + 1,
                claim_owner=owner,
                bound_message_ids=tuple(sorted(bound)),
            )

    def _move_unbound_to_fresh_wake(self, lease: WakeLease) -> None:
        with db_driver.write_transaction(self.con, "wake.recovered.move_unbound"):
            row = self.con.execute(
                "SELECT wake_id,receiver_shell_id,state,claim_owner "
                "FROM sprint_wake_outbox WHERE wake_id=?",
                (lease.wake_id,),
            ).fetchone()
            if (
                row is None
                or row["state"] != "delivering"
                or row["claim_owner"] != lease.claim_owner
            ):
                raise SprintInvariantError("wake lease is no longer deliverable")
            self._hold_on_pending_wake(
                row,
                [i for i in lease.message_ids if i not in lease.bound_message_ids],
                "after-bound",
            )

    def _bound_to_prior_turn(self, engine_ids: list[int]) -> set[int]:
        """Engine-wide facts a queued turn already owns.

        The receipt is bound in the transaction that queued the turn and moves
        only to a newer busy retry, so it names the owner whether that turn is
        pending, running, consumed or blocked. Such a fact is never enqueued
        again: the owner turn and reconciliation account for it.
        """
        if not engine_ids:
            return set()
        marks = ",".join("?" for _ in engine_ids)
        return {
            int(row[0])
            for row in self.con.execute(
                "SELECT message_id FROM engine_wake_receipts WHERE "
                "conversation_message_id IS NOT NULL AND message_id IN (" + marks + ")",
                engine_ids,
            )
        }

    def _hold_on_pending_wake(
        self, lease_row: sqlite3.Row, held: list[int], purpose: str
    ) -> None:
        """Move messages off a claimed wake onto a pending one.

        Inside the claim transaction: the messages join the receiver's other
        pending wake, or a new pending wake keyed by the claimed one. Paused
        Sprint backlog held this way is not claimable until its Sprint
        resumes; other messages are claimable on the next claim.
        """
        receiver = int(lease_row["receiver_shell_id"])
        pending = self.con.execute(
            "SELECT wake_id FROM sprint_wake_outbox WHERE receiver_shell_id=? "
            "AND state='pending' AND wake_id<>? ORDER BY wake_id LIMIT 1",
            (receiver, lease_row["wake_id"]),
        ).fetchone()
        if pending is not None:
            target = int(pending["wake_id"])
        else:
            key = f"{purpose}:{int(lease_row['wake_id'])}"
            existing = self.con.execute(
                "SELECT wake_id,state FROM sprint_wake_outbox WHERE idempotency_key=?",
                (key,),
            ).fetchone()
            if existing is not None:
                # A reclaim of the same wake: its earlier hold was consumed
                # already, so key this one by the newest held message.
                key = f"{key}:{max(held)}"
            target = int(
                self.con.execute(
                    "INSERT INTO sprint_wake_outbox (receiver_shell_id,idempotency_key) "
                    "VALUES (?,?)",
                    (receiver, key),
                ).lastrowid
            )
        marks = ",".join("?" for _ in held)
        self.con.execute(
            "UPDATE sprint_wake_messages SET wake_id=? WHERE message_id IN (" + marks + ")",
            (target, *held),
        )

    def _run_results_summary(self, turn: list[sqlite3.Row]) -> str | None:
        """A header for a turn of several run outcomes: totals first.

        Built only from the runs' immutable terminal facts, and a receipt only
        for done or failed runs (attached before their terminal result), so a
        reclaimed wake renders the same prompt under the same turn keys. Each
        run's own message still follows in full, as consumption proof needs.
        """
        if len(turn) < 2 or not all(message["run_outcome"] for message in turn):
            return None
        ids = [int(message["message_id"]) for message in turn]
        rows = self.con.execute(
            "SELECT run_id,kind,label,state,exit_code,receipt_json FROM runs "
            "WHERE message_id IN (" + ",".join("?" for _ in ids) + ") "
            "ORDER BY message_id",
            ids,
        ).fetchall()
        if len(rows) != len(ids):
            return None
        counts = [
            f"{sum(row['state'] == state for row in rows)} {state}"
            for state in _RUN_STATES
            if any(row["state"] == state for row in rows)
        ]
        open_runs = [
            f"run {row['run_id']} {row['state']}" for row in rows if row["state"] != "done"
        ]
        lines = [
            f"Run results: {len(rows)} ({', '.join(counts)}). "
            + (f"Not done: {', '.join(open_runs)}." if open_runs else "All done.")
        ]
        for row in rows:
            exit_code = "unknown" if row["exit_code"] is None else row["exit_code"]
            line = (
                f"- Run {row['run_id']} ({row['kind']}: {row['label']}) "
                f"{row['state']}; exit={exit_code}"
            )
            if row["kind"] == "devkit" and row["state"] in {"done", "failed"}:
                line += "; " + self._receipt_proof(row["receipt_json"])
            lines.append(line + ".")
        lines.append(
            "Each run's own message follows. Use `sc job status <id>` or "
            "`sc job tail <id>` only for the runs whose detail you need."
        )
        return "\n".join(lines)

    @staticmethod
    def _receipt_proof(receipt_json: str | None) -> str:
        if not receipt_json:
            return "no receipt"
        receipt = json.loads(receipt_json)
        proof = (
            f"receipt: {receipt.get('hook', '?')} exit {receipt.get('exit_status')}"
            f" in {float(receipt.get('duration_s', 0)):.1f}s"
        )
        summary = receipt.get("summary")
        if isinstance(summary, dict):
            proof += ", pytest " + ", ".join(
                f"{summary.get(key)} {key}"
                for key in ("passed", "failed", "errors", "skipped")
            )
        return proof

    @staticmethod
    def _delivery_prompt(
        sprint_id: int | None,
        role: str | None,
        messages: list[sqlite3.Row],
        summary: str | None = None,
    ) -> str:
        if sprint_id is not None and role is not None:
            lead = wake_prompt(int(sprint_id), str(role))
        else:
            lead = "Wake-message delivery. Act on every message below."
        if summary:
            lead += "\n\n" + summary
        rendered = []
        for message in messages:
            declared = str(message["declared_type"]).title()
            rendered.append(
                f"## wake_message #{int(message['message_id'])} "
                f"(declared {declared})\n\n{message['body']}"
            )
        return lead + "\n\n" + "\n\n".join(rendered)

    def _resolve_conversation(self, lease: WakeLease) -> str:
        active = active_chat_registry.get(self.con, lease.receiver_shell_id)
        wants_force_new = "force-new" in lease.declared_types
        if active is not None and self._active_belongs_to_wake(
            active, lease.wake_id
        ):
            return active.chat_id
        if active is not None and active_chat_registry.has_live_process(active):
            if wants_force_new:
                raise ForceNewDeferred("a live chat appeared after force-new claim")
            return active.chat_id
        wants_new = wants_force_new or "new" in lease.declared_types
        if active is not None and not wants_new:
            return active.chat_id

        shell_route = None
        sprint_route = None
        if lease.sprint_id is None or lease.participant_id is None:
            shell_route = sprint_participant_chats.prepare_shell_wake_conversation(
                self.con, lease.receiver_shell_id
            )
        else:
            sprint_route = sprint_participant_chats.prepare_wake_conversation(
                self.con,
                sprint_id=lease.sprint_id,
                participant_id=lease.participant_id,
            )

        if wants_force_new:
            current = active_chat_registry.get(self.con, lease.receiver_shell_id)
            if current is not None and self._active_belongs_to_wake(
                current, lease.wake_id
            ):
                return current.chat_id
            if current is not None and active_chat_registry.has_live_process(current):
                raise ForceNewDeferred(
                    "a live chat appeared before force-new rotation"
                )
            if current is not None and (
                active is None or active.chat_id != current.chat_id
            ):
                raise ForceNewDeferred(
                    "the active chat changed before force-new rotation"
                )
            active = current

        closed_id = None
        if active is not None:
            try:
                with db_driver.write_transaction(self.con, "wake.route.close_active"):
                    closed = active_chat_registry.close_for_wake(
                        self.con,
                        lease.receiver_shell_id,
                        expected_chat_id=(active.chat_id if wants_force_new else None),
                    )
                    if closed is not None:
                        closed_id = closed.chat_id
                        sprint_participant_chats._append_event(
                            self.con,
                            closed.chat_id,
                            "conversation.closed",
                            {
                                "reason": (
                                    "force-new wake delivery"
                                    if wants_force_new
                                    else "New wake_message delivery"
                                ),
                                "state": "closed",
                                "wake_id": lease.wake_id,
                            },
                        )
            except active_chat_registry.ActiveChatBusy:
                if wants_force_new:
                    raise ForceNewDeferred(
                        "the active chat changed at force-new close"
                    )
                raced = active_chat_registry.get(self.con, lease.receiver_shell_id)
                if raced is not None:
                    return raced.chat_id
                raise
        if closed_id is not None:
            conversation_events.notify(closed_id)
        try:
            with db_driver.write_transaction(self.con, "wake.route.create"):
                if shell_route is not None:
                    return sprint_participant_chats.create_shell_wake_conversation(
                        self.con,
                        wake_id=lease.wake_id,
                        route=shell_route,
                    )
                if sprint_route is None:
                    raise SprintInvariantError("Sprint wake route was not prepared")
                return sprint_participant_chats.create_prepared_wake_conversation(
                    self.con,
                    wake_id=lease.wake_id,
                    route=sprint_route,
                )
        except sprint_participant_chats.WakeConversationBusy:
            if wants_force_new:
                raise ForceNewDeferred(
                    "another chat won the force-new creation boundary"
                )
            raced = active_chat_registry.get(self.con, lease.receiver_shell_id)
            if raced is not None:
                return raced.chat_id
            raise

    def _defer_force_new(self, lease: WakeLease) -> None:
        with db_driver.write_transaction(self.con, "wake.force_new.defer"):
            row = self.con.execute(
                "SELECT state,claim_owner FROM sprint_wake_outbox WHERE wake_id=?",
                (lease.wake_id,),
            ).fetchone()
            if (
                row is None
                or row["state"] != "delivering"
                or row["claim_owner"] != lease.claim_owner
            ):
                raise SprintInvariantError("force-new wake lease is not owned")
            followups = self.con.execute(
                "SELECT wake_id FROM sprint_wake_outbox "
                "WHERE receiver_shell_id=? AND state='pending' AND wake_id<>? "
                "ORDER BY wake_id",
                (lease.receiver_shell_id, lease.wake_id),
            ).fetchall()
            for followup in followups:
                self.con.execute(
                    "UPDATE sprint_wake_messages SET wake_id=? WHERE wake_id=?",
                    (lease.wake_id, followup["wake_id"]),
                )
                self.con.execute(
                    "UPDATE sprint_wake_outbox SET state='cancelled',"
                    "claim_owner=NULL,claimed_at=NULL,lease_expires_at=NULL,"
                    "quiet_since=NULL WHERE wake_id=? AND state='pending'",
                    (followup["wake_id"],),
                )
            changed = self.con.execute(
                "UPDATE sprint_wake_outbox SET state='pending',claim_owner=NULL,"
                "claimed_at=NULL,lease_expires_at=NULL,quiet_since=NULL "
                "WHERE wake_id=? AND state='delivering' AND claim_owner=?",
                (lease.wake_id, lease.claim_owner),
            ).rowcount
            if changed != 1:
                raise SprintInvariantError("force-new wake deferral lost its lease")

    def _route_cli_recipient(self, lease: WakeLease) -> DeliveryOutcome | None:
        """Settle an engine-wide wake for a CLI recipient through its inbox.

        Decision #424: no browser chat is opened, re-entered or queued, so no
        harness process starts in the recipient's worktree. The engine-wide
        facts are handed to the inbox once and nothing retries or boots a
        browser turn later. An armed Sprint route keeps Sprint delivery.
        Scoped backlog of a paused Sprint riding in the same wake stays
        undelivered on a pending wake, which becomes claimable on resume.
        """
        if lease.sprint_id is not None:
            return None
        marks = ",".join("?" for _ in lease.message_ids)
        rows = self.con.execute(
            "SELECT message_id,sprint_id FROM wake_message "
            "WHERE message_id IN (" + marks + ") ORDER BY message_id",
            lease.message_ids,
        ).fetchall()
        engine_ids = [int(r["message_id"]) for r in rows if r["sprint_id"] is None]
        scoped_ids = [int(r["message_id"]) for r in rows if r["sprint_id"] is not None]
        if not engine_ids:
            return None
        seat = wake_seat.cli_seat(
            self.con, lease.receiver_shell_id, process_seats=self.process_seats
        )
        if seat is None:
            return None
        with db_driver.write_transaction(self.con, "wake.cli_inbox"):
            row = self.con.execute(
                "SELECT state,claim_owner,attempt_count FROM sprint_wake_outbox "
                "WHERE wake_id=?",
                (lease.wake_id,),
            ).fetchone()
            if (
                row is None
                or row["state"] != "delivering"
                or row["claim_owner"] != lease.claim_owner
            ):
                raise SprintInvariantError("wake lease is no longer deliverable")
            preserved, touched = self._settle_prior_attempt(engine_ids)
            inbox_ids = wake_seat.divert_to_inbox_in_transaction(
                self.con, [i for i in engine_ids if i not in preserved], seat
            )
            # The chat this wake opened, possibly before its worker stopped.
            touched.update(
                str(chat[0])
                for chat in self.con.execute(
                    "SELECT conversation_id FROM conversations WHERE shell_id=? "
                    "AND creation_idempotency_key=?",
                    (
                        lease.receiver_shell_id,
                        f"shell:{lease.receiver_shell_id}:wake:{lease.wake_id}",
                    ),
                )
            )
            for chat_id in touched:
                wake_seat.release_unused_wake_chat_in_transaction(self.con, chat_id)
            note = (
                f"{wake_seat.INBOX_NOTE} ({seat} seat): shell_messages "
                + ",".join(f"#{i}" for i in inbox_ids)
            )
            keeper = lease.wake_id
            if scoped_ids:
                followup = self.con.execute(
                    "SELECT wake_id FROM sprint_wake_outbox WHERE receiver_shell_id=? "
                    "AND state='pending' AND wake_id<>? ORDER BY wake_id LIMIT 1",
                    (lease.receiver_shell_id, lease.wake_id),
                ).fetchone()
                if followup is not None:
                    keeper = int(followup["wake_id"])
                    self.con.execute(
                        "UPDATE sprint_wake_messages SET wake_id=? WHERE message_id IN ("
                        + ",".join("?" for _ in scoped_ids) + ")",
                        (keeper, *scoped_ids),
                    )
            if keeper == lease.wake_id and scoped_ids:
                # The paused backlog keeps this wake, pending for resume.
                self.con.execute(
                    "UPDATE sprint_wake_outbox SET state='pending',claim_owner=NULL,"
                    "claimed_at=NULL,lease_expires_at=NULL,quiet_since=NULL,"
                    "last_error=? WHERE wake_id=?",
                    (note, lease.wake_id),
                )
            elif preserved:
                preserved_turn = max(preserved.values())
                # A prior attempt already handed part of this wake to the
                # browser; that delivery stands and is not replayed.
                attempt = int(row["attempt_count"]) + 1
                self.con.execute(
                    "INSERT INTO sprint_wake_attempts "
                    "(wake_id,attempt_number,target_conversation_id,native_run_ref,"
                    "outcome) VALUES (?,?,?,?,'delivered')",
                    (
                        lease.wake_id,
                        attempt,
                        preserved_turn[1],
                        f"conversation-message:{preserved_turn[0]}",
                    ),
                )
                self.con.execute(
                    "UPDATE sprint_wake_outbox SET state='delivered',attempt_count=?,"
                    "delivered_at=datetime('now'),claim_owner=NULL,claimed_at=NULL,"
                    "lease_expires_at=NULL,last_error=NULL,quiet_since=NULL "
                    "WHERE wake_id=?",
                    (attempt, lease.wake_id),
                )
            else:
                self.con.execute(
                    "UPDATE sprint_wake_outbox SET state='cancelled',claim_owner=NULL,"
                    "claimed_at=NULL,lease_expires_at=NULL,quiet_since=NULL,"
                    "last_error=? WHERE wake_id=?",
                    (note, lease.wake_id),
                )
        for chat_id in sorted(touched):
            conversation_events.notify(chat_id)
        return DeliveryOutcome(lease.wake_id, "inbox", int(row["attempt_count"]))

    def _settle_prior_attempt(
        self, engine_ids: list[int]
    ) -> tuple[dict[int, tuple[int, str]], set[str]]:
        """Account for browser turns an expired lease of this wake enqueued.

        A worker can stop after creating the chat or after queueing a turn,
        without completing the lease. Each queued turn holds the receipts of
        exactly the facts it carries, bound when it was queued. A turn no
        broker has claimed is withdrawn so its facts go to the inbox; a turn
        already claimed or run is preserved (no replay), its open receipts
        left for reconciliation and its settled ones (consumed or blocked)
        as they are; either way its facts are delivered. Returns the preserved wake message ids, mapped to
        their (conversation turn, chat), and the chats touched.
        """
        marks = ",".join("?" for _ in engine_ids)
        turns = self.con.execute(
            "SELECT e.conversation_message_id,cm.conversation_id,"
            "MAX(e.settled_at IS NULL) AS open "
            "FROM engine_wake_receipts e JOIN conversation_messages cm "
            "ON cm.message_id=e.conversation_message_id "
            "WHERE e.message_id IN (" + marks + ") "
            "GROUP BY e.conversation_message_id ORDER BY e.conversation_message_id",
            engine_ids,
        ).fetchall()
        preserved: dict[int, tuple[int, str]] = {}
        touched: set[str] = set()
        for turn in turns:
            turn_id = int(turn["conversation_message_id"])
            chat = str(turn["conversation_id"])
            touched.add(chat)
            # Only a turn still holding an open receipt can be undispatched;
            # one whose receipts are settled was consumed or blocked already.
            if turn["open"] and wake_seat.withdraw_engine_turn_in_transaction(
                self.con, turn_id
            ):
                continue
            for found in self.con.execute(
                "SELECT message_id FROM engine_wake_receipts "
                "WHERE conversation_message_id=? AND message_id IN (" + marks + ")",
                (turn_id, *engine_ids),
            ):
                preserved[int(found[0])] = (turn_id, chat)
        if preserved:
            held = ",".join("?" for _ in preserved)
            self.con.execute(
                "UPDATE wake_message SET delivered_at=COALESCE(delivered_at,"
                "datetime('now')) WHERE message_id IN (" + held + ")",
                tuple(preserved),
            )
        return preserved, touched

    def deliver_once(
        self,
        owner: str,
        deliver: Callable[[str, str, str], str | None],
    ) -> DeliveryOutcome | None:
        lease = self.claim_next(owner)
        if lease is None:
            return None
        inboxed = self._route_cli_recipient(lease)
        if inboxed is not None:
            return inboxed
        if lease.prompts and lease.bound_message_ids:
            # A recovered lease whose earlier turns own some facts settles
            # just those; the unbound ones move to a fresh wake of their own,
            # never sent under this wake's turn keys.
            self._move_unbound_to_fresh_wake(lease)
            lease = dataclasses.replace(
                lease,
                message_ids=lease.bound_message_ids,
                prompts=(),
                turn_message_ids=(),
            )
        target_conversation_id = None
        native_run_ref = None
        try:
            # A recovered lease whose facts prior turns already own has
            # nothing to send and opens no chat.
            if lease.prompts:
                target_conversation_id = self._resolve_conversation(lease)
            # The last turn carries the wake's own key so turn evidence and
            # health, which resolve the wake by that key and its run ref,
            # track the final queued turn.
            last = len(lease.prompts) - 1
            binds = _binds_membership(deliver)
            for index, (turn_ids, prompt) in enumerate(
                zip(lease.turn_message_ids, lease.prompts, strict=True)
            ):
                key = (
                    lease.idempotency_key
                    if index == last
                    else f"{lease.idempotency_key}:message:{turn_ids[0]}"
                )
                # The engine's own enqueue binds the turn's exact facts to it
                # in the transaction that queues it.
                native_run_ref = (
                    deliver(target_conversation_id, prompt, key,
                            wake_message_ids=turn_ids)
                    if binds
                    else deliver(target_conversation_id, prompt, key)
                )
                import run_wakes
                for message_id in turn_ids:
                    run_wakes.record_enqueue(self.con, message_id, native_run_ref)
        except ForceNewDeferred:
            self._defer_force_new(lease)
            return DeliveryOutcome(
                lease.wake_id,
                "pending",
                lease.attempt_number - 1,
            )
        except Exception as exc:  # external delivery faults become durable evidence
            if lease.sprint_id is None and self.con.execute(
                'SELECT 1 FROM runs r JOIN sprint_wake_messages wm USING(message_id) '
                'WHERE wm.wake_id=? LIMIT 1', (lease.wake_id,)
            ).fetchone():
                import run_wakes
                attempt, state = run_wakes.record_transport_failure(self.con, lease, exc, self.now())
                return DeliveryOutcome(lease.wake_id, state, attempt)
            attempt = self.lifecycle.record_wake_failure(
                lease.wake_id,
                str(exc) or exc.__class__.__name__,
                target_conversation_id=target_conversation_id,
                expected_claim_owner=owner,
            )
            state = "failed" if attempt == 3 else "pending"
            return DeliveryOutcome(lease.wake_id, state, attempt)

        with db_driver.write_transaction(self.con, "sprint.wake.delivered"):
            row = self.con.execute(
                "SELECT state,claim_owner,attempt_count FROM sprint_wake_outbox "
                "WHERE wake_id=?",
                (lease.wake_id,),
            ).fetchone()
            if row is None or row["state"] != "delivering":
                raise SprintInvariantError("wake lease is no longer deliverable")
            if row["claim_owner"] != owner:
                raise SprintInvariantError("wake lease is owned by another worker")
            attempt = int(row["attempt_count"]) + 1
            self.con.execute(
                "INSERT INTO sprint_wake_attempts "
                "(wake_id,attempt_number,target_conversation_id,native_run_ref,"
                "outcome) VALUES (?,?,?,?,'delivered')",
                (
                    lease.wake_id,
                    attempt,
                    target_conversation_id,
                    native_run_ref,
                ),
            )
            marks = ",".join("?" for _ in lease.message_ids)
            self.con.execute(
                "UPDATE wake_message SET delivered_at=COALESCE(delivered_at,"
                "datetime('now')) WHERE message_id IN (" + marks + ")",
                lease.message_ids,
            )
            self.con.execute(
                "UPDATE sprint_wake_outbox SET state='delivered',attempt_count=?,"
                "delivered_at=datetime('now'),claim_owner=NULL,claimed_at=NULL,"
                "lease_expires_at=NULL,last_error=NULL,quiet_since=NULL "
                "WHERE wake_id=?",
                (attempt, lease.wake_id),
            )
        return DeliveryOutcome(lease.wake_id, "delivered", attempt)
