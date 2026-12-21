#!/usr/bin/env python3
"""Harness-neutral browser conversation adapter contract.

Adapters translate native session and run protocols into a deliberately small
event vocabulary. They never own durable queue state; the conversation broker
persists the opaque references returned here.
"""
from __future__ import annotations

import abc
import base64
import json
import os
import re
import signal
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Protocol

SCRIPTS = Path(__file__).resolve().parents[1]
ENGINE = SCRIPTS.parent
ADAPTERS = ENGINE / "adapters"

NORMALIZED_EVENTS = frozenset(
    {
        "session.started",
        "run.started",
        "assistant.delta",
        "tool.started",
        "tool.completed",
        "permission.requested",
        "input.requested",
        "usage",
        "context.compacted",
        "run.completed",
        "run.failed",
        "run.interrupted",
    }
)
COMPACTION_TRIGGERS = frozenset({"auto", "manual", "unknown"})
TERMINAL_EVENTS = frozenset(
    {"run.completed", "run.failed", "run.interrupted"}
)
INTERRUPT_EVIDENCE = frozenset({"native", "operator"})
RECONCILE_OUTCOMES = frozenset(
    {"running", "succeeded", "failed", "cancelled", "unknown"}
)
PERMISSION_MODES = frozenset({"unrestricted", "interactive"})
SEMVER_TOKEN = re.compile(
    r"(?:^|(?<=\s))v?((\d+\.\d+\.\d+)(?:-[0-9A-Za-z.-]+)?"
    r"(?:\+[0-9A-Za-z.-]+)?)(?=$|\s|\()"
)
MAINTAINED_OBSERVED_VERSIONS = {
    "claude": "2.1.322 (Claude Code)",
    "codex": "codex-cli 0.155.1",
    "opencode": "1.18.9",
    "vibe": "vibe 2.22.0",
    "kimi": "0.33.0",
}


class AdapterError(RuntimeError):
    """Stable adapter error exposed to the broker."""

    def __init__(
        self,
        code: str,
        detail: str,
        *,
        retryable: bool = False,
    ) -> None:
        self.code = code
        self.detail = detail
        self.retryable = retryable
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True)
class AdapterCapabilities:
    exact_session_resume: bool
    structured_streaming: bool
    interruption: bool
    interactive_permission_response: bool
    server_backed: bool
    session_inspection: bool

    @classmethod
    def from_manifest(cls, manifest: Mapping[str, Any]) -> "AdapterCapabilities":
        raw = manifest["conversation"]["capabilities"]
        return cls(**{name: bool(raw[name]) for name in cls.__annotations__})


@dataclass(frozen=True)
class ProbeResult:
    harness: str
    version: str
    minimum_version: str
    capabilities: AdapterCapabilities
    maximum_version_exclusive: str
    verified_version: str
    compatibility: str


@dataclass(frozen=True)
class VersionCompatibility:
    version: str
    minimum_version: str
    maximum_version_exclusive: str
    verified_version: str
    compatibility: str


def checked_version_compatibility(
    *, harness: str, compatibility: Mapping[str, Any], version: str,
) -> VersionCompatibility:
    for candidate in compatibility.get("additional_cli_ranges", []):
        if version_tuple(candidate["minimum_cli_version"]) <= version_tuple(version) < version_tuple(candidate["maximum_cli_version_exclusive"]):
            compatibility = candidate
            break
    minimum = compatibility.get("minimum_cli_version")
    maximum = compatibility.get("maximum_cli_version_exclusive")
    verified = compatibility.get("verified_cli_version")
    declared = {
        "minimum_cli_version": minimum,
        "maximum_cli_version_exclusive": maximum,
        "verified_cli_version": verified,
    }
    missing = [
        key for key, value in declared.items()
        if not isinstance(value, str) or not value
    ]
    if missing:
        raise AdapterError(
            "HARNESS_MANIFEST_INVALID",
            f"harness compatibility manifest is missing "
            f"{', '.join(missing)}: {harness}",
        )
    if version_tuple(version) < version_tuple(minimum):
        raise AdapterError(
            "HARNESS_VERSION_UNSUPPORTED",
            f"{harness} {version} is older than required {minimum}",
        )
    # The minimum is a capability floor. The maximum is the edge of the tested
    # envelope: newer releases remain visible as newer-unverified so each
    # operation can apply its own fail-closed compatibility requirement.
    compatibility_status = (
        "newer-unverified"
        if version_tuple(version) >= version_tuple(maximum)
        else ("verified" if version == verified else "supported")
    )
    return VersionCompatibility(
        version=version,
        minimum_version=minimum,
        maximum_version_exclusive=maximum,
        verified_version=verified,
        compatibility=compatibility_status,
    )


def checked_probe_result(
    *,
    harness: str,
    manifest: Mapping[str, Any],
    capabilities: AdapterCapabilities,
    version: str,
) -> ProbeResult:
    conversation = manifest.get("conversation") or {}
    checked = checked_version_compatibility(
        harness=harness, compatibility=conversation, version=version
    )
    return ProbeResult(
        harness=harness,
        version=checked.version,
        minimum_version=checked.minimum_version,
        capabilities=capabilities,
        maximum_version_exclusive=checked.maximum_version_exclusive,
        verified_version=checked.verified_version,
        compatibility=checked.compatibility,
    )


@dataclass(frozen=True)
class ConversationContext:
    """Resolved route and immutable work surface for one conversation."""

    worktree: Path
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    permission_mode: str = "unrestricted"
    title: str | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    route_binding: Mapping[str, Any] | None = None
    binding_digest: str | None = None
    conversation_id: str | None = None
    lifecycle_epoch: int = 1
    boot_content: str | None = None
    # Feature #95. ``compact_window`` is the engine setting for this harness
    # (None = leave the harness default). ``context_window`` and
    # ``context_tokens`` are the chat's latest recorded readings; either may
    # be None, and an adapter never substitutes a guess for a missing one.
    compact_window: int | None = None
    context_window: int | None = None
    context_tokens: int | None = None

    def effective_compact_window(self) -> int | None:
        """The window to hand the harness, or None for its own default.

        A model whose recorded window is smaller than the setting keeps the
        harness default: the setting means "compact earlier", never "later".
        """
        window = self.compact_window
        if window is None:
            return None
        known = self.context_window
        if known is not None and known < window:
            return None
        return window

    def checked_worktree(self) -> Path:
        if self.permission_mode not in PERMISSION_MODES:
            raise AdapterError(
                "HARNESS_PERMISSION_POLICY_INVALID",
                f"unsupported permission mode: {self.permission_mode}",
            )
        if not self.worktree.is_absolute():
            raise AdapterError(
                "HARNESS_WORKTREE_MISMATCH",
                f"worktree must be absolute: {self.worktree}",
            )
        try:
            resolved = self.worktree.resolve(strict=True)
        except OSError as exc:
            raise AdapterError(
                "HARNESS_WORKTREE_MISSING",
                f"worktree is unavailable: {self.worktree}",
            ) from exc
        if not resolved.is_dir():
            raise AdapterError(
                "HARNESS_WORKTREE_MISSING",
                f"worktree is not a directory: {resolved}",
            )
        return resolved


@dataclass
class NativeTurn:
    harness: str
    session_ref: str
    run_ref: str
    worktree: Path
    process_ref: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    opaque: Any = field(default=None, repr=False)


@dataclass(frozen=True)
class NormalizedEvent:
    type: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    native_type: str | None = None
    interrupt_evidence: str | None = None

    def __post_init__(self) -> None:
        if self.type not in NORMALIZED_EVENTS:
            raise ValueError(f"unknown normalized conversation event: {self.type}")
        if self.type == "run.interrupted":
            if self.interrupt_evidence not in INTERRUPT_EVIDENCE:
                raise ValueError(
                    "run.interrupted requires structured native or operator "
                    "evidence"
                )
        elif self.interrupt_evidence is not None:
            raise ValueError(
                "interrupt evidence is valid only for run.interrupted"
            )


def token_count(value: Any) -> int | None:
    """A whole, non-negative token figure, or None for anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    if value < 0 or int(value) != value:
        return None
    return int(value)


def compaction_event(
    *,
    trigger: Any,
    native_type: str,
    tokens_before: Any = None,
    tokens_after: Any = None,
    compaction_ref: Any = None,
) -> NormalizedEvent:
    """One ``context.compacted`` event. No summary text is ever carried.

    A count the harness did not state, and the engine could not read, is
    left out of the payload; it is never estimated.
    """
    payload: dict[str, Any] = {
        "trigger": trigger if trigger in COMPACTION_TRIGGERS else "unknown",
    }
    before = token_count(tokens_before)
    after = token_count(tokens_after)
    if before is not None:
        payload["tokens_before"] = before
    if after is not None:
        payload["tokens_after"] = after
    if isinstance(compaction_ref, str) and compaction_ref:
        payload["compaction_ref"] = compaction_ref
    return NormalizedEvent("context.compacted", payload, native_type)


def usage_event(
    tokens: Mapping[str, Any],
    native_type: str,
    *,
    scope: str,
    context_tokens: Any = None,
    context_window: Any = None,
) -> NormalizedEvent:
    """One ``usage`` event carrying the context-meter fields (Feature #95).

    ``scope`` says what ``tokens`` measures. ``request`` is one model request
    of the chat itself, the only scope the context meter reads. ``turn`` is a
    whole-turn total and ``subagent`` is a request made by a delegated agent;
    neither is the size of the chat's context, so neither carries
    ``context_tokens``.
    """
    payload: dict[str, Any] = {"tokens": dict(tokens), "scope": scope}
    size = token_count(context_tokens)
    window = token_count(context_window)
    if scope == "request" and size is not None:
        payload["context_tokens"] = size
    if window:
        payload["context_window"] = window
    return NormalizedEvent("usage", payload, native_type)


@dataclass(frozen=True)
class InterruptResult:
    acknowledged: bool
    detail: str | None = None


# The three answers to a live steer (decision #496). ``accepted``: the
# harness took the text for the exact running turn. That only reserves it:
# the turn reads it at its next model request, and a turn that ends first
# never does, so only the turn's record (or the harness reporting the input
# item) proves it was read. ``declined``: the harness refused it, or the
# adapter never sent it, so the message can safely wait for the next turn.
# ``uncertain``: it may have been sent and the answer was lost or did not
# name the turn; only the turn's record can say.
STEER_ACCEPTED = "accepted"
STEER_DECLINED = "declined"
STEER_UNCERTAIN = "uncertain"
# ``deferred``: nothing was sent, and the turn cannot take input at this
# moment but may later in the same turn (Claude between tool calls). The
# claim is released as if it never happened, and steering stays open.
STEER_DEFERRED = "deferred"


@dataclass(frozen=True)
class SteerResult:
    outcome: str
    detail: str | None = None
    # True when the refusal says the harness has no steering at all, not
    # that this one turn could not take the message.
    unsupported: bool = False


@dataclass(frozen=True)
class SteerTaken:
    """Stream marker: the running turn read the input sent as ``client_ref``.

    Yielded by ``stream`` in native order, only for a client reference this
    adapter steered into the turn. It is never persisted as an event.
    """

    client_ref: str


@dataclass(frozen=True)
class TurnInputs:
    """The user inputs the harness's own record holds for one exact turn.

    ``inputs`` lists (client reference or None, text) in record order.
    ``status`` is the native turn status; ``full`` says the record lists
    every item rather than a summary; ``latest`` says no later turn exists;
    ``elsewhere`` holds client references other turns of the session
    recorded. Absence proves nothing unless the record is complete.
    """

    status: str | None
    full: bool
    latest: bool
    inputs: tuple[tuple[str | None, str], ...]
    elsewhere: frozenset[str] = frozenset()


@dataclass(frozen=True)
class SessionInspection:
    session_ref: str
    exists: bool
    state: str
    worktree: Path | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ReconcileResult:
    outcome: str
    proven: bool
    detail: str
    interrupt_evidence: str | None = None

    def __post_init__(self) -> None:
        if self.outcome not in RECONCILE_OUTCOMES:
            raise ValueError(f"unknown reconciliation outcome: {self.outcome}")
        if self.outcome == "unknown" and self.proven:
            raise ValueError("an unknown adapter outcome cannot be proven")
        if self.outcome == "cancelled":
            if self.interrupt_evidence not in INTERRUPT_EVIDENCE:
                raise ValueError(
                    "cancelled reconciliation requires structured native or "
                    "operator evidence"
                )
        elif self.interrupt_evidence is not None:
            raise ValueError(
                "interrupt evidence is valid only for cancelled reconciliation"
            )


class ConversationAdapter(abc.ABC):
    """The only harness surface the broker consumes."""

    harness: str
    # True when the harness has a confirmed way to compact a stored session
    # on request (Feature #95). The chat shows the compact button only then.
    manual_compaction = False
    # True when the harness accepts the auto-compaction trigger as a token
    # count at launch (Feature #95, spec #275): the broker then passes the
    # harness's trigger in ``ConversationContext.compact_window``. The
    # others get nothing and are compacted by the engine between turns.
    compact_window_native = False
    # True when the harness can add input to its running turn on request
    # (decision #496). The broker then offers a queued message to ``steer``
    # instead of holding it for the next turn; every other adapter keeps the
    # queue.
    live_steering = False

    def __init__(self, manifest: Mapping[str, Any]) -> None:
        self.manifest = dict(manifest)
        self.capabilities = AdapterCapabilities.from_manifest(manifest)

    def compact(
        self,
        session_ref: str,
        context: ConversationContext,
    ) -> NativeTurn:
        """Ask the harness to compact ``session_ref`` now.

        The returned turn is streamed like any other. It yields the
        compaction the harness reports, tagged ``manual``, and ends with a
        terminal event: ``run.failed`` when the harness refused or the
        request broke, ``run.completed`` otherwise, with or without a
        reported compaction. The wait for a report is bounded.
        """
        raise AdapterError(
            "HARNESS_COMPACT_UNSUPPORTED",
            f"{self.harness} has no confirmed manual compaction trigger",
        )

    @abc.abstractmethod
    def probe(self) -> ProbeResult:
        raise NotImplementedError

    @abc.abstractmethod
    def start(self, context: ConversationContext, message: str) -> NativeTurn:
        raise NotImplementedError

    @abc.abstractmethod
    def resume(
        self,
        session_ref: str,
        context: ConversationContext,
        message: str,
    ) -> NativeTurn:
        raise NotImplementedError

    @abc.abstractmethod
    def stream(self, turn: NativeTurn) -> Iterator[NormalizedEvent]:
        raise NotImplementedError

    def attach(self, turn: NativeTurn) -> Iterator[NormalizedEvent]:
        """Re-observe a live native turn that no longer has a pipe.

        A harness that writes a durable native transcript can hand the broker
        the same normalized stream after a restart; the rest reconcile.
        """
        raise AdapterError(
            "HARNESS_ATTACH_UNSUPPORTED",
            f"{self.harness} cannot attach to a running native turn",
        )

    def recovered_events(
        self,
        turn: NativeTurn,
        context: ConversationContext,
    ) -> list[NormalizedEvent]:
        """Events a recovered turn left on a durable channel, for a run the
        broker reconciles instead of streaming. Only a manual compaction is
        asked: its marker would otherwise be lost with the pipe."""
        return []

    @abc.abstractmethod
    def interrupt(self, turn: NativeTurn) -> InterruptResult:
        raise NotImplementedError

    def steer(
        self,
        turn: NativeTurn,
        message: str,
        *,
        client_ref: str,
    ) -> SteerResult:
        """Add ``message`` to the exact running ``turn``; never start one."""
        return SteerResult(
            STEER_DECLINED,
            f"{self.harness} has no live steering",
            unsupported=True,
        )

    def steer_ref(self, message_id: int) -> str:
        """A fresh client reference for one steer of ``message_id``.

        Stored durably before anything is sent and used once. It is the id
        the harness's own record names the input by.
        """
        return f"subfloor-steer-{message_id}-{uuid.uuid4().hex[:12]}"

    def steer_window(self, turn: NativeTurn) -> bool:
        """Whether ``turn`` can take input now; checked before any claim.

        A closed window claims nothing and declines nothing, so a later
        opening in the same turn is not lost.
        """
        return True

    def steer_pending(self, turn: NativeTurn) -> bool:
        """Whether input written into ``turn`` may still be read by its
        living process, so the turn is not over even after a result."""
        return False

    def turn_inputs(
        self,
        turn: NativeTurn,
        context: ConversationContext,
    ) -> TurnInputs | None:
        """What the harness recorded as the exact ``turn``'s user inputs.

        None when the harness cannot say; the caller then has no evidence
        either way.
        """
        return None

    @abc.abstractmethod
    def inspect(
        self,
        session_ref: str,
        context: ConversationContext,
    ) -> SessionInspection:
        raise NotImplementedError

    @abc.abstractmethod
    def reconcile(
        self,
        turn: NativeTurn,
        context: ConversationContext,
    ) -> ReconcileResult:
        raise NotImplementedError

    def _probe_result(self, observed_version: str) -> ProbeResult:
        match = SEMVER_TOKEN.search(observed_version)
        if match is None:
            conversation = self.manifest.get("conversation") or {}
            checked = checked_version_compatibility(
                harness=self.harness,
                compatibility=conversation,
                version=conversation.get("verified_cli_version"),
            )
            return ProbeResult(
                harness=self.harness,
                version=observed_version,
                minimum_version=checked.minimum_version,
                capabilities=self.capabilities,
                maximum_version_exclusive=checked.maximum_version_exclusive,
                verified_version=checked.verified_version,
                compatibility="non-semver",
            )
        result = checked_probe_result(
            harness=self.harness,
            manifest=self.manifest,
            capabilities=self.capabilities,
            version=match.group(2),
        )
        if match.group(1) != match.group(2):
            return replace(
                result,
                version=match.group(1),
                compatibility=(
                    "prerelease-unverified"
                    if result.compatibility == "verified"
                    else result.compatibility
                ),
            )
        if (
            result.compatibility == "verified"
            and observed_version != MAINTAINED_OBSERVED_VERSIONS.get(self.harness)
        ):
            return replace(
                result,
                version=observed_version,
                compatibility="custom-unverified",
            )
        return result


class HttpTransport(Protocol):
    def request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> Any: ...

    def stream(
        self,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
    ) -> Iterable[Mapping[str, Any]]: ...


class _SSEIterator:
    """Decode one SSE response while allowing another thread to close it."""

    def __init__(self, response: Any) -> None:
        self.response = response
        self.lines = iter(response)
        self.data: list[str] = []
        self.closed = False

    def __iter__(self) -> _SSEIterator:
        return self

    def __next__(self) -> Mapping[str, Any]:
        while not self.closed:
            raw_line = next(self.lines)
            line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("data:"):
                self.data.append(line[5:].lstrip())
                continue
            if line or not self.data:
                continue
            encoded = "\n".join(self.data)
            self.data.clear()
            try:
                value = json.loads(encoded)
            except json.JSONDecodeError as exc:
                raise AdapterError(
                    "HARNESS_PROTOCOL_ERROR",
                    "SSE event contained invalid JSON",
                ) from exc
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except json.JSONDecodeError as exc:
                    raise AdapterError("HARNESS_PROTOCOL_ERROR", "invalid encoded SSE event") from exc
            if isinstance(value, dict):
                return value
        raise StopIteration

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.response.close()


class UrlHttpTransport:
    """Small JSON + SSE transport for the loopback OpenCode server."""

    def __init__(
        self,
        endpoint: str,
        *,
        username: str = "opencode",
        password: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.timeout = timeout
        self.headers = {"Accept": "application/json"}
        if password is not None:
            token = base64.b64encode(
                f"{username}:{password}".encode()
            ).decode()
            self.headers["Authorization"] = f"Basic {token}"

    def _url(
        self,
        path: str,
        query: Mapping[str, str] | None,
    ) -> str:
        suffix = urllib.parse.urlencode(query or {})
        return f"{self.endpoint}{path}" + (f"?{suffix}" if suffix else "")

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> Any:
        data = None if body is None else json.dumps(body).encode()
        headers = dict(self.headers)
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self._url(path, query),
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(
                request, timeout=self.timeout
            ) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            code = (
                "HARNESS_SESSION_LOST"
                if exc.code == 404
                else "HARNESS_PROTOCOL_ERROR"
            )
            raise AdapterError(
                code,
                f"{method} {path} returned HTTP {exc.code}",
                retryable=exc.code >= 500,
            ) from exc
        except OSError as exc:
            raise AdapterError(
                "HARNESS_UNAVAILABLE",
                f"{method} {path} failed: {exc}",
                retryable=True,
            ) from exc
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise AdapterError(
                "HARNESS_PROTOCOL_ERROR",
                f"{method} {path} returned invalid JSON",
            ) from exc

    def stream(
        self,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
    ) -> Iterable[Mapping[str, Any]]:
        headers = dict(self.headers)
        headers["Accept"] = "text/event-stream"
        request = urllib.request.Request(
            self._url(path, query),
            headers=headers,
        )
        try:
            response = urllib.request.urlopen(request, timeout=self.timeout)
        except OSError as exc:
            raise AdapterError(
                "HARNESS_UNAVAILABLE",
                f"GET {path} stream failed: {exc}",
                retryable=True,
            ) from exc

        return _SSEIterator(response)


class ProcessRunner(Protocol):
    # ``stdin_pipe=True`` is passed only by a launch that writes its input
    # (Claude stream-json); every other launch calls without it.
    def spawn(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
    ) -> Any: ...


def signal_owned_process(process: Any, value: signal.Signals) -> None:
    """Signal the complete turn-owned process group, with a narrow fallback."""
    process_group = getattr(process, "_sc_conversation_process_group", None)
    if isinstance(process_group, int) and process_group > 0:
        try:
            os.killpg(process_group, value)
            return
        except ProcessLookupError:
            return
        except OSError:
            pass
    if value == signal.SIGTERM:
        terminate = getattr(process, "terminate", None)
        if callable(terminate):
            terminate()
            return
    if value == signal.SIGKILL:
        kill = getattr(process, "kill", None)
        if callable(kill):
            kill()
            return
    send_signal = getattr(process, "send_signal", None)
    if callable(send_signal):
        send_signal(value)


def owned_process_group_alive(process: Any) -> bool:
    process_group = getattr(process, "_sc_conversation_process_group", None)
    if not isinstance(process_group, int) or process_group <= 0:
        return False
    try:
        os.killpg(process_group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def cleanup_owned_process(process: Any, timeout: float) -> None:
    """Apply the shared TERM/KILL cleanup ladder to an owned subprocess."""
    poll = getattr(process, "poll", None)
    running = callable(poll) and poll() is None
    if running or owned_process_group_alive(process):
        signal_owned_process(process, signal.SIGTERM)
    wait = getattr(process, "wait", None)
    if not callable(wait):
        return
    try:
        wait(timeout=min(timeout, 1.0))
    except TypeError:
        wait()
    except subprocess.TimeoutExpired:
        pass
    if owned_process_group_alive(process):
        signal_owned_process(process, signal.SIGKILL)
    elif callable(poll) and poll() is None:
        signal_owned_process(process, signal.SIGKILL)
    try:
        wait(timeout=1.0)
    except (TypeError, subprocess.TimeoutExpired):
        pass


class SubprocessRunner:
    def __init__(self, *, start_new_session: bool = True) -> None:
        self.start_new_session = start_new_session

    def spawn(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        stdin_pipe: bool = False,
    ) -> subprocess.Popen[str]:
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.PIPE if stdin_pipe else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            start_new_session=self.start_new_session,
        )
        if self.start_new_session:
            process.__dict__["_sc_conversation_process_group"] = process.pid
            cleanup_done = threading.Event()
            process.__dict__["_sc_conversation_cleanup_done"] = cleanup_done

            def reap_owned_group() -> None:
                try:
                    process.wait()
                    cleanup_owned_process(process, 1.0)
                except (OSError, subprocess.SubprocessError):
                    return
                finally:
                    cleanup_done.set()

            threading.Thread(
                target=reap_owned_group,
                name=f"conversation-process-group-{process.pid}",
                daemon=True,
            ).start()
        captured: list[str] = []

        def drain_stderr() -> None:
            stderr = process.stderr
            if stderr is None:
                return
            remaining = 16384
            for line in stderr:
                if remaining <= 0:
                    continue
                chunk = line[:remaining]
                captured.append(chunk)
                remaining -= len(chunk)

        setattr(process, "_sc_conversation_stderr", captured)
        threading.Thread(
            target=drain_stderr,
            name="conversation-stderr-drain",
            daemon=True,
        ).start()
        return process


def load_manifest(harness: str) -> dict[str, Any]:
    path = ADAPTERS / harness / "adapter.json"
    if not path.is_file():
        raise AdapterError(
            "HARNESS_CONVERSATION_UNSUPPORTED",
            f"harness has no adapter manifest: {harness}",
        )
    try:
        manifest = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise AdapterError(
            "HARNESS_MANIFEST_INVALID",
            f"cannot read adapter manifest for {harness}",
        ) from exc
    conversation = manifest.get("conversation") or {}
    if conversation.get("contract_version") != 1:
        raise AdapterError(
            "HARNESS_MANIFEST_INVALID",
            f"harness has no supported conversation contract: {harness}",
        )
    compatibility = {
        "minimum_cli_version": conversation.get("minimum_cli_version"),
        "maximum_cli_version_exclusive": conversation.get(
            "maximum_cli_version_exclusive"
        ),
        "verified_cli_version": conversation.get("verified_cli_version"),
    }
    missing = [
        key
        for key, value in compatibility.items()
        if not isinstance(value, str) or not value
    ]
    if missing:
        raise AdapterError(
            "HARNESS_MANIFEST_INVALID",
            f"harness compatibility manifest is missing "
            f"{', '.join(missing)}: {harness}",
        )
    declared_events = frozenset(conversation.get("normalized_events") or ())
    if declared_events != NORMALIZED_EVENTS:
        raise AdapterError(
            "HARNESS_MANIFEST_INVALID",
            f"harness normalized event vocabulary is incomplete: {harness}",
        )
    if not conversation.get("capabilities", {}).get("exact_session_resume"):
        raise AdapterError(
            "HARNESS_RESUME_UNSUPPORTED",
            f"harness cannot resume an exact session: {harness}",
        )
    return manifest


def managed_mcp_launch_args(manifest: Mapping[str, Any], context: ConversationContext | None = None) -> list[str]:
    """Resolve browser-native argv through the canonical launch MCP seam."""
    from run import managed_mcp_injection

    managed = managed_mcp_injection(dict(manifest),
        context.env.get("SC_SHELL_SHORTNAME") if context else None,
        sandbox=bool(context.env.get("SC_SANDBOX")) if context else None)
    return list((managed or {}).get("launch_args") or [])


def command_version(argv: list[str]) -> str:
    try:
        result = subprocess.run(
            argv,
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AdapterError(
            "HARNESS_UNAVAILABLE",
            f"cannot probe {' '.join(argv)}: {exc}",
            retryable=True,
        ) from exc
    output = (result.stdout or result.stderr or "").strip().splitlines()
    if not output:
        raise AdapterError(
            "HARNESS_PROTOCOL_ERROR",
            f"version probe returned no output: {' '.join(argv)}",
        )
    return output[0].strip()


def version_tuple(version: str) -> tuple[int, int, int, int, int]:
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:rc(\d+))?", version)
    if not match:
        raise AdapterError(
            "HARNESS_PROTOCOL_ERROR",
            f"invalid harness version: {version}",
        )
    major, minor, patch, release_candidate = match.groups()
    return (
        int(major),
        int(minor),
        int(patch),
        0 if release_candidate is not None else 1,
        int(release_candidate or 0),
    )


def ensure_nonempty_message(message: str) -> str:
    if not isinstance(message, str) or not message.strip():
        raise AdapterError(
            "HARNESS_MESSAGE_INVALID",
            "conversation message must contain text",
        )
    return message


def ensure_exact_session(expected: str, actual: Any) -> str:
    if not isinstance(actual, str) or not actual:
        raise AdapterError(
            "HARNESS_PROTOCOL_ERROR",
            "harness returned no native session reference",
        )
    if actual != expected:
        raise AdapterError(
            "HARNESS_SESSION_MISMATCH",
            f"requested session {expected}, harness returned {actual}",
        )
    return actual


def merged_env(
    manifest: Mapping[str, Any],
    context: ConversationContext,
) -> dict[str, str]:
    streamable = (manifest.get("mcp") or {}).get("streamable_http") or {}
    managed_env = {}
    if streamable.get("workspace_trust_env"):
        from run import managed_mcp_environment, managed_mcp_injection

        managed = managed_mcp_injection(
            dict(manifest),
            context.env.get("SC_SHELL_SHORTNAME"),
            sandbox=bool(context.env.get("SC_SANDBOX")),
        )
        managed_env = managed_mcp_environment(
            dict(manifest), managed, headless=True
        )
    return {
        **os.environ,
        **{str(k): str(v) for k, v in manifest.get("env", {}).items()},
        **managed_env,
        **{str(k): str(v) for k, v in context.env.items()},
    }


def terminal_outcome(event_type: str) -> str:
    return {
        "run.completed": "succeeded",
        "run.failed": "failed",
        "run.interrupted": "cancelled",
    }[event_type]
