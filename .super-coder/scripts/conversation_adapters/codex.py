#!/usr/bin/env python3
"""Codex app-server conversation adapter and JSONL-RPC transport."""
from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any, Protocol

import route_transport

from .base import (
    STEER_ACCEPTED,
    STEER_DECLINED,
    STEER_UNCERTAIN,
    TERMINAL_EVENTS,
    AdapterError,
    ConversationAdapter,
    ConversationContext,
    InterruptResult,
    NativeTurn,
    NormalizedEvent,
    ProbeResult,
    ReconcileResult,
    SessionInspection,
    SteerResult,
    SteerTaken,
    TurnInputs,
    cleanup_owned_process,
    command_version,
    compaction_event,
    ensure_exact_session,
    ensure_nonempty_message,
    load_manifest,
    managed_mcp_launch_args,
    merged_env,
    terminal_outcome,
    token_count,
    usage_event,
)

# The Codex config key for the token count at which it compacts a thread.
# The engine states it twice, and both were accepted by codex-cli 0.167.1:
# as a ``-c`` override on the app-server launch (``config/read`` then reports
# it with origin ``sessionFlags``) and in the ``config`` object of
# ``thread/start`` / ``thread/resume`` (parsed as thread configuration: a
# non-integer value is refused with "failed to load configuration").
AUTO_COMPACT_KEY = "model_auto_compact_token_limit"
COMPACTION_ITEM = "contextCompaction"
# The manual request (0.167.1): ``thread/compact/start`` on a resumed thread
# answers ``{}`` at once, then the app-server runs the compaction as a turn of
# its own: ``turn/started`` with a new turn id, the ``contextCompaction``
# item, ``turn/completed``. The waits for that turn are bounded.
COMPACT_METHOD = "thread/compact/start"
COMPACT_START_SECONDS = 30.0
COMPACT_WAIT_SECONDS = 300.0
COMPACT_POLL_SECONDS = 0.25
# Live steering (decision #496): ``turn/steer`` adds user input to the
# in-flight turn named by ``expectedTurnId`` and answers with that turn's id;
# it never starts a turn. Codex refuses it for a turn that has ended or is a
# review or compaction, and the refusal is an error response.
STEER_METHOD = "turn/steer"
# JSON-RPC "method not found": this app-server has no steering at all.
RPC_METHOD_NOT_FOUND = -32601

# Leave room for notifications emitted before a startup/steer RPC reply.
# The reader must never wait for the consumer: both share the RPC pipe.
NOTIFICATION_MAX_COUNT = 4096
NOTIFICATION_MAX_BYTES = 8 * 1024 * 1024
NOTIFICATION_OVERLOAD = "HARNESS_NOTIFICATION_OVERLOAD"

_PERMISSION_METHODS = frozenset(
    {
        "item/commandExecution/requestApproval",
        "item/fileChange/requestApproval",
        "item/permissions/requestApproval",
        "applyPatchApproval",
        "execCommandApproval",
    }
)
_INPUT_METHODS = frozenset(
    {"item/tool/requestUserInput", "mcpServer/elicitation/request"}
)
_USAGE_METHODS = frozenset({"thread/tokenUsage/updated", "turn/tokenUsage/updated"})
_STREAM_METHODS = _PERMISSION_METHODS | _INPUT_METHODS | _USAGE_METHODS | frozenset(
    {
        "turn/started", "turn/completed", "item/started", "item/completed",
        "item/agentMessage/delta",
    }
)


def _stream_notification(raw: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Keep the fields used by matching, normalization and steer evidence.

    In particular, native item/turn snapshots can repeat entire tool outputs,
    assistant text and user inputs. The stream only uses their metadata.
    Methods with no normalized event need no place in the stream backlog.
    RPC replies (including history reads) bypass this projection entirely.
    """
    method = raw.get("method")
    params = raw.get("params")
    if not isinstance(method, str) or method not in _STREAM_METHODS:
        return None
    if not isinstance(params, dict):
        return None
    if method in {"item/started", "item/completed"}:
        item = params.get("item")
        if isinstance(item, dict) and item.get("type") in (
            "agentMessage", "reasoning",
        ):
            return None
    projected = {
        key: params[key] for key in ("threadId", "turnId") if key in params
    }
    for key, fields in (
        ("thread", ("id",)),
        ("turn", ("id", "status", "error")),
        ("item", ("id", "type", "status", "clientId")),
    ):
        value = params.get(key)
        if isinstance(value, dict):
            projected[key] = {
                field: value[field] for field in fields if field in value
            }
    if method == "item/agentMessage/delta":
        projected["delta"] = params.get("delta")
    if method in _USAGE_METHODS:
        projected.update(
            {
                key: value for key, value in params.items()
                if isinstance(value, (int, float))
            }
        )
        projected["tokenUsage"] = params.get("tokenUsage")
    return {"id": raw.get("id"), "method": method, "params": projected}


class RpcTransport(Protocol):
    def request(self, method: str, params: Mapping[str, Any]) -> Any: ...

    def notify(self, method: str, params: Mapping[str, Any]) -> None: ...

    def notifications(self) -> Iterable[Mapping[str, Any]]: ...

    def close(self) -> None: ...


class JsonLineRpcProcess:
    """Thread-safe request/notification client for `codex app-server` stdio."""

    def __init__(
        self,
        *,
        argv: list[str] | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float = 30.0,
        notification_filter: Callable[
            [Mapping[str, Any]], Mapping[str, Any] | None
        ] | None = None,
    ) -> None:
        self.timeout = timeout
        self.process = subprocess.Popen(
            argv or ["codex", "app-server", "--stdio"],
            cwd=cwd,
            env=dict(env) if env is not None else None,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        self.process.__dict__["_sc_conversation_process_group"] = self.process.pid
        self._write_lock = threading.Lock()
        self._pending: dict[int, queue.Queue[Any]] = {}
        self._condition = threading.Condition()
        self._notifications: deque[bytes] = deque()
        self._notification_bytes = 0
        self._notification_filter = notification_filter
        self._failure: tuple[str, str] | None = None
        self._cleanup_lock = threading.Lock()
        self._cleaned_up = False
        self._next_id = 1
        self.stderr: list[str] = []
        self._stderr_reader = threading.Thread(
            target=self._drain_stderr,
            name="codex-app-server-stderr",
            daemon=True,
        )
        self._stderr_reader.start()
        self._reader = threading.Thread(
            target=self._read_loop,
            name="codex-app-server-reader",
            daemon=True,
        )
        self._reader.start()
        try:
            self.request(
                "initialize",
                {
                    "clientInfo": {
                        "name": "super-coder",
                        "title": "Subfloor conversation broker",
                        "version": "1",
                    },
                    "capabilities": {"experimentalApi": False},
                },
            )
            self.notify("initialized", {})
        except BaseException:
            self.close()
            raise

    def _drain_stderr(self) -> None:
        stderr = self.process.stderr
        if stderr is None:
            return
        remaining = 16384
        for line in stderr:
            if remaining <= 0:
                continue
            chunk = line[:remaining]
            self.stderr.append(chunk)
            remaining -= len(chunk)

    def _failure_error(self) -> AdapterError | None:
        # Called under the condition. Construct a fresh exception for each
        # caller so a shared traceback cannot retain payload-bearing frames.
        if self._failure is None:
            return None
        code, detail = self._failure
        return AdapterError(code, detail, retryable=code == "HARNESS_UNAVAILABLE")

    def _end(self, code: str, detail: str) -> None:
        with self._condition:
            if self._failure is not None:
                return
            self._failure = (code, detail)
            # Deliver exactly once. Waiters are removed from _pending when
            # a reply arrives, so EOF cannot block behind a queued reply.
            for waiter in self._pending.values():
                waiter.put_nowait(self._failure_error())
            self._pending.clear()
            self._condition.notify_all()

    def _write(self, message: Mapping[str, Any]) -> None:
        stdin = self.process.stdin
        encoded = json.dumps(message, separators=(",", ":"))
        with self._write_lock:
            with self._condition:
                error = self._failure_error()
                if error is not None:
                    raise error
            if stdin is None:
                raise AdapterError(
                    "HARNESS_UNAVAILABLE",
                    "Codex app-server stdin is closed",
                    retryable=True,
                )
            try:
                stdin.write(encoded + "\n")
                stdin.flush()
            except (OSError, ValueError) as exc:
                with self._condition:
                    error = self._failure_error()
                raise error or AdapterError(
                    "HARNESS_UNAVAILABLE",
                    f"Codex app-server write failed: {exc}",
                    retryable=True,
                ) from exc

    def _receive(self, line: str) -> bool:
        """Dispatch one frame; False means the reader must terminate."""
        message = json.loads(line)
        if not isinstance(message, dict):
            return True
        request_id = message.get("id")
        if request_id is not None and "method" not in message:
            with self._condition:
                waiter = self._pending.pop(request_id, None)
                if waiter is not None:
                    waiter.put_nowait(message)
            return True
        if self._notification_filter is not None:
            message = self._notification_filter(message)
            if message is None:
                return True
        # Store compact serialized data so the byte limit measures retained
        # payload, including non-ASCII text and nested JSON, without holding
        # a potentially much larger Python object graph for each frame.
        payload = json.dumps(message, separators=(",", ":")).encode("ascii")
        with self._condition:
            if self._failure is not None:
                return False
            if (
                len(self._notifications) >= NOTIFICATION_MAX_COUNT
                or self._notification_bytes + len(payload) > NOTIFICATION_MAX_BYTES
            ):
                self._end(
                    NOTIFICATION_OVERLOAD,
                    "Codex notification backlog exceeded "
                    f"{NOTIFICATION_MAX_COUNT} events or {NOTIFICATION_MAX_BYTES} bytes. "
                    "The app-server was stopped. Check broker event persistence "
                    "before retrying.",
                )
                return False
            self._notifications.append(payload)
            self._notification_bytes += len(payload)
            self._condition.notify_all()
        return True

    def _read_loop(self) -> None:
        stdout = self.process.stdout
        try:
            if stdout is not None:
                while line := stdout.readline():
                    if not self._receive(line):
                        del line
                        self._cleanup_process()
                        return
                    # Do not keep the last (possibly large) frame alive
                    # while the next readline waits on the app-server.
                    del line
        except (ValueError, RecursionError, TypeError) as exc:
            self._end(
                "HARNESS_PROTOCOL_ERROR",
                f"Codex app-server emitted invalid JSON: {type(exc).__name__}",
            )
            self._cleanup_process()
        except OSError:
            self._end("HARNESS_UNAVAILABLE", "Codex app-server read failed")
            self._cleanup_process()
        finally:
            self._end("HARNESS_UNAVAILABLE", "Codex app-server stream closed")

    def request(self, method: str, params: Mapping[str, Any]) -> Any:
        with self._condition:
            error = self._failure_error()
            if error is not None:
                raise error
            request_id = self._next_id
            self._next_id += 1
            waiter: queue.Queue[Any] = queue.Queue(maxsize=1)
            self._pending[request_id] = waiter
        try:
            self._write({"id": request_id, "method": method, "params": params})
            try:
                response = waiter.get(timeout=self.timeout)
            except queue.Empty as exc:
                raise AdapterError(
                    "HARNESS_TIMEOUT",
                    f"Codex request timed out: {method}",
                    retryable=True,
                ) from exc
            if isinstance(response, AdapterError):
                raise response
            if "error" in response:
                error = AdapterError(
                    "HARNESS_PROTOCOL_ERROR",
                    f"Codex {method} failed: {response['error']}",
                )
                # An error response is the app-server's own answer: the
                # request was read and refused, not lost.
                error.rpc_error = response["error"]
                raise error
            return response.get("result")
        finally:
            with self._condition:
                self._pending.pop(request_id, None)

    def notify(self, method: str, params: Mapping[str, Any]) -> None:
        self._write({"method": method, "params": params})

    def notifications(self) -> Iterator[Mapping[str, Any]]:
        while True:
            message = self._take_notification(None, eof_is_end=True)
            if message is None:
                return
            yield message
            del message

    def _take_notification(
        self, timeout: float | None, *, eof_is_end: bool = False,
    ) -> Mapping[str, Any] | None:
        with self._condition:
            self._condition.wait_for(
                lambda: bool(self._notifications) or self._failure is not None,
                timeout=timeout,
            )
            if not self._notifications:
                error = self._failure_error()
                if error is not None and not (
                    eof_is_end and self._failure == (
                        "HARNESS_UNAVAILABLE", "Codex app-server stream closed"
                    )
                ):
                    raise error
                return None
            payload = self._notifications.popleft()
            self._notification_bytes -= len(payload)
        return json.loads(payload)

    def next_notification(self, timeout: float) -> Mapping[str, Any] | None:
        """The next notification, or None when ``timeout`` passes without one."""
        return self._take_notification(max(0.0, timeout))

    def _cleanup_process(self) -> None:
        with self._cleanup_lock:
            if not self._cleaned_up:
                cleanup_owned_process(self.process, 5.0)
                self._cleaned_up = True

    def close(self) -> None:
        with self._condition:
            self._end("HARNESS_UNAVAILABLE", "Codex app-server stream closed")
            self._notifications.clear()
            self._notification_bytes = 0
        self._cleanup_process()
        for reader in (self._reader, self._stderr_reader):
            reader.join(timeout=2.0)
        for pipe, reader in (
            (self.process.stdout, self._reader),
            (self.process.stderr, self._stderr_reader),
        ):
            if pipe is not None and not reader.is_alive():
                pipe.close()
        if self.process.stdin is not None and self.process.poll() is not None:
            try:
                self.process.stdin.close()
            except OSError:
                # A pending writer may have left buffered bytes when the
                # process was terminated. Its write error is already visible.
                pass


class CodexAdapter(ConversationAdapter):
    harness = "codex"
    manual_compaction = True
    # ``model_auto_compact_token_limit`` on the launch and the thread config.
    compact_window_native = True
    # ``turn/steer`` on the app-server that runs the turn.
    live_steering = True

    def __init__(
        self,
        *,
        rpc: RpcTransport | None = None,
        manifest: Mapping[str, Any] | None = None,
        compact_start_seconds: float = COMPACT_START_SECONDS,
        compact_wait_seconds: float = COMPACT_WAIT_SECONDS,
    ) -> None:
        super().__init__(manifest or load_manifest(self.harness))
        self._rpc = rpc
        self.compact_start_seconds = compact_start_seconds
        self.compact_wait_seconds = compact_wait_seconds
        self._notification_source: Iterator[Mapping[str, Any]] | None = None
        # Set by the caller that asked Codex to compact (the manual request);
        # the next compaction recorded is then ``manual``. The item itself
        # carries no trigger, so everything else is ``auto``.
        self.compaction_requested = False
        # (size, total, estimate) of the latest token-usage updates: ``size``
        # is the meter reading, ``total`` adds that request's output, and
        # ``estimate`` marks Codex's post-compaction figure (no input side).
        self._reading: tuple[int, int, bool] | None = None
        self._compaction: dict[str, Any] | None = None
        self._transcript_path: str | None = None

    def _capture_thread_path(self, thread: Mapping[str, Any]) -> None:
        # The app-server reports the rollout path of the exact native
        # thread. Preserve that evidence without guessing a host CODEX_HOME.
        path = thread.get("path")
        self._transcript_path = path if isinstance(path, str) and Path(path).is_absolute() else None

    @staticmethod
    def _compact_launch_args(context: ConversationContext) -> list[str]:
        window = context.effective_compact_window()
        if window is None:
            return []
        return ["-c", f"{AUTO_COMPACT_KEY}={window}"]

    def _seed_reading(self, context: ConversationContext) -> None:
        """Start from the chat's last recorded size, when one is recorded."""
        size = token_count(context.context_tokens)
        self._reading = (size, size, False) if size else None
        self._compaction = None

    def _transport(self, context: ConversationContext) -> RpcTransport:
        if self._rpc is None:
            launch = self.manifest["launch"][0]
            self._rpc = JsonLineRpcProcess(
                argv=[
                    launch,
                    *managed_mcp_launch_args(self.manifest, context),
                    *self._compact_launch_args(context),
                    "app-server",
                    "--stdio",
                ],
                cwd=context.checked_worktree(),
                env=merged_env(self.manifest, context),
                notification_filter=_stream_notification,
            )
        return self._rpc

    def close(self) -> None:
        if self._rpc is not None:
            self._rpc.close()
            self._rpc = None

    def probe(self) -> ProbeResult:
        launch = self.manifest["launch"][0]
        return self._probe_result(command_version([launch, "--version"]))

    @staticmethod
    def _thread_params(context: ConversationContext) -> dict[str, Any]:
        try:
            projection = route_transport.context_projection(context, "codex")
        except route_transport.route_bindings.RouteResolutionError as exc:
            raise AdapterError(
                getattr(exc, "code", "HARNESS_ROUTE_INVALID"), str(exc)
            ) from exc
        model = projection.model if projection is not None else context.model
        params: dict[str, Any] = {
            "cwd": str(context.checked_worktree()),
        }
        if model:
            params["model"] = model
        if context.provider:
            params["modelProvider"] = context.provider
        if context.permission_mode == "unrestricted":
            params.update(
                {
                    "approvalPolicy": "never",
                    "sandbox": "danger-full-access",
                }
            )
        window = context.effective_compact_window()
        if window is not None:
            params["config"] = {AUTO_COMPACT_KEY: window}
        return params

    @staticmethod
    def _turn_params(
        session_ref: str,
        context: ConversationContext,
        message: str,
    ) -> dict[str, Any]:
        try:
            projection = route_transport.context_projection(context, "codex")
        except route_transport.route_bindings.RouteResolutionError as exc:
            raise AdapterError(
                getattr(exc, "code", "HARNESS_ROUTE_INVALID"), str(exc)
            ) from exc
        model = projection.model if projection is not None else context.model
        effort = projection.effort if projection is not None else context.effort
        params: dict[str, Any] = {
            "threadId": session_ref,
            "input": [{"type": "text", "text": message}],
            "cwd": str(context.checked_worktree()),
            "clientUserMessageId": str(uuid.uuid4()),
        }
        if model:
            params["model"] = model
        # Model default is a reserved binding value, not a native effort name.
        if effort and effort != route_transport.route_bindings.DEFAULT_EFFORT:
            params["effort"] = effort
        if context.permission_mode == "unrestricted":
            params["approvalPolicy"] = "never"
        return params

    def _start_turn(
        self,
        rpc: RpcTransport,
        session_ref: str,
        context: ConversationContext,
        message: str,
        *,
        resumed: bool,
    ) -> NativeTurn:
        started = rpc.request(
            "turn/start",
            self._turn_params(session_ref, context, message),
        )
        turn_data = started.get("turn") if isinstance(started, dict) else None
        run_ref = turn_data.get("id") if isinstance(turn_data, dict) else None
        if not isinstance(run_ref, str) or not run_ref:
            raise AdapterError(
                "HARNESS_PROTOCOL_ERROR",
                "Codex turn/start returned no turn id",
            )
        process = getattr(rpc, "process", None)
        pid = getattr(process, "pid", None)
        return NativeTurn(
            harness=self.harness,
            session_ref=session_ref,
            run_ref=run_ref,
            worktree=context.checked_worktree(),
            process_ref=(
                str(pid)
                if isinstance(pid, int) and pid > 0
                else f"app-server:{run_ref}"
            ),
            metadata={"resumed": resumed, "transcript_path": self._transcript_path},
        )

    def start(self, context: ConversationContext, message: str) -> NativeTurn:
        message = ensure_nonempty_message(message)
        rpc = self._transport(context)
        self._reading = self._compaction = None
        started = rpc.request("thread/start", self._thread_params(context))
        thread = started.get("thread") if isinstance(started, dict) else None
        session_ref = thread.get("id") if isinstance(thread, dict) else None
        if not isinstance(session_ref, str) or not session_ref:
            raise AdapterError(
                "HARNESS_PROTOCOL_ERROR",
                "Codex thread/start returned no thread id",
            )
        self._capture_thread_path(thread)
        return self._start_turn(
            rpc,
            session_ref,
            context,
            message,
            resumed=False,
        )

    def resume(
        self,
        session_ref: str,
        context: ConversationContext,
        message: str,
    ) -> NativeTurn:
        message = ensure_nonempty_message(message)
        rpc = self._resume_thread(session_ref, context)
        return self._start_turn(
            rpc,
            session_ref,
            context,
            message,
            resumed=True,
        )

    def _resume_thread(
        self,
        session_ref: str,
        context: ConversationContext,
    ) -> RpcTransport:
        """Load the exact stored thread into this app-server."""
        rpc = self._transport(context)
        self._seed_reading(context)
        params = self._thread_params(context)
        params["threadId"] = session_ref
        try:
            resumed = rpc.request("thread/resume", params)
        except AdapterError as exc:
            if exc.code == "HARNESS_PROTOCOL_ERROR":
                raise AdapterError(
                    "HARNESS_SESSION_LOST",
                    f"Codex could not resume thread {session_ref}",
                ) from exc
            raise
        thread = resumed.get("thread") if isinstance(resumed, dict) else None
        actual = thread.get("id") if isinstance(thread, dict) else None
        ensure_exact_session(session_ref, actual)
        self._capture_thread_path(thread)
        stored_cwd = thread.get("cwd") if isinstance(thread, dict) else None
        if stored_cwd is not None and Path(stored_cwd).resolve() != (
            context.checked_worktree()
        ):
            raise AdapterError(
                "HARNESS_WORKTREE_MISMATCH",
                "Codex thread belongs to a different worktree",
            )
        return rpc

    def compact(
        self,
        session_ref: str,
        context: ConversationContext,
    ) -> NativeTurn:
        """Resume the thread, then ask the app-server to compact it."""
        rpc = self._resume_thread(session_ref, context)
        # The item carries no trigger: this flag is what makes the next
        # compaction ``manual``.
        self.compaction_requested = True
        try:
            rpc.request(COMPACT_METHOD, {"threadId": session_ref})
        except AdapterError as exc:
            self.compaction_requested = False
            if exc.code == "HARNESS_PROTOCOL_ERROR":
                raise AdapterError("HARNESS_COMPACT_REFUSED", exc.detail) from exc
            raise
        process = getattr(rpc, "process", None)
        pid = getattr(process, "pid", None)
        # The compaction's turn id is not known until ``turn/started``.
        run_ref = f"compact-{uuid.uuid4()}"
        return NativeTurn(
            harness=self.harness,
            session_ref=session_ref,
            run_ref=run_ref,
            worktree=context.checked_worktree(),
            process_ref=(
                str(pid)
                if isinstance(pid, int) and pid > 0
                else f"app-server:{run_ref}"
            ),
            metadata={"resumed": True, "compaction": True, "transcript_path": self._transcript_path},
        )

    @staticmethod
    def _matches(turn: NativeTurn, params: Mapping[str, Any]) -> bool:
        thread_ref = params.get("threadId")
        turn_ref = params.get("turnId")
        nested_thread = params.get("thread")
        if isinstance(nested_thread, dict):
            nested_thread_ref = nested_thread.get("id")
            if (
                nested_thread_ref is not None
                and nested_thread_ref != turn.session_ref
            ):
                return False
        if thread_ref is not None and thread_ref != turn.session_ref:
            return False
        if turn_ref is not None and turn_ref != turn.run_ref:
            return False
        nested = params.get("turn")
        if isinstance(nested, dict):
            nested_ref = nested.get("id")
            if nested_ref is not None and nested_ref != turn.run_ref:
                return False
        return True

    @staticmethod
    def _item_kind(params: Mapping[str, Any]) -> tuple[str | None, str | None]:
        item = params.get("item")
        if not isinstance(item, dict):
            return None, None
        kind = item.get("type")
        ref = item.get("id")
        return (
            kind if isinstance(kind, str) else None,
            ref if isinstance(ref, str) else None,
        )

    @staticmethod
    def _usage_reading(
        source: Mapping[str, Any],
    ) -> tuple[int, int, bool] | None:
        """(size, total, estimate) of one token-usage breakdown.

        ``inputTokens`` already counts the cached part, so it alone is the
        input side of the request. Right after a compaction Codex reports no
        input side at all and puts its estimate of the new context in
        ``totalTokens``; that figure is then the reading.
        """

        def read(camel: str, snake: str) -> int | None:
            value = token_count(source.get(camel))
            return token_count(source.get(snake)) if value is None else value

        input_side = read("inputTokens", "input_tokens")
        total = read("totalTokens", "total_tokens")
        if input_side:
            return input_side, max(input_side, total or 0), False
        if total:
            return total, total, True
        return None

    def _open_compaction(self, ref: str | None) -> dict[str, Any]:
        """Begin tracking one ``contextCompaction`` item.

        The item carries no counts; they are read from the token-usage
        updates around it. The app-server order is: the last request's
        usage, ``item/started``, a usage update with no input side whose
        total is the reduced context (sometimes sent twice), then
        ``item/completed``. So the size before is the last reading at
        ``item/started``, fixed here, and the size after is the zero-input
        update that arrives while the item is open.
        """
        latest = self._reading
        self._compaction = {
            "ref": ref,
            "before": latest[1] if latest else None,
            "after": None,
            "completed": False,
        }
        return self._compaction

    def _emit_compaction(self, native_type: str) -> list[NormalizedEvent]:
        compaction, self._compaction = self._compaction, None
        if compaction is None:
            return []
        trigger = "manual" if self.compaction_requested else "auto"
        self.compaction_requested = False
        return [
            compaction_event(
                trigger=trigger,
                tokens_before=compaction["before"],
                tokens_after=compaction["after"],
                compaction_ref=compaction["ref"],
                native_type=native_type,
            )
        ]

    def _flush_compaction(self, native_type: str) -> list[NormalizedEvent]:
        """Record a finished compaction whose ``after`` never arrived."""
        if self._compaction is None or not self._compaction["completed"]:
            return []
        return self._emit_compaction(native_type)

    def _normalize(
        self,
        raw: Mapping[str, Any],
    ) -> list[NormalizedEvent]:
        # Keep _stream_notification in sync when adding fields or methods
        # that are consumed by the native stream.
        method = raw.get("method")
        params = raw.get("params")
        if not isinstance(method, str) or not isinstance(params, dict):
            return []
        if method == "thread/started":
            return []
        if method == "thread/compacted":
            # Deprecated in the installed protocol. The ``contextCompaction``
            # item is the one signal; reading both would record it twice.
            return []
        if method == "turn/started":
            return [
                NormalizedEvent(
                    "run.started",
                    {"status": "running"},
                    method,
                )
            ]
        if method == "item/agentMessage/delta":
            delta = params.get("delta")
            if isinstance(delta, str):
                return [
                    NormalizedEvent(
                        "assistant.delta",
                        {"text": delta},
                        method,
                    )
                ]
            return []
        if method == "item/started":
            kind, ref = self._item_kind(params)
            if kind in {None, "agentMessage", "reasoning"}:
                return []
            if kind == COMPACTION_ITEM:
                # Not a tool: the compaction is recorded once, on completion.
                flushed = self._flush_compaction(method)
                self._open_compaction(ref)
                return flushed
            return [
                *self._flush_compaction(method),
                NormalizedEvent(
                    "tool.started",
                    {"tool_ref": ref, "name": kind},
                    method,
                ),
            ]
        if method == "item/completed":
            kind, ref = self._item_kind(params)
            if kind in {None, "agentMessage", "reasoning"}:
                return []
            if kind == COMPACTION_ITEM:
                compaction = self._compaction
                if compaction is None or compaction["completed"]:
                    flushed = self._flush_compaction(method)
                    compaction = self._open_compaction(ref)
                else:
                    flushed = []
                compaction["completed"] = True
                if compaction["after"] is None:
                    # No size arrived while the item was open; the next
                    # token-usage update is the first reading after it.
                    return flushed
                return [*flushed, *self._emit_compaction(method)]
            item = params.get("item")
            status = item.get("status") if isinstance(item, dict) else None
            return [
                NormalizedEvent(
                    "tool.completed",
                    {
                        "tool_ref": ref,
                        "name": kind,
                        "status": status or "completed",
                    },
                    method,
                )
            ]
        if method in _PERMISSION_METHODS:
            return [
                NormalizedEvent(
                    "permission.requested",
                    {
                        "request_ref": raw.get("id"),
                        "kind": method,
                    },
                    method,
                )
            ]
        if method in _INPUT_METHODS:
            return [
                NormalizedEvent(
                    "input.requested",
                    {
                        "request_ref": raw.get("id"),
                        "kind": method,
                    },
                    method,
                )
            ]
        # Receive-side tolerance, deliberately wider than the newest CLI:
        # 0.155.1's ServerNotification schema carries only
        # `thread/tokenUsage/updated`, but older builds inside the supported
        # window emit the `turn/` spelling, so both stay mapped. Usage is
        # advisory, so an unmatched spelling costs a metric, not a turn.
        if method in _USAGE_METHODS:
            token_usage = params.get("tokenUsage")
            last = token_usage.get("last") if isinstance(token_usage, dict) else None
            source = last if isinstance(last, dict) else params
            usage = {
                key: value
                for key, value in source.items()
                if isinstance(value, (int, float)) and not isinstance(value, bool)
            }
            if not usage:
                return []
            reading = self._usage_reading(source)
            events: list[NormalizedEvent] = []
            if reading is not None:
                self._reading = reading
                compaction = self._compaction
                if compaction is not None and compaction["completed"]:
                    compaction["after"] = reading[0]
                    events.extend(self._emit_compaction(method))
                elif compaction is not None and reading[2]:
                    # The zero-input update inside the item. A repeat of it
                    # only restates the same figure: one marker, no more.
                    compaction["after"] = reading[0]
            events.append(
                usage_event(
                    usage,
                    method,
                    scope="request",
                    context_tokens=reading[0] if reading else None,
                    context_window=(
                        token_usage.get("modelContextWindow")
                        if isinstance(token_usage, dict)
                        else None
                    ),
                )
            )
            return events
        if method == "turn/completed":
            turn = params.get("turn")
            status = turn.get("status") if isinstance(turn, dict) else None
            event_type = {
                "completed": "run.completed",
                "interrupted": "run.interrupted",
                "failed": "run.failed",
            }.get(status, "run.failed")
            error = turn.get("error") if isinstance(turn, dict) else None
            return [
                *self._flush_compaction(method),
                NormalizedEvent(
                    event_type,
                    {"status": status or "failed", "error": error},
                    method,
                    "native" if event_type == "run.interrupted" else None,
                )
            ]
        return []

    def stream(self, turn: NativeTurn) -> Iterator[NormalizedEvent]:
        if self._rpc is None:
            raise AdapterError(
                "HARNESS_UNAVAILABLE",
                "Codex app-server is not connected",
                retryable=True,
            )
        yield NormalizedEvent(
            "session.started",
            {
                "session_ref": turn.session_ref,
                "resumed": bool(turn.metadata.get("resumed")),
            },
            "thread.start-or-resume",
        )
        if turn.metadata.get("compaction"):
            yield from self._stream_compaction(turn)
            return
        for raw in self._rpc.notifications():
            params = raw.get("params")
            if isinstance(params, dict) and not self._matches(turn, params):
                continue
            taken = self._steer_taken(turn, raw)
            if taken is not None:
                yield taken
            for event in self._normalize(raw):
                session = event.payload.get("session_ref")
                if session:
                    ensure_exact_session(turn.session_ref, session)
                if event.type in TERMINAL_EVENTS:
                    turn.metadata["terminal"] = event.type
                    if event.interrupt_evidence:
                        turn.metadata["interrupt_evidence"] = (
                            event.interrupt_evidence
                        )
                yield event
                if event.type in TERMINAL_EVENTS:
                    return

    @staticmethod
    def _steer_taken(
        turn: NativeTurn,
        raw: Mapping[str, Any],
    ) -> SteerTaken | None:
        """The turn read a steered input: its user item names our client id.

        Codex answers ``turn/steer`` when it queues the input and records the
        user item only when the turn reads it at its next model request, so
        the item, not the answer, is the evidence. The live item id is not
        the one history keeps (0.146.1); the client id is the same in both.
        """
        if raw.get("method") not in {"item/started", "item/completed"}:
            return None
        params = raw.get("params")
        item = params.get("item") if isinstance(params, dict) else None
        if not isinstance(item, dict) or item.get("type") != "userMessage":
            return None
        ref = item.get("clientId")
        steered = turn.metadata.get("steer_refs")
        if not isinstance(ref, str) or not steered or ref not in steered:
            return None
        seen = turn.metadata.setdefault("steer_taken", set())
        if ref in seen:
            return None
        seen.add(ref)
        return SteerTaken(ref)

    def _next_notification(
        self,
        deadline: float,
        stopped: Any = None,
    ) -> Mapping[str, Any] | None:
        """One notification, or None once ``deadline`` passes, none remain,
        or ``stopped()`` turns true. The wait is taken in short slices so a
        Stop is seen promptly."""
        pull = getattr(self._rpc, "next_notification", None)
        if callable(pull):
            while True:
                if stopped is not None and stopped():
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                raw = pull(min(remaining, COMPACT_POLL_SECONDS))
                if raw is not None:
                    return raw
        if stopped is not None and stopped():
            return None
        if self._notification_source is None:
            self._notification_source = iter(self._rpc.notifications())
        return next(self._notification_source, None)

    def _stream_compaction(self, turn: NativeTurn) -> Iterator[NormalizedEvent]:
        """Follow a requested compaction to its terminal, within a bound.

        The request was accepted before this runs. The app-server then starts
        a turn of its own for the compaction; its id is adopted from
        ``turn/started`` so the exact-turn checks apply from there on. A
        thread that never starts that turn, or a turn that outlives the wait,
        ends the run without a compaction: the caller reports that the
        harness did not say it compacted. A Stop before the turn id is known
        cannot be sent to Codex (there is no turn to name), so it ends the
        wait here and the run is interrupted; the app-server is closed with
        the run. Codex states no token usage for the compaction request: the
        updates around it are the last turn's, replayed, and its estimate of
        the new context, so none is passed on as this run's usage.
        """
        deadline = time.monotonic() + self.compact_start_seconds
        adopted = False

        def stopped() -> bool:
            return not adopted and bool(turn.metadata.get("interrupt_requested"))

        while True:
            raw = self._next_notification(deadline, stopped)
            if raw is None:
                break
            params = raw.get("params")
            if not isinstance(params, dict):
                continue
            if adopted:
                if not self._matches(turn, params):
                    continue
            else:
                thread_ref = params.get("threadId")
                if thread_ref is not None and thread_ref != turn.session_ref:
                    continue
                native = params.get("turn")
                native_ref = native.get("id") if isinstance(native, dict) else None
                if (
                    raw.get("method") == "turn/started"
                    and isinstance(native_ref, str)
                    and native_ref
                ):
                    adopted = True
                    # The broker persists the changed reference, so recovery
                    # and Stop name the real turn from here on.
                    turn.run_ref = native_ref
                    turn.metadata["adopted"] = True
                    deadline = time.monotonic() + self.compact_wait_seconds
                    if turn.metadata.get("interrupt_requested"):
                        # Stop arrived as the turn started: pass it on now.
                        try:
                            self._rpc.request(
                                "turn/interrupt",
                                {"threadId": turn.session_ref, "turnId": native_ref},
                            )
                        except AdapterError:
                            pass
            for event in self._normalize(raw):
                if event.type == "usage":
                    continue
                if event.type in TERMINAL_EVENTS:
                    turn.metadata["terminal"] = event.type
                    if event.interrupt_evidence:
                        turn.metadata["interrupt_evidence"] = (
                            event.interrupt_evidence
                        )
                yield event
                if event.type in TERMINAL_EVENTS:
                    return
        # The tag is cleared only after a finished compaction is flushed, so
        # that marker is still ``manual``.
        yield from self._flush_compaction("compaction.wait")
        self.compaction_requested = False
        if stopped():
            turn.metadata["terminal"] = "run.interrupted"
            turn.metadata["interrupt_evidence"] = "operator"
            yield NormalizedEvent(
                "run.interrupted",
                {"status": "cancelled"},
                "operator.interrupt",
                "operator",
            )
            return
        turn.metadata["terminal"] = "run.completed"
        yield NormalizedEvent(
            "run.completed",
            {"status": "completed", "compaction_wait": "elapsed"},
            "compaction.wait",
        )

    def interrupt(self, turn: NativeTurn) -> InterruptResult:
        if self._rpc is None:
            return InterruptResult(False, "Codex app-server is not connected")
        if turn.metadata.get("compaction") and not turn.metadata.get("adopted"):
            # A requested compaction has no turn id until Codex starts it.
            # The stream sees this flag and ends the wait.
            turn.metadata["interrupt_requested"] = True
            return InterruptResult(True)
        self._rpc.request(
            "turn/interrupt",
            {"threadId": turn.session_ref, "turnId": turn.run_ref},
        )
        return InterruptResult(True)

    def steer(
        self,
        turn: NativeTurn,
        message: str,
        *,
        client_ref: str,
    ) -> SteerResult:
        """Add ``message`` to the exact running turn with ``turn/steer``.

        Only an answer naming the expected turn counts as accepted, and that
        only reserves the input (see ``_steer_taken``). An error response is
        Codex refusing it (nothing was added). A lost answer, a timeout, or
        an answer naming any other turn may have added it. ``client_ref`` is
        sent once and never reused: Codex runs a repeated id twice.
        """
        if self._rpc is None:
            return SteerResult(STEER_DECLINED, "Codex app-server is not connected")
        if turn.metadata.get("compaction"):
            return SteerResult(STEER_DECLINED, "a compaction turn takes no input")
        if turn.metadata.get("terminal"):
            return SteerResult(STEER_DECLINED, "the turn has ended")
        text = ensure_nonempty_message(message)
        # Known before the request: the item can arrive before the answer.
        turn.metadata.setdefault("steer_refs", set()).add(client_ref)
        try:
            result = self._rpc.request(
                STEER_METHOD,
                {
                    "threadId": turn.session_ref,
                    "expectedTurnId": turn.run_ref,
                    "input": [{"type": "text", "text": text}],
                    "clientUserMessageId": client_ref,
                },
            )
        except AdapterError as exc:
            rpc_error = getattr(exc, "rpc_error", None)
            if rpc_error is None:
                return SteerResult(STEER_UNCERTAIN, exc.detail[:2000])
            code = rpc_error.get("code") if isinstance(rpc_error, dict) else None
            return SteerResult(
                STEER_DECLINED,
                exc.detail[:2000],
                unsupported=code == RPC_METHOD_NOT_FOUND,
            )
        answered = result.get("turnId") if isinstance(result, dict) else None
        if answered == turn.run_ref:
            return SteerResult(STEER_ACCEPTED)
        return SteerResult(
            STEER_UNCERTAIN,
            "Codex turn/steer answered without the expected turn id",
        )

    def turn_inputs(
        self,
        turn: NativeTurn,
        context: ConversationContext,
    ) -> TurnInputs | None:
        """The user inputs ``thread/read`` records for the exact turn."""
        try:
            inspection = self.inspect(turn.session_ref, context)
        except AdapterError:
            return None
        if not inspection.exists:
            return None
        turns = [
            native
            for native in inspection.metadata.get("turns") or []
            if isinstance(native, dict)
        ]

        def user_inputs(native: Mapping[str, Any]) -> list[tuple[str | None, str]]:
            found = []
            for item in native.get("items") or []:
                if not isinstance(item, dict) or item.get("type") != "userMessage":
                    continue
                text = "".join(
                    part["text"]
                    for part in item.get("content") or []
                    if isinstance(part, dict) and isinstance(part.get("text"), str)
                )
                ref = item.get("clientId")
                found.append((ref if isinstance(ref, str) and ref else None, text))
            return found

        for index, native in enumerate(turns):
            if native.get("id") != turn.run_ref:
                continue
            status = native.get("status")
            elsewhere = frozenset(
                ref
                for other in turns
                if other is not native
                for ref, _text in user_inputs(other)
                if ref is not None
            )
            return TurnInputs(
                status=status if isinstance(status, str) else None,
                # ``notLoaded`` (or any other summary view) lists nothing.
                full=native.get("itemsView") in {None, "full"},
                latest=index == len(turns) - 1,
                inputs=tuple(user_inputs(native)),
                elsewhere=elsewhere,
            )
        return None

    def inspect(
        self,
        session_ref: str,
        context: ConversationContext,
    ) -> SessionInspection:
        rpc = self._transport(context)
        try:
            result = rpc.request(
                "thread/read",
                {"threadId": session_ref, "includeTurns": True},
            )
        except AdapterError as exc:
            if exc.code in {
                "HARNESS_PROTOCOL_ERROR",
                "HARNESS_SESSION_LOST",
            }:
                return SessionInspection(session_ref, False, "missing")
            raise
        thread = result.get("thread") if isinstance(result, dict) else None
        actual = thread.get("id") if isinstance(thread, dict) else None
        ensure_exact_session(session_ref, actual)
        worktree = context.checked_worktree()
        stored_cwd = thread.get("cwd") if isinstance(thread, dict) else None
        if stored_cwd is not None and Path(stored_cwd).resolve() != worktree:
            raise AdapterError(
                "HARNESS_WORKTREE_MISMATCH",
                "Codex thread belongs to a different worktree",
            )
        turns = thread.get("turns", []) if isinstance(thread, dict) else []
        state = "idle"
        if turns and isinstance(turns[-1], dict):
            state = str(turns[-1].get("status") or "unknown")
        return SessionInspection(
            session_ref,
            True,
            state,
            worktree,
            {"turns": turns},
        )

    def reconcile(
        self,
        turn: NativeTurn,
        context: ConversationContext,
    ) -> ReconcileResult:
        terminal = turn.metadata.get("terminal")
        if terminal in TERMINAL_EVENTS:
            outcome = terminal_outcome(terminal)
            return ReconcileResult(
                outcome,
                True,
                f"terminal {terminal} was observed from app-server",
                (
                    turn.metadata.get("interrupt_evidence")
                    if outcome == "cancelled"
                    else None
                ),
            )
        inspection = self.inspect(turn.session_ref, context)
        if not inspection.exists:
            return ReconcileResult(
                "unknown",
                False,
                "Codex thread is missing",
            )
        turns = inspection.metadata.get("turns")
        if isinstance(turns, list):
            for native_turn in turns:
                if not isinstance(native_turn, dict):
                    continue
                if native_turn.get("id") != turn.run_ref:
                    continue
                status = native_turn.get("status")
                if status == "inProgress":
                    return ReconcileResult(
                        "running",
                        True,
                        "Codex thread/read reports the exact turn in progress",
                    )
                outcome = {
                    "completed": "succeeded",
                    "failed": "failed",
                    "interrupted": "cancelled",
                }.get(status)
                if outcome:
                    return ReconcileResult(
                        outcome,
                        True,
                        f"Codex thread/read reports {status}",
                        "native" if outcome == "cancelled" else None,
                    )
        return ReconcileResult(
            "unknown",
            False,
            "Codex thread exists but the run outcome is not provable",
        )
