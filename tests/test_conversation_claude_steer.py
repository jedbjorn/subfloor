#!/usr/bin/env python3
"""Decision #496: live steering of a running Claude browser turn.

The broker tests drive the real broker, the real ``ClaudeAdapter`` and the
real schema against ``FakeClaude``, a deterministic in-process stand-in for
``claude -p --input-format stream-json`` with the semantics jobs 605/606
observed on Claude Code 2.1.352 through a loopback fake provider:

- a written user line is acknowledged ``command_lifecycle`` ``queued``;
- after a tool finishes, every queued line joins the next model request
  (``system.status`` ``requesting`` and the ``result`` name its uuid);
- a line queued too late for the turn's last request runs as one more
  native turn in the same process, even after stdin EOF;
- SIGINT while a tool runs ends the process without the queued lines
  (``aborted_tools``, exit 0) and marks each one ``discarded``.

One test runs a real child process (a scripted stand-in on a real pipe) to
cover the non-blocking writes, the version probe and process cleanup.
Nothing here starts Claude, reaches a network or reads an instance database.
"""

from __future__ import annotations

import copy
import fcntl
import io
import json
import os
import queue
import signal
import sys
import textwrap
import threading
import time
import unittest
import uuid
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / ".super-coder"
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ENGINE / "api"))
sys.path.insert(0, str(ENGINE / "scripts"))

import conversation_broker  # noqa: E402
import db_driver  # noqa: E402
from conversation_adapters import ClaudeAdapter, NativeTurn  # noqa: E402
from conversation_adapters import claude as claude_module  # noqa: E402
from conversation_adapters.base import (  # noqa: E402
    STEER_ACCEPTED,
    STEER_DECLINED,
    STEER_DEFERRED,
    STEER_UNCERTAIN,
    ConversationContext,
    SteerTaken,
    load_manifest,
    owned_process_group_alive,
)
from test_conversation_live_steer import LiveSteerCase, wait_for  # noqa: E402

VERIFIED = "2.1.352 (Claude Code)"
_EOF = object()
_PIDS = iter(range(4_190_001, 4_199_999))


class _Lines:
    """A blocking stdout: lines put by the fake, EOF when it exits."""

    def __init__(self) -> None:
        self._items: queue.Queue[object] = queue.Queue()

    def put(self, record: dict[str, Any]) -> None:
        self._items.put(json.dumps(record) + "\n")

    def close(self) -> None:
        self._items.put(_EOF)

    def __iter__(self):
        while True:
            item = self._items.get()
            if item is _EOF:
                return
            yield item


class FakeClaude:
    """One native Claude process, driven by the test step by step.

    ``tools`` is how many tool rounds the trigger's turn makes. Each round
    stops with ``stop_reason: tool_use`` and waits for ``release_tool``.
    """

    def __init__(
        self,
        argv: list[str],
        *,
        session_ref: str,
        transcript: Path,
        worktree: Path,
        stdin_pipe: bool,
        tools: int,
        version: str,
    ) -> None:
        self.argv = argv
        self.session_ref = session_ref
        self.transcript = transcript
        self.worktree = worktree
        self.tools = tools
        self.version = version
        self.pid = next(_PIDS)
        self.returncode: int | None = None
        self.stdout = _Lines()
        self.stderr = io.StringIO("")
        self.inputs: list[tuple[str, str]] = []
        self.signals: list[int] = []
        self.requests: list[list[str]] = []
        self.lock = threading.RLock()
        self.exited = threading.Event()
        self.tool_waiting = threading.Event()
        self.started = threading.Event()
        self.queued: list[tuple[str, str]] = []
        self.eof = False
        self.phase = "new"
        self.trigger: str | None = None
        self.round = 0
        self.extra_turn_pause = 0.0
        # An extra native turn: inputs it takes at most (None: all queued),
        # a gate held after its request (slow first token), and an exit code
        # it dies with before any result (None: it replies).
        self.extra_batch: int | None = None
        self.extra_hold: threading.Event | None = None
        self.extra_exit: int | None = None
        self.extra_unheld = 0
        # Dies with this code after starting an extra turn, before its
        # request (held first by ``extra_hold``), optionally before the
        # input reaches the transcript (``extra_unrecorded``).
        self.extra_exit_before_request: int | None = None
        self.extra_unrecorded = False
        # Its init line is cut off part-way (the stream breaks off there).
        self.extra_truncated = False
        # What stdout shows of an extra turn's start before it dies:
        # ``whole`` lifecycle records, ``absent`` (nothing) or ``cut`` (a
        # lifecycle line broken off).
        self.extra_lifecycle = "whole"
        self.extra_requested = threading.Event()
        self.stdin_closed = threading.Event()
        # Every thread the fake starts, so teardown can join them all.
        self.threads: list[threading.Thread] = []
        self._reader = None
        if stdin_pipe:
            read, write = os.pipe()
            self.stdin = os.fdopen(write, "w")
            self._reader = os.fdopen(read, "rb")
            self._thread(self._read_stdin)
        else:
            self.stdin = None
            prompt = argv[argv.index("-p") + 1]
            self.trigger = f"argv-{uuid.uuid4()}"
            self.inputs.append((self.trigger, prompt))
            self._thread(self._begin, self.trigger, prompt)

    def _thread(self, target, *args) -> None:
        thread = threading.Thread(target=target, args=args, daemon=True)
        with self.lock:
            self.threads.append(thread)
        thread.start()

    def shutdown(self, timeout: float = 5.0) -> None:
        """Teardown: end the process, its input and every thread it started.

        The end of input is what a real process's exit gives its reader:
        the stdin reader sees EOF, so nothing is left blocked on the pipe.
        """
        self.exit(-9)
        if self.stdin is not None:
            self.stdin.close()
        while True:
            with self.lock:
                running = [thread for thread in self.threads if thread.is_alive()]
            if not running:
                break
            for thread in running:
                thread.join(timeout)
                if thread.is_alive():
                    raise AssertionError(f"fake Claude thread {thread.name} did not end")
        if self._reader is not None:
            self._reader.close()

    # ── process surface ─────────────────────────────────────────────────

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if not self.exited.wait(timeout if timeout is not None else 30):
            raise AssertionError("fake Claude never exited")
        return int(self.returncode)

    def send_signal(self, value: int) -> None:
        self.signals.append(int(value))
        if value == signal.SIGINT:
            self._interrupt()
        else:
            self.exit(-int(value))

    def terminate(self) -> None:
        self.send_signal(signal.SIGTERM)

    def kill(self) -> None:
        self.send_signal(signal.SIGKILL)

    def exit(self, code: int) -> None:
        with self.lock:
            if self.returncode is not None:
                return
            self.returncode = code
            self.phase = "exited"
        self.stdout.close()
        self.exited.set()

    # ── native behaviour ────────────────────────────────────────────────

    def emit(self, record: dict[str, Any]) -> None:
        record.setdefault("session_id", self.session_ref)
        self.stdout.put(record)

    def record(self, entry: dict[str, Any]) -> None:
        entry = {"sessionId": self.session_ref, "cwd": str(self.worktree), **entry}
        self.transcript.parent.mkdir(parents=True, exist_ok=True)
        with self.transcript.open("a") as stream:
            stream.write(json.dumps(entry) + "\n")

    def _read_stdin(self) -> None:
        for raw in self._reader:
            line = json.loads(raw)
            ref, text = line["uuid"], line["message"]["content"][0]["text"]
            with self.lock:
                self.inputs.append((ref, text))
                first = self.trigger is None
                if first:
                    self.trigger = ref
                else:
                    self.emit({"type": "command_lifecycle", "command_uuid": ref, "state": "queued"})
                    self.queued.append((ref, text))
                idle = self.phase == "idle"
            if first:
                self._thread(self._begin, ref, text)
            elif idle:
                self._thread(self._extra_turns)
        with self.lock:
            self.eof = True
            idle = self.phase == "idle"
        self.stdin_closed.set()
        if idle:
            self._extra_turns()

    def _begin(self, ref: str, text: str) -> None:
        self.emit({"type": "command_lifecycle", "command_uuid": ref, "state": "queued"})
        self.emit({"type": "command_lifecycle", "command_uuid": ref, "state": "started"})
        self.emit({"type": "system", "subtype": "init", "claude_code_version": self.version,
                   "model": "claude-test"})
        self.record({"type": "user", "uuid": ref,
                     "message": {"role": "user", "content": [{"type": "text", "text": text}]}})
        self._request([ref])
        self.started.set()
        if self.tools:
            self._tool_round()
        else:
            self._reply_and_finish([ref], [])

    def _request(self, refs: list[str]) -> None:
        self.requests.append(list(refs))
        self.emit({"type": "system", "subtype": "status", "status": "requesting",
                   "user_message_uuids": list(refs)})

    def _tool_round(self) -> None:
        self.round += 1
        tool = f"toolu_{self.round}"
        with self.lock:
            self.phase = "tool"
        self.emit({"type": "stream_event", "parent_tool_use_id": None,
                   "event": {"type": "message_start", "message": {"id": f"msg_{self.round}"}}})
        self.emit({"type": "stream_event", "parent_tool_use_id": None,
                   "event": {"type": "content_block_start", "index": 0,
                             "content_block": {"type": "tool_use", "id": tool, "name": "Read"}}})
        self.emit({"type": "stream_event", "parent_tool_use_id": None,
                   "event": {"type": "message_delta", "delta": {"stop_reason": "tool_use"},
                             "usage": {"output_tokens": 10}}})
        self.emit({"type": "stream_event", "parent_tool_use_id": None,
                   "event": {"type": "message_stop"}})
        self.record({"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": tool, "name": "Read", "input": {}}]}})
        self.tool_waiting.set()

    def release_tool(
        self,
        *,
        hold: threading.Event | None = None,
        drained: threading.Event | None = None,
        after_request: threading.Event | None = None,
    ) -> None:
        """Finish the running tool; the next request takes what is queued.

        ``hold`` models the native race: the queue is drained when the tool
        finishes, before its result reaches stdout, so input written while
        ``hold`` is unset misses this request.
        """
        with self.lock:
            assert self.phase == "tool", self.phase
            self.tool_waiting.clear()
            absorbed = list(self.queued)
            self.queued.clear()
            self.phase = "generating"
        if drained is not None:
            drained.set()
        if hold is not None:
            assert hold.wait(10)
        tool = f"toolu_{self.round}"
        self.emit({"type": "user", "parent_tool_use_id": None, "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tool, "content": "ok"}]}})
        self.record({"type": "user", "uuid": str(uuid.uuid4()), "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tool, "content": "ok"}]}})
        for ref, text in absorbed:
            self.emit({"type": "command_lifecycle", "command_uuid": ref, "state": "started"})
            self.record({"type": "attachment", "attachment": {
                "type": "queued_command", "source_uuid": ref,
                "prompt": [{"type": "text", "text": text}], "commandMode": "prompt"}})
        refs = [self.trigger, *(ref for ref, _ in absorbed)]
        self._request(refs)
        if after_request is not None:
            assert after_request.wait(10)
            if self.returncode is not None or self.phase == "aborted":
                return
        if self.round < self.tools:
            self._tool_round()
            self._absorbed = getattr(self, "_absorbed", []) + absorbed
            return
        self._reply_and_finish(refs, getattr(self, "_absorbed", []) + absorbed)

    def _reply_and_finish(self, refs: list[str], absorbed: list[tuple[str, str]]) -> None:
        self._reply(f"reply to {len(self.requests)}")
        for ref, _text in absorbed:
            self.emit({"type": "command_lifecycle", "command_uuid": ref, "state": "completed"})
        all_refs = list(dict.fromkeys([self.trigger, *(r for r, _ in absorbed)]))
        self.emit({"type": "result", "subtype": "success", "is_error": False,
                   "terminal_reason": "completed", "num_turns": self.round + 1,
                   "stop_reason": "end_turn", "result": "done",
                   "user_message_uuids": all_refs, "queued_turn_count": 0,
                   "usage": {"input_tokens": 10, "output_tokens": 5}})
        with self.lock:
            self.phase = "idle"
        self._extra_turns()

    def _reply(self, text: str) -> None:
        for event in (
            {"type": "message_start", "message": {"id": "msg_reply"}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}},
            {"type": "message_stop"},
        ):
            self.emit({"type": "stream_event", "parent_tool_use_id": None, "event": event})
        self.record({"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": text}]}})

    def _extra_turns(self) -> None:
        """Queued input left after a result runs as its own native turn;
        the process exits once its input ended and nothing is queued."""
        while True:
            with self.lock:
                if self.phase != "idle":
                    return
                batch = list(self.queued[: self.extra_batch])
                del self.queued[: len(batch)]
                if not batch:
                    done = self.eof or self.stdin is None
                    if done:
                        self.phase = "exiting"
                    else:
                        return
                else:
                    self.phase = "extra"
            if not batch:
                self.exit(0)
                return
            if self.extra_turn_pause:
                time.sleep(self.extra_turn_pause)
            for ref, text in batch:
                if self.extra_lifecycle == "whole":
                    self.emit({"type": "command_lifecycle", "command_uuid": ref, "state": "started"})
                elif self.extra_lifecycle == "cut":
                    self.stdout._items.put(
                        '{"type": "command_lifecycle", "command_uuid": "%s", "sta' % ref)
                if not self.extra_unrecorded:
                    self.record({"type": "user", "uuid": ref, "message": {"role": "user", "content": [
                        {"type": "text", "text": text}]}})
            if self.extra_lifecycle != "whole":
                pass  # died before its init
            elif self.extra_truncated:
                self.stdout._items.put('{"type": "system", "subtype": "init", "tools": [')
            else:
                self.emit({"type": "system", "subtype": "init",
                           "claude_code_version": self.version})
            if self.extra_exit_before_request is not None:
                if self.extra_hold is not None:
                    assert self.extra_hold.wait(15)
                self.exit(self.extra_exit_before_request)
                return
            refs = [ref for ref, _ in batch]
            self._request(refs)
            self.extra_requested.set()
            held = self.extra_unheld <= 0
            self.extra_unheld -= 1
            if self.extra_hold is not None and held:
                assert self.extra_hold.wait(15)
                with self.lock:
                    if self.phase != "extra":
                        return  # stopped while held
            if self.extra_exit is not None:
                self.exit(self.extra_exit)
                return
            self._reply("extra reply")
            self.emit({"type": "result", "subtype": "success", "is_error": False,
                       "terminal_reason": "completed", "num_turns": 1, "stop_reason": "end_turn",
                       "result": "extra", "user_message_uuids": refs, "queued_turn_count": 0})
            with self.lock:
                self.phase = "idle"

    def _interrupt(self) -> None:
        with self.lock:
            phase = self.phase
            if phase not in {"tool", "generating", "extra"}:
                return
            self.phase = "aborted"
            dropped = list(self.queued)
            self.queued.clear()
            self.tool_waiting.clear()
        if phase == "tool":
            self.emit({"type": "user", "parent_tool_use_id": None, "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": f"toolu_{self.round}", "is_error": True,
                 "content": "The user doesn't want to proceed with this tool use."}]}})
            reason = "aborted_tools"
            refs = [self.trigger]
        elif phase == "extra":
            # Stop during an extra native turn ends that turn's request.
            reason = "aborted_streaming"
            refs = list(self.requests[-1])
        else:
            reason = "aborted_streaming"
            refs = list(dict.fromkeys(r for request in self.requests for r in request))
        self.emit({"type": "user", "parent_tool_use_id": None, "message": {"role": "user", "content": [
            {"type": "text", "text": "[Request interrupted by user for tool use]"}]}})
        self.emit({"type": "result", "subtype": "error_during_execution", "is_error": True,
                   "terminal_reason": reason, "num_turns": self.round + 1,
                   "stop_reason": "tool_use", "user_message_uuids": refs, "queued_turn_count": 0})
        self.emit({"type": "command_lifecycle", "command_uuid": self.trigger, "state": "cancelled"})
        # 2.1.352: queued input the turn never read is discarded on Stop.
        for ref, _text in dropped:
            self.emit({"type": "command_lifecycle", "command_uuid": ref, "state": "discarded"})
        self.exit(0)


class FakeClaudeRunner:
    def __init__(self, config_dir: Path) -> None:
        self.config_dir = config_dir
        self.processes: list[FakeClaude] = []
        self.calls: list[dict[str, Any]] = []
        self.tools = 1
        self.version = "2.1.352"
        self.spawned = threading.Event()

    def spawn(self, argv, *, cwd, env, stdin_pipe: bool = False) -> FakeClaude:
        flag = "--resume" if "--resume" in argv else "--session-id"
        session_ref = argv[argv.index(flag) + 1]
        transcript = ClaudeAdapter(config_dir=self.config_dir, runner=self)._session_path(
            session_ref, Path(cwd)
        )
        process = FakeClaude(
            list(argv),
            session_ref=session_ref,
            transcript=transcript,
            worktree=Path(cwd),
            stdin_pipe=stdin_pipe,
            tools=self.tools,
            version=self.version,
        )
        self.calls.append({"argv": list(argv), "stdin_pipe": stdin_pipe})
        self.processes.append(process)
        self.spawned.set()
        return process


def _context(worktree: Path) -> ConversationContext:
    return ConversationContext(worktree=worktree, permission_mode="unrestricted")


class ClaudeSteerCase(LiveSteerCase):
    build = VERIFIED

    def setUp(self) -> None:
        super().setUp()
        self.config_dir = self.root / "claude-config"
        self.runner = FakeClaudeRunner(self.config_dir)

    def claude(self, _harness: str) -> ClaudeAdapter:
        return ClaudeAdapter(
            runner=self.runner,
            config_dir=self.config_dir,
            installed=lambda _env: self.build,
        )

    def start(self, **kwargs) -> conversation_broker.ConversationBroker:
        kwargs.setdefault("seat_probe", lambda _shortname: list(self.seats))
        return self.start_broker(self.claude, **kwargs)

    def chat(self) -> str:
        return self.add_conversation(harness="claude")

    def native(self, index: int = -1) -> FakeClaude:
        wait_for(lambda: len(self.runner.processes) > (index if index >= 0 else 0),
                 message="native process")
        return self.runner.processes[index]

    def tool_turn(self, message_id: int, index: int = 0) -> tuple[int, FakeClaude]:
        run_id = self.wait_run_attempt(message_id, 1)
        self.wait_run_state(run_id, "running")
        native = self.native(index)
        wait_for(native.tool_waiting.is_set, message="tool in flight")
        return run_id, native

    def finish_native(self, native: FakeClaude) -> None:
        # Its prompt may be read before its tool round starts.
        wait_for(lambda: native.tool_waiting.is_set() or native.exited.is_set(),
                 message="native tool or exit")
        if native.phase == "tool":
            native.release_tool()
        wait_for(native.exited.is_set, message="native exit")

    def steered_texts(self, native: FakeClaude) -> list[str]:
        return [text for _ref, text in native.inputs[1:]]

    def ordered(self, conversation: str) -> list[tuple[str, int | None]]:
        rows = self.rows(
            "SELECT event_type,message_id FROM conversation_events "
            "WHERE conversation_id=? ORDER BY sequence",
            conversation,
        )
        return [(row["event_type"], row["message_id"]) for row in rows]

    def tearDown(self) -> None:
        for native in self.runner.processes:
            if native.returncode is None:
                native.exit(-9)
        super().tearDown()


class ToolBurstTest(ClaudeSteerCase):
    def test_operator_and_job_result_join_the_running_tool_turn_in_order(self) -> None:
        conversation = self.chat()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        run_id, native = self.tool_turn(first)
        notice_wake, notice = self.pr_notice(7)
        operator = self.prompt(conversation, "operator follow-up")
        job_wake, job = self.job_wake(conversation)
        broker.notify()
        wait_for(
            lambda: self.steer_state(operator) == "acknowledged"
            and self.steer_state(job) == "acknowledged",
            message="both written",
        )
        # Written in queue order, the PR notice passed over (#458).
        wait_for(lambda: len(native.inputs) == 3, message="native read both")
        self.assertEqual(self.steered_texts(native), ["operator follow-up", self.body(job)])
        self.assertIsNone(self.steer_state(notice))
        # Accepted is not read: both still queued, nothing in the transcript.
        for message in (operator, job):
            self.assertEqual(self.message_state(message), "queued")
            self.assertEqual(self.outbox_state(message), "claimed")
        self.assertNotIn("message.steered", self.event_types(conversation))
        # The client refs are the exact native input uuids.
        refs = {row["message_id"]: row["client_ref"] for row in self.rows(
            "SELECT message_id,client_ref FROM conversation_steers")}
        self.assertEqual([ref for ref, _ in native.inputs[1:]], [refs[operator], refs[job]])

        native.release_tool()
        self.wait_run_state(run_id, "succeeded")
        wait_for(lambda: self.message_state(job) == "completed", message="job done")
        self.assertEqual(native.requests[-1], [native.inputs[0][0], refs[operator], refs[job]])
        for message in (operator, job):
            self.assertEqual(self.steer_state(message), "delivered")
            self.assertEqual(self.message_state(message), "completed")
        # One ordered transcript: tool done, both reads, then the reply.
        order = [
            (kind, message if kind == "message.steered" else None)
            for kind, message in self.ordered(conversation)
            if kind in {"tool.completed", "message.steered", "assistant.delta"}
        ]
        self.assertEqual(order[:4], [
            ("tool.completed", None), ("message.steered", operator),
            ("message.steered", job), ("assistant.delta", None)])
        # The job result's wake is consumed by the host run.
        ledger = self.row("SELECT wake_state,turn_run_id FROM runs WHERE message_id=?", job_wake)
        self.assertEqual((ledger["wake_state"], ledger["turn_run_id"]), ("consumed", run_id))
        # The notice runs at the boundary as its own turn, never steered.
        notice_run = self.wait_run_attempt(notice, 1)
        second = self.native(1)
        wait_for(lambda: second.inputs, message="notice prompt")
        self.assertEqual(second.inputs[0][1], self.body(notice))
        self.finish_native(second)
        self.wait_run_state(notice_run, "succeeded")
        self.assertIsNone(self.steer_state(notice))
        self.assertTrue(broker.wait_idle(3))
        self.assertEqual(len(self.runner.processes), 2)
        self.assertIn("--resume", second.argv)
        self.assertEqual(self.run_count(conversation), 2)
        del notice_wake

    def test_engine_wake_for_a_cli_recipient_is_never_written(self) -> None:
        self.seats = ["tui"]
        conversation = self.chat()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        run_id, native = self.tool_turn(first)
        _wake, job = self.job_wake(conversation)
        operator = self.prompt(conversation, "after the wake")
        broker.notify()
        time.sleep(0.5)
        # #424: the wake is not offered, and it holds the operator behind it.
        self.assertEqual(native.inputs[1:], [])
        self.assertIsNone(self.steer_state(job))
        self.assertIsNone(self.steer_state(operator))
        native.release_tool()
        self.wait_run_state(run_id, "succeeded")

    def test_input_outside_a_tool_call_claims_nothing_until_one_runs(self) -> None:
        self.runner.tools = 2
        conversation = self.chat()
        first = self.prompt(conversation, "two tools")
        broker = self.start()
        run_id, native = self.tool_turn(first)
        after = threading.Event()
        releaser = threading.Thread(
            target=native.release_tool, kwargs={"after_request": after}, daemon=True)
        releaser.start()
        wait_for(lambda: len(native.requests) == 2, message="second request")
        # Between tools: the window is closed, so nothing is claimed.
        later = self.prompt(conversation, "between tools")
        broker.notify()
        time.sleep(0.4)
        self.assertIsNone(self.steer_state(later))
        self.assertEqual(self.outbox_state(later), "pending")
        after.set()
        releaser.join(5)
        wait_for(native.tool_waiting.is_set, message="second tool")
        wait_for(lambda: self.steer_state(later) == "acknowledged", message="written")
        native.release_tool()
        self.wait_run_state(run_id, "succeeded")
        self.assertEqual(self.steer_state(later), "delivered")
        self.assertEqual(self.message_state(later), "completed")
        self.assertEqual(self.run_count(conversation), 1)


class _RacingWindowAdapter(ClaudeAdapter):
    """Reports the window open ``lies`` times more than it is: the broker's
    look and the write then disagree, as when a tool ends in between."""

    lies = 0

    def steer_window(self, turn: NativeTurn) -> bool:
        if _RacingWindowAdapter.lies > 0:
            _RacingWindowAdapter.lies -= 1
            return True
        return super().steer_window(turn)


class DeferredTest(ClaudeSteerCase):
    def claude(self, _harness: str) -> ClaudeAdapter:
        return _RacingWindowAdapter(
            runner=self.runner,
            config_dir=self.config_dir,
            installed=lambda _env: self.build,
        )

    def test_a_window_closed_before_the_write_releases_the_claim(self) -> None:
        self.runner.tools = 2
        conversation = self.chat()
        first = self.prompt(conversation, "two tools")
        broker = self.start()
        run_id, native = self.tool_turn(first)
        after = threading.Event()
        releaser = threading.Thread(
            target=native.release_tool, kwargs={"after_request": after}, daemon=True)
        releaser.start()
        wait_for(lambda: len(native.requests) == 2, message="between tools")
        time.sleep(0.2)
        later = self.prompt(conversation, "raced")
        released = []
        release = conversation_broker.BrokerStore.release_steer

        def recording(store, run, message):
            result = release(store, run, message)
            released.append(message)
            return result

        with mock.patch.object(conversation_broker.BrokerStore, "release_steer", recording):
            _RacingWindowAdapter.lies = 2
            broker.notify()
            wait_for(lambda: released == [later], message="claim released")
        # Nothing was written, nothing declined: the message is as it was.
        self.assertEqual(native.inputs[1:], [])
        self.assertIsNone(self.steer_state(later))
        self.assertEqual(self.outbox_state(later), "pending")
        self.assertEqual(self.message_state(later), "queued")
        after.set()
        releaser.join(5)
        wait_for(native.tool_waiting.is_set, message="second tool")
        wait_for(lambda: self.steer_state(later) == "acknowledged", message="written")
        native.release_tool()
        self.wait_run_state(run_id, "succeeded")
        self.assertEqual(self.steer_state(later), "delivered")
        self.assertEqual([text for _r, text in native.inputs], ["two tools", "raced"])
        self.assertEqual(self.run_count(conversation), 1)


class BoundaryTest(ClaudeSteerCase):
    def test_input_after_the_last_tool_waits_for_the_next_turn(self) -> None:
        conversation = self.chat()
        first = self.prompt(conversation, "one tool")
        broker = self.start()
        run_id, native = self.tool_turn(first)
        after = threading.Event()
        releaser = threading.Thread(
            target=native.release_tool, kwargs={"after_request": after}, daemon=True)
        releaser.start()
        wait_for(lambda: len(native.requests) == 2, message="final request")
        late = self.prompt(conversation, "too late")
        broker.notify()
        time.sleep(0.4)
        after.set()
        releaser.join(5)
        self.wait_run_state(run_id, "succeeded")
        self.assertIsNone(self.steer_state(late))
        self.assertEqual(native.inputs[1:], [])
        late_run = self.wait_run_attempt(late, 1)
        second = self.native(1)
        wait_for(lambda: second.inputs, message="late prompt")
        self.assertEqual(second.inputs[0][1], "too late")
        self.finish_native(second)
        self.wait_run_state(late_run, "succeeded")
        self.assertEqual(self.rows("SELECT * FROM conversation_steers"), [])

    def test_a_write_racing_tool_completion_runs_once_more_in_the_same_run(self) -> None:
        conversation = self.chat()
        first = self.prompt(conversation, "one tool")
        # A slow extra turn must not end the run early (linger) while the
        # written input is still owed.
        broker = self.start(linger_grace_seconds=0.2)
        run_id, native = self.tool_turn(first)
        native.extra_turn_pause = 0.8
        hold, drained = threading.Event(), threading.Event()
        releaser = threading.Thread(
            target=native.release_tool, kwargs={"hold": hold, "drained": drained},
            daemon=True)
        releaser.start()
        assert drained.wait(5)
        # The native drained its queue as the tool finished; its result has
        # not reached stdout yet, so the window still looks open.
        racing = self.prompt(conversation, "racing")
        broker.notify()
        wait_for(lambda: self.steer_state(racing) == "acknowledged", message="written")
        hold.set()
        releaser.join(5)
        self.wait_run_state(run_id, "succeeded", timeout=6)
        self.assertEqual(self.steer_state(racing), "delivered")
        self.assertEqual(self.message_state(racing), "completed")
        # One process, two native results, one run: no continuation, no
        # second launch, and the input was never written twice.
        self.assertEqual(len(self.runner.processes), 1)
        self.assertEqual([text for _r, text in native.inputs], ["one tool", "racing"])
        self.assertEqual(native.requests[-1], [native.inputs[1][0]])
        self.assertEqual(self.run_count(conversation), 1)
        self.assertNotIn("run.resumed", self.event_types(conversation))
        self.assertTrue(native.stdin_closed.is_set())
        order = [item for item in self.ordered(conversation)
                 if item[0] in {"message.steered", "assistant.delta"}]
        self.assertEqual(order[0][0], "assistant.delta")
        self.assertEqual(order[1], ("message.steered", racing))
        self.assertTrue(broker.wait_idle(3))


class _ReaderAheadAdapter(ClaudeAdapter):
    """Its reader already saw every steered input through to a result,
    lines the broker has not consumed yet: only the broker's own reads may
    keep the run open."""

    def steer_pending(self, turn: NativeTurn) -> bool:
        return False


class LateTurnTest(ClaudeSteerCase):
    """A steer written as the turn's last request began runs as one more
    native turn after the first result (native QA 657). That result is not
    the run's end: only the extra turn's own result, or the exit without
    one, is."""

    GRACE = 0.3

    def race(self, broker, native: FakeClaude, make) -> list[int]:
        """Release the tool and have ``make`` queue messages while the
        native has drained its queue but its result is not out yet."""
        hold, drained = threading.Event(), threading.Event()
        releaser = threading.Thread(
            target=native.release_tool, kwargs={"hold": hold, "drained": drained},
            daemon=True)
        releaser.start()
        assert drained.wait(5)
        messages = make()
        broker.notify()
        wait_for(lambda: all(self.steer_state(m) == "acknowledged" for m in messages),
                 message="written")
        hold.set()
        # The releasing thread goes on into the extra turns: not joined.
        return messages

    def run_state(self, run_id: int) -> str:
        return self.row("SELECT state FROM conversation_runs WHERE run_id=?", run_id)["state"]

    def wake(self, wake: int):
        return self.row("SELECT wake_state,turn_run_id FROM runs WHERE message_id=?", wake)

    def test_a_silent_extra_turn_past_the_grace_keeps_the_run_and_its_wake_open(self) -> None:
        conversation = self.chat()
        first = self.prompt(conversation, "one tool")
        broker = self.start(linger_grace_seconds=self.GRACE)
        run_id, native = self.tool_turn(first)
        native.extra_hold = threading.Event()
        wakes: list[int] = []

        def job() -> list[int]:
            wake, message = self.job_wake(conversation)
            wakes.append(wake)
            return [message]

        try:
            [late] = self.race(broker, native, job)
            wait_for(native.extra_requested.is_set, message="extra request")
            wait_for(lambda: self.steer_state(late) == "delivered", message="read")
            time.sleep(self.GRACE * 4)
            # The extra request read the wake and has no result yet.
            self.assertIsNone(native.poll())
            self.assertEqual(self.run_state(run_id), "running")
            self.assertEqual(self.message_state(first), "running")
            self.assertEqual(self.message_state(late), "running")
            self.assertNotEqual(self.wake(wakes[0])["wake_state"], "consumed")
        finally:
            native.extra_hold.set()
        self.wait_run_state(run_id, "succeeded")
        self.assertEqual(self.message_state(late), "completed")
        ledger = self.wake(wakes[0])
        self.assertEqual((ledger["wake_state"], ledger["turn_run_id"]), ("consumed", run_id))
        self.assertTrue(broker.wait_idle(3))
        self.assertEqual(len(self.runner.processes), 1)
        self.assertEqual(self.run_count(conversation), 1)
        self.assertNotIn("run.resumed", self.event_types(conversation))
        # Both native replies land in the one run, the read between them.
        order = [item for item in self.ordered(conversation)
                 if item[0] in {"message.steered", "assistant.delta", "run.completed"}]
        self.assertEqual(order, [("assistant.delta", first), ("message.steered", late),
                                 ("assistant.delta", first), ("run.completed", first)])

    def test_stop_in_the_extra_turn_past_the_grace_cancels_the_run(self) -> None:
        conversation = self.chat()
        first = self.prompt(conversation, "one tool")
        broker = self.start(linger_grace_seconds=self.GRACE)
        run_id, native = self.tool_turn(first)
        native.extra_hold = threading.Event()
        try:
            [late] = self.race(broker, native, lambda: [self.prompt(conversation, "late")])
            wait_for(lambda: self.steer_state(late) == "delivered", message="read")
            time.sleep(self.GRACE * 4)
            self.assertEqual(self.run_state(run_id), "running")
            broker.interrupt(run_id)
            self.wait_run_state(run_id, "cancelled")
        finally:
            native.extra_hold.set()
        self.assertEqual(native.signals, [signal.SIGINT])
        self.assertEqual(self.message_state(first), "cancelled")
        self.assertEqual(self.message_state(late), "cancelled")
        self.assertEqual(self.steer_state(late), "delivered")
        self.assertIn("run.interrupted", self.event_types(conversation))
        self.assertTrue(broker.wait_idle(3))
        time.sleep(0.3)
        # Read, so never replayed.
        self.assertEqual(len(self.runner.processes), 1)
        self.assertEqual(self.run_count(conversation), 1)
        self.assertEqual([text for _r, text in native.inputs], ["one tool", "late"])

    def test_an_extra_turn_that_exits_without_a_result_fails_the_run(self) -> None:
        conversation = self.chat()
        first = self.prompt(conversation, "one tool")
        broker = self.start(linger_grace_seconds=self.GRACE)
        run_id, native = self.tool_turn(first)
        native.extra_exit = 1
        [late] = self.race(broker, native, lambda: [self.prompt(conversation, "late")])
        self.wait_run_state(run_id, "failed")
        row = self.row("SELECT exit_code FROM conversation_runs WHERE run_id=?", run_id)
        self.assertEqual(row["exit_code"], 1)
        self.assertEqual(self.steer_state(late), "delivered")
        self.assertEqual(self.message_state(late), "failed")
        self.assertEqual(self.message_state(first), "failed")
        self.assertTrue(broker.wait_idle(3))
        time.sleep(0.3)
        self.assertEqual(len(self.runner.processes), 1)
        self.assertEqual(self.run_count(conversation), 1)
        self.assertNotIn("run.resumed", self.event_types(conversation))

    def started_then_exit(self, *, recorded: bool) -> tuple[str, int, int, FakeClaude]:
        conversation = self.chat()
        first = self.prompt(conversation, "one tool")
        broker = self.start(linger_grace_seconds=self.GRACE)
        run_id, native = self.tool_turn(first)
        native.extra_exit_before_request = 1
        native.extra_unrecorded = not recorded
        native.extra_hold = threading.Event()
        try:
            [late] = self.race(broker, native, lambda: [self.prompt(conversation, "late")])
            wait_for(lambda: native.phase == "extra", message="extra turn started")
            time.sleep(self.GRACE * 4)
            # Started is not read, but the first result no longer ends it.
            self.assertEqual(self.run_state(run_id), "running")
            self.assertEqual(self.steer_state(late), "acknowledged")
        finally:
            native.extra_hold.set()
        self.wait_run_state(run_id, "failed")
        self.assertTrue(broker.wait_idle(3))
        time.sleep(0.3)
        row = self.row("SELECT exit_code FROM conversation_runs WHERE run_id=?", run_id)
        self.assertEqual(row["exit_code"], 1)
        self.assertEqual(self.message_state(first), "failed")
        # Never replayed: one process, one run, the input written once.
        self.assertEqual(len(self.runner.processes), 1)
        self.assertEqual(self.run_count(conversation), 1)
        self.assertEqual([text for _r, text in native.inputs], ["one tool", "late"])
        self.assertEqual(native.requests[-1], [native.inputs[0][0]])
        return conversation, first, late, native

    def test_an_extra_turn_started_and_recorded_then_exiting_fails_and_delivers(self) -> None:
        _conversation, _first, late, _native = self.started_then_exit(recorded=True)
        # The transcript's user entry with the exact uuid proves the read.
        self.assertEqual(self.steer_state(late), "delivered")
        self.assertEqual(self.message_state(late), "failed")

    def test_an_extra_turn_started_but_unrecorded_then_exiting_stays_in_doubt(self) -> None:
        conversation, _first, late, _native = self.started_then_exit(recorded=False)
        # Started alone proves nothing either way: failed visibly, not resent.
        self.assertEqual(self.steer_state(late), "unknown")
        self.assertEqual(self.message_state(late), "failed")
        self.assertIn("message.steer.failed", self.event_types(conversation))

    def truncated_then_exit(self, *, recorded: bool, stop: bool = False):
        conversation = self.chat()
        first = self.prompt(conversation, "one tool")
        broker = self.start(linger_grace_seconds=self.GRACE, recovery_seconds=0.2)
        run_id, native = self.tool_turn(first)
        native.extra_exit_before_request = -signal.SIGKILL
        native.extra_truncated = True
        native.extra_unrecorded = not recorded
        native.extra_hold = threading.Event()
        try:
            [late] = self.race(broker, native, lambda: [self.prompt(conversation, "late")])
            wait_for(lambda: native.phase == "extra", message="extra turn started")
            time.sleep(self.GRACE * 4)
            # The stream broke off on a cut line while the child lives: the
            # run neither ends on the earlier result nor drops the child.
            self.assertEqual(self.run_state(run_id), "running")
            self.assertIsNone(native.poll())
            self.assertEqual(native.signals, [])
            if stop:
                broker.interrupt(run_id)
                wait_for(lambda: native.signals, message="stop delivered")
        finally:
            native.extra_hold.set()
        self.wait_run_state(run_id, "cancelled" if stop else "failed")
        self.assertTrue(broker.wait_idle(3))
        time.sleep(0.3)
        self.assertEqual(len(self.runner.processes), 1)
        self.assertEqual(self.run_count(conversation), 1)
        self.assertEqual([text for _r, text in native.inputs], ["one tool", "late"])
        self.assertEqual(native.requests[-1], [native.inputs[0][0]])
        return conversation, run_id, first, late

    def test_a_cut_line_after_a_recorded_start_fails_the_run_and_delivers(self) -> None:
        _conversation, run_id, first, late = self.truncated_then_exit(recorded=True)
        row = self.row("SELECT error_detail FROM conversation_runs WHERE run_id=?", run_id)
        self.assertIn("exited (-9)", row["error_detail"])
        self.assertEqual(self.message_state(first), "failed")
        self.assertEqual(self.steer_state(late), "delivered")
        self.assertEqual(self.message_state(late), "failed")

    def test_a_cut_line_after_an_unrecorded_start_fails_the_run_in_doubt(self) -> None:
        conversation, _run_id, first, late = self.truncated_then_exit(recorded=False)
        self.assertEqual(self.message_state(first), "failed")
        self.assertEqual(self.steer_state(late), "unknown")
        self.assertEqual(self.message_state(late), "failed")
        self.assertIn("message.steer.failed", self.event_types(conversation))

    def test_stop_after_a_cut_line_cancels_the_run(self) -> None:
        _conversation, _run_id, first, late = self.truncated_then_exit(recorded=True, stop=True)
        self.assertEqual(self.message_state(first), "cancelled")
        self.assertEqual(self.steer_state(late), "delivered")
        self.assertEqual(self.message_state(late), "cancelled")

    def unaccounted_exit(self, *, lifecycle: str, recorded: bool, stop: bool = False):
        """The late input's extra turn dies (-9) before its request, with
        stdout showing none (``absent``) or part (``cut``) of its start."""
        conversation = self.chat()
        first = self.prompt(conversation, "one tool")
        broker = self.start(linger_grace_seconds=self.GRACE, recovery_seconds=0.2)
        run_id, native = self.tool_turn(first)
        native.extra_lifecycle = lifecycle
        native.extra_unrecorded = not recorded
        native.extra_exit_before_request = -signal.SIGKILL
        native.extra_hold = threading.Event()
        try:
            [late] = self.race(broker, native, lambda: [self.prompt(conversation, "late")])
            wait_for(lambda: native.phase == "extra", message="extra turn started")
            time.sleep(self.GRACE * 4)
            # Only the earlier success is on stdout: nothing ends the run
            # while the process lives.
            self.assertEqual(self.run_state(run_id), "running")
            self.assertIsNone(native.poll())
            self.assertEqual(native.signals, [])
            if stop:
                broker.interrupt(run_id)
                wait_for(lambda: native.signals, message="stop delivered")
        finally:
            native.extra_hold.set()
        self.wait_run_state(run_id, "cancelled" if stop else "failed")
        self.assertTrue(broker.wait_idle(3))
        time.sleep(0.3)
        self.assertEqual(len(self.runner.processes), 1)
        self.assertEqual(self.run_count(conversation), 1)
        self.assertEqual([text for _r, text in native.inputs], ["one tool", "late"])
        self.assertEqual(native.requests[-1], [native.inputs[0][0]])
        return conversation, run_id, first, late

    def test_a_clean_eof_after_a_crash_with_the_input_recorded_fails_and_delivers(self) -> None:
        _conversation, run_id, first, late = self.unaccounted_exit(lifecycle="absent", recorded=True)
        row = self.row("SELECT exit_code FROM conversation_runs WHERE run_id=?", run_id)
        self.assertEqual(row["exit_code"], -signal.SIGKILL)
        self.assertEqual(self.message_state(first), "failed")
        self.assertEqual(self.steer_state(late), "delivered")
        self.assertEqual(self.message_state(late), "failed")

    def test_a_clean_eof_after_a_crash_with_no_record_leaves_the_input_in_doubt(self) -> None:
        conversation, _run_id, first, late = self.unaccounted_exit(lifecycle="absent", recorded=False)
        self.assertEqual(self.message_state(first), "failed")
        # Absent from a crashed turn's stream is no proof it went unread.
        self.assertEqual(self.steer_state(late), "unknown")
        self.assertEqual(self.message_state(late), "failed")
        self.assertIn("message.steer.failed", self.event_types(conversation))

    def test_a_cut_lifecycle_line_with_the_input_recorded_fails_and_delivers(self) -> None:
        _conversation, _run_id, first, late = self.unaccounted_exit(lifecycle="cut", recorded=True)
        self.assertEqual(self.message_state(first), "failed")
        self.assertEqual(self.steer_state(late), "delivered")
        self.assertEqual(self.message_state(late), "failed")

    def test_a_cut_lifecycle_line_with_no_record_leaves_the_input_in_doubt(self) -> None:
        conversation, _run_id, first, late = self.unaccounted_exit(lifecycle="cut", recorded=False)
        self.assertEqual(self.message_state(first), "failed")
        self.assertEqual(self.steer_state(late), "unknown")
        self.assertEqual(self.message_state(late), "failed")
        self.assertIn("message.steer.failed", self.event_types(conversation))

    def test_stop_after_a_cut_lifecycle_line_cancels_the_run(self) -> None:
        _conversation, _run_id, first, late = self.unaccounted_exit(
            lifecycle="cut", recorded=True, stop=True)
        self.assertEqual(self.message_state(first), "cancelled")
        self.assertEqual(self.steer_state(late), "delivered")
        self.assertEqual(self.message_state(late), "cancelled")

    def test_inputs_read_by_successive_extra_turns_wait_for_the_last_result(self) -> None:
        conversation = self.chat()
        first = self.prompt(conversation, "one tool")
        broker = self.start(linger_grace_seconds=self.GRACE)
        run_id, native = self.tool_turn(first)
        # One input per extra turn; the second one is slow.
        native.extra_batch = 1
        native.extra_unheld = 1
        native.extra_hold = threading.Event()
        try:
            a, b = self.race(broker, native, lambda: [
                self.prompt(conversation, "same text"), self.prompt(conversation, "same text")])
            wait_for(lambda: self.steer_state(b) == "delivered", message="second read")
            time.sleep(self.GRACE * 4)
            # The second extra turn's result is still owed.
            self.assertEqual(self.run_state(run_id), "running")
            self.assertEqual((self.message_state(a), self.message_state(b)),
                             ("running", "running"))
        finally:
            native.extra_hold.set()
        self.wait_run_state(run_id, "succeeded")
        refs = {row["message_id"]: row["client_ref"] for row in self.rows(
            "SELECT message_id,client_ref FROM conversation_steers")}
        self.assertEqual(native.requests[-2:], [[refs[a]], [refs[b]]])
        for message in (a, b):
            self.assertEqual(self.steer_state(message), "delivered")
            self.assertEqual(self.message_state(message), "completed")
        self.assertTrue(broker.wait_idle(3))
        self.assertEqual(len(self.runner.processes), 1)
        self.assertEqual(self.run_count(conversation), 1)

    def reader_ahead(self) -> None:
        self.claude = lambda _h: _ReaderAheadAdapter(
            runner=self.runner, config_dir=self.config_dir, installed=lambda _env: self.build)

    def test_the_broker_waits_for_reads_it_consumed_not_the_adapter_reader(self) -> None:
        self.reader_ahead()
        conversation = self.chat()
        first = self.prompt(conversation, "one tool")
        broker = self.start(linger_grace_seconds=self.GRACE)
        run_id, native = self.tool_turn(first)
        # The extra turn reads only after the grace; until the broker sees
        # that read, the first result stays held.
        native.extra_turn_pause = self.GRACE * 6
        [late] = self.race(broker, native, lambda: [self.prompt(conversation, "late")])
        wait_for(lambda: native.phase == "extra", message="first result out")
        time.sleep(self.GRACE * 3)
        self.assertEqual(self.run_state(run_id), "running")
        self.assertEqual(self.steer_state(late), "acknowledged")
        self.wait_run_state(run_id, "succeeded")
        self.assertEqual(self.steer_state(late), "delivered")
        self.assertEqual(self.message_state(late), "completed")
        self.assertTrue(broker.wait_idle(3))
        self.assertEqual(self.run_count(conversation), 1)
        self.assertNotIn("run.resumed", self.event_types(conversation))

    def test_a_read_the_broker_consumed_voids_the_held_result(self) -> None:
        self.reader_ahead()
        conversation = self.chat()
        first = self.prompt(conversation, "one tool")
        broker = self.start(linger_grace_seconds=self.GRACE)
        run_id, native = self.tool_turn(first)
        native.extra_hold = threading.Event()
        try:
            [late] = self.race(broker, native, lambda: [self.prompt(conversation, "late")])
            wait_for(lambda: self.steer_state(late) == "delivered", message="read")
            time.sleep(self.GRACE * 4)
            # The first result came before the read: it ends nothing.
            self.assertEqual(self.run_state(run_id), "running")
            self.assertEqual(self.message_state(late), "running")
        finally:
            native.extra_hold.set()
        self.wait_run_state(run_id, "succeeded")
        self.assertEqual(self.message_state(late), "completed")
        self.assertTrue(broker.wait_idle(3))
        self.assertEqual(self.run_count(conversation), 1)
        self.assertNotIn("run.resumed", self.event_types(conversation))


class StopTest(ClaudeSteerCase):
    def test_stop_before_the_read_returns_the_message_once(self) -> None:
        conversation = self.chat()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        run_id, native = self.tool_turn(first)
        unread = self.prompt(conversation, "unread follow-up")
        broker.notify()
        wait_for(lambda: self.steer_state(unread) == "acknowledged", message="written")
        broker.interrupt(run_id)
        self.wait_run_state(run_id, "cancelled")
        self.assertEqual(native.signals, [signal.SIGINT])
        # Proven unread from the whole stream and the exit: queued once.
        wait_for(lambda: self.steer_state(unread) == "declined", message="returned")
        next_run = self.wait_run_attempt(unread, 1)
        second = self.native(1)
        wait_for(lambda: second.inputs, message="unread follow-up prompt")
        self.assertEqual(second.inputs[0][1], "unread follow-up")
        self.finish_native(second)
        self.wait_run_state(next_run, "succeeded")
        self.assertEqual(self.message_state(unread), "completed")
        self.assertEqual(len(self.runner.processes), 2)
        self.assertEqual(native.requests, [[native.inputs[0][0]]])
        self.assertNotIn("message.steered", self.event_types(conversation))

    def test_stop_after_the_read_ends_the_message_with_the_turn(self) -> None:
        conversation = self.chat()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        run_id, native = self.tool_turn(first)
        read = self.prompt(conversation, "read then stopped")
        broker.notify()
        wait_for(lambda: self.steer_state(read) == "acknowledged", message="written")
        after = threading.Event()
        releaser = threading.Thread(
            target=native.release_tool, kwargs={"after_request": after}, daemon=True)
        releaser.start()
        wait_for(lambda: self.steer_state(read) == "delivered", message="read")
        self.assertEqual(self.message_state(read), "running")
        broker.interrupt(run_id)
        after.set()
        releaser.join(5)
        self.wait_run_state(run_id, "cancelled")
        self.assertEqual(self.message_state(read), "cancelled")
        self.assertTrue(broker.wait_idle(3))
        time.sleep(0.3)
        self.assertEqual(len(self.runner.processes), 1)
        self.assertEqual(self.run_count(conversation), 1)

    def test_close_cancels_held_input_and_the_child_is_reaped(self) -> None:
        import conversation_routes

        conversation = self.chat()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        run_id, native = self.tool_turn(first)
        held = self.prompt(conversation, "held at close")
        broker.notify()
        wait_for(lambda: self.steer_state(held) == "acknowledged", message="written")
        con = db_driver.connect(str(self.db_path))
        try:
            with db_driver.write_transaction(con, "test.close"):
                conversation_routes._begin_close(con, conversation, "running")
        finally:
            con.close()
        self.assertEqual(self.message_state(held), "cancelled")
        # Close terminates the process (shell_liveness in production).
        native.terminate()
        wait_for(lambda: self.row("SELECT state FROM conversation_runs WHERE run_id=?",
                                  run_id)["state"] in {"failed", "cancelled", "unknown"},
                 message="run ended")
        self.assertTrue(broker.wait_idle(3))
        self.assertTrue(native.stdin_closed.is_set())
        self.assertEqual(self.message_state(held), "cancelled")
        self.assertEqual(self.outbox_state(held), "cancelled")
        self.assertNotIn("message.steered", self.event_types(conversation))
        time.sleep(0.3)
        self.assertEqual(len(self.runner.processes), 1)


class CompatibilityTest(ClaudeSteerCase):
    build = "2.1.322 (Claude Code)"

    def test_an_unverified_build_keeps_the_prompt_launch_and_the_queue(self) -> None:
        conversation = self.chat()
        first = self.prompt(conversation, "long task")
        broker = self.start()
        run_id, native = self.tool_turn(first)
        self.assertEqual(self.runner.calls[0]["stdin_pipe"], False)
        argv = native.argv
        self.assertEqual(argv[argv.index("-p") + 1], "long task")
        self.assertNotIn("--input-format", argv)
        follow = self.prompt(conversation, "follow-up")
        broker.notify()
        time.sleep(0.4)
        self.assertIsNone(self.steer_state(follow))
        native.release_tool()
        self.wait_run_state(run_id, "succeeded")
        follow_run = self.wait_run_attempt(follow, 1)
        self.finish_native(self.native(1))
        self.wait_run_state(follow_run, "succeeded")
        self.assertEqual(self.rows("SELECT * FROM conversation_steers"), [])


class ResumeTest(ClaudeSteerCase):
    def test_resumed_turn_tells_identical_texts_apart_by_uuid(self) -> None:
        conversation = self.chat()
        first = self.prompt(conversation, "first")
        self.runner.tools = 0
        broker = self.start()
        first_run = self.wait_run_attempt(first, 1)
        self.wait_run_state(first_run, "succeeded")
        self.runner.tools = 1
        second = self.prompt(conversation, "second")
        broker.notify()
        run_id, native = self.tool_turn(second, index=1)
        self.assertIn("--resume", native.argv)
        self.assertIn("--input-format", native.argv)
        same_one = self.prompt(conversation, "same")
        same_two = self.prompt(conversation, "same")
        broker.notify()
        wait_for(
            lambda: self.steer_state(same_one) == "acknowledged"
            and self.steer_state(same_two) == "acknowledged",
            message="both written",
        )
        refs = [ref for ref, _ in native.inputs[1:]]
        self.assertEqual(len(set(refs)), 2)
        native.release_tool()
        self.wait_run_state(run_id, "succeeded")
        for message in (same_one, same_two):
            self.assertEqual(self.steer_state(message), "delivered")
            self.assertEqual(self.message_state(message), "completed")
        self.assertEqual(len(self.runner.processes), 2)

    def test_an_in_turn_compaction_stops_steering(self) -> None:
        conversation = self.chat()
        first = self.prompt(conversation, "big task")
        broker = self.start()
        run_id, native = self.tool_turn(first)
        native.emit({"type": "system", "subtype": "compact_boundary",
                     "compact_metadata": {"trigger": "auto", "pre_tokens": 1000}})
        wait_for(lambda: "context.compacted" in self.event_types(conversation),
                 message="compaction recorded")
        follow = self.prompt(conversation, "after compaction")
        broker.notify()
        time.sleep(0.4)
        self.assertIsNone(self.steer_state(follow))
        native.release_tool()
        self.wait_run_state(run_id, "succeeded")
        follow_run = self.wait_run_attempt(follow, 1)
        self.finish_native(self.native(1))
        self.wait_run_state(follow_run, "succeeded")


class RecoveryTest(ClaudeSteerCase):
    def _orphaned(self, *, recorded: bool) -> tuple[str, int, int, ClaudeAdapter]:
        session = "77777777-7777-4777-8777-000000000002"
        conversation, _trigger, run_id = self.add_live_run(
            state="running",
            session_after=session,
            runner_ref=f"claude-{uuid.uuid4()}",
            harness="claude",
        )
        steered = self.prompt(conversation, "in doubt")
        ref = str(uuid.uuid4())
        con = self.connect()
        con.execute(
            "UPDATE conversation_outbox SET state='claimed',claim_owner='dead',"
            "claimed_at='2026-07-29 00:00:00',lease_expires_at='2026-07-29 00:00:30' "
            "WHERE message_id=?", (steered,))
        con.execute(
            "INSERT INTO conversation_steers (message_id,conversation_id,run_id,"
            "state,client_ref) VALUES (?,?,?,'acknowledged',?)",
            (steered, conversation, run_id, ref))
        con.commit()
        con.close()
        adapter = self.claude("claude")
        transcript = adapter._session_path(session, self.worktree.resolve())
        transcript.parent.mkdir(parents=True, exist_ok=True)

        def entry(raw: dict) -> str:
            return json.dumps({"sessionId": session, "cwd": str(self.worktree.resolve()), **raw}) + "\n"

        transcript.write_text(entry({"type": "user", "uuid": str(uuid.uuid4()),
                                     "message": {"content": "earlier"}}))
        offset = transcript.stat().st_size
        lines = [entry({"type": "user", "uuid": str(uuid.uuid4()),
                        "message": {"content": [{"type": "text", "text": "trigger"}]}})]
        if recorded:
            lines.append(entry({"type": "attachment", "attachment": {
                "type": "queued_command", "source_uuid": ref,
                "prompt": [{"type": "text", "text": "in doubt"}]}}))
        lines.append(entry({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "own reply"}]}}))
        with transcript.open("a") as stream:
            stream.write("".join(lines))
        self.name_live_process(conversation, run_id, pid=4194399, start_ticks=9001,
                               transcript_path=str(transcript), transcript_offset=offset)
        return conversation, run_id, steered, adapter

    def test_recovered_turn_settles_a_recorded_input_without_resending(self) -> None:
        _conversation, run_id, steered, adapter = self._orphaned(recorded=True)
        self.start_broker(lambda _h: adapter, recovery_seconds=1)
        self.wait_run_state(run_id, "succeeded", timeout=6)
        wait_for(lambda: self.message_state(steered) == "completed", message="done")
        self.assertEqual(self.steer_state(steered), "delivered")
        self.assertEqual(self.runner.processes, [])

    def test_recovered_turn_without_a_record_fails_visibly_and_never_resends(self) -> None:
        conversation, run_id, steered, adapter = self._orphaned(recorded=False)
        self.start_broker(lambda _h: adapter, recovery_seconds=1)
        self.wait_run_state(run_id, "succeeded", timeout=6)
        wait_for(lambda: self.message_state(steered) == "failed", message="failed")
        self.assertEqual(self.steer_state(steered), "unknown")
        self.assertIn("message.steer.failed", self.event_types(conversation))
        time.sleep(0.3)
        self.assertEqual(self.runner.processes, [])

    def _append(self, run_id: int, *entries: dict) -> None:
        run = self.row("SELECT transcript_path,harness_session_after AS session "
                       "FROM conversation_runs WHERE run_id=?", run_id)
        with Path(run["transcript_path"]).open("a") as stream:
            for raw in entries:
                stream.write(json.dumps({"sessionId": run["session"],
                                         "cwd": str(self.worktree.resolve()), **raw}) + "\n")

    def _attach_to_exit(self, run_id: int, adapter: ClaudeAdapter, state: str, then=None):
        real = conversation_broker.active_chat_registry.process_identity
        alive = threading.Event()
        alive.set()

        def identity(pid):
            if str(pid) == "4194399":
                return (4194399, 9001) if alive.is_set() else None
            return real(pid)

        adapter.attach_poll_seconds = 0.05
        with mock.patch.object(conversation_broker.active_chat_registry,
                               "process_identity", side_effect=identity), \
             mock.patch.object(adapter, "attach", wraps=adapter.attach) as attach:
            broker = self.start_broker(lambda _h: adapter, recovery_seconds=1)
            wait_for(lambda: attach.call_count == 1, message="attached")
            if then is not None:
                then()
            # The live process reads the transcript to its end, then exits.
            time.sleep(0.3)
            alive.clear()
            self.wait_run_state(run_id, state, timeout=6)
            self.assertTrue(broker.wait_idle(3))
        self.assertEqual(attach.call_count, 1)
        self.assertEqual(self.runner.processes, [])

    def test_attach_keeps_the_run_slice_for_settlement(self) -> None:
        conversation, run_id, steered, adapter = self._orphaned(recorded=True)
        self._attach_to_exit(run_id, adapter, "succeeded")
        # The input and the reply were recorded before the attach cursor
        # passed them: the run's own slice still proves the read, once.
        self.assertEqual(self.steer_state(steered), "delivered")
        self.assertEqual(self.message_state(steered), "completed")
        self.assertEqual(self.event_types(conversation).count("message.steered"), 1)
        self.assertEqual(self.runner.processes, [])
        self.assertEqual(self.run_count(conversation), 1)

    def test_attach_never_completes_an_unanswered_input_from_an_earlier_reply(self) -> None:
        conversation, run_id, steered, adapter = self._orphaned(recorded=False)
        ref = self.row("SELECT client_ref FROM conversation_steers WHERE message_id=?",
                       steered)["client_ref"]
        # The late input started its own native turn after the first reply,
        # then the process died before answering it.
        self._append(run_id, {"type": "user", "uuid": ref, "message": {
            "content": [{"type": "text", "text": "in doubt"}]}},
            {"type": "last-prompt", "lastPrompt": "in doubt"})
        self._attach_to_exit(run_id, adapter, "failed")
        self.assertEqual(self.steer_state(steered), "delivered")
        self.assertEqual(self.message_state(steered), "failed")
        self.assertEqual(self.run_count(conversation), 1)

    def test_attach_never_completes_a_turn_whose_last_reply_only_calls_tools(self) -> None:
        conversation, run_id, steered, adapter = self._orphaned(recorded=True)
        self._append(run_id, {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "let me look"},
            {"type": "tool_use", "id": "toolu_9", "name": "Read", "input": {}}]}})
        self._attach_to_exit(run_id, adapter, "failed")
        self.assertEqual(self.steer_state(steered), "delivered")
        self.assertEqual(self.message_state(steered), "failed")
        self.assertEqual(self.run_count(conversation), 1)


class AttachOrderTest(RecoveryTest):
    """Flag #841: a broker restart re-attaches to a live turn that read a
    late input after its first reply. The read lands between the replies,
    and output stored before a recorded read is never replayed under it."""

    SESSION = "77777777-7777-4777-8777-000000000841"

    def scene(self, bodies: tuple[str, ...], *, delivered: int = 0, stored: list | None = None):
        """A live run whose transcript holds the trigger and reply 2; the
        first ``delivered`` steers' reads (and reply 2) are already stored."""
        conversation, _trigger, run_id = self.add_live_run(
            state="running", session_after=self.SESSION,
            runner_ref=f"claude-{uuid.uuid4()}", harness="claude")
        messages = [self.prompt(conversation, body) for body in bodies]
        refs = [str(uuid.uuid4()) for _ in bodies]
        con = self.connect()
        for message, ref in zip(messages, refs):
            con.execute(
                "UPDATE conversation_outbox SET state='claimed',claim_owner='dead',"
                "claimed_at='2026-07-29 00:00:00',lease_expires_at='2026-07-29 00:00:30' "
                "WHERE message_id=?", (message,))
            con.execute(
                "INSERT INTO conversation_steers (message_id,conversation_id,run_id,"
                "state,client_ref) VALUES (?,?,?,'acknowledged',?)",
                (message, conversation, run_id, ref))
        con.commit()
        con.close()
        adapter = self.claude("claude")
        adapter.attach_poll_seconds = 0.05
        transcript = adapter._session_path(self.SESSION, self.worktree.resolve())
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text(self.line({"type": "user", "uuid": str(uuid.uuid4()),
                                         "message": {"content": "earlier"}}))
        offset = transcript.stat().st_size
        with transcript.open("a") as stream:
            stream.write(self.line({"type": "user", "uuid": str(uuid.uuid4()), "message": {
                "content": [{"type": "text", "text": "trigger"}]}}) + self.reply("response 2"))
        self.name_live_process(conversation, run_id, pid=4194399, start_ticks=9001,
                               transcript_path=str(transcript), transcript_offset=offset)
        if delivered and stored is None:
            stored = ["response 2", *range(delivered)]
        if stored:
            # What the live worker stored before the restart, in its order:
            # a reply text, or the read of steer number i.
            conversation_broker.BrokerStore(self.db_path).append_events(run_id, [
                conversation_broker.SteerRead(run_id, messages[item]) if isinstance(item, int)
                else conversation_broker.NormalizedEvent(
                    "assistant.delta", {"text": item}, "text_delta")
                for item in stored])
        return conversation, run_id, messages, refs, adapter, transcript

    def line(self, raw: dict) -> str:
        return json.dumps({"sessionId": self.SESSION, "cwd": str(self.worktree.resolve()),
                           **raw}) + "\n"

    def reply(self, text: str) -> str:
        return self.line({"type": "assistant", "message": {"content": [
            {"type": "text", "text": text}]}})

    def late(self, ref: str, text: str) -> str:
        return self.line({"type": "user", "uuid": ref, "message": {"content": [
            {"type": "text", "text": text}]}})

    def told(self, conversation: str) -> list:
        """Replies and reads, in stored order."""
        told = []
        for row in self.rows("SELECT event_type,payload,message_id FROM conversation_events "
                             "WHERE conversation_id=? ORDER BY sequence", conversation):
            if row["event_type"] == "assistant.delta":
                told.append(json.loads(row["payload"])["text"])
            elif row["event_type"] == "message.steered":
                told.append(("read", row["message_id"]))
        return told

    def stored_reply(self, conversation: str, text: str):
        return lambda: text in self.told(conversation)

    def appender(self, transcript: Path, data: str, after=None):
        def then() -> None:
            if after is not None:
                wait_for(after, message="first drain stored")
            with transcript.open("a") as stream:
                stream.write(data)
        return then

    def test_an_unrecorded_read_lands_between_the_replies(self) -> None:
        conversation, run_id, [late], [ref], adapter, transcript = self.scene(("late",))
        self._attach_to_exit(run_id, adapter, "succeeded", then=self.appender(
            transcript, self.late(ref, "late") + self.reply("response 3"),
            after=self.stored_reply(conversation, "response 2")))
        self.assertEqual(self.told(conversation),
                         ["response 2", ("read", late), "response 3"])
        self.assertEqual(self.steer_state(late), "delivered")
        self.assertEqual(self.message_state(late), "completed")
        self.assertEqual(self.run_count(conversation), 1)

    def test_an_unrecorded_read_with_no_reply_yet_fails_after_the_first(self) -> None:
        conversation, run_id, [late], [ref], adapter, transcript = self.scene(("late",))
        self._attach_to_exit(run_id, adapter, "failed", then=self.appender(
            transcript, self.late(ref, "late"),
            after=self.stored_reply(conversation, "response 2")))
        self.assertEqual(self.told(conversation), ["response 2", ("read", late)])
        self.assertEqual(self.steer_state(late), "delivered")
        self.assertEqual(self.message_state(late), "failed")

    def recorded_read(self, *, final: bool) -> None:
        conversation, run_id, [late], [ref], adapter, transcript = self.scene(
            ("late",), delivered=1)
        with transcript.open("a") as stream:
            stream.write(self.late(ref, "late"))
        self._attach_to_exit(
            run_id, adapter, "succeeded" if final else "failed",
            then=self.appender(transcript, self.reply("response 3")) if final else None)
        expected = ["response 2", ("read", late)] + (["response 3"] if final else [])
        self.assertEqual(self.told(conversation), expected)
        self.assertEqual(self.steer_state(late), "delivered")
        self.assertEqual(self.message_state(late), "completed" if final else "failed")
        self.assertEqual(self.event_types(conversation).count("message.steered"), 1)
        self.assertEqual(self.run_count(conversation), 1)

    def test_a_recorded_read_and_its_reply_follow_the_stored_reply_once(self) -> None:
        self.recorded_read(final=True)

    def test_a_recorded_read_with_no_reply_yet_replays_nothing_under_it(self) -> None:
        self.recorded_read(final=False)

    def test_equal_texts_are_told_apart_by_their_ids(self) -> None:
        conversation, run_id, [first, second], [ref_a, ref_b], adapter, transcript = self.scene(
            ("same", "same"), delivered=1)
        with transcript.open("a") as stream:
            stream.write(self.late(ref_a, "same") + self.reply("response 3"))
        self._attach_to_exit(run_id, adapter, "succeeded", then=self.appender(
            transcript, self.late(ref_b, "same") + self.reply("response 4"),
            after=self.stored_reply(conversation, "response 3")))
        self.assertEqual(self.told(conversation), [
            "response 2", ("read", first), "response 3", ("read", second), "response 4"])
        for message in (first, second):
            self.assertEqual(self.steer_state(message), "delivered")
            self.assertEqual(self.message_state(message), "completed")

    def test_a_split_entry_is_read_once_it_is_whole(self) -> None:
        conversation, run_id, [late], [ref], adapter, transcript = self.scene(("late",))
        entry = self.late(ref, "late")
        with transcript.open("a") as stream:
            stream.write(entry[:25])
        self._attach_to_exit(run_id, adapter, "succeeded", then=self.appender(
            transcript, entry[25:] + self.reply("response 3"),
            after=self.stored_reply(conversation, "response 2")))
        self.assertEqual(self.told(conversation),
                         ["response 2", ("read", late), "response 3"])

    def polled(self, adapter: ClaudeAdapter, times: int):
        """Patch the boundary search; ``then`` waits for ``times`` polls."""
        calls = mock.patch.object(adapter, "_past_inputs", wraps=adapter._past_inputs)
        return calls, lambda search: wait_for(lambda: search.call_count >= times,
                                              message=f"{times} attach polls")

    def late_entry(self, *, split: bool) -> None:
        conversation, run_id, [late], [ref], adapter, transcript = self.scene(
            ("late",), delivered=1)
        entry = self.late(ref, "late")
        head = entry[:25] if split else ""
        with transcript.open("a") as stream:
            stream.write(head)
        patch, polls = self.polled(adapter, 3)
        with patch as search:
            def then() -> None:
                polls(search)
                with transcript.open("a") as stream:
                    stream.write(entry[len(head):] + self.reply("response 3"))
            self._attach_to_exit(run_id, adapter, "succeeded", then=then)
        self.assertEqual(self.told(conversation), ["response 2", ("read", late), "response 3"])
        self.assertEqual(self.message_state(late), "completed")

    def test_a_stored_read_whose_entry_is_absent_at_first_replays_nothing_before_it(self) -> None:
        self.late_entry(split=False)

    def test_a_stored_read_whose_entry_is_split_at_first_replays_nothing_before_it(self) -> None:
        self.late_entry(split=True)

    def test_a_stored_read_whose_entry_never_comes_fails_and_replays_nothing(self) -> None:
        conversation, run_id, [late], [_ref], adapter, _transcript = self.scene(
            ("late",), delivered=1)
        self._attach_to_exit(run_id, adapter, "failed")
        self.assertEqual(self.told(conversation), ["response 2", ("read", late)])
        self.assertEqual(self.row("SELECT error_code FROM conversation_runs WHERE run_id=?",
                                  run_id)["error_code"], "HARNESS_TRANSCRIPT_INCOMPLETE")
        self.assertEqual(self.steer_state(late), "delivered")
        self.assertEqual(self.message_state(late), "failed")

    def test_attach_waits_for_the_entry_of_every_stored_read(self) -> None:
        conversation, run_id, [first, second], [ref_a, ref_b], adapter, transcript = self.scene(
            ("same", "same"), stored=["response 2", 0, "response 3", 1])
        with transcript.open("a") as stream:
            stream.write(self.late(ref_a, "same") + self.reply("response 3"))
        patch, polls = self.polled(adapter, 3)
        with patch as search:
            def then() -> None:
                polls(search)
                with transcript.open("a") as stream:
                    stream.write(self.late(ref_b, "same") + self.reply("response 4"))
            self._attach_to_exit(run_id, adapter, "succeeded", then=then)
        self.assertEqual(self.told(conversation), [
            "response 2", ("read", first), "response 3", ("read", second), "response 4"])
        self.assertEqual(self.event_types(conversation).count("message.steered"), 2)

    def test_a_second_recovery_resumes_after_the_read_the_first_stored(self) -> None:
        conversation, run_id, [late], [ref], adapter, transcript = self.scene(("late",))
        real = conversation_broker.active_chat_registry.process_identity
        alive = threading.Event()
        alive.set()

        def identity(pid):
            if str(pid) == "4194399":
                return (4194399, 9001) if alive.is_set() else None
            return real(pid)

        with mock.patch.object(conversation_broker.active_chat_registry,
                               "process_identity", side_effect=identity):
            first = self.start_broker(lambda _h: adapter, recovery_seconds=1)
            wait_for(self.stored_reply(conversation, "response 2"), message="reply 2")
            with transcript.open("a") as stream:
                stream.write(self.late(ref, "late"))
            wait_for(lambda: self.steer_state(late) == "delivered", message="read stored")
            # The broker goes away; the turn lives on.
            first.stop()
            self.assertTrue(first.wait_idle(3))
            self.assertEqual(self.row("SELECT state FROM conversation_runs WHERE run_id=?",
                                      run_id)["state"], "running")
            con = self.connect()
            con.execute("UPDATE conversation_runs SET lease_expires_at='2000-01-01 00:00:00' "
                        "WHERE run_id=?", (run_id,))
            con.commit()
            con.close()
            second = self.start_broker(lambda _h: adapter, recovery_seconds=1)
            with transcript.open("a") as stream:
                stream.write(self.reply("response 3"))
            wait_for(self.stored_reply(conversation, "response 3"), message="reply 3")
            alive.clear()
            self.wait_run_state(run_id, "succeeded", timeout=6)
            self.assertTrue(second.wait_idle(3))
        self.assertEqual(self.told(conversation),
                         ["response 2", ("read", late), "response 3"])
        self.assertEqual(self.message_state(late), "completed")
        self.assertEqual(self.runner.processes, [])
        self.assertEqual(self.run_count(conversation), 1)

    def _reconcile_gone(self, run_id: int, adapter: ClaudeAdapter, state: str, *,
                        at_attach: bool = False) -> None:
        """Recover with the turn's process gone: before the restart looks,
        or (``at_attach``) between its identity check and the attach."""
        real = conversation_broker.active_chat_registry.process_identity
        alive = threading.Event()
        if at_attach:
            alive.set()

        def identity(pid):
            if str(pid) == "4194399":
                return (4194399, 9001) if alive.is_set() else None
            return real(pid)

        def attach(turn):
            alive.clear()
            return original(turn)

        original = adapter.attach
        with mock.patch.object(conversation_broker.active_chat_registry,
                               "process_identity", side_effect=identity), \
             mock.patch.object(adapter, "attach", side_effect=attach) as attached:
            broker = self.start_broker(lambda _h: adapter, recovery_seconds=1)
            self.wait_run_state(run_id, state, timeout=6)
            self.assertTrue(broker.wait_idle(3))
        self.assertEqual(attached.call_count, 1 if at_attach else 0)
        self.assertEqual(self.runner.processes, [])

    def gone_with_stored_read(self, entry: str, state: str, *, at_attach: bool = False) -> None:
        conversation, run_id, [late], [ref], adapter, transcript = self.scene(
            ("late",), delivered=1)
        with transcript.open("a") as stream:
            stream.write({"absent": "", "split": self.late(ref, "late")[:25],
                          "whole": self.late(ref, "late"),
                          "answered": self.late(ref, "late") + self.reply("response 3"),
                          # Not a conversation entry: the slice's last one
                          # is still reply 2, which comes before the read.
                          "attached": self.line({"type": "attachment", "attachment": {
                              "type": "queued_command", "source_uuid": ref,
                              "prompt": [{"type": "text", "text": "late"}]}}),
                          }[entry])
        self._reconcile_gone(run_id, adapter, state, at_attach=at_attach)
        # Reconcile replays nothing: what was stored stays as it was.
        self.assertEqual(self.told(conversation), ["response 2", ("read", late)])
        self.assertEqual(self.steer_state(late), "delivered")
        self.assertEqual(self.message_state(late),
                         "completed" if state == "succeeded" else "failed")
        self.assertEqual(self.run_count(conversation), 1)

    def test_a_gone_turn_whose_stored_read_has_no_entry_fails(self) -> None:
        self.gone_with_stored_read("absent", "failed")

    def test_a_gone_turn_whose_stored_read_is_split_fails(self) -> None:
        self.gone_with_stored_read("split", "failed")

    def test_a_gone_turn_with_no_reply_after_its_stored_read_fails(self) -> None:
        self.gone_with_stored_read("whole", "failed")

    def test_a_gone_turn_whose_stored_read_is_only_an_attachment_fails(self) -> None:
        self.gone_with_stored_read("attached", "failed")

    def test_a_gone_turn_with_a_reply_after_its_stored_read_completes(self) -> None:
        self.gone_with_stored_read("answered", "succeeded")

    def test_a_turn_gone_at_attach_whose_stored_read_has_no_entry_fails(self) -> None:
        self.gone_with_stored_read("absent", "failed", at_attach=True)

    def test_a_turn_gone_at_attach_with_a_reply_after_its_stored_read_completes(self) -> None:
        self.gone_with_stored_read("answered", "succeeded", at_attach=True)


class AdapterSteerTest(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        self.runner = FakeClaudeRunner(self.root / "claude")
        self.build = VERIFIED

    def tearDown(self) -> None:
        # Before the directory goes: a launch's own startup may still be
        # writing its transcript.
        for native in self.runner.processes:
            native.shutdown()
        self.tmp.cleanup()

    def adapter(self) -> ClaudeAdapter:
        return ClaudeAdapter(runner=self.runner, config_dir=self.root / "claude",
                             installed=lambda _env: self.build)

    def pipe_turn(self) -> tuple[ClaudeAdapter, NativeTurn, Any]:
        """A turn whose input is a real pipe nobody reads: (adapter, turn, reader)."""
        adapter = self.adapter()
        read, write = os.pipe()
        stdin = os.fdopen(write, "w")
        channel = claude_module._SteerInput(
            stdin, trigger_ref=str(uuid.uuid4()), trigger_text="trigger",
            session_ref="s", supported=adapter.steering_build)
        turn = NativeTurn("claude", "s", f"claude-{channel.trigger_ref}", self.worktree,
                          metadata={"steer_input": channel})
        return adapter, turn, os.fdopen(read, "rb")

    @staticmethod
    def open_window(channel, *, tools=("toolu_1",)) -> None:
        channel.observe({"type": "system", "subtype": "init", "claude_code_version": "2.1.352"})
        channel.observe({"type": "system", "subtype": "status", "status": "requesting",
                         "user_message_uuids": [channel.trigger_ref]})
        for tool in tools:
            channel.observe({"type": "stream_event", "parent_tool_use_id": None, "event": {
                "type": "content_block_start", "content_block": {"type": "tool_use", "id": tool}}})
        channel.observe({"type": "stream_event", "parent_tool_use_id": None, "event": {
            "type": "message_delta", "delta": {"stop_reason": "tool_use"}}})

    def test_verified_build_writes_the_prompt_as_its_first_input_line(self) -> None:
        turn = self.adapter().start(_context(self.worktree), "hello")
        native = self.runner.processes[0]
        self.assertEqual(self.runner.calls[0]["stdin_pipe"], True)
        argv = native.argv
        self.assertEqual(argv[argv.index("-p") + 1], "--verbose")
        for flag in claude_module.STEER_INPUT_FLAGS:
            self.assertIn(flag, argv)
        self.assertNotIn("hello", argv)
        wait_for(lambda: native.inputs, message="trigger line")
        self.assertEqual(native.inputs[0], (turn.run_ref.removeprefix("claude-"), "hello"))

    def test_other_builds_compaction_and_probe_failures_keep_the_prompt_launch(self) -> None:
        for build in ("2.1.322 (Claude Code)", None, "2.2.0 (Claude Code)", "2.1.400-beta.1"):
            self.build = build
            turn = self.adapter().start(_context(self.worktree), "hello")
            argv = self.runner.calls[-1]["argv"]
            self.assertEqual(argv[argv.index("-p") + 1], "hello", build)
            self.assertFalse(self.runner.calls[-1]["stdin_pipe"], build)
            self.assertNotIn("--input-format", argv)
            self.assertFalse(self.adapter().steer_window(turn))
            self.assertEqual(
                self.adapter().steer(turn, "x", client_ref=str(uuid.uuid4())).outcome,
                STEER_DECLINED)
        self.build = VERIFIED
        session = str(uuid.uuid4())
        path = self.adapter()._session_path(session, self.worktree.resolve())
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"type": "user", "sessionId": session}) + "\n")
        self.adapter().compact(session, _context(self.worktree))
        argv = self.runner.calls[-1]["argv"]
        self.assertEqual(argv[argv.index("-p") + 1], "/compact")
        self.assertFalse(self.runner.calls[-1]["stdin_pipe"])

    def test_window_opens_only_while_top_level_tools_run(self) -> None:
        adapter, turn, _reader = self.pipe_turn()
        channel = turn.metadata["steer_input"]
        self.assertFalse(adapter.steer_window(turn))
        self.open_window(channel, tools=("toolu_a", "toolu_b"))
        self.assertTrue(adapter.steer_window(turn))
        # A delegated agent's tool result is not the turn's.
        channel.observe({"type": "user", "parent_tool_use_id": "toolu_a", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_a"}]}})
        self.assertTrue(adapter.steer_window(turn))
        channel.observe({"type": "user", "parent_tool_use_id": None, "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_a"}]}})
        self.assertTrue(adapter.steer_window(turn))
        channel.observe({"type": "user", "parent_tool_use_id": None, "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_b"}]}})
        self.assertFalse(adapter.steer_window(turn))
        self.open_window(channel)
        self.assertTrue(adapter.steer_window(turn))
        channel.observe({"type": "system", "subtype": "compact_boundary"})
        self.assertFalse(adapter.steer_window(turn))
        channel.compacted = False
        self.assertTrue(adapter.steer_window(turn))
        channel.observe({"type": "result", "subtype": "success", "num_turns": 2,
                         "stop_reason": "end_turn", "user_message_uuids": [channel.trigger_ref]})
        self.assertFalse(adapter.steer_window(turn))
        self.assertFalse(channel.open)

    def test_a_resume_preamble_result_keeps_the_input_open(self) -> None:
        adapter, turn, _reader = self.pipe_turn()
        channel = turn.metadata["steer_input"]
        channel.observe({"type": "result", "subtype": "success", "num_turns": 0,
                         "stop_reason": None})
        self.assertTrue(channel.open)
        self.open_window(channel)
        self.assertTrue(adapter.steer_window(turn))

    def test_init_naming_another_build_ends_the_input(self) -> None:
        adapter, turn, _reader = self.pipe_turn()
        channel = turn.metadata["steer_input"]
        channel.observe({"type": "system", "subtype": "init", "claude_code_version": "2.1.322"})
        self.assertFalse(channel.open)
        self.open_window(channel)
        self.assertFalse(adapter.steer_window(turn))

    def test_a_trigger_no_request_names_never_opens_the_window(self) -> None:
        adapter, turn, _reader = self.pipe_turn()
        channel = turn.metadata["steer_input"]
        channel.observe({"type": "system", "subtype": "init", "claude_code_version": "2.1.352"})
        channel.observe({"type": "system", "subtype": "status", "status": "requesting"})
        channel.observe({"type": "stream_event", "parent_tool_use_id": None, "event": {
            "type": "content_block_start", "content_block": {"type": "tool_use", "id": "t"}}})
        channel.observe({"type": "stream_event", "parent_tool_use_id": None, "event": {
            "type": "message_delta", "delta": {"stop_reason": "tool_use"}}})
        self.assertFalse(adapter.steer_window(turn))

    def test_steer_answers(self) -> None:
        adapter, turn, reader = self.pipe_turn()
        channel = turn.metadata["steer_input"]
        ref = str(uuid.uuid4())
        # Closed window: deferred, nothing written.
        self.assertEqual(adapter.steer(turn, "x", client_ref=ref).outcome, STEER_DEFERRED)
        self.assertEqual(channel.sent, {})
        self.open_window(channel)
        self.assertEqual(adapter.steer(turn, "x", client_ref="not-a-uuid").outcome, STEER_DECLINED)
        self.assertEqual(adapter.steer(turn, "héllo\u2028x", client_ref=ref).outcome, STEER_ACCEPTED)
        line = json.loads(reader.readline())
        self.assertEqual((line["uuid"], line["message"]["content"][0]["text"]), (ref, "héllo\u2028x"))
        self.assertTrue(adapter.steer_pending(turn))
        self.assertEqual(
            channel.observe({"type": "system", "subtype": "status", "status": "requesting",
                             "user_message_uuids": [channel.trigger_ref, ref]}),
            [ref])
        # Read, but its native turn owes a result yet.
        self.assertTrue(adapter.steer_pending(turn))
        # The reader is gone: nothing could be written, so it is refused.
        reader.close()
        result = adapter.steer(turn, "y", client_ref=str(uuid.uuid4()))
        self.assertEqual(result.outcome, STEER_DECLINED)
        self.assertFalse(channel.open)
        self.assertTrue(adapter.steer_pending(turn))
        channel.observe({"type": "result", "subtype": "success", "num_turns": 2,
                         "stop_reason": "end_turn",
                         "user_message_uuids": [channel.trigger_ref, ref]})
        self.assertFalse(adapter.steer_pending(turn))

    def test_a_read_after_the_result_voids_it_until_its_own_ends(self) -> None:
        adapter, turn, _reader = self.pipe_turn()
        channel = turn.metadata["steer_input"]
        self.open_window(channel)
        late, again = str(uuid.uuid4()), str(uuid.uuid4())
        for ref in (late, again):
            self.assertEqual(adapter.steer(turn, "late", client_ref=ref).outcome, STEER_ACCEPTED)

        def result(refs):
            return {"type": "result", "subtype": "success", "num_turns": 1,
                    "stop_reason": "end_turn", "result": "r", "user_message_uuids": refs}

        def requesting(refs):
            return {"type": "system", "subtype": "status", "status": "requesting",
                    "user_message_uuids": refs}

        def run(lines, code):
            process = mock.Mock()
            process.stdout = [json.dumps(raw) + "\n" for raw in lines]
            process.wait.return_value = code
            fresh = claude_module._SteerInput(
                None, trigger_ref=channel.trigger_ref, trigger_text="trigger",
                session_ref="s", supported=adapter.steering_build)
            fresh.sent = dict(channel.sent)
            fresh.build_ok = True
            metadata = {"steer_input": fresh}
            native = NativeTurn("claude", "s", turn.run_ref, self.worktree,
                                metadata=metadata, opaque=process)
            items = []
            for item in adapter.stream(native):
                items.append(item if isinstance(item, SteerTaken) else item.type)
                if getattr(item, "type", None) == "run.completed":
                    # Between the results the extra input is still owed.
                    items.append(("pending", adapter.steer_pending(native)))
            return items, metadata

        user_tool = {"type": "user", "parent_tool_use_id": None, "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_1"}]}}
        first = [user_tool, requesting([channel.trigger_ref]), result([channel.trigger_ref])]
        # The extra turn reads both, then the process exits 1 with no result.
        items, metadata = run([*first, requesting([late, again])], 1)
        self.assertEqual(items[items.index("run.completed"):], [
            "run.completed", ("pending", True), SteerTaken(late), SteerTaken(again),
            "run.failed"])
        self.assertEqual(metadata["terminal"], "run.failed")
        self.assertEqual(metadata["returncode"], 1)
        # Its own result ends it instead; a read with no request first too.
        items, metadata = run([*first, result([late, again])], 0)
        self.assertEqual(items[items.index("run.completed"):], [
            "run.completed", ("pending", True), SteerTaken(late), SteerTaken(again),
            "run.completed", ("pending", False)])
        self.assertEqual(metadata["terminal"], "run.completed")

    def test_a_write_cut_short_is_in_doubt_and_ends_writing(self) -> None:
        adapter, turn, _reader = self.pipe_turn()
        channel = turn.metadata["steer_input"]
        fcntl.fcntl(channel._fd, 1031, 4096)  # F_SETPIPE_SZ
        self.open_window(channel)
        with mock.patch.object(claude_module, "STEER_WRITE_SECONDS", 0.2):
            result = adapter.steer(turn, "z" * 20000, client_ref=str(uuid.uuid4()))
        self.assertEqual(result.outcome, STEER_UNCERTAIN)
        self.assertFalse(adapter.steer_window(turn))
        self.assertTrue(adapter.steer_pending(turn))

    def test_turn_record_proves_reads_by_uuid_and_absence_only_after_exit(self) -> None:
        adapter, turn, reader = self.pipe_turn()
        channel = turn.metadata["steer_input"]
        self.open_window(channel)
        read, unread, dequeued = (str(uuid.uuid4()) for _ in range(3))
        for ref in (read, unread, dequeued):
            self.assertEqual(adapter.steer(turn, "again", client_ref=ref).outcome, STEER_ACCEPTED)
        channel.observe({"type": "command_lifecycle", "command_uuid": dequeued, "state": "started"})
        # Dropped unread (Stop) is not a dequeue.
        channel.observe({"type": "command_lifecycle", "command_uuid": unread, "state": "discarded"})
        channel.observe({"type": "system", "subtype": "status", "status": "requesting",
                         "user_message_uuids": [channel.trigger_ref, read]})
        run = mock.Mock(body="trigger")
        steers = [conversation_broker.OpenSteer(i, "again", "acknowledged", ref)
                  for i, ref in enumerate((read, unread, dequeued))]
        evidence = conversation_broker.ConversationBroker._steer_evidence
        context = _context(self.worktree)
        # While the process lives nothing is proven absent.
        record = adapter.turn_inputs(turn, context)
        self.assertEqual(evidence(run, record, steers), {0: True, 1: None, 2: None})
        channel.observe({"type": "result", "subtype": "success", "num_turns": 2,
                         "stop_reason": "end_turn",
                         "user_message_uuids": [channel.trigger_ref, read]})
        turn.metadata["terminal"] = "run.completed"
        with channel.lock:
            channel.stdout_ended = True
        record = adapter.turn_inputs(turn, context)
        self.assertEqual(evidence(run, record, steers), {0: True, 1: None, 2: None})
        turn.metadata["returncode"] = 0
        record = adapter.turn_inputs(turn, context)
        self.assertEqual(evidence(run, record, steers), {0: True, 1: False, 2: None})
        reader.close()

    def test_reconcile_of_an_abandoned_stream_ends_its_input(self) -> None:
        adapter, turn, reader = self.pipe_turn()
        channel = turn.metadata["steer_input"]
        self.open_window(channel)
        running = mock.Mock()
        running.poll.return_value = None
        turn = NativeTurn("claude", "s", turn.run_ref, self.worktree,
                          metadata=turn.metadata, opaque=running)
        result = adapter.reconcile(turn, _context(self.worktree))
        self.assertEqual(result.outcome, "running")
        self.assertFalse(channel.open)
        self.assertEqual(reader.read(), b"")
        self.assertFalse(adapter.steer_window(turn))

    def test_a_recovered_turn_gives_positive_evidence_only(self) -> None:
        adapter = self.adapter()
        session = str(uuid.uuid4())
        path = adapter._session_path(session, self.worktree.resolve())
        path.parent.mkdir(parents=True)
        mid, extra = str(uuid.uuid4()), str(uuid.uuid4())
        path.write_text("".join(json.dumps(raw) + "\n" for raw in (
            {"type": "attachment", "attachment": {"type": "queued_command", "source_uuid": mid,
                                                  "prompt": [{"type": "text", "text": "a"}]}},
            {"type": "user", "uuid": extra, "message": {"content": [{"type": "text", "text": "b"}]}},
            {"type": "user", "uuid": "tool", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t"}]}},
        )))
        turn = NativeTurn("claude", session, "claude-x", self.worktree,
                          metadata={"transcript_path": str(path), "transcript_offset": 0})
        record = adapter.turn_inputs(turn, _context(self.worktree))
        self.assertIsNone(record.status)
        self.assertEqual(dict(record.inputs), {mid: "a", extra: "b"})


FAKE_CLI = '''#!{python} -I
"""A scripted stand-in for ``claude`` on real pipes (no network, no model)."""
import json, os, select, sys
if sys.argv[1:] == ["--version"]:
    with open({probes!r}, "a") as probes:
        probes.write("probe\\n")
    print("2.1.352 (Claude Code)")
    sys.exit(0)
session = sys.argv[sys.argv.index("--session-id") + 1]
def emit(record):
    record.setdefault("session_id", session)
    sys.stdout.write(json.dumps(record) + "\\n")
    sys.stdout.flush()
lines = iter(sys.stdin.readline, "")
trigger = json.loads(next(lines))["uuid"]
emit({{"type": "system", "subtype": "init", "claude_code_version": "2.1.352"}})
emit({{"type": "system", "subtype": "status", "status": "requesting", "user_message_uuids": [trigger]}})
emit({{"type": "stream_event", "parent_tool_use_id": None, "event": {{"type": "content_block_start",
      "content_block": {{"type": "tool_use", "id": "toolu_1", "name": "Read"}}}}}})
emit({{"type": "stream_event", "parent_tool_use_id": None, "event": {{"type": "message_delta",
      "delta": {{"stop_reason": "tool_use"}}}}}})
steer = json.loads(next(lines))["uuid"]
emit({{"type": "command_lifecycle", "command_uuid": steer, "state": "queued"}})
emit({{"type": "user", "parent_tool_use_id": None, "message": {{"content": [
      {{"type": "tool_result", "tool_use_id": "toolu_1"}}]}}}})
emit({{"type": "system", "subtype": "status", "status": "requesting", "user_message_uuids": [trigger, steer]}})
emit({{"type": "result", "subtype": "success", "num_turns": 2, "stop_reason": "end_turn",
      "result": "done", "user_message_uuids": [trigger, steer]}})
for _rest in lines:
    pass
sys.exit(0)
'''


class RealProcessTest(unittest.TestCase):
    def test_a_real_child_takes_input_on_a_bounded_pipe_and_is_reaped(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worktree = root / "worktree"
            worktree.mkdir()
            probes = root / "probes.txt"
            script = root / "bin" / "claude"
            script.parent.mkdir()
            script.write_text(textwrap.dedent(FAKE_CLI).format(
                python=sys.executable, probes=str(probes)))
            script.chmod(0o755)
            manifest = copy.deepcopy(load_manifest("claude"))
            manifest["headless"]["launch"] = [str(script)]
            manifest["mcp"] = {}
            claude_module._BUILDS.clear()
            adapter = ClaudeAdapter(manifest=manifest, config_dir=root / "claude")
            turn = adapter.start(_context(worktree), "real trigger")
            process = turn.opaque
            self.assertIsNotNone(process.stdin)
            items: list[Any] = []

            def consume() -> None:
                items.extend(adapter.stream(turn))

            reader = threading.Thread(target=consume, daemon=True)
            reader.start()
            wait_for(lambda: adapter.steer_window(turn), message="window", timeout=10)
            ref = adapter.steer_ref(1)
            self.assertEqual(
                adapter.steer(turn, "real steer", client_ref=ref).outcome, STEER_ACCEPTED)
            reader.join(10)
            self.assertFalse(reader.is_alive())
            self.assertIn(SteerTaken(ref), items)
            self.assertEqual(turn.metadata["returncode"], 0)
            self.assertEqual(turn.metadata["terminal"], "run.completed")
            self.assertTrue(process.stdin.closed)
            record = adapter.turn_inputs(turn, _context(worktree))
            self.assertEqual(record.status, "completed")
            self.assertEqual([r for r, _ in record.inputs][1:], [ref])
            process.__dict__["_sc_conversation_cleanup_done"].wait(5)
            self.assertFalse(owned_process_group_alive(process))
            # The build is probed once per binary.
            adapter.start(_context(worktree), "again").opaque.kill()
            self.assertEqual(probes.read_text().count("probe"), 1)


if __name__ == "__main__":
    unittest.main()
