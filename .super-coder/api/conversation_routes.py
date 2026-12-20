"""Browser-native conversation HTTP resources (Feature #24).

The localhost operator is the only actor for conversations.
Browser mutations additionally prove same-origin.  Native harness session and
run references remain server-side; projections and SSE expose normalized
conversation data only.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import http.client
import io
import json
import math
import os
import re
import signal
import stat
import sys
import time
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse, urlsplit

ENGINE = Path(__file__).resolve().parents[1]
REPO_ROOT = ENGINE.parent
SCRIPTS = ENGINE / "scripts"
sys.path.insert(0, str(SCRIPTS))
if str(ENGINE / "api") not in sys.path:
    sys.path.insert(0, str(ENGINE / "api"))

import active_chat_registry
import browser_gate
import compaction_settings
import conversation_broker
import conversation_compaction
import conversation_events
import conversation_git_targets
import conversation_uploads
import db_driver
import instance_state
import model_catalog
import route_bindings
import run as run_mod
from conversation_adapters import ADAPTER_TYPES

# Server startup owns the ordinary active_database_path gate before routing.
DB_PATH = instance_state.maintenance_database_path(ENGINE)

# Injection seam for the one signal this module sends: SIGINT to a lingering
# turn's process group.  Mirrors the reaper's ``signal_group`` constructor arg.
_SIGNAL_GROUP = os.killpg

_ALLOWED_HOST_SET = frozenset(("127.0.0.1", "localhost", "::1"))
# The confusion every shell-facing browser refusal prevents, named first
# (Feature #91 E5/E6); server.py reuses it for the browser profile routes.
BROWSER_OWNERSHIP_CONFUSION = browser_gate.BROWSER_OWNERSHIP_CONFUSION
_BROWSER_HARNESSES = tuple(sorted(ADAPTER_TYPES))
_BROWSER_HARNESS_SQL = ",".join("?" for _ in _BROWSER_HARNESSES)
_CONVERSATION_STATES = frozenset(
    ("idle", "queued", "running", "waiting", "error", "closed")
)
_ID = re.compile(r"^cv_[0-9a-f]{32}$")
_DETAIL_PATH = re.compile(r"^/api/conversations/(cv_[0-9a-f]{32})$")
_MESSAGES_PATH = re.compile(r"^/api/conversations/(cv_[0-9a-f]{32})/messages$")
_TRANSCRIPT_PATH = re.compile(
    r"^/api/conversations/(cv_[0-9a-f]{32})/transcript$"
)
_SOURCE_PATH = re.compile(r"^/api/conversations/(cv_[0-9a-f]{32})/source$")
_FILE_PATH = re.compile(r"^/api/conversations/(cv_[0-9a-f]{32})/file/(.+)$")
_UPLOADS_PATH = re.compile(
    r"^/api/conversations/(cv_[0-9a-f]{32})/uploads$"
)
_EVENTS_PATH = re.compile(r"^/api/conversations/(cv_[0-9a-f]{32})/events$")
_COMPACTIONS_PATH = re.compile(
    r"^/api/conversations/(cv_[0-9a-f]{32})/compactions$"
)
_INTERRUPTIONS_PATH = re.compile(
    r"^/api/conversations/(cv_[0-9a-f]{32})/interruptions$"
)
_SENSITIVE_EVENT_KEYS = frozenset(
    (
        "api_key",
        "authorization",
        "credential",
        "credentials",
        "harness_session_ref",
        "analysis",
        "native_type",
        "native_session",
        "process_ref",
        "run_ref",
        "secret",
        "session_id",
        "session_ref",
        "thinking",
        "threadid",
        "token",
        "turnid",
        "reasoning",
    )
)
SSE_HEARTBEAT_SECONDS = 15.0
SSE_BATCH = 200
TRANSCRIPT_PAGE_TURNS = 20
TRANSCRIPT_MAX_TURNS = TRANSCRIPT_PAGE_TURNS
TRANSCRIPT_MAX_SOURCE_EVENTS = 20_000
TRANSCRIPT_MAX_SOURCE_BYTES = 8 * 1024 * 1024
TRANSCRIPT_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
TRANSCRIPT_PROJECTION_VERSION = 3
TRANSCRIPT_MAX_WARNINGS = 20
# Prompts the default page shows below its window: the newest reply's owner.
TRANSCRIPT_MAX_PROMOTED = 1
TRANSCRIPT_MAX_ACTIVITY_LABEL_BYTES = 1024
SOURCE_MAX_BYTES = 512 * 1024
UPLOAD_MAX_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class TranscriptLimits:
    max_turns: int = TRANSCRIPT_MAX_TURNS
    max_source_events: int = TRANSCRIPT_MAX_SOURCE_EVENTS
    max_source_bytes: int = TRANSCRIPT_MAX_SOURCE_BYTES
    max_response_bytes: int = TRANSCRIPT_MAX_RESPONSE_BYTES

    def __post_init__(self) -> None:
        if min(
            self.max_turns,
            self.max_source_events,
            self.max_source_bytes,
            self.max_response_bytes,
        ) <= 0:
            raise ValueError("transcript limits must be positive")


DEFAULT_TRANSCRIPT_LIMITS = TranscriptLimits()


class ApiError(RuntimeError):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: dict | None = None,
    ) -> None:
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}
        super().__init__(f"{code}: {message}")


def _db():
    return db_driver.connect(str(DB_PATH))


def _json(status: int, obj, headers=None):
    return (
        status,
        [
            ("Content-Type", "application/json"),
            ("Cache-Control", "no-store"),
            *list(headers or []),
        ],
        json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode(),
    )


def _err(
    status: int,
    code: str,
    message: str,
    details: dict | None = None,
    headers=None,
):
    return _json(
        status,
        {"error": {"code": code, "message": message, "details": details or {}}},
        headers,
    )


def _api_error(exc: ApiError):
    return _err(exc.status, exc.code, exc.message, exc.details)


def _parse_headers(headers_raw: str):
    return http.client.parse_headers(io.BytesIO(headers_raw.encode("latin-1")))


def _host_ok(headers) -> bool:
    host = (headers.get("Host") or "").strip()
    if host.startswith("["):
        host = host[1:].split("]", 1)[0]
    elif ":" in host:
        host = host.rsplit(":", 1)[0]
    return host in _ALLOWED_HOST_SET


def _same_origin_as_host(origin: str, host: str) -> bool:
    parsed = urlparse(origin)
    return (
        parsed.scheme in ("http", "https")
        and not (parsed.path or parsed.params or parsed.query or parsed.fragment)
        and parsed.netloc == host
    )


def _mutation_site_ok(headers) -> bool:
    origin = headers.get("Origin")
    if origin and not _same_origin_as_host(origin, headers.get("Host") or ""):
        return False
    return headers.get("Sec-Fetch-Site") in (None, "same-origin", "none")


def _operator(con, headers) -> dict:
    authz = headers.get("Authorization") or ""
    if authz:
        if authz[:7].lower() != "bearer " or not authz[7:].strip():
            raise ApiError(401, "UNAUTHORIZED", "invalid Authorization header")
        shell = con.execute(
            "SELECT shell_id FROM shells WHERE api_key=? AND COALESCE(is_deleted,0)=0",
            (authz[7:].strip(),),
        ).fetchone()
        if shell is None:
            raise ApiError(
                401,
                "UNAUTHORIZED",
                "the presented Bearer token matches no shell",
            )
        raise ApiError(
            403,
            "OPERATOR_REQUIRED",
            f"{BROWSER_OWNERSHIP_CONFUSION}: conversations are owned by the "
            "browser operator",
        )
    # No Authorization header proves nothing (Feature #94): the operator is
    # the user a verified session cookie belongs to, and nobody else.
    session = browser_gate.operator_session(
        headers,
        lambda user_id: con.execute(
            "SELECT 1 FROM users WHERE user_id=? AND is_active=1", (user_id,)
        ).fetchone() is not None,
    )
    row = None if session is None else con.execute(
        "SELECT user_id,username FROM users WHERE user_id=?",
        (session["user_id"],),
    ).fetchone()
    if row is None:
        payload = browser_gate.sign_in_required_payload()["error"]
        raise ApiError(401, payload["code"], payload["message"], payload["details"])
    return {"user_id": int(row["user_id"]), "username": row["username"]}


def _body(raw: bytes) -> dict:
    try:
        value = json.loads(raw) if raw else {}
    except (UnicodeDecodeError, ValueError) as exc:
        raise ApiError(400, "BAD_JSON", "request body is not valid JSON") from exc
    if not isinstance(value, dict):
        raise ApiError(400, "BAD_JSON", "request body must be a JSON object")
    return value


def _only_fields(body: dict, allowed: set[str]) -> None:
    unknown = sorted(set(body) - allowed)
    if unknown:
        raise ApiError(
            422,
            "VALIDATION_ERROR",
            "unknown field(s): " + ", ".join(unknown),
            {"fields": unknown},
        )


def _integer(value, name: str) -> int:
    if isinstance(value, bool):
        raise ApiError(422, "VALIDATION_ERROR", f"{name} must be an integer")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ApiError(422, "VALIDATION_ERROR", f"{name} must be an integer") from exc


def _nonblank(
    value,
    name: str,
    *,
    maximum: int = 255,
    optional: bool = False,
) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ApiError(422, "VALIDATION_ERROR", f"{name} must be a nonblank string")
    value = value.strip()
    if len(value) > maximum:
        raise ApiError(
            422,
            "VALIDATION_ERROR",
            f"{name} must be at most {maximum} characters",
        )
    return value


def _idempotency_key(headers) -> str:
    key = headers.get("Idempotency-Key")
    if not isinstance(key, str) or not key.strip():
        raise ApiError(
            422,
            "IDEMPOTENCY_KEY_REQUIRED",
            "Idempotency-Key header is required for this mutation",
        )
    key = key.strip()
    if len(key) > 255:
        raise ApiError(
            422,
            "IDEMPOTENCY_KEY_INVALID",
            "Idempotency-Key must be at most 255 characters",
        )
    return key


def _request_hash(body: dict) -> str:
    encoded = json.dumps(
        body,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def _cursor_encode(value: dict) -> str:
    raw = json.dumps(value, separators=(",", ":"), sort_keys=True).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _cursor_decode(raw: str, kind: str) -> dict:
    try:
        padding = "=" * (-len(raw) % 4)
        value = json.loads(base64.urlsafe_b64decode(raw + padding))
    except Exception as exc:
        raise ApiError(422, "CURSOR_INVALID", f"invalid {kind} cursor") from exc
    if not isinstance(value, dict) or value.get("v") != 1:
        raise ApiError(422, "CURSOR_INVALID", f"invalid {kind} cursor")
    return value


def _single_cursor(query, kind: str) -> str | None:
    values = query.get("cursor")
    if values is None:
        return None
    if len(values) != 1 or not values[0]:
        raise ApiError(422, "CURSOR_INVALID", f"invalid {kind} cursor")
    return values[0]


def _limit(query, *, default: int = 50, maximum: int = 200) -> int:
    raw = query.get("limit", [str(default)])[0]
    value = _integer(raw, "limit")
    if not 1 <= value <= maximum:
        raise ApiError(
            422,
            "VALIDATION_ERROR",
            f"limit must be between 1 and {maximum}",
        )
    return value


def _strict_boolean(query, name: str) -> bool | None:
    values = query.get(name)
    if values is None:
        return None
    if len(values) != 1 or values[0] not in ("true", "false"):
        raise ApiError(
            422,
            "VALIDATION_ERROR",
            f"{name} must be exactly one lowercase true or false value",
        )
    return values[0] == "true"


def _append_event(
    con,
    conversation_id: str,
    event_type: str,
    payload: dict,
    *,
    message_id: int | None = None,
    run_id: int | None = None,
) -> int:
    sequence = int(
        con.execute(
            "SELECT COALESCE(MAX(sequence),0)+1 FROM conversation_events "
            "WHERE conversation_id=?",
            (conversation_id,),
        ).fetchone()[0]
    )
    con.execute(
        "INSERT INTO conversation_events "
        "(conversation_id,sequence,event_type,payload,message_id,run_id) "
        "VALUES (?,?,?,?,?,?)",
        (
            conversation_id,
            sequence,
            conversation_events.require_event_type(event_type),
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            message_id,
            run_id,
        ),
    )
    return sequence


# A close request only counts until the conversation is next reopened: every
# reader of conversation.close.requested events pins to sequences after the
# latest conversation.reopened event, so a pre-reopen close request cannot
# strand or re-close a reopened chat.  The broker's claim/finish queries
# apply the same scoping.
# A Sprint chat is "managed" only while its sprint can still deliver into it:
# armed and paused lifecycles route wakes and hold resumable context, so the
# GUI keeps chat lifecycle in engine hands.  Once the sprint reaches a
# terminal lifecycle the chat is an ordinary leftover the operator may close
# (reopen stays scope-blocked — see SPRINT_CONVERSATION_MANAGED).
_SPRINT_MANAGED_COLUMN = (
    "EXISTS(SELECT 1 FROM sprint_participant_conversations link"
    " JOIN sprint_participants p"
    " ON p.participant_id=link.sprint_participant_id"
    " JOIN sprints sp ON sp.sprint_id=p.sprint_id"
    " WHERE link.conversation_id=c.conversation_id"
    " AND sp.lifecycle IN ('armed','paused')) AS sprint_managed"
)

# The registry row is the authority for "a native process still holds this
# chat".  Joining it into the conversation read keeps the process projection at
# zero extra queries; only the /proc identity check costs anything.
_REGISTRY_PROCESS_COLUMNS = (
    "reg.process_pid AS registry_pid,"
    "reg.process_start_ticks AS registry_start_ticks,"
    "reg.updated_at AS registry_updated_at,"
)

_REGISTRY_PROCESS_JOIN = (
    " LEFT JOIN active_shell_chats reg"
    " ON reg.shell_id=c.shell_id AND reg.chat_id=c.conversation_id"
)

# The harness's saved compaction settings (spec #275), joined into the chat
# row so the transcript projection's meter reads them without a read of its
# own. NULL columns mean "not saved": the environment and defaults apply.
_COMPACTION_SETTINGS_COLUMNS = "".join(
    f"ccs.{column} AS compaction_{column},"
    for column in compaction_settings.SAVED_COLUMNS
)

_COMPACTION_SETTINGS_JOIN = (
    " LEFT JOIN chat_compaction_settings ccs ON ccs.harness=c.harness"
)

_CLOSE_REQUESTED_AFTER_REOPEN = (
    "requested.event_type='conversation.close.requested' "
    "AND requested.sequence>COALESCE("
    "(SELECT MAX(reopened.sequence) FROM conversation_events reopened "
    "WHERE reopened.conversation_id=requested.conversation_id "
    "AND reopened.event_type='conversation.reopened'),0)"
)


def _conversation_row(con, conversation_id: str, owner_user_id: int):
    return con.execute(
        "SELECT c.conversation_id,c.shell_id,c.owner_user_id,c.harness,"
        "c.provider,c.model,c.effort,c.route_contract_version,c.route_binding,"
        "c.worktree,c.state,c.title,c.starred,"
        "c.conversation_scope,c.created_at,"
        "c.last_activity_at,c.closed_at,c.version,c.harness_session_ref,"
        "s.display_name,s.shortname,"
        "CASE WHEN c.state!='closed' THEN ("
        " SELECT requested.created_at FROM conversation_events requested "
        " WHERE requested.conversation_id=c.conversation_id "
        " AND " + _CLOSE_REQUESTED_AFTER_REOPEN +
        " ORDER BY requested.sequence DESC LIMIT 1"
        ") END AS close_requested_at,"
        "(SELECT COUNT(*) FROM conversation_messages queued "
        " WHERE queued.conversation_id=c.conversation_id "
        " AND queued.message_kind!='control' "
        " AND queued.state IN ('accepted','queued')) AS queued_count,"
        "(SELECT MAX(m.message_id) FROM conversation_messages m "
        " WHERE m.conversation_id=c.conversation_id "
        " AND " + conversation_compaction.manual_compact_sql("m") +
        " AND m.state IN ('accepted','queued','running')) "
        "AS pending_compaction_message_id,"
        "(SELECT active.run_id FROM conversation_runs active "
        " WHERE active.conversation_id=c.conversation_id "
        " AND active.state IN ('leased','starting','running') "
        " ORDER BY active.run_id DESC LIMIT 1) AS active_run_id,"
        + _REGISTRY_PROCESS_COLUMNS
        + _COMPACTION_SETTINGS_COLUMNS
        + _SPRINT_MANAGED_COLUMN
        + " FROM conversations c JOIN shells s ON s.shell_id=c.shell_id "
        + _REGISTRY_PROCESS_JOIN
        + _COMPACTION_SETTINGS_JOIN
        + " WHERE c.conversation_id=? AND c.owner_user_id=? "
        f"AND c.harness IN ({_BROWSER_HARNESS_SQL})",
        (conversation_id, owner_user_id, *_BROWSER_HARNESSES),
    ).fetchone()


def _process_projection(row) -> dict:
    """Name the native process the registry still links to this chat.

    ``lingering`` is the incident this exists for: a process that outlived the
    turn the GUI already shows as finished.  Nothing alive stays nameless.
    """
    pid = row["registry_pid"]
    start_ticks = row["registry_start_ticks"]
    alive = pid is not None and start_ticks is not None and (
        active_chat_registry.has_live_process(
            active_chat_registry.ActiveChat(
                int(row["shell_id"]),
                row["conversation_id"],
                row["state"],
                int(pid),
                int(start_ticks),
            )
        )
    )
    return {
        "pid": int(pid) if pid is not None else None,
        "start_ticks": int(start_ticks) if start_ticks is not None else None,
        "alive": alive,
        "lingering": alive and row["state"] not in ("queued", "running"),
        "since": row["registry_updated_at"],
    }


def _manual_compaction_supported(harness: str) -> bool:
    """True when the harness's adapter has a confirmed manual trigger."""
    return bool(getattr(ADAPTER_TYPES.get(harness), "manual_compaction", False))


def _compaction_controls(row) -> dict:
    """What the compact button needs: whether to show it and whether it is on.

    ``supported`` is the harness; ``available`` adds a stored session to
    compact and an open chat, and is what shows the button. ``enabled`` is
    false while a turn or an earlier request is in flight: the button is
    then greyed out, and the server refuses a press for the same reason.
    """
    supported = _manual_compaction_supported(row["harness"])
    pending = row["pending_compaction_message_id"]
    available = (
        supported
        and bool(row["harness_session_ref"])
        and row["state"] != "closed"
    )
    busy = (
        row["state"] in ("queued", "running", "waiting")
        or row["active_run_id"] is not None
        or pending is not None
        or row["close_requested_at"] is not None
    )
    return {
        "supported": supported,
        "available": available,
        "enabled": available and not busy,
        "pending": pending is not None,
        "message_id": int(pending) if pending is not None else None,
    }


def _conversation_projection(row) -> dict:
    contract_version = int(row["route_contract_version"])
    binding = None
    binding_digest = None
    control_state = None
    native_variant_id = None
    native_option_id = None
    if contract_version in {
        route_bindings.V2_CONTRACT_VERSION,
        route_bindings.LIVE_NATIVE_CONTRACT_VERSION,
    }:
        try:
            binding = json.loads(row["route_binding"])
            route_bindings.validate_binding(binding)
        except (TypeError, json.JSONDecodeError,
                route_bindings.RouteResolutionError) as exc:
            raise ApiError(
                500,
                "CONVERSATION_ROUTE_INVALID",
                "stored conversation route binding is invalid",
                {"conversation_id": row["conversation_id"]},
            ) from exc
        binding_digest = route_bindings.digest_json(binding)
        control_state = binding["control_state"]
        native_variant_id = binding["native_variant_id"]
        native_option_id = binding.get("native_option_id")
    # The compact button's state needs columns only the single-chat read
    # carries; a list row has none and its chats show no button.
    detail = (
        {"compaction": _compaction_controls(row)}
        if "pending_compaction_message_id" in row.keys()
        else {}
    )
    return {
        "conversation_id": row["conversation_id"],
        "shell": {
            "shell_id": int(row["shell_id"]),
            "display_name": row["display_name"],
            "shortname": row["shortname"],
        },
        "route": {
            "harness": row["harness"],
            "provider": row["provider"],
            "model": row["model"],
            "effort": row["effort"],
            "contract_version": contract_version,
            "control_state": control_state,
            "native_variant_id": native_variant_id,
            "native_option_id": native_option_id,
            "binding_digest": binding_digest,
            "legacy": contract_version == 1,
        },
        "scope": row["conversation_scope"],
        "state": row["state"],
        "title": row["title"],
        "starred": bool(row["starred"]),
        "created_at": row["created_at"],
        "last_activity_at": row["last_activity_at"],
        "closed_at": row["closed_at"],
        "close_requested_at": row["close_requested_at"],
        "sprint_managed": bool(row["sprint_managed"]),
        "process": _process_projection(row),
        **detail,
        "cold_return": conversation_compaction.cold_return_settings(),
        "version": int(row["version"]),
    }


def _message_projection(row) -> dict:
    return {
        "message_id": int(row["message_id"]),
        "conversation_id": row["conversation_id"],
        "sender_kind": row["sender_kind"],
        "sender_ref": row["sender_ref"],
        "message_kind": row["message_kind"],
        "body": row["body"],
        "caused_by_message_id": row["caused_by_message_id"],
        "state": row["state"],
        "created_at": row["created_at"],
        "completed_at": row["completed_at"],
        "content_expired_at": row["content_expired_at"],
    }


def _message_row(con, message_id: int):
    return con.execute(
        "SELECT message_id,conversation_id,sender_kind,sender_ref,message_kind,"
        "body,caused_by_message_id,state,created_at,completed_at,content_expired_at "
        "FROM conversation_messages WHERE message_id=?",
        (message_id,),
    ).fetchone()


def _require_conversation(con, conversation_id: str, owner_user_id: int):
    row = _conversation_row(con, conversation_id, owner_user_id)
    if row is None:
        raise ApiError(404, "CONVERSATION_NOT_FOUND", "conversation does not exist")
    return row


def _relative_components(raw: str) -> list[str]:
    """One worktree-relative path (`shared/a.html`, `./src/app.py`) as safe
    components: no absolute path, `..`, `.` or empty component, backslash or
    NUL, so the joined path stays lexically inside the worktree. The message
    names no path."""
    raw = raw.removeprefix("./")
    parts = raw.split("/")
    if (not raw or len(raw) > 1024 or raw.startswith("/") or "\\" in raw
            or "\0" in raw or any(part in ("", ".", "..") for part in parts)):
        raise ApiError(422, "SOURCE_PATH_INVALID", "relative must be a path inside the worktree")
    if parts[0] == _OTHER_CHECKOUTS:
        raise ApiError(403, "SOURCE_OUTSIDE_WORKTREE",
                       "relative path is outside this conversation's worktree")
    return parts


# Where the other chats' checkouts live, under the project root.
_OTHER_CHECKOUTS = ".sc-worktrees"


def inside_other_checkouts(resolved: str, worktree: str) -> bool:
    """Whether a resolved path lies in `<worktree>/.sc-worktrees` — under that
    name or wherever the directory itself now resolves (a relocated
    container left behind as a symlink, or any alias leading there). Only a
    chat whose worktree is the project root has one; its relative links
    must not reach another chat's checkout."""
    container = os.path.join(worktree, _OTHER_CHECKOUTS)
    return any(resolved == base or resolved.startswith(base + os.sep)
               for base in {container, os.path.realpath(container)})


def _relative_parts(query) -> list[str]:
    """The source route's `relative` query value: exactly one, checked by
    `_relative_components`."""
    values = query.get("relative")
    if values is None or len(values) != 1 or not values[0]:
        raise ApiError(422, "SOURCE_PATH_INVALID", "relative must be provided once")
    return _relative_components(values[0])


def is_relative_file(path: str) -> bool:
    """`/api/conversations/{cv}/file/<relative path>` — served by server.py,
    which owns the local-file gates, after `relative_file_target` says yes."""
    return _FILE_PATH.fullmatch(path) is not None


def relative_file_target(method: str, path: str, headers_raw: str) -> tuple:
    """`(worktree, components)` for a chat's relative link to a page,
    picture, video or PDF, or an error response.

    Same checks as every conversation route: the allowed host, a signed-in
    operator session (no Bearer), and a conversation this user owns — another
    user's chat answers exactly like a missing one. The worktree comes from
    the stored conversation, never from the request, and is not echoed.
    """
    headers = _parse_headers(headers_raw)
    if not _host_ok(headers):
        return _err(403, "HOST_NOT_ALLOWED", "conversation API serves 127.0.0.1/localhost only")
    match = _FILE_PATH.fullmatch(urlsplit(path).path)  # keeps `;` in names
    con = _db()
    try:
        try:
            operator = _operator(con, headers)
            if method != "GET":
                raise ApiError(405, "METHOD_NOT_ALLOWED", "file links are read-only")
            conversation = _require_conversation(con, match.group(1), operator["user_id"])
            parts = _relative_components(unquote(match.group(2)))
        except ApiError as exc:
            return _api_error(exc)
        except Exception:  # noqa: BLE001 — uniform boundary for handler faults
            return _err(500, "INTERNAL_ERROR", "conversation request failed")
    finally:
        con.close()
    return conversation["worktree"], parts


def _source_projection(con, conversation_id: str, owner_user_id: int, query) -> dict:
    conversation = _require_conversation(con, conversation_id, owner_user_id)
    # The canonical worktree recorded at creation is the authority. It is not
    # re-resolved: if it, or a directory above it, is now a symlink (say, to
    # another checkout), every citation fails closed instead of following it.
    worktree = Path(os.path.normpath(conversation["worktree"]))
    try:
        moved = worktree.resolve(strict=False) != worktree
    except (OSError, RuntimeError):
        moved = True
    if moved:
        raise ApiError(
            403,
            "SOURCE_OUTSIDE_WORKTREE",
            "source path is outside this conversation's worktree",
        )
    values = query.get("path")
    relative_request = values is None and query.get("relative") is not None
    if relative_request:
        # A relative citation from the transcript, resolved here against the
        # chat's own worktree; the checks below apply unchanged.
        requested = worktree.joinpath(*_relative_parts(query))
    elif values is None or len(values) != 1 or not values[0]:
        raise ApiError(422, "SOURCE_PATH_INVALID", "path must be provided once")
    else:
        requested = Path(values[0])
    if not requested.is_absolute():
        raise ApiError(422, "SOURCE_PATH_INVALID", "path must be absolute")
    try:
        inside = requested.resolve(strict=False)
        inside.relative_to(worktree)
        if relative_request and inside_other_checkouts(str(inside), str(worktree)):
            raise ValueError("another checkout")
    except ValueError as exc:
        raise ApiError(
            403,
            "SOURCE_OUTSIDE_WORKTREE",
            "source path is outside this conversation's worktree",
        ) from exc

    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(requested, flags)
    except OSError as exc:
        raise ApiError(404, "SOURCE_UNAVAILABLE", "source file is unavailable") from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ApiError(404, "SOURCE_UNAVAILABLE", "source file is unavailable")
        try:
            opened = Path(os.readlink(f"/proc/self/fd/{descriptor}")).resolve(strict=True)
            relative = opened.relative_to(worktree)
            # Like a relative media link: a chat whose worktree is the
            # project root does not reach another chat's checkout this way.
            if relative_request and inside_other_checkouts(str(opened), str(worktree)):
                raise ValueError("another checkout")
        except (OSError, RuntimeError, ValueError) as exc:
            raise ApiError(
                403,
                "SOURCE_OUTSIDE_WORKTREE",
                "source path is outside this conversation's worktree",
            ) from exc
        if info.st_size > SOURCE_MAX_BYTES:
            raise ApiError(
                413,
                "SOURCE_TOO_LARGE",
                f"source file exceeds {SOURCE_MAX_BYTES} bytes",
                {"bytes": info.st_size, "maximum_bytes": SOURCE_MAX_BYTES},
            )
        chunks: list[bytes] = []
        remaining = SOURCE_MAX_BYTES + 1
        while remaining > 0:
            chunk = os.read(descriptor, min(64 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    finally:
        os.close(descriptor)
    if len(raw) > SOURCE_MAX_BYTES:
        raise ApiError(
            413,
            "SOURCE_TOO_LARGE",
            f"source file exceeds {SOURCE_MAX_BYTES} bytes",
            {"bytes": len(raw), "maximum_bytes": SOURCE_MAX_BYTES},
        )
    try:
        content = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ApiError(415, "SOURCE_NOT_TEXT", "source file is not UTF-8 text") from exc
    if "\0" in content:
        raise ApiError(415, "SOURCE_NOT_TEXT", "source file is not text")
    return {
        "relative_path": relative.as_posix(),
        "bytes": len(raw),
        "content": content,
    }


def _image_extension(raw: bytes) -> str | None:
    """Classify by magic bytes; the request's Content-Type is never trusted."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "webp"
    return None


# Office Open XML packages are zips; the part each format must contain is
# what tells a .docx from any other zip renamed to one.
_OOXML_PARTS = {
    "docx": "word/document.xml",
    "xlsx": "xl/workbook.xml",
    "pptx": "ppt/presentation.xml",
}
_TEXT_EXTENSIONS = frozenset(
    {"txt", "md", "csv", "tsv", "json", "yaml", "yml", "log"}
)
UPLOAD_EXTENSIONS = ("pdf", *_OOXML_PARTS, *sorted(_TEXT_EXTENSIONS))


def _document_extension(raw: bytes, name: str) -> str | None:
    """Admit a document by its name's extension, then verify the bytes match.

    Documents carry no single signature, so the name picks the claim and the
    content must back it: a PDF header, an OOXML package holding its main
    part (listed, never extracted), or UTF-8 text without NUL bytes.
    """
    extension = Path(name).suffix.lower().removeprefix(".")
    if extension == "pdf":
        return extension if raw.startswith(b"%PDF-") else None
    if extension in _OOXML_PARTS:
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as package:
                names = set(package.namelist())
        except zipfile.BadZipFile:
            return None
        return extension if _OOXML_PARTS[extension] in names else None
    if extension in _TEXT_EXTENSIONS:
        if b"\0" in raw:
            return None
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
        return extension
    return None


def _upload_stem(name: str) -> str:
    """The original file name, reduced to a path-safe stem the agent can read."""
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(name).stem).strip(".-")
    return stem[:64]


def _create_upload(
    con, operator: dict, conversation_id: str, raw: bytes, name: str = ""
):
    """Store one dropped image or document; return the absolute path the turn cites."""
    _require_conversation(con, conversation_id, operator["user_id"])
    if len(raw) > UPLOAD_MAX_BYTES:
        raise ApiError(
            413,
            "UPLOAD_TOO_LARGE",
            f"upload exceeds {UPLOAD_MAX_BYTES} bytes",
            {"bytes": len(raw), "maximum_bytes": UPLOAD_MAX_BYTES},
        )
    kind = "image"
    extension = _image_extension(raw)
    if extension is None:
        kind = "document"
        extension = _document_extension(raw, name)
    if extension is None:
        raise ApiError(
            415,
            "UPLOAD_UNSUPPORTED_TYPE",
            "upload must be a PNG, JPEG, GIF, or WebP image, or a "
            + ", ".join(UPLOAD_EXTENSIONS)
            + " file whose content matches its extension",
            {"allowed_extensions": list(UPLOAD_EXTENSIONS)},
        )
    _sweep_chat_uploads(con, keep=conversation_id)
    stem = _upload_stem(name) if kind == "document" else ""
    try:
        target = conversation_uploads.store(
            con, run_mod.REPO_ROOT, conversation_id, raw, extension, stem
        )
    except OSError as exc:
        raise ApiError(409, "UPLOAD_PATH_UNAVAILABLE", "upload storage unavailable") from exc
    return _json(
        201,
        {
            "path": str(target),
            "bytes": len(raw),
            "extension": extension,
            "kind": kind,
        },
    )


def _sweep_chat_uploads(con, keep: str | None = None) -> None:
    counts = conversation_uploads.sweep(
        con, run_mod.REPO_ROOT, keep=keep, closed_only=True
    )
    if counts["errors"]:
        print(f"chat uploads: cleanup errors={counts['errors']}", flush=True)


def _close_requested(con, conversation_id: str) -> bool:
    return (
        con.execute(
            "SELECT 1 FROM conversation_events requested "
            "WHERE requested.conversation_id=? "
            "AND " + _CLOSE_REQUESTED_AFTER_REOPEN + " LIMIT 1",
            (conversation_id,),
        ).fetchone()
        is not None
    )


def _reopen_conversation(con, operator: dict, conversation) -> list[str]:
    """Walk a closed normal chat back to idle so the pending send resumes it.

    Mirrors the create-path guards: a live CLI session blocks the shell when
    nothing else is open, a mid-turn open chat refuses, and an idle open chat
    auto-closes — the reopened chat becomes the shell's one open normal chat.
    Returns the auto-closed conversation ids for post-commit notification.
    """
    conversation_id = conversation["conversation_id"]
    if conversation["conversation_scope"] != "normal":
        raise ApiError(
            409,
            "SPRINT_CONVERSATION_MANAGED",
            "Sprint conversations reopen only with Sprint lifecycle control",
        )
    shell = con.execute(
        "SELECT shell_id,display_name,shortname,flavor FROM shells "
        "WHERE shell_id=? AND (user_id=? OR is_shared=1) "
        "AND COALESCE(is_deleted,0)=0",
        (conversation["shell_id"], operator["user_id"]),
    ).fetchone()
    if shell is None:
        raise ApiError(
            422,
            "SHELL_NOT_LAUNCHABLE",
            "shell is unknown, deleted, or unavailable to this operator",
        )
    _refuse_admin_browser_chat(shell)
    active = active_chat_registry.get(con, int(conversation["shell_id"]))
    if active is None:
        live_state = _live_shell_session(shell)
        if live_state is not None:
            raise _shell_busy_error(
                shell,
                int(conversation["shell_id"]),
                live_state,
                "reopening a browser chat",
            )
    try:
        closed = active_chat_registry.close_active(
            con,
            int(conversation["shell_id"]),
        )
    except active_chat_registry.ActiveChatBusy as exc:
        raise ApiError(
            409,
            "BROWSER_CHAT_BUSY",
            "the active chat has a turn in progress",
            {
                "conversation_id": (
                    active.chat_id if active is not None else None
                )
            },
        ) from exc
    auto_closed = []
    if closed is not None:
        _append_event(
            con,
            closed.chat_id,
            "conversation.closed",
            {"status": "closed", "reason": "another browser chat reopened"},
        )
        auto_closed.append(closed.chat_id)
    con.execute(
        "UPDATE conversations SET state='idle',closed_at=NULL,"
        "last_activity_at=datetime('now'),version=version+1 "
        "WHERE conversation_id=?",
        (conversation_id,),
    )
    _append_event(
        con,
        conversation_id,
        "conversation.reopened",
        {"state": "idle"},
    )
    active_chat_registry.register(
        con,
        int(conversation["shell_id"]),
        str(conversation_id),
    )
    return auto_closed


def _cancel_queued_turns(con, conversation_id: str) -> int:
    message_ids = [
        int(row["message_id"])
        for row in con.execute(
            "SELECT DISTINCT message_id FROM conversation_outbox "
            "WHERE conversation_id=? AND state IN ('pending','claimed')",
            (conversation_id,),
        ).fetchall()
    ]
    if not message_ids:
        return 0
    marks = ",".join("?" for _ in message_ids)
    cancelled = con.execute(
        "UPDATE conversation_messages SET state='cancelled',"
        "completed_at=datetime('now') "
        f"WHERE message_id IN ({marks}) "
        "AND state IN ('accepted','queued','running')",
        message_ids,
    ).rowcount
    con.execute(
        "UPDATE conversation_outbox SET state='cancelled',"
        "claim_owner=NULL,claimed_at=NULL,lease_expires_at=NULL "
        f"WHERE message_id IN ({marks}) AND state IN ('pending','claimed')",
        message_ids,
    )
    # A queued manual compact request still ends in its one line.
    conversation_compaction.settle_cancelled_requests(
        con,
        conversation_id,
        message_ids,
        error_code="CONVERSATION_CLOSING",
    )
    return int(cancelled)


def _enable_planner_coordinate_mode(
    con,
    *,
    shell_id: int,
    conversation_id: str,
) -> int | None:
    sprint = con.execute(
        "SELECT sprint_id FROM sprints WHERE lifecycle='armed' "
        "AND originating_planner_shell_id=? AND coordinate_mode=0",
        (shell_id,),
    ).fetchone()
    if sprint is None:
        return None
    sprint_id = int(sprint["sprint_id"])
    changed = con.execute(
        "UPDATE sprints SET coordinate_mode=1,updated_at=datetime('now'),"
        "version=version+1 WHERE sprint_id=? AND lifecycle='armed' "
        "AND coordinate_mode=0",
        (sprint_id,),
    ).rowcount
    if changed != 1:
        return None
    con.execute(
        "INSERT INTO sprint_events "
        "(sprint_id,event_type,actor_kind,payload) VALUES "
        "(?,'coordinate_mode.enabled','fnb',?)",
        (
            sprint_id,
            json.dumps(
                {"conversation_id": conversation_id, "reason": "Planner chat closed"},
                separators=(",", ":"),
                sort_keys=True,
            ),
        ),
    )
    return sprint_id


def _begin_close(con, conversation_id: str, current_state: str) -> None:
    """Unconditionally close and unlink a chat selected by the FnB."""
    active = con.execute(
        "SELECT run_id,trigger_message_id FROM conversation_runs "
        "WHERE conversation_id=? AND state IN ('leased','starting','running') "
        "ORDER BY run_id DESC LIMIT 1",
        (conversation_id,),
    ).fetchone()
    cancelled = _cancel_queued_turns(con, conversation_id)
    if active is not None:
        run_id = int(active["run_id"])
        if not _close_requested(con, conversation_id):
            _append_event(
                con,
                conversation_id,
                "conversation.close.requested",
                {"cancelled_queued_turns": cancelled},
                run_id=run_id,
            )

    recovered_state = None
    if current_state == "queued":
        con.execute(
            "UPDATE conversations SET state='idle' WHERE conversation_id=?",
            (conversation_id,),
        )
    elif current_state == "running":
        if active is None:
            recovered_state = current_state
        con.execute(
            "UPDATE conversations SET state='error' WHERE conversation_id=?",
            (conversation_id,),
        )
    con.execute(
        "UPDATE conversations SET state='closed',closed_at=datetime('now'),"
        "last_activity_at=datetime('now'),version=version+1 "
        "WHERE conversation_id=?",
        (conversation_id,),
    )
    con.execute(
        "DELETE FROM active_shell_chats WHERE chat_id=?",
        (conversation_id,),
    )
    _append_event(
        con,
        conversation_id,
        "conversation.closed",
        {
            "state": "closed",
            "cancelled_queued_turns": cancelled,
            **(
                {"recovered_orphaned_state": recovered_state}
                if recovered_state
                else {}
            ),
            **(
                {"displaced_run_id": int(active["run_id"])}
                if active is not None
                else {}
            ),
        },
        run_id=int(active["run_id"]) if active is not None else None,
    )


def _chat_processes(con, conversation_id: str) -> list[tuple[int, int]]:
    """The (pid, start_ticks) identities a chat still links: its registry
    process (a running or lingering turn) and any active run's process."""
    rows = con.execute(
        "SELECT process_pid,process_start_ticks FROM active_shell_chats "
        "WHERE chat_id=? AND process_pid IS NOT NULL "
        "AND process_start_ticks IS NOT NULL "
        "UNION SELECT process_pid,process_start_ticks FROM conversation_runs "
        "WHERE conversation_id=? AND state IN ('leased','starting','running') "
        "AND process_pid IS NOT NULL AND process_start_ticks IS NOT NULL",
        (conversation_id, conversation_id),
    ).fetchall()
    return [(int(r[0]), int(r[1])) for r in rows]


def _terminate_closed_processes(
    conversation_id: str, identities: list[tuple[int, int]]
) -> None:
    """Close is a kill: end the closed chat's process now rather than a reaper
    ladder later. The close has already committed, so a failure here is
    reported and left to the reaper, which still records the outcome."""
    try:
        survivors = run_mod.shell_liveness.terminate(identities)
    except OSError as exc:
        print(
            f"conversation close: cannot signal {conversation_id} process "
            f"({exc}); left to the reaper",
            flush=True,
        )
        return
    if survivors:
        print(
            f"conversation close: {conversation_id} pid "
            f"{', '.join(map(str, survivors))} survived SIGKILL; left to the reaper",
            flush=True,
        )


def _deliver_close_interrupt(run_id: int) -> None:
    try:
        conversation_broker.interrupt_run(run_id)
    except conversation_broker.BrokerError:
        # The close transaction already persisted interrupt intent. A live
        # broker is nudged now; startup/lease recovery delivers it otherwise.
        conversation_broker.notify_commit()


def _live_shell_session(shell) -> str | None:
    snapshot = run_mod.shell_liveness.compute()
    if shell["flavor"] == "admin":
        return "busy" if snapshot.get("admin_root_pids") else None
    return run_mod.shell_liveness.session_state(
        shell["shortname"] or "",
        snapshot,
    )


def _browser_sessions(shell) -> list[dict]:
    """The browser-owned processes liveness attributes to one shell."""
    snapshot = run_mod.shell_liveness.compute()
    # Liveness keys sessions by worktree directory; the accessor matches the
    # shortname case-insensitively, the way orphan_split does.
    return list(
        run_mod.shell_liveness.browser_sessions(shell["shortname"] or "", snapshot)
    )


def _shell_busy_error(shell, shell_id: int, state: str, action: str) -> ApiError:
    """Refuse an occupied shell by name: a bare SHELL_BUSY offers no way out."""
    details = {"shell_id": shell_id, "state": state}
    session = next(iter(_browser_sessions(shell)), None) if state == "browser" else None
    if session is None:
        # The holders' pid + start-ticks identities are what the operator
        # confirms and POST /api/conversations/shell-release kills.
        holders = run_mod.shell_liveness.cli_holders(
            shell["shortname"] or "", run_mod.shell_liveness.compute()
        )
        details["holders"] = holders
        named = ", ".join(
            f"pid {h['pid']}" + (f" {h['orphaned']}" if h["orphaned"] else "")
            for h in holders
        )
        if state == "orphan" and holders:
            return ApiError(
                409,
                "SHELL_BUSY",
                f"shell {shell['shortname']!r} is held by an orphaned CLI "
                f"session ({named}) whose terminal or client is gone; confirm "
                f"there is no running work to kill it before {action}",
                details,
            )
        return ApiError(
            409,
            "SHELL_BUSY",
            f"shell {shell['shortname']!r} has a live CLI session"
            f"{f' ({named})' if named else ''}; close it, or confirm there is "
            f"no running work to kill it, before {action}",
            details,
        )
    details["conversation_id"] = session.get("conversation_id")
    details["pid"] = session.get("pid")
    return ApiError(
        409,
        "SHELL_BUSY",
        f"shell {shell['shortname']!r} is held by browser chat "
        f"{details['conversation_id']} (pid {details['pid']}); interrupt or "
        f"close that chat before {action}",
        details,
    )


def _release_shell(con, operator: dict, body: dict):
    """Kill the CLI holders an operator was shown in SHELL_BUSY and confirmed
    idle. Only those exact identities: a holder the operator never saw refuses
    the whole release with SHELL_HOLDERS_CHANGED and the current list."""
    _only_fields(body, {"shell_id", "holders"})
    shell_id = _integer(body.get("shell_id"), "shell_id")
    confirmed = body.get("holders")
    if not isinstance(confirmed, list) or not confirmed or len(confirmed) > 32:
        raise ApiError(422, "VALIDATION_ERROR", "holders must be a non-empty list")
    identities = []
    for holder in confirmed:
        if not isinstance(holder, dict):
            raise ApiError(422, "VALIDATION_ERROR", "each holder must be an object")
        identities.append({
            "pid": _integer(holder.get("pid"), "pid"),
            "start_ticks": _integer(holder.get("start_ticks"), "start_ticks"),
        })
    shell = con.execute(
        "SELECT shell_id,display_name,shortname,flavor FROM shells "
        "WHERE shell_id=? AND (user_id=? OR is_shared=1) "
        "AND COALESCE(is_deleted,0)=0",
        (shell_id, operator["user_id"]),
    ).fetchone()
    if shell is None:
        raise ApiError(
            422,
            "SHELL_NOT_LAUNCHABLE",
            "shell is unknown, deleted, or unavailable to this operator",
        )
    _refuse_admin_browser_chat(shell)
    liveness = run_mod.shell_liveness
    try:
        survivors = liveness.release(shell["shortname"] or "", identities)
    except liveness.HoldersChanged as exc:
        raise ApiError(
            409,
            "SHELL_HOLDERS_CHANGED",
            f"shell {shell['shortname']!r} is now held by a session you were "
            f"not shown; review it before killing anything",
            {"shell_id": shell_id, "holders": exc.holders},
        ) from exc
    except OSError as exc:
        # No pidfd support or a foreign user: fail closed, never kill by number.
        raise ApiError(
            409,
            "SHELL_RELEASE_FAILED",
            f"cannot safely signal a holder of shell {shell['shortname']!r}: "
            f"{exc.strerror or exc}",
            {"shell_id": shell_id},
        ) from exc
    if survivors:
        raise ApiError(
            409,
            "SHELL_RELEASE_FAILED",
            f"shell {shell['shortname']!r} holder(s) survived SIGKILL: "
            f"pid {', '.join(map(str, survivors))}",
            {"shell_id": shell_id, "pids": survivors},
        )
    return _json(200, {"shell_id": shell_id, "released": True})


def _refuse_admin_browser_chat(shell) -> None:
    """Admin maintains main directly at the repo root — one working tree with
    no per-shell attribution (any harness process under the root reads as "the
    admin slot"), so a browser chat would surface timing-dependent SHELL_BUSY
    refusals whenever anyone works anywhere in the repo. Refuse deliberately
    instead, carrying the exact CLI commands the operator runs in its place."""
    if shell["flavor"] != "admin":
        return
    root = str(run_mod.REPO_ROOT)
    raise ApiError(
        422,
        "ADMIN_SHELL_CLI_ONLY",
        f"shell {shell['shortname']!r} is admin-flavor and CLI-only; open a "
        f"terminal and run: cd {root} && subfloor enter {shell['shortname']}",
        {
            "shell_id": int(shell["shell_id"]),
            "shortname": shell["shortname"],
            "repo_root": root,
        },
    )


def _wait_for_cli_release(shell) -> str | None:
    """Drain a just-finished browser process, but never steal a live CLI slot."""
    state = _live_shell_session(shell)
    for _ in range(40):
        if state is None:
            return None
        time.sleep(0.05)
        state = _live_shell_session(shell)
    return state


def _stored_binding(row) -> dict:
    try:
        binding = json.loads(row["route_binding"])
        route_bindings.validate_binding(binding)
    except (TypeError, json.JSONDecodeError,
            route_bindings.RouteResolutionError) as exc:
        raise ApiError(
            500,
            "CONVERSATION_ROUTE_INVALID",
            "stored conversation route binding is invalid",
            {"conversation_id": row["conversation_id"]},
        ) from exc
    return binding


def _conversation_creation_replay(
    con, operator: dict, conversation_id: str, body: dict,
    *, shell_id: int, title: str | None,
):
    row = _require_conversation(con, conversation_id, operator["user_id"])
    matches = int(row["shell_id"]) == shell_id and row["title"] == title
    if "harness" in body:
        matches = matches and _nonblank(
            body.get("harness"), "harness", maximum=64
        ) == row["harness"]
    if "model" in body:
        raw_model = body.get("model")
        if int(row["route_contract_version"]) == 3 and raw_model is not None:
            if (
                not isinstance(raw_model, str)
                or raw_model != raw_model.strip()
                or not raw_model
                or len(raw_model) > 255
            ):
                raise ApiError(
                    422,
                    "native_route_unavailable",
                    "model must be an exact non-blank native route ID",
                )
            requested_model = raw_model
        else:
            requested_model = _nonblank(
                raw_model, "model", maximum=255, optional=True
            )
        matches = matches and requested_model == row["model"]
    if "effort" in body:
        raw_effort = body.get("effort")
        if int(row["route_contract_version"]) == 3 and raw_effort is not None:
            if (
                not isinstance(raw_effort, str)
                or raw_effort != raw_effort.strip()
                or not raw_effort
                or len(raw_effort) > 64
            ):
                raise ApiError(
                    422,
                    "unsupported_native_option",
                    "native option must be an exact non-blank ID",
                )
            requested_effort = raw_effort
        else:
            requested_effort = _nonblank(
                raw_effort, "effort", maximum=64, optional=True
            )
        if int(row["route_contract_version"]) == 1:
            matches = matches and requested_effort == row["effort"]
        else:
            binding = _stored_binding(row)
            if binding["control_state"] != "controlled":
                if requested_effort is not None:
                    raise ApiError(
                        422,
                        "unsupported_thinking_level",
                        "Thinking control is unavailable for this route",
                        {"harness": binding["harness"],
                         "model": binding["requested_model"],
                         "requested_effort": requested_effort},
                    )
                canonical_effort = None
            elif (
                binding["contract_version"]
                == route_bindings.LIVE_NATIVE_CONTRACT_VERSION
            ):
                canonical_effort = requested_effort
            elif requested_effort is None:
                canonical_effort = "high"
            elif binding["harness"] == "opencode":
                canonical_effort = requested_effort.translate(
                    route_bindings.ASCII_LOWER_TRANSLATION)
            else:
                canonical_effort = requested_effort.lower()
            matches = matches and canonical_effort == binding["requested_effort"]
    elif "model" in body and int(row["route_contract_version"]) in {2, 3}:
        binding = _stored_binding(row)
        if binding["control_state"] == "controlled":
            expected = (
                None
                if binding["contract_version"]
                == route_bindings.LIVE_NATIVE_CONTRACT_VERSION
                else "high"
            )
            matches = matches and binding["requested_effort"] == expected
    if not matches:
        raise ApiError(
            409,
            "CONVERSATION_IDEMPOTENCY_CONFLICT",
            "Idempotency-Key was reused with a different request",
        )
    return _json(
        201,
        _conversation_projection(row),
        [("Location", f"/api/conversations/{row['conversation_id']}")],
    )


def _create_conversation(con, operator: dict, headers, body: dict):
    _only_fields(body, {"shell_id", "title", "harness", "model", "effort"})
    key = _idempotency_key(headers)
    shell_id = _integer(body.get("shell_id"), "shell_id")
    title = _nonblank(body.get("title"), "title", maximum=200, optional=True)

    # Existing keys resolve before today's catalogue or flavor defaults.  A v2
    # replay compares request intent with its immutable stored binding; v1 keeps
    # the historical raw route semantics without rewriting its hash.
    existing = con.execute(
        "SELECT conversation_id FROM conversations "
        "WHERE owner_user_id=? "
        "AND creation_idempotency_key=?",
        (operator["user_id"], key),
    ).fetchone()
    if existing is not None:
        return _conversation_creation_replay(
            con, operator, existing["conversation_id"], body,
            shell_id=shell_id, title=title,
        )

    shell = con.execute(
        "SELECT shell_id,display_name,shortname,flavor FROM shells "
        "WHERE shell_id=? AND (user_id=? OR is_shared=1) "
        "AND COALESCE(is_deleted,0)=0",
        (shell_id, operator["user_id"]),
    ).fetchone()
    if shell is None:
        raise ApiError(
            422,
            "SHELL_NOT_LAUNCHABLE",
            "shell is unknown, deleted, or unavailable to this operator",
        )
    _refuse_admin_browser_chat(shell)

    defaults = run_mod.flavor_defaults(con).get(shell["flavor"])
    harness = body.get("harness")
    if harness is None:
        harness = (
            (defaults or {}).get("default_harness")
            or run_mod._configured_harness()
            or "claude"
        )
    harness = _nonblank(harness, "harness", maximum=64)
    if harness not in ADAPTER_TYPES:
        raise ApiError(
            422,
            "HARNESS_CONVERSATION_UNSUPPORTED",
            f"harness {harness!r} has no browser conversation adapter",
        )
    if "model" in body:
        raw_model = body.get("model")
        if (
            harness in route_bindings.LIVE_NATIVE_HARNESSES
            and raw_model is not None
        ):
            if (
                not isinstance(raw_model, str)
                or not raw_model
                or raw_model != raw_model.strip()
                or len(raw_model) > 255
            ):
                raise ApiError(
                    422,
                    "native_route_unavailable",
                    "model must be an exact non-blank native route ID",
                    {"harness": harness, "model": raw_model},
                )
            selected_model = raw_model
        else:
            selected_model = _nonblank(
                raw_model, "model", maximum=255, optional=True
            )
    else:
        selected_model = (
            (defaults.get("models") or {}).get(harness)
            if defaults
            else None
        )
    if "effort" in body:
        raw_effort = body.get("effort")
        if (
            harness in route_bindings.LIVE_NATIVE_HARNESSES
            and raw_effort is not None
        ):
            if (
                not isinstance(raw_effort, str)
                or not raw_effort
                or raw_effort != raw_effort.strip()
                or len(raw_effort) > 64
            ):
                raise ApiError(
                    422,
                    "unsupported_native_option",
                    "native option must be an exact non-blank ID",
                    {"harness": harness, "model": selected_model},
                )
            selected_effort = raw_effort
        else:
            selected_effort = _nonblank(
                raw_effort, "effort", maximum=64, optional=True
            )
    elif "model" not in body:
        selected_effort = (
            (defaults.get("efforts") or {}).get(harness)
            if defaults
            else None
        )
    else:
        selected_effort = None

    with model_catalog.harness_versions.probe_observation(harness):
        runtime_status = None
        runtime_scope = None
        if (
            selected_model is None
            or harness not in route_bindings.LIVE_NATIVE_HARNESSES
        ):
            runtime_status = model_catalog.harness_runtime_status(harness)
            runtime_scope = model_catalog.harness_versions.runtime_scope()
        evidence_observation = None
        try:
            if (
                selected_model is not None
                and harness in route_bindings.LIVE_NATIVE_HARNESSES
            ):
                binding, binding_digest = route_bindings.resolve_live_native(
                    harness, selected_model, selected_effort
                )
            elif selected_model is not None and harness != "vibe":
                route = con.execute(
                    "SELECT * FROM model_routes WHERE harness=? AND selector=?",
                    (harness, selected_model),
                ).fetchone()
                binding, binding_digest, evidence_observation = route_bindings.observe_persisted_v2(
                    con,
                    dict(route) if route is not None else None,
                    harness,
                    selected_model,
                    selected_effort,
                    runtime_status=runtime_status,
                    runtime_scope=runtime_scope,
                )
            else:
                binding, binding_digest = route_bindings.resolve_v2(
                    None,
                    harness,
                    selected_model,
                    selected_effort,
                    runtime_status=runtime_status,
                    runtime_scope=runtime_scope,
                )
        except route_bindings.RouteResolutionError as exc:
            raise ApiError(422, exc.code, exc.message, exc.details) from exc
    harness = binding["harness"]
    model = binding["requested_model"]
    effort = binding["requested_effort"]
    route_contract_version = binding["contract_version"]
    provider = run_mod.session_provider(harness, model)
    route_binding_json = route_bindings.canonical_json(binding)
    worktree = run_mod.shell_work_dir(shell["shortname"], shell["flavor"])
    worktree = worktree.resolve(strict=False)
    if worktree.exists() and not worktree.is_dir():
        raise ApiError(
            422,
            "HARNESS_WORKTREE_MISSING",
            "the shell worktree path exists but is not a directory",
            {"shell_id": shell_id},
        )
    request_hash = _request_hash(
        {
            "shell_id": shell_id,
            "title": title,
            "harness": harness,
            "provider": provider,
            "model": model,
            "effort": effort,
            "route_contract_version": route_contract_version,
            "binding_digest": binding_digest,
            "worktree": str(worktree),
        }
    )

    if active_chat_registry.get(con, shell_id) is None:
        live_state = _wait_for_cli_release(shell)
        if live_state is not None:
            raise _shell_busy_error(
                shell, shell_id, live_state, "opening a browser chat"
            )

    conversation_id = "cv_" + uuid.uuid4().hex
    closed_id = None
    with db_driver.write_transaction(con, "conversation.create.close_active"):
        existing = con.execute(
            "SELECT conversation_id FROM conversations "
            "WHERE owner_user_id=? "
            "AND creation_idempotency_key=?",
            (operator["user_id"], key),
        ).fetchone()
        if existing is not None:
            return _conversation_creation_replay(
                con, operator, existing["conversation_id"], body,
                shell_id=shell_id, title=title,
            )

        current_shell = con.execute(
            "SELECT shell_id,display_name,shortname,flavor FROM shells "
            "WHERE shell_id=? AND (user_id=? OR is_shared=1) "
            "AND COALESCE(is_deleted,0)=0",
            (shell_id, operator["user_id"]),
        ).fetchone()
        if current_shell is None:
            raise ApiError(
                422,
                "SHELL_NOT_LAUNCHABLE",
                "shell is unknown, deleted, or unavailable to this operator",
            )
        if (
            current_shell["shortname"] != shell["shortname"]
            or current_shell["flavor"] != shell["flavor"]
        ):
            raise ApiError(
                409,
                "SHELL_CHANGED",
                "shell routing changed while the browser chat was prepared; retry",
                {"shell_id": shell_id},
            )

        if active_chat_registry.get(con, shell_id) is None:
            live_state = _live_shell_session(current_shell)
            if live_state is not None:
                raise _shell_busy_error(
                    current_shell, shell_id, live_state, "opening a browser chat"
                )

        active = active_chat_registry.get(con, shell_id)
        try:
            closed = active_chat_registry.close_active(con, shell_id)
        except active_chat_registry.ActiveChatBusy as exc:
            raise ApiError(
                409,
                "BROWSER_CHAT_BUSY",
                "the active chat has a turn in progress",
                {
                    "conversation_id": (
                        active.chat_id if active is not None else None
                    )
                },
            ) from exc
        if closed is not None:
            _append_event(
                con,
                closed.chat_id,
                "conversation.closed",
                {"status": "closed", "reason": "another chat opened"},
            )
            closed_id = closed.chat_id

    # Closing is intentionally its own committed step.  If replacement
    # creation fails, the old chat stays closed and no second chat exists.
    if closed_id is not None:
        conversation_events.notify(closed_id)

    with db_driver.write_transaction(con, "conversation.create.register"):
        existing = con.execute(
            "SELECT conversation_id FROM conversations "
            "WHERE owner_user_id=? AND creation_idempotency_key=?",
            (operator["user_id"], key),
        ).fetchone()
        if existing is not None:
            return _conversation_creation_replay(
                con, operator, existing["conversation_id"], body,
                shell_id=shell_id, title=title,
            )
        if active_chat_registry.get(con, shell_id) is not None:
            raise ApiError(
                409,
                "ACTIVE_CHAT_CHANGED",
                "another chat became active while the replacement was prepared; retry",
                {"shell_id": shell_id},
            )
        if evidence_observation is not None:
            try:
                route_bindings.persist_route_evidence(con, evidence_observation)
            except route_bindings.RouteResolutionError as exc:
                raise ApiError(422, exc.code, exc.message, exc.details) from exc
        con.execute(
            "INSERT INTO conversations "
            "(conversation_id,shell_id,owner_user_id,harness,provider,model,"
            "effort,route_contract_version,route_binding,worktree,title,"
            "creation_idempotency_key,creation_request_hash) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                conversation_id,
                shell_id,
                operator["user_id"],
                harness,
                provider,
                model,
                effort,
                route_contract_version,
                route_binding_json,
                str(worktree),
                title,
                key,
                request_hash,
            ),
        )
        _append_event(
            con,
            conversation_id,
            "conversation.created",
            {
                "shell_id": shell_id,
                "harness": harness,
                "model": model,
                "effort": effort,
                "route_contract_version": route_contract_version,
                "control_state": binding["control_state"],
                "binding_digest": binding_digest,
            },
        )
        active_chat_registry.register(con, shell_id, conversation_id)

    conversation_events.notify(conversation_id)
    conversation_git_targets.safely_observe_and_persist(
        DB_PATH,
        conversation_id,
    )
    _sweep_chat_uploads(con)
    row = _require_conversation(con, conversation_id, operator["user_id"])
    return _json(
        201,
        _conversation_projection(row),
        [("Location", f"/api/conversations/{conversation_id}")],
    )


def _list_conversations(con, operator: dict, query):
    if "mode" in query:
        raise ApiError(422, "VALIDATION_ERROR", "unknown query field: mode")
    limit = _limit(query, maximum=100)
    clauses = ["c.owner_user_id=?", f"c.harness IN ({_BROWSER_HARNESS_SQL})"]
    params: list = [operator["user_id"], *_BROWSER_HARNESSES]
    shell = query.get("shell_id", [None])[0]
    shell_id = None
    if shell not in (None, ""):
        shell_id = _integer(shell, "shell_id")
        clauses.append("c.shell_id=?")
        params.append(shell_id)
    state = query.get("state", [None])[0]
    if state:
        if state not in _CONVERSATION_STATES:
            raise ApiError(422, "VALIDATION_ERROR", "invalid conversation state")
        clauses.append("c.state=?")
        params.append(state)
    starred = _strict_boolean(query, "starred")
    if starred is not None:
        clauses.append("c.starred=?")
        params.append(int(starred))
    open_only = _strict_boolean(query, "open")
    if open_only is not None:
        compatible = state != "closed" if open_only else state in (None, "closed")
        if state is not None and not compatible:
            raise ApiError(
                422,
                "VALIDATION_ERROR",
                "open and state filters cannot both be true",
            )
        clauses.append("c.state!='closed'" if open_only else "c.state='closed'")
    scope = {
        "owner_user_id": int(operator["user_id"]),
        "shell_id": shell_id,
        "starred": starred,
        "open": open_only,
        "state": state or None,
    }
    cursor = query.get("cursor", [None])[0]
    if cursor:
        decoded = _cursor_decode(cursor, "conversation")
        if not isinstance(decoded.get("a"), str) or not _ID.fullmatch(
            str(decoded.get("id", ""))
        ):
            raise ApiError(422, "CURSOR_INVALID", "invalid conversation cursor")
        if decoded.get("scope") != scope:
            raise ApiError(
                422,
                "CURSOR_INVALID",
                "conversation cursor does not match the requested filter scope",
            )
        clauses.append(
            "(c.last_activity_at<? OR (c.last_activity_at=? AND c.conversation_id<?))"
        )
        params.extend((decoded["a"], decoded["a"], decoded["id"]))
    rows = con.execute(
        "SELECT c.conversation_id,c.shell_id,c.owner_user_id,c.harness,"
        "c.provider,c.model,c.effort,c.route_contract_version,c.route_binding,"
        "c.state,c.title,c.starred,"
        "c.conversation_scope,c.created_at,"
        "c.last_activity_at,c.closed_at,c.version,s.display_name,s.shortname,"
        "CASE WHEN c.state!='closed' THEN ("
        " SELECT requested.created_at FROM conversation_events requested "
        " WHERE requested.conversation_id=c.conversation_id "
        " AND " + _CLOSE_REQUESTED_AFTER_REOPEN +
        " ORDER BY requested.sequence DESC LIMIT 1"
        ") END AS close_requested_at,"
        + _REGISTRY_PROCESS_COLUMNS
        + _SPRINT_MANAGED_COLUMN
        + " FROM conversations c JOIN shells s ON s.shell_id=c.shell_id"
        + _REGISTRY_PROCESS_JOIN
        + " WHERE "
        + " AND ".join(clauses)
        + " ORDER BY c.last_activity_at DESC,c.conversation_id DESC LIMIT ?",
        (*params, limit + 1),
    ).fetchall()
    page = rows[:limit]
    next_cursor = None
    if len(rows) > limit:
        last = page[-1]
        next_cursor = _cursor_encode(
            {
                "v": 1,
                "a": last["last_activity_at"],
                "id": last["conversation_id"],
                "scope": scope,
            }
        )
    return _json(
        200,
        {
            "items": [_conversation_projection(row) for row in page],
            "next_cursor": next_cursor,
        },
    )


SHELL_TITLE_MAX = 35


def title_active_chat(con, shell_id: int, title) -> dict:
    """Name a shell's active chat from inside it (`sc mem title`).

    Only an untitled chat takes the name, so a title the FnB or the engine
    already set always stands; a repeat call is a reported no-op.
    """
    title = _nonblank(title, "title", maximum=SHELL_TITLE_MAX)
    with db_driver.write_transaction(con, "conversation.shell_title"):
        active = active_chat_registry.get(con, shell_id)
        if active is None:
            return {"applied": False, "reason": "no active chat"}
        changed = con.execute(
            "UPDATE conversations SET version=version+1,title=? "
            "WHERE conversation_id=? AND (title IS NULL OR trim(title)='')",
            (title, active.chat_id),
        ).rowcount
        if changed != 1:
            current = con.execute(
                "SELECT title FROM conversations WHERE conversation_id=?",
                (active.chat_id,),
            ).fetchone()["title"]
            return {
                "applied": False,
                "reason": "already titled",
                "conversation_id": active.chat_id,
                "title": current,
            }
        _append_event(con, active.chat_id, "conversation.renamed", {"title": title})
    conversation_events.notify(active.chat_id)
    return {"applied": True, "conversation_id": active.chat_id, "title": title}


def _patch_conversation(con, operator: dict, conversation_id: str, body: dict):
    _only_fields(body, {"version", "title", "state", "starred"})
    if "version" not in body:
        raise ApiError(
            422, "VALIDATION_ERROR", "version is required for conversation updates"
        )
    version = _integer(body["version"], "version")
    if version <= 0:
        raise ApiError(422, "VALIDATION_ERROR", "version must be positive")
    if not {"title", "state", "starred"}.intersection(body):
        raise ApiError(422, "VALIDATION_ERROR", "no conversation change supplied")
    title = (
        _nonblank(body.get("title"), "title", maximum=200, optional=True)
        if "title" in body
        else None
    )
    if "starred" in body and not isinstance(body["starred"], bool):
        raise ApiError(422, "VALIDATION_ERROR", "starred must be a boolean")
    if "state" in body and body["state"] != "closed":
        raise ApiError(422, "VALIDATION_ERROR", "state may only be changed to closed")

    active_run_id = None
    close_processes: list[tuple[int, int]] = []
    with db_driver.write_transaction(con, "conversation.patch"):
        row = _require_conversation(con, conversation_id, operator["user_id"])
        if int(row["version"]) != version:
            raise ApiError(
                409,
                "CONVERSATION_VERSION_CONFLICT",
                "conversation version does not match",
                {"expected": int(row["version"]), "received": version},
            )
        closing = body.get("state") == "closed"
        if row["state"] == "closed" and {"title", "state"}.intersection(body):
            raise ApiError(
                409,
                "CONVERSATION_CLOSED",
                "conversation is already closed",
            )
        sets = []
        params: list = []
        if "title" in body:
            sets.append("title=?")
            params.append(title)
        if "starred" in body:
            sets.append("starred=?")
            params.append(int(body["starred"]))
        if closing:
            if sets:
                con.execute(
                    f"UPDATE conversations SET {','.join(sets)} "
                    "WHERE conversation_id=?",
                    (*params, conversation_id),
                )
                _append_event(
                    con,
                    conversation_id,
                    "conversation.updated",
                    {
                        **({"title": title} if "title" in body else {}),
                        **(
                            {"starred": body["starred"]}
                            if "starred" in body
                            else {}
                        ),
                    },
                )
            close_processes = _chat_processes(con, conversation_id)
            _begin_close(con, conversation_id, row["state"])
            _enable_planner_coordinate_mode(
                con,
                shell_id=int(row["shell_id"]),
                conversation_id=conversation_id,
            )
        else:
            sets.insert(0, "version=version+1")
            if "title" in body:
                sets.append("last_activity_at=datetime('now')")
            changed = con.execute(
                f"UPDATE conversations SET {','.join(sets)} "
                "WHERE conversation_id=? AND owner_user_id=? AND version=?",
                (*params, conversation_id, operator["user_id"], version),
            ).rowcount
            if changed != 1:
                raise ApiError(
                    409,
                    "CONVERSATION_VERSION_CONFLICT",
                    "conversation changed concurrently",
                )
            _append_event(
                con,
                conversation_id,
                (
                    "conversation.renamed"
                    if set(body) == {"version", "title"}
                    else "conversation.updated"
                ),
                {
                    **({"title": title} if "title" in body else {}),
                    **(
                        {"starred": body["starred"]}
                        if "starred" in body
                        else {}
                    ),
                },
            )
    conversation_events.notify(conversation_id)
    if active_run_id is not None:
        _deliver_close_interrupt(active_run_id)
    if close_processes:
        _terminate_closed_processes(conversation_id, close_processes)
    if body.get("state") == "closed":
        _sweep_chat_uploads(con)
    return _json(
        200,
        _conversation_projection(
            _require_conversation(con, conversation_id, operator["user_id"])
        ),
    )


def _create_message(con, operator: dict, conversation_id: str, headers, body: dict):
    _only_fields(body, {"text"})
    key = _idempotency_key(headers)
    text = _nonblank(body.get("text"), "text", maximum=1048576)
    normalized = {"text": text}
    request_hash = _request_hash(normalized)

    auto_closed: list[str] = []
    reopened = False
    with db_driver.write_transaction(con, "conversation.message.create"):
        conversation = _require_conversation(
            con,
            conversation_id,
            operator["user_id"],
        )
        existing = con.execute(
            "SELECT message_id,request_hash FROM conversation_messages "
            "WHERE conversation_id=? AND idempotency_key=?",
            (conversation_id, key),
        ).fetchone()
        if existing is not None:
            if existing["request_hash"] != request_hash:
                raise ApiError(
                    409,
                    "MESSAGE_IDEMPOTENCY_CONFLICT",
                    "Idempotency-Key was reused with a different message",
                )
            message = _message_projection(
                _message_row(con, int(existing["message_id"]))
            )
            return _json(
                202,
                {
                    "message": message,
                    "queue_position": _accepted_queue_position(
                        con,
                        message["message_id"],
                    ),
                },
                [("Location", f"/api/conversations/{conversation_id}/messages")],
            )
        if conversation["state"] == "closed":
            auto_closed = _reopen_conversation(con, operator, conversation)
            reopened = True
        elif _close_requested(con, conversation_id):
            raise ApiError(
                409,
                "CONVERSATION_CLOSING",
                "the conversation is stopping active work before it closes",
            )
        target_state = (
            conversation["state"]
            if conversation["state"] in ("queued", "running")
            else "queued"
        )
        message_id = int(
            con.execute(
                "INSERT INTO conversation_messages "
                "(conversation_id,sender_kind,sender_ref,message_kind,body,"
                "idempotency_key,request_hash,state) "
                "VALUES (?,'user',?,'prompt',?,?,?,'queued')",
                (
                    conversation_id,
                    str(operator["user_id"]),
                    text,
                    key,
                    request_hash,
                ),
            ).lastrowid
        )
        con.execute(
            "INSERT INTO conversation_outbox (conversation_id,message_id) "
            "VALUES (?,?)",
            (conversation_id, message_id),
        )
        con.execute(
            "UPDATE conversations SET state=?,last_activity_at=datetime('now'),"
            "version=version+1 WHERE conversation_id=?",
            (target_state, conversation_id),
        )
        position = _queue_position(con, message_id)
        _append_event(
            con,
            conversation_id,
            "message.accepted",
            {
                "message_id": message_id,
                "queue_state": "queued",
                "queue_position": position,
            },
            message_id=message_id,
        )
    for closed_id in auto_closed:
        conversation_events.notify(closed_id)
    conversation_events.notify(conversation_id)
    if reopened:
        conversation_git_targets.safely_observe_and_persist(
            DB_PATH,
            conversation_id,
        )
    conversation_broker.notify_commit()
    return _json(
        202,
        {
            "message": _message_projection(_message_row(con, message_id)),
            "queue_position": position,
        },
        [("Location", f"/api/conversations/{conversation_id}/messages")],
    )


def _request_compaction(
    con, operator: dict, conversation_id: str, headers, body: dict
):
    """The manual compact button: ask the chat's harness to compact now.

    The request joins the chat's own queue as an engine-sent control
    message, so the broker runs it like a turn (one at a time, in order,
    interruptible) and a message sent meanwhile waits behind it. It is not
    an operator message and never shows as one: the transcript lists prompts
    only, and the request is recorded as ``compaction.requested``. The press
    ends in a ``context.compacted`` marker, a ``compaction.failed`` line or
    a ``compaction.not_reported`` notice, written by the broker.
    """
    _only_fields(body, set())
    key = _idempotency_key(headers)

    with db_driver.write_transaction(con, "conversation.compaction.create"):
        # The operator check: only the chat's owner reaches the helper.
        _require_conversation(con, conversation_id, operator["user_id"])
        # The shared helper applies the refusals and writes the request,
        # the same path the threshold check and the idle scheduler use.
        result = conversation_compaction.enqueue_compaction(
            con,
            conversation_id,
            conversation_compaction.CAUSE_OPERATOR,
            idempotency_key=key,
            user_id=int(operator["user_id"]),
        )
        if result.refusal is not None:
            status = 404 if result.refusal == "CONVERSATION_NOT_FOUND" else 409
            raise ApiError(
                status,
                result.refusal,
                result.detail or result.refusal,
                (
                    {"message_id": result.pending_message_id}
                    if result.pending_message_id is not None
                    else None
                ),
            )
    if result.existing:
        return _json(
            202,
            {
                "compaction": {
                    "message_id": result.message_id,
                    "state": result.state,
                },
            },
        )
    conversation_events.notify(conversation_id)
    conversation_broker.notify_commit()
    return _json(
        202,
        {"compaction": {"message_id": result.message_id, "state": "queued"}},
    )


def _queue_position(con, message_id: int) -> int:
    row = con.execute(
        "SELECT COUNT(*) FROM conversation_outbox target "
        "JOIN conversation_outbox queued "
        "ON queued.conversation_id=target.conversation_id "
        "AND queued.outbox_id<=target.outbox_id "
        "WHERE target.message_id=? AND queued.state IN ('pending','claimed')",
        (message_id,),
    ).fetchone()
    return int(row[0]) if row else 0


def _accepted_queue_position(con, message_id: int) -> int:
    row = con.execute(
        "SELECT payload FROM conversation_events "
        "WHERE message_id=? AND event_type='message.accepted' "
        "ORDER BY sequence LIMIT 1",
        (message_id,),
    ).fetchone()
    if row is None:
        return _queue_position(con, message_id)
    try:
        value = json.loads(row["payload"]).get("queue_position")
    except (TypeError, ValueError):
        return _queue_position(con, message_id)
    return int(value) if isinstance(value, int) and value >= 0 else 0


def _list_messages(con, operator: dict, conversation_id: str, query):
    _require_conversation(con, conversation_id, operator["user_id"])
    limit = _limit(query)
    orders = query.get("order", ["asc"])
    if len(orders) != 1 or orders[0] not in ("asc", "desc"):
        raise ApiError(
            422, "VALIDATION_ERROR", "order must be exactly one asc or desc value",
        )
    order = orders[0]
    position_clause = ""
    params = [conversation_id]
    cursor = _single_cursor(query, "message")
    if cursor:
        decoded = _cursor_decode(cursor, "message")
        after = _integer(decoded.get("id"), "cursor message id")
        # Pre-order cursors were ascending; continue accepting them in that order.
        if after < 0 or decoded.get("order", "asc") != order:
            raise ApiError(422, "CURSOR_INVALID", "invalid message cursor")
        comparison = ">" if order == "asc" else "<"
        position_clause = f" AND message_id{comparison}?"
        params.append(after)
    params.append(limit + 1)
    rows = con.execute(
        "SELECT message_id,conversation_id,sender_kind,sender_ref,message_kind,"
        "body,caused_by_message_id,state,created_at,completed_at,content_expired_at "
        "FROM conversation_messages WHERE conversation_id=?"
        + position_clause
        + f" ORDER BY message_id {order.upper()} LIMIT ?",
        params,
    ).fetchall()
    page = rows[:limit]
    next_cursor = (
        _cursor_encode({"v": 1, "id": int(page[-1]["message_id"]), "order": order})
        if len(rows) > limit
        else None
    )
    return _json(
        200,
        {
            "items": [_message_projection(row) for row in page],
            "next_cursor": next_cursor,
        },
    )


def _request_interrupt(run_id: int, *, replay: bool) -> None:
    try:
        conversation_broker.interrupt_run(run_id)
        return
    except conversation_broker.BrokerError as exc:
        if exc.code == "CONVERSATION_BROKER_UNAVAILABLE":
            try:
                conversation_broker.BrokerStore(DB_PATH).request_interrupt(run_id)
            except conversation_broker.BrokerError as store_exc:
                exc = store_exc
            else:
                # The durable event is enough for startup reconciliation; this
                # wake additionally reaches a broker that came online in the
                # narrow gap between the service lookup and the store commit.
                conversation_broker.notify_commit()
                return
        if exc.code in (
            "CONVERSATION_RUN_NOT_ACTIVE",
            "CONVERSATION_RUN_NOT_FOUND",
        ):
            if replay:
                return
            raise ApiError(
                409,
                "RUN_ALREADY_TERMINAL",
                "the run became terminal before interruption delivery",
            ) from exc
        raise ApiError(503, exc.code, exc.detail) from exc


def _lingering_run(con, conversation, requested_run: int | None):
    """The finished-looking run whose process the registry still names alive."""
    process = _process_projection(conversation)
    if not process["lingering"]:
        return None
    clauses = ["conversation_id=?", "process_pid=?", "process_start_ticks=?"]
    params: list = [
        conversation["conversation_id"],
        process["pid"],
        process["start_ticks"],
    ]
    if requested_run is not None:
        clauses.append("run_id=?")
        params.append(requested_run)
    row = con.execute(
        "SELECT run_id,process_group_id FROM conversation_runs WHERE "
        + " AND ".join(clauses)
        + " ORDER BY run_id DESC LIMIT 1",
        params,
    ).fetchone()
    if row is None or row["process_group_id"] is None:
        return None
    return int(row["run_id"]), int(row["process_group_id"]), process["pid"]


def _interrupt(con, operator: dict, conversation_id: str, headers, body: dict):
    _only_fields(body, {"run_id"})
    key = _idempotency_key(headers)
    requested_run = _integer(body["run_id"], "run_id") if "run_id" in body else None
    normalized = {"run_id": requested_run}
    request_hash = _request_hash(normalized)

    replay = False
    lingering_group = None
    with db_driver.write_transaction(con, "conversation.interrupt.create"):
        conversation = _require_conversation(
            con, conversation_id, operator["user_id"]
        )
        existing = con.execute(
            "SELECT message_id,request_hash,body FROM conversation_messages "
            "WHERE conversation_id=? AND idempotency_key=?",
            (conversation_id, key),
        ).fetchone()
        if existing is not None:
            if existing["request_hash"] != request_hash:
                raise ApiError(
                    409,
                    "MESSAGE_IDEMPOTENCY_CONFLICT",
                    "Idempotency-Key was reused with a different interruption",
                )
            audit = _message_projection(
                _message_row(con, int(existing["message_id"]))
            )
            run_id = int(json.loads(existing["body"])["run_id"])
            replay = True
        else:
            clauses = [
                "conversation_id=?",
                "state IN ('leased','starting','running')",
            ]
            params: list = [conversation_id]
            if requested_run is not None:
                clauses.append("run_id=?")
                params.append(requested_run)
            active = con.execute(
                "SELECT run_id,process_pid FROM conversation_runs WHERE "
                + " AND ".join(clauses)
                + " ORDER BY run_id DESC LIMIT 1",
                params,
            ).fetchone()
            lingering_pid = None
            lingering = None
            if active is None or active["process_pid"] is None:
                # A finished-looking turn whose child still runs is idle, not
                # terminal: the process is the source of truth for "running".
                # A run deferred behind that process has none of its own, so
                # the lingering process is what Stop must reach.
                lingering = _lingering_run(
                    con, conversation, requested_run if active is None else None
                )
            if lingering is not None:
                run_id, lingering_group, lingering_pid = lingering
            elif active is not None:
                run_id = int(active["run_id"])
            else:
                raise ApiError(
                    409,
                    "RUN_ALREADY_TERMINAL",
                    "no matching active run can be interrupted",
                )
            audit_body = json.dumps(
                {"kind": "interrupt", "run_id": run_id},
                separators=(",", ":"),
                sort_keys=True,
            )
            message_id = int(
                con.execute(
                    "INSERT INTO conversation_messages "
                    "(conversation_id,sender_kind,sender_ref,message_kind,body,"
                    "idempotency_key,request_hash,state,completed_at) "
                    "VALUES (?,'user',?,'control',?,?,?,'completed',datetime('now'))",
                    (
                        conversation_id,
                        str(operator["user_id"]),
                        audit_body,
                        key,
                        request_hash,
                    ),
                ).lastrowid
            )
            con.execute(
                "UPDATE conversations SET last_activity_at=datetime('now'),"
                "version=version+1 WHERE conversation_id=?",
                (conversation_id,),
            )
            if lingering_group is not None:
                _append_event(
                    con,
                    conversation_id,
                    "run.interrupt.requested",
                    {"lingering": True, "pid": lingering_pid},
                    run_id=run_id,
                )
            audit = _message_projection(_message_row(con, message_id))
    if lingering_group is not None:
        try:
            _SIGNAL_GROUP(lingering_group, signal.SIGINT)
        except ProcessLookupError:
            # The group exited between the identity check and the signal —
            # the requested end state, already reached.
            pass
    else:
        _request_interrupt(run_id, replay=replay)
    return _json(
        202,
        {
            "interruption": audit,
            "run_id": run_id,
        },
    )


def _utf8_prefix(value: str, maximum: int) -> str:
    raw = value.encode()
    if len(raw) <= maximum:
        return value
    return raw[:maximum].decode("utf-8", errors="ignore")


def _short_tokens(value: int) -> str:
    """A token figure as the chat shows it: 123456 -> "123k", 850 -> "850"."""
    return f"{round(value / 1000)}k" if value >= 1000 else str(value)


def _compaction_projection(payload: dict) -> dict:
    """The marker's figures: what the harness stated, and nothing else."""
    trigger = payload.get("trigger")
    cause = payload.get("cause")
    projection = {
        "trigger": (
            trigger
            if trigger in ("auto", "manual", "unknown")
            else "unknown"
        ),
        "tokens_before": _token_count(payload.get("tokens_before")),
        "tokens_after": _token_count(payload.get("tokens_after")),
    }
    # Why the chat compacted (spec #275). A marker recorded before causes
    # existed has none, and keeps its old shape.
    if cause in conversation_compaction.CAUSES:
        projection["cause"] = cause
        trigger_tokens = _token_count(payload.get("trigger_tokens"))
        if trigger_tokens is not None:
            projection["trigger_tokens"] = trigger_tokens
    return projection


# How the marker names each harness when the harness compacted on its own.
_HARNESS_NAMES = {
    "claude": "Claude",
    "codex": "Codex",
    "kimi": "Kimi",
    "opencode": "OpenCode",
}


def _compaction_cause_phrase(cause: str | None, harness: str | None) -> str:
    """"Context compacted" plus why (spec #275 "Marker wording")."""
    if cause == conversation_compaction.CAUSE_THRESHOLD:
        return "Context compacted at the trigger"
    if cause == conversation_compaction.CAUSE_IDLE:
        return "Context compacted while idle"
    if cause == conversation_compaction.CAUSE_HARNESS:
        name = _HARNESS_NAMES.get(harness or "", harness or "the harness")
        return f"Context compacted by {name}"
    return "Context compacted"


def _compaction_label(payload: dict, harness: str | None = None) -> str:
    """"Context compacted while idle · 141k → 29k"; unknown parts left out.

    The opening names the cause: "compacted" (the operator's button),
    "compacted at the trigger", "compacted while idle", or "compacted by
    <harness>". A marker recorded before causes existed keeps its old
    wording, with "automatic" or "manual" at the end. A threshold
    compaction that left the chat at or above its trigger says so.

    Claude's figure after is the summary alone (``post_tokens``): the next
    request also carries the system prompt and tools and is several times
    larger. Its marker says "summary" so the figure is not read as the new
    context size. The stored event is the same for every harness.

    A figure after that is not lower than the figure before is not shown as
    a reduction: the compaction ran and freed nothing (a small chat, whose
    rebuilt context is no smaller than the old one), so the marker reads
    "Context compacted · 21k, nothing to drop · manual". Both figures stay
    in the event as the harness stated them.
    """
    marker = _compaction_projection(payload)
    before, after = marker["tokens_before"], marker["tokens_after"]
    summary = " summary" if harness == "claude" else ""
    cause = marker.get("cause")
    parts = [_compaction_cause_phrase(cause, harness)]
    if before is not None and after is not None and after >= before:
        parts.append(f"{_short_tokens(before)}, nothing to drop")
    elif before is not None and after is not None:
        parts.append(
            f"{_short_tokens(before)} → {_short_tokens(after)}{summary}"
        )
    elif before is not None:
        parts.append(f"from {_short_tokens(before)}")
    elif after is not None:
        parts.append(
            f"{_short_tokens(after)} summary"
            if summary
            else f"now {_short_tokens(after)}"
        )
    if cause is None:
        if marker["trigger"] == "auto":
            parts.append("automatic")
        elif marker["trigger"] == "manual":
            parts.append("manual")
    elif (
        cause == conversation_compaction.CAUSE_THRESHOLD
        and marker.get("trigger_tokens") is not None
        and after is not None
        and after >= marker["trigger_tokens"]
    ):
        # At most one threshold compaction per turn: the next turn's end
        # is checked again.
        parts.append("still at or above the trigger")
    return " · ".join(parts)


def _compaction_failed_label(payload: dict) -> str:
    """The one-line error of a manual compaction that did not happen."""
    if payload.get("outcome") == "cancelled":
        return "Compaction stopped — the context was not compacted"
    reason = payload.get("detail") or payload.get("error")
    reason = " ".join(str(reason).split()) if reason else ""
    return (
        f"Compaction failed — {reason}"
        if reason
        else "Compaction failed — the context was not compacted"
    )


COMPACTION_NOT_REPORTED_LABEL = (
    "Compaction not reported — the harness finished without reporting a "
    "compaction"
)


STEER_FAILED_LABEL = (
    "Not confirmed in the running turn — this message was not resent"
)


def _transcript_activity_label(
    event_type: str, payload: dict, harness: str | None = None
) -> str:
    if event_type == "context.compacted":
        label = _compaction_label(payload, harness)
    elif event_type == "compaction.failed":
        label = _compaction_failed_label(payload)
    elif event_type == "compaction.not_reported":
        label = COMPACTION_NOT_REPORTED_LABEL
    elif event_type == "message.reground":
        label = "Re-ground line added to this message (context was compacted)"
    elif event_type == "message.steer.failed":
        label = STEER_FAILED_LABEL
    elif event_type == "permission.requested":
        label = "Waiting for permission"
    elif event_type == "input.requested":
        label = "Waiting for input"
    elif event_type == "run.interrupted":
        label = "Turn interrupted"
    elif event_type == "run.process.ended":
        label = payload.get("label", "Turn process ended")
    elif event_type == "run.unknown":
        label = "Turn outcome could not be proven"
    else:
        detail = payload.get("error") or payload.get("detail")
        label = f"Turn failed — {detail}" if detail else "Turn failed"
    return _utf8_prefix(label, TRANSCRIPT_MAX_ACTIVITY_LABEL_BYTES)


def _transcript_size(projection: dict) -> int:
    return len(
        json.dumps(
            projection,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
    )


def _transcript_truncation(
    *,
    reason: str,
    omitted_message_count: int,
    omitted_source_event_count: int,
    omitted_through_sequence: int,
    retained_from_sequence: int,
) -> dict:
    return {
        "reason": reason,
        "omitted_message_count": max(0, int(omitted_message_count)),
        "omitted_source_event_count": max(
            0, int(omitted_source_event_count)
        ),
        "omitted_through_sequence": max(0, int(omitted_through_sequence)),
        "retained_from_sequence": max(0, int(retained_from_sequence)),
    }


def _bound_transcript_response(
    projection: dict,
    *,
    limits: TranscriptLimits,
    total_messages: int,
    total_events: int,
    owners: dict[str, int] | None = None,
    keep: set[int] | frozenset[int] = frozenset(),
) -> None:
    """Drop the oldest whole turns until the page fits, then shorten texts.

    A reply goes with the message that owns it (``owners``: a message a
    running turn took owns what the turn said after it). Turns in ``keep``
    are dropped last: the promoted prompts the cursor already skips.
    """
    if _transcript_size(projection) <= limits.max_response_bytes:
        return
    owners = owners or {}

    items = projection["items"]
    projection["truncation"] = _transcript_truncation(
        reason="response_byte_limit",
        omitted_message_count=max(
            0,
            total_messages
            - len({item["message_id"] for item in items if item["kind"] == "user"}),
        ),
        omitted_source_event_count=0,
        omitted_through_sequence=0,
        retained_from_sequence=min(
            (int(item["order_sequence"]) for item in items),
            default=projection["through_sequence"],
        ),
    )

    def group_key(item: dict) -> tuple[str, int | str]:
        message_id = owners.get(item["item_id"], item.get("message_id"))
        return (
            ("message", int(message_id))
            if message_id is not None
            else ("item", item["item_id"])
        )

    while _transcript_size(projection) > limits.max_response_bytes:
        keys = []
        for item in items:
            key = group_key(item)
            if key not in keys:
                keys.append(key)
        removable = [
            key for key in keys
            if not (key[0] == "message" and key[1] in keep)
        ]
        if len(keys) <= 1 or not removable:
            break
        removed = removable[0]
        items[:] = [item for item in items if group_key(item) != removed]

    retained_from = min(
        (int(item["order_sequence"]) for item in items),
        default=projection["through_sequence"],
    )
    omitted_events = min(
        total_events,
        max(0, retained_from - 1),
    )
    retained_users = {
        item["message_id"] for item in items if item["kind"] == "user"
    }
    projection["truncation"] = _transcript_truncation(
        reason="response_byte_limit",
        omitted_message_count=max(0, total_messages - len(retained_users)),
        omitted_source_event_count=min(total_events, omitted_events),
        omitted_through_sequence=max(0, retained_from - 1),
        retained_from_sequence=retained_from,
    )

    for item in sorted(
        items,
        key=lambda candidate: len(str(candidate.get("text", "")).encode()),
        reverse=True,
    ):
        if _transcript_size(projection) <= limits.max_response_bytes:
            break
        text = item.get("text")
        if not isinstance(text, str) or not text:
            continue
        low = 0
        high = len(text.encode())
        while low < high:
            middle = (low + high + 1) // 2
            candidate = _utf8_prefix(text, middle)
            item["text"] = candidate
            item["text_truncated"] = True
            if _transcript_size(projection) <= limits.max_response_bytes:
                low = middle
            else:
                high = middle - 1
        item["text"] = _utf8_prefix(text, low)
        item["text_truncated"] = True

    if _transcript_size(projection) > limits.max_response_bytes:
        raise ApiError(
            503,
            "TRANSCRIPT_PROJECTION_UNAVAILABLE",
            "the transcript control envelope exceeds its response limit",
        )


def _transcript_projection(
    con,
    conversation_id: str,
    *,
    owner_user_id: int,
    cursor: str | None = None,
    limits: TranscriptLimits = DEFAULT_TRANSCRIPT_LIMITS,
) -> dict:
    if con.in_transaction:
        raise RuntimeError("transcript projection requires a fresh read view")

    con.execute("BEGIN")
    try:
        conversation = _require_conversation(
            con,
            conversation_id,
            owner_user_id,
        )
        before_message_id = None
        # The default page also shows the prompt that owns the newest reply
        # when it is older than the page's oldest one (decision #496: a PR
        # notice waits at the turn boundary while later messages join the
        # running turn, then runs last). The cursor names it, and older pages
        # leave out just that one.
        promoted: list[int] = []
        if cursor is not None:
            decoded = _cursor_decode(cursor, "transcript")
            before_message_id = decoded.get("before_message_id")
            promoted = decoded.get("promoted", [])
            if (
                decoded.get("kind") != "transcript"
                or decoded.get("projection_version")
                != TRANSCRIPT_PROJECTION_VERSION
                or decoded.get("conversation_id") != conversation_id
                or decoded.get("owner_user_id") != owner_user_id
                or not isinstance(before_message_id, int)
                or isinstance(before_message_id, bool)
                or before_message_id <= 0
                or not isinstance(promoted, list)
                or len(promoted) > TRANSCRIPT_MAX_PROMOTED
                or any(
                    not isinstance(value, int) or isinstance(value, bool)
                    for value in promoted
                )
            ):
                raise ApiError(
                    422,
                    "CURSOR_INVALID",
                    "transcript cursor does not match the requested scope",
                )
        through_sequence = int(
            con.execute(
                "SELECT COALESCE(MAX(sequence),0) FROM conversation_events "
                "WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()[0]
        )
        message_boundary = (
            " AND message_id<?" if before_message_id is not None else ""
        )
        message_params: list[object] = [conversation_id]
        if before_message_id is not None:
            message_params.append(before_message_id)
        if promoted:
            message_boundary += (
                " AND message_id NOT IN ("
                + ",".join("?" for _ in promoted)
                + ")"
            )
            message_params.extend(promoted)
        ranked_sql = (
            "WITH ranked AS ("
            " SELECT message_id,body,state,created_at,completed_at,"
            "ROW_NUMBER() OVER (ORDER BY message_id DESC) AS source_rank,"
            "COUNT(*) OVER (ORDER BY message_id DESC ROWS BETWEEN "
            "UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS total_messages,"
            "SUM(length(CAST(body AS BLOB))) OVER ("
            " ORDER BY message_id DESC ROWS UNBOUNDED PRECEDING"
            ") AS message_source_bytes "
            " FROM conversation_messages "
            " WHERE conversation_id=? AND message_kind='prompt'"
            + message_boundary
            + ")"
        )
        page_sql = (
            "SELECT * FROM ranked WHERE source_rank<=? "
            "AND (message_source_bytes<=? OR source_rank=1)"
        )
        active_run_id = conversation["active_run_id"]
        if cursor is None:
            # The newest reply's owner: the last message its run took before
            # it, or the run's trigger. Both lookups seek one index entry.
            message_rows = con.execute(
                ranked_sql
                + ", page AS ("
                + page_sql
                + "), latest AS (SELECT run_id,sequence FROM conversation_events"
                " WHERE conversation_id=? AND event_type='assistant.delta'"
                " ORDER BY sequence DESC LIMIT 1), anchor AS ("
                " SELECT COALESCE((SELECT took.message_id"
                " FROM conversation_events took WHERE took.run_id=latest.run_id"
                " AND took.event_type='message.steered'"
                " AND took.sequence<latest.sequence"
                " ORDER BY took.sequence DESC LIMIT 1),"
                "(SELECT own.trigger_message_id FROM conversation_runs own"
                " WHERE own.run_id=latest.run_id)) AS message_id FROM latest)"
                " SELECT page.*,0 AS promoted FROM page UNION ALL"
                " SELECT m.message_id,m.body,m.state,m.created_at,m.completed_at,"
                "NULL,NULL,NULL,1 FROM conversation_messages m"
                " WHERE m.message_id IN (SELECT message_id FROM anchor)"
                " AND m.conversation_id=? AND m.message_kind='prompt'"
                " AND m.message_id<(SELECT MIN(message_id) FROM page)",
                (
                    *message_params,
                    limits.max_turns,
                    limits.max_source_bytes,
                    conversation_id,
                    conversation_id,
                ),
            ).fetchall()
            paged = [row for row in message_rows if not row["promoted"]]
        else:
            message_rows = con.execute(
                ranked_sql + " " + page_sql,
                (*message_params, limits.max_turns, limits.max_source_bytes),
            ).fetchall()
            paged = list(message_rows)
        paged_ids = {int(row["message_id"]) for row in paged}
        promoted_ids = {
            int(row["message_id"]) for row in message_rows
        } - paged_ids
        # Keep the windows in index order; sort only the bounded prompt page.
        message_rows.sort(key=lambda row: int(row["message_id"]))
        total_messages = int(paged[0]["total_messages"]) if paged else 0
        message_source_bytes = max(
            (int(row["message_source_bytes"]) for row in paged),
            default=0,
        )
        remaining_source_bytes = max(
            1,
            limits.max_source_bytes - message_source_bytes,
        )
        message_ids = [int(row["message_id"]) for row in message_rows]
        marks = ",".join("?" for _ in message_ids)
        # A run that took a message on this page mid-turn (decision #496)
        # is projected too: what it said after that message belongs here.
        run_where = (
            f"r.trigger_message_id IN ({marks}) OR r.run_id IN ("
            "SELECT steer.run_id FROM conversation_steers steer "
            f"WHERE steer.state='delivered' AND steer.message_id IN ({marks}))"
            if marks
            else "0"
        )
        include_active_run = cursor is None and active_run_id is not None
        run_rows = con.execute(
            "SELECT r.run_id,r.trigger_message_id,r.state,"
            "r.started_at,r.ended_at,r.error_code,r.error_detail,"
            "r.harness_session_before,r.harness_session_after,r.runner_ref,"
            "(SELECT COUNT(*) FROM conversation_events evidence_count "
            " WHERE evidence_count.run_id=r.run_id "
            " AND evidence_count.event_type IN "
            " ('assistant.delta','tool.started','tool.completed',"
            "'permission.requested','input.requested','message.steered') "
            " AND evidence_count.sequence<=?) AS segmentation_evidence_count,"
            "(SELECT COALESCE(MAX(boundary.sequence),0) "
            " FROM conversation_events boundary "
            " WHERE boundary.run_id=r.run_id "
            " AND boundary.event_type IN "
            " ('tool.started','tool.completed','permission.requested',"
            "'input.requested','message.steered') "
            " AND boundary.sequence<=?) AS latest_boundary_sequence "
            "FROM conversation_runs r WHERE r.conversation_id=? AND ("
            + run_where
            + (" OR r.run_id=?" if include_active_run else "")
            + ") ORDER BY r.run_id",
            (
                through_sequence,
                through_sequence,
                conversation_id,
                *message_ids,
                *message_ids,
                *((int(active_run_id),) if include_active_run else ()),
            ),
        ).fetchall()
        run_ids = [int(row["run_id"]) for row in run_rows]
        event_scope = []
        event_scope_params: list[int] = []
        if message_ids:
            event_scope.append(f"message_id IN ({marks})")
            event_scope_params.extend(message_ids)
        if run_ids:
            run_marks = ",".join("?" for _ in run_ids)
            event_scope.append(f"run_id IN ({run_marks})")
            event_scope_params.extend(run_ids)
        if cursor is None:
            event_scope.append(
                "(message_id IS NULL AND run_id IS NULL AND event_type IN "
                "('permission.requested','input.requested','run.failed',"
                "'run.interrupted','run.unknown','run.process.ended',"
                "'context.compacted','compaction.failed',"
                "'compaction.not_reported'))"
            )
        event_scope_sql = " OR ".join(event_scope) or "0"
        event_rows = con.execute(
            "WITH ranked AS ("
            " SELECT sequence,event_type,payload_version,payload,message_id,"
            "run_id,created_at,"
            "ROW_NUMBER() OVER (ORDER BY sequence DESC) AS source_rank,"
            "COUNT(*) OVER () AS total_events,"
            "SUM(length(CAST(payload AS BLOB))) OVER ("
            " ORDER BY sequence DESC ROWS UNBOUNDED PRECEDING"
            ") AS source_bytes,"
            "COUNT(*) OVER ("
            " ORDER BY sequence ROWS BETWEEN UNBOUNDED PRECEDING "
            " AND 1 PRECEDING"
            ") AS older_count,"
            "LAG(sequence) OVER (ORDER BY sequence) AS prior_sequence,"
            "MAX(CASE WHEN run_id IS NOT NULL AND event_type IN "
            " ('tool.started','tool.completed','permission.requested',"
            "'input.requested','message.steered') THEN sequence ELSE 0 END) OVER ("
            " PARTITION BY run_id ORDER BY sequence "
            " ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW"
            ") AS segment_anchor_sequence "
            " FROM conversation_events "
            " WHERE conversation_id=? AND sequence<=? AND event_type!='run.process.snapshot' AND ("
            + event_scope_sql
            + ")"
            ") SELECT * FROM ranked "
            "WHERE source_rank<=? "
            "AND (source_bytes<=? OR source_rank=1) "
            "ORDER BY sequence",
            (
                conversation_id,
                through_sequence,
                *event_scope_params,
                limits.max_source_events,
                remaining_source_bytes,
            ),
        ).fetchall()

        total_events = (
            int(event_rows[0]["total_events"]) if event_rows else 0
        )
        secrets = tuple(sorted({
            value
            for value in (
                conversation["harness_session_ref"],
                *(
                    candidate
                    for row in run_rows
                    for candidate in (
                        row["harness_session_before"],
                        row["harness_session_after"],
                        row["runner_ref"],
                    )
                ),
            )
            if isinstance(value, str) and value
        }, key=len, reverse=True))

        warnings = []
        events = []
        for row in event_rows:
            sequence = int(row["sequence"])
            if int(row["payload_version"]) != 1:
                if len(warnings) < TRANSCRIPT_MAX_WARNINGS:
                    warnings.append({
                        "sequence": sequence,
                        "code": "UNSUPPORTED_PAYLOAD_VERSION",
                    })
                continue
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                payload = None
            if not isinstance(payload, dict):
                if len(warnings) < TRANSCRIPT_MAX_WARNINGS:
                    warnings.append({
                        "sequence": sequence,
                        "code": "MALFORMED_EVENT_PAYLOAD",
                    })
                continue
            if (
                row["event_type"] == "assistant.delta"
                and not isinstance(payload.get("text"), str)
            ):
                if len(warnings) < TRANSCRIPT_MAX_WARNINGS:
                    warnings.append({
                        "sequence": sequence,
                        "code": "MALFORMED_EVENT_PAYLOAD",
                    })
                continue
            projected_payload = _project_event_payload(
                row["event_type"],
                payload,
                secrets,
            )
            events.append({
                "sequence": sequence,
                "event_type": row["event_type"],
                "payload": projected_payload,
                "message_id": row["message_id"],
                "run_id": row["run_id"],
                "created_at": row["created_at"],
                "segment_anchor_sequence": int(row["segment_anchor_sequence"]),
            })

        accepted_sequence = {
            int(event["message_id"]): event["sequence"]
            for event in events
            if event["event_type"] == "message.accepted"
            and event["message_id"] is not None
        }
        # A message the running turn took mid-run (decision #496) sits where
        # that turn took it, between the replies before and after it.
        steered_by_run: dict[int, list[tuple[int, int]]] = {}
        for event in events:
            if (
                event["event_type"] == "message.steered"
                and event["message_id"] is not None
                and event["run_id"] is not None
            ):
                steered_by_run.setdefault(int(event["run_id"]), []).append(
                    (int(event["sequence"]), int(event["message_id"]))
                )
                if int(event["message_id"]) in accepted_sequence:
                    accepted_sequence[int(event["message_id"])] = event["sequence"]
        segments_by_run: dict[int, dict[int, list[dict]]] = {}
        context_tokens_by_run: dict[int, dict[int, int]] = {}
        context_measured: set[tuple[int, int]] = set()
        latest_assistant_anchor_by_run: dict[int, int] = {}
        latest_assistant_segment_by_run: dict[int, tuple[int, int, str]] = {}
        evidence_count_by_run: dict[int, int] = {}
        activities = []
        boundary_types = {
            "tool.started",
            "tool.completed",
            "permission.requested",
            "input.requested",
            "message.steered",
        }
        activity_types = {
            "permission.requested",
            "input.requested",
            "run.failed",
            "run.interrupted",
            "run.unknown",
            "run.process.ended",
            "context.compacted",
            "compaction.failed",
            "compaction.not_reported",
            "message.reground",
            "message.steer.failed",
        }
        for event in events:
            run_id = event["run_id"]
            if run_id is not None and (
                event["event_type"] == "assistant.delta"
                or event["event_type"] in boundary_types
            ):
                evidence_count_by_run[int(run_id)] = (
                    evidence_count_by_run.get(int(run_id), 0) + 1
                )
            if run_id is not None and event["event_type"] in boundary_types:
                latest_assistant_segment_by_run.pop(int(run_id), None)
            if event["event_type"] == "assistant.delta" and run_id is not None:
                run_id = int(run_id)
                native_anchor = event["segment_anchor_sequence"]
                segment = event["payload"].get("segment")
                if segment not in {"answer", "reasoning"}:
                    segment = "answer"
                previous = latest_assistant_segment_by_run.get(run_id)
                if previous is not None and previous[0] == native_anchor:
                    anchor = (
                        previous[1]
                        if previous[2] == segment
                        else event["sequence"]
                    )
                else:
                    anchor = native_anchor
                event["segment_anchor_sequence"] = anchor
                event["assistant_segment"] = segment
                latest_assistant_segment_by_run[run_id] = (
                    native_anchor,
                    anchor,
                    segment,
                )
                segments_by_run.setdefault(int(run_id), {}).setdefault(
                    anchor,
                    [],
                ).append(event)
                latest_assistant_anchor_by_run[int(run_id)] = anchor
            elif event["event_type"] == "usage" and run_id is not None:
                context_tokens = event["payload"].get("context_tokens")
                assistant_anchor = latest_assistant_anchor_by_run.get(int(run_id))
                if isinstance(context_tokens, int) and not isinstance(
                    context_tokens,
                    bool,
                ) and assistant_anchor is not None:
                    context_tokens_by_run.setdefault(int(run_id), {})[
                        assistant_anchor
                    ] = context_tokens
                    # Only a ``request`` reading is a context size. Anything
                    # else is a token figure of another meaning (a turn
                    # total from an unscoped event) and is labelled as such.
                    measured = (int(run_id), assistant_anchor)
                    if event["payload"].get("scope") == "request":
                        context_measured.add(measured)
                    else:
                        context_measured.discard(measured)
            elif event["event_type"] in activity_types:
                activities.append(event)

        run_by_message: dict[int, list] = {}
        run_by_id = {}
        for row in run_rows:
            run_by_id[int(row["run_id"])] = row
            run_by_message.setdefault(
                int(row["trigger_message_id"]),
                [],
            ).append(row)

        def complete_run(run) -> bool:
            return (
                evidence_count_by_run.get(int(run["run_id"]), 0)
                == int(run["segmentation_evidence_count"])
                or run["state"] in ("leased", "starting", "running")
            )

        host_by_message = {
            message_id: run_id
            for run_id, steered in steered_by_run.items()
            for _sequence, message_id in steered
        }
        items = []
        retained_messages = set()
        retained_runs = set()
        segment_runs = {}
        for message in message_rows:
            message_id = int(message["message_id"])
            order_sequence = accepted_sequence.get(message_id)
            message_runs = run_by_message.get(message_id, [])
            projected_runs = [run for run in message_runs if complete_run(run)]
            if order_sequence is None or (message_runs and not projected_runs):
                continue
            host = run_by_id.get(host_by_message.get(message_id, -1))
            if host is not None and complete_run(host):
                projected_runs.append(host)
            retained_messages.add(message_id)
            retained_runs.update(int(run["run_id"]) for run in projected_runs)
            segment_runs.update(
                (int(run["run_id"]), run) for run in projected_runs
            )
            items.append({
                "item_id": f"message:{message_id}",
                "kind": "user",
                "order_sequence": order_sequence,
                "message_id": message_id,
                "run_id": None,
                "created_at": message["created_at"],
                "text": message["body"],
                "state": message["state"],
                "completed_at": message["completed_at"],
                "text_truncated": False,
            })
        # Each reply belongs to the latest user message before it in its
        # run (the trigger, or a message the run took mid-turn) and is shown
        # on that message's page only, so pages never repeat or lose it.
        reply_owner: dict[str, int] = {}
        for run_id, run in sorted(segment_runs.items()):
            message_id = int(run["trigger_message_id"])
            steered = sorted(steered_by_run.get(run_id, []))
            segments = segments_by_run.get(run_id, {})
            for anchor, deltas in sorted(
                segments.items(),
                key=lambda entry: entry[1][0]["sequence"],
            ):
                owner = message_id
                for steered_sequence, steered_message in steered:
                    if steered_sequence >= deltas[0]["sequence"]:
                        break
                    owner = steered_message
                if owner not in retained_messages:
                    continue
                reply_owner[f"run:{run_id}:assistant:{anchor}"] = owner
                items.append({
                    "item_id": f"run:{run_id}:assistant:{anchor}",
                    "kind": "assistant",
                    "order_sequence": deltas[0]["sequence"],
                    "message_id": message_id,
                    "run_id": run_id,
                    "created_at": deltas[0]["created_at"],
                    "text": "".join(
                        delta["payload"]["text"] for delta in deltas
                    ),
                    "outcome": run["state"],
                    "segment": deltas[0]["assistant_segment"],
                    "segment_anchor_sequence": anchor,
                    "first_sequence": deltas[0]["sequence"],
                    "last_sequence": deltas[-1]["sequence"],
                    "context_tokens": context_tokens_by_run.get(
                        run_id,
                        {},
                    ).get(anchor),
                    "context_measured": (run_id, anchor) in context_measured,
                    "text_truncated": False,
                })

        for event in activities:
            message_id = (
                int(event["message_id"])
                if event["message_id"] is not None
                else None
            )
            if message_id is not None and message_id not in retained_messages:
                continue
            run_id = event["run_id"]
            # A steer failure explains its own message, which may sit on a
            # newer page than the run it was sent into: it stays with it.
            if (
                run_id is not None
                and int(run_id) not in retained_runs
                and not (
                    event["event_type"] == "message.steer.failed"
                    and message_id is not None
                )
            ):
                continue
            item = {
                "item_id": f"event:{event['sequence']}",
                "kind": "activity",
                "order_sequence": event["sequence"],
                "message_id": message_id,
                "run_id": (
                    int(run_id) if run_id is not None else None
                ),
                "created_at": event["created_at"],
                "activity_type": event["event_type"],
                "label": _transcript_activity_label(
                    event["event_type"],
                    event["payload"],
                    conversation["harness"],
                ),
                "sequence": event["sequence"],
            }
            if event["event_type"] == "context.compacted":
                item["compaction"] = _compaction_projection(event["payload"])
            items.append(item)
        items.sort(key=lambda item: (item["order_sequence"], item["item_id"]))

        message_source_limited = (
            len(paged) < min(total_messages - len(message_rows) + len(paged),
                             limits.max_turns)
        )
        source_reason = "source_byte_limit" if message_source_limited else None
        if len(event_rows) < total_events:
            if len(event_rows) < min(total_events, limits.max_source_events):
                source_reason = "source_byte_limit"
            elif source_reason is None:
                source_reason = "source_event_limit"
        turn_limited = total_messages > len(message_rows)
        reason = source_reason or ("turn_limit" if turn_limited else None)
        retained_from = min(
            (int(item["order_sequence"]) for item in items),
            default=through_sequence,
        )
        earliest_source = event_rows[0] if event_rows else None
        omitted_rows = [
            row for row in event_rows
            if int(row["sequence"]) < retained_from
        ]
        source_omitted = 0
        omitted_through = 0
        if earliest_source is not None and reason:
            source_omitted = (
                int(earliest_source["older_count"]) + len(omitted_rows)
            )
            omitted_through = max(
                int(earliest_source["prior_sequence"] or 0),
                max(
                    (int(row["sequence"]) for row in omitted_rows),
                    default=0,
                ),
            )
        older_cursor = None
        # Older pages leave out only the promoted prompts this page shows.
        shown_promoted = promoted_ids & retained_messages
        if paged and total_messages > len(paged) + len(shown_promoted):
            floor = min(paged_ids)
            skip = sorted(
                {value for value in promoted if value < floor}
                | shown_promoted
            )
            older_cursor = _cursor_encode({
                "v": 1,
                "kind": "transcript",
                "projection_version": TRANSCRIPT_PROJECTION_VERSION,
                "conversation_id": conversation_id,
                "owner_user_id": owner_user_id,
                "before_message_id": floor,
                **({"promoted": skip} if skip else {}),
            })
        projection = {
            "conversation_id": conversation_id,
            "projection_version": TRANSCRIPT_PROJECTION_VERSION,
            "through_sequence": through_sequence,
            "controls": {
                "conversation_version": int(conversation["version"]),
                "conversation_state": conversation["state"],
                "queued_count": int(conversation["queued_count"]),
                "active_run_id": (
                    int(active_run_id) if active_run_id is not None else None
                ),
                "close_requested_at": conversation["close_requested_at"],
                "compaction": _compaction_controls(conversation),
            },
            "items": items,
            "older_cursor": older_cursor,
            "truncation": (
                _transcript_truncation(
                    reason=reason,
                    omitted_message_count=max(
                        0, total_messages - len(retained_messages)
                    ),
                    omitted_source_event_count=source_omitted,
                    omitted_through_sequence=omitted_through,
                    retained_from_sequence=retained_from,
                )
                if reason
                else None
            ),
        }
        if include_active_run and int(active_run_id) in run_by_id:
            active_run = run_by_id[int(active_run_id)]
            active_segment = latest_assistant_segment_by_run.get(
                int(active_run_id)
            )
            projection["assistant_cursor"] = {
                "run_id": int(active_run_id),
                "segment_anchor_sequence": int(
                    active_segment[1]
                    if active_segment is not None
                    else active_run["latest_boundary_sequence"]
                ),
            }
        if cursor is None:
            # The context meter: the latest size and window the harness
            # reported, read from the events this page already loaded (the
            # projection's read budget is fixed). Either is None when it was
            # not reported; the page shows nothing rather than a guess.
            meter = conversation_compaction.meter_reading(reversed(events))
            # The auto-compact window the engine applies to this chat's next
            # turn: the harness's trigger in effect (saved, then environment,
            # then default; spec #275), or None when auto compaction is off,
            # the harness has no settings, or the model's reported window is
            # smaller. It is where the engine compacts, so Kimi and OpenCode
            # show a percentage too when a trigger is in effect for them.
            settings = compaction_settings.from_saved(
                conversation["harness"],
                tuple(
                    conversation[f"compaction_{column}"]
                    for column in compaction_settings.SAVED_COLUMNS
                ),
            )
            applied = (
                settings.effective_trigger if settings is not None else None
            )
            if (
                applied is not None
                and meter["context_window"] is not None
                and meter["context_window"] < applied
            ):
                applied = None
            meter["compact_window"] = applied
            # The cold-return rule, evaluated as the chat is opened: large
            # and idle past the settings means the provider cache is gone
            # and the next message re-reads the whole context. Idle is
            # measured from the last model activity, not from the chat row's
            # stamp, which close, reopen, rename and Stop all move. The page
            # re-checks the rule while it stays open, against this server's
            # clock (``server_time``), never its own. Never during a turn,
            # never for a managed participant. A closed chat counts when a
            # message would reopen it onto its stored session, which is how
            # the operator usually comes back to one.
            cold = conversation_compaction.cold_return_settings()
            server_now = datetime.now(timezone.utc)
            # Read from the events this page already loaded, like the meter:
            # the projection's read budget is fixed.
            last_model_activity = conversation_compaction.last_model_activity(
                reversed(events)
            )
            returnable = conversation["state"] in ("idle", "error") or (
                conversation["state"] == "closed"
                and conversation["conversation_scope"] == "normal"
                and bool(conversation["harness_session_ref"])
            )
            projection["cold_return"] = {
                **cold,
                "last_model_activity_at": last_model_activity,
                # Stated only when there is an activity to time against it:
                # a chat whose model never answered has nothing to go cold.
                "server_time": (
                    server_now.strftime("%Y-%m-%d %H:%M:%S")
                    if last_model_activity is not None
                    else None
                ),
                "due": (
                    returnable
                    and active_run_id is None
                    and not bool(conversation["sprint_managed"])
                    and conversation_compaction.cold_return_due(
                        meter["context_tokens"],
                        last_model_activity,
                        server_now,
                        cold,
                    )
                ),
            }
            projection["context"] = meter
        if warnings:
            projection["warnings"] = warnings
        _bound_transcript_response(
            projection,
            limits=limits,
            total_messages=total_messages,
            total_events=total_events,
            owners=reply_owner,
            keep=shown_promoted,
        )
        return projection
    finally:
        con.rollback()


def handle(method: str, path: str, headers_raw: str, raw_body: bytes) -> tuple:
    headers = _parse_headers(headers_raw)
    if not _host_ok(headers):
        return _err(
            403,
            "HOST_NOT_ALLOWED",
            "conversation API serves 127.0.0.1/localhost only",
        )
    parsed = urlparse(path)
    query = parse_qs(parsed.query, keep_blank_values=True)
    con = _db()
    try:
        try:
            operator = _operator(con, headers)
            if method in ("POST", "PATCH", "PUT", "DELETE") and not _mutation_site_ok(
                headers
            ):
                raise ApiError(
                    403, "NOT_SAME_ORIGIN", "cross-site conversation mutation rejected"
                )
            uploads = _UPLOADS_PATH.fullmatch(parsed.path)
            if uploads and method == "POST":
                # Raw file bytes, not JSON — routed before the body parse.
                return _create_upload(
                    con,
                    operator,
                    uploads.group(1),
                    raw_body,
                    (query.get("name") or [""])[0],
                )
            body = _body(raw_body)
            if parsed.path == "/api/conversations/shell-release" and method == "POST":
                return _release_shell(con, operator, body)
            if parsed.path == "/api/conversations":
                if method == "GET":
                    return _list_conversations(con, operator, query)
                if method == "POST":
                    return _create_conversation(con, operator, headers, body)
            detail = _DETAIL_PATH.fullmatch(parsed.path)
            if detail:
                conversation_id = detail.group(1)
                if method == "GET":
                    return _json(
                        200,
                        _conversation_projection(
                            _require_conversation(
                                con, conversation_id, operator["user_id"]
                            )
                        ),
                    )
                if method == "PATCH":
                    return _patch_conversation(con, operator, conversation_id, body)
            messages = _MESSAGES_PATH.fullmatch(parsed.path)
            if messages:
                conversation_id = messages.group(1)
                if method == "GET":
                    return _list_messages(con, operator, conversation_id, query)
                if method == "POST":
                    return _create_message(
                        con, operator, conversation_id, headers, body
                    )
            transcript = _TRANSCRIPT_PATH.fullmatch(parsed.path)
            if transcript and method == "GET":
                return _json(
                    200,
                    _transcript_projection(
                        con,
                        transcript.group(1),
                        owner_user_id=operator["user_id"],
                        cursor=_single_cursor(query, "transcript"),
                    ),
                )
            source = _SOURCE_PATH.fullmatch(parsed.path)
            if source and method == "GET":
                return _json(
                    200,
                    _source_projection(
                        con,
                        source.group(1),
                        owner_user_id=operator["user_id"],
                        query=query,
                    ),
                )
            compactions = _COMPACTIONS_PATH.fullmatch(parsed.path)
            if compactions and method == "POST":
                return _request_compaction(
                    con, operator, compactions.group(1), headers, body
                )
            interruptions = _INTERRUPTIONS_PATH.fullmatch(parsed.path)
            if interruptions and method == "POST":
                return _interrupt(con, operator, interruptions.group(1), headers, body)
            if _EVENTS_PATH.fullmatch(parsed.path) and method == "GET":
                return _err(
                    406,
                    "SSE_REQUIRED",
                    "conversation events require the live SSE transport",
                )
            return _err(
                404,
                "NO_SUCH_ROUTE",
                f"no conversation route: {method} {parsed.path}",
            )
        except ApiError as exc:
            if con.in_transaction:
                con.rollback()
            return _api_error(exc)
        except db_driver.OperationalError as exc:
            if con.in_transaction:
                con.rollback()
            if db_driver.is_busy_error(exc):
                return _err(
                    503,
                    "ENGINE_DB_BUSY",
                    "engine database is busy; retry this request",
                    {"retry_after": 2},
                )
            return _err(
                500,
                "INTERNAL_ERROR",
                "conversation request failed",
            )
        except Exception:  # noqa: BLE001 — uniform boundary for handler faults
            if con.in_transaction:
                con.rollback()
            return _err(
                500,
                "INTERNAL_ERROR",
                "conversation request failed",
            )
    finally:
        con.close()


def _sensitive_event_key(key: str) -> bool:
    lowered = key.lower()
    normalized = lowered.replace("-", "_")
    return (
        lowered in _SENSITIVE_EVENT_KEYS
        or normalized in _SENSITIVE_EVENT_KEYS
        or normalized.endswith(("_token", "_secret", "_credential"))
    )


def _redact_event_value(value, secrets: tuple[str, ...]):
    if isinstance(value, dict):
        return {
            key: _redact_event_value(child, secrets)
            for key, child in value.items()
            if not _sensitive_event_key(key)
        }
    if isinstance(value, list):
        return [_redact_event_value(child, secrets) for child in value]
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "[redacted]")
    return value


def _token_count(value) -> int | None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
        or int(value) != value
    ):
        return None
    return int(value)


def _usage_context_tokens(payload: dict) -> int | None:
    tokens = payload.get("tokens")
    if not isinstance(tokens, dict):
        return None
    for key in ("totalTokens", "total_tokens", "total"):
        total = _token_count(tokens.get(key))
        if total is not None:
            return total
    fields = (
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
    )
    values = [_token_count(tokens.get(key)) for key in fields]
    present = [value for value in values if value is not None]
    return sum(present) if present else None


def _project_event_payload(
    event_type: str,
    payload: dict,
    secrets: tuple[str, ...],
) -> dict:
    projected = _redact_event_value(payload, secrets)
    if event_type != "usage":
        return projected
    # An adapter that states a scope has already said what this event
    # measures: a ``request`` carries its own ``context_tokens``, and a
    # ``turn`` total or a ``subagent`` request is not the chat's context, so
    # no figure is derived for it. Only an event recorded before the scope
    # existed (or by an adapter that states none) falls back to the sum.
    if "scope" in payload:
        if (
            payload.get("scope") != "request"
            or _token_count(payload.get("context_tokens")) is None
        ):
            projected.pop("context_tokens", None)
        if _token_count(payload.get("context_window")) is None:
            projected.pop("context_window", None)
        return projected
    context_tokens = _usage_context_tokens(projected)
    if context_tokens is not None:
        projected["context_tokens"] = context_tokens
    return projected


def _event_projection(row, secrets: tuple[str, ...]) -> dict:
    payload = json.loads(row["payload"])
    return {
        "sequence": int(row["sequence"]),
        "event_type": row["event_type"],
        "payload_version": int(row["payload_version"]),
        "payload": _project_event_payload(row["event_type"], payload, secrets),
        "message_id": row["message_id"],
        "run_id": row["run_id"],
        "created_at": row["created_at"],
    }


def _stream_authorize(headers_raw: str, conversation_id: str):
    headers = _parse_headers(headers_raw)
    if not _host_ok(headers):
        raise ApiError(
            403,
            "HOST_NOT_ALLOWED",
            "conversation API serves 127.0.0.1/localhost only",
        )
    con = _db()
    try:
        operator = _operator(con, headers)
        # The stream bypasses `dispatch_http`, so the gate's origin rule for
        # a signed-in `GET /api/*` is applied here.
        if not browser_gate.site_ok("GET", "/api/conversations", headers):
            raise ApiError(
                403, "NOT_SAME_ORIGIN", "cross-site conversation stream rejected"
            )
        _require_conversation(con, conversation_id, operator["user_id"])
    finally:
        con.close()
    return headers


def _active_user(user_id: int) -> bool:
    """Whether a session's user is an active engine user (for the gate)."""
    con = _db()
    try:
        return con.execute(
            "SELECT 1 FROM users WHERE user_id=? AND is_active=1", (user_id,)
        ).fetchone() is not None
    finally:
        con.close()


def _stream_still_signed_in(headers) -> bool:
    """An open stream's authorisation point (Feature #94).

    A stream outlives the request that opened it, so the gate's one decision
    (`browser_gate.operator_session`: the cookie still verifies AND its user
    is still an active engine user) is made again at every turn of the loop:
    before each batch of events is read, and after each wait. A revoked
    session or a deactivated user therefore ends an open stream at its next
    event or its next heartbeat, whichever comes first. If the check cannot
    run, the stream ends: undecided is refused.
    """
    try:
        return browser_gate.operator_session(headers, _active_user) is not None
    except Exception:  # noqa: BLE001 — undecided is refused
        return False


_STREAM_SIGNED_OUT = (
    "event: " + browser_gate.SIGN_IN_REQUIRED + "\ndata: "
    + json.dumps(browser_gate.sign_in_required_payload(), separators=(",", ":"))
    + "\n\n"
).encode()


def _after_sequence(query, headers) -> int:
    cursor = query.get("cursor", [None])[0]
    last_event = headers.get("Last-Event-ID")
    raw_after = query.get("after", [None])[0]
    if cursor not in (None, "") and raw_after not in (None, ""):
        raise ApiError(
            422,
            "CURSOR_INVALID",
            "cursor and after are mutually exclusive",
        )
    if cursor:
        decoded = _cursor_decode(cursor, "event")
        after = _integer(decoded.get("sequence"), "event sequence")
    elif raw_after:
        after = _integer(raw_after, "after")
    else:
        after = 0
    if last_event not in (None, ""):
        after = max(after, _integer(last_event, "Last-Event-ID"))
    if after < 0:
        raise ApiError(422, "CURSOR_INVALID", "event sequence cannot be negative")
    return after


def _event_batch(conversation_id: str, after: int) -> list[dict]:
    con = _db()
    try:
        con.execute("BEGIN")
        secret_values = [
            row[0]
            for row in con.execute(
                "SELECT harness_session_ref FROM conversations "
                "WHERE conversation_id=? AND harness_session_ref IS NOT NULL "
                "UNION ALL SELECT harness_session_before FROM conversation_runs "
                "WHERE conversation_id=? AND harness_session_before IS NOT NULL "
                "UNION ALL SELECT harness_session_after FROM conversation_runs "
                "WHERE conversation_id=? AND harness_session_after IS NOT NULL "
                "UNION ALL SELECT runner_ref FROM conversation_runs "
                "WHERE conversation_id=? AND runner_ref IS NOT NULL",
                (conversation_id,) * 4,
            )
            if isinstance(row[0], str) and row[0]
        ]
        secrets = tuple(sorted(set(secret_values), key=len, reverse=True))
        rows = con.execute(
            "SELECT sequence,event_type,payload_version,payload,message_id,"
            "run_id,created_at FROM conversation_events "
            "WHERE conversation_id=? AND sequence>? "
            "ORDER BY sequence LIMIT ?",
            (conversation_id, after, SSE_BATCH),
        ).fetchall()
        return [_event_projection(row, secrets) for row in rows]
    finally:
        if con.in_transaction:
            con.rollback()
        con.close()


async def _stream_error(writer, exc: ApiError) -> None:
    status, headers, body = _api_error(exc)
    lines = [f"HTTP/1.1 {status} Error"]
    for key, value in headers:
        lines.append(f"{key}: {value}")
    lines.extend((f"Content-Length: {len(body)}", "Connection: close"))
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
    await writer.drain()
    writer.close()


async def stream_events(
    method: str,
    path: str,
    headers_raw: str,
    writer,
) -> bool:
    """Claim and serve a conversation event request; return False otherwise."""
    parsed = urlparse(path)
    match = _EVENTS_PATH.fullmatch(parsed.path)
    if match is None or method != "GET":
        return False
    conversation_id = match.group(1)
    try:
        headers = await asyncio.to_thread(
            _stream_authorize, headers_raw, conversation_id
        )
        after = _after_sequence(parse_qs(parsed.query), headers)
    except ApiError as exc:
        await _stream_error(writer, exc)
        return True
    except Exception:  # noqa: BLE001 — stream faults need a JSON response
        await _stream_error(
            writer,
            ApiError(500, "INTERNAL_ERROR", "conversation event stream failed"),
        )
        return True

    response_head = (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: text/event-stream\r\n"
        b"Cache-Control: no-store\r\n"
        b"X-Accel-Buffering: no\r\n"
        b"Connection: keep-alive\r\n\r\n"
    )
    subscription = conversation_events.Subscription(conversation_id)
    try:
        writer.write(response_head)
        await writer.drain()
        while True:
            if not await asyncio.to_thread(_stream_still_signed_in, headers):
                # Named, so the page can tell "signed out" from "offline";
                # its reconnect then meets the gate's 401.
                writer.write(_STREAM_SIGNED_OUT)
                await writer.drain()
                break
            observed = subscription.generation()
            events = await asyncio.to_thread(_event_batch, conversation_id, after)
            if events:
                for event in events:
                    after = event["sequence"]
                    data = json.dumps(
                        event,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    frame = (
                        f"id: {after}\nevent: {event['event_type']}\ndata: {data}\n\n"
                    ).encode()
                    writer.write(frame)
                await writer.drain()
                continue
            await asyncio.to_thread(
                subscription.wait,
                observed,
                SSE_HEARTBEAT_SECONDS,
            )
            if subscription.generation() == observed:
                writer.write(b": keepalive\n\n")
                await writer.drain()
    except (BrokenPipeError, ConnectionError, asyncio.CancelledError):
        pass
    finally:
        subscription.close()
        writer.close()
    return True
