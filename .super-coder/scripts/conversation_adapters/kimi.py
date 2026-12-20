#!/usr/bin/env python3
"""Kimi process-per-turn conversation adapter."""
from __future__ import annotations

import errno
import json
import os
import queue
import re
import signal
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, closing
from dataclasses import dataclass, field as dataclass_field
from pathlib import Path
from typing import Any

import route_transport
import toml_compat

from .base import (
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
    SubprocessRunner,
    cleanup_owned_process,
    command_version,
    compaction_event,
    ensure_nonempty_message,
    load_manifest,
    merged_env,
    signal_owned_process,
    terminal_outcome,
    token_count,
    usage_event,
)

SESSION_REF = re.compile(r"^session_[0-9a-fA-F-]{36}$")
RUN_REF = re.compile(r"^kimi-(\d+)-(\d+)$")
USAGE_KEYS = {
    "inputOther": "input_tokens",
    "output": "output_tokens",
    "inputCacheRead": "cache_read_tokens",
    "inputCacheCreation": "cache_write_tokens",
}
# The input side of one model request: what the model re-read, which is the
# size of the chat's context at that request (Feature #95, spec #275).
CONTEXT_KEYS = ("inputOther", "inputCacheRead", "inputCacheCreation")
STDERR_LIMIT = 16384
POLL_INTERVAL = 0.01
COMPLETION_POLL_INTERVAL = 0.05
COMPLETION_DRAIN_SECONDS = 0.1

# Manual compaction (spec #275 gate, AC9a). Kimi Code 2.5.3 runs ``/compact``
# only as a command of its ACP server: as the prompt of a resumed ``kimi -p``
# run it reaches the model as plain text. Over ACP, ``session/prompt`` with
# ``/compact`` answers at once and compacts in the background, so the
# connection is held open until the main wire records the compaction's end;
# closing it earlier cancels the compaction (``full_compaction.cancel``).
COMPACT_PROMPT = "/compact"
COMPACT_BEGIN = "full_compaction.begin"
COMPACT_APPLY = "context.apply_compaction"
COMPACT_COMPLETE = "full_compaction.complete"
COMPACT_CANCEL = "full_compaction.cancel"
COMPACT_SOURCES = {"manual": "manual", "auto": "auto"}
ACP_PROTOCOL_VERSION = 1
ACP_REQUEST_TIMEOUT = 60.0
COMPACTION_TIMEOUT = 900.0
# The first ACP ``session/load`` of a session appends a project-context
# injection to the context a moment after it answers. A compaction that
# begins before it lands is cancelled by Kimi when it does (seen live on
# 2.5.3), so ``/compact`` waits until the main wire has been quiet this long.
ACP_SETTLE_SECONDS = 1.0
ACP_SETTLE_LIMIT_SECONDS = 10.0


class KimiAcpClient:
    """A minimal JSON-RPC client for ``kimi acp`` over stdio.

    Only what a manual compaction needs: requests with responses, the
    agent's message text (the reason a compaction did not start), and a
    refusal of every agent-to-client request, since a compaction asks for
    no permission and no file access.
    """

    def __init__(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        timeout: float = ACP_REQUEST_TIMEOUT,
    ) -> None:
        self.timeout = timeout
        self.process = subprocess.Popen(
            argv,
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        self.process.__dict__["_sc_conversation_process_group"] = self.process.pid
        self.stderr: list[str] = []
        self.process.__dict__["_sc_conversation_stderr"] = self.stderr
        self.agent_text: list[str] = []
        self._write_lock = threading.Lock()
        self._pending: dict[int, queue.Queue[Any]] = {}
        self._pending_lock = threading.Lock()
        self._next_id = 1
        threading.Thread(
            target=self._drain_stderr, name="kimi-acp-stderr", daemon=True
        ).start()
        threading.Thread(
            target=self._read_loop, name="kimi-acp-reader", daemon=True
        ).start()

    def _drain_stderr(self) -> None:
        stderr = self.process.stderr
        if stderr is None:
            return
        remaining = STDERR_LIMIT
        for line in stderr:
            if remaining <= 0:
                continue
            chunk = line[:remaining]
            self.stderr.append(chunk)
            remaining -= len(chunk)

    def _write(self, message: Mapping[str, Any]) -> None:
        stdin = self.process.stdin
        if stdin is None or stdin.closed:
            raise AdapterError(
                "HARNESS_UNAVAILABLE", "Kimi ACP stdin is closed", retryable=True
            )
        encoded = json.dumps(
            {"jsonrpc": "2.0", **message}, separators=(",", ":")
        )
        with self._write_lock:
            try:
                stdin.write(encoded + "\n")
                stdin.flush()
            except (OSError, ValueError) as exc:
                raise AdapterError(
                    "HARNESS_UNAVAILABLE",
                    f"Kimi ACP write failed: {exc}",
                    retryable=True,
                ) from exc

    def _read_loop(self) -> None:
        stdout = self.process.stdout
        if stdout is not None:
            for line in stdout:
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(message, dict):
                    self._dispatch(message)
        closed = AdapterError(
            "HARNESS_UNAVAILABLE", "Kimi ACP stream closed", retryable=True
        )
        with self._pending_lock:
            waiters = list(self._pending.values())
        for waiter in waiters:
            waiter.put(closed)

    def _dispatch(self, message: Mapping[str, Any]) -> None:
        request_id = message.get("id")
        method = message.get("method")
        if request_id is not None and method is None:
            with self._pending_lock:
                waiter = self._pending.get(request_id)
            if waiter is not None:
                waiter.put(message)
            return
        if request_id is not None:
            # An agent-to-client request. A compaction needs none of them.
            reply: dict[str, Any] = {
                "id": request_id,
                "error": {"code": -32601, "message": "not supported"},
            }
            if method == "session/request_permission":
                reply = {
                    "id": request_id,
                    "result": {"outcome": {"outcome": "cancelled"}},
                }
            try:
                self._write(reply)
            except AdapterError:
                pass
            return
        if method == "session/update":
            update = (message.get("params") or {}).get("update") or {}
            content = update.get("content") if isinstance(update, dict) else None
            if (
                isinstance(update, dict)
                and update.get("sessionUpdate") == "agent_message_chunk"
                and isinstance(content, dict)
                and isinstance(content.get("text"), str)
            ):
                self.agent_text.append(content["text"])

    def request(
        self,
        method: str,
        params: Mapping[str, Any],
        timeout: float | None = None,
    ) -> Any:
        with self._pending_lock:
            request_id = self._next_id
            self._next_id += 1
            waiter: queue.Queue[Any] = queue.Queue(maxsize=1)
            self._pending[request_id] = waiter
        try:
            self._write({"id": request_id, "method": method, "params": params})
            try:
                response = waiter.get(
                    timeout=self.timeout if timeout is None else timeout
                )
            except queue.Empty as exc:
                raise AdapterError(
                    "HARNESS_TIMEOUT",
                    f"Kimi ACP request timed out: {method}",
                    retryable=True,
                ) from exc
            if isinstance(response, AdapterError):
                raise response
            if "error" in response:
                raise AdapterError(
                    "HARNESS_PROTOCOL_ERROR",
                    f"Kimi ACP {method} failed: {response['error']}",
                )
            return response.get("result")
        finally:
            with self._pending_lock:
                self._pending.pop(request_id, None)

    def close(self, timeout: float = 5.0) -> None:
        """End the connection: stdin first, so the server exits on its own."""
        stdin = self.process.stdin
        if stdin is not None and not stdin.closed:
            try:
                stdin.close()
            except OSError:
                pass
        try:
            self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            pass
        if self.process.poll() is None:
            cleanup_owned_process(self.process, 1.0)


AcpFactory = Callable[..., Any]


class _SessionSnapshot:
    """Exact path membership, with bounded memory for large stores.

    Keep small stores in memory. Spill only path names to a private database
    on the session store's volume, avoiding the launch's possibly RAM-backed
    TMPDIR. Both the pre-launch snapshot and unresolved candidates use
    per-start membership, released with the same cleanup stack.
    """

    MEMORY_PATHS = 2048
    BUCKET_CACHE_PATHS = 1024

    def __init__(self, root: Path, stack: ExitStack) -> None:
        self.root = root
        self.stack = stack
        self.paths: set[tuple[str, str]] = set()
        self.db: sqlite3.Connection | None = None
        self.cached_parent: str | None = None
        self.cached_names: set[bytes] | None = None

    def add(self, parent: str, name: str) -> None:
        if self.db is None:
            self.paths.add((parent, name))
            if len(self.paths) <= self.MEMORY_PATHS:
                return
            try:
                scratch = self.stack.enter_context(tempfile.TemporaryDirectory(
                    prefix=".sc-kimi-discovery-", dir=self.root.parent,
                ))
            except OSError as exc:
                if not isinstance(exc, PermissionError) and exc.errno != errno.EROFS:
                    raise
                # The sessions directory can be writable even if its parent
                # is read-only. Keep the index outside the wd_* namespace.
                scratch = self.stack.enter_context(tempfile.TemporaryDirectory(
                    prefix=".sc-kimi-discovery-", dir=self.root,
                ))
            self.db = sqlite3.connect(Path(scratch) / "paths.sqlite")
            self.stack.callback(self.db.close)
            self.db.execute("PRAGMA cache_size = -1024")
            self.db.execute("PRAGMA journal_mode = OFF")
            self.db.execute("CREATE TABLE existing (parent BLOB, name BLOB, "
                            "PRIMARY KEY (parent, name)) WITHOUT ROWID")
            self.db.executemany("INSERT INTO existing VALUES (?, ?)", (
                (os.fsencode(p), os.fsencode(n)) for p, n in self.paths
            ))
            self.paths.clear()
            return
        self.db.execute("INSERT OR IGNORE INTO existing VALUES (?, ?)",
                        (os.fsencode(parent), os.fsencode(name)))
        if parent == self.cached_parent:
            self.cached_parent = None
            self.cached_names = None

    def discard(self, parent: str, name: str) -> None:
        if self.db is None:
            self.paths.discard((parent, name))
            return
        self.db.execute("DELETE FROM existing WHERE parent = ? AND name = ?",
                        (os.fsencode(parent), os.fsencode(name)))
        if parent == self.cached_parent:
            self.cached_parent = None
            self.cached_names = None

    def has_paths(self) -> bool:
        if self.db is None:
            return bool(self.paths)
        return self.db.execute("SELECT 1 FROM existing LIMIT 1").fetchone() is not None

    def contains(self, parent: str, name: str) -> bool:
        if self.db is None:
            return (parent, name) in self.paths
        # A normal bucket needs one lookup, even when it contains many old
        # sessions. Very large buckets fall back to indexed membership tests.
        if parent != self.cached_parent:
            rows = self.db.execute(
                "SELECT name FROM existing WHERE parent = ? LIMIT ?",
                (os.fsencode(parent), self.BUCKET_CACHE_PATHS + 1),
            ).fetchall()
            self.cached_parent = parent
            self.cached_names = (
                {row[0] for row in rows}
                if len(rows) <= self.BUCKET_CACHE_PATHS else None
            )
        if self.cached_names is not None:
            return os.fsencode(name) in self.cached_names
        return self.db.execute(
            "SELECT 1 FROM existing WHERE parent = ? AND name = ?",
            (os.fsencode(parent), os.fsencode(name)),
        ).fetchone() is not None


@dataclass
class _RunEvidence:
    end_turn_step: bool = False
    completed: bool = False
    cancelled: bool = False
    compaction_outcome: str | None = None
    usage: dict[str, int | float] = dataclass_field(default_factory=dict)
    last_usage_time: int | None = None
    events: list[NormalizedEvent] = dataclass_field(default_factory=list)
    event_error: Exception | None = None
    usage_error: Exception | None = None

    def output_events(self) -> list[NormalizedEvent]:
        if self.event_error is not None:
            raise self.event_error
        return self.events

    def total_usage(self) -> dict[str, int | float]:
        if self.usage_error is not None:
            raise self.usage_error
        return self.usage


class KimiAdapter(ConversationAdapter):
    harness = "kimi"
    # Gate passed live on Kimi Code 2.5.3 (spec #275 AC9a): ``/compact`` over
    # ACP ``session/prompt`` writes ``context.apply_compaction`` and this
    # adapter ends the run cleanly. ``/compact`` as a ``kimi -p`` prompt does
    # not compact. Kimi takes no token-count trigger at launch (its own
    # threshold is a ratio in the user's config), so the engine compacts it
    # between turns instead: ``compact_window_native`` stays False.
    manual_compaction = True

    def __init__(
        self,
        *,
        runner: ProcessRunner | None = None,
        manifest: Mapping[str, Any] | None = None,
        sessions_root: Path | None = None,
        identity_timeout: float = 5.0,
        acp_factory: AcpFactory | None = None,
        compaction_timeout: float = COMPACTION_TIMEOUT,
        acp_settle_seconds: float = ACP_SETTLE_SECONDS,
    ) -> None:
        super().__init__(manifest or load_manifest(self.harness))
        if identity_timeout <= 0:
            raise ValueError("identity_timeout must be positive")
        if compaction_timeout <= 0:
            raise ValueError("compaction_timeout must be positive")
        self.runner = runner or SubprocessRunner(start_new_session=True)
        self.sessions_root = sessions_root
        self.identity_timeout = identity_timeout
        self.acp_factory = acp_factory or KimiAcpClient
        self.compaction_timeout = compaction_timeout
        self.acp_settle_seconds = max(0.0, acp_settle_seconds)
        self._acp: Any = None

    def probe(self) -> ProbeResult:
        launch = self.manifest["headless"]["launch"][0]
        return self._probe_result(command_version([launch, "--version"]))

    @staticmethod
    def _validate_session_ref(session_ref: str) -> str:
        if not isinstance(session_ref, str) or not SESSION_REF.fullmatch(
            session_ref
        ):
            raise AdapterError(
                "HARNESS_SESSION_LOST",
                f"Kimi session ref is malformed: {session_ref}",
            )
        return session_ref

    def _environment(
        self,
        context: ConversationContext,
    ) -> tuple[dict[str, str], Path]:
        try:
            projection = route_transport.context_projection(context, self.harness)
        except route_transport.route_bindings.RouteResolutionError as exc:
            raise AdapterError(
                getattr(exc, "code", "HARNESS_ROUTE_INVALID"), str(exc)
            ) from exc
        effort_value = projection.effort if projection is not None else context.effort
        env = merged_env(self.manifest, context)
        effort_env = self.manifest["headless"].get("effort", {}).get("env")
        if effort_env:
            # Clear inherited overrides when the binding selects Model default.
            if (
                effort_value
                and effort_value != route_transport.route_bindings.DEFAULT_EFFORT
            ):
                env[effort_env] = effort_value
            else:
                env.pop(effort_env, None)
        if self.sessions_root is not None:
            root = self.sessions_root
        else:
            configured = env.get("KIMI_CODE_HOME", "").strip()
            if not configured:
                env.pop("KIMI_CODE_HOME", None)
            merged_home = env.get("HOME", "").strip()
            home = Path(merged_home) if merged_home else Path.home()
            if configured == "~":
                data_root = home
            elif configured.startswith("~/"):
                data_root = home / configured[2:]
            elif configured:
                data_root = Path(configured)
                if not data_root.is_absolute():
                    data_root = context.worktree / data_root
            else:
                data_root = home / ".kimi-code"
            root = data_root / "sessions"
        return env, root.expanduser().resolve()

    def _command(
        self,
        context: ConversationContext,
        message: str,
        session_ref: str | None,
    ) -> list[str]:
        try:
            projection = route_transport.context_projection(context, self.harness)
        except route_transport.route_bindings.RouteResolutionError as exc:
            raise AdapterError(
                getattr(exc, "code", "HARNESS_ROUTE_INVALID"), str(exc)
            ) from exc
        model = projection.model if projection is not None else context.model
        hcfg = self.manifest["headless"]
        command = list(hcfg["launch"])
        command.extend([hcfg.get("prompt_flag", "-p"), message])
        command.extend(self.manifest["conversation"]["start"]["stream_flags"])
        if session_ref is not None:
            resume_flag = self.manifest["conversation"]["resume"][
                "session_flag"
            ]
            command.extend([resume_flag, session_ref])
        if model:
            model_flag = hcfg.get("model_flag")
            if not model_flag:
                raise AdapterError(
                    "HARNESS_MODEL_ROUTE_INVALID",
                    "Kimi adapter cannot apply a model",
                )
            command.extend([model_flag, model])
        return command

    @staticmethod
    def _directory_entries(
        root: str, prefix: str, *, allow_missing: bool = False,
    ) -> Iterator[os.DirEntry[str]]:
        try:
            scan = os.scandir(root)
        except FileNotFoundError:
            if allow_missing:
                # A first launch may have no sessions root. An interrupted
                # scan of a root that exists is still an incomplete scan.
                try:
                    os.stat(root)
                except FileNotFoundError:
                    return
            raise
        with scan as entries:
            for entry in entries:
                if not entry.name.startswith(prefix):
                    continue
                # The ordinary directory fast path uses dirent type data.
                # is_dir() can suppress ENOENT for an entry that vanished or
                # a symlink whose target is unavailable. Explicitly stat
                # these entries so they cannot silently disappear from a
                # supposedly complete enumeration.
                if entry.is_dir(follow_symlinks=False) or stat.S_ISDIR(entry.stat().st_mode):
                    yield entry

    @classmethod
    def _session_dirs(cls, root: Path) -> Iterator[tuple[str, str]]:
        # The workspace slug is only a hint. Legacy and aliased buckets can
        # contain sessions for the same cwd. Enumerate every bucket on each
        # pass: directory timestamps alone cannot prove membership unchanged.
        canonical_root = os.path.realpath(root, strict=os.path.ALLOW_MISSING)
        with closing(cls._directory_entries(canonical_root, "wd_", allow_missing=True)) as buckets:
            for bucket in buckets:
                parent = (os.path.realpath(bucket.path, strict=True) if bucket.is_symlink()
                          else bucket.path)
                with closing(cls._directory_entries(parent, "session_")) as entries:
                    for entry in entries:
                        if entry.is_symlink():
                            yield os.path.split(os.path.realpath(entry.path, strict=True))
                        else:
                            yield parent, entry.name

    @staticmethod
    def _state_worktree(session_dir: Path) -> Path:
        state_path = session_dir / "state.json"
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError) as exc:
            raise AdapterError(
                "HARNESS_SESSION_INSPECTION_FAILED",
                f"cannot read Kimi session state: {state_path}",
                retryable=True,
            ) from exc
        if not isinstance(state, dict):
            raise AdapterError(
                "HARNESS_SESSION_INSPECTION_FAILED",
                f"Kimi session state has no workDir or cwd: {state_path}",
            )
        stored_paths: dict[str, Path] = {}
        for field in ("workDir", "cwd"):
            if field not in state:
                continue
            stored = state[field]
            if not isinstance(stored, str) or not stored:
                raise AdapterError(
                    "HARNESS_SESSION_INSPECTION_FAILED",
                    f"Kimi session {field} is invalid: {state_path}",
                )
            stored_path = Path(stored)
            if not stored_path.is_absolute():
                raise AdapterError(
                    "HARNESS_SESSION_INSPECTION_FAILED",
                    f"Kimi session {field} is not absolute: {state_path}",
                )
            try:
                stored_paths[field] = stored_path.resolve()
            except (OSError, RuntimeError, ValueError) as exc:
                raise AdapterError(
                    "HARNESS_SESSION_INSPECTION_FAILED",
                    f"cannot resolve Kimi session {field}: {state_path}",
                    retryable=True,
                ) from exc
        if not stored_paths:
            raise AdapterError(
                "HARNESS_SESSION_INSPECTION_FAILED",
                f"Kimi session state has no workDir or cwd: {state_path}",
            )
        resolved = set(stored_paths.values())
        if len(resolved) != 1:
            raise AdapterError(
                "HARNESS_SESSION_INSPECTION_FAILED",
                f"Kimi session workDir and cwd conflict: {state_path}",
            )
        return next(iter(resolved))

    @staticmethod
    def _wire_path(session_dir: Path) -> Path:
        return session_dir / "agents" / "main" / "wire.jsonl"

    @staticmethod
    def _iter_wire_records(
        wire: Path,
        *,
        start_offset: int = 0,
        skip_partial_start: bool = False,
        require_complete: bool = False,
    ) -> Iterator[tuple[int, Mapping[str, Any]]]:
        try:
            with wire.open("rb") as stream:
                stream.seek(start_offset)
                if skip_partial_start and start_offset:
                    stream.seek(start_offset - 1)
                    preceding = stream.read(1)
                    stream.seek(start_offset)
                    if preceding != b"\n":
                        # The preceding record began before the boundary.
                        # Discard its suffix in bounded chunks even if it is
                        # a large tool result or only partially written.
                        while True:
                            suffix = stream.readline(65536)
                            if suffix.endswith(b"\n"):
                                break
                            if len(suffix) < 65536:
                                return
                while True:
                    offset = stream.tell()
                    line = stream.readline()
                    if not line:
                        break
                    if not line.endswith(b"\n"):
                        if require_complete:
                            raise AdapterError(
                                "HARNESS_SESSION_DISCOVERY_FAILED",
                                f"Kimi main wire has a partial record: {wire}",
                                retryable=True,
                            )
                        break
                    try:
                        raw = json.loads(line)
                    except (ValueError, RecursionError) as exc:
                        if require_complete:
                            raise AdapterError(
                                "HARNESS_SESSION_DISCOVERY_FAILED",
                                f"Kimi main wire has a malformed record: {wire}",
                                retryable=True,
                            ) from exc
                        if isinstance(exc, (UnicodeDecodeError, json.JSONDecodeError)):
                            continue
                        raise
                    del line
                    if require_complete and (
                        not isinstance(raw, dict)
                        or not isinstance(raw.get("type"), str)
                        or not raw["type"]
                    ):
                        raise AdapterError(
                            "HARNESS_SESSION_DISCOVERY_FAILED",
                            f"Kimi main wire has a malformed record: {wire}",
                            retryable=True,
                        )
                    if isinstance(raw, dict):
                        yield offset, raw
                    del raw
        except OSError as exc:
            raise AdapterError(
                "HARNESS_SESSION_INSPECTION_FAILED",
                f"cannot read Kimi main wire: {wire}",
                retryable=True,
            ) from exc

    @staticmethod
    def _prompt_text(
        raw: Mapping[str, Any], *, require_complete: bool = False,
    ) -> str | None:
        prompt_input = raw.get("input")
        if not isinstance(prompt_input, list):
            return None
        if require_complete and any(
            not isinstance(part, dict)
            or not isinstance(part.get("type"), str)
            or not part["type"]
            or (part["type"] == "text" and not isinstance(part.get("text"), str))
            for part in prompt_input
        ):
            return None
        parts = [
            part.get("text")
            for part in prompt_input
            if isinstance(part, dict)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
        ]
        prompt = "".join(parts) if parts else None
        if require_complete and (prompt is None or not prompt.strip()):
            return None
        return prompt

    @classmethod
    def _prompt_markers(
        cls, wire: Path, *, start_offset: int,
    ) -> set[tuple[int, int]]:
        markers: set[tuple[int, int]] = set()
        for offset, raw in cls._iter_wire_records(
            wire, start_offset=start_offset, skip_partial_start=True,
        ):
            # Include concurrent appends before spawn, ignoring the tail of
            # any record that began before the resume boundary.
            if raw.get("type") != "turn.prompt":
                continue
            prompt_time = raw.get("time")
            if isinstance(prompt_time, int) and not isinstance(
                prompt_time, bool
            ):
                markers.add((prompt_time, offset))
        return markers

    @classmethod
    def _matching_prompts(
        cls,
        wire: Path,
        message: str,
        *,
        start_offset: int,
        known_markers: set[tuple[int, int]],
        require_complete: bool = False,
    ) -> list[tuple[int, int]]:
        matches: list[tuple[int, int]] = []
        saw_prompt = False
        with closing(cls._iter_wire_records(
            wire, start_offset=start_offset, require_complete=require_complete,
        )) as records:
            for offset, raw in records:
                if raw.get("type") != "turn.prompt":
                    continue
                prompt_time = raw.get("time")
                prompt_text = cls._prompt_text(raw, require_complete=require_complete)
                if (
                    not isinstance(prompt_time, int)
                    or isinstance(prompt_time, bool)
                    or prompt_text is None
                    or (require_complete and prompt_time < 0)
                ):
                    raise AdapterError(
                        "HARNESS_SESSION_DISCOVERY_FAILED",
                        "Kimi emitted a malformed turn.prompt marker",
                    )
                saw_prompt = True
                marker = (prompt_time, offset)
                # Two matches already establish ambiguity. Continue validating
                # the wire, including any malformed prompt later in it.
                if (
                    len(matches) < 2
                    and marker not in known_markers
                    and prompt_text == message
                ):
                    matches.append(marker)
        if require_complete and not saw_prompt:
            raise AdapterError(
                "HARNESS_SESSION_DISCOVERY_FAILED",
                f"Kimi main wire has no complete turn.prompt marker: {wire}",
                retryable=True,
            )
        return matches

    _cleanup_process = staticmethod(cleanup_owned_process)

    def _watch_native_completion(
        self,
        turn: NativeTurn,
        process: Any,
        completed: threading.Event,
        stopped: threading.Event,
    ) -> None:
        wire_path = turn.metadata.get("wire_path")
        if not isinstance(wire_path, str):
            return
        wire = Path(wire_path)
        last_size = -1
        while not stopped.wait(COMPLETION_POLL_INTERVAL):
            poll = getattr(process, "poll", None)
            if callable(poll) and poll() is not None:
                return
            try:
                size = wire.stat().st_size
                if size == last_size:
                    continue
                last_size = size
                # Revalidate the exact run when its wire changes. A cached
                # prefix could hide truncation or a rewrite before an append.
                # The streaming slice stops at the next run boundary.
                evidence = self._read_run_evidence(turn)
            except (AdapterError, OSError):
                continue
            if not evidence.completed:
                continue
            # Give final stdout metadata already in flight (especially the
            # resume hint) a bounded window to reach the validator.
            if stopped.wait(COMPLETION_DRAIN_SECONDS):
                return
            if turn.metadata.get("identity_mismatch"):
                return
            turn.metadata["native_completion_observed"] = True
            completed.set()
            self._cleanup_process(process, 1.0)
            return

    def _discover_start(
        self,
        root: Path,
        existing: _SessionSnapshot,
        worktree: Path,
        message: str,
        process: Any,
    ) -> tuple[Path, int, int]:
        deadline = time.monotonic() + self.identity_timeout
        last_store_error: str | None = None
        unresolved = _SessionSnapshot(root, existing.stack)
        observed_match: tuple[Path, int, int] | None = None
        while True:
            match: tuple[Path, int, int] | None = None
            incomplete = False
            try:
                with closing(self._session_dirs(root)) as sessions:
                    for parent, name in sessions:
                        if existing.contains(parent, name) or not SESSION_REF.fullmatch(name):
                            continue
                        session_dir = Path(parent) / name
                        try:
                            stored_worktree = self._state_worktree(session_dir)
                            prompts = []
                            if stored_worktree == worktree:
                                prompts = self._matching_prompts(
                                    self._wire_path(session_dir),
                                    message,
                                    start_offset=0,
                                    known_markers=set(),
                                    require_complete=True,
                                )
                        except AdapterError as exc:
                            incomplete = True
                            last_store_error = exc.detail
                            try:
                                unresolved.add(parent, name)
                            except OSError as snapshot_error:
                                raise AdapterError(
                                    "HARNESS_SESSION_DISCOVERY_FAILED",
                                    f"cannot track incomplete Kimi candidates: {snapshot_error}",
                                    retryable=True,
                                ) from snapshot_error
                            continue
                        unresolved.discard(parent, name)
                        for prompt_time, offset in prompts:
                            candidate = (session_dir, prompt_time, offset)
                            # Several aliases can resolve to the same session.
                            # A distinct marker is ambiguous even if the first
                            # matched directory vanishes between retry passes.
                            if observed_match is not None and candidate != observed_match:
                                raise AdapterError(
                                    "HARNESS_SESSION_DISCOVERY_FAILED",
                                    "multiple new Kimi sessions matched the dispatched prompt",
                                )
                            observed_match = candidate
                            match = candidate
            except OSError as exc:
                # A partially enumerated store cannot establish uniqueness.
                # Discard evidence from this pass and retry within the usual
                # identity deadline, keeping the complete pre-launch snapshot.
                incomplete = True
                last_store_error = f"cannot scan Kimi session store: {exc}"
            # A matching prompt is only tentative until this pass excludes
            # every other new session by cwd or complete prompt evidence.
            # A previously incomplete candidate disappearing is still unknown.
            if match is not None and not incomplete and not unresolved.has_paths():
                return match
            poll = getattr(process, "poll", None)
            if callable(poll) and poll() is not None:
                detail = (
                    last_store_error
                    if last_store_error is not None
                    else "Kimi exited before native identity was captured"
                )
                raise AdapterError(
                    "HARNESS_SESSION_DISCOVERY_FAILED",
                    detail,
                )
            if time.monotonic() >= deadline:
                detail = (
                    last_store_error
                    if last_store_error is not None
                    else "timed out discovering the new Kimi session"
                )
                raise AdapterError(
                    "HARNESS_SESSION_DISCOVERY_FAILED",
                    detail,
                    retryable=True,
                )
            time.sleep(POLL_INTERVAL)

    def _matching_session_dir(
        self,
        root: Path,
        session_ref: str,
    ) -> Path | None:
        match: Path | None = None
        try:
            canonical_root = os.path.realpath(root, strict=os.path.ALLOW_MISSING)
            with closing(self._directory_entries(canonical_root, "wd_", allow_missing=True)) as buckets:
                for bucket in buckets:
                    path = Path(bucket.path) / session_ref
                    try:
                        mode = path.stat().st_mode
                    except FileNotFoundError:
                        # A missing ref is ordinary only if the bucket itself
                        # is still available and the entry really is absent.
                        # A dangling alias or interrupted lookup is uncertain.
                        try:
                            path.lstat()
                        except FileNotFoundError:
                            pass
                        else:
                            raise
                        if not stat.S_ISDIR(os.stat(bucket.path).st_mode):
                            raise NotADirectoryError(bucket.path)
                        continue
                    if not stat.S_ISDIR(mode):
                        continue
                    if match is not None:
                        raise AdapterError(
                            "HARNESS_SESSION_INSPECTION_FAILED",
                            f"Kimi session ref is ambiguous: {session_ref}",
                        )
                    match = path.resolve(strict=True)
        except OSError as exc:
            raise AdapterError(
                "HARNESS_SESSION_INSPECTION_FAILED",
                f"cannot search Kimi session store: {root}",
                retryable=True,
            ) from exc
        return match

    def _discover_resume(
        self,
        wire: Path,
        start_offset: int,
        known_markers: set[tuple[int, int]],
        message: str,
        process: Any,
    ) -> tuple[int, int]:
        deadline = time.monotonic() + self.identity_timeout
        last_store_error: AdapterError | None = None
        while True:
            try:
                if wire.stat().st_size < start_offset:
                    raise AdapterError(
                        "HARNESS_SESSION_DISCOVERY_FAILED",
                        "Kimi main wire shrank during resume",
                    )
                matches = self._matching_prompts(
                    wire,
                    message,
                    start_offset=start_offset,
                    known_markers=known_markers,
                )
            except (OSError, AdapterError) as exc:
                last_store_error = (
                    exc
                    if isinstance(exc, AdapterError)
                    else AdapterError(
                        "HARNESS_SESSION_INSPECTION_FAILED",
                        f"cannot inspect Kimi main wire: {wire}",
                        retryable=True,
                    )
                )
                matches = []
            if len(matches) > 1:
                raise AdapterError(
                    "HARNESS_SESSION_DISCOVERY_FAILED",
                    "multiple Kimi prompt markers matched the resumed turn",
                )
            if matches:
                return matches[0]
            poll = getattr(process, "poll", None)
            if callable(poll) and poll() is not None:
                detail = (
                    last_store_error.detail
                    if last_store_error is not None
                    else "Kimi exited before resumed turn identity was captured"
                )
                raise AdapterError(
                    "HARNESS_SESSION_DISCOVERY_FAILED",
                    detail,
                )
            if time.monotonic() >= deadline:
                detail = (
                    last_store_error.detail
                    if last_store_error is not None
                    else "timed out discovering the resumed Kimi turn"
                )
                raise AdapterError(
                    "HARNESS_SESSION_DISCOVERY_FAILED",
                    detail,
                    retryable=True,
                )
            time.sleep(POLL_INTERVAL)

    def _native_turn(
        self,
        process: Any,
        worktree: Path,
        session_dir: Path,
        prompt_time: int,
        prompt_offset: int,
        command: list[str],
        *,
        resumed: bool,
        compaction: bool = False,
    ) -> NativeTurn:
        wire = self._wire_path(session_dir)
        pid = getattr(process, "pid", None)
        return NativeTurn(
            harness=self.harness,
            session_ref=session_dir.name,
            run_ref=f"kimi-{prompt_time}-{prompt_offset}",
            worktree=worktree,
            process_ref=str(pid) if pid is not None else None,
            metadata={
                "command": command,
                "resumed": resumed,
                "session_path": str(session_dir),
                "wire_path": str(wire),
                # Durable broker run evidence uses the common transcript
                # columns, even though Kimi has a whole session family.
                "transcript_path": str(wire),
                "transcript_offset": prompt_offset,
                "prompt_offset": prompt_offset,
                "prompt_time": prompt_time,
                # A manual compaction's run is bounded by its
                # ``full_compaction.begin`` record, not by a ``turn.prompt``.
                **({"compaction": True} if compaction else {}),
            },
            opaque=process,
        )

    def start(self, context: ConversationContext, message: str) -> NativeTurn:
        worktree = context.checked_worktree()
        if context.permission_mode == "interactive":
            raise AdapterError(
                "HARNESS_PERMISSION_RESPONSE_UNSUPPORTED",
                "Kimi prompt mode cannot bridge interactive permissions",
            )
        message = ensure_nonempty_message(message)
        env, root = self._environment(context)
        command = self._command(context, message, None)
        process = None
        stack = ExitStack()
        try:
            try:
                existing = _SessionSnapshot(root, stack)
                try:
                    with closing(self._session_dirs(root)) as sessions:
                        for parent, name in sessions:
                            existing.add(parent, name)
                except (OSError, sqlite3.Error) as exc:
                    raise AdapterError(
                        "HARNESS_SESSION_DISCOVERY_FAILED",
                        f"cannot snapshot Kimi session store: {exc}",
                        retryable=True,
                    ) from exc
                process = self.runner.spawn(command, cwd=worktree, env=env)
                try:
                    session_dir, prompt_time, prompt_offset = self._discover_start(
                        root, existing, worktree, message, process,
                    )
                except sqlite3.Error as exc:
                    raise AdapterError(
                        "HARNESS_SESSION_DISCOVERY_FAILED",
                        f"cannot read Kimi session snapshot: {exc}",
                        retryable=True,
                    ) from exc
                turn = self._native_turn(
                    process, worktree, session_dir, prompt_time, prompt_offset,
                    command, resumed=False,
                )
            except BaseException as exc:
                try:
                    stack.close()
                except BaseException as cleanup_error:
                    exc.add_note(f"Kimi snapshot cleanup failed: {cleanup_error}")
                raise
            stack.close()
        except BaseException as exc:
            # Ownership transfers only after discovery AND scratch cleanup.
            if process is not None:
                try:
                    self._cleanup_process(process, self.identity_timeout)
                except BaseException as cleanup_error:
                    exc.add_note(f"Kimi process cleanup failed: {cleanup_error}")
            raise
        return turn

    def resume(
        self,
        session_ref: str,
        context: ConversationContext,
        message: str,
    ) -> NativeTurn:
        session_ref = self._validate_session_ref(session_ref)
        worktree = context.checked_worktree()
        if context.permission_mode == "interactive":
            raise AdapterError(
                "HARNESS_PERMISSION_RESPONSE_UNSUPPORTED",
                "Kimi prompt mode cannot bridge interactive permissions",
            )
        message = ensure_nonempty_message(message)
        env, root = self._environment(context)
        session_dir = self._matching_session_dir(root, session_ref)
        if session_dir is None:
            raise AdapterError(
                "HARNESS_SESSION_LOST",
                f"Kimi session does not exist: {session_ref}",
            )
        if self._state_worktree(session_dir) != worktree:
            raise AdapterError(
                "HARNESS_WORKTREE_MISMATCH",
                "Kimi session belongs to a different worktree",
            )
        wire = self._wire_path(session_dir)
        try:
            start_offset = wire.stat().st_size
        except OSError as exc:
            raise AdapterError(
                "HARNESS_SESSION_INSPECTION_FAILED",
                f"cannot inspect Kimi main wire: {wire}",
                retryable=True,
            ) from exc
        known_markers = self._prompt_markers(wire, start_offset=start_offset)
        command = self._command(context, message, session_ref)
        process = self.runner.spawn(command, cwd=worktree, env=env)
        try:
            prompt_time, prompt_offset = self._discover_resume(
                wire,
                start_offset,
                known_markers,
                message,
                process,
            )
        except Exception:
            self._cleanup_process(process, self.identity_timeout)
            raise
        return self._native_turn(
            process,
            worktree,
            session_dir,
            prompt_time,
            prompt_offset,
            command,
            resumed=True,
        )

    def _compact_command(self) -> list[str]:
        compact = self.manifest["conversation"].get("compact") or {}
        return [
            *self.manifest["headless"]["launch"],
            *compact.get("command", ["acp"]),
        ]

    def _settle_wire(self, wire: Path) -> int:
        """Wait, bounded, until the main wire stops growing; its size then."""
        limit = time.monotonic() + ACP_SETTLE_LIMIT_SECONDS
        size = -1
        quiet_since = time.monotonic()
        while True:
            try:
                current = wire.stat().st_size
            except OSError:
                current = size
            now = time.monotonic()
            if current != size:
                size, quiet_since = current, now
            if now - quiet_since >= self.acp_settle_seconds or now >= limit:
                return size
            time.sleep(COMPLETION_POLL_INTERVAL)

    def _discover_compaction(
        self,
        wire: Path,
        start_offset: int,
        client: Any,
    ) -> tuple[int, int]:
        """The ``full_compaction.begin`` this request appended to the wire."""
        deadline = time.monotonic() + self.identity_timeout
        process = getattr(client, "process", None)
        while True:
            try:
                begins: list[tuple[Any, int]] = []
                for offset, raw in self._iter_wire_records(wire, start_offset=start_offset):
                    if len(begins) < 2 and raw.get("type") == COMPACT_BEGIN:
                        begins.append((raw.get("time"), offset))
            except AdapterError:
                begins = []
            if len(begins) > 1:
                raise AdapterError(
                    "HARNESS_SESSION_DISCOVERY_FAILED",
                    "multiple Kimi compactions began for one request",
                )
            if begins:
                begin_time, offset = begins[0]
                if not isinstance(begin_time, int) or isinstance(begin_time, bool):
                    raise AdapterError(
                        "HARNESS_SESSION_DISCOVERY_FAILED",
                        "Kimi emitted a malformed full_compaction.begin marker",
                    )
                return begin_time, offset
            poll = getattr(process, "poll", None)
            exited = callable(poll) and poll() is not None
            if exited or time.monotonic() >= deadline:
                said = "".join(getattr(client, "agent_text", []) or []).strip()
                raise AdapterError(
                    "HARNESS_COMPACT_REFUSED",
                    said[:2000] or "Kimi started no compaction for /compact",
                )
            time.sleep(POLL_INTERVAL)

    def compact(
        self,
        session_ref: str,
        context: ConversationContext,
    ) -> NativeTurn:
        """``/compact`` through Kimi's ACP server, on the stored session.

        The run is identified by the ``full_compaction.begin`` record the
        request appends to the session's main wire, as a turn is by its
        ``turn.prompt``. The ACP connection stays open, owned by this
        adapter, until ``stream`` sees the compaction end.
        """
        session_ref = self._validate_session_ref(session_ref)
        worktree = context.checked_worktree()
        env, root = self._environment(context)
        session_dir = self._matching_session_dir(root, session_ref)
        if session_dir is None:
            raise AdapterError(
                "HARNESS_SESSION_LOST",
                f"Kimi session does not exist: {session_ref}",
            )
        if self._state_worktree(session_dir) != worktree:
            raise AdapterError(
                "HARNESS_WORKTREE_MISMATCH",
                "Kimi session belongs to a different worktree",
            )
        wire = self._wire_path(session_dir)
        try:
            start_offset = wire.stat().st_size
        except OSError as exc:
            raise AdapterError(
                "HARNESS_SESSION_INSPECTION_FAILED",
                f"cannot inspect Kimi main wire: {wire}",
                retryable=True,
            ) from exc
        command = self._compact_command()
        try:
            client = self.acp_factory(command, cwd=worktree, env=env)
        except OSError as exc:
            raise AdapterError(
                "HARNESS_UNAVAILABLE",
                f"cannot start Kimi ACP: {exc}",
                retryable=True,
            ) from exc
        try:
            client.request(
                "initialize",
                {
                    "protocolVersion": ACP_PROTOCOL_VERSION,
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                    },
                    "clientInfo": {"name": "super-coder", "version": "1"},
                },
            )
            client.request(
                "session/load",
                {
                    "sessionId": session_ref,
                    "cwd": str(worktree),
                    "mcpServers": [],
                },
            )
            # Only what /compact appends is this run's: anything the load
            # wrote (its context injection, or a compaction of Kimi's own)
            # lies before this boundary and is never claimed by the run.
            settled = self._settle_wire(wire)
            if settled >= start_offset:
                start_offset = settled
            # What the agent says from here on is its answer to /compact; the
            # load replays the session's history first.
            said = getattr(client, "agent_text", None)
            if isinstance(said, list):
                said.clear()
            client.request(
                "session/prompt",
                {
                    "sessionId": session_ref,
                    "prompt": [{"type": "text", "text": COMPACT_PROMPT}],
                },
            )
            begin_time, begin_offset = self._discover_compaction(
                wire, start_offset, client
            )
        except Exception:
            client.close()
            raise
        self._acp = client
        return self._native_turn(
            client.process,
            worktree,
            session_dir,
            begin_time,
            begin_offset,
            command,
            resumed=True,
            compaction=True,
        )

    def close(self) -> None:
        """Release a compaction's ACP connection the stream did not end."""
        client, self._acp = self._acp, None
        if client is not None:
            client.close()

    @staticmethod
    def _normalize(raw: Mapping[str, Any]) -> list[NormalizedEvent]:
        role = raw.get("role")
        if not isinstance(role, str):
            return []
        if role == "assistant":
            events: list[NormalizedEvent] = []
            content = raw.get("content")
            if isinstance(content, str):
                events.append(
                    NormalizedEvent(
                        "assistant.delta",
                        {"text": content},
                        "assistant",
                    )
                )
            tool_calls = raw.get("tool_calls")
            if isinstance(tool_calls, list):
                for tool_call in tool_calls:
                    if not isinstance(tool_call, dict):
                        continue
                    function = tool_call.get("function")
                    if not isinstance(function, dict):
                        continue
                    tool_ref = tool_call.get("id")
                    name = function.get("name")
                    if not isinstance(tool_ref, str) or not isinstance(
                        name, str
                    ):
                        continue
                    events.append(
                        NormalizedEvent(
                            "tool.started",
                            {"tool_ref": tool_ref, "name": name},
                            "assistant.tool_call",
                        )
                    )
            return events
        if role == "tool":
            tool_ref = raw.get("tool_call_id")
            if isinstance(tool_ref, str):
                return [
                    NormalizedEvent(
                        "tool.completed",
                        {"tool_ref": tool_ref, "status": "completed"},
                        "tool",
                    )
                ]
        return []

    @staticmethod
    def _parse_run_ref(run_ref: str) -> tuple[int, int]:
        match = RUN_REF.fullmatch(run_ref)
        if not match:
            raise AdapterError(
                "HARNESS_SESSION_INSPECTION_FAILED",
                f"Kimi run ref is malformed: {run_ref}",
            )
        return int(match.group(1)), int(match.group(2))

    @classmethod
    def _run_coordinates(cls, turn: NativeTurn) -> tuple[int, int]:
        prompt_time, prompt_offset = cls._parse_run_ref(turn.run_ref)
        if (
            turn.metadata.get("prompt_time") != prompt_time
            or turn.metadata.get("prompt_offset") != prompt_offset
        ):
            raise AdapterError(
                "HARNESS_SESSION_INSPECTION_FAILED",
                "Kimi run metadata does not match its persisted run ref",
            )
        return prompt_time, prompt_offset

    def _restore_recovered_run_metadata(
        self,
        turn: NativeTurn,
        context: ConversationContext,
    ) -> None:
        if turn.metadata.get("recovered") is not True:
            return
        session_ref = self._validate_session_ref(turn.session_ref)
        prompt_time, prompt_offset = self._parse_run_ref(turn.run_ref)
        worktree = context.checked_worktree()
        _env, root = self._environment(context)
        session_dir = self._matching_session_dir(root, session_ref)
        if session_dir is None:
            raise AdapterError(
                "HARNESS_SESSION_LOST",
                f"Kimi session does not exist: {session_ref}",
            )
        if self._state_worktree(session_dir) != worktree:
            raise AdapterError(
                "HARNESS_WORKTREE_MISMATCH",
                "Kimi session belongs to a different worktree",
            )
        restored = {
            "session_path": str(session_dir),
            "wire_path": str(self._wire_path(session_dir)),
            "prompt_time": prompt_time,
            "prompt_offset": prompt_offset,
        }
        for key, value in restored.items():
            existing = turn.metadata.get(key, value)
            if existing != value:
                raise AdapterError(
                    "HARNESS_SESSION_INSPECTION_FAILED",
                    f"Kimi recovered {key} conflicts with persisted identity",
                )
        turn.metadata.update(restored)

    def _run_slice(self, turn: NativeTurn) -> Iterator[Mapping[str, Any]]:
        prompt_time, prompt_offset = self._run_coordinates(turn)
        wire_value = turn.metadata.get("wire_path")
        if not isinstance(wire_value, str):
            raise AdapterError(
                "HARNESS_SESSION_INSPECTION_FAILED",
                "Kimi turn has no persisted main-wire path",
            )
        compaction = bool(turn.metadata.get("compaction"))
        marker = COMPACT_BEGIN if compaction else "turn.prompt"
        with closing(self._iter_wire_records(
            Path(wire_value), start_offset=prompt_offset,
        )) as records:
            boundary = next(records, None)
            if boundary is None:
                raise AdapterError(
                    "HARNESS_SESSION_INSPECTION_FAILED",
                    "Kimi run prompt is missing from the main wire",
                )
            first_offset, first = boundary
            if (
                first_offset != prompt_offset
                or first.get("type") != marker
                or first.get("time") != prompt_time
            ):
                raise AdapterError(
                    "HARNESS_SESSION_INSPECTION_FAILED",
                    "Kimi run boundary does not identify its prompt marker",
                )
            yield first
            del boundary, first
            for _offset, raw in records:
                native_type = raw.get("type")
                if native_type == "turn.prompt" or (compaction and native_type == COMPACT_BEGIN):
                    break
                yield raw
                if compaction and native_type in (COMPACT_COMPLETE, COMPACT_CANCEL):
                    break

    def turn_prompt(self, turn: NativeTurn) -> str | None:
        """The prompt text the main wire recorded for this exact turn."""
        with closing(self._run_slice(turn)) as records:
            return self._prompt_text(next(records))

    @staticmethod
    def _usage(raw: Mapping[str, Any], *, turn_only: bool = True) -> dict[str, int | float]:
        totals: dict[str, int | float] = {}
        if raw.get("type") != "usage.record" or (turn_only and raw.get("usageScope") != "turn"):
            return totals
        usage = raw.get("usage")
        if isinstance(usage, dict):
            for native, normalized in USAGE_KEYS.items():
                value = usage.get(native)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    totals[normalized] = value
        return totals

    @staticmethod
    def _model_windows(turn: NativeTurn) -> dict[str, int]:
        """Each model alias's ``max_context_size`` from Kimi's config.

        Read only, from the ``config.toml`` beside the session store this
        turn used; the engine never writes it. Empty when it cannot be read:
        a window that is not known is left out, never guessed.
        """
        session_path = turn.metadata.get("session_path")
        if not isinstance(session_path, str):
            return {}
        config = Path(session_path).parent.parent.parent / "config.toml"
        if not toml_compat.AVAILABLE:
            return {}
        try:
            parsed = toml_compat.loads(config.read_text(encoding="utf-8"))
        except (OSError, RuntimeError, ValueError):
            return {}
        models = parsed.get("models")
        if not isinstance(models, dict):
            return {}
        windows: dict[str, int] = {}
        for alias, model in models.items():
            if not isinstance(model, dict):
                continue
            size = token_count(model.get("max_context_size"))
            if size:
                windows[str(alias)] = size
        return windows

    @staticmethod
    def _request_time(raw: Mapping[str, Any]) -> int | None:
        value = raw.get("time")
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
        return None

    @classmethod
    def _request_reading(
        cls,
        raw: Mapping[str, Any],
        windows: Mapping[str, int],
    ) -> NormalizedEvent | None:
        """One ``usage`` reading of scope ``request`` for one model step.

        A ``usage.record`` with ``usageScope: turn`` is one model request of
        the chat; ``context_tokens`` is its input side. Kimi's events are
        read after the run ends, so ``created_at`` is ingest time:
        ``requested_at`` carries the record's own ``time`` (epoch ms).
        """
        tokens = cls._usage(raw)
        if not tokens:
            return None
        usage = raw.get("usage")
        sizes = [
            token_count(usage.get(key))
            for key in CONTEXT_KEYS
            if isinstance(usage, dict)
        ]
        present = [size for size in sizes if size is not None]
        model = raw.get("model")
        event = usage_event(
            tokens,
            "usage.record",
            scope="request",
            context_tokens=sum(present) if present else None,
            context_window=windows.get(model) if isinstance(model, str) else None,
        )
        requested_at = cls._request_time(raw)
        if requested_at is None:
            return event
        return NormalizedEvent(
            event.type,
            {**event.payload, "requested_at": requested_at},
            event.native_type,
        )

    @staticmethod
    def _compaction_marker(
        raw: Mapping[str, Any],
        source: Any,
        session_ref: str,
    ) -> NormalizedEvent:
        """``context.apply_compaction`` as ``context.compacted``.

        The figures only: ``summary`` and ``contextSummary`` are never read
        into the event. The trigger is the ``source`` of the compaction's
        ``full_compaction.begin``.
        """
        applied_at = raw.get("time")
        return compaction_event(
            trigger=COMPACT_SOURCES.get(source, "unknown"),
            native_type=COMPACT_APPLY,
            tokens_before=raw.get("tokensBefore"),
            tokens_after=raw.get("tokensAfter"),
            compaction_ref=(
                f"{session_ref}@{applied_at}"
                if isinstance(applied_at, int) and not isinstance(applied_at, bool)
                else None
            ),
        )

    @staticmethod
    def _compaction_cost(
        evidence: _RunEvidence,
        session_ref: str,
    ) -> NormalizedEvent | None:
        """The tokens the compaction's own request spent (any usage scope:
        Kimi records it as ``session``), as one ``compaction`` usage event.

        ``usage_ref`` names the record, so the store keeps one copy when a
        recovered run replays a cost its live stream already recorded.
        """
        totals = evidence.total_usage()
        if not totals:
            return None
        event = usage_event(totals, "usage.record", scope="compaction")
        if evidence.last_usage_time is None:
            return event
        return NormalizedEvent(
            event.type,
            {**event.payload, "usage_ref": f"{session_ref}@{evidence.last_usage_time}"},
            event.native_type,
        )

    @classmethod
    def _observe_terminal(cls, evidence: _RunEvidence, raw: Mapping[str, Any]) -> None:
        """Track durable completion of the exact run in constant space.

        Kimi writes turn-scoped usage after every model step.  A tool-calling
        step therefore has usage even though the next model step is already
        starting.  Only the final ``end_turn`` step plus its usage proves that
        a persistent child may be cleaned up safely.
        """
        native_type = raw.get("type")
        if native_type == "usage.record":
            if cls._usage(raw):
                evidence.completed = evidence.end_turn_step
        elif native_type == "turn.cancel":
            evidence.cancelled = True
        elif native_type == COMPACT_COMPLETE and evidence.compaction_outcome is None:
            evidence.compaction_outcome = "completed"
        elif native_type == COMPACT_CANCEL and evidence.compaction_outcome is None:
            evidence.compaction_outcome = "cancelled"
        elif native_type == "context.append_loop_event":
            event = raw.get("event")
            if not isinstance(event, dict):
                return
            event_type = event.get("type")
            if event_type == "step.begin":
                evidence.end_turn_step = False
                evidence.completed = False
            elif event_type == "step.end":
                evidence.end_turn_step = event.get("finishReason") == "end_turn"
                evidence.completed = False

    def _read_run_evidence(
        self, turn: NativeTurn, *, windows: Mapping[str, int] | None = None,
    ) -> _RunEvidence:
        """Read the exact run once, holding only terminal facts and output events.

        A caller requesting output receives meter readings and compactions in
        wire order, after the read succeeds. Polling and reconciliation need
        only terminal facts. Raw payloads (including tool output and summaries)
        are released record by record.
        """
        evidence = _RunEvidence()
        compaction = bool(turn.metadata.get("compaction"))
        source: Any = None
        with closing(self._run_slice(turn)) as records:
            for raw in records:
                self._observe_terminal(evidence, raw)
                if windows is None:
                    continue
                native_type = raw.get("type")
                if native_type == "usage.record" and evidence.usage_error is None:
                    try:
                        for key, value in self._usage(raw, turn_only=not compaction).items():
                            evidence.usage[key] = evidence.usage.get(key, 0) + value
                        if compaction and isinstance(raw.get("usage"), dict):
                            evidence.last_usage_time = self._request_time(raw)
                    except (TypeError, ValueError, OverflowError) as exc:
                        evidence.usage_error = exc.with_traceback(None)
                # Defer malformed output errors until the caller consumes
                # events or totals. A cancelled compaction never emits its
                # costs, and the ACP client must be closed before emission.
                if evidence.event_error is not None:
                    continue
                try:
                    if native_type == COMPACT_BEGIN:
                        source = raw.get("source")
                    elif native_type == COMPACT_APPLY:
                        evidence.events.append(self._compaction_marker(raw, source, turn.session_ref))
                    elif native_type == "usage.record":
                        reading = self._request_reading(raw, windows)
                        if reading is not None:
                            evidence.events.append(reading)
                except (TypeError, ValueError, OverflowError) as exc:
                    evidence.event_error = exc.with_traceback(None)
                    evidence.events.clear()
        return evidence

    @staticmethod
    def _stderr(process: Any) -> str:
        captured = getattr(process, "_sc_conversation_stderr", None)
        if isinstance(captured, list):
            return "".join(str(part) for part in captured)[:STDERR_LIMIT]
        stderr = getattr(process, "stderr", None)
        getvalue = getattr(stderr, "getvalue", None)
        if callable(getvalue):
            return str(getvalue())[:STDERR_LIMIT]
        return ""

    def _stream_compaction(self, turn: NativeTurn) -> Iterator[NormalizedEvent]:
        """A manual compaction's run, read from the main wire.

        Waits, bounded, for the compaction's end record while the ACP
        connection stays open, then ends the connection. Completed: the
        marker, the request's own cost, ``run.completed``. Cancelled by
        Kimi: ``run.failed``. No end within the bound: ``run.completed``
        with no marker, which the broker records as not reported.
        """
        process = turn.opaque
        yield NormalizedEvent(
            "session.started",
            {"session_ref": turn.session_ref, "resumed": True},
            "native-session-store",
        )
        yield NormalizedEvent(
            "run.started",
            {"run_ref": turn.run_ref, "status": "running"},
            COMPACT_BEGIN,
        )
        deadline = time.monotonic() + self.compaction_timeout
        evidence = _RunEvidence()
        outcome: str | None = None
        exited = False
        while True:
            try:
                evidence = self._read_run_evidence(turn, windows={})
            except AdapterError:
                evidence = _RunEvidence()
            outcome = evidence.compaction_outcome
            if outcome is not None:
                break
            poll = getattr(process, "poll", None)
            if callable(poll) and poll() is not None:
                if exited:
                    break
                # One more read: the end record may land as the server exits.
                exited = True
                continue
            if time.monotonic() >= deadline:
                break
            time.sleep(COMPLETION_POLL_INTERVAL)
        client = self._acp
        self._acp = None
        if client is not None:
            client.close()
        elif process is not None and process.poll() is None:
            self._cleanup_process(process, 1.0)
        wait = getattr(process, "wait", None)
        returncode = wait() if callable(wait) else None
        turn.metadata["returncode"] = returncode
        if turn.metadata.get("interrupt_acknowledged") and outcome != "completed":
            event = NormalizedEvent(
                "run.interrupted",
                {"status": "interrupted"},
                COMPACT_CANCEL if outcome == "cancelled" else "process.exit",
                "operator",
            )
            turn.metadata["terminal"] = event.type
            turn.metadata["interrupt_evidence"] = event.interrupt_evidence
            yield event
            return
        if outcome == "completed":
            yield from evidence.output_events()
            cost = self._compaction_cost(evidence, turn.session_ref)
            if cost is not None:
                yield cost
            event = NormalizedEvent(
                "run.completed", {"status": "completed"}, COMPACT_COMPLETE
            )
        elif outcome == "cancelled" or exited:
            said = "".join(getattr(client, "agent_text", []) or []).strip()
            event = NormalizedEvent(
                "run.failed",
                {
                    "status": "failed",
                    "error": "HARNESS_COMPACT_REFUSED",
                    "detail": (
                        said[:2000]
                        or (
                            "Kimi cancelled the compaction"
                            if outcome == "cancelled"
                            else "Kimi ACP exited before the compaction ended"
                        )
                    ),
                    "exit_code": returncode,
                },
                COMPACT_CANCEL if outcome == "cancelled" else "process.exit",
            )
        else:
            # The bounded wait ran out: closing the connection cancelled the
            # compaction, so nothing is reported.
            event = NormalizedEvent(
                "run.completed", {"status": "completed"}, "compaction.timeout"
            )
        turn.metadata["terminal"] = event.type
        yield event

    def stream(self, turn: NativeTurn) -> Iterator[NormalizedEvent]:
        if turn.metadata.get("compaction"):
            yield from self._stream_compaction(turn)
            return
        process = turn.opaque
        stdout = getattr(process, "stdout", None)
        if stdout is None:
            raise AdapterError(
                "HARNESS_PROTOCOL_ERROR",
                "Kimi process exposes no stdout stream",
            )
        yield NormalizedEvent(
            "session.started",
            {
                "session_ref": turn.session_ref,
                "resumed": bool(turn.metadata.get("resumed")),
            },
            "native-session-store",
        )
        yield NormalizedEvent(
            "run.started",
            {"run_ref": turn.run_ref, "status": "running"},
            "turn.prompt",
        )
        native_completed = threading.Event()
        stop_watcher = threading.Event()
        watcher = threading.Thread(
            target=self._watch_native_completion,
            args=(turn, process, native_completed, stop_watcher),
            name="kimi-native-completion",
            daemon=True,
        )
        watcher.start()
        try:
            for line in stdout:
                if not line.strip():
                    continue
                try:
                    raw = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(raw, dict):
                    continue
                role = raw.get("role")
                if not isinstance(role, str):
                    continue
                if role == "meta" and raw.get("type") == "session.resume_hint":
                    if raw.get("session_id") != turn.session_ref:
                        turn.metadata["identity_mismatch"] = True
                        raise AdapterError(
                            "HARNESS_SESSION_MISMATCH",
                            "Kimi resume hint differs from persisted session ref",
                        )
                    continue
                for event in self._normalize(raw):
                    yield event
        finally:
            stop_watcher.set()
        returncode = process.wait()
        turn.metadata["returncode"] = returncode
        try:
            evidence = self._read_run_evidence(turn, windows=self._model_windows(turn))
        except AdapterError:
            evidence = _RunEvidence()
        cancelled = evidence.cancelled
        acknowledged_sigint = (
            bool(turn.metadata.get("interrupt_acknowledged"))
            and returncode in {-signal.SIGINT, 128 + signal.SIGINT}
        )
        # The context meter and compactions (spec #275): each model request
        # the run made and each compaction Kimi applied, in wire order, on
        # every ending. They are facts of the session whether or not the
        # turn completed.
        yield from evidence.output_events()
        if cancelled or acknowledged_sigint:
            event = NormalizedEvent(
                "run.interrupted",
                {"status": "interrupted"},
                "turn.cancel" if cancelled else "process.exit",
                "native" if cancelled else "operator",
            )
            turn.metadata["terminal"] = event.type
            turn.metadata["interrupt_evidence"] = event.interrupt_evidence
            yield event
            return
        if native_completed.is_set() or returncode == 0:
            usage = evidence.total_usage()
            if usage:
                # The whole-turn total, as before, now labelled: it is not
                # the size of the context, so it carries none.
                yield usage_event(usage, "usage.record", scope="turn")
            event = NormalizedEvent(
                "run.completed",
                {"status": "completed"},
                (
                    "usage.record"
                    if native_completed.is_set()
                    else "process.exit"
                ),
            )
            turn.metadata["terminal"] = event.type
            yield event
            return
        event = NormalizedEvent(
            "run.failed",
            {
                "status": "failed",
                "exit_code": returncode,
                "error": self._stderr(process),
            },
            "process.exit",
        )
        turn.metadata["terminal"] = event.type
        yield event

    def interrupt(self, turn: NativeTurn) -> InterruptResult:
        process = turn.opaque
        if process is None or process.poll() is not None:
            return InterruptResult(False, "Kimi process is not running")
        signal_owned_process(process, signal.SIGINT)
        turn.metadata["interrupt_acknowledged"] = True
        return InterruptResult(True)

    def inspect(
        self,
        session_ref: str,
        context: ConversationContext,
    ) -> SessionInspection:
        session_ref = self._validate_session_ref(session_ref)
        worktree = context.checked_worktree()
        _env, root = self._environment(context)
        session_dir = self._matching_session_dir(root, session_ref)
        if session_dir is None:
            return SessionInspection(session_ref, False, "missing")
        if self._state_worktree(session_dir) != worktree:
            raise AdapterError(
                "HARNESS_WORKTREE_MISMATCH",
                "Kimi session belongs to a different worktree",
            )
        wire = self._wire_path(session_dir)
        model: str | None = None
        effort: str | None = None
        last_prompt: str | None = None
        last_prompt_time: int | None = None
        last_prompt_offset: int | None = None
        evidence = _RunEvidence()
        for offset, raw in self._iter_wire_records(wire):
            native_type = raw.get("type")
            if native_type in {"config.update", "llm.request"}:
                if isinstance(raw.get("modelAlias"), str):
                    model = raw["modelAlias"]
                if isinstance(raw.get("thinkingEffort"), str):
                    effort = raw["thinkingEffort"]
            if native_type == "turn.prompt":
                prompt_time = raw.get("time")
                prompt_text = self._prompt_text(raw)
                if (
                    not isinstance(prompt_time, int)
                    or isinstance(prompt_time, bool)
                    or prompt_text is None
                ):
                    raise AdapterError(
                        "HARNESS_SESSION_INSPECTION_FAILED",
                        "Kimi main wire has a malformed turn.prompt marker",
                    )
                last_prompt = prompt_text
                last_prompt_time = prompt_time
                last_prompt_offset = offset
                evidence = _RunEvidence()
            elif last_prompt_offset is not None:
                self._observe_terminal(evidence, raw)
        terminal = evidence.cancelled or evidence.completed
        return SessionInspection(
            session_ref,
            True,
            "idle" if terminal else "unknown",
            worktree,
            {
                "session_path": str(session_dir),
                "wire_path": str(wire),
                "model": model,
                "effort": effort,
                "last_prompt": last_prompt,
                "last_prompt_time": last_prompt_time,
                "last_prompt_offset": last_prompt_offset,
            },
        )

    def reconcile(
        self,
        turn: NativeTurn,
        context: ConversationContext,
    ) -> ReconcileResult:
        terminal = turn.metadata.get("terminal")
        if terminal in TERMINAL_EVENTS:
            outcome = terminal_outcome(str(terminal))
            return ReconcileResult(
                outcome,
                True,
                f"terminal {terminal} was observed on Kimi stdout",
                (
                    turn.metadata.get("interrupt_evidence")
                    if outcome == "cancelled"
                    else None
                ),
            )
        if turn.metadata.get("identity_mismatch"):
            return ReconcileResult(
                "unknown",
                False,
                "Kimi stdout identity mismatched the persisted session",
            )
        process = turn.opaque
        if process is not None and process.poll() is None:
            return ReconcileResult(
                "running",
                True,
                "Kimi process is still running",
            )
        try:
            self._restore_recovered_run_metadata(turn, context)
            evidence = self._read_run_evidence(turn)
        except AdapterError:
            return ReconcileResult(
                "unknown",
                False,
                "Kimi exact run slice is unavailable",
            )
        if turn.metadata.get("compaction"):
            ended = evidence.compaction_outcome
            if ended == "completed":
                return ReconcileResult(
                    "succeeded",
                    True,
                    "Kimi main wire records this compaction's completion",
                )
            if ended == "cancelled":
                return ReconcileResult(
                    "failed",
                    True,
                    "Kimi main wire records this compaction as cancelled",
                )
            return ReconcileResult(
                "unknown",
                False,
                "Kimi main wire has no end for this compaction",
            )
        if evidence.cancelled:
            return ReconcileResult(
                "cancelled",
                True,
                "Kimi exact run slice contains turn.cancel",
                "native",
            )
        if evidence.completed:
            return ReconcileResult(
                "succeeded",
                True,
                "Kimi exact run slice contains end_turn and turn-scoped usage",
            )
        return ReconcileResult(
            "unknown",
            False,
            "Kimi exact run slice has no durable terminal proof",
        )

    def recovered_events(
        self,
        turn: NativeTurn,
        context: ConversationContext,
    ) -> list[NormalizedEvent]:
        """The compaction a recovered ``/compact`` run wrote, if it wrote one.

        A recovered run whose process is gone is reconciled, not streamed,
        so its marker and its own cost are read from the main wire, as the
        live stream would have yielded them. One already recorded is dropped
        by the store: the marker names its ``compaction_ref`` and the cost
        its ``usage_ref``.
        """
        if not turn.metadata.get("compaction"):
            return []
        try:
            self._restore_recovered_run_metadata(turn, context)
            evidence = self._read_run_evidence(turn, windows={})
        except AdapterError:
            return []
        if evidence.compaction_outcome != "completed":
            return []
        events = [
            event
            for event in evidence.output_events()
            if event.type == "context.compacted"
        ]
        cost = self._compaction_cost(evidence, turn.session_ref)
        if cost is not None:
            events.append(cost)
        return events
