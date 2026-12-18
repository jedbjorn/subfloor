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
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Mapping
from unittest import mock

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
    STEER_ACCEPTED,
    STEER_DECLINED,
    STEER_UNCERTAIN,
    SteerTaken,
)
from test_conversation_broker import ConversationBrokerCase, FakeAdapter  # noqa: E402

_STOP = object()


def _user_item(
    text: str,
    client_id: str | None = None,
    item_id: str = "item",
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "type": "userMessage",
        "id": item_id,
        "content": [{"type": "text", "text": text, "text_elements": []}],
    }
    if client_id is not None:
        item["clientId"] = client_id
    return item


class FakeAppServer:
    """The ``codex app-server`` requests the adapter sends, answered in order.

    Modelled on Codex 0.155.1 (job 614): ``turn/steer`` answers as soon as it
    queues the input, and the turn reads it only at its next model request,
    when the ``userMessage`` item carrying the steer's ``clientId`` appears
    (live and in ``thread/read``). A turn interrupted first never reads it.
    Live item ids differ from the ones history keeps, as on 0.146.1; the
    client id is the same in both. A repeated client id runs twice.

    ``steer_mode`` picks the answer to ``turn/steer``:
      accept        queue the input, answer the active turn's id
      reject        error response (Codex refused; nothing queued)
      unsupported   JSON-RPC method-not-found error
      lost_after    input queued, then the answer is lost (timeout)
      lost_before   input not queued, and the answer is lost (timeout)
      wrong_turn    input queued, answer names another turn
    A ``turn/steer`` whose ``expectedTurnId`` is not the active turn is
    refused whatever the mode, as Codex does. ``auto_read`` makes an
    accepted input read at once (a turn between model requests); otherwise
    ``read_input`` reads it, and a turn that completes reads it first.
    ``record`` overrides fields of the exact turn in ``thread/read``
    (a stale, partial or summary record); ``strip_ids`` drops client ids.
    """

    def __init__(self, worktree: Path, steer_mode: str = "accept") -> None:
        self.worktree = str(worktree.resolve())
        self.steer_mode = steer_mode
        self.lock = threading.Lock()
        self.events: queue.Queue[Any] = queue.Queue()
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.thread_id = "thread-1"
        self.turns: dict[str, dict[str, Any]] = {}
        self.unread: dict[str, list[tuple[str, str]]] = {}
        self.active: str | None = None
        self.turn_number = 0
        self.item_number = 0
        self.read_fails = False
        self.auto_read = True
        self.live_items = True
        self.record: dict[str, Any] = {}
        self.strip_ids = False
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
                    "itemsView": "full",
                    "items": [
                        _user_item(
                            params["input"][0]["text"],
                            params.get("clientUserMessageId"),
                            f"history-start-{self.turn_number}",
                        )
                    ],
                }
                self.unread[turn_id] = []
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
                    self.unread[active].append(
                        (params["clientUserMessageId"], params["input"][0]["text"])
                    )
            if mode in {"lost_after", "lost_before"}:
                raise AdapterError(
                    "HARNESS_TIMEOUT",
                    "Codex request timed out: turn/steer",
                    retryable=True,
                )
            if mode == "wrong_turn":
                return {"turnId": "turn-elsewhere"}
            if self.auto_read:
                self.read_input()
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
            for turn in turns:
                if turn["id"] == self.record.get("id", turn["id"]):
                    turn.update({k: v for k, v in self.record.items() if k != "id"})
                if self.strip_ids:
                    for item in turn.get("items", []):
                        item.pop("clientId", None)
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

    def read_input(self, count: int | None = None) -> int:
        """The active turn's next model request reads queued input (all, or
        the oldest ``count``). ``live_items`` False loses the live items:
        only ``thread/read`` shows them."""
        with self.lock:
            turn_id = self.active
            if turn_id is None:
                return 0
            pending = self.unread[turn_id]
            cut = len(pending) if count is None else count
            taken, self.unread[turn_id] = pending[:cut], pending[cut:]
            live = []
            for client_id, text in taken:
                self.item_number += 1
                self.turns[turn_id]["items"].append(
                    _user_item(text, client_id, f"history-{self.item_number}")
                )
                live.append(_user_item(text, client_id, f"live-{self.item_number}"))
        for item in live if self.live_items else ():
            self.emit("item/started", {"turnId": turn_id, "item": item})
            self.emit("item/completed", {"turnId": turn_id, "item": item})
        if live:
            self.emit("item/agentMessage/delta", {"turnId": turn_id, "delta": "after-steer "})
        return len(live)

    def finish(self, status: str = "completed", *, silently: bool = False) -> str:
        if status == "completed":
            # A turn reads what was queued for it before it can complete.
            self.read_input()
        with self.lock:
            turn_id = self.active
            assert turn_id is not None
            self.active = None
            self.turns[turn_id]["status"] = status
            # Input an interrupted turn never read is dropped with it.
            self.unread[turn_id] = []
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

    def recorded(self, turn_id: str) -> list[tuple[str | None, str]]:
        with self.lock:
            return [
                (item.get("clientId"), item["content"][0]["text"])
                for item in self.turns[turn_id]["items"]
            ]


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

    def engine_wake(
        self,
        conversation_id: str,
        *,
        kind: str,
        key: str,
        body: str,
    ) -> tuple[int, int]:
        """A wake fact with exact provenance, queued by the real enqueue."""
        import sprint_runtime

        con = self.connect()
        wake_id = con.execute(
            "INSERT INTO wake_message (receiver_shell_id,message_kind,body,"
            "declared_type,idempotency_key) VALUES (1,?,?,'re-enter',?)",
            (kind, body, key),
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

    def pr_notice(self, number: int) -> tuple[int, int]:
        """A PR event notice sent the way ``sprint_pr_watcher`` sends it and
        delivered by the real wake delivery service into the active chat:
        returns (wake fact id, conversation message id)."""
        import sprint_message_delivery
        import sprint_runtime

        self.serial += 1
        con = db_driver.connect(str(self.db_path))
        try:
            with db_driver.write_transaction(con, "test.pr_watcher"):
                receipt = sprint_message_delivery.SprintMessageStore(
                    con
                ).send_to_shell_in_transaction(
                    1,
                    message_kind="notification",
                    body=(
                        "GitHub PR event: repository=o/r, "
                        f"number={number}, head_sha=h{self.serial}, event=red. "
                        "Investigate."
                    ),
                    declared_type="re-enter",
                    idempotency_key=f"pr-transition:t{self.serial}:shell:1",
                )

            def deliver(conversation_id, prompt, key, wake_message_ids=()):
                return sprint_runtime.enqueue_conversation_turn(
                    str(self.db_path),
                    conversation_id,
                    prompt,
                    key,
                    wake_message_ids=wake_message_ids,
                )

            outcome = sprint_message_delivery.SprintWakeDeliveryService(
                con, process_seats=lambda _name: []
            ).deliver_once("test-delivery", deliver)
            assert outcome is not None and outcome.state == "delivered", outcome
            row = con.execute(
                "SELECT conversation_message_id FROM engine_wake_receipts "
                "WHERE message_id=?",
                (receipt.message_id,),
            ).fetchone()
        finally:
            con.close()
        return int(receipt.message_id), int(row["conversation_message_id"])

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

    def outbox_state(self, message_id: int) -> str:
        return self.row(
            "SELECT state FROM conversation_outbox WHERE message_id=?", message_id
        )["state"]

    def starts(self) -> list[str]:
        return [call["input"][0]["text"] for call in self.server.calls("turn/start")]

    def steered_texts(self) -> list[str]:
        return [call["input"][0]["text"] for call in self.server.calls("turn/steer")]

    def body(self, message_id: int) -> str:
        return self.row(
            "SELECT body FROM conversation_messages WHERE message_id=?", message_id
        )["body"]

    def reconcile_wakes(self) -> None:
        con = db_driver.connect(str(self.db_path))
        try:
            run_wakes.reconcile(con, process_seats=lambda _name: [])
        finally:
            con.close()

    def transcript_pages(self, conversation_id: str) -> list[list[dict]]:
        """Every transcript page, newest first, following ``older_cursor``."""
        return [
            page["items"] for page in self.transcript_snapshots(conversation_id)
        ]

    def transcript_snapshots(self, conversation_id: str, limits=None) -> list[dict]:
        """Every transcript projection, newest first, following its cursor."""
        import conversation_routes

        pages, cursor, seen = [], None, set()
        while True:
            con = db_driver.connect(str(self.db_path))
            try:
                projection = conversation_routes._transcript_projection(
                    con,
                    conversation_id,
                    owner_user_id=1,
                    cursor=cursor,
                    limits=limits or conversation_routes.DEFAULT_TRANSCRIPT_LIMITS,
                )
            finally:
                con.close()
            pages.append(projection)
            cursor = projection["older_cursor"]
            if cursor is None:
                return pages
            self.assertNotIn(cursor, seen)
            seen.add(cursor)

    def browser_merge(self, snapshots: list[dict]) -> dict:
        """Load the pages the way the chat page does (app.js), newest first."""
        app = (ENGINE / "ui" / "app.js").read_text()
        helpers = app[
            app.index("function chatTranscriptPageItems"):
            app.index("function chatTranscriptItemNode")
        ]
        script = (
            "const CHAT_TRANSCRIPT_PAGE_TURNS = 20;\n"
            "const CHAT_TRANSCRIPT_MAX_PAGES = 5;\n"
            + helpers
            + """
const pages = JSON.parse(require("fs").readFileSync(0, "utf8"));
const state = chatCreateTranscriptState(pages[0]);
let error = null;
try {
  for (const page of pages.slice(1)) chatMergeOlderTranscriptPage(state, page);
} catch (caught) { error = caught.message; }
console.log(JSON.stringify({
  error,
  order: state.order,
  sequences: state.order.map((id) => Number(state.items.get(id).order_sequence)),
  olderCursor: state.olderCursor,
}));
"""
        )
        result = subprocess.run(
            ["node", "-e", script],
            input=json.dumps(snapshots),
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
        return json.loads(result.stdout)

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

    def test_a_long_steered_turn_keeps_every_reply_on_exactly_one_page(self) -> None:
        import conversation_routes

        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        run_id = self.running_turn(first)
        wait_for(
            lambda: "assistant.delta" in self.event_types(conversation),
            message="first reply persisted",
        )
        count = conversation_routes.TRANSCRIPT_PAGE_TURNS + 1
        steered = [self.prompt(conversation, f"follow-up {n}") for n in range(count)]
        broker.notify()
        wait_for(
            lambda: all(self.steer_state(m) == "delivered" for m in steered),
            timeout=15,
            message="every follow-up steered",
        )
        wait_for(
            lambda: self.event_types(conversation).count("assistant.delta")
            == count + 1,
            message="every reply persisted",
        )

        def pages() -> list[list[dict]]:
            found, cursor = [], None
            while True:
                con = db_driver.connect(str(self.db_path))
                try:
                    projection = conversation_routes._transcript_projection(
                        con, conversation, owner_user_id=1, cursor=cursor
                    )
                finally:
                    con.close()
                found.append(projection["items"])
                cursor = projection["older_cursor"]
                if cursor is None:
                    return found

        def check(state: str) -> None:
            newest, *older = pages()
            self.assertEqual(len(older), 1, state)
            replies = [
                [item for item in page if item["kind"] == "assistant"]
                for page in (newest, *older)
            ]
            # The newest page shows its follow-ups with what the turn said
            # after each; the reply before the first follow-up and the one
            # after it stay with them on the older page.
            self.assertEqual(
                [item["text"].strip() for item in replies[0]],
                ["after-steer"] * (count - 1),
                state,
            )
            self.assertEqual(
                [item["text"].strip() for item in replies[1]],
                ["before-1", "after-steer"],
                state,
            )
            ids = [item["item_id"] for page in replies for item in page]
            self.assertEqual(len(ids), len(set(ids)), state)
            self.assertTrue(
                all(item["run_id"] == run_id for page in replies for item in page)
            )

        check("running")
        self.server.finish()
        self.wait_run_state(run_id, "succeeded")
        wait_for(lambda: self.message_state(steered[-1]) == "completed", message="done")
        check("completed")

    def test_a_notice_run_after_many_steers_is_on_the_newest_page(self) -> None:
        """Review 617: a PR notice queued before 21 steered follow-ups runs
        last, so its reply is the newest and belongs on the default page."""
        import conversation_routes

        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        run_id = self.running_turn(first)
        _wake, notice = self.pr_notice(7)
        count = conversation_routes.TRANSCRIPT_PAGE_TURNS + 1
        followups = [self.prompt(conversation, f"follow-up {n}") for n in range(count)]
        broker.notify()
        wait_for(
            lambda: all(self.steer_state(m) == "delivered" for m in followups),
            timeout=15,
            message="every follow-up read",
        )
        wait_for(
            lambda: self.event_types(conversation).count("assistant.delta")
            == count + 1,
            message="replies persisted",
        )
        everyone = [first, notice, *followups]

        def check(state: str, newest_reply: str, notice_run: int | None) -> None:
            pages = self.transcript_pages(conversation)
            users = [
                item["message_id"]
                for page in pages
                for item in page
                if item["kind"] == "user"
            ]
            # Every prompt, the waiting notice included, on exactly one page.
            self.assertEqual(sorted(users), sorted(everyone), state)
            replies = [
                (item["item_id"], item["run_id"], item["text"].strip())
                for page in pages
                for item in page
                if item["kind"] == "assistant"
            ]
            self.assertEqual(len(replies), len({r[0] for r in replies}), state)
            newest = [
                (item["run_id"], item["text"].strip())
                for item in pages[0]
                if item["kind"] == "assistant"
            ]
            self.assertIn((notice_run or run_id, newest_reply), newest, state)
            steer_failures = [
                item for page in pages for item in page
                if item.get("activity_type") == "message.steer.failed"
            ]
            self.assertEqual(steer_failures, [], state)

        check("notice waiting", "after-steer", None)
        self.server.finish()
        self.wait_run_state(run_id, "succeeded")
        notice_run = self.running_turn(notice)
        wait_for(
            lambda: self.event_types(conversation).count("assistant.delta")
            == count + 2,
            message="notice reply persisted",
        )
        check("notice running", "before-2", notice_run)
        self.server.finish()
        self.wait_run_state(notice_run, "succeeded")
        check("notice completed", "before-2", notice_run)

    def test_a_cursor_names_a_fixed_partition_while_the_chat_moves_on(self) -> None:
        import conversation_routes

        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        run_id = self.running_turn(first)
        _wake, notice = self.pr_notice(7)
        count = conversation_routes.TRANSCRIPT_PAGE_TURNS + 1
        followups = [self.prompt(conversation, f"follow-up {n}") for n in range(count)]
        broker.notify()
        wait_for(
            lambda: all(self.steer_state(m) == "delivered" for m in followups),
            timeout=15,
            message="every follow-up read",
        )
        con = db_driver.connect(str(self.db_path))
        try:
            newest = conversation_routes._transcript_projection(
                con, conversation, owner_user_id=1
            )
        finally:
            con.close()
        newest_users = {
            item["message_id"] for item in newest["items"] if item["kind"] == "user"
        }
        # The notice then runs (moving forward in the log) and a new message
        # arrives; the older page the first cursor names does not change.
        self.server.finish()
        self.wait_run_state(run_id, "succeeded")
        notice_run = self.running_turn(notice)
        late = self.prompt(conversation, "arrives later")
        self.server.finish()
        self.wait_run_state(notice_run, "succeeded")
        con = db_driver.connect(str(self.db_path))
        try:
            older = conversation_routes._transcript_projection(
                con, conversation, owner_user_id=1, cursor=newest["older_cursor"]
            )
        finally:
            con.close()
        older_users = {
            item["message_id"] for item in older["items"] if item["kind"] == "user"
        }
        self.assertFalse(newest_users & older_users)
        self.assertNotIn(late, older_users)
        self.assertEqual(
            newest_users | older_users, {first, notice, *followups}
        )

    def test_steer_failures_stay_with_their_messages_on_every_page(self) -> None:
        """Review 617: 21 accepted steers, Stop, history unreadable."""
        import conversation_routes

        self.server.auto_read = False
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        run_id = self.running_turn(first)
        count = conversation_routes.TRANSCRIPT_PAGE_TURNS + 1
        followups = [self.prompt(conversation, f"follow-up {n}") for n in range(count)]
        broker.notify()
        wait_for(
            lambda: all(self.steer_state(m) == "acknowledged" for m in followups),
            timeout=15,
            message="every follow-up accepted",
        )
        self.server.read_fails = True
        broker.interrupt(run_id)
        self.wait_run_state(run_id, "cancelled")
        pages = self.transcript_pages(conversation)
        self.assertEqual(len(pages), 2)
        for index, page in enumerate(pages):
            failed = {
                item["message_id"]
                for item in page
                if item["kind"] == "user" and item["state"] == "failed"
            }
            explained = {
                item["message_id"]
                for item in page
                if item.get("activity_type") == "message.steer.failed"
            }
            self.assertEqual(failed, explained, f"page {index}")
        self.assertEqual(
            sum(
                1 for page in pages for item in page
                if item.get("activity_type") == "message.steer.failed"
            ),
            count,
        )
        self.evidence("steer_failures_on_pages", pages)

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


    def test_accepted_input_stays_queued_until_the_turn_reads_it(self) -> None:
        self.server.auto_read = False
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        run_id = self.running_turn(first)
        second = self.prompt(conversation, "read me later")
        broker.notify()
        wait_for(lambda: self.steer_state(second) == "acknowledged", message="ack")
        # The answer only reserved the input: nothing claims it was read.
        self.assertEqual(self.message_state(second), "queued")
        self.assertEqual(self.outbox_state(second), "claimed")
        self.assertNotIn("message.steered", self.event_types(conversation))
        # Held, so later passes neither resend it nor lose its place.
        later = conversation_broker.BrokerStore(
            self.db_path,
            clock=lambda: conversation_broker._utcnow().replace(year=2999),
        )
        self.assertEqual(later.requeue_expired_claims(), 0)
        for _ in range(3):
            broker.notify()
            time.sleep(0.05)
        self.assertEqual(self.steered_texts(), ["read me later"])

        # The turn's next model request reads it: the input item names the
        # steer's client id (live item ids differ from history ones).
        self.assertEqual(self.server.read_input(), 1)
        wait_for(lambda: self.steer_state(second) == "delivered", message="read")
        self.assertEqual(self.message_state(second), "running")
        self.assertEqual(self.outbox_state(second), "cancelled")
        steered = self.row(
            "SELECT payload,run_id FROM conversation_events "
            "WHERE event_type='message.steered' AND message_id=?",
            second,
        )
        self.assertEqual(json.loads(steered["payload"])["evidence"], "turn input")
        self.assertEqual(steered["run_id"], run_id)
        self.server.finish()
        self.wait_run_state(run_id, "succeeded")
        wait_for(lambda: self.message_state(second) == "completed", message="done")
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

    def test_pr_notices_wait_for_the_boundary_without_holding_later_messages(
        self,
    ) -> None:
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        run_id = self.running_turn(first)
        # Two PR event notices arrive during the turn through the watcher's
        # send and the real wake delivery, then an operator message and a
        # finished job's result.
        notice_one_wake, notice_one = self.pr_notice(7)
        notice_two_wake, notice_two = self.pr_notice(8)
        operator = self.prompt(conversation, "operator follow-up")
        job_wake, job = self.job_wake(conversation)
        self.assertLess(notice_two, operator)
        broker.notify()
        wait_for(
            lambda: self.steer_state(operator) == "delivered"
            and self.steer_state(job) == "delivered",
            message="operator message and job result steered",
        )
        # Both joined the running turn, in their order; the notices did not.
        self.assertEqual(
            self.steered_texts(), ["operator follow-up", self.body(job)]
        )
        for notice in (notice_one, notice_two):
            self.assertIsNone(self.steer_state(notice))
            self.assertEqual(self.message_state(notice), "queued")
            self.assertEqual(self.outbox_state(notice), "pending")

        self.server.finish()
        self.wait_run_state(run_id, "succeeded")
        wait_for(lambda: self.message_state(job) == "completed", message="job done")
        # At the boundary the notices run, oldest first, each in its own
        # turn: a notice is never steered, not even into another notice's.
        notice_one_run = self.running_turn(notice_one)
        broker.notify()
        time.sleep(0.3)
        self.assertIsNone(self.steer_state(notice_two))
        self.assertEqual(len(self.server.calls("turn/steer")), 2)
        self.server.finish()
        self.wait_run_state(notice_one_run, "succeeded")
        notice_two_run = self.running_turn(notice_two)
        self.assertGreater(notice_two_run, notice_one_run)
        self.server.finish()
        self.wait_run_state(notice_two_run, "succeeded")
        self.assertTrue(broker.wait_idle(3))

        starts = self.starts()
        self.assertEqual(
            starts, ["long task", self.body(notice_one), self.body(notice_two)]
        )
        for wake_id, own_run in (
            (notice_one_wake, notice_one_run),
            (notice_two_wake, notice_two_run),
        ):
            receipt = self.row(
                "SELECT settled_at,blocked_reason FROM engine_wake_receipts "
                "WHERE message_id=?",
                wake_id,
            )
            self.assertIsNotNone(receipt["settled_at"])
            self.assertIsNone(receipt["blocked_reason"])
        ledger = self.row(
            "SELECT wake_state,turn_run_id FROM runs WHERE message_id=?", job_wake
        )
        self.assertEqual((ledger["wake_state"], ledger["turn_run_id"]), ("consumed", run_id))
        self.evidence(
            "pr_notices_and_operator_message",
            {
                "turn_start": starts,
                "turn_steer": self.steered_texts(),
                "messages": [dict(r) for r in self.rows(
                    "SELECT message_id,sender_kind,state FROM conversation_messages "
                    "ORDER BY message_id")],
                "runs": [dict(r) for r in self.rows(
                    "SELECT run_id,trigger_message_id,state FROM conversation_runs")],
            },
        )

    def test_a_pr_notice_is_known_by_provenance_not_by_its_text(self) -> None:
        conversation, _first, run_id = self.add_live_run(
            state="running", runner_ref="turn-1", expired=False
        )
        store = conversation_broker.BrokerStore(self.db_path)

        def candidate() -> int | None:
            found = store.steer_candidate(run_id, "dead-broker", "turn-1")
            return found.message_id if found else None

        def cancel(message_id: int) -> None:
            con = self.connect()
            con.execute(
                "UPDATE conversation_messages SET state='cancelled',"
                "completed_at=datetime('now') WHERE message_id=?",
                (message_id,),
            )
            con.execute(
                "UPDATE conversation_outbox SET state='cancelled' WHERE message_id=?",
                (message_id,),
            )
            con.commit()
            con.close()

        # A notification keyed by something other than the PR watcher reads
        # like a PR notice but is not one: it holds the queue as before.
        _wake, lookalike = self.engine_wake(
            conversation,
            kind="notification",
            key="engine-notice:1",
            body="GitHub PR event: repository=o/r, number=7, event=red.",
        )
        operator = self.prompt(conversation, "after the lookalike")
        self.assertIsNone(candidate())
        cancel(lookalike)
        self.assertEqual(candidate(), operator)
        cancel(operator)

        # A watcher-keyed notice whose text says nothing about a PR is one:
        # it waits for the boundary and lets the next message through.
        _wake, notice = self.engine_wake(
            conversation,
            kind="notification",
            key="pr-transition:quiet:shell:1",
            body="Something happened.",
        )
        behind = self.prompt(conversation, "behind the notice")
        self.assertEqual(candidate(), behind)
        cancel(behind)

        # Real barriers behind a notice still hold: a manual compact request.
        con = self.connect()
        compact = con.execute(
            "INSERT INTO conversation_messages (conversation_id,sender_kind,"
            "sender_ref,message_kind,body,idempotency_key,request_hash,state) "
            "VALUES (?,'engine','compact-button','control','/compact',"
            "'compact-1','hash-compact-1','queued')",
            (conversation,),
        ).lastrowid
        con.execute(
            "INSERT INTO conversation_outbox (conversation_id,message_id) VALUES (?,?)",
            (conversation, compact),
        )
        con.commit()
        con.close()
        self.prompt(conversation, "behind the compact request")
        self.assertIsNone(candidate())
        self.assertEqual(self.message_state(notice), "queued")

    def test_no_number_of_waiting_notices_blocks_the_next_message(self) -> None:
        """Review 617: 256 queued PR notices ahead of an operator message."""
        conversation, _first, run_id = self.add_live_run(
            state="running", runner_ref="turn-1", expired=False
        )
        store = conversation_broker.BrokerStore(self.db_path)
        for n in range(300):
            self.engine_wake(
                conversation,
                kind="notification",
                key=f"pr-transition:{n}:shell:1",
                body=f"PR transition {n}",
            )
        operator = self.prompt(conversation, "operator after 300 notices")
        _wake, job = self.job_wake(conversation)
        found = store.steer_candidate(run_id, "dead-broker", "turn-1")
        self.assertEqual(found.message_id if found else None, operator)
        # Behind the notices, a real barrier still holds everything after it.
        con = self.connect()
        con.execute(
            "UPDATE conversation_messages SET state='cancelled',"
            "completed_at=datetime('now') WHERE message_id=?",
            (operator,),
        )
        con.execute(
            "UPDATE conversation_outbox SET state='cancelled' WHERE message_id=?",
            (operator,),
        )
        compact = con.execute(
            "INSERT INTO conversation_messages (conversation_id,sender_kind,"
            "sender_ref,message_kind,body,idempotency_key,request_hash,state) "
            "VALUES (?,'engine','compact-button','control','/compact',"
            "'compact-1','hash-compact-1','queued')",
            (conversation,),
        ).lastrowid
        con.execute(
            "INSERT INTO conversation_outbox (conversation_id,message_id) VALUES (?,?)",
            (conversation, compact),
        )
        con.commit()
        con.close()
        found = store.steer_candidate(run_id, "dead-broker", "turn-1")
        self.assertEqual(found.message_id if found else None, job)
        self.prompt(conversation, "behind the compact request")
        con = self.connect()
        con.execute(
            "UPDATE conversation_messages SET state='cancelled',"
            "completed_at=datetime('now') WHERE message_id=?",
            (job,),
        )
        con.execute(
            "UPDATE conversation_outbox SET state='cancelled' WHERE message_id=?",
            (job,),
        )
        con.commit()
        con.close()
        self.assertIsNone(store.steer_candidate(run_id, "dead-broker", "turn-1"))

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
        # Codex and Claude steer (Claude only on a verified build, between
        # tool calls: tests/test_conversation_claude_steer.py).
        self.assertTrue(CodexAdapter.live_steering)
        self.assertTrue(ClaudeAdapter.live_steering)
        for adapter in (KimiAdapter, OpenCodeAdapter):
            self.assertFalse(adapter.live_steering, adapter.__name__)
        self.assertFalse(getattr(FakeAdapter(), "live_steering", False))
        # The shared hooks default to Codex's behaviour.
        codex = CodexAdapter(rpc=self.server)
        self.assertTrue(codex.steer_window(None))
        self.assertFalse(codex.steer_pending(None))
        self.assertTrue(codex.steer_ref(7).startswith("subfloor-steer-7-"))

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

    def test_stop_returns_unread_steers_to_the_queue_once(self) -> None:
        """Job 614 on Codex 0.155.1: both steers answered during a tool,
        Stop, and the interrupted turn's record held only its trigger."""
        self.server.auto_read = False
        conversation = self.add_conversation()
        first = self.prompt(conversation, "INITIAL unique synthetic task")
        broker = self.start()
        run_id = self.running_turn(first)
        operator = self.prompt(conversation, "OPERATOR unique follow-up while tool runs")
        job_wake, job = self.job_wake(conversation)
        broker.notify()
        wait_for(
            lambda: self.steer_state(operator) == "acknowledged"
            and self.steer_state(job) == "acknowledged",
            message="both steers answered",
        )
        self.reconcile_wakes()
        ledger = self.row(
            "SELECT wake_state,turn_run_id FROM runs WHERE message_id=?", job_wake
        )
        self.assertEqual((ledger["wake_state"], ledger["turn_run_id"]), ("enqueued", None))

        broker.interrupt(run_id)
        self.wait_run_state(run_id, "cancelled")
        self.assertEqual(
            self.server.recorded("turn-1")[1:], [], "the turn read neither input"
        )
        self.assertEqual(self.message_state(first), "cancelled")
        # Both go back to the queue exactly as Stop leaves any queued message:
        # no phantom consumption, no failure, the wake not blocked.
        for message in (operator, job):
            self.assertEqual(self.steer_state(message), "declined")
            self.assertIn(self.message_state(message), {"queued", "running"})
        types = self.event_types(conversation)
        self.assertNotIn("message.steered", types)
        self.assertNotIn("message.steer.failed", types)
        receipt = self.row(
            "SELECT settled_at,blocked_reason FROM engine_wake_receipts "
            "WHERE message_id=?",
            job_wake,
        )
        self.assertIsNone(receipt["blocked_reason"])
        self.reconcile_wakes()
        self.assertEqual(
            self.row("SELECT wake_state FROM runs WHERE message_id=?", job_wake)[
                "wake_state"
            ],
            "enqueued",
        )

        # Each then runs once, in order, as its own turn; neither is steered
        # again.
        operator_run = self.running_turn(operator)
        broker.notify()
        time.sleep(0.3)
        self.assertEqual(len(self.server.calls("turn/steer")), 2)
        self.server.finish()
        self.wait_run_state(operator_run, "succeeded")
        job_run = self.running_turn(job)
        self.server.finish()
        self.wait_run_state(job_run, "succeeded")
        self.assertTrue(broker.wait_idle(3))
        self.assertEqual(
            self.starts(),
            [
                "INITIAL unique synthetic task",
                "OPERATOR unique follow-up while tool runs",
                self.body(job),
            ],
        )
        self.assertEqual(self.message_state(operator), "completed")
        self.assertEqual(self.message_state(job), "completed")
        wait_for(
            lambda: self.row(
                "SELECT wake_state FROM runs WHERE message_id=?", job_wake
            )["wake_state"]
            == "consumed",
            message="job result consumed by its own turn",
        )
        self.assertEqual(
            self.row("SELECT turn_run_id FROM runs WHERE message_id=?", job_wake)[
                "turn_run_id"
            ],
            job_run,
        )
        self.evidence(
            "stop_returns_unread_steers",
            {
                "protocol": self.server.requests,
                "steers": [dict(r) for r in self.rows(
                    "SELECT message_id,run_id,state,client_ref,detail "
                    "FROM conversation_steers")],
                "messages": [dict(r) for r in self.rows(
                    "SELECT message_id,state FROM conversation_messages")],
                "runs": [dict(r) for r in self.rows(
                    "SELECT run_id,trigger_message_id,state FROM conversation_runs")],
            },
        )

    def test_stop_ends_read_input_with_the_turn_and_returns_the_unread(self) -> None:
        # The same text three times: only the client id tells them apart.
        self.server.auto_read = False
        conversation = self.add_conversation()
        first = self.prompt(conversation, "again")
        broker = self.start()
        run_id = self.running_turn(first)
        read = self.prompt(conversation, "again")
        unread = self.prompt(conversation, "again")
        broker.notify()
        wait_for(
            lambda: self.steer_state(unread) == "acknowledged", message="both answered"
        )
        refs = [call["clientUserMessageId"] for call in self.server.calls("turn/steer")]
        self.assertEqual(len(set(refs)), 2)
        # The turn reads the first steered input only, then is stopped.
        self.assertEqual(self.server.read_input(1), 1)
        wait_for(lambda: self.steer_state(read) == "delivered", message="read")
        broker.interrupt(run_id)
        self.wait_run_state(run_id, "cancelled")
        self.assertEqual(
            [ref for ref, _text in self.server.recorded("turn-1")[1:]], refs[:1]
        )
        self.assertEqual(self.message_state(read), "cancelled")
        self.assertEqual(self.steer_state(unread), "declined")
        unread_run = self.running_turn(unread)
        self.server.finish()
        self.wait_run_state(unread_run, "succeeded")
        self.assertEqual(self.message_state(unread), "completed")
        self.assertEqual(self.starts(), ["again", "again"])
        self.assertEqual(len(self.server.calls("turn/steer")), 2)

    def test_close_cancels_held_steers_and_never_revives_them(self) -> None:
        import conversation_routes

        self.server.auto_read = False
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        run_id = self.running_turn(first)
        read = self.prompt(conversation, "read after close")
        unread = self.prompt(conversation, "never read")
        broker.notify()
        wait_for(lambda: self.steer_state(unread) == "acknowledged", message="ack")
        con = db_driver.connect(str(self.db_path))
        try:
            with db_driver.write_transaction(con, "test.close"):
                conversation_routes._begin_close(con, conversation, "running")
        finally:
            con.close()
        for message in (read, unread):
            self.assertEqual(self.message_state(message), "cancelled")
            self.assertEqual(self.outbox_state(message), "cancelled")
        # The turn still reads one input before it ends; the other is
        # proven unread. Neither is revived or run again.
        self.server.read_input(1)
        wait_for(lambda: self.steer_state(read) == "delivered", message="read")
        broker.interrupt(run_id)
        self.wait_run_state(run_id, "cancelled")
        self.assertTrue(broker.wait_idle(3))
        self.assertEqual(self.steer_state(unread), "declined")
        for message in (read, unread):
            self.assertEqual(self.message_state(message), "cancelled")
            self.assertEqual(self.outbox_state(message), "cancelled")
        self.assertEqual(self.starts(), ["long task"])
        self.assertNotIn("message.steered", self.event_types(conversation))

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
        # The live item is lost too: only the turn's record shows the read.
        self.server.live_items = False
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

    def test_lost_answer_then_stop_before_the_read_is_queued_once(self) -> None:
        conversation, run_id, second, third = self._lost_answer("lost_after")
        self.brokers[0].interrupt(run_id)
        self.wait_run_state(run_id, "cancelled")
        self.assertEqual(self.steer_state(second), "declined")
        # It runs once as its own turn, and ``third`` behind it may join it.
        self.server.steer_mode = "accept"
        next_run = self.running_turn(second)
        wait_for(lambda: self.steer_state(third) == "delivered", message="third")
        self.server.finish()
        self.wait_run_state(next_run, "succeeded")
        wait_for(lambda: self.message_state(third) == "completed", message="done")
        self.assertEqual(self.message_state(second), "completed")
        self.assertEqual(self.starts(), ["long task", "maybe delivered"])
        self.assertEqual(self.steered_texts(), ["maybe delivered", "behind it"])

    def _stop_with_unknown_record(self, **server) -> tuple[str, int]:
        """Stop a turn holding an unread steer whose record proves nothing."""
        self.server.auto_read = False
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        run_id = self.running_turn(first)
        second = self.prompt(conversation, "maybe read")
        broker.notify()
        wait_for(lambda: self.steer_state(second) == "acknowledged", message="ack")
        for name, value in server.items():
            setattr(self.server, name, value)
        broker.interrupt(run_id)
        self.wait_run_state(run_id, "cancelled")
        wait_for(lambda: self.message_state(second) == "failed", message="failed")
        self.assertEqual(self.steer_state(second), "unknown")
        self.assertEqual(self.outbox_state(second), "cancelled")
        self.assertIn("message.steer.failed", self.event_types(conversation))
        self.assertTrue(broker.wait_idle(3))
        self.assertEqual(self.starts(), ["long task"])
        return conversation, second

    def test_unreadable_history_is_no_proof_of_absence(self) -> None:
        self._stop_with_unknown_record(read_fails=True)

    def test_a_still_running_record_is_no_proof_of_absence(self) -> None:
        self._stop_with_unknown_record(record={"status": "inProgress"})

    def test_a_summary_record_is_no_proof_of_absence(self) -> None:
        self._stop_with_unknown_record(record={"itemsView": "notLoaded", "items": []})

    def test_a_record_without_client_ids_is_no_proof_of_absence(self) -> None:
        self._stop_with_unknown_record(strip_ids=True)

    def test_unprovable_delivery_fails_the_message_and_never_resends(self) -> None:
        conversation, run_id, second, third = self._lost_answer("lost_after")
        self.server.live_items = False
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


class TranscriptPagingTest(LiveSteerCase):
    """Review 623: pages stay bounded, reach every prompt once, keep the
    newest reply on the default page, and merge in the browser."""

    def _check_every_item_once(self, snapshots: list[dict], prompts: list[int]):
        users = [
            item["message_id"]
            for page in snapshots
            for item in page["items"]
            if item["kind"] == "user"
        ]
        self.assertEqual(sorted(users), sorted(prompts))
        ids = [item["item_id"] for page in snapshots for item in page["items"]]
        self.assertEqual(len(ids), len(set(ids)))
        return users

    def test_a_burst_of_notices_with_long_replies_pages_every_prompt_once(self) -> None:
        import conversation_routes

        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        host = self.running_turn(first)
        notices = [self.pr_notice(n)[1] for n in range(30)]
        followups = [self.prompt(conversation, f"follow-up {n}") for n in range(21)]
        broker.notify()
        wait_for(
            lambda: all(self.steer_state(m) == "delivered" for m in followups),
            timeout=15,
            message="every follow-up read",
        )
        self.server.finish()
        self.wait_run_state(host, "succeeded")
        runs = []
        for notice in notices:
            run = self.running_turn(notice)
            runs.append(run)
            for _ in range(5):
                self.server.emit(
                    "item/agentMessage/delta",
                    {"turnId": self.server.active, "delta": "reply details " * 300},
                )
            self.server.finish()
            self.wait_run_state(run, "succeeded", timeout=10)
        self.assertTrue(broker.wait_idle(4))
        snapshots = self.transcript_snapshots(conversation)
        self._check_every_item_once(snapshots, [first, *notices, *followups])
        replies = {
            item["run_id"]
            for page in snapshots
            for item in page["items"]
            if item["kind"] == "assistant"
        }
        self.assertTrue(set(runs) <= replies)
        newest = snapshots[0]
        page_users = [i["message_id"] for i in newest["items"] if i["kind"] == "user"]
        # The page's twenty newest prompts and the newest reply's owner only.
        self.assertEqual(
            page_users, sorted([notices[-1], *followups[-20:]])
        )
        self.assertIn(
            runs[-1],
            [i["run_id"] for i in newest["items"] if i["kind"] == "assistant"],
        )
        self.assertNotIn(notices[-1], [
            item["message_id"]
            for page in snapshots[1:]
            for item in page["items"]
            if item["kind"] == "user"
        ])
        # Under a response budget too small for the page, the oldest turns
        # go first and the promoted one with the newest reply stays.
        limits = conversation_routes.TranscriptLimits(
            max_response_bytes=conversation_routes._transcript_size(newest) - 2000
        )
        bounded = self.transcript_snapshots(conversation, limits)[0]
        self.assertEqual(bounded["truncation"]["reason"], "response_byte_limit")
        bounded_users = [
            i["message_id"] for i in bounded["items"] if i["kind"] == "user"
        ]
        self.assertIn(notices[-1], bounded_users)
        self.assertIn(
            runs[-1],
            [i["run_id"] for i in bounded["items"] if i["kind"] == "assistant"],
        )
        self.assertLess(len(bounded_users), len(page_users))
        self.evidence(
            "burst_pages",
            [
                {
                    "users": [i["message_id"] for i in page["items"] if i["kind"] == "user"],
                    "bytes": conversation_routes._transcript_size(page),
                    "truncation": page["truncation"],
                }
                for page in snapshots
            ],
        )

    def test_a_running_notice_reply_shows_over_a_queued_tail(self) -> None:
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        host = self.running_turn(first)
        _wake, notice = self.pr_notice(1)
        followups = [self.prompt(conversation, f"follow-up {n}") for n in range(21)]
        tail = [self.pr_notice(n + 2)[1] for n in range(21)]
        broker.notify()
        wait_for(
            lambda: all(self.steer_state(m) == "delivered" for m in followups),
            timeout=15,
            message="every follow-up read",
        )
        self.server.finish()
        self.wait_run_state(host, "succeeded")
        run = self.running_turn(notice)
        wait_for(
            lambda: self.event_types(conversation).count("assistant.delta") == 23,
            message="the notice's reply",
        )
        snapshots = self.transcript_snapshots(conversation)
        newest = snapshots[0]
        self.assertIn(
            run, [i["run_id"] for i in newest["items"] if i["kind"] == "assistant"]
        )
        self.assertIn(
            notice, [i["message_id"] for i in newest["items"] if i["kind"] == "user"]
        )
        self._check_every_item_once(snapshots, [first, notice, *followups, *tail])
        self.server.finish()
        self.wait_run_state(run, "succeeded")

    @unittest.skipIf(shutil.which("node") is None, "node is required")
    def test_the_browser_merges_interleaved_pages_in_event_order(self) -> None:
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        host = self.running_turn(first)
        _wake, notice = self.pr_notice(7)
        followups = [self.prompt(conversation, f"follow-up {n}") for n in range(21)]
        broker.notify()
        wait_for(
            lambda: all(self.steer_state(m) == "delivered" for m in followups),
            timeout=15,
            message="every follow-up read",
        )
        self.server.finish()
        self.wait_run_state(host, "succeeded")
        run = self.running_turn(notice)
        wait_for(
            lambda: self.event_types(conversation).count("assistant.delta") == 23,
            message="the notice's reply",
        )
        results = {}
        for state in ("running", "completed"):
            snapshots = self.transcript_snapshots(conversation)
            self.assertGreater(len(snapshots), 1, state)
            merged = self.browser_merge(snapshots)
            self.assertIsNone(merged["error"], state)
            self.assertIsNone(merged["olderCursor"], state)
            self.assertEqual(merged["sequences"], sorted(merged["sequences"]), state)
            self.assertEqual(
                sorted(merged["order"]),
                sorted(i["item_id"] for page in snapshots for i in page["items"]),
                state,
            )
            self.assertEqual(merged["order"][-1].split(":")[1], str(run), state)
            results[state] = merged
            if state == "running":
                self.server.finish()
                self.wait_run_state(run, "succeeded")
        self.evidence("browser_merge_notice", results)

    @unittest.skipIf(shutil.which("node") is None, "node is required")
    def test_the_browser_merges_pages_of_unprovable_steers(self) -> None:
        self.server.auto_read = False
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        host = self.running_turn(first)
        followups = [self.prompt(conversation, f"follow-up {n}") for n in range(21)]
        broker.notify()
        wait_for(
            lambda: all(self.steer_state(m) == "acknowledged" for m in followups),
            timeout=15,
            message="every follow-up acknowledged",
        )
        self.server.read_fails = True
        broker.interrupt(host)
        self.wait_run_state(host, "cancelled")
        snapshots = self.transcript_snapshots(conversation)
        self.assertGreater(len(snapshots), 1)
        merged = self.browser_merge(snapshots)
        self.assertIsNone(merged["error"])
        self.assertEqual(merged["sequences"], sorted(merged["sequences"]))
        failures = [
            item["item_id"]
            for page in snapshots
            for item in page["items"]
            if item.get("activity_type") == "message.steer.failed"
        ]
        self.assertEqual(len(failures), 21)
        self.assertTrue(set(failures) <= set(merged["order"]))
        self.evidence("browser_merge_unprovable", merged)


PLAYWRIGHT = ENGINE / "browser" / "node_modules" / "playwright"
CHROMIUM = (
    shutil.which("chromium")
    or shutil.which("chromium-browser")
    or shutil.which("google-chrome")
)

# Drives the real chat page (index.html, app.js, style.css) in Chromium. The
# network is stubbed from a fixture of real API projections taken per phase;
# a fake EventSource replays the real stream batches.
LIVE_BROWSER_DRIVER = r"""
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require(process.argv[1]);
const fixture = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const ui = process.argv[4];
const types = {'.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css'};
(async () => {
  const browser = await chromium.launch({executablePath: process.argv[2], headless: true});
  const results = {};
  try {
    for (const session of fixture.sessions) {
      const page = await browser.newPage();
      const errors = [];
      const requests = [];
      let phase = 0;
      let pending = 0;
      let slow = 0;
      page.on('pageerror', (error) => errors.push(String(error)));
      await page.addInitScript(() => {
        window.__streams = [];
        window.EventSource = class {
          constructor(url) {
            this.url = url; this.readyState = 1; this.listeners = {};
            window.__streams.push(this);
            setTimeout(() => this.onopen && this.onopen(), 0);
          }
          addEventListener(type, handler) { (this.listeners[type] ||= []).push(handler); }
          close() { this.readyState = 2; }
        };
        window.__emit = (events) => {
          const stream = window.__streams.filter((s) => s.readyState !== 2).at(-1);
          for (const event of events)
            for (const handler of stream.listeners[event.event_type] || [])
              handler({data: JSON.stringify(event)});
        };
      });
      const reply = (route, status, body) => route.fulfill({
        status, contentType: 'application/json', body: JSON.stringify(body)});
      await page.route('**/*', async (route) => {
        const url = new URL(route.request().url());
        if (!url.pathname.startsWith('/api/')) {
          const file = path.join(ui, url.pathname === '/' ? 'index.html' : url.pathname);
          if (!fs.existsSync(file)) return route.fulfill({status: 404, body: ''});
          let body = fs.readFileSync(file);
          // The held-event bound, made small so a few events exceed it.
          if (session.replayLimit && url.pathname === '/app.js')
            body = String(body).replace('const CHAT_RECONCILE_REPLAY_MAX = 2048;',
              `const CHAT_RECONCILE_REPLAY_MAX = ${session.replayLimit};`);
          return route.fulfill({status: 200, body,
            contentType: types[path.extname(file)] || 'application/octet-stream'});
        }
        const api = fixture.phases[session.scenario][phase];
        const name = url.pathname.slice(4);
        // The chat's own reads may answer after the stream has moved on, as
        // they do on a busy page: the session says by how much.
        const late = session.lateChatReads && (
          name === `/conversations/${api.conversation.conversation_id}`
          || name === `/conversations/${api.conversation.conversation_id}/messages`);
        if (late) {
          slow += 1;
          await new Promise((resolve) => setTimeout(resolve, session.lateChatReads));
          slow -= 1;
        }
        pending += 1;
        try {
          requests.push(name + url.search);
          if (name === '/health') return await reply(route, 200, {repo: 'fixture'});
          if (name === '/flavor-defaults') return await reply(route, 200, {harness_status: {
            codex: {installed: true, enabled: true, healthy: true, surfaces: {browser: true}}}});
          if (name === `/conversations/${api.conversation.conversation_id}`)
            return await reply(route, 200, api.conversation);
          if (name === `/conversations/${api.conversation.conversation_id}/messages`)
            return await reply(route, 200, {items: api.messages, next_cursor: null});
          if (name === `/conversations/${api.conversation.conversation_id}/transcript`) {
            const cursor = url.searchParams.get('cursor');
            if (!cursor && session.overtake === phase) {
              // The stream overtakes this read: the next phase arrives and is
              // drawn before the read answers with the window it took first.
              phase += 1;
              await page.evaluate((events) => window.__emit(events),
                fixture.phases[session.scenario][phase].events);
              await page.evaluate(() => new Promise((resolve) =>
                requestAnimationFrame(() => requestAnimationFrame(resolve))));
              await new Promise((resolve) => setTimeout(resolve, 100));
            }
            if (!cursor) return await reply(route, 200, api.fresh);
            if (api.pages[cursor]) return await reply(route, 200, api.pages[cursor]);
            return await reply(route, 422, {error: {code: 'CURSOR_INVALID', message: 'unknown cursor'}});
          }
          return await reply(route, 404, {error: {code: 'NOT_FOUND', message: name}});
        } finally { pending -= 1; }
      });
      await page.goto('http://subfloor.test/');
      await page.waitForFunction(() => typeof chatRenderOpen === 'function');
      await page.waitForTimeout(200);
      errors.length = 0;
      const settle = async (label) => {
        let quiet = 0;
        for (let tries = 0; tries < 400 && quiet < 10; tries += 1) {
          const busy = pending > 0 || await page.evaluate(() =>
            /Loading/.test(document.querySelector('#fixture-chat .chat-transcript-history')?.textContent || ''));
          quiet = busy ? 0 : quiet + 1;
          await page.waitForTimeout(20);
        }
        if (quiet < 10) throw new Error(`${label}: page never settled`);
      };
      const initial = fixture.phases[session.scenario][0];
      await page.evaluate(({conversation, snapshot}) => {
        const host = document.createElement('section');
        host.id = 'fixture-chat';
        document.body.append(host);
        window.__reads = new AbortController();
        chatRenderOpen(host, conversation, snapshot, window.__reads.signal);
      }, {conversation: initial.conversation, snapshot: initial.snapshot});
      await settle('open');
      const checks = [];
      for (const step of session.steps) {
        if (step.lateReads) {
          for (let tries = 0; tries < 400 && slow > 0; tries += 1)
            await page.waitForTimeout(20);
          await settle('late reads');
        } else if (step.emit !== undefined) {
          phase = step.emit;
          // One event at a time with frames drawn between them, as a stream
          // delivers them: each one is painted before the next arrives. A
          // batch arrives within one frame and is drawn once.
          const events = fixture.phases[session.scenario][phase].events;
          for (const group of step.batch ? [events] : events.map((event) => [event])) {
            await page.evaluate((events) => window.__emit(events), group);
            await page.evaluate(() => new Promise((resolve) =>
              requestAnimationFrame(() => requestAnimationFrame(resolve))));
          }
          await settle(`emit ${phase}`);
        } else if (step.resume) {
          // A reopened stream: the server, now at its latest phase, sends
          // every event after the sequence it was opened from.
          phase = fixture.phases[session.scenario].length - 1;
          const url = await page.evaluate(() => window.__streams.at(-1).url);
          const after = Number(new URL(url, 'http://subfloor.test').searchParams.get('after'));
          const seen = new Set();
          for (const event of fixture.phases[session.scenario].flatMap((p) => p.events || [])) {
            if (event.sequence <= after || seen.has(event.sequence)) continue;
            seen.add(event.sequence);
            await page.evaluate((events) => window.__emit(events), [event]);
            await page.evaluate(() => new Promise((resolve) =>
              requestAnimationFrame(() => requestAnimationFrame(resolve))));
          }
          await settle('resume');
        } else if (step.loadOlder) {
          const before = requests.length;
          await page.locator('#fixture-chat .chat-transcript-history').click();
          await settle('load earlier');
          checks.push({label: `requests:${step.loadOlder}`, requests: requests.slice(before)});
        } else if (step.check) {
          checks.push({label: step.check, phase, ...(await page.evaluate(() => {
            const transcript = document.querySelector('#fixture-chat .chat-transcript');
            const history = transcript.querySelector('.chat-transcript-history');
            return {
              items: [...transcript.querySelectorAll(':scope > [data-item-id]')].map((node) => ({
                id: node.dataset.itemId,
                text: (node.querySelector('.chat-assistant-body, .chat-activity-text')
                  || node).textContent.trim(),
              })),
              children: [...transcript.children].map((node) =>
                node.dataset.itemId || node.className),
              history: history ? history.textContent : null,
              historyError: history ? history.title : null,
              state: transcript.dataset.conversationState,
              streams: window.__streams.map((stream) => stream.url),
            };
          }))});
        }
      }
      results[session.name] = {checks, errors, requests};
      await page.close();
    }
    console.log(JSON.stringify(results));
  } finally { await browser.close(); }
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""


@unittest.skipUnless(
    shutil.which("node") and CHROMIUM and PLAYWRIGHT.is_dir(),
    "Chromium and the browser package's Playwright are required",
)
class LiveBrowserTest(LiveSteerCase):
    """Review 633: the chat page itself (production app.js in Chromium, real
    DOM) against the real transcript and event projections."""

    def api_phase(self, conversation: str, after: int, cursors=()) -> dict:
        """What the API serves now: the default page, every older page any
        known cursor reaches, the chat, and the stream since ``after``."""
        import conversation_routes

        con = db_driver.connect(str(self.db_path))
        try:
            fresh = conversation_routes._transcript_projection(
                con, conversation, owner_user_id=1
            )
            pages: dict[str, dict] = {}
            queue = [c for c in (*cursors, fresh["older_cursor"]) if c]
            while queue:
                cursor = queue.pop()
                if cursor in pages:
                    continue
                pages[cursor] = conversation_routes._transcript_projection(
                    con, conversation, owner_user_id=1, cursor=cursor
                )
                if pages[cursor]["older_cursor"]:
                    queue.append(pages[cursor]["older_cursor"])
            detail = conversation_routes._conversation_projection(
                conversation_routes._conversation_row(con, conversation, 1)
            )
            messages = [
                conversation_routes._message_projection(row)
                for row in con.execute(
                    "SELECT * FROM conversation_messages WHERE conversation_id=? "
                    "ORDER BY message_id DESC LIMIT 100",
                    (conversation,),
                )
            ]
        finally:
            con.close()
        events = []
        with mock.patch.object(conversation_routes, "DB_PATH", self.db_path):
            while True:
                batch = conversation_routes._event_batch(conversation, after)
                if not batch:
                    break
                events.extend(batch)
                after = batch[-1]["sequence"]
        detail.setdefault("shell", {"shortname": "dev", "display_name": "Dev", "shell_id": 1})
        return {
            "snapshot": fresh,
            "fresh": fresh,
            "pages": pages,
            "conversation": detail,
            "messages": messages,
            "events": events,
            "through": after,
        }

    @staticmethod
    def expected(phase: dict) -> list[str]:
        """Every item of the default page and its older pages, in event order."""
        items, cursor = {}, None
        page = phase["fresh"]
        while True:
            for item in page["items"]:
                items.setdefault(item["item_id"], item)
            cursor = page["older_cursor"]
            if not cursor:
                break
            page = phase["pages"][cursor]
        return [
            item["item_id"]
            for item in sorted(
                items.values(), key=lambda i: (i["order_sequence"], i["item_id"])
            )
        ]

    def drive(self, phases: dict, sessions: list[dict]) -> dict:
        fixture = Path(self.worktree).parent / "live-browser-fixture.json"
        fixture.write_text(json.dumps({"phases": phases, "sessions": sessions}))
        proc = subprocess.run(
            ["node", "-e", LIVE_BROWSER_DRIVER, str(PLAYWRIGHT), CHROMIUM,
             str(fixture), str(ENGINE / "ui")],
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-4000:] + proc.stdout[-2000:])
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_earlier_history_loads_after_a_deferred_notice_replies_live(self) -> None:
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        host = self.running_turn(first)
        _wake, notice = self.pr_notice(7)
        followups = [self.prompt(conversation, f"follow-up {n}") for n in range(21)]
        broker.notify()
        wait_for(
            lambda: all(self.steer_state(m) == "delivered" for m in followups),
            timeout=15,
            message="every follow-up read",
        )
        wait_for(
            lambda: self.event_types(conversation).count("assistant.delta") == 22,
            message="host replies",
        )
        opened = self.api_phase(conversation, 10**9)
        opened_cursor = opened["fresh"]["older_cursor"]
        self.assertNotIn(
            f"message:{notice}", [i["item_id"] for i in opened["fresh"]["items"]]
        )
        self.server.finish()
        self.wait_run_state(host, "succeeded")
        run = self.running_turn(notice)
        wait_for(
            lambda: self.event_types(conversation).count("assistant.delta") == 23,
            message="the notice's reply",
        )
        live = self.api_phase(
            conversation, opened["fresh"]["through_sequence"], [opened_cursor]
        )
        self.server.finish()
        self.wait_run_state(run, "succeeded")
        self.assertTrue(broker.wait_idle(3))
        done = self.api_phase(
            conversation, live["fresh"]["through_sequence"],
            [opened_cursor, live["fresh"]["older_cursor"]],
        )
        # Live through completion without a reload: the stream carries both.
        done_direct = dict(done, events=live["events"] + done["events"])
        reply = next(
            i for i in done["fresh"]["items"]
            if i["kind"] == "assistant" and i["run_id"] == run
        )
        # The cursor read before the notice ran still reaches its page.
        self.assertIn(
            reply["item_id"],
            [i["item_id"] for i in live["pages"][opened_cursor]["items"]],
        )
        results = self.drive(
            {"notice": [opened, live, done], "notice_direct": [opened, done_direct]},
            [
                {"name": "during", "scenario": "notice", "steps": [
                    {"emit": 1}, {"check": "live reply"}, {"loadOlder": "during"},
                    {"check": "during"}, {"emit": 2}, {"check": "completed"},
                ]},
                {"name": "after", "scenario": "notice_direct", "steps": [
                    {"emit": 1}, {"loadOlder": "after"}, {"check": "after"},
                ]},
            ],
        )
        self.evidence("live_browser_notice_history", results)
        during = {c["label"]: c for c in results["during"]["checks"]}
        after = {c["label"]: c for c in results["after"]["checks"]}
        self.assertEqual(results["during"]["errors"], [])
        self.assertEqual(results["after"]["errors"], [])
        # Before the load the live reply is shown (its prompt is older).
        self.assertIn(reply["item_id"], [i["id"] for i in during["live reply"]["items"]])
        for label, check, phase in (
            ("during", during["during"], live),
            ("completed", during["completed"], done),
            ("after", after["after"], done),
        ):
            ids = [item["id"] for item in check["items"]]
            self.assertEqual(len(ids), len(set(ids)), label)
            self.assertEqual(ids, self.expected(phase), label)
            self.assertEqual(
                [c for c in check["children"] if c.startswith(("message:", "run:", "event:"))],
                ids, label,
            )
            self.assertIsNone(check["history"], label)
            texts = {item["id"]: item["text"] for item in check["items"]}
            self.assertIn(f"message:{first}", texts, label)
            self.assertIn(f"message:{notice}", texts, label)
        self.assertEqual(
            during["completed"]["items"][-1]["text"], reply["text"].strip()
        )
        # One fresh window and the older page from its cursor: bounded.
        for check in (during["requests:during"], after["requests:after"]):
            reads = [r for r in check["requests"] if "/transcript" in r]
            self.assertEqual(len([r for r in reads if "cursor=" not in r]), 1, reads)
            self.assertLessEqual(len(reads), 3, reads)

    def test_a_steered_message_moves_after_the_reply_the_turn_gave_first(self) -> None:
        self.server.auto_read = False
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        host = self.running_turn(first)
        wait_for(
            lambda: self.event_types(conversation).count("assistant.delta") == 1,
            message="first reply persisted",
        )
        second = self.prompt(conversation, "follow up")
        broker.notify()
        wait_for(lambda: self.steer_state(second) == "acknowledged", message="ack")
        opened = self.api_phase(conversation, 10**9)
        turn = self.server.active
        self.server.emit("item/started", {"turnId": turn, "item": {
            "type": "commandExecution", "id": "cmd-1"}})
        self.server.emit("item/completed", {"turnId": turn, "item": {
            "type": "commandExecution", "id": "cmd-1", "status": "completed"}})
        self.server.emit(
            "item/agentMessage/delta", {"turnId": turn, "delta": "pre-read tool result"}
        )
        wait_for(
            lambda: self.event_types(conversation).count("assistant.delta") == 2,
            message="pre-read reply",
        )
        self.assertEqual(self.server.read_input(), 1)
        wait_for(
            lambda: self.event_types(conversation).count("assistant.delta") == 3,
            message="post-read reply",
        )
        read = self.api_phase(conversation, opened["fresh"]["through_sequence"])
        results = self.drive(
            {"steer": [opened, read]},
            [{"name": "steer", "scenario": "steer", "lateChatReads": 1500, "steps": [
                {"check": "opened"}, {"emit": 1}, {"check": "read"},
                {"lateReads": True}, {"check": "refreshed"},
            ]}],
        )
        self.server.finish()
        self.wait_run_state(host, "succeeded")
        self.evidence("live_browser_steer_order", results)
        checks = {c["label"]: c for c in results["steer"]["checks"]}
        self.assertEqual(results["steer"]["errors"], [])
        opened_ids = [i["id"] for i in checks["opened"]["items"]]
        self.assertEqual(opened_ids, self.expected(opened))
        ids = [i["id"] for i in checks["read"]["items"]]
        self.assertEqual(ids, self.expected(read))
        # Still so once the chat's own reads have answered.
        self.assertEqual(
            [i["id"] for i in checks["refreshed"]["items"]], self.expected(read)
        )
        # The reply the turn gave before reading the follow-up stays above it.
        texts = [i["text"] for i in checks["read"]["items"]]
        self.assertLess(
            texts.index("pre-read tool result"),
            ids.index(f"message:{second}"),
        )
        self.assertEqual(
            [c for c in checks["read"]["children"] if c.startswith(("message:", "run:", "event:"))],
            ids,
        )
        # The working indicator stays the transcript's tail.
        self.assertIn("chat-working-indicator", checks["read"]["children"][-1])

    def test_a_reply_finished_during_the_window_reload_stays_finished(self) -> None:
        """Review 639: the reply's last text and its turn's end reach the page
        while the fresh window the history recovery reads is in flight."""
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        host = self.running_turn(first)
        _wake, notice = self.pr_notice(7)
        followups = [self.prompt(conversation, f"follow-up {n}") for n in range(21)]
        broker.notify()
        wait_for(
            lambda: all(self.steer_state(m) == "delivered" for m in followups),
            timeout=15,
            message="every follow-up read",
        )
        wait_for(
            lambda: self.event_types(conversation).count("assistant.delta") == 22,
            message="host replies",
        )
        opened = self.api_phase(conversation, 10**9)
        opened_cursor = opened["fresh"]["older_cursor"]
        self.server.finish()
        self.wait_run_state(host, "succeeded")
        run = self.running_turn(notice)
        wait_for(
            lambda: self.event_types(conversation).count("assistant.delta") == 23,
            message="the notice's reply begins",
        )
        live = self.api_phase(
            conversation, opened["fresh"]["through_sequence"], [opened_cursor]
        )
        self.server.emit("item/agentMessage/delta", {
            "turnId": self.server.active, "delta": " the notice's final words"})
        wait_for(
            lambda: self.event_types(conversation).count("assistant.delta") == 24,
            message="the notice's last text",
        )
        self.server.finish()
        self.wait_run_state(run, "succeeded")
        self.assertTrue(broker.wait_idle(3))
        done = self.api_phase(
            conversation, live["fresh"]["through_sequence"],
            [opened_cursor, live["fresh"]["older_cursor"]],
        )
        reply = next(
            i for i in done["fresh"]["items"]
            if i["kind"] == "assistant" and i["run_id"] == run
        )
        self.assertTrue(reply["text"].endswith("the notice's final words"))
        # The stream then stops: nothing after the overtaking events arrives.
        results = self.drive(
            {"notice": [opened, live, done]},
            [
                {"name": "overtaken", "scenario": "notice", "overtake": 1, "steps": [
                    {"emit": 1}, {"loadOlder": "recover"}, {"check": "after"},
                ]},
                {"name": "in_order", "scenario": "notice", "steps": [
                    {"emit": 1}, {"loadOlder": "recover"}, {"emit": 2},
                    {"check": "after"},
                ]},
                # More events than the page holds: the stream resumes from the
                # window instead.
                {"name": "overflow", "scenario": "notice", "overtake": 1,
                 "replayLimit": 1, "steps": [
                    {"emit": 1}, {"loadOlder": "recover"}, {"check": "resumed"},
                    {"resume": True}, {"check": "after"},
                ]},
            ],
        )
        self.evidence("live_browser_reply_overtakes_window", results)
        for name, session in results.items():
            self.assertEqual(session["errors"], [], name)
            checks = {c["label"]: c for c in session["checks"]}
            check = checks["after"]
            ids = [item["id"] for item in check["items"]]
            self.assertEqual(len(ids), len(set(ids)), name)
            self.assertEqual(ids, self.expected(done), name)
            self.assertEqual(
                [c for c in check["children"] if c.startswith(("message:", "run:", "event:"))],
                ids, name,
            )
            texts = {item["id"]: item["text"] for item in check["items"]}
            self.assertEqual(texts[reply["item_id"]], reply["text"].strip(), name)
            # The turn ended: the chat is idle and nothing still shows working.
            self.assertEqual(check["state"], "idle", name)
            self.assertFalse(
                any("indicator" in c for c in check["children"]), (name, check["children"])
            )
            self.assertIsNone(check["history"], name)
            # One fresh window for the recovery, and no other read of it.
            reads = [r for r in session["requests"] if "/transcript" in r]
            self.assertEqual(len([r for r in reads if "cursor=" not in r]), 1, (name, reads))
        # Held events are replayed: the stream is never reopened for them.
        self.assertEqual(len(results["overtaken"]["checks"][-1]["streams"]), 1)
        streams = {c["label"]: c for c in results["overflow"]["checks"]}["resumed"]["streams"]
        self.assertEqual(len(streams), 2, streams)
        self.assertIn(f"after={live['fresh']['through_sequence']}", streams[-1])

    def test_a_resumed_stream_adds_nothing_an_older_page_already_shows(self) -> None:
        """Review 644: past the held-event bound the stream resumes from the
        fresh window, and an older page loaded first can already show what it
        resends (a second notice's reply and activity, whole or in part)."""
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        host = self.running_turn(first)
        _wake, notice = self.pr_notice(7)
        _wake, second = self.pr_notice(8)
        followups = [self.prompt(conversation, f"follow-up {n}") for n in range(21)]
        broker.notify()
        wait_for(
            lambda: all(self.steer_state(m) == "delivered" for m in followups),
            timeout=15,
            message="every follow-up read",
        )
        deltas = lambda: self.event_types(conversation).count("assistant.delta")
        wait_for(lambda: deltas() == 22, message="host replies")
        opened = self.api_phase(conversation, 10**9)
        cursor = opened["fresh"]["older_cursor"]
        self.server.finish()
        self.wait_run_state(host, "succeeded")
        run = self.running_turn(notice)
        wait_for(lambda: deltas() == 23, message="the first notice's reply begins")
        live = self.api_phase(conversation, opened["fresh"]["through_sequence"], [cursor])
        cursors = [cursor, live["fresh"]["older_cursor"]]
        self.server.emit("item/agentMessage/delta", {
            "turnId": self.server.active, "delta": " first notice done"})
        wait_for(lambda: deltas() == 24, message="the first notice's last text")
        self.server.finish()
        self.wait_run_state(run, "succeeded")
        later = self.running_turn(second)
        wait_for(lambda: deltas() == 25, message="the second notice's reply begins")
        turn = self.server.active
        self.server.emit("item/started", {"turnId": turn, "item": {
            "type": "contextCompaction", "id": "compact-1"}})
        self.server.emit("item/completed", {"turnId": turn, "item": {
            "type": "contextCompaction", "id": "compact-1"}})
        # The next item records the finished compaction.
        self.server.emit("item/started", {"turnId": turn, "item": {
            "type": "commandExecution", "id": "cmd-1"}})
        self.server.emit("item/completed", {"turnId": turn, "item": {
            "type": "commandExecution", "id": "cmd-1", "status": "completed"}})
        wait_for(
            lambda: "context.compacted" in self.event_types(conversation),
            message="the second notice's activity",
        )
        self.server.emit("item/agentMessage/delta", {
            "turnId": turn, "delta": "second notice"})
        wait_for(lambda: deltas() == 26, message="the second notice's answer begins")
        partial = self.api_phase(conversation, live["fresh"]["through_sequence"], cursors)
        self.server.emit("item/agentMessage/delta", {"turnId": turn, "delta": " done"})
        wait_for(lambda: deltas() == 27, message="the second notice's last text")
        self.server.finish()
        self.wait_run_state(later, "succeeded")
        self.assertTrue(broker.wait_idle(3))
        done = self.api_phase(conversation, live["fresh"]["through_sequence"], cursors)

        def on_older_page(phase: dict, kind: str) -> dict:
            page = phase["pages"][live["fresh"]["older_cursor"]]
            return [i for i in page["items"]
                    if i["kind"] == kind and i["run_id"] == later][-1]

        reply = on_older_page(done, "assistant")
        activity = on_older_page(done, "activity")
        self.assertEqual(reply["text"], "second notice done")
        # The partial page has the activity and the start of the last reply;
        # the resumed stream still owes the reply's last text.
        self.assertEqual(on_older_page(partial, "activity")["item_id"], activity["item_id"])
        started = on_older_page(partial, "assistant")
        self.assertEqual(
            (started["item_id"], started["text"]), (reply["item_id"], "second notice")
        )
        self.assertLess(started["last_sequence"], reply["last_sequence"])
        steps = [{"emit": 1}, {"loadOlder": "recover"}, {"check": "paged"},
                 {"resume": True}, {"check": "after"}]
        results = self.drive(
            {"whole": [opened, live, done], "partial": [opened, live, partial, done]},
            [
                {"name": "whole", "scenario": "whole", "overtake": 1,
                 "replayLimit": 1, "steps": steps},
                {"name": "partial", "scenario": "partial", "overtake": 1,
                 "replayLimit": 1, "steps": steps},
                # Within the bound the held events replay before any older
                # page is loaded; the second notice's reply is then live too,
                # so the recovery's own page read is retried once.
                {"name": "replayed", "scenario": "whole", "overtake": 1,
                 "steps": [{"emit": 1}, {"loadOlder": "recover"},
                           {"loadOlder": "retry"}, {"check": "after"}]},
            ],
        )
        self.evidence("live_browser_resumed_overlap", results)
        texts = {
            i["item_id"]: i["text"].strip()
            for page in (done["fresh"], *done["pages"].values()) for i in page["items"]
            if i["kind"] == "assistant"
        }
        for name, session in results.items():
            self.assertEqual(session["errors"], [], name)
            checks = {c["label"]: c for c in session["checks"]}
            check = checks["after"]
            ids = [item["id"] for item in check["items"]]
            self.assertEqual(len(ids), len(set(ids)), name)
            self.assertEqual(ids, self.expected(done), name)
            self.assertEqual(
                [c for c in check["children"] if c.startswith(("message:", "run:", "event:"))],
                ids, name,
            )
            # Every reply reads as the API has it: nothing repeated or lost.
            for item in check["items"]:
                if item["id"] in texts:
                    self.assertEqual(item["text"], texts[item["id"]], (name, item["id"]))
            self.assertEqual(ids.count(activity["item_id"]), 1, name)
            self.assertEqual(check["state"], "idle", name)
            self.assertIsNone(check["history"], name)
            if "paged" in checks:
                self.assertEqual(len(checks["paged"]["streams"]), 2, name)
                self.assertIn(
                    f"after={live['fresh']['through_sequence']}",
                    checks["paged"]["streams"][-1],
                )

    def test_steered_messages_read_together_keep_the_turns_order(self) -> None:
        """Review 639: messages the turn read in one request move together,
        among the turn's new items, and stay in the API's order."""
        self.server.auto_read = False
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        host = self.running_turn(first)
        wait_for(
            lambda: self.event_types(conversation).count("assistant.delta") == 1,
            message="first reply persisted",
        )
        follows = [self.prompt(conversation, f"follow up {n}") for n in "ABC"]
        broker.notify()
        wait_for(
            lambda: all(self.steer_state(m) == "acknowledged" for m in follows),
            message="every follow-up acknowledged",
        )
        opened = self.api_phase(conversation, 10**9)
        turn = self.server.active
        self.server.emit("item/started", {"turnId": turn, "item": {
            "type": "commandExecution", "id": "cmd-1"}})
        self.server.emit("item/completed", {"turnId": turn, "item": {
            "type": "commandExecution", "id": "cmd-1", "status": "completed"}})
        self.server.emit(
            "item/agentMessage/delta", {"turnId": turn, "delta": "pre-read tool result"}
        )
        wait_for(
            lambda: self.event_types(conversation).count("assistant.delta") == 2,
            message="pre-read reply",
        )
        pre = self.api_phase(conversation, opened["fresh"]["through_sequence"])
        # One request reads the two oldest; the third stays queued. New tool
        # work and a reply follow the read in the same stretch of stream.
        self.assertEqual(self.server.read_input(2), 2)
        wait_for(
            lambda: self.event_types(conversation).count("assistant.delta") == 3,
            message="post-read reply",
        )
        self.server.emit("item/started", {"turnId": turn, "item": {
            "type": "commandExecution", "id": "cmd-2"}})
        self.server.emit("item/completed", {"turnId": turn, "item": {
            "type": "commandExecution", "id": "cmd-2", "status": "completed"}})
        self.server.emit(
            "item/agentMessage/delta", {"turnId": turn, "delta": "after the second tool"}
        )
        wait_for(
            lambda: self.event_types(conversation).count("assistant.delta") == 4,
            message="post-tool reply",
        )
        read = self.api_phase(conversation, pre["fresh"]["through_sequence"])
        steered = [
            e["message_id"] for e in read["events"] if e["event_type"] == "message.steered"
        ]
        self.assertEqual(steered, follows[:2])
        # The turn reads the third before it completes: it moves at the end.
        self.server.finish()
        self.wait_run_state(host, "succeeded")
        self.assertTrue(broker.wait_idle(3))
        done = self.api_phase(conversation, read["fresh"]["through_sequence"])
        self.assertEqual(
            [e["message_id"] for e in done["events"]
             if e["event_type"] == "message.steered"],
            follows[2:],
        )
        phases = [opened, pre, read, done]
        results = self.drive(
            {"steer": phases},
            [
                {"name": name, "scenario": "steer", "lateChatReads": 1500, "steps": [
                    {"emit": 1}, {"check": "pre"},
                    {"emit": 2, "batch": batch}, {"check": "read"},
                    {"lateReads": True}, {"check": "refreshed"},
                    {"emit": 3, "batch": batch}, {"lateReads": True},
                    {"check": "completed"},
                ]}
                for name, batch in (("one_frame", True), ("separate_frames", False))
            ],
        )
        self.evidence("live_browser_steer_batch", results)
        for name, session in results.items():
            self.assertEqual(session["errors"], [], name)
            for check in session["checks"]:
                label = (name, check["label"])
                ids = [i["id"] for i in check["items"]]
                self.assertEqual(ids, self.expected(phases[check["phase"]]), label)
                self.assertEqual(
                    [c for c in check["children"]
                     if c.startswith(("message:", "run:", "event:"))],
                    ids, label,
                )
            checks = {c["label"]: c for c in session["checks"]}
            read_ids = [i["id"] for i in checks["read"]["items"]]
            texts = [i["text"] for i in checks["read"]["items"]]
            # The reply given before the read stays above both messages it
            # read; the reply after it follows them.
            for message in follows[:2]:
                self.assertLess(
                    texts.index("pre-read tool result"),
                    read_ids.index(f"message:{message}"), name,
                )
                self.assertGreater(
                    texts.index("after the second tool"),
                    read_ids.index(f"message:{message}"), name,
                )
            self.assertIn("chat-working-indicator", checks["read"]["children"][-1], name)
            self.assertEqual(checks["completed"]["state"], "idle", name)

    @unittest.skipUnless(shutil.which("node"), "node is required")
    def test_only_a_live_item_is_a_recognised_overlap(self) -> None:
        app = (ENGINE / "ui" / "app.js").read_text()
        helpers = app[
            app.index("function chatTranscriptPageItems"):
            app.index("function chatTranscriptItemNode")
        ]
        script = (
            "const CHAT_TRANSCRIPT_PAGE_TURNS = 20;\n"
            "const CHAT_TRANSCRIPT_MAX_PAGES = 5;\n" + helpers + r"""
const item = (id, sequence, extra = {}) => ({item_id: id, kind: "user",
  order_sequence: sequence, message_id: sequence, run_id: null, text: id, ...extra});
const page = (items, older = null) => ({conversation_id: "cv", projection_version: 3,
  through_sequence: 50, controls: {active_run_id: null}, older_cursor: older, items});
const attempt = (state, snapshot) => {
  try { chatMergeOlderTranscriptPage(state, snapshot); return null; }
  catch (error) { return {message: error.message, live: error.liveOverlap}; }
};
const state = chatCreateTranscriptState(page([item("message:20", 20)], "c1"));
state.items.set("message:30", item("message:30", 30));
chatTrackLiveTranscriptItem(state, "message:30", true);
console.log(JSON.stringify({
  live: attempt(state, page([item("message:30", 30), item("message:5", 5)])),
  loaded: attempt(state, page([item("message:20", 20), item("message:5", 5)])),
  mixed: attempt(state, page([item("message:20", 20), item("message:30", 30)])),
  order: state.order,
}));
""")
        result = subprocess.run(
            ["node", "-e", script], capture_output=True, text=True, check=True
        )
        found = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual(
            found["live"],
            {"message": "Transcript history page repeats a live item.", "live": True},
        )
        for case in ("loaded", "mixed"):
            self.assertEqual(
                found[case],
                {"message": "Transcript history page overlaps loaded turns.",
                 "live": False},
            )
        # A refused page changes nothing.
        self.assertEqual(found["order"], ["message:20", "message:30"])


class WriterContentionTest(LiveSteerCase):
    """Review 617: a proven read or unread verdict survives a busy writer.

    A real second SQLite connection holds the write lock while the broker
    settles the ended turn, so that write exhausts its retries; the lock is
    released before the run's own end, which must apply the verdict."""

    def _settle_under_a_held_writer(self, method: str, end) -> None:
        store = conversation_broker.BrokerStore(self.db_path)
        busy = threading.Event()
        original = getattr(store, method)

        def observed(*args, **kwargs):
            try:
                return original(*args, **kwargs)
            except sqlite3.OperationalError as exc:
                if db_driver.is_busy_error(exc):
                    busy.set()
                raise

        setattr(store, method, observed)
        self.store_under_test = store
        self._end = end
        self._busy = busy

    def _hold_writer_through(self) -> None:
        lock = db_driver.connect(str(self.db_path))
        try:
            lock.execute("BEGIN IMMEDIATE")
            self._end()
            self.assertTrue(self._busy.wait(30), "the settle write never met the lock")
        finally:
            lock.rollback()
            lock.close()

    def test_a_read_proven_only_by_history_survives_a_busy_writer(self) -> None:
        self.server.auto_read = False
        self.server.live_items = False
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        self._settle_under_a_held_writer(
            "mark_steer_delivered", lambda: self.server.finish()
        )
        broker = self.start(store=self.store_under_test, busy_retry_attempts=1)
        run_id = self.running_turn(first)
        wake_id, job = self.job_wake(conversation)
        broker.notify()
        wait_for(lambda: self.steer_state(job) == "acknowledged", message="ack")
        self.assertEqual(self.server.read_input(), 1)
        wait_for(
            lambda: self.event_types(conversation).count("assistant.delta") == 2,
            message="replies persisted",
        )
        self._hold_writer_through()
        self.wait_run_state(run_id, "succeeded", timeout=20)
        self.assertEqual(self.steer_state(job), "delivered")
        self.assertEqual(self.message_state(job), "completed")
        types = self.event_types(conversation)
        self.assertIn("message.steered", types)
        self.assertNotIn("message.steer.failed", types)
        self.reconcile_wakes()
        ledger = self.row(
            "SELECT wake_state,turn_run_id FROM runs WHERE message_id=?", wake_id
        )
        self.assertEqual((ledger["wake_state"], ledger["turn_run_id"]), ("consumed", run_id))
        self.assertIsNone(
            self.row(
                "SELECT blocked_reason FROM engine_wake_receipts WHERE message_id=?",
                wake_id,
            )["blocked_reason"]
        )
        self.assertTrue(broker.wait_idle(3))
        self.assertEqual(self.starts(), ["long task"])
        self.evidence(
            "busy_writer_read_verdict",
            {
                "steers": [dict(r) for r in self.rows(
                    "SELECT message_id,run_id,state,detail FROM conversation_steers")],
                "ledger": dict(ledger),
                "events": types,
            },
        )

    def test_an_unread_input_returns_once_despite_a_busy_writer(self) -> None:
        self.server.auto_read = False
        self.server.interrupt_completes = False
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        self._settle_under_a_held_writer(
            "return_steer", lambda: self.server.finish("interrupted")
        )
        broker = self.start(store=self.store_under_test, busy_retry_attempts=1)
        run_id = self.running_turn(first)
        wake_id, job = self.job_wake(conversation)
        broker.notify()
        wait_for(lambda: self.steer_state(job) == "acknowledged", message="ack")
        broker.interrupt(run_id)
        wait_for(lambda: self.server.calls("turn/interrupt"), message="interrupt")
        time.sleep(0.3)
        self._hold_writer_through()
        self.wait_run_state(run_id, "cancelled", timeout=20)
        self.assertEqual(self.steer_state(job), "declined")
        self.assertNotIn("message.steer.failed", self.event_types(conversation))
        job_run = self.running_turn(job)
        self.server.finish()
        self.wait_run_state(job_run, "succeeded")
        self.assertTrue(broker.wait_idle(3))
        self.assertEqual(self.message_state(job), "completed")
        self.assertEqual(self.starts(), ["long task", self.body(job)])
        self.assertEqual(len(self.server.calls("turn/steer")), 1)
        wait_for(
            lambda: self.row(
                "SELECT wake_state FROM runs WHERE message_id=?", wake_id
            )["wake_state"]
            == "consumed",
            message="consumed by its own turn",
        )

    def test_a_read_keeps_its_place_when_its_write_meets_a_busy_writer(self) -> None:
        """QA 624: the read's write exhausts its retries under a held lock;
        it is still committed before what the turn said after reading."""
        import conversation_routes

        self.server.auto_read = False
        conversation = self.add_conversation()
        first = self.prompt(conversation, "long task")
        store = conversation_broker.BrokerStore(self.db_path)
        busy = threading.Event()
        append, deliver = store.append_events, store.mark_steer_delivered

        def observed(run_id, events):
            try:
                return append(run_id, events)
            except sqlite3.OperationalError as exc:
                if db_driver.is_busy_error(exc) and any(
                    isinstance(event, getattr(conversation_broker, "SteerRead", ()))
                    for event in events
                ):
                    busy.set()
                raise

        def observed_delivery(*args, **kwargs):
            # The write a read made directly before reads joined the queue.
            try:
                return deliver(*args, **kwargs)
            except sqlite3.OperationalError as exc:
                if db_driver.is_busy_error(exc):
                    busy.set()
                raise

        store.append_events = observed
        store.mark_steer_delivered = observed_delivery
        broker = self.start(store=store, busy_retry_attempts=1)
        run_id = self.running_turn(first)
        wait_for(
            lambda: "assistant.delta" in self.event_types(conversation),
            message="first reply persisted",
        )
        second = self.prompt(conversation, "second")
        broker.notify()
        wait_for(lambda: self.steer_state(second) == "acknowledged", message="ack")
        lock = db_driver.connect(str(self.db_path))
        try:
            lock.execute("BEGIN IMMEDIATE")
            self.assertEqual(self.server.read_input(), 1)
            self.server.emit(
                "item/agentMessage/delta",
                {"turnId": self.server.active, "delta": "more after"},
            )
            self.assertTrue(busy.wait(30), "the read's write never met the lock")
        finally:
            lock.rollback()
            lock.close()
        wait_for(
            lambda: self.steer_state(second) == "delivered",
            timeout=20,
            message="the read written once the lock is gone",
        )
        self.server.finish()
        self.wait_run_state(run_id, "succeeded", timeout=20)
        events = [
            (row["sequence"], row["event_type"], row["message_id"])
            for row in self.rows(
                "SELECT sequence,event_type,message_id FROM conversation_events "
                "WHERE conversation_id=? ORDER BY sequence",
                conversation,
            )
        ]
        steered = [seq for seq, kind, mid in events if kind == "message.steered"]
        deltas = [seq for seq, kind, _mid in events if kind == "assistant.delta"]
        self.assertEqual(len(steered), 1)
        # One reply before the read, the rest after it.
        self.assertEqual(sum(seq < steered[0] for seq in deltas), 1)
        con = db_driver.connect(str(self.db_path))
        try:
            items = conversation_routes._transcript_projection(
                con, conversation, owner_user_id=1
            )["items"]
        finally:
            con.close()
        shown = [
            (item["kind"], item.get("message_id") if item["kind"] == "user"
             else item["text"].strip())
            for item in items
            if item["kind"] in {"user", "assistant"}
        ]
        self.assertEqual(
            shown,
            [
                ("user", first),
                ("assistant", "before-1"),
                ("user", second),
                ("assistant", "after-steer more after"),
            ],
        )
        self.assertEqual(len(self.server.calls("turn/steer")), 1)
        self.assertEqual(self.message_state(second), "completed")
        self.evidence("busy_writer_read_order", {"events": events, "items": shown})

    def _error_finish_of_an_engine_wake_turn(self, *, read: bool) -> dict:
        """Review 623: an engine-woken turn ends under a held writer and its
        terminal write then fails outright, so the run ends through
        ``_finish_error``; what the turn's record proved still settles."""
        self.server.auto_read = False
        self.server.live_items = False
        self.server.interrupt_completes = False
        conversation = self.add_conversation()
        host_wake, first = self.job_wake(conversation)
        self._settle_under_a_held_writer(
            "mark_steer_delivered" if read else "return_steer",
            lambda: self.server.finish("completed" if read else "interrupted"),
        )
        store = self.store_under_test
        finish = store.finish_run
        finishes = []

        def failing_once(*args, **kwargs):
            finishes.append(dict(kwargs))
            if len(finishes) == 1:
                raise RuntimeError("terminal write failed")
            return finish(*args, **kwargs)

        store.finish_run = failing_once
        broker = self.start(store=store, busy_retry_attempts=1)
        host = self.running_turn(first)
        wake, job = self.job_wake(conversation)
        broker.notify()
        wait_for(lambda: self.steer_state(job) == "acknowledged", message="ack")
        if read:
            self.assertEqual(self.server.read_input(), 1)
        else:
            broker.interrupt(host)
            wait_for(lambda: self.server.calls("turn/interrupt"), message="stop")
            time.sleep(0.3)
        self._hold_writer_through()
        self.wait_run_state(host, "unknown", timeout=20)
        self.assertEqual(len(finishes), 2)
        self.assertEqual(finishes[1]["steer_verdicts"], {job: read})
        self.assertTrue(finishes[1]["host_consumed"])
        self.reconcile_wakes()
        host_ledger = self.row(
            "SELECT wake_state,turn_run_id FROM runs WHERE message_id=?", host_wake
        )
        self.assertEqual(
            (host_ledger["wake_state"], host_ledger["turn_run_id"]), ("consumed", host)
        )
        self.assertIsNone(
            self.row(
                "SELECT blocked_reason FROM engine_wake_receipts WHERE message_id=?",
                host_wake,
            )["blocked_reason"]
        )
        self.assertNotIn("message.steer.failed", self.event_types(conversation))
        self.assertEqual(len(self.server.calls("turn/steer")), 1)
        return {"conversation": conversation, "host": host, "wake": wake, "job": job,
                "broker": broker, "finishes": finishes}

    def test_an_error_finish_keeps_a_proven_read_and_the_host_wake(self) -> None:
        case = self._error_finish_of_an_engine_wake_turn(read=True)
        job, wake, host = case["job"], case["wake"], case["host"]
        self.assertEqual(self.steer_state(job), "delivered")
        self.assertEqual(self.message_state(job), "failed")
        ledger = self.row(
            "SELECT wake_state,turn_run_id FROM runs WHERE message_id=?", wake
        )
        self.assertEqual((ledger["wake_state"], ledger["turn_run_id"]), ("consumed", host))
        self.evidence("error_finish_read", {
            "finish_evidence": [
                {k: f.get(k) for k in ("steer_verdicts", "host_consumed")}
                for f in case["finishes"]
            ],
            "events": self.event_types(case["conversation"]),
        })

    def test_an_error_finish_keeps_an_unread_return_and_the_host_wake(self) -> None:
        case = self._error_finish_of_an_engine_wake_turn(read=False)
        job, wake = case["job"], case["wake"]
        self.assertEqual(self.steer_state(job), "declined")
        self.assertIn(self.message_state(job), {"queued", "running"})
        self.assertIn(self.outbox_state(job), {"pending", "claimed"})
        self.assertIsNone(
            self.row(
                "SELECT blocked_reason FROM engine_wake_receipts WHERE message_id=?",
                wake,
            )["blocked_reason"]
        )
        self.evidence("error_finish_unread", {
            "finish_evidence": [
                {k: f.get(k) for k in ("steer_verdicts", "host_consumed")}
                for f in case["finishes"]
            ],
            "message": self.message_state(job),
            "outbox": self.outbox_state(job),
            "events": self.event_types(case["conversation"]),
        })

    def test_the_run_end_applies_kept_verdicts_and_respects_close(self) -> None:
        conversation, _trigger, run_id = self.add_live_run(
            state="running", session_after="thread-1", runner_ref="turn-1"
        )
        held = {}
        for name in ("read", "unread", "closed", "unknown"):
            message = self.prompt(conversation, name)
            con = self.connect()
            con.execute(
                "UPDATE conversation_outbox SET state='claimed',claim_owner='b',"
                "claimed_at='2026-12-18 00:00:00',"
                "lease_expires_at='2026-12-18 00:00:30' WHERE message_id=?",
                (message,),
            )
            con.execute(
                "INSERT INTO conversation_steers (message_id,conversation_id,"
                "run_id,state,client_ref) VALUES (?,?,?,'acknowledged',?)",
                (message, conversation, run_id, f"subfloor-steer-{name}"),
            )
            con.commit()
            con.close()
            held[name] = message
        # Close cancelled one held steer before the run ended.
        con = self.connect()
        con.execute(
            "UPDATE conversation_messages SET state='cancelled',"
            "completed_at=datetime('now') WHERE message_id=?",
            (held["closed"],),
        )
        con.execute(
            "UPDATE conversation_outbox SET state='cancelled',claim_owner=NULL,"
            "claimed_at=NULL,lease_expires_at=NULL WHERE message_id=?",
            (held["closed"],),
        )
        con.commit()
        con.close()
        conversation_broker.BrokerStore(self.db_path).finish_run(
            run_id,
            "cancelled",
            event_type="run.interrupted",
            payload={"status": "cancelled"},
            steer_verdicts={
                held["read"]: True,
                held["unread"]: False,
                held["closed"]: False,
            },
        )
        self.assertEqual(
            {name: (self.steer_state(m), self.message_state(m), self.outbox_state(m))
             for name, m in held.items()},
            {
                "read": ("delivered", "cancelled", "cancelled"),
                "unread": ("declined", "queued", "pending"),
                "closed": ("declined", "cancelled", "cancelled"),
                "unknown": ("unknown", "failed", "cancelled"),
            },
        )
        steered = [
            row["message_id"] for row in self.rows(
                "SELECT message_id FROM conversation_events "
                "WHERE event_type='message.steered'")
        ]
        failed = [
            row["message_id"] for row in self.rows(
                "SELECT message_id FROM conversation_events "
                "WHERE event_type='message.steer.failed'")
        ]
        self.assertEqual((steered, failed), ([held["read"]], [held["unknown"]]))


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
        items = [_user_item("hello", "start-1")]
        if recorded:
            items.append(_user_item("in doubt", "subfloor-steer-x"))
        self.server.turns["turn-1"] = {
            "id": "turn-1",
            "status": "completed",
            "itemsView": "full",
            "items": items,
        }
        self.server.unread["turn-1"] = []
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

    def test_a_read_wake_is_consumed_with_the_run_end_itself(self) -> None:
        conversation, trigger, run_id = self.add_live_run(
            state="running", runner_ref="turn-1", expired=False
        )
        wake_id, steered = self.job_wake(conversation)
        con = self.connect()
        con.execute(
            "UPDATE conversation_outbox SET state='cancelled' WHERE message_id=?",
            (steered,),
        )
        con.execute(
            "UPDATE conversation_messages SET state='running' WHERE message_id=?",
            (steered,),
        )
        con.execute(
            "INSERT INTO conversation_steers (message_id,conversation_id,run_id,"
            "state,client_ref) VALUES (?,?,?,'delivered','subfloor-steer-w')",
            (steered, conversation, run_id),
        )
        con.commit()
        con.close()
        # One transaction ends the run and records the read wake: no later
        # writer race can leave it looking unread and blocked.
        conversation_broker.BrokerStore(self.db_path).finish_run(
            run_id, "succeeded", event_type="run.completed"
        )
        self.assertEqual(self.message_state(steered), "completed")
        receipt = self.row(
            "SELECT settled_at,blocked_reason FROM engine_wake_receipts "
            "WHERE message_id=?",
            wake_id,
        )
        self.assertIsNotNone(receipt["settled_at"])
        self.assertIsNone(receipt["blocked_reason"])
        self.reconcile_wakes()
        ledger = self.row(
            "SELECT wake_state,turn_run_id FROM runs WHERE message_id=?", wake_id
        )
        self.assertEqual((ledger["wake_state"], ledger["turn_run_id"]), ("consumed", run_id))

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
            STEER_ACCEPTED,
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
        self.server.finish("interrupted")
        result = adapter.steer(self.turn(), "more", client_ref="c7")
        self.assertEqual((result.outcome, result.unsupported), (STEER_DECLINED, False))
        # c1 was read at once (auto_read); c2 was queued but never read
        # before the turn was interrupted; c3 never reached the turn.
        record = adapter.turn_inputs(self.turn(), FakeContext(self.worktree))
        self.assertEqual(record.status, "interrupted")
        self.assertTrue(record.full and record.latest)
        self.assertEqual([ref for ref, _text in record.inputs][1:], ["c1"])
        self.assertEqual([text for _ref, text in record.inputs], ["x", "more"])
        self.assertEqual(record.elsewhere, frozenset())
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


    def test_stream_reports_only_its_own_steered_inputs_once(self) -> None:
        adapter = CodexAdapter(rpc=self.server)
        self.server.auto_read = False
        self.server.request("turn/start", {"input": [{"type": "text", "text": "x"}]})
        turn = self.turn()
        self.assertEqual(
            adapter.steer(turn, "more", client_ref="mine").outcome, STEER_ACCEPTED
        )
        # Another client's input in the same turn, and one for another turn.
        self.server.emit(
            "item/started",
            {"turnId": "turn-1", "item": _user_item("theirs", "theirs", "live-x")},
        )
        self.server.emit(
            "item/started",
            {"turnId": "turn-9", "item": _user_item("more", "mine", "live-y")},
        )
        self.server.read_input()
        self.server.finish()
        self.server.shutdown()
        taken = [item for item in adapter.stream(turn) if isinstance(item, SteerTaken)]
        self.assertEqual(taken, [SteerTaken("mine")])

    def test_turn_record_is_matched_to_the_exact_turn(self) -> None:
        adapter = CodexAdapter(rpc=self.server)
        self.server.request("turn/start", {"input": [{"type": "text", "text": "x"}],
                                           "clientUserMessageId": "s1"})
        adapter.steer(self.turn(), "more", client_ref="c1")
        self.server.finish()
        self.server.request("turn/start", {"input": [{"type": "text", "text": "y"}],
                                           "clientUserMessageId": "s2"})
        record = adapter.turn_inputs(self.turn(), FakeContext(self.worktree))
        self.assertEqual(record.inputs, (("s1", "x"), ("c1", "more")))
        self.assertFalse(record.latest)
        self.assertEqual(record.elsewhere, frozenset({"s2"}))
        missing = NativeTurn(
            harness="codex",
            session_ref="thread-1",
            run_ref="turn-7",
            worktree=self.worktree.resolve(),
        )
        self.assertIsNone(adapter.turn_inputs(missing, FakeContext(self.worktree)))
        self.server.read_fails = True
        self.assertIsNone(adapter.turn_inputs(self.turn(), FakeContext(self.worktree)))


class SteerEvidenceTest(LiveSteerCase):
    """Only a complete record of the finished, exact turn proves absence."""

    def verdict(self, record, ref: str = "c1"):
        from conversation_adapters import TurnInputs

        run = type("Run", (), {"body": "trigger"})()
        steers = [
            conversation_broker.OpenSteer(5, "steered", "acknowledged", ref),
            conversation_broker.OpenSteer(6, "trigger", "delivered", "c2"),
        ]
        found = conversation_broker.ConversationBroker._steer_evidence(
            run, None if record is None else TurnInputs(**record), steers
        )
        return found[5]

    def test_evidence_rules(self) -> None:
        complete = {
            "status": "interrupted",
            "full": True,
            "latest": True,
            "inputs": (("s1", "trigger"),),
        }
        self.assertIs(self.verdict(complete), False)
        self.assertIs(
            self.verdict({**complete, "inputs": (("s1", "trigger"), ("c1", "x"))}),
            True,
        )
        # Present is proof even in a record that could not prove absence.
        self.assertIs(
            self.verdict({**complete, "status": "inProgress",
                          "inputs": (("c1", "x"),)}),
            True,
        )
        unknown = [
            None,
            {**complete, "status": "inProgress"},
            {**complete, "status": None},
            {**complete, "full": False},
            {**complete, "latest": False},
            {**complete, "inputs": ()},
            {**complete, "inputs": ((None, "trigger"),)},
            {**complete, "inputs": (("s1", "trigger"), (None, "other"))},
            {**complete, "inputs": (("s1", "someone else"),)},
            # Partial: it starts with another steer whose text is the
            # trigger's, so the trigger itself is missing.
            {**complete, "inputs": (("c2", "trigger"),)},
            {**complete, "elsewhere": frozenset({"c1"})},
        ]
        for record in unknown:
            with self.subTest(record=record):
                self.assertIsNone(self.verdict(record))


class FakeContext:
    def __init__(self, worktree: Path) -> None:
        self._worktree = worktree.resolve()

    def checked_worktree(self) -> Path:
        return self._worktree


if __name__ == "__main__":
    unittest.main()
