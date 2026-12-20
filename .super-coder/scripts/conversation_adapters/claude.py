#!/usr/bin/env python3
"""Claude process-per-turn conversation adapter."""
from __future__ import annotations

import json
import os
import re
import select
import shutil
import signal
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, Iterator, Mapping

import active_chat_registry
import route_transport

from .base import (
    SEMVER_TOKEN,
    STEER_ACCEPTED,
    STEER_DECLINED,
    STEER_DEFERRED,
    STEER_UNCERTAIN,
    TERMINAL_EVENTS,
    AdapterError,
    ConversationAdapter,
    ConversationContext,
    InterruptResult,
    NativeTurn,
    NormalizedEvent,
    ProbeResult,
    ProcessRunner,
    ReconcileResult,
    SessionInspection,
    SteerResult,
    SteerTaken,
    SubprocessRunner,
    TurnInputs,
    command_version,
    compaction_event,
    ensure_exact_session,
    ensure_nonempty_message,
    load_manifest,
    managed_mcp_launch_args,
    merged_env,
    signal_owned_process,
    terminal_outcome,
    token_count,
    usage_event,
    version_tuple,
)

# Claude reads its auto-compact window from this variable before it reads the
# configured one (2.1.322: the resolver returns the env value first), so a
# value in the operator's environment would silently win over the engine's
# ``--autocompact``. The launch drops it whenever it passes the flag.
AUTO_COMPACT_WINDOW_ENV = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
INPUT_SIDE_KEYS = (
    "input_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)

# Live steering (decision #496). A browser turn on a verified build reads its
# input as stream-json from a held stdin, so a message can be written into
# the running turn. Claude queues a written message and takes it into its
# next model request: after the tool calls in flight finish, in the same
# turn (2.1.352, jobs 605/606). Accepted (``command_lifecycle`` queued) is not
# read; ``requesting``/``result`` ``user_message_uuids`` name what a request
# carried. A message written while the turn's last request is generating runs
# as one more native turn in the same process, so writes happen only while
# top-level tools are outstanding. Stop (SIGINT) before the read ends the
# process without it.
STEER_INPUT_FLAGS = ("--input-format", "stream-json", "--replay-user-messages")
STEER_WRITE_SECONDS = 2.0
TRIGGER_WRITE_SECONDS = 30.0
_STATUS_OF_TERMINAL = {
    "run.completed": "completed",
    "run.interrupted": "interrupted",
    "run.failed": "failed",
}
# ``claude --version`` per installed binary (path, inode, size, mtime): a
# replaced binary is probed again, an unchanged one never.
_BUILDS: dict[tuple[str, int, int, int], str | None] = {}
_BUILDS_LOCK = threading.Lock()


def installed_build(executable: str, env: Mapping[str, str]) -> str | None:
    """The ``--version`` output of the binary a launch would run, or None."""
    found = shutil.which(executable, path=env.get("PATH"))
    if found is None:
        return None
    try:
        real = os.path.realpath(found)
        stat = os.stat(real)
    except OSError:
        return None
    key = (real, stat.st_ino, stat.st_size, stat.st_mtime_ns)
    with _BUILDS_LOCK:
        if key in _BUILDS:
            return _BUILDS[key]
    try:
        observed: str | None = command_version([real, "--version"])
    except AdapterError:
        observed = None
    with _BUILDS_LOCK:
        _BUILDS[key] = observed
    return observed


class _SteerInput:
    """The held stdin of one stream-json turn and what its stream showed.

    Shared by the stream (reader) and ``steer`` (writer) under one lock.
    Every write is bounded and non-blocking. Proofs come only from the
    native stream (or transcript): a uuid a request or result carried was
    read; absence counts only once the whole stdout was read to its end
    and the process exited.
    """

    def __init__(
        self,
        stdin: Any,
        *,
        trigger_ref: str,
        trigger_text: str,
        session_ref: str,
        supported: Callable[[Any], bool],
    ) -> None:
        self.lock = threading.Lock()
        self._stdin = stdin
        self._fd: int | None = None
        try:
            self._fd = stdin.fileno()
            os.set_blocking(self._fd, False)
        except (AttributeError, OSError, ValueError):
            self._fd = None
        self.trigger_ref = trigger_ref
        self.trigger_text = trigger_text
        self.session_ref = session_ref
        self._supported = supported
        self.open = self._fd is not None
        self.build_ok = False
        self.trigger_requested = False
        self.compacted = False
        self.interrupted = False
        self.results = 0
        self.stdout_ended = False
        self._current_tools: set[str] = set()
        self.outstanding: set[str] = set()
        # uuid -> text for every input this turn was sent, in send order.
        self.sent: dict[str, str] = {}
        self.partial: set[str] = set()
        self.read: list[str] = []
        # Read inputs whose native turn has ended with a result. A line read
        # after a result starts one more native turn, which owes its own.
        self.finished: set[str] = set()
        # Inputs Claude dequeued (lifecycle past ``queued``) with no request
        # naming them yet. ``discarded`` is Claude dropping a line it never
        # read (2.1.352 on Stop), not a dequeue.
        self.dequeued: set[str] = set()
        # Inputs Claude reported dropping unread (``discarded``).
        self.discarded: set[str] = set()
        # Claude started a sent input after a result: a later native turn
        # began, so that result is not the run's end. Not a read.
        self.reopened = False

    def write_line(self, line: str, seconds: float) -> int:
        """Write ``line`` within ``seconds``; return the bytes written.

        Raises OSError (with ``written`` set) when the pipe fails.
        """
        if self._fd is None or not self.open:
            raise BrokenPipeError("stdin is closed")
        data = memoryview(line.encode("utf-8"))
        written = 0
        deadline = time.monotonic() + seconds
        while written < len(data):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                _r, ready, _x = select.select([], [self._fd], [], remaining)
                if not ready:
                    continue
                written += os.write(self._fd, data[written:])
            except BlockingIOError:
                continue
            except OSError as exc:
                exc.written = written  # type: ignore[attr-defined]
                raise
        return written

    def close(self) -> None:
        """End the input: Claude finishes the work it accepted, then exits."""
        if not self.open:
            return
        self.open = False
        try:
            self._stdin.close()
        except OSError:
            pass

    def window(self) -> bool:
        return bool(
            self.open
            and self.build_ok
            and self.trigger_requested
            and self.outstanding
            and not self.partial
            and not self.compacted
            and not self.interrupted
            and not self.results
        )

    def _take(self, refs: Any) -> list[str]:
        if not isinstance(refs, list):
            return []
        taken = []
        for ref in refs:
            if ref == self.trigger_ref:
                self.trigger_requested = True
            elif ref in self.sent and ref not in self.read:
                self.read.append(ref)
                taken.append(ref)
        return taken

    def observe(self, raw: Mapping[str, Any]) -> list[str]:
        """Follow one stdout record; return steered uuids it shows read."""
        kind = raw.get("type")
        top = raw.get("parent_tool_use_id") is None
        with self.lock:
            if kind == "system":
                subtype = raw.get("subtype")
                if subtype == "init" and not self.build_ok and not self.results:
                    self.build_ok = self._supported(raw.get("claude_code_version"))
                    if not self.build_ok:
                        self.close()
                elif subtype == "status" and raw.get("status") == "requesting":
                    return self._take(raw.get("user_message_uuids"))
                elif subtype == "compact_boundary":
                    self.compacted = True
                return []
            if kind == "command_lifecycle":
                ref = raw.get("command_uuid")
                state = raw.get("state")
                if ref in self.sent and state == "discarded":
                    self.discarded.add(str(ref))
                if ref in self.sent and state not in {"queued", "discarded"}:
                    self.dequeued.add(str(ref))
                    if state == "started" and self.results and ref not in self.finished:
                        self.reopened = True
                return []
            if kind == "result":
                taken = self._take(raw.get("user_message_uuids"))
                if not ClaudeAdapter._is_resume_preamble(raw):
                    # The trigger's turn is over: input ends here, so the
                    # process drains what it accepted and exits.
                    self.results += 1
                    self.finished.update(self.read)
                    self.outstanding.clear()
                    self.close()
                return taken
            if not top:
                return []
            if kind == "stream_event":
                event = raw.get("event")
                if not isinstance(event, dict):
                    return []
                if event.get("type") == "message_start":
                    self._current_tools = set()
                    self.outstanding = set()
                elif event.get("type") == "content_block_start":
                    block = event.get("content_block")
                    if (
                        isinstance(block, dict)
                        and block.get("type") == "tool_use"
                        and isinstance(block.get("id"), str)
                    ):
                        self._current_tools.add(block["id"])
                elif event.get("type") == "message_delta":
                    delta = event.get("delta")
                    if (
                        isinstance(delta, dict)
                        and delta.get("stop_reason") == "tool_use"
                    ):
                        # The message is complete and its tools now run:
                        # input written now is taken after they finish.
                        self.outstanding |= self._current_tools
                return []
            if kind == "user":
                content = (raw.get("message") or {}).get("content")
                for part in content if isinstance(content, list) else []:
                    if isinstance(part, dict) and part.get("type") == "tool_result":
                        self.outstanding.discard(part.get("tool_use_id"))
            return []

    def take_reopened(self) -> bool:
        with self.lock:
            reopened, self.reopened = self.reopened, False
            return reopened

    def unaccounted(self) -> bool:
        """An input sent that no result followed and Claude did not drop."""
        with self.lock:
            return any(
                ref not in self.finished and ref not in self.discarded
                for ref in self.sent
            )

    def unresolved(self) -> bool:
        """An input the process may still read, or read with no result yet."""
        with self.lock:
            return not self.stdout_ended and any(
                ref not in self.finished for ref in self.sent
            )


class ClaudeAdapter(ConversationAdapter):
    harness = "claude"
    # A resumed headless run whose prompt is ``/compact`` (2.1.322). It makes
    # one summarising request, writes a ``compact_boundary`` with trigger
    # ``manual``, and ends with a ``result`` that names ``local_command``.
    manual_compaction = True
    COMPACT_PROMPT = "/compact"
    # ``--autocompact <n>``, which Claude takes only from 100k to 1M.
    compact_window_native = True
    AUTOCOMPACT_MIN = 100_000
    AUTOCOMPACT_MAX = 1_000_000
    # A message written into the running turn's stdin while its tools run
    # (decision #496); only on a build ``conversation.live_steering`` names.
    live_steering = True

    def __init__(
        self,
        *,
        runner: ProcessRunner | None = None,
        manifest: Mapping[str, Any] | None = None,
        config_dir: Path | None = None,
        attach_poll_seconds: float = 0.5,
        sleep: Callable[[float], None] = time.sleep,
        signal_group: Callable[[int, signal.Signals], None] = os.killpg,
        installed: Callable[[Mapping[str, str]], str | None] | None = None,
    ) -> None:
        super().__init__(manifest or load_manifest(self.harness))
        # The build a launch would run, for live steering. An injected
        # runner spawns no real binary, so it has none unless also given.
        if installed is None:
            executable = self.manifest["headless"]["launch"][0]
            installed = (
                (lambda env: installed_build(executable, env))
                if runner is None
                else (lambda _env: None)
            )
        self.installed = installed
        self.runner = runner or SubprocessRunner()
        self.config_dir = config_dir
        self.attach_poll_seconds = attach_poll_seconds
        self.sleep = sleep
        self.signal_group = signal_group
        # The model the harness named in ``system.init``; it selects the
        # matching ``modelUsage`` entry when a result states a window.
        self._model: str | None = None

    def probe(self) -> ProbeResult:
        launch = self.manifest["headless"]["launch"][0]
        return self._probe_result(command_version([launch, "--version"]))

    @classmethod
    def _autocompact(cls, context: ConversationContext) -> int | None:
        """The ``--autocompact`` value for this launch, or None.

        Claude takes 100k to 1M. A trigger outside that range is not passed
        (spec #275, a change from spec #272's pass-anything rule): the
        engine's between-turn check compacts such a chat instead.
        """
        window = context.effective_compact_window()
        if window is None:
            return None
        if not cls.AUTOCOMPACT_MIN <= window <= cls.AUTOCOMPACT_MAX:
            return None
        return window

    def steering_build(self, observed: Any) -> bool:
        """Whether a ``--version`` (or ``system.init``) names a build whose
        stream-json input steering was verified. Anything else, including a
        prerelease or an unreadable answer, keeps the plain prompt launch."""
        conversation = self.manifest.get("conversation") or {}
        spec = conversation.get("live_steering")
        if not isinstance(spec, dict) or not isinstance(observed, str):
            return False
        match = SEMVER_TOKEN.search(observed.strip())
        if match is None or match.group(1) != match.group(2):
            return False
        try:
            return (
                version_tuple(str(spec["minimum_cli_version"]))
                <= version_tuple(match.group(2))
                < version_tuple(str(conversation["maximum_cli_version_exclusive"]))
            )
        except (AdapterError, KeyError):
            return False

    def _command(
        self,
        *,
        context: ConversationContext,
        message: str,
        session_ref: str,
        resume: bool,
        steer_input: bool = False,
    ) -> list[str]:
        hcfg = self.manifest["headless"]
        command = list(hcfg["launch"])
        command.extend(managed_mcp_launch_args(self.manifest, context))
        prompt_flag = hcfg.get("prompt_flag", "-p")
        if steer_input:
            # The prompt is the first stream-json line on stdin, not argv.
            command.append(prompt_flag)
        else:
            command.extend([prompt_flag, message])
        command.extend(self.manifest["conversation"]["start"]["stream_flags"])
        if steer_input:
            command.extend(STEER_INPUT_FLAGS)
        session = self.manifest["conversation"][
            "resume" if resume else "start"
        ]["session_flag"]
        command.extend([session, session_ref])
        try:
            projection = route_transport.context_projection(context, self.harness)
        except route_transport.route_bindings.RouteResolutionError as exc:
            raise AdapterError(
                getattr(exc, "code", "HARNESS_ROUTE_INVALID"), str(exc)
            ) from exc
        model = projection.model if projection is not None else context.model
        effort_value = projection.effort if projection is not None else context.effort
        if model:
            model_flag = hcfg.get("model_flag")
            if not model_flag:
                raise AdapterError(
                    "HARNESS_MODEL_ROUTE_INVALID",
                    "Claude adapter cannot apply a model",
                )
            command.extend([model_flag, model])
        # Model default is a reserved binding value, not a native effort name.
        if (
            effort_value
            and effort_value != route_transport.route_bindings.DEFAULT_EFFORT
        ):
            effort = hcfg.get("effort") or {}
            if not effort.get("flag"):
                raise AdapterError(
                    "HARNESS_EFFORT_UNSUPPORTED",
                    "Claude adapter cannot apply effort",
                )
            command.extend([effort["flag"], effort_value])
        compact_window = self._autocompact(context)
        if compact_window is not None:
            # The value is the window Claude compacts within, not the trigger
            # point, so Claude compacts a little below it.
            command.extend(["--autocompact", str(compact_window)])
        if context.permission_mode == "unrestricted":
            command.append("--dangerously-skip-permissions")
        return command

    def _launch(
        self,
        context: ConversationContext,
        message: str,
        session_ref: str,
        *,
        resume: bool,
        compaction: bool = False,
    ) -> NativeTurn:
        worktree = context.checked_worktree()
        if (
            context.permission_mode == "interactive"
            and not self.capabilities.interactive_permission_response
        ):
            raise AdapterError(
                "HARNESS_PERMISSION_RESPONSE_UNSUPPORTED",
                "Claude print mode cannot bridge interactive permissions",
            )
        message = ensure_nonempty_message(message)
        env = merged_env(self.manifest, context)
        if self._autocompact(context) is not None:
            env.pop(AUTO_COMPACT_WINDOW_ENV, None)
        # A ``/compact`` run never takes steers and keeps its plain launch.
        steer_input = not compaction and self.steering_build(self.installed(env))
        command = self._command(
            context=context,
            message=message,
            session_ref=session_ref,
            resume=resume,
            steer_input=steer_input,
        )
        # The transcript position is read before the spawn: anything the child
        # appends belongs to this turn and must survive a lost pipe.
        transcript = self._session_path(session_ref, worktree, env)
        transcript_offset = (
            transcript.stat().st_size if transcript.is_file() else 0
        )
        process = self.runner.spawn(
            command,
            cwd=worktree,
            env=env,
            **({"stdin_pipe": True} if steer_input else {}),
        )
        pid = getattr(process, "pid", None)
        # The trigger's own input uuid: the run reference names it, so a
        # request or record carrying it is this turn's.
        trigger_ref = str(uuid.uuid4())
        metadata: dict[str, Any] = {
            "command": command,
            "resumed": resume,
            "transcript_path": str(transcript),
            "transcript_offset": transcript_offset,
            **({"compaction": True} if compaction else {}),
        }
        if steer_input:
            channel = _SteerInput(
                getattr(process, "stdin", None),
                trigger_ref=trigger_ref,
                trigger_text=message,
                session_ref=session_ref,
                supported=self.steering_build,
            )
            line = self._input_line(trigger_ref, session_ref, message)
            with channel.lock:
                try:
                    written = channel.write_line(line, TRIGGER_WRITE_SECONDS)
                except OSError:
                    written = -1
                if written != len(line.encode("utf-8")):
                    # No whole prompt: end the input so the process exits;
                    # the stream then reports it ended without a result.
                    channel.close()
            metadata["steer_input"] = channel
        return NativeTurn(
            harness=self.harness,
            session_ref=session_ref,
            run_ref=f"claude-{trigger_ref}",
            worktree=worktree,
            process_ref=str(pid) if pid is not None else None,
            metadata=metadata,
            opaque=process,
        )

    @staticmethod
    def _input_line(ref: str, session_ref: str, text: str) -> str:
        """One stream-json user message, identified by its own uuid."""
        return json.dumps(
            {
                "type": "user",
                "uuid": ref,
                "session_id": session_ref,
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": text}],
                },
                "parent_tool_use_id": None,
            },
            # ASCII only: no character of the text can end the line early.
            ensure_ascii=True,
        ) + "\n"

    @staticmethod
    def _channel(turn: NativeTurn) -> _SteerInput | None:
        channel = turn.metadata.get("steer_input")
        return channel if isinstance(channel, _SteerInput) else None

    def steer_ref(self, message_id: int) -> str:
        """The exact uuid the input line carries and Claude reports back."""
        return str(uuid.uuid4())

    def steer_window(self, turn: NativeTurn) -> bool:
        channel = self._channel(turn)
        if channel is None:
            return False
        with channel.lock:
            return channel.window()

    def steer_pending(self, turn: NativeTurn) -> bool:
        channel = self._channel(turn)
        return channel is not None and channel.unresolved()

    def steer(
        self,
        turn: NativeTurn,
        message: str,
        *,
        client_ref: str,
    ) -> SteerResult:
        """Write ``message`` into the running turn while its tools run.

        Accepted only reserves it: the turn takes it into its next model
        request, and the stream names it (``SteerTaken``). A window that
        closed since the broker looked sends nothing (``deferred``). A write
        that failed before any byte left refuses; one cut short is in doubt.
        """
        channel = self._channel(turn)
        if channel is None:
            return SteerResult(STEER_DECLINED, "this Claude turn takes no input")
        try:
            uuid.UUID(client_ref)
        except ValueError:
            return SteerResult(STEER_DECLINED, "Claude input ids are uuids")
        text = ensure_nonempty_message(message)
        line = self._input_line(client_ref, turn.session_ref, text)
        size = len(line.encode("utf-8"))
        with channel.lock:
            if not channel.window():
                return SteerResult(
                    STEER_DEFERRED, "no tool call of the turn is in flight"
                )
            # Known before the write: the stream can report it first.
            channel.sent[client_ref] = text
            try:
                written = channel.write_line(line, STEER_WRITE_SECONDS)
                failure = None
            except OSError as exc:
                written = getattr(exc, "written", 0)
                failure = exc
            if written == size:
                return SteerResult(STEER_ACCEPTED)
            if written == 0:
                del channel.sent[client_ref]
                if failure is not None:
                    channel.close()
                return SteerResult(
                    STEER_DECLINED,
                    f"Claude did not read its input: {failure or 'timed out'}",
                )
            channel.partial.add(client_ref)
            return SteerResult(
                STEER_UNCERTAIN,
                f"Claude input write cut short after {written} of {size} bytes",
            )

    def _recorded_inputs(
        self,
        turn: NativeTurn,
        context: ConversationContext,
    ) -> tuple[dict[str, str], str]:
        """User inputs this run's transcript slice records, by uuid.

        A ``queued_command`` attachment names the input a request took mid
        turn (``source_uuid``); a ``user`` entry names one that started a
        native turn. Also returns the slice's text, for any other mention.
        """
        try:
            path, offset = self._run_transcript(turn, context)
            with path.open("rb") as stream:
                stream.seek(offset)
                data = stream.read(16 * 1024 * 1024)
        except (AdapterError, OSError):
            return {}, ""
        text = data.decode("utf-8", "replace")
        found: dict[str, str] = {}

        def joined(prompt: Any) -> str:
            if isinstance(prompt, str):
                return prompt
            return "".join(
                part["text"]
                for part in (prompt if isinstance(prompt, list) else [])
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            )

        for line in text.splitlines():
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(raw, dict):
                continue
            attachment = raw.get("attachment")
            if (
                isinstance(attachment, dict)
                and attachment.get("type") == "queued_command"
                and isinstance(attachment.get("source_uuid"), str)
            ):
                found[attachment["source_uuid"]] = joined(attachment.get("prompt"))
            elif raw.get("type") == "user" and isinstance(raw.get("uuid"), str):
                message = raw.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                if isinstance(content, str) or (
                    isinstance(content, list)
                    and any(
                        isinstance(part, dict) and part.get("type") == "text"
                        for part in content
                    )
                ):
                    found.setdefault(raw["uuid"], joined(content))
        return found, text

    def turn_inputs(
        self,
        turn: NativeTurn,
        context: ConversationContext,
    ) -> TurnInputs | None:
        """What this turn took, from its own stream and transcript.

        Read: a request or result named the uuid, or the transcript holds it.
        Absence is proof only when the whole stdout was read to its end, the
        process exited after a result, and nothing else mentions the uuid
        (dequeued, cut short, or named in the transcript some other way):
        those stay in doubt. A turn this adapter did not stream (recovered)
        gives positive evidence only.
        """
        recorded, text = self._recorded_inputs(turn, context)
        channel = self._channel(turn)
        if channel is None:
            if not recorded:
                return None
            return TurnInputs(
                status=None,
                full=False,
                latest=False,
                inputs=tuple(recorded.items()),
            )
        returncode = turn.metadata.get("returncode")
        with channel.lock:
            read = list(channel.read)
            sent = dict(channel.sent)
            doubtful = channel.partial | channel.dequeued
            complete = channel.stdout_ended and channel.results > 0
            if returncode != 0:
                # A process that died may have taken an input and lost the
                # record: only one it dropped (``discarded``) is proven unread.
                doubtful |= {
                    ref
                    for ref in sent
                    if ref not in channel.finished and ref not in channel.discarded
                }
        read.extend(ref for ref in sent if ref in recorded and ref not in read)
        doubtful |= {ref for ref in sent if ref not in read and ref in text}
        terminal = turn.metadata.get("terminal")
        complete = (
            complete
            and isinstance(returncode, int)
            and terminal in _STATUS_OF_TERMINAL
        )
        return TurnInputs(
            status=_STATUS_OF_TERMINAL.get(str(terminal)) if complete else None,
            full=complete,
            latest=complete,
            inputs=(
                (channel.trigger_ref, channel.trigger_text),
                *((ref, sent[ref]) for ref in read),
            ),
            elsewhere=frozenset(ref for ref in sent if ref not in read and ref in doubtful),
        )

    def start(self, context: ConversationContext, message: str) -> NativeTurn:
        return self._launch(
            context,
            message,
            str(uuid.uuid4()),
            resume=False,
        )

    def resume(
        self,
        session_ref: str,
        context: ConversationContext,
        message: str,
    ) -> NativeTurn:
        try:
            uuid.UUID(session_ref)
        except ValueError as exc:
            raise AdapterError(
                "HARNESS_SESSION_LOST",
                f"Claude session ref is not a UUID: {session_ref}",
            ) from exc
        if not self.inspect(session_ref, context).exists:
            raise AdapterError(
                "HARNESS_SESSION_LOST",
                f"Claude session does not exist: {session_ref}",
            )
        return self._launch(
            context,
            message,
            session_ref,
            resume=True,
        )

    def compact(
        self,
        session_ref: str,
        context: ConversationContext,
    ) -> NativeTurn:
        """A resumed headless run whose whole prompt is ``/compact``."""
        try:
            uuid.UUID(session_ref)
        except ValueError as exc:
            raise AdapterError(
                "HARNESS_SESSION_LOST",
                f"Claude session ref is not a UUID: {session_ref}",
            ) from exc
        if not self.inspect(session_ref, context).exists:
            raise AdapterError(
                "HARNESS_SESSION_LOST",
                f"Claude session does not exist: {session_ref}",
            )
        return self._launch(
            context,
            self.COMPACT_PROMPT,
            session_ref,
            resume=True,
            compaction=True,
        )

    @staticmethod
    def _compact_refusal(raw: Mapping[str, Any]) -> str | None:
        """Why a ``/compact`` run did not compact, in Claude's own words.

        Two shapes (2.1.322): a ``status`` line whose ``compact_result`` is
        ``failed``, and a locally written assistant message (model
        ``<synthetic>``) such as "Error: No messages to compact". Neither is
        an error ``result``: the run still ends with subtype ``success``.
        """
        if raw.get("type") == "system" and raw.get("subtype") == "status":
            if raw.get("compact_result") != "failed":
                return None
            error = raw.get("compact_error")
            return (
                error.strip()
                if isinstance(error, str) and error.strip()
                else "Claude reported that the compaction failed"
            )
        if raw.get("type") != "assistant":
            return None
        message = raw.get("message")
        if not isinstance(message, dict) or message.get("model") != "<synthetic>":
            return None
        content = message.get("content")
        texts = [
            block["text"].strip()
            for block in (content if isinstance(content, list) else [])
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ]
        text = " ".join(part for part in texts if part)
        if not text:
            return None
        return text.removeprefix("Error:").strip() or text

    @staticmethod
    def _session_from(raw: Mapping[str, Any]) -> str | None:
        for field in ("session_id", "sessionId"):
            value = raw.get(field)
            if isinstance(value, str):
                return value
        message = raw.get("message")
        if isinstance(message, dict):
            return ClaudeAdapter._session_from(message)
        return None

    @staticmethod
    def _is_resume_preamble(raw: Mapping[str, Any]) -> bool:
        """A ``result`` that closes no turn (#1497).

        On ``--resume``, Claude Code (observed on 2.1.260) first flushes a
        background-task notification left by the previous turn as its own
        queued turn and emits a ``result`` for it — ``num_turns`` 0, no
        ``stop_reason``, zero usage — before the prompt's turn begins. Treating
        it as terminal completed the run with an empty reply and left the
        child running the real turn unobserved. The prompt's own ``result``
        follows in the same process and remains the terminal.

        The ``result`` of a ``/compact`` run has the same zero-turn shape but
        names the command it ran (``local_command``): it is that run's
        terminal, never a preamble.
        """
        if raw.get("is_error"):
            return False
        if raw.get("local_command"):
            return False
        if str(raw.get("subtype") or "").startswith("error"):
            return False
        return raw.get("num_turns") == 0 and raw.get("stop_reason") is None

    @staticmethod
    def _usage(raw: Mapping[str, Any]) -> dict[str, int | float]:
        usage = raw.get("usage")
        if not isinstance(usage, dict):
            message = raw.get("message")
            usage = message.get("usage") if isinstance(message, dict) else None
        if not isinstance(usage, dict):
            return {}
        return {
            key: value
            for key, value in usage.items()
            if isinstance(value, (int, float))
        }

    @staticmethod
    def _context_tokens(usage: Mapping[str, Any]) -> int | None:
        """Input side of one request: uncached input, cache read, cache write."""
        parts = [token_count(usage.get(key)) for key in INPUT_SIDE_KEYS]
        present = [part for part in parts if part is not None]
        return sum(present) if present else None

    @staticmethod
    def _compaction(
        raw: Mapping[str, Any],
        native_type: str,
    ) -> list[NormalizedEvent]:
        """A compact boundary, in the stream's or the transcript's spelling.

        The stream writes ``compact_metadata`` with ``pre_tokens``; the stored
        transcript writes ``compactMetadata`` with ``preTokens``. Both become
        the same single event, and the summary text is never read.
        """
        if raw.get("type") != "system" or raw.get("subtype") != "compact_boundary":
            return []
        metadata = raw.get("compact_metadata")
        if not isinstance(metadata, dict):
            metadata = raw.get("compactMetadata")
        if not isinstance(metadata, dict):
            metadata = {}

        def field(snake: str, camel: str) -> Any:
            value = metadata.get(snake)
            return metadata.get(camel) if value is None else value

        return [
            compaction_event(
                trigger=metadata.get("trigger"),
                tokens_before=field("pre_tokens", "preTokens"),
                tokens_after=field("post_tokens", "postTokens"),
                compaction_ref=raw.get("uuid"),
                native_type=native_type,
            )
        ]

    def _context_window(self, raw: Mapping[str, Any]) -> int | None:
        """The window a result states for the chat's own model, else None."""
        entry = self._model_usage(raw)
        if entry is None:
            return None
        return token_count(entry.get("contextWindow")) or None

    def _compaction_usage(self, raw: Mapping[str, Any]) -> dict[str, int]:
        """What a ``/compact`` run spent, in the stream's usage spelling.

        Its ``result.usage`` is all zeros (2.1.322): the summarising request
        is counted only in ``modelUsage``, which is that process's total and
        so this run's alone.
        """
        entry = self._model_usage(raw)
        if entry is None:
            return {}
        spelling = {
            "input_tokens": "inputTokens",
            "output_tokens": "outputTokens",
            "cache_read_input_tokens": "cacheReadInputTokens",
            "cache_creation_input_tokens": "cacheCreationInputTokens",
        }
        usage = {
            key: token_count(entry.get(camel)) for key, camel in spelling.items()
        }
        return {key: value for key, value in usage.items() if value is not None}

    def _model_usage(self, raw: Mapping[str, Any]) -> Mapping[str, Any] | None:
        """The ``modelUsage`` entry of the chat's own model, else None.

        ``modelUsage`` is keyed by model and can also hold a delegated
        agent's model. Only an entry that names the chat's model, or the
        single entry of a one-model turn, is read; anything else is unknown.
        """
        model_usage = raw.get("modelUsage")
        if not isinstance(model_usage, dict) or not model_usage:
            return None

        def bare(name: str) -> str:
            return name.split("[", 1)[0]

        entry = None
        if self._model:
            entry = model_usage.get(self._model)
            if entry is None:
                matches = [
                    value
                    for key, value in model_usage.items()
                    if isinstance(key, str) and bare(key) == bare(self._model)
                ]
                entry = matches[0] if len(matches) == 1 else None
        if entry is None and len(model_usage) == 1:
            entry = next(iter(model_usage.values()))
        return entry if isinstance(entry, dict) else None

    def _normalize(
        self,
        raw: Mapping[str, Any],
    ) -> list[NormalizedEvent]:
        native_type = raw.get("type")
        if native_type == "system" and raw.get("subtype") == "init":
            model = raw.get("model")
            if isinstance(model, str) and model:
                self._model = model
            return [
                NormalizedEvent(
                    "run.started",
                    {"status": "running"},
                    "system.init",
                ),
            ]
        if native_type == "system" and raw.get("subtype") == "compact_boundary":
            return self._compaction(raw, "system.compact_boundary")
        if native_type == "stream_event":
            event = raw.get("event")
            if not isinstance(event, dict):
                return []
            event_type = event.get("type")
            if event_type == "content_block_delta":
                delta = event.get("delta")
                if (
                    isinstance(delta, dict)
                    and delta.get("type") == "text_delta"
                    and isinstance(delta.get("text"), str)
                ):
                    return [
                        NormalizedEvent(
                            "assistant.delta",
                            {"text": delta["text"]},
                            "stream_event.content_block_delta",
                        )
                    ]
            if event_type == "content_block_start":
                block = event.get("content_block")
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    return [
                        NormalizedEvent(
                            "tool.started",
                            {
                                "tool_ref": block.get("id"),
                                "name": block.get("name"),
                            },
                            "stream_event.content_block_start",
                        )
                    ]
            if event_type == "message_delta":
                usage = self._usage(event)
                if usage:
                    # One model request. A delegated agent's request is not
                    # the chat's context, so it carries no meter reading.
                    delegated = raw.get("parent_tool_use_id") is not None
                    return [
                        usage_event(
                            usage,
                            "stream_event.message_delta",
                            scope="subagent" if delegated else "request",
                            context_tokens=self._context_tokens(usage),
                        )
                    ]
            return []
        if native_type == "user":
            content = raw.get("message", {}).get("content")
            if not isinstance(content, list):
                return []
            events = []
            for part in content:
                if isinstance(part, dict) and part.get("type") == "tool_result":
                    events.append(
                        NormalizedEvent(
                            "tool.completed",
                            {
                                "tool_ref": part.get("tool_use_id"),
                                "status": (
                                    "failed"
                                    if part.get("is_error")
                                    else "completed"
                                ),
                            },
                            "user.tool_result",
                        )
                    )
            return events
        if native_type == "result":
            if self._is_resume_preamble(raw):
                return []
            subtype = str(raw.get("subtype") or "")
            detail = str(raw.get("result") or raw.get("error") or "")
            # Older builds name the interruption in ``subtype``. 2.1.322
            # reports ``subtype: error_during_execution`` and names the abort
            # in ``terminal_reason`` (``aborted_streaming``) instead. Both are
            # structured fields; an execution error naming neither stays
            # failed.
            terminal_reason = str(raw.get("terminal_reason") or "")
            interrupted = any(
                token in field.lower()
                for field in (subtype, terminal_reason)
                for token in ("interrupt", "aborted")
            )
            failed = bool(raw.get("is_error")) or subtype.startswith("error")
            events: list[NormalizedEvent] = []
            usage = self._usage(raw)
            if raw.get("local_command") == "compact" and not any(usage.values()):
                usage = self._compaction_usage(raw)
            if usage:
                # The result sums every request of the turn: it is not the
                # size of the context, so it carries the window only.
                events.append(
                    usage_event(
                        usage,
                        "result",
                        scope="turn",
                        context_window=self._context_window(raw),
                    )
                )
            result_type = (
                "run.interrupted"
                if interrupted
                else "run.failed" if failed else "run.completed"
            )
            events.append(
                NormalizedEvent(
                    result_type,
                    {
                        "status": (
                            "interrupted"
                            if interrupted
                            else "failed" if failed else "completed"
                        ),
                        "result": detail if detail else None,
                    },
                    "result",
                    "native" if interrupted else None,
                )
            )
            return events
        return []

    def stream(self, turn: NativeTurn) -> Iterator[NormalizedEvent | SteerTaken]:
        process = turn.opaque
        stdout = getattr(process, "stdout", None)
        if stdout is None:
            raise AdapterError(
                "HARNESS_PROTOCOL_ERROR",
                "Claude process exposes no stdout stream",
            )
        yield NormalizedEvent(
            "session.started",
            {
                "session_ref": turn.session_ref,
                "resumed": bool(turn.metadata.get("resumed")),
            },
            "session-id-or-resume",
        )
        terminal = False
        # A manual compaction: the run reports a boundary, or says why not.
        compacting = bool(turn.metadata.get("compaction"))
        compacted = False
        refusal: str | None = None
        # A stream-json turn's held input (decision #496), else None.
        channel = self._channel(turn)
        ended = False
        try:
            for line in stdout:
                if not line.strip():
                    continue
                try:
                    raw = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise AdapterError(
                        "HARNESS_PROTOCOL_ERROR",
                        "Claude emitted invalid stream JSON",
                    ) from exc
                native_session = self._session_from(raw)
                if native_session:
                    ensure_exact_session(turn.session_ref, native_session)
                if channel is not None and isinstance(raw, dict):
                    taken = channel.observe(raw)
                    if channel.take_reopened() or (terminal and taken):
                        # Started or read after the result: a later native
                        # turn, which ends with its own result or none.
                        # Reconcile must not fall back on the earlier one.
                        terminal = False
                        turn.metadata.pop("terminal", None)
                        turn.metadata.pop("interrupt_evidence", None)
                        turn.metadata["result_voided"] = True
                    # A read lands before what that request produced.
                    for ref in taken:
                        yield SteerTaken(ref)
                if compacting and isinstance(raw, dict):
                    refusal = self._compact_refusal(raw) or refusal
                for event in self._normalize(raw):
                    if compacting and event.type == "context.compacted":
                        compacted = True
                    if (
                        compacting
                        and event.type == "run.completed"
                        and refusal
                        and not compacted
                    ):
                        event = NormalizedEvent(
                            "run.failed",
                            {
                                "status": "failed",
                                "error": "HARNESS_COMPACT_REFUSED",
                                "detail": refusal,
                            },
                            event.native_type,
                        )
                    if event.type in TERMINAL_EVENTS:
                        terminal = True
                        turn.metadata["terminal"] = event.type
                        turn.metadata.pop("result_voided", None)
                        if event.interrupt_evidence:
                            turn.metadata["interrupt_evidence"] = (
                                event.interrupt_evidence
                            )
                    yield event
            ended = True
        finally:
            if channel is not None:
                with channel.lock:
                    # Only a stdout read to its end can prove an absence;
                    # the input ends before the wait, so nothing waits on it.
                    channel.stdout_ended = ended
                    channel.close()
        returncode = process.wait()
        turn.metadata["returncode"] = returncode
        error = "stream ended without a terminal result"
        if (
            terminal
            and channel is not None
            and turn.metadata.get("terminal") == "run.completed"
            and returncode != 0
            and channel.unaccounted()
        ):
            # The process died after its result with input it was sent and
            # never answered: whether it began on it is unknown (its record
            # may be lost or cut), so that result is not the run's end.
            terminal = False
            turn.metadata["result_voided"] = True
            error = "Claude exited after its result with input it was sent unanswered"
        if not terminal:
            event = NormalizedEvent(
                "run.failed",
                {
                    "error": error,
                    "exit_code": returncode,
                },
                "process.exit",
            )
            turn.metadata["terminal"] = event.type
            yield event

    @staticmethod
    def _identity_alive(turn: NativeTurn) -> bool:
        pid = turn.metadata.get("process_pid")
        start_ticks = turn.metadata.get("process_start_ticks")
        if not isinstance(pid, int) or not isinstance(start_ticks, int):
            return False
        return active_chat_registry.process_identity(str(pid)) == (
            pid,
            start_ticks,
        )

    def _transcript_events(
        self,
        raw: Mapping[str, Any],
    ) -> tuple[list[NormalizedEvent], str | None]:
        """Normalize one transcript entry; report its assistant text."""
        # A compact boundary has no ``message``; it is read before that guard
        # so restart recovery records the compaction the stream would have.
        compaction = self._compaction(raw, "transcript.compact_boundary")
        if compaction:
            return compaction, None
        message = raw.get("message")
        if not isinstance(message, dict):
            return [], None
        if raw.get("type") == "user":
            return self._normalize(raw), None
        if raw.get("type") != "assistant":
            return [], None
        content = message.get("content")
        if not isinstance(content, list):
            return [], None
        events: list[NormalizedEvent] = []
        text: str | None = None
        usage = self._usage(raw)
        if usage and not raw.get("isSidechain"):
            events.append(
                usage_event(
                    usage,
                    "assistant.usage",
                    scope="request",
                    context_tokens=self._context_tokens(usage),
                )
            )
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and isinstance(
                block.get("text"), str
            ):
                text = block["text"]
                events.append(
                    NormalizedEvent(
                        "assistant.delta",
                        {"text": text},
                        "assistant.text",
                    )
                )
            elif block.get("type") == "tool_use":
                events.append(
                    NormalizedEvent(
                        "tool.started",
                        {"tool_ref": block.get("id"), "name": block.get("name")},
                        "assistant.tool_use",
                    )
                )
        return events, text

    def _final_reply(self, raw: Mapping[str, Any]) -> str | None:
        """The reply text when conversation entry ``raw`` ends a turn.

        Assistant text with no tool call after it. A synthetic API-error
        entry is assistant text too, and is not a reply; neither is a user
        entry (a prompt or input still unanswered, or a tool result).
        """
        if raw.get("type") != "assistant" or raw.get("isApiErrorMessage"):
            return None
        events, text = self._transcript_events(raw)
        if text is None or any(event.type == "tool.started" for event in events):
            return None
        return text

    @staticmethod
    def _input_ref(raw: Mapping[str, Any]) -> str | None:
        """The input uuid a transcript entry records, if any.

        A ``queued_command`` attachment names an input a request took mid
        turn (``source_uuid``); a ``user`` entry carries its own ``uuid``.
        """
        attachment = raw.get("attachment")
        if isinstance(attachment, dict) and attachment.get("type") == "queued_command":
            ref = attachment.get("source_uuid")
            return ref if isinstance(ref, str) else None
        if raw.get("type") == "user" and isinstance(raw.get("uuid"), str):
            return raw["uuid"]
        return None

    @classmethod
    def _past_inputs(
        cls, path: Path, offset: int, refs: set[str]
    ) -> tuple[int, set[str]]:
        """Where the last whole line recording one of ``refs`` ends, and
        which of ``refs`` whole lines from ``offset`` record.

        ``offset`` itself when no whole line from there records one.
        """
        if not refs:
            return offset, set()
        try:
            with path.open("rb") as stream:
                stream.seek(offset)
                data = stream.read()
        except OSError:
            return offset, set()
        position = boundary = offset
        found: set[str] = set()
        for line in data.split(b"\n")[:-1]:
            position += len(line) + 1
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            ref = cls._input_ref(raw) if isinstance(raw, dict) else None
            if ref in refs:
                boundary = position
                found.add(ref)
        return boundary, found

    def _drain_transcript(
        self,
        path: Path,
        offset: int,
        inputs: set[str] | None = None,
    ) -> tuple[
        int, list[NormalizedEvent | SteerTaken], Mapping[str, Any] | None
    ]:
        """Consume only whole lines, so a half-written entry is read next.

        An entry recording one of ``inputs`` (steered uuids not yet read)
        puts a ``SteerTaken`` in its place and leaves ``inputs``. Also
        returns the last conversation entry read (None if none was).
        """
        try:
            with path.open("rb") as stream:
                stream.seek(offset)
                data = stream.read()
        except FileNotFoundError:
            return offset, [], None
        except OSError as exc:
            raise AdapterError(
                "HARNESS_SESSION_INSPECTION_FAILED",
                f"cannot tail Claude session: {exc}",
                retryable=True,
            ) from exc
        end = data.rfind(b"\n")
        if end < 0:
            return offset, [], None
        events: list[NormalizedEvent | SteerTaken] = []
        last: Mapping[str, Any] | None = None
        for line in data[: end + 1].decode("utf-8", "replace").splitlines():
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(raw, dict):
                continue
            ref = self._input_ref(raw) if inputs else None
            if ref in (inputs or ()):
                # Read here: before anything the turn said after it.
                inputs.discard(ref)
                events.append(SteerTaken(ref))
            entry_events, _text = self._transcript_events(raw)
            if any(event.type == "context.compacted" for event in entry_events):
                # Readings from before this boundary are stale. On a replay
                # the boundary itself may already be recorded and be dropped
                # by the store; re-recording the older readings after it
                # would leave the meter on a pre-compaction figure.
                events = [
                    event
                    for event in events
                    if isinstance(event, SteerTaken) or event.type != "usage"
                ]
            events.extend(entry_events)
            if self._is_conversation_entry(raw):
                last = raw
        return offset + end + 1, events, last

    _LOCAL_COMMAND_OUTPUT = re.compile(
        r"<local-command-(stdout|stderr)>(.*?)</local-command-\1>", re.DOTALL
    )

    @classmethod
    def _transcript_refusal(cls, raw: Mapping[str, Any]) -> str | None:
        """Why a ``/compact`` run did not compact, as the transcript keeps it.

        2.1.322 stores the command's own output as a ``system`` entry with
        subtype ``local_command`` and the text in ``content``:
        ``<local-command-stderr>Error: No messages to compact</…>`` on an
        empty session, ``<local-command-stdout>Not enough messages to
        compact.</…>`` on one already compacted. (A compaction that happened
        writes "Compacted" as a ``user`` entry instead, after its boundary.)
        The stream's shapes are read too, for a build that stores those.
        """
        if raw.get("type") == "system" and raw.get("subtype") == "local_command":
            content = raw.get("content")
            if not isinstance(content, str):
                return None
            found = cls._LOCAL_COMMAND_OUTPUT.search(content)
            text = (found.group(2) if found else content).strip()
            if not text or text.startswith("Compacted"):
                return None
            return text.removeprefix("Error:").strip() or text
        return cls._compact_refusal(raw)

    def _compact_transcript_outcome(
        self,
        path: Path,
        offset: int,
    ) -> tuple[bool, str | None]:
        """(compacted, refusal) from what a ``/compact`` run appended.

        Only entries at or after ``offset`` are the run's own: a boundary or
        a reason left by an earlier run proves nothing about this one.
        """
        compacted = False
        refusal: str | None = None
        try:
            with path.open("rb") as stream:
                stream.seek(max(0, offset))
                data = stream.read()
        except FileNotFoundError:
            return False, None
        except OSError as exc:
            raise AdapterError(
                "HARNESS_SESSION_INSPECTION_FAILED",
                f"cannot read Claude session: {exc}",
                retryable=True,
            ) from exc
        for line in data.decode("utf-8", "replace").splitlines():
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(raw, dict):
                continue
            if self._compaction(raw, "transcript.compact_boundary"):
                compacted = True
            else:
                refusal = self._transcript_refusal(raw) or refusal
        return compacted, refusal

    def recovered_events(
        self,
        turn: NativeTurn,
        context: ConversationContext,
    ) -> list[NormalizedEvent]:
        """The compaction a recovered ``/compact`` run wrote, if it wrote one.

        A recovered run whose process is gone is reconciled, not streamed,
        so nothing has passed its boundary on. The marker is read from what
        the run appended; one already recorded from the pipe is dropped by
        the store (the boundary's ``uuid`` names it).
        """
        if not turn.metadata.get("compaction"):
            return []
        path, offset = self._run_transcript(turn, context)
        events: list[NormalizedEvent] = []
        try:
            with path.open("rb") as stream:
                stream.seek(offset)
                data = stream.read()
        except OSError:
            return []
        for line in data.decode("utf-8", "replace").splitlines():
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(raw, dict):
                events.extend(
                    self._compaction(raw, "transcript.compact_boundary")
                )
        return events

    def _run_transcript(
        self,
        turn: NativeTurn,
        context: ConversationContext,
    ) -> tuple[Path, int]:
        """The session file of a turn and where the turn's entries begin."""
        recorded = turn.metadata.get("transcript_path")
        path = (
            Path(str(recorded))
            if recorded
            else self._session_path(turn.session_ref, context.checked_worktree(), merged_env(self.manifest, context))
        )
        offset = turn.metadata.get("transcript_offset")
        return path, offset if isinstance(offset, int) and offset > 0 else 0

    def attach(self, turn: NativeTurn) -> Iterator[NormalizedEvent | SteerTaken]:
        """Re-observe a live turn through the session file it keeps writing.

        ``attach_steers`` (uuid -> read already recorded) are the inputs
        steered into the turn. One not yet recorded as read is reported
        where its entry stands. Everything before the entry of one already
        recorded was stored before that record, so it is not replayed under
        it: this attach reads on from there. ``transcript_offset`` stays
        the run's start, for its evidence.
        """
        transcript = turn.metadata.get("transcript_path")
        if not transcript or not self._identity_alive(turn):
            raise AdapterError(
                "HARNESS_ATTACH_UNSUPPORTED",
                "Claude attach needs a transcript path and a live process",
            )
        path = Path(str(transcript))
        offset = int(turn.metadata.get("transcript_offset") or 0)
        run_offset = offset
        steers = turn.metadata.get("attach_steers")
        steers = steers if isinstance(steers, Mapping) else {}
        unread = {str(ref) for ref, read in steers.items() if not read}
        # Inputs whose read is already stored. Nothing is read on until the
        # entry of every one of them is whole: the last one's end is where
        # what was stored before those reads stops.
        durable = {str(ref) for ref, read in steers.items() if read}
        yield NormalizedEvent(
            "session.started",
            {
                "session_ref": turn.session_ref,
                "resumed": True,
                "attached": True,
            },
            "transcript-attach",
        )
        yield NormalizedEvent("run.started", {"status": "running"}, "transcript-attach")
        # The reply of the slice's last conversation entry: an earlier reply
        # followed by an unanswered input or a tool call answers nothing.
        last_text: str | None = None
        while True:
            # Liveness is read first so the final drain always follows exit.
            alive = self._identity_alive(turn)
            if durable:
                boundary, found = self._past_inputs(path, run_offset, durable)
                if found == durable:
                    offset, durable = boundary, set()
            if not durable:
                offset, events, entry = self._drain_transcript(
                    path, offset, unread
                )
                yield from events
                if entry is not None:
                    last_text = self._final_reply(entry)
            if not alive:
                break
            self.sleep(self.attach_poll_seconds)
        # ``transcript_offset`` stays where the run began: settlement and
        # reconcile read the run's whole slice, not this attach's cursor.
        # The identity check is the attach lane's process.wait(): the broker
        # clears the run's process identity on this evidence exactly as it
        # does on a returncode, so the reaper never has to record the exit.
        turn.metadata["process_exited"] = True
        if durable:
            # A read is stored but its entry never became whole: nothing in
            # the slice can be placed after it, and no reply is proven.
            yield NormalizedEvent(
                "run.failed",
                {
                    "error": "HARNESS_TRANSCRIPT_INCOMPLETE",
                    "detail": "Claude exited before its transcript recorded "
                    "an input whose read is already stored",
                },
                "process.exit",
            )
            return
        if turn.metadata.get("compaction"):
            # A ``/compact`` run writes no reply. What it did is in what it
            # appended: a boundary (already passed on above), or its reason.
            compacted, refusal = self._compact_transcript_outcome(
                path, run_offset
            )
            if refusal and not compacted:
                yield NormalizedEvent(
                    "run.failed",
                    {
                        "status": "failed",
                        "error": "HARNESS_COMPACT_REFUSED",
                        "detail": refusal,
                    },
                    "process.exit",
                )
                return
            yield NormalizedEvent(
                "run.completed", {"status": "completed"}, "process.exit"
            )
            return
        if last_text is None:
            yield NormalizedEvent(
                "run.failed",
                {
                    "error": "HARNESS_EXITED_WITHOUT_REPLY",
                    "detail": "Claude exited without writing a reply",
                },
                "process.exit",
            )
            return
        yield NormalizedEvent(
            "run.completed",
            {"status": "completed", "result": last_text},
            "process.exit",
        )

    def interrupt(self, turn: NativeTurn) -> InterruptResult:
        channel = self._channel(turn)
        if channel is not None:
            # Stop is never a steer: nothing more is written into the turn.
            # Input it accepted but did not read yet ends with the process.
            with channel.lock:
                channel.interrupted = True
        process = turn.opaque
        if process is None:
            # An attached turn has no pipe; its recorded group is the handle.
            group = turn.metadata.get("process_group_id")
            if not isinstance(group, int) or not self._identity_alive(turn):
                return InterruptResult(False, "Claude process is not running")
            self.signal_group(group, signal.SIGINT)
            return InterruptResult(True)
        if process.poll() is not None:
            return InterruptResult(False, "Claude process is not running")
        signal_owned_process(process, signal.SIGINT)
        return InterruptResult(True)

    def _session_path(self, session_ref: str, worktree: Path, env: Mapping[str, str] | None = None) -> Path:
        # Inspect the same effective home the native process received. A
        # transcript path guessed from the broker's home is unreliable when
        # the per-launch environment overrides it.
        env = os.environ if env is None else env
        home = Path(env.get("HOME") or Path.home())
        if self.config_dir is not None:
            root = self.config_dir
        else:
            configured = env.get("CLAUDE_CONFIG_DIR") or str(home / ".claude")
            if configured == "~":
                root = home
            elif configured.startswith("~/"):
                root = home / configured[2:]
            else:
                root = Path(configured)
            if not root.is_absolute():
                root = worktree / root
        # Claude maps the absolute cwd to a project directory by replacing
        # every non-alphanumeric character independently. In particular,
        # ``/.sc-worktrees`` becomes ``--sc-worktrees``; replacing separators
        # alone points at a plausible but nonexistent ``-.sc-worktrees`` path
        # and makes every exact resume look like a lost session.
        project = re.sub(r"[^A-Za-z0-9]", "-", str(worktree))
        return root / "projects" / project / f"{session_ref}.jsonl"

    @staticmethod
    def _is_conversation_entry(raw: Mapping[str, Any]) -> bool:
        """Whether a transcript entry is a user or assistant message.

        Claude appends bookkeeping entries after a turn's reply (2.1.322:
        ``last-prompt``, ``mode``, ``cost-state``; also attachments and
        request records). The test is positive, so an entry type this code
        has never seen is bookkeeping too and cannot hide the reply.
        """
        return raw.get("type") in ("user", "assistant") and isinstance(
            raw.get("message"), dict
        )

    def inspect(
        self,
        session_ref: str,
        context: ConversationContext,
    ) -> SessionInspection:
        return self._inspect_since(session_ref, context, 0)

    def _inspect_since(
        self,
        session_ref: str,
        context: ConversationContext,
        since: int,
    ) -> SessionInspection:
        """Inspect a session, reading its final state from byte ``since`` on.

        The whole file is still checked for session and worktree identity.
        Only an entry that starts at or after ``since`` can be the final
        conversation entry, so a reply written before a run's launch cannot
        stand in for that run's own reply.
        """
        worktree = context.checked_worktree()
        path = self._session_path(session_ref, worktree, merged_env(self.manifest, context))
        if not path.is_file():
            return SessionInspection(session_ref, False, "missing")
        last: Mapping[str, Any] | None = None
        seen_session = False
        position = 0
        try:
            with path.open("rb") as stream:
                for data in stream:
                    start = position
                    position += len(data)
                    line = data.decode("utf-8", "replace")
                    try:
                        raw = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(raw, dict):
                        continue
                    native_session = self._session_from(raw)
                    if native_session:
                        ensure_exact_session(session_ref, native_session)
                        seen_session = True
                    stored_cwd = raw.get("cwd")
                    if stored_cwd is not None and not Path(
                        str(stored_cwd)
                    ).resolve().is_relative_to(worktree):
                        raise AdapterError(
                            "HARNESS_WORKTREE_MISMATCH",
                            "Claude session belongs to a different worktree",
                        )
                    if start >= since and self._is_conversation_entry(raw):
                        last = raw
        except OSError as exc:
            raise AdapterError(
                "HARNESS_SESSION_INSPECTION_FAILED",
                f"cannot inspect Claude session: {exc}",
                retryable=True,
            ) from exc
        # A Claude session file never contains a ``result`` entry; the reply
        # that ends a turn is the last assistant text block with no tool call
        # after it. ``last`` is the last conversation entry, not the last
        # line: 2.1.322 writes bookkeeping after the reply. A synthetic
        # API-error entry is assistant text too, and is not a reply.
        terminal: str | None = None
        if last is not None and self._final_reply(last) is not None:
            terminal = "run.completed"
        return SessionInspection(
            session_ref,
            seen_session or path.is_file(),
            "idle" if terminal else "unknown",
            worktree,
            {
                "path": str(path),
                "terminal": terminal,
                "mtime_ns": path.stat().st_mtime_ns,
            },
        )

    def reconcile(
        self,
        turn: NativeTurn,
        context: ConversationContext,
    ) -> ReconcileResult:
        channel = self._channel(turn)
        if channel is not None:
            # Nobody reads this turn's stream any more: end its input so the
            # process finishes what it accepted and exits rather than wait.
            with channel.lock:
                channel.close()
        terminal = turn.metadata.get("terminal")
        # A success read from a stream that broke off, with input sent and
        # never answered, may be stale: decided only once the process exits.
        stale = bool(
            channel is not None
            and terminal == "run.completed"
            and not channel.stdout_ended
            and channel.unaccounted()
        )
        if terminal in TERMINAL_EVENTS and not stale:
            outcome = terminal_outcome(terminal)
            return ReconcileResult(
                outcome,
                True,
                f"terminal {terminal} was observed on Claude stdout",
                (
                    turn.metadata.get("interrupt_evidence")
                    if outcome == "cancelled"
                    else None
                ),
            )
        process = turn.opaque
        if process is not None and process.poll() is None:
            return ReconcileResult(
                "running",
                True,
                "Claude process is still running",
            )
        if (turn.metadata.get("result_voided") or stale) and process is not None:
            # Input started after the turn's result, or sent and unaccounted
            # for when the stream broke off, and the process exited with no
            # later result. The transcript's last reply may be the earlier
            # one, so it proves nothing.
            detail = (
                f"Claude exited ({process.poll()}) with no result for input "
                "sent after or beside its earlier result"
            )
            if channel is not None and channel.interrupted:
                return ReconcileResult("cancelled", True, detail, "operator")
            return ReconcileResult("failed", True, detail)
        if turn.metadata.get("compaction"):
            # A ``/compact`` run writes no reply, so the reply test below
            # cannot settle it: its boundary or its reason does.
            path, since = self._run_transcript(turn, context)
            compacted, refusal = self._compact_transcript_outcome(path, since)
            if compacted:
                return ReconcileResult(
                    "succeeded",
                    True,
                    "Claude transcript contains this run's compact boundary",
                )
            if refusal:
                return ReconcileResult("failed", True, refusal)
            return ReconcileResult(
                "unknown",
                False,
                "Claude /compact run left neither a compact boundary nor a "
                "reason in its transcript",
            )
        # Only what this run appended can prove it completed: after a broker
        # restart the previous turn's reply is still the file's last message
        # if the process died before writing anything.
        offset = turn.metadata.get("transcript_offset")
        since = offset if isinstance(offset, int) and offset > 0 else 0
        found: set[str] = set()
        steers = turn.metadata.get("attach_steers")
        durable = (
            {str(ref) for ref, read in steers.items() if read}
            if isinstance(steers, Mapping)
            else set()
        )
        if durable:
            # Inputs whose read is already stored: a reply before the entry
            # of any of them answers none, and one missing or split leaves
            # the turn unproven. Only a reply after the last one counts.
            path = self._session_path(turn.session_ref, context.checked_worktree(), merged_env(self.manifest, context))
            since, found = self._past_inputs(path, since, durable)
        inspection = self._inspect_since(turn.session_ref, context, since)
        transcript_terminal = inspection.metadata.get("terminal")
        if durable and (
            found != durable or transcript_terminal not in TERMINAL_EVENTS
        ):
            if self._identity_alive(turn):
                return ReconcileResult(
                    "running",
                    True,
                    "Claude process is still running",
                )
            return ReconcileResult(
                "failed",
                True,
                "Claude exited with no whole transcript entry for an input "
                "it read, or no reply after it",
            )
        if transcript_terminal in TERMINAL_EVENTS:
            outcome = terminal_outcome(str(transcript_terminal))
            return ReconcileResult(
                outcome,
                True,
                "Claude transcript contains a terminal result",
                "native" if outcome == "cancelled" else None,
            )
        return ReconcileResult(
            "unknown",
            False,
            "Claude process ended without a terminal stream or transcript result",
        )
