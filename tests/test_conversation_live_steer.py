#!/usr/bin/env python3
"""Decision #496: live steering of a running Codex browser turn.

Every test drives the real broker, the real ``CodexAdapter`` and the real
schema against ``FakeAppServer``, a deterministic in-process stand-in for the
``codex app-server`` JSON-RPC surface. Nothing here starts a harness, reaches
a network or reads an instance database.
"""

from __future__ import annotations

import copy
import json
import os
import queue
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / ".super-coder"
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ENGINE / "api"))
sys.path.insert(0, str(ENGINE / "scripts"))

import conversation_broker  # noqa: E402
import db_driver  # noqa: E402
import run_wakes  # noqa: E402
from conversation_adapters import (  # noqa: E402
    AdapterError,
    ClaudeAdapter,
    CodexAdapter,
    KimiAdapter,
    NativeTurn,
    OpenCodeAdapter,
)
from conversation_adapters.base import (  # noqa: E402
    STEER_DECLINED,
    STEER_DELIVERED,
    STEER_UNCERTAIN,
)
from test_conversation_broker import ConversationBrokerCase, FakeAdapter  # noqa: E402

_STOP = object()


def _user_item(text: str) -> dict[str, Any]:
    return {"type": "userMessage", "content": [{"type": "text", "text": text}]}


class FakeAppServer:
    """The ``codex app-server`` requests the adapter sends, answered in order.

    ``steer_mode`` picks the answer to ``turn/steer``:
      accept        add the input to the active turn, answer its id
      reject        error response (Codex refused; nothing added)
      unsupported   JSON-RPC method-not-found error
      lost_after    input added, then the answer is lost (timeout)
      lost_before   input not added, and the answer is lost (timeout)
      wrong_turn    input added, answer names another turn
    A ``turn/steer`` whose ``expectedTurnId`` is not the active turn is
    refused whatever the mode, as Codex does.
    """

    def __init__(self, worktree: Path, steer_mode: str = "accept") -> None:
        self.worktree = str(worktree.resolve())
        self.steer_mode = steer_mode
        self.lock = threading.Lock()
        self.events: queue.Queue[Any] = queue.Queue()
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.thread_id = "thread-1"
        self.turns: dict[str, dict[str, Any]] = {}
        self.active: str | None = None
        self.turn_number = 0
        self.read_fails = False
        self.interrupt_completes = True
        self.started = threading.Event()

    # ── RpcTransport ──────────────────────────────────────────────────────
    def _refuse(self, method: str, code: int, message: str) -> AdapterError:
        error = AdapterError(
            "HARNESS_PROTOCOL_ERROR",
            f"Codex {method} failed: {{'code': {code}, 'message': '{message}'}}",
        )
        error.rpc_error = {"code": code, "message": message}
        return error

    def request(self, method: str, params: Mapping[str, Any]) -> Any:
        with self.lock:
            self.requests.append((method, copy.deepcopy(dict(params))))
        if method == "thread/start":
            return {"thread": {"id": self.thread_id, "cwd": params["cwd"]}}
        if method == "thread/resume":
            return {"thread": {"id": params["threadId"], "cwd": params["cwd"]}}
        if method == "turn/start":
            with self.lock:
                self.turn_number += 1
                turn_id = f"turn-{self.turn_number}"
                self.turns[turn_id] = {
                    "id": turn_id,
                    "status": "inProgress",
                    "items": [_user_item(params["input"][0]["text"])],
                }
                self.active = turn_id
            self.emit("turn/started", {"turn": {"id": turn_id, "status": "inProgress"}})
            self.emit(
                "item/agentMessage/delta",
                {"turnId": turn_id, "delta": f"before-{self.turn_number} "},
            )
            self.started.set()
            return {"turn": {"id": turn_id, "status": "inProgress"}}
        if method == "turn/steer":
            mode = self.steer_mode
            if mode == "unsupported":
                raise self._refuse(method, -32601, "method not found")
            if mode == "reject":
                raise self._refuse(method, -32600, "turn cannot be steered")
            with self.lock:
                active = self.active
                if (
                    active is None
                    or params.get("expectedTurnId") != active
                    or params.get("threadId") != self.thread_id
                ):
                    raise self._refuse(method, -32600, "no active turn matches")
                if mode != "lost_before":
                    self.turns[active]["items"].append(
                        _user_item(params["input"][0]["text"])
                    )
            if mode in {"lost_after", "lost_before"}:
                raise AdapterError(
                    "HARNESS_TIMEOUT",
                    "Codex request timed out: turn/steer",
                    retryable=True,
                )
            if mode == "wrong_turn":
                return {"turnId": "turn-elsewhere"}
            self.emit(
                "item/agentMessage/delta",
                {"turnId": active, "delta": "after-steer "},
            )
            return {"turnId": active}
        if method == "turn/interrupt":
            if self.interrupt_completes:
                self.finish("interrupted")
            return {}
        if method == "thread/read":
            if self.read_fails:
                raise AdapterError("HARNESS_UNAVAILABLE", "read failed", retryable=True)
            with self.lock:
                turns = copy.deepcopy(list(self.turns.values()))
            return {
                "thread": {"id": params["threadId"], "cwd": self.worktree, "turns": turns}
            }
        raise AssertionError(f"unexpected Codex request: {method}")

    def notify(self, method: str, params: Mapping[str, Any]) -> None:
        pass

    def notifications(self):
        while True:
            item = self.events.get()
            if item is _STOP:
                self.events.put(_STOP)
                return
            yield item

    def close(self) -> None:
        pass

    # ── test controls ─────────────────────────────────────────────────────
    def emit(self, method: str, params: dict[str, Any]) -> None:
        self.events.put({"method": method, "params": {"threadId": self.thread_id, **params}})

    def finish(self, status: str = "completed", *, silently: bool = False) -> str:
        with self.lock:
            turn_id = self.active
            assert turn_id is not None
            self.active = None
            self.turns[turn_id]["status"] = status
        if not silently:
            self.emit("turn/completed", {"turn": {"id": turn_id, "status": status}})
        return turn_id

    def announce_end(self, turn_id: str, status: str = "completed") -> None:
        self.emit("turn/completed", {"turn": {"id": turn_id, "status": status}})

    def shutdown(self) -> None:
        self.events.put(_STOP)

    def calls(self, method: str) -> list[dict[str, Any]]:
        with self.lock:
            return [params for name, params in self.requests if name == method]


def wait_for(predicate, timeout: float = 5.0, message: str = "condition") -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for {message}")


class LiveSteerCase(ConversationBrokerCase):
    steer_mode = "accept"

    def setUp(self) -> None:
        super().setUp()
        self.server = FakeAppServer(self.worktree, self.steer_mode)
        self.seats: list[str | None] = []

    def tearDown(self) -> None:
        self.server.shutdown()
        super().tearDown()

    def codex(self, _harness: str) -> CodexAdapter:
        return CodexAdapter(rpc=self.server)

    def start(self, **kwargs) -> conversation_broker.ConversationBroker:
        kwargs.setdefault("seat_probe", lambda _shortname: list(self.seats))
        return self.start_broker(self.codex, **kwargs)

    def prompt(
        self,
        conversation_id: str,
        body: str,
        *,
        sender_kind: str = "user",
        sender_ref: str = "1",
    ) -> int:
        self.serial += 1
        key = f"prompt-{self.serial}"
        con = self.connect()
        message_id = con.execute(
            "INSERT INTO conversation_messages "
            "(conversation_id,sender_kind,sender_ref,message_kind,body,"
            "idempotency_key,request_hash,state) "
            "VALUES (?,?,?,'prompt',?,?,?,'queued')",
            (conversation_id, sender_kind, sender_ref, body, key, f"hash-{key}"),
        ).lastrowid
        con.execute(
            "INSERT INTO conversation_outbox (conversation_id,message_id) VALUES (?,?)",
            (conversation_id, message_id),
        )
        sequence = con.execute(
            "SELECT COALESCE(MAX(sequence),0)+1 FROM conversation_events "
            "WHERE conversation_id=?",
            (conversation_id,),
        ).fetchone()[0]
        con.execute(
            "INSERT INTO conversation_events "
            "(conversation_id,sequence,event_type,payload,message_id) "
            "VALUES (?,?,'message.accepted',?,?)",
            (
                conversation_id,
                sequence,
                json.dumps({"message_id": message_id, "queue_state": "queued"}),
                message_id,
            ),
        )
        con.execute(
            "UPDATE conversations SET state=CASE WHEN state IN ('queued','running') "
            "THEN state ELSE 'queued' END WHERE conversation_id=?",
            (conversation_id,),
        )
        con.commit()
        con.close()
        return int(message_id)

    def job_wake(self, conversation_id: str, *, result: bool = True) -> tuple[int, int]:
        """A finished job's wake (``result``) or a PR event notice, queued as
        the engine queues it: returns (wake fact id, conversation message id)."""
        import sprint_runtime

        self.serial += 1
        con = self.connect()
        if result:
            body = f"Job run finished: exit 0 (job {self.serial})."
            wake_id = con.execute(
                "INSERT INTO wake_message (receiver_shell_id,message_kind,body,"
                "declared_type,idempotency_key) VALUES (1,'result',?,'re-enter',?)",
                (body, f"run-{self.serial}-terminal"),
            ).lastrowid
            con.execute(
                "INSERT INTO runs (owner_shell_id,registration_key,kind,label,argv,"
                "cwd,evidence_path,state,wake_state,message_id) "
                "VALUES (1,?,'job','job','[]','/tmp','/tmp/e','done','pending',?)",
                (f"job-{self.serial}", wake_id),
            )
        else:
            body = (
                "GitHub PR event: repository=o/r, number=7, head_sha=abc, "
                "event=red. Investigate."
            )
            wake_id = con.execute(
                "INSERT INTO wake_message (receiver_shell_id,message_kind,body,"
                "declared_type,idempotency_key) "
                "VALUES (1,'notification',?,'re-enter',?)",
                (body, f"pr-transition:{self.serial}:shell:1"),
            ).lastrowid
        con.commit()
        con.close()
        prompt = (
            "Wake-message delivery. Act on every message below.\n\n"
            f"## wake_message #{wake_id} (declared Re-Enter)\n\n{body}"
        )
        ref = sprint_runtime.enqueue_conversation_turn(
            self.db_path,
            conversation_id,
            prompt,
            f"engine-wake:{wake_id}",
            wake_message_ids=(int(wake_id),),
        )
        return int(wake_id), int(ref.split(":")[1])

    def row(self, sql: str, *params) -> sqlite3.Row | None:
        con = self.connect()
        try:
            return con.execute(sql, params).fetchone()
        finally:
            con.close()

    def rows(self, sql: str, *params) -> list[sqlite3.Row]:
        con = self.connect()
        try:
            return con.execute(sql, params).fetchall()
        finally:
            con.close()

    def message_state(self, message_id: int) -> str:
        return self.row(
            "SELECT state FROM conversation_messages WHERE message_id=?", message_id
        )["state"]

    def steer_state(self, message_id: int) -> str | None:
        row = self.row(
            "SELECT state FROM conversation_steers WHERE message_id=?", message_id
        )
        return None if row is None else row["state"]

    def run_count(self, conversation_id: str) -> int:
        return self.row(
            "SELECT COUNT(*) AS n FROM conversation_runs WHERE conversation_id=?",
            conversation_id,
        )["n"]

    def running_turn(self, message_id: int) -> int:
        run_id = self.wait_run_attempt(message_id, 1)
        self.wait_run_state(run_id, "running")
        wait_for(lambda: self.server.active is not None, message="native turn")
        return run_id

    def event_types(self, conversation_id: str) -> list[str]:
        return [row["event_type"] for row in self.conversation_events(conversation_id)]

    def evidence(self, name: str, payload: Any) -> None:
        directory = os.environ.get("STEER_EVIDENCE_DIR")
        if directory:
            Path(directory).mkdir(parents=True, exist_ok=True)
            (Path(directory) / f"{name}.json").write_text(
                json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n"
            )


class SameTurnTest(LiveSteerCase):
    def test_two_sends_reach_the_same_turn_on_a_quiet_stream(self) -> None:
        conversation = self.add_conversation()
        first = self.prompt(conversation, "build the thing")
        broker = self.start()
        run_id = self.running_turn(first)
        wait_for(
            lambda: "assistant.delta" in self.event_types(conversation),
            message="first reply persisted",
        )
        # Quiet stream from here: nothing arrives from the app-server until
        # the steers are answered.
        second = self.prompt(conversation, "also fix the typo")
        third = self.prompt(conversation, "and run the tests\nwith two lines")
        broker.notify()
        wait_for(
            lambda: len(self.server.calls("turn/steer")) == 2
            and self.steer_state(third) == "delivered",
            message="two steers",
        )
        steers = self.server.calls("turn/steer")
        self.assertEqual(
            [call["input"] for call in steers],
            [
                [{"type": "text", "text": "also fix the typo"}],
                [{"type": "text", "text": "and run the tests\nwith two lines"}],
            ],
        )
        for call in steers:
            self.assertEqual(call["threadId"], "thread-1")
            self.assertEqual(call["expectedTurnId"], "turn-1")
            self.assertTrue(call["clientUserMessageId"].startswith("subfloor-steer-"))
        for message in (second, third):
            self.assertEqual(self.message_state(message), "running")
            self.assertEqual(
                self.row(
                    "SELECT state FROM conversation_outbox WHERE message_id=?", message
                )["state"],
                "cancelled",
            )
            self.assertEqual(
                self.row(
                    "SELECT run_id FROM conversation_steers WHERE message_id=?", message
                )["run_id"],
                run_id,
            )
        steered = self.rows(
            "SELECT message_id,run_id FROM conversation_events "
            "WHERE event_type='message.steered' ORDER BY sequence"
        )
        self.assertEqual(
            [(row["message_id"], row["run_id"]) for row in steered],
            [(second, run_id), (third, run_id)],
        )

        self.server.finish()
        self.wait_run_state(run_id, "succeeded")
        wait_for(lambda: self.message_state(third) == "completed", message="settled")
        self.assertTrue(broker.wait_idle(3))
        self.assertEqual(self.message_state(first), "completed")
        self.assertEqual(self.message_state(second), "completed")
        # One turn, one native start, no follow-up turn for the steered text.
        self.assertEqual(self.run_count(conversation), 1)
        self.assertEqual(len(self.server.calls("turn/start")), 1)
        self.assertEqual(
            self.row("SELECT state FROM conversations WHERE conversation_id=?",
                     conversation)["state"],
            "idle",
        )
        self.evidence(
            "same_turn_two_sends",
            {
                "protocol": self.server.requests,
                "runs": [dict(r) for r in self.rows(
                    "SELECT run_id,trigger_message_id,state,runner_ref "
                    "FROM conversation_runs")],
                "steers": [dict(r) for r in self.rows(
                    "SELECT message_id,run_id,state,detail FROM conversation_steers")],
                "events": [dict(r) for r in self.rows(
                    "SELECT sequence,event_type,message_id,run_id "
                    "FROM conversation_events ORDER BY sequence")],
            },
        )

        # The transcript shows each steered message where the turn took it.
        import conversation_routes

        con = db_driver.connect(str(self.db_path))
        try:
            projection = conversation_routes._transcript_projection(
                con, conversation, owner_user_id=1
            )
        finally:
            con.close()
        order = [
            (item["kind"], item.get("message_id"), item.get("text", "").strip())
            for item in projection["items"]
            if item["kind"] in {"user", "assistant"}
        ]
        users = [entry for entry in order if entry[0] == "user"]
        self.assertEqual(
            users,
            [
                ("user", first, "build the thing"),
                ("user", second, "also fix the typo"),
                ("user", third, "and run the tests\nwith two lines"),
            ],
        )
        position = order.index(("user", second, "also fix the typo"))
        # The reply before the steer stays above it; what the turn said
        # after taking the messages is below them, in the same run.
        self.assertEqual(order[1], ("assistant", first, "before-1"))
        self.assertEqual(position, 2)
        after = [entry for entry in order[position:] if entry[0] == "assistant"]
        self.assertEqual(" ".join(text for _k, _m, text in after).split(),
                         ["after-steer", "after-steer"])
        self.assertTrue(all(message == first for _k, message, _t in after))
        self.evidence("same_turn_transcript", projection["items"])

    def test_a_message_sent_before_the_turn_is_running_is_steered_once(self) -> None:
        conversation = self.add_conversation()
        first = self.prompt(conversation, "one")
        second = self.prompt(conversation, "two")
        self.start()
        run_id = self.wait_run_attempt(first, 1)
        wait_for(lambda: self.steer_state(second) == "delivered", message="steer")
        self.server.finish()
        self.wait_run_state(run_id, "succeeded")
        wait_for(lambda: self.message_state(second) == "completed", message="done")
        self.assertEqual(len(self.server.calls("turn/steer")), 1)
        self.assertEqual(self.run_count(conversation), 1)


class EngineWakeSteerTest(LiveSteerCase):
    def test_job_result_wake_is_steered_and_its_receipt_settles(self) -> None:
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        run_id = self.running_turn(first)
        wake_id, turn_message = self.job_wake(conversation)
        broker.notify()
        wait_for(lambda: self.steer_state(turn_message) == "delivered", message="steer")
        # While the turn runs, receipt reconciliation names the turn that
        # took the fact and neither blocks nor re-queues it.
        con = db_driver.connect(str(self.db_path))
        try:
            run_wakes.reconcile(con, process_seats=lambda _name: [])
        finally:
            con.close()
        ledger = self.row(
            "SELECT wake_state,turn_run_id FROM runs WHERE message_id=?", wake_id
        )
        self.assertEqual((ledger["wake_state"], ledger["turn_run_id"]), ("enqueued", run_id))

        self.server.finish()
        self.wait_run_state(run_id, "succeeded")
        wait_for(
            lambda: self.row(
                "SELECT settled_at FROM engine_wake_receipts WHERE message_id=?",
                wake_id,
            )["settled_at"],
            message="receipt settled",
        )
        receipt = self.row(
            "SELECT conversation_message_id,blocked_reason FROM engine_wake_receipts "
            "WHERE message_id=?",
            wake_id,
        )
        self.assertEqual(receipt["conversation_message_id"], turn_message)
        self.assertIsNone(receipt["blocked_reason"])
        ledger = self.row(
            "SELECT wake_state,turn_run_id FROM runs WHERE message_id=?", wake_id
        )
        self.assertEqual((ledger["wake_state"], ledger["turn_run_id"]), ("consumed", run_id))
        self.assertEqual(self.message_state(turn_message), "completed")
        self.assertEqual(self.run_count(conversation), 1)
        self.evidence(
            "job_wake_receipt",
            {
                "protocol": self.server.requests,
                "receipt": dict(self.row(
                    "SELECT * FROM engine_wake_receipts WHERE message_id=?", wake_id)),
                "ledger": dict(ledger),
            },
        )

    def test_pr_notice_waits_for_the_turn_boundary_and_holds_later_messages(self) -> None:
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        run_id = self.running_turn(first)
        _wake, notice = self.job_wake(conversation, result=False)
        later = self.prompt(conversation, "operator follow-up")
        broker.notify()
        time.sleep(0.5)
        self.assertEqual(self.server.calls("turn/steer"), [])
        self.assertIsNone(self.steer_state(notice))
        self.assertIsNone(self.steer_state(later))

        self.server.finish()
        self.wait_run_state(run_id, "succeeded")
        # The notice starts the next turn at the boundary; the operator
        # message behind it keeps its place and may join that turn.
        notice_run = self.running_turn(notice)
        self.assertEqual(len(self.server.calls("turn/start")), 2)
        self.assertEqual(
            self.server.calls("turn/start")[1]["input"][0]["text"].split("\n")[0],
            "Wake-message delivery. Act on every message below.",
        )
        wait_for(lambda: self.steer_state(later) == "delivered", message="steer")
        self.assertEqual(
            self.row("SELECT run_id FROM conversation_steers WHERE message_id=?",
                     later)["run_id"],
            notice_run,
        )
        self.server.finish()
        self.wait_run_state(notice_run, "succeeded")
        wait_for(lambda: self.message_state(later) == "completed", message="done")
        self.assertEqual(len(self.server.calls("turn/start")), 2)

    def test_engine_wake_for_a_cli_recipient_is_never_steered(self) -> None:
        self.seats = ["tui"]
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        run_id = self.running_turn(first)
        _wake, turn_message = self.job_wake(conversation)
        broker.notify()
        time.sleep(0.5)
        self.assertEqual(self.server.calls("turn/steer"), [])
        self.assertIsNone(self.steer_state(turn_message))
        self.server.finish()
        self.wait_run_state(run_id, "succeeded")


class FallbackTest(LiveSteerCase):
    def _sent_then_ended(self, mode: str) -> tuple[str, int, int, int]:
        self.server.steer_mode = mode
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        run_id = self.running_turn(first)
        second = self.prompt(conversation, "steer me")
        third = self.prompt(conversation, "and me")
        broker.notify()
        wait_for(lambda: self.server.calls("turn/steer"), message="steer attempt")
        # Further commits never turn into a retry storm.
        for _ in range(5):
            broker.notify()
            time.sleep(0.05)
        time.sleep(0.3)
        self.assertEqual(len(self.server.calls("turn/steer")), 1)
        return conversation, run_id, second, third

    def _drain_as_turns(self, conversation: str, *messages: int) -> None:
        for message in messages:
            run_id = self.running_turn(message)
            self.server.finish()
            self.wait_run_state(run_id, "succeeded")
            wait_for(lambda m=message: self.message_state(m) == "completed",
                     message=f"message {message}")

    def test_refusal_queues_the_message_for_the_next_turn(self) -> None:
        conversation, run_id, second, third = self._sent_then_ended("reject")
        self.assertEqual(self.steer_state(second), "declined")
        self.assertEqual(self.message_state(second), "queued")
        self.assertEqual(
            self.row("SELECT state FROM conversation_outbox WHERE message_id=?",
                     second)["state"],
            "pending",
        )
        self.assertIsNone(self.steer_state(third))
        self.server.finish()
        self.wait_run_state(run_id, "succeeded")
        second_run = self.running_turn(second)
        # One attempt per running turn: ``third`` is offered to the second
        # turn once, refused, and then starts the third.
        wait_for(lambda: self.steer_state(third) == "declined", message="refusal")
        self.server.finish()
        self.wait_run_state(second_run, "succeeded")
        self._drain_as_turns(conversation, third)
        self.assertEqual(len(self.server.calls("turn/start")), 3)
        self.assertEqual(len(self.server.calls("turn/steer")), 2)

    def test_unsupported_harness_keeps_the_queue_for_later_turns(self) -> None:
        conversation, run_id, second, third = self._sent_then_ended("unsupported")
        self.assertEqual(self.steer_state(second), "declined")
        self.server.finish()
        self.wait_run_state(run_id, "succeeded")
        broker = self.brokers[0]
        self.assertIn("codex", broker._steer_unsupported)
        # The next turn is running while ``third`` waits: no new attempt.
        second_run = self.running_turn(second)
        broker.notify()
        time.sleep(0.3)
        self.assertEqual(len(self.server.calls("turn/steer")), 1)
        self.server.finish()
        self.wait_run_state(second_run, "succeeded")
        self._drain_as_turns(conversation, third)

    def test_turn_that_ended_before_the_steer_answers_falls_back(self) -> None:
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        run_id = self.running_turn(first)
        # The native turn ends; its terminal has not reached the broker yet.
        ended = self.server.finish(silently=True)
        second = self.prompt(conversation, "too late")
        broker.notify()
        wait_for(lambda: self.steer_state(second) == "declined", message="refusal")
        self.server.announce_end(ended)
        self.wait_run_state(run_id, "succeeded")
        self._drain_as_turns(conversation, second)
        self.assertEqual(len(self.server.calls("turn/start")), 2)

    def test_other_harnesses_have_no_live_steering(self) -> None:
        self.assertTrue(CodexAdapter.live_steering)
        for adapter in (ClaudeAdapter, KimiAdapter, OpenCodeAdapter):
            self.assertFalse(adapter.live_steering, adapter.__name__)
        self.assertFalse(getattr(FakeAdapter(), "live_steering", False))

    def test_non_steering_adapter_queues_normally(self) -> None:
        conversation = self.add_conversation()
        first = self.prompt(conversation, "one")
        second = self.prompt(conversation, "two")
        adapter = FakeAdapter()
        self.start_broker(lambda _h: adapter)
        for message in (first, second):
            run_id = self.wait_run_attempt(message, 1)
            self.wait_run_state(run_id, "succeeded")
        self.assertEqual(self.run_count(conversation), 2)
        self.assertEqual(self.rows("SELECT * FROM conversation_steers"), [])


class StopAndCloseTest(LiveSteerCase):
    def test_stop_is_never_turned_into_a_steer(self) -> None:
        self.server.interrupt_completes = False
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        run_id = self.running_turn(first)
        broker.interrupt(run_id)
        wait_for(lambda: self.server.calls("turn/interrupt"), message="interrupt")
        second = self.prompt(conversation, "after stop")
        broker.notify()
        time.sleep(0.4)
        self.assertEqual(self.server.calls("turn/steer"), [])
        self.server.finish("interrupted")
        self.wait_run_state(run_id, "cancelled")
        # Stop ends the running turn only; the queued message runs next.
        second_run = self.running_turn(second)
        self.server.finish()
        self.wait_run_state(second_run, "succeeded")
        self.assertEqual(self.message_state(first), "cancelled")

    def test_steered_message_ends_with_a_stopped_turn(self) -> None:
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        run_id = self.running_turn(first)
        second = self.prompt(conversation, "steered")
        broker.notify()
        wait_for(lambda: self.steer_state(second) == "delivered", message="steer")
        broker.interrupt(run_id)
        self.wait_run_state(run_id, "cancelled")
        wait_for(lambda: self.message_state(second) == "cancelled", message="cancel")
        self.assertTrue(broker.wait_idle(3))
        self.assertEqual(self.run_count(conversation), 1)

    def test_closing_or_compacting_chat_offers_nothing(self) -> None:
        conversation, first, run_id = self.add_live_run(
            state="running", runner_ref="turn-1", expired=False
        )
        second = self.prompt(conversation, "queued")
        store = conversation_broker.BrokerStore(self.db_path)
        owner = "dead-broker"
        self.assertIsNotNone(store.steer_candidate(run_id, owner, "turn-1"))
        # Wrong turn or wrong owner: nothing.
        self.assertIsNone(store.steer_candidate(run_id, owner, "turn-9"))
        self.assertIsNone(store.steer_candidate(run_id, "other-broker", "turn-1"))
        con = self.connect()
        sequence = con.execute(
            "SELECT MAX(sequence)+1 FROM conversation_events WHERE conversation_id=?",
            (conversation,),
        ).fetchone()[0]
        # A compaction not yet re-grounded holds the queue for a new turn.
        con.execute(
            "INSERT INTO conversation_events (conversation_id,sequence,event_type,"
            "payload,run_id) VALUES (?,?,'context.compacted','{}',?)",
            (conversation, sequence, run_id),
        )
        con.commit()
        self.assertIsNone(store.steer_candidate(run_id, owner, "turn-1"))
        con.execute(
            "INSERT INTO conversation_events (conversation_id,sequence,event_type,"
            "payload,message_id,run_id) VALUES (?,?,'message.reground','{}',?,?)",
            (conversation, sequence + 2, first, run_id),
        )
        con.execute("UPDATE shells SET flavor='admin' WHERE shell_id=1")
        con.commit()
        con.close()
        self.assertIsNone(store.steer_candidate(run_id, owner, "turn-1"))
        con = self.connect()
        con.execute("UPDATE shells SET flavor='dev' WHERE shell_id=1")
        con.commit()
        con.close()
        candidate = store.steer_candidate(run_id, owner, "turn-1")
        self.assertEqual(candidate.message_id if candidate else None, second)
        # A Close request withdraws the offer.
        con = self.connect()
        con.execute(
            "INSERT INTO conversation_events (conversation_id,sequence,event_type,"
            "payload) VALUES (?,?,'conversation.close.requested','{}')",
            (conversation, sequence + 3),
        )
        con.commit()
        con.close()
        self.assertIsNone(store.steer_candidate(run_id, owner, "turn-1"))

    def test_stop_request_withdraws_the_offer(self) -> None:
        conversation, _first, run_id = self.add_live_run(
            state="running", runner_ref="turn-1", expired=False
        )
        second = self.prompt(conversation, "queued")
        store = conversation_broker.BrokerStore(self.db_path)
        candidate = store.steer_candidate(run_id, "dead-broker", "turn-1")
        self.assertEqual(candidate.message_id if candidate else None, second)
        store.request_interrupt(run_id)
        self.assertIsNone(store.steer_candidate(run_id, "dead-broker", "turn-1"))


class UncertainDeliveryTest(LiveSteerCase):
    def _lost_answer(self, mode: str) -> tuple[str, int, int, int]:
        self.server.steer_mode = mode
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        run_id = self.running_turn(first)
        second = self.prompt(conversation, "maybe delivered")
        third = self.prompt(conversation, "behind it")
        broker.notify()
        wait_for(lambda: self.server.calls("turn/steer"), message="steer attempt")
        time.sleep(0.3)
        self.assertEqual(self.steer_state(second), "sending")
        self.assertEqual(self.message_state(second), "queued")
        # A delivery in doubt holds the queue behind it.
        self.assertIsNone(self.steer_state(third))
        self.assertEqual(len(self.server.calls("turn/steer")), 1)
        # Lease expiry never re-queues it.
        later = conversation_broker.BrokerStore(
            self.db_path,
            clock=lambda: conversation_broker._utcnow().replace(year=2999),
        )
        self.assertEqual(later.requeue_expired_claims(), 0)
        self.assertEqual(
            self.row("SELECT state FROM conversation_outbox WHERE message_id=?",
                     second)["state"],
            "claimed",
        )
        return conversation, run_id, second, third

    def test_lost_answer_with_input_in_the_turn_record_is_delivered(self) -> None:
        conversation, run_id, second, third = self._lost_answer("lost_after")
        self.server.finish()
        self.wait_run_state(run_id, "succeeded")
        wait_for(lambda: self.message_state(second) == "completed", message="done")
        self.assertEqual(self.steer_state(second), "delivered")
        evidence = self.row(
            "SELECT payload FROM conversation_events "
            "WHERE event_type='message.steered' AND message_id=?",
            second,
        )
        self.assertEqual(json.loads(evidence["payload"])["evidence"], "turn record")
        third_run = self.running_turn(third)
        self.server.finish()
        self.wait_run_state(third_run, "succeeded")
        self.assertEqual(len(self.server.calls("turn/start")), 2)

    def test_answer_naming_another_turn_is_settled_from_the_record(self) -> None:
        conversation, run_id, second, third = self._lost_answer("wrong_turn")
        self.server.finish()
        self.wait_run_state(run_id, "succeeded")
        wait_for(lambda: self.message_state(second) == "completed", message="done")
        third_run = self.running_turn(third)
        self.server.finish()
        self.wait_run_state(third_run, "succeeded")

    def test_lost_answer_absent_from_the_turn_record_is_queued_once(self) -> None:
        conversation, run_id, second, third = self._lost_answer("lost_before")
        self.server.finish()
        self.wait_run_state(run_id, "succeeded")
        self.assertEqual(self.steer_state(second), "declined")
        for message in (second, third):
            next_run = self.running_turn(message)
            self.server.finish()
            self.wait_run_state(next_run, "succeeded")
        self.assertEqual(self.message_state(second), "completed")
        starts = [call["input"][0]["text"] for call in self.server.calls("turn/start")]
        self.assertEqual(starts.count("maybe delivered"), 1)

    def test_unprovable_delivery_fails_the_message_and_never_resends(self) -> None:
        conversation, run_id, second, third = self._lost_answer("lost_after")
        self.server.read_fails = True
        self.server.finish()
        self.wait_run_state(run_id, "succeeded")
        wait_for(lambda: self.message_state(second) == "failed", message="failed")
        self.assertEqual(self.steer_state(second), "unknown")
        self.assertIn("message.steer.failed", self.event_types(conversation))
        self.server.read_fails = False
        third_run = self.running_turn(third)
        self.server.finish()
        self.wait_run_state(third_run, "succeeded")
        starts = [call["input"][0]["text"] for call in self.server.calls("turn/start")]
        self.assertNotIn("maybe delivered", starts)

        import conversation_routes

        con = db_driver.connect(str(self.db_path))
        try:
            projection = conversation_routes._transcript_projection(
                con, conversation, owner_user_id=1
            )
        finally:
            con.close()
        failed = [
            item for item in projection["items"]
            if item.get("activity_type") == "message.steer.failed"
        ]
        self.assertEqual(len(failed), 1)
        self.assertIn("not resent", failed[0]["label"])
        self.evidence("unprovable_delivery_transcript", projection["items"])


class RecoveryTest(LiveSteerCase):
    def _orphaned_steer(self, *, recorded: bool) -> tuple[str, int, int]:
        """A dead broker's running turn holding a steer whose answer it lost."""
        conversation, trigger, run_id = self.add_live_run(
            state="running",
            session_after="thread-1",
            runner_ref="turn-1",
        )
        steered = self.prompt(conversation, "in doubt")
        con = self.connect()
        con.execute(
            "UPDATE conversation_outbox SET state='claimed',claim_owner='dead',"
            "claimed_at='2026-07-29 00:00:00',lease_expires_at='2026-07-29 00:00:30' "
            "WHERE message_id=?",
            (steered,),
        )
        con.execute(
            "INSERT INTO conversation_steers (message_id,conversation_id,run_id,"
            "state,client_ref) VALUES (?,?,?,'sending','subfloor-steer-x')",
            (steered, conversation, run_id),
        )
        con.commit()
        con.close()
        items = [_user_item("hello")]
        if recorded:
            items.append(_user_item("in doubt"))
        self.server.turns["turn-1"] = {"id": "turn-1", "status": "completed", "items": items}
        self.server.turn_number = 1
        return conversation, run_id, steered

    def test_recovered_turn_settles_a_recorded_steer_without_resending(self) -> None:
        conversation, run_id, steered = self._orphaned_steer(recorded=True)
        self.start(recovery_seconds=1)
        self.wait_run_state(run_id, "succeeded", timeout=6)
        wait_for(lambda: self.message_state(steered) == "completed", message="done")
        self.assertEqual(self.steer_state(steered), "delivered")
        self.assertEqual(self.server.calls("turn/start"), [])
        self.assertEqual(self.server.calls("turn/steer"), [])

    def test_recovered_turn_requeues_an_unrecorded_steer_once(self) -> None:
        conversation, run_id, steered = self._orphaned_steer(recorded=False)
        self.start(recovery_seconds=1)
        self.wait_run_state(run_id, "succeeded", timeout=6)
        next_run = self.running_turn(steered)
        self.server.finish()
        self.wait_run_state(next_run, "succeeded")
        self.assertEqual(self.steer_state(steered), "declined")
        starts = [call["input"][0]["text"] for call in self.server.calls("turn/start")]
        self.assertEqual(starts, ["in doubt"])

    def test_finish_without_a_record_fails_the_steer(self) -> None:
        conversation, run_id, steered = self._orphaned_steer(recorded=True)
        store = conversation_broker.BrokerStore(self.db_path)
        store.finish_run(run_id, "unknown", event_type="run.unknown")
        self.assertEqual(self.message_state(steered), "failed")
        self.assertEqual(self.steer_state(steered), "unknown")
        self.assertEqual(
            self.row("SELECT state FROM conversation_outbox WHERE message_id=?",
                     steered)["state"],
            "cancelled",
        )
        self.assertIn("message.steer.failed", self.event_types(conversation))

    def test_reaped_turn_ends_its_delivered_steers(self) -> None:
        conversation, run_id, steered = self._orphaned_steer(recorded=True)
        con = self.connect()
        con.execute(
            "UPDATE conversation_steers SET state='delivered' WHERE message_id=?",
            (steered,),
        )
        con.execute(
            "UPDATE conversation_messages SET state='running' WHERE message_id=?",
            (steered,),
        )
        con.execute(
            "UPDATE conversation_outbox SET state='cancelled',claim_owner=NULL,"
            "claimed_at=NULL,lease_expires_at=NULL WHERE message_id=?",
            (steered,),
        )
        con.commit()
        with db_driver.write_transaction(con, "test.settle"):
            settled = conversation_broker.settle_steers_in_transaction(
                con, run_id, "cancelled", now="2026-12-18 00:00:00"
            )
        con.close()
        self.assertEqual(settled, [steered])
        self.assertEqual(self.message_state(steered), "cancelled")


class AdapterSteerTest(LiveSteerCase):
    def turn(self) -> NativeTurn:
        return NativeTurn(
            harness="codex",
            session_ref="thread-1",
            run_ref="turn-1",
            worktree=self.worktree.resolve(),
        )

    def test_steer_answers_are_validated(self) -> None:
        adapter = CodexAdapter(rpc=self.server)
        self.server.request("turn/start", {"input": [{"type": "text", "text": "x"}]})
        self.assertEqual(
            adapter.steer(self.turn(), "more", client_ref="c1").outcome,
            STEER_DELIVERED,
        )
        self.server.steer_mode = "wrong_turn"
        self.assertEqual(
            adapter.steer(self.turn(), "more", client_ref="c2").outcome,
            STEER_UNCERTAIN,
        )
        self.server.steer_mode = "lost_before"
        self.assertEqual(
            adapter.steer(self.turn(), "more", client_ref="c3").outcome,
            STEER_UNCERTAIN,
        )
        self.server.steer_mode = "unsupported"
        result = adapter.steer(self.turn(), "more", client_ref="c4")
        self.assertEqual((result.outcome, result.unsupported), (STEER_DECLINED, True))
        self.server.steer_mode = "accept"
        ended = self.turn()
        ended.metadata["terminal"] = "run.completed"
        self.assertEqual(
            adapter.steer(ended, "more", client_ref="c5").outcome, STEER_DECLINED
        )
        compaction = self.turn()
        compaction.metadata["compaction"] = True
        self.assertEqual(
            adapter.steer(compaction, "more", client_ref="c6").outcome, STEER_DECLINED
        )
        self.server.finish()
        result = adapter.steer(self.turn(), "more", client_ref="c7")
        self.assertEqual((result.outcome, result.unsupported), (STEER_DECLINED, False))
        self.assertEqual(
            adapter.turn_prompts(self.turn(), FakeContext(self.worktree)),
            ["x", "more", "more"],
        )
        steer = self.server.calls("turn/steer")[0]
        self.assertEqual(
            steer,
            {
                "threadId": "thread-1",
                "expectedTurnId": "turn-1",
                "input": [{"type": "text", "text": "more"}],
                "clientUserMessageId": "c1",
            },
        )


class FakeContext:
    def __init__(self, worktree: Path) -> None:
        self._worktree = worktree.resolve()

    def checked_worktree(self) -> Path:
        return self._worktree


if __name__ == "__main__":
    import unittest

    unittest.main()
