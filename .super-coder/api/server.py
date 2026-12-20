#!/usr/bin/env python3
"""super-coder review layer — a localhost server.

One process serves the JSON API and the static review UI on a single per-fork
port (see scripts/ports.py + api/transport.py). The review layer stays
zero-dependency stdlib; the transport pins `websockets` for its one-port
multiplex (WS upgrades answer unavailable). Single-user, localhost — network
controls are the operator's, exactly like superCC's API surface.

It is a REVIEW layer over the live `shell_db.db`. The law-curated fields (seed,
L&S) are returned for reading but have **no write endpoint at all** — not a
disabled control, an absent route (Laws 2-4, 7; spec §GUI). Editable: a shell's
operational fields (current_state, connections, workspace) + skill grants;
roadmap rows; non-frozen documents; flags (create / resolve).

Run:
    python3 .super-coder/api/server.py [--port N]
    (defaults to the derived port from scripts/ports.py)
"""
from __future__ import annotations

import asyncio
import base64
import errno
import gzip
import hashlib
import http.client
import io
import ipaddress
import json
import logging
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, urlsplit, parse_qs, quote, unquote
from html import escape as _html_escape

ENGINE = Path(__file__).resolve().parents[1]
REPO_ROOT = ENGINE.parent
UI_DIR = ENGINE / "ui"

# Rolling webapp event log — visibility into what the API actually did, since a
# publish/snapshot that "looked done" gave no trace to inspect after the fact.
# ONE file, last LOG_MAX_EVENTS end-to-end events, JSON-per-line so it's both
# greppable and machine-parseable (the multi-line step trace rides in `detail`,
# keeping each event a single physical line so the roll is a line-count trim).
# Local + ephemeral: under the gitignored .super-coder/logs/, never committed.
LOG_DIR = ENGINE / "logs"
LOG_PATH = LOG_DIR / "webapp.log"
LOG_MAX_EVENTS = 20
# mem get decisions default index size (#274) — active rows, newest-first.
# A size backstop behind the semantic filter (superseded rows excluded); the
# client footer names what was hidden, so the cap is never silent.
DECISIONS_INDEX_CAP = 30
# mem get narrative --list: the caller's most recent session archives.
NARRATIVE_INDEX_CAP = 10


def _narrative_line_count(narrative: "str | None") -> int:
    """The `[HH:MM]` lines of one archive."""
    return sum(1 for line in (narrative or "").splitlines()
               if line.startswith("["))


def _narrative_is_stub(narrative: "str | None") -> bool:
    """Nothing recorded: the narrative is empty, or exactly what a session
    opens with — the `# …` title, `## Narrative`, one `[HH:MM] Session start.`
    line. ANY other text counts as recorded, timestamped or not: the POST
    endpoint appends its `text` verbatim."""
    lines = [ln.strip() for ln in (narrative or "").splitlines() if ln.strip()]
    if lines and lines[0].startswith("# "):
        lines.pop(0)
    if lines and lines[0] == "## Narrative":
        lines.pop(0)
    return not lines or (
        len(lines) == 1 and lines[0].startswith("[")
        and lines[0].endswith("] Session start."))


_LOG_LOCK = threading.Lock()

sys.path.insert(0, str(ENGINE / "scripts"))
import active_chat_registry  # noqa: E402  (one-active-chat lookup for shell wakes)
import agent_scratch  # noqa: E402, RUF100
import wake_seat  # noqa: E402  (CLI recipients never get browser wake turns)
import artifact_policy  # noqa: E402
import run_seat
import seat_conversion
import backfill_shell_api_keys  # noqa: E402  (startup key provisioning)
import compaction_cards  # Harness cards: compaction settings + data, spec #275
import compaction_settings  # per-harness compaction settings, spec #275
import conversation_retention
import conversation_broker  # noqa: E402  (Feature #24 durable turn service)
import conversation_launch  # noqa: E402  (canonical shell launch preparation)
import conversation_reaper  # noqa: E402  (Feature #31 orphan process ladder)
import db_driver  # noqa: E402
import document_retirement  # noqa: E402  (shared retirement projection + chain rule, doc #251)
import engine_identity  # noqa: E402  (caller identity for engine-internal children)
import git_hygiene  # noqa: E402  (live repo dirty/stale/clean snapshot)
import harness_surfaces  # noqa: E402  (authoritative per-harness surfaces)
import instance_state  # noqa: E402
import mem_credentials  # noqa: E402  (runtime Admin credential provisioning, spec #30 req 11)
import runtime_flags  # noqa: E402  (system-managed non-blocking runtime advisories)
import sandbox_resources  # noqa: E402  (Docker cgroup OOM diagnostics)
import sprint_close  # noqa: E402  (Sprints v2 conformance + report evidence)
import sprint_cleanup  # noqa: E402  (successful-close worktree cleanup recovery)
import sprint_domain  # noqa: E402  (Sprints v2 work dispatch authority)
import sprint_message_delivery  # noqa: E402  (Sprints v2 inbox acceptance)
import sprint_recovery  # noqa: E402  (Sprints v2 pause/resume reconciliation)
import sprint_review_loop  # noqa: E402  (Sprints v2 Dev/Review command surface)
import sprint_runtime  # noqa: E402  (Sprint dispatch + engine wake delivery)
import sprint_board  # noqa: E402  (read-only Sprints v2 FnB board projections)
import skill_projection  # noqa: E402  (exact bounded grant mirrors)
import skill as skill_mod  # noqa: E402  (planner-owned fork-local catalogue)
sys.path.insert(0, str(ENGINE / "api"))
import conversation_routes  # noqa: E402  (Feature #24 browser conversations)
import log_lines  # noqa: E402  (UTC line stamps for server.log)
import request_timing  # noqa: E402  (process-local buffered request diagnostics)
import review_routes  # noqa: E402  (Feature #26 browser Diff review)
import project_dependencies  # noqa: E402  (on-demand manifest dependency list)
import ports as ports_mod  # noqa: E402
import shell_factory  # noqa: E402
import snapshot as snapshot_mod  # noqa: E402  (engine_skill_names — origin rule)
import state_relocation  # noqa: E402  (runtime/maintenance ownership)
import sprint_participant_chats  # noqa: E402  (registry-backed Sprint wake chats)
import sprint_pr_watcher  # noqa: E402  (engine-wide PR subscription observation)
import model_catalog  # noqa: E402  (live model-id suggestions, sibling module)
import route_bindings  # noqa: E402  (shared durable model-route freshness gate)
import engine_ops  # noqa: E402  (where the host-side engine-ops service is)
import engine_update  # is an engine update available — the drawer badge
import browser_gate  # noqa: E402  (the sign-in gate: default deny, Feature #94)
import cli_credential  # noqa: E402  (the engine CLI credential for sc verbs)
import analytics  # noqa: E402  (token & session analytics sweep — doc #11)
import analytics_retention
import token_parsers  # noqa: E402  (harness roster + per-parser data dirs)
from quota_probes import dispatch as quota_dispatch  # noqa: E402  (account quota probes — doc #49)
import vm as vm_mod  # noqa: E402  (Windows Test VM — config + live checks)
import ts as ts_mod  # noqa: E402  (tailnet — config + live checks)
import pm2 as pm2_mod  # noqa: E402  (host pm2 stack — config + live checks)
import broker_policy as broker_policy_mod  # noqa: E402  (host-private ts/pm2/db policy)
import browser as browser_mod
import services as services_mod  # noqa: E402  (Scripts-page service toggles)
import web_search as web_search_mod  # noqa: E402  (Tavily — key store + client, doc #215)
import task_context  # noqa: E402  (six-part task/work-unit projection, doc #187)
sys.path.insert(0, str(ENGINE / "render"))
import flat as flat_render  # noqa: E402  (document render-path ownership)

# Broker policy is set only by the host operator with the host CLI (decision
# #479, flag #789); no API route writes it or runs a check on a candidate.
_POLICY_HOST_ONLY = {
    "ok": False, "error": "policy_host_only",
    "message": ("broker policy is host-private: the host operator sets it in a "
                "host terminal with ./sc ts init / add-host / remove-host or "
                "./sc broker-policy set|adopt <ts|pm2|db>"),
}

# Startup validates ``instance_state.active_database_path`` in ``main`` before
# this recovery-safe target is opened by any route or daemon.
# Normal activation contract: DB_PATH = instance_state.active_database_path(ENGINE)
DB_PATH = instance_state.maintenance_database_path(ENGINE)

# The app SHELL stays a frozen route table (spec #48): a closed set that
# changes only by a deliberate edit here, and index.html is where the CSP
# header hangs. Adding one is a route change its author is already looking
# at: theme.js joined in spec #270, because the theme has to be applied from
# <head> before first paint and the CSP forbids doing that inline. Vendored
# assets are the opposite population — see _VENDOR_TYPES below.
_STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/theme.js": ("theme.js", "application/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    # The sign-in page and the files it loads (Feature #94). These, and
    # `/vendor/qrcode.js`, are the only static files `browser_gate.OPEN_ROUTES`
    # serves to a visitor who has not signed in; `/style.css` and `/theme.js`
    # above are shared with the app shell.
    "/signin.html": ("signin.html", "text/html; charset=utf-8"),
    "/signin.js": ("signin.js", "application/javascript; charset=utf-8"),
    "/signin.css": ("signin.css", "text/css; charset=utf-8"),
}
# The pages: each carries the CSP, and the app shell renews the session cookie.
_PAGES = frozenset(("index.html", "signin.html"))

# Vendored assets resolve PER REQUEST against `ui/vendor/` (spec #48). The
# frozen table above ages at a different rate than the file bodies it points
# at: bodies are read from disk every request, so pulling the repo under a
# running server updated every registered asset instantly while a NEWLY
# vendored one stayed unreachable until a restart. That shipped a current
# app.js to a browser against a server that would not serve its dependencies —
# a state neither version was tested in (the 2026-07-25 GUI outage: xterm's
# addon-fit.js on disk, 404 from the route table).
#
# This mapping is the ALLOWLIST the frozen table used to be — the second job it
# was quietly doing, and the one any replacement has to keep. Suffix decides the
# content type; nothing is ever sniffed from bytes. `.map` is deliberately
# absent (ruled this round): a source map is a debugging affordance this
# loopback GUI does not need to serve, and widening this dict is a filesystem
# tenancy decision, not a convenience one.
_VENDOR_TYPES = {
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".woff2": "font/woff2",
    ".png": "image/png",
    ".svg": "image/svg+xml",
}


def _resolve_vendor(rel: str) -> tuple:
    """Resolve one `/vendor/` request path to a servable file.

    `rel` is the ALREADY-DECODED remainder of the URL path. Returns
    `(Path, content-type)` on a hit and `(None, <the gate that said no>)` on a
    miss — the miss reason is served to the operator, because the SHAPE of a
    404 was the entire diagnosis in the incident this route comes from.

    Gate order is the security contract, not a style choice: decoding precedes
    containment (checking first and decoding after is the classic hole), and
    resolution precedes the bound check (which is what makes a symlink out of
    the tree fail the same way `..` does).
    """
    root = (UI_DIR / "vendor").resolve()
    try:
        ctype = _VENDOR_TYPES.get(Path(rel).suffix.lower())
        if ctype is None:
            return None, "suffix not allowlisted"
        candidate = (root / rel).resolve()
        if not candidate.is_relative_to(root):
            return None, "outside the vendor root"
        # Regular files only: no directory listings, no devices, and no bare
        # `/vendor/` prefix.
        if not candidate.is_file():
            return None, "no such file"
    except (OSError, ValueError):
        # A path the filesystem itself refuses to interpret — NUL bytes, a
        # name too long, a symlink loop — is a miss, not a server fault. The
        # read below stays OUTSIDE this guard on purpose: a file that passed
        # every gate and still cannot be read is a real fault and must be
        # loud, not a 404 claiming it was never there.
        return None, "unresolvable path"
    return candidate, ctype


# On-disk files a shell links in chat (`/api/local-file/<absolute path>`): the
# browser will not follow a `file://` link from an http page, so the GUI
# rewrites those links to this route. Two gates, both on the RESOLVED path so a
# symlink cannot launder its target (decision #499): the file must sit inside
# the directory this Subfloor runs from (`REPO_ROOT` — the checkout, its
# worktrees and state), and its suffix must be something a shell shows the
# operator (pages, pictures, video, PDF), never configs, keys or text that may
# hold secrets. The body is buffered by the transport, hence the size cap.
_LOCAL_FILE_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".svg": "image/svg+xml",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".pdf": "application/pdf",
}
_LOCAL_FILE_MAX_BYTES = 256 * 1024 * 1024
# Same-origin script is operator-equivalent (spec #26), and these files are not
# the engine's: a page renders with its own images and styles, but no script
# runs, nothing posts, and it cannot be framed. A script-driven report shows
# its static markup only.
_LOCAL_FILE_CSP = (
    "default-src 'self' data: blob: https:; script-src 'none'; "
    "style-src 'self' 'unsafe-inline' data: https:; object-src 'none'; "
    "connect-src 'none'; form-action 'none'; base-uri 'none'; "
    "frame-ancestors 'none'")


def _open_local_file(raw: str, within: str | None = None) -> tuple:
    """`(fd, stat, content-type)` for one decoded absolute path, or
    `(None, <the gate that said no>, None)`. The caller closes the fd.

    `within` narrows the root for a chat's RELATIVE link: the resolved file
    must also sit inside that directory (the conversation's own worktree), so
    a symlink there cannot reach a sibling checkout, the project or anything
    else under the Subfloor directory. A worktree that is the Subfloor
    directory itself still excludes the other chats' `.sc-worktrees/`.
    `within` is the canonical path recorded when the conversation was
    created, and it stays the authority: if it, or a directory above it, has
    since been replaced by a symlink, it is not re-resolved to wherever that
    now points; the request fails closed. Absolute links pass no `within`
    and keep the project-wide gate.

    The containment check and the read must be about the SAME file: a check
    on the path followed by a plain open lets a directory be swapped for a
    symlink in between — inside the root, or above it (`/work` turned into a
    link to another checkout). So the open walks down from the filesystem
    root through every component of the resolved path with `O_NOFOLLOW`. The
    resolved path has no symlinks left, so meeting one (`ELOOP`, or
    `ENOTDIR` for a directory) means the tree changed under us; that is a
    containment refusal, never a "missing" that could earn a project-copy
    offer. The type and size are taken from the open descriptor.
    """
    if not raw.startswith("/"):
        return None, "not an absolute path", None
    root = os.path.realpath(REPO_ROOT)
    try:
        resolved = os.path.realpath(raw)
    except (OSError, ValueError):
        return None, "unresolvable path", None
    if not resolved.startswith(root + os.sep):
        return None, "outside the Subfloor directory", None
    if within is not None:
        scope = os.path.normpath(within)
        try:
            moved = not os.path.isabs(scope) or os.path.realpath(scope) != scope
        except (OSError, ValueError):
            moved = True
        if moved:
            return None, _LOCAL_FILE_OUTSIDE_WORKTREE, None
        if scope != root and not scope.startswith(root + os.sep):
            return None, "outside the Subfloor directory", None
        if (not resolved.startswith(scope + os.sep)
                or conversation_routes.inside_other_checkouts(resolved, scope)):
            return None, _LOCAL_FILE_OUTSIDE_WORKTREE, None
    ctype = _LOCAL_FILE_TYPES.get(Path(resolved).suffix.lower())
    if ctype is None:
        return None, "file type not served (html, images, video, pdf only)", None
    parts = resolved.split(os.sep)[1:]
    nofollow = os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    # `O_PATH` (Linux) walks directories the server may search but not list.
    directory = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | nofollow
    fd = -1
    try:
        fd = os.open(os.sep, directory)
        for i, part in enumerate(parts):
            last = i == len(parts) - 1
            nxt = os.open(part, os.O_RDONLY | os.O_NONBLOCK | nofollow if last else directory,
                          dir_fd=fd)
            fd, previous = nxt, fd
            os.close(previous)
    except (OSError, ValueError) as exc:
        if fd >= 0:
            os.close(fd)
        code = getattr(exc, "errno", None)
        if code in (errno.ELOOP, errno.ENOTDIR):
            return None, (_LOCAL_FILE_OUTSIDE_WORKTREE if within is not None
                          else "outside the Subfloor directory"), None
        # Only a name that is not there is a miss (and may earn a
        # project-copy offer); a permission or I/O error is not.
        return None, _LOCAL_FILE_MISSING if code == errno.ENOENT else _LOCAL_FILE_UNAVAILABLE, None
    try:
        info = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None, _LOCAL_FILE_UNAVAILABLE, None
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        return None, _LOCAL_FILE_UNAVAILABLE, None
    if info.st_size > _LOCAL_FILE_MAX_BYTES:
        os.close(fd)
        return None, "file larger than 256 MiB", None
    return fd, info, ctype


_LOCAL_FILE_MISSING = "no such file on the API server's filesystem"
_LOCAL_FILE_UNAVAILABLE = "file cannot be served (unreadable or not a regular file)"
_LOCAL_FILE_OUTSIDE_WORKTREE = "outside this chat's worktree"


def _read_local_file(raw: str, within: str | None = None) -> tuple:
    """`(bytes, content-type)` for one decoded absolute path, or
    `(None, <the gate that said no>)`, through `_open_local_file`'s gates and
    with a bounded read."""
    fd, info_or_reason, ctype = _open_local_file(raw, within)
    if fd is None:
        return None, info_or_reason
    try:
        with os.fdopen(fd, "rb") as f:
            data = f.read(_LOCAL_FILE_MAX_BYTES + 1)
    except (OSError, ValueError):
        return None, _LOCAL_FILE_UNAVAILABLE
    if len(data) > _LOCAL_FILE_MAX_BYTES:
        return None, "file larger than 256 MiB"
    return data, ctype


def _project_shared_alternate(parts: list[str]) -> str | None:
    """The project handoff copy to OFFER when a chat's relative
    `shared/<parts>` link misses in its own worktree, or None.

    Subfloor's handoff folder is `REPO_ROOT/shared`; every non-admin chat
    runs in its own worktree, whose `shared/` is a different folder. The
    worktree copy always wins and nothing is substituted: the miss stays a
    404 and this copy is only named on it, as a separate absolute link that
    goes through every gate again when clicked. Offered only if the project
    folder is a real directory and the copy passes the gates confined to it,
    so a symlink there cannot point the offer into another chat's worktree.
    """
    root = os.path.realpath(REPO_ROOT)
    folder = os.path.join(root, "shared")
    if os.path.realpath(folder) != folder:
        return None
    candidate = os.path.join(folder, *parts)
    fd, _, _ = _open_local_file(candidate, within=folder)
    if fd is None:
        return None
    os.close(fd)
    return candidate


def _project_shared_miss_page(relative: str, alternate: str) -> bytes:
    """A 404 body that says the chat's file is missing and names the
    project's copy as a different file — never a silent substitute."""
    href = "/api/local-file" + quote(alternate)
    return (
        "<!doctype html><meta charset=\"utf-8\">"
        "<title>Not in this chat's worktree</title>"
        "<h1>Not in this chat's worktree</h1>"
        f"<p>No such file in this chat's worktree: <code>{_html_escape(relative)}</code></p>"
        "<p>The project's shared folder has a file with the same name. It is a "
        "different copy, so check that it is the one you want:</p>"
        f"<p><a id=\"project-shared\" href=\"{_html_escape(href)}\">"
        f"Open the project shared copy: <code>{_html_escape(alternate)}</code></a></p>"
    ).encode()


def _serve_conversation_file(method: str, path: str, headers_raw: str) -> tuple:
    """GET `/api/conversations/{cv}/file/<relative path>`: a page, picture,
    video or PDF a chat linked relative to its worktree. The conversation
    route checks the session, the owner and the path; the file is then read
    through the same gates as `/api/local-file`, confined to that worktree,
    with the same headers. A page's own relative assets resolve back to this
    route, so each one gets the same checks."""
    # `urlsplit`, not `urlparse`: a `;` is part of a file name
    # (`asset;v2.png`), not path parameters to discard.
    target = conversation_routes.relative_file_target(method, path, headers_raw)
    if isinstance(target[0], int):
        return target
    worktree, parts = target
    headers = [("Cache-Control", "no-store"),
               ("Content-Security-Policy", _LOCAL_FILE_CSP),
               ("X-Content-Type-Options", "nosniff")]
    data, ctype_or_reason = _read_local_file(os.path.join(worktree, *parts), worktree)
    if data is not None:
        return 200, [("Content-Type", ctype_or_reason), *headers], data
    alternate = (_project_shared_alternate(parts[1:])
                 if ctype_or_reason == _LOCAL_FILE_MISSING
                 and parts[0] == "shared" and len(parts) > 1 else None)
    if alternate:
        return 404, [("Content-Type", "text/html; charset=utf-8"), *headers], \
            _project_shared_miss_page("/".join(parts), alternate)
    return 404, [("Content-Type", "text/plain; charset=utf-8"),
                 ("Cache-Control", "no-store")], ctype_or_reason.encode()

# The localhost authorities for the socket sources in the CSP below. No
# `[::1]`: a CSP host-source has no grammar for a bracketed IPv6 literal, so
# browsers log it as an invalid source on every page load and ignore it — it
# never granted anything. A page served from `[::1]` still has `'self'`.
_CSP_HOSTS = ("127.0.0.1", "localhost")


def _csp(port: int, engine_ops_port: int | None = None) -> str:
    """Content-Security-Policy for the app shell (spec #20 Security And
    Privacy; spec #26 Trust Boundary, where same-origin script execution is
    operator-equivalent and this header is therefore release-critical):
    vendored scripts and same-origin connections only.

    `connect-src` names the socket origins EXPLICITLY. It used to read
    `'self' ws: wss:`, and conformance finding SC-152 was right that this
    contradicted the "same-origin only" claim standing next to it: `ws:` and
    `wss:` are CSP *scheme-sources*, and a scheme-source matches any host
    using that scheme (https://www.w3.org/TR/CSP3/#match-url-to-source-expression).
    That left injected same-origin script an outbound WebSocket channel to
    anywhere — the exact containment the policy exists to provide. Naming
    `scheme://host:port` closes it to this server's own origins.

    The socket origins are listed rather than left to `'self'` alone because
    `'self'` matching ws/wss arrived late and unevenly across browsers, and
    the terminal stream is not a feature to lose to a browser-version
    difference. Styles keep 'unsafe-inline' — the no-build UI sets style
    attributes via DOM and the doc renderer emits inline styling; scripts
    stay strict.
    """
    sockets = " ".join(f"{scheme}://{host}:{port}"
                       for host in _CSP_HOSTS for scheme in ("ws", "wss"))
    # The host-side engine-ops service is a second loopback origin the browser
    # calls directly (spec #270). Port-exact, like the sockets, and absent
    # until this install has allocated that port.
    if engine_ops_port is not None:
        sockets += "".join(f" http://{host}:{engine_ops_port}"
                           for host in _CSP_HOSTS)
    return ("default-src 'self'; script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            f"connect-src 'self' {sockets}; img-src 'self' data:; "
            "font-src 'self'; object-src 'none'; base-uri 'none'; "
            "frame-ancestors 'none'")


# Rebound in main() once the real port resolves — the socket sources are
# port-exact, so a fork on a non-default port would otherwise refuse its own
# terminal stream. This default only covers a shell rendered without main().
_CSP = _csp(8800)

# md-converter inline deep-link. The doc's markdown rides IN the URL as the `c=`
# param — gzip → base64url (no padding) — which the live md-converter decodes on
# mount (src/lib/inline). One source: no md-converter fork, no upload, no fetch.
# Contract is byte-identical to its TS encoder; mtime=0 keeps the URL deterministic.
MDC_BASE = "https://md-converter.designs-os.com"


def mdc_url(markdown: str) -> str:
    packed = base64.urlsafe_b64encode(
        gzip.compress((markdown or "").encode(), mtime=0)).rstrip(b"=").decode()
    return f"{MDC_BASE}/?c={packed}"


def log_event(op: str, *, ok: bool, detail, **fields) -> None:
    """Append one end-to-end event to the rolling webapp log, trimmed to the last
    LOG_MAX_EVENTS. `op` names the operation (publish/snapshot/error/…), `detail`
    is the step trace (a list, or a string we split on newlines), and **fields
    carries op-specific keys (pushed, pr_url, path, …). Best-effort: a logging
    failure must NEVER break the request it records — the log is for visibility,
    not correctness, so any I/O error is swallowed."""
    if isinstance(detail, str):
        detail = detail.splitlines()
    event = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
             "op": op, "ok": ok, **fields, "detail": detail}
    line = json.dumps(event, ensure_ascii=False)
    with _LOG_LOCK:
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            prev = LOG_PATH.read_text().splitlines() if LOG_PATH.exists() else []
            prev.append(line)
            LOG_PATH.write_text("\n".join(prev[-LOG_MAX_EVENTS:]) + "\n")
        except OSError:
            pass


def read_log() -> list[dict]:
    """The rolling log as a list of event dicts, oldest→newest. Tolerates a
    partially-written or corrupt line rather than failing the whole read."""
    out: list[dict] = []
    try:
        text = LOG_PATH.read_text()
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            out.append({"op": "?", "ok": False, "detail": [line]})
    return out


# Shell fields the review layer may write. seed/L&S/system_prompt/mandate are
# deliberately ABSENT — the law says the shell curates them, so there is no door.
# display_name is operator-set at creation, so the operator may also correct it.
SHELL_EDITABLE = {"current_state", "display_name"}  # workspace + connections both retired (B5)
# display_name is editable (#288): it was settable exactly once, at open, so a
# flag opened without a name could never be given one — and an unnamed flag is
# the one referred to by bare integer, which is the precondition for #149's
# id/name collision. Same reasoning as SHELL_EDITABLE above.
FLAG_EDITABLE = {"resolved", "resolution_notes", "description", "display_name",
                 "feature_id", "priority"}
ROADMAP_EDITABLE = {"title", "roadmap_status", "summary", "sort_order", "project_id"}

# Typed traffic on the generic shell_messages bus.
MESSAGE_KINDS = {"shell", "task", "result"}
# spec_tasks lifecycle — 'cancelled' (#342) closes a task whose work moved in
# a feature split/re-scope without lying that it was built. Validated here so
# a typo'd status is a 400, not a raw CHECK-constraint 500.
TASK_STATUSES = {"pending", "in_progress", "done", "cancelled"}
# A plan is OPEN while any of its tasks is outside this set. Named once so a
# reader of `retire` and a reader of the task lifecycle see the same rule.
TERMINAL_TASK_STATUSES = {"done", "cancelled"}
# The status each refused Harness-card compaction request is answered with.
COMPACTION_REFUSAL_STATUS = {
    "COMPACTION_HARNESS_UNKNOWN": 404,
    "COMPACTION_SETTING_UNKNOWN": 422,
    "COMPACTION_SETTING_INVALID": 422,
    "COMPACTION_SETTINGS_EMPTY": 400,
    "COMPACTION_DAYS_INVALID": 400,
}


def db():
    return db_driver.connect(DB_PATH)


def require_current_schema(db_path=DB_PATH,
                           migrations_dir=ENGINE / "migrations") -> None:
    """Fail loudly before new engine code touches an older DB schema.

    A pre-fix updater can materialize the target engine and pin before its
    live-state refusal fires.  The newly installed server must therefore
    recognize that half-applied floor from the migration ledger before key
    provisioning or request handling reaches a column the old DB does not have.
    """
    expected = {path.name for path in migrations_dir.glob("*.sql")}
    con = db_driver.connect(db_path)
    try:
        table = con.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        applied = set() if table is None else {
            row[0] for row in con.execute(
                "SELECT filename FROM schema_migrations")
        }
    except db_driver.OperationalError:
        applied = set()
    finally:
        con.close()

    missing = sorted(expected - applied)
    if not missing:
        return
    names = ", ".join(missing)
    ref_path = REPO_ROOT / ".sc-state" / "engine.ref"
    ref = ref_path.read_text().strip()[:12] if ref_path.exists() else "un-pinned"
    sys.exit(
        "server: installed engine/DB schema mismatch — "
        f"installed engine {ref} requires migrations that "
        f"{Path(db_path).name} has not applied; its ledger is missing "
        f"{len(missing)} required "
        f"migration(s): {names}\n"
        "Refusing startup before first DB use; continuing would run new code "
        "against an old schema.\n"
        "Recovery: run `./sc rollback --engine-only` to restore the previous "
        "engine/pin while preserving this unchanged DB, then retry "
        "`./sc update`.")


def rows(cur) -> list[dict]:
    return [dict(r) for r in cur.fetchall()]


def _json_default(o):
    # SQLite hands back bytes for BLOB columns (and for TEXT rows written as
    # bytes by some path); json.dumps can't serialize them and 500s the whole
    # endpoint. Decode UTF-8 with a lossy fallback so one stray bytes value
    # never takes down a read.
    if isinstance(o, (bytes, bytearray)):
        return bytes(o).decode("utf-8", "replace")
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")


# ── Data assembly ─────────────────────────────────────────────────────────────

def get_shells(con) -> list[dict]:
    shells = rows(con.execute(
        "SELECT s.shell_id, s.display_name, s.shortname, s.role, s.flavor, "
        "s.mandate, s.is_shared, "
        "(SELECT COUNT(*) FROM shell_messages m "
        " WHERE m.to_shell_id=s.shell_id AND m.read_at IS NULL "
        " AND m.kind IN ('shell','task','result')) AS unread_message_count, "
        "(SELECT MAX(m.message_id) FROM shell_messages m "
        " WHERE m.to_shell_id=s.shell_id AND m.read_at IS NULL "
        " AND m.kind IN ('shell','task','result')) AS max_unread_message_id, "
        "(SELECT w.available_at FROM sprint_wake_outbox w "
        " WHERE w.receiver_shell_id=s.shell_id AND w.state='pending' "
        " AND w.available_at>datetime('now')) AS pending_wake_available_at "
        "FROM shells s WHERE COALESCE(s.is_deleted,0)=0 ORDER BY s.shell_id"))
    return sprint_participant_chats.attach_live_participations(con, shells)


def drain_shell_inbox(con, sid: int, through_message_id: int) -> dict:
    """Mark a shell's unread inbox read up to the id the operator saw.

    Same kinds as `unread_message_count`, so Sprint relay rows are never
    touched; the id ceiling leaves a message that landed while the confirm
    was open unread, and the result re-projects what is still unread."""
    drained = con.execute(
        "UPDATE shell_messages SET read_at=datetime('now') "
        "WHERE to_shell_id=? AND read_at IS NULL AND message_id<=? "
        "AND kind IN ('shell','task','result')",
        (sid, through_message_id)).rowcount
    con.commit()
    left = con.execute(
        "SELECT COUNT(*), MAX(message_id) FROM shell_messages "
        "WHERE to_shell_id=? AND read_at IS NULL "
        "AND kind IN ('shell','task','result')",
        (sid,)).fetchone()
    return {"drained": drained, "unread_message_count": left[0],
            "max_unread_message_id": left[1]}


def get_shell(con, sid: int) -> dict | None:
    r = con.execute(
        "SELECT shell_id, display_name, shortname, partner, role, mandate, "
        "system_prompt, current_state, lineage_seed, "
        "has_identity, active_archive_id, flavor FROM shells "
        "WHERE shell_id=? AND COALESCE(is_deleted,0)=0", (sid,)).fetchone()
    if r is None:
        return None
    shell = dict(r)
    shell["seat"] = run_seat.live_seat(shell["shortname"], shell["flavor"])
    shell["seed"] = rows(con.execute(
        "SELECT entry_id, entry_date, body FROM shell_identity_entries "
        "WHERE shell_id=? AND kind='seed' AND is_deleted=0 AND retired_at IS NULL "
        "ORDER BY entry_date, entry_id", (sid,)))
    shell["lns"] = rows(con.execute(
        "SELECT entry_id, entry_date, body FROM shell_identity_entries "
        "WHERE shell_id=? AND kind='lns' AND is_deleted=0 AND retired_at IS NULL "
        "ORDER BY entry_date, entry_id", (sid,)))
    shell["skills"] = rows(con.execute(
        "SELECT s.skill_id, s.name, s.description, s.category, "
        "(SELECT 1 FROM resolved_shell_skills ss "
        " WHERE ss.shell_id=? AND ss.skill_id=s.skill_id) "
        "AS granted FROM skills s WHERE s.is_deleted=0 ORDER BY s.name", (sid,)))
    tag_origin(shell["skills"])
    shell["decisions"] = rows(con.execute(
        "SELECT decision_id, decision_date, priority, decision FROM shell_decisions "
        "WHERE shell_id=? AND COALESCE(is_deleted,0)=0 ORDER BY decision_id DESC "
        "LIMIT 25", (sid,)))
    return shell


def tag_origin(skills: list[dict]) -> list[dict]:
    """Annotate skill rows with origin: 'engine' | 'repo'.

    Same rule snapshot.py uses to decide what serializes into content.sql —
    a name the engine seed (0001) owns is engine catalogue; anything else is a
    repo-local skill (asset-file presence is NOT the rule — a repo skill keeps
    its authoring asset, #253). One rule, two consumers: the UI's "Repo skills"
    section shows exactly what the snapshot will keep durable."""
    engine = set(snapshot_mod.engine_skill_names())
    for s in skills:
        s["origin"] = "engine" if s["name"] in engine else "repo"
    return skills


def get_skills(con) -> dict:
    """The catalogue + flavor/Bespoke grants for Shells → Skill Assignments.
    Grouping into sections (repo / category) happens client-side, like
    flags/docs."""
    skills = rows(con.execute(
        "SELECT skill_id, name, description, category, command, common "
        "FROM skills WHERE is_deleted=0 ORDER BY name"))
    tag_origin(skills)
    shell_grants: dict[int, list] = {}
    for g in rows(con.execute(
            "SELECT ss.skill_id, ss.shell_id FROM shell_skills ss "
            "JOIN shells sh ON sh.shell_id=ss.shell_id "
            "WHERE sh.flavor IS NULL AND COALESCE(sh.is_deleted,0)=0 "
            "ORDER BY ss.shell_id")):
        shell_grants.setdefault(g["skill_id"], []).append(g["shell_id"])
    flavor_grants: dict[int, list] = {}
    for g in rows(con.execute(
            "SELECT skill_id, flavor FROM flavor_skills "
            "ORDER BY flavor, skill_id")):
        flavor_grants.setdefault(g["skill_id"], []).append(g["flavor"])
    for s in skills:
        s["granted_shells"] = shell_grants.get(s["skill_id"], [])
        s["granted_flavors"] = flavor_grants.get(s["skill_id"], [])
    flavors = [
        {"flavor": t["flavor"], "role": t.get("role")}
        for t in shell_factory.flavors()
    ]
    return {"skills": skills, "shells": get_shells(con), "flavors": flavors}


def get_delivery_audit(con) -> dict:
    """Narrow current-state projection used by Planner's flag sweep."""
    recent_flag_names = [
        row["display_name"] for row in rows(con.execute(
            "SELECT display_name FROM flags "
            "WHERE display_name IS NOT NULL ORDER BY flag_id DESC LIMIT 5"
        ))
    ]
    open_flags = rows(con.execute(
        "SELECT f.flag_id, f.display_name, f.priority, f.description, "
        "f.feature_id, r.title AS feature, r.roadmap_status, "
        "(SELECT COUNT(*) FROM documents d "
        " WHERE d.feature_id=f.feature_id AND d.frozen=1) AS frozen_docs "
        "FROM flags f LEFT JOIN roadmap r ON r.feature_id=f.feature_id "
        "WHERE COALESCE(f.resolved,0)=0 AND COALESCE(f.is_deleted,0)=0 "
        "ORDER BY f.priority, f.flag_id"
    ))
    implemented = rows(con.execute(
        "SELECT DISTINCT r.feature_id, r.title, r.roadmap_status "
        "FROM roadmap r "
        "JOIN documents d ON d.feature_id=r.feature_id AND d.kind='spec' "
        "JOIN spec_tasks t ON t.document_id=d.document_id "
        " AND t.title='Verification' AND t.status='done' "
        "WHERE r.roadmap_status NOT IN ('shipped','retired') "
        "AND NOT EXISTS (SELECT 1 FROM flags f "
        " WHERE f.feature_id=r.feature_id AND COALESCE(f.resolved,0)=0 "
        " AND COALESCE(f.is_deleted,0)=0 "
        " AND (f.description LIKE '[Ship]%' OR f.description LIKE '[Docs]%' "
        " OR f.description LIKE '%not marked shipped%' "
        " OR f.description LIKE '%doc%pending%')) "
        "ORDER BY r.feature_id"
    ))
    undocumented = rows(con.execute(
        "SELECT r.feature_id, r.title, r.roadmap_status FROM roadmap r "
        "WHERE r.roadmap_status='shipped' "
        "AND NOT EXISTS (SELECT 1 FROM documents d "
        " WHERE d.feature_id=r.feature_id AND d.frozen=1) "
        "AND NOT EXISTS (SELECT 1 FROM flags f "
        " WHERE f.feature_id=r.feature_id AND COALESCE(f.resolved,0)=0 "
        " AND COALESCE(f.is_deleted,0)=0 "
        " AND (f.description LIKE '[Docs]%' "
        " OR f.description LIKE '%doc%pending%')) "
        "ORDER BY r.feature_id"
    ))
    return {
        "recent_flag_names": recent_flag_names,
        "open_flags": open_flags,
        "implemented_but_unshipped": implemented,
        "shipped_but_undocumented": undocumented,
    }


def get_cli_skills(con) -> dict:
    """Exact read projection used by authenticated ``sc skill list`` calls."""
    skills = rows(con.execute(
        "SELECT skill_id, name, description, category, common, seat, is_deleted "
        "FROM skills ORDER BY is_deleted, name"
    ))
    scopes: dict[int, list[str]] = {}
    for row in rows(con.execute(
        "SELECT skill_id, 'flavor:' || flavor AS scope FROM flavor_skills "
        "UNION ALL "
        "SELECT ss.skill_id, 'shell:' || "
        "COALESCE(sh.shortname, sh.display_name, sh.shell_id) AS scope "
        "FROM shell_skills ss JOIN shells sh ON sh.shell_id=ss.shell_id "
        "WHERE sh.flavor IS NULL AND COALESCE(sh.is_deleted,0)=0 "
        "ORDER BY scope"
    )):
        scopes.setdefault(row["skill_id"], []).append(row["scope"])
    for skill in skills:
        skill["grant_scopes"] = scopes.get(skill["skill_id"], [])
    return {"skills": skill_mod.annotate_catalogue(skills)}


# ===========================================================================
# Authenticated Planner-owned fork-local skill mutations (`sc skill` API lane)
# ===========================================================================
#
# Every launched shell reaches `sc skill put|grant|revoke|rm` through these
# routes: the API is the single writer the control plane advertises, and a
# tokened shell never writes the engine DB directly. They mirror the local CLI
# mutations:
# they reuse skill.py's validation + persistence ladder and are planner-only —
# the same check the CLI enforces via ``require_planner`` for local writes.
# Retire/unretire ride the same lane: the retire list is instance-local
# (never Git-tracked), and the API runs on the host with the same authority the
# local CLI has, so a launched Planner owns every `sc skill` verb.


# The confusion every shell-facing browser refusal prevents, named first
# (Feature #91 E5/E6); one sentence shared with the conversation routes.
BROWSER_OWNERSHIP_CONFUSION = conversation_routes.BROWSER_OWNERSHIP_CONFUSION


class SkillApiError(ValueError):
    """Client-visible skill mutation failure with a stable HTTP status."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _resolve_planner_shell(con, shell_id: int) -> dict:
    """Reject non-planner shell tokens before any mutation.

    Mirrors ``skill.require_planner`` for the API lane: the authenticated
    bearer must resolve to an active shell whose flavor is exactly ``planner``.
    Returns the shell row for downstream messaging; raises SkillApiError on miss.
    """
    row = con.execute(
        "SELECT shell_id, shortname, display_name, flavor FROM shells "
        "WHERE shell_id=? AND COALESCE(is_deleted,0)=0",
        (shell_id,),
    ).fetchone()
    if row is None:
        raise SkillApiError(401, "invalid or unknown token")
    if dict(row).get("flavor") != "planner":
        label = row["shortname"] or row["display_name"] or row["shell_id"]
        raise SkillApiError(
            403,
            f"{skill_mod.PLANNER_CURATION_CONFUSION}; skill mutations are "
            f"Planner-owned, and shell {label} has flavor "
            f"{row['flavor'] or 'bespoke'}",
        )
    return dict(row)


def _skills_mutation_report(fn, *args, **kwargs):
    """Unwrap skill.py's CLI-exit failures into structured HTTP errors.

    The local CLI exits via ``sys.exit`` on every validation/conflict failure;
    on the API lane we convert SystemExit strings, DraftValidationError, and
    SkillConflictError into 400/404/409 responses so the shell's ``mem._api``
    surfaces them as actionable CLI messages instead of a bare HTTP 500.
    """
    try:
        return 200, fn(*args, **kwargs)
    except skill_mod.DraftValidationError as exc:
        return 400, {"error": str(exc)}
    except skill_mod.SkillConflictError as exc:
        return 409, {"error": str(exc)}
    except SystemExit as exc:
        message = str(exc.code) if exc.code is not None else "skill mutation refused"
        # Strip the CLI's `sc skill: ` envelope so the client prints its own.
        prefix = "sc skill: "
        if message.startswith(prefix):
            message = message[len(prefix):]
        return 400, {"error": message}


def api_skill_put(con, content: object) -> tuple[int, dict]:
    """Create/update one fork-local skill from a JSON ``content`` payload."""
    if not isinstance(content, str) or not content.strip():
        raise SkillApiError(400, "content must be the skill's SKILL.md body text")
    if len(content.encode("utf-8")) > skill_mod.MAX_SKILL_FILE_BYTES:
        raise SkillApiError(
            400,
            f"content is {len(content.encode('utf-8'))} bytes; "
            f"maximum is {skill_mod.MAX_SKILL_FILE_BYTES} bytes",
        )
    spec = skill_mod.parse_local_skill_spec(content)
    verb = skill_mod._put_spec(con, spec)
    return {"ok": True, "action": "put", "name": spec["name"], "verb": verb}


def api_skill_grant(con, name: object, shells: object) -> tuple[int, dict]:
    """Grant one skill to every named shell ref via its pack/owner row."""
    if not isinstance(name, str) or not name.strip():
        raise SkillApiError(400, "name must be a skill name")
    if not isinstance(shells, list) or not all(isinstance(s, str) for s in shells):
        raise SkillApiError(400, "shells must be a list of shell names/ids")
    rows = skill_mod._grant_spec(con, name.strip(), [s.strip() for s in shells if s.strip()])
    return {
        "ok": True,
        "action": "grant",
        "name": name.strip(),
        "results": [
            {"scope": scope, "changed": changed, "shell": ref}
            for scope, changed, ref in rows
        ],
    }


def api_skill_revoke(con, name: object, shells: object) -> tuple[int, dict]:
    """Revoke one skill from every named shell ref."""
    if not isinstance(name, str) or not name.strip():
        raise SkillApiError(400, "name must be a skill name")
    if not isinstance(shells, list) or not all(isinstance(s, str) for s in shells):
        raise SkillApiError(400, "shells must be a list of shell names/ids")
    rows = skill_mod._revoke_spec(con, name.strip(), [s.strip() for s in shells if s.strip()])
    return {
        "ok": True,
        "action": "revoke",
        "name": name.strip(),
        "results": [
            {"scope": scope, "changed": changed, "shell": ref}
            for scope, changed, ref in rows
        ],
    }


def api_skill_rm(con, name: object) -> tuple[int, dict]:
    """Soft-delete one fork-local skill and revoke all grants."""
    if not isinstance(name, str) or not name.strip():
        raise SkillApiError(400, "name must be a skill name")
    n, already = skill_mod._rm_spec(con, name.strip())
    return {
        "ok": True,
        "action": "rm",
        "name": name.strip(),
        "revoked_grants": n,
        "already_removed": already,
    }


def api_skill_retire(con, name: object) -> tuple[int, dict]:
    """Retire one engine skill fork-wide via the instance retire list."""
    if not isinstance(name, str) or not name.strip():
        raise SkillApiError(400, "name must be a skill name")
    already, dormant = skill_mod._retire_spec(con, name.strip())
    return {
        "ok": True,
        "action": "retire",
        "name": name.strip(),
        "already_listed": already,
        "dormant_grants": dormant,
    }


def api_skill_unretire(con, name: object) -> tuple[int, dict]:
    """Restore one retired engine skill and its dormant grants."""
    if not isinstance(name, str) or not name.strip():
        raise SkillApiError(400, "name must be a skill name")
    grants = skill_mod._unretire_spec(con, name.strip())
    return {"ok": True, "action": "unretire", "name": name.strip(), "grants": grants}


def get_model_routes(con, *, harness: str | None = None,
                     selector: str | None = None) -> dict:
    """Small exact-route projection for authenticated shell CLI reads."""
    shipped = tuple(known_harnesses())
    if harness is not None and harness not in shipped:
        return {"routes": []}
    sql = "SELECT * FROM model_routes"
    clauses = [f"harness IN ({','.join('?' for _ in shipped)})"]
    params = list(shipped)
    if harness is not None:
        clauses.append("harness=?")
        params.append(harness)
    if selector is not None:
        clauses.append("selector=?")
        params.append(selector)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY harness, availability='available' DESC, selector"
    result = {"routes": rows(con.execute(sql, tuple(params)))}
    if harness is not None:
        harness_error = model_catalog.latest_harness_error(con, harness)
        if harness_error is not None:
            result["harness_error"] = harness_error
    return result


def known_harnesses() -> list[str]:
    """Harnesses visible in the flavor-level model-defaults matrix."""
    return harness_surfaces.known_runnable_harnesses()


def known_default_harnesses() -> list[str]:
    """Harnesses eligible for the flavor-level interactive launch star."""
    return harness_surfaces.known_interactive_harnesses()


def get_flavor_defaults(con) -> dict:
    """The model matrix and interactive launch defaults for each flavor.

    Every model-capable harness is visible, while only harnesses with a proven
    terminal or local-Web launch contract may receive the star consumed by
    run.py. Template flavors with no rows yet are included empty; missing cells
    are created on first write (see set_flavor_default).
    """
    visible_harnesses = known_harnesses()
    visible_harness_set = set(visible_harnesses)
    flavors: dict[str, list] = {}
    route_rows = {
        (r["harness"], r["selector"]): r
        for r in rows(con.execute("SELECT * FROM model_routes"))
    }
    latest_generation = con.execute(
        "SELECT generation_id FROM model_catalog_generations "
        "WHERE state='successful' "
        "ORDER BY completed_at DESC,generation_id DESC LIMIT 1"
    ).fetchone()
    latest_generation_id = (
        latest_generation["generation_id"] if latest_generation else None
    )
    for r in rows(con.execute(
            "SELECT flavor,harness,model,effort,is_default "
            "FROM flavor_defaults ORDER BY flavor,harness")):
        harness = r["harness"]
        if harness not in visible_harness_set:
            continue
        model = r["model"]
        effort = r["effort"]
        route = route_rows.get((harness, model)) or {}
        if harness == "vibe":
            effort_state = "unavailable"
            effective_effort = None
        elif model is None:
            effort_state = "harness-default"
            effective_effort = None
        elif harness in route_bindings.LIVE_NATIVE_HARNESSES:
            effort_state = (
                "controlled" if effort is not None else "harness-default"
            )
            effective_effort = effort
        elif effort is not None:
            effort_state = "controlled"
            effective_effort = effort
        else:
            effort_state = "legacy-default"
            try:
                supported = json.loads(route.get("supported_efforts") or "[]")
                route_bindings._validate_route_freshness(
                    route, harness, model, now=datetime.now(timezone.utc))
            except (TypeError, json.JSONDecodeError):
                supported = []
            except route_bindings.RouteResolutionError:
                supported = []
            effective_effort = (
                "high"
                if (harness in route_bindings.VERSION_KEYED_HARNESSES
                    or route.get("generation_id") == latest_generation_id)
                and "high" in supported
                else None
            )
        flavors.setdefault(r["flavor"], []).append({
            "harness": harness,
            "model": model,
            "effort": effort,
            "effective_effort": effective_effort,
            "effort_state": effort_state,
            "harness_version": route.get("harness_version"),
            "harness_support_state": route.get("harness_support_state"),
            "is_default": bool(r["is_default"]),
        })
    for t in shell_factory.flavors():
        flavors.setdefault(t.get("flavor"), [])
    return {
        "flavors": flavors,
        "harnesses": visible_harnesses,
        "default_harnesses": known_default_harnesses(),
        "harness_status": harness_surfaces.project(),
    }


def model_route_previews(con, catalog: dict) -> dict:
    """Project Configure choices through canonical execution-seat resolution."""
    result = {**catalog, "harnesses": dict(catalog.get("harnesses") or {})}
    observations = []
    for harness in route_bindings.VERSION_KEYED_HARNESSES:
        block = result["harnesses"].get(harness)
        if block is None:
            continue
        models = []
        with model_catalog.harness_versions.probe_observation(harness):
            for model in block.get("models") or []:
                preview = {**model}
                row = con.execute(
                    "SELECT * FROM model_routes WHERE harness=? AND selector=?",
                    (harness, model["id"]),
                ).fetchone()
                try:
                    _, _, observation = route_bindings.observe_persisted_v2(
                        con, dict(row) if row is not None else None,
                        harness, model["id"],
                    )
                except route_bindings.RouteResolutionError as exc:
                    preview["execution_evidence"] = {
                        "accepted": False, "code": exc.code,
                        "message": exc.message, "details": exc.details,
                    }
                    preview["supported_efforts"] = []
                else:
                    observations.append((preview, observation))
                    accepted = observation.accepted_row
                    preview.update({
                        "availability": accepted["availability"],
                        "supported_efforts": json.loads(accepted["supported_efforts"]),
                        "harness_version": accepted["harness_version"],
                        "harness_support_state": accepted["harness_support_state"],
                        "execution_evidence": {"accepted": True},
                    })
                models.append(preview)
        result["harnesses"][harness] = {**block, "models": models}
    if observations:
        with db_driver.write_transaction(con, "model_route.preview"):
            for preview, observation in observations:
                try:
                    route_bindings.persist_route_evidence(con, observation)
                except route_bindings.RouteResolutionError as exc:
                    preview["execution_evidence"] = {
                        "accepted": False, "code": exc.code,
                        "message": exc.message, "details": exc.details,
                    }
                    preview["supported_efforts"] = []
    return result


def _model_route_available_in_transaction(
    con, observed_route: dict | None, harness: str, selector: str,
    route_proof,
) -> bool:
    if (
        observed_route is None
        or (observed_route["availability"] != "available"
            and harness not in route_bindings.VERSION_KEYED_HARNESSES)
        or (observed_route["stale"]
            and harness not in route_bindings.VERSION_KEYED_HARNESSES)
    ):
        return False
    if harness == "vibe":
        current = con.execute(
            "SELECT availability,stale FROM model_routes "
            "WHERE harness=? AND selector=?",
            (harness, selector),
        ).fetchone()
        return bool(
            current is not None
            and current["availability"] == "available"
            and not current["stale"]
        )
    try:
        route_bindings._require_fresh_route(
            con, observed_route, harness, selector,
            route_proof=route_proof,
        )
    except route_bindings.RouteResolutionError:
        return False
    return True


def model_route_available(
    con, harness: str, selector: str,
) -> bool:
    """True only for an exact route proved available by the local catalogue."""
    if con.in_transaction:
        raise RuntimeError(
            "model_route_available owns its write transaction"
        )
    row = con.execute(
        "SELECT * FROM model_routes WHERE harness=? AND selector=?",
        (harness, selector),
    ).fetchone()
    observed_route = dict(row) if row else None
    route_proof = None
    if harness != "vibe":
        route_proof = route_bindings._probe_controlled_route(
            harness, selector
        )
    with db_driver.write_transaction(con, "model_route.available"):
        return _model_route_available_in_transaction(
            con, observed_route, harness, selector, route_proof,
        )


def _flavor_default_error(code: str, message: str, details=None) -> dict:
    return {"code": code, "message": message, "details": details or {}}


def _stored_supported_efforts(route: dict | None) -> list[str]:
    if route is None:
        return []
    try:
        values = json.loads(route.get("supported_efforts") or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    return [value for value in values if isinstance(value, str)]


def set_flavor_default(con, body) -> tuple[bool, dict | None]:
    """One write to the launch-defaults matrix: set a (flavor, harness) cell's
    model, and/or star the harness as the flavor's default. Starring is
    transactional across the flavor's rows — exactly one is_default=1 after.
    Upserts the row so template flavors / harnesses without a seeded row are
    settable; a null model clears the cell back to Harness default."""
    flavor = (body.get("flavor") or "").strip()
    harness = (body.get("harness") or "").strip()
    if not flavor or not harness:
        return False, _flavor_default_error(
            "validation_error", "flavor and harness required")
    if harness not in known_harnesses():
        return False, _flavor_default_error(
            "validation_error", f"unknown harness '{harness}'")
    if body.get("is_default") and harness not in known_default_harnesses():
        return False, _flavor_default_error(
            "validation_error",
            f"harness '{harness}' has no interactive launch surface and "
            "cannot be the flavor default",
        )
    known_flavors = {t.get("flavor") for t in shell_factory.flavors()} | {
        r[0] for r in con.execute("SELECT DISTINCT flavor FROM flavor_defaults")}
    if flavor not in known_flavors:
        return False, _flavor_default_error(
            "validation_error", f"unknown flavor '{flavor}'")
    model_supplied = "model" in body
    effort_supplied = "effort" in body
    if not model_supplied and not effort_supplied and not body.get("is_default"):
        return False, _flavor_default_error(
            "validation_error",
            "nothing to set — pass model, effort, and/or is_default")

    current = con.execute(
        "SELECT model,effort FROM flavor_defaults "
        "WHERE flavor=? AND harness=?", (flavor, harness),
    ).fetchone()
    model = current["model"] if current is not None else None
    effort = current["effort"] if current is not None else None
    if model_supplied:
        raw_model = body.get("model")
        if raw_model is not None and (
                not isinstance(raw_model, str)
                or not raw_model.strip()
                or (
                    harness in route_bindings.LIVE_NATIVE_HARNESSES
                    and raw_model != raw_model.strip()
                )):
            return False, _flavor_default_error(
                "invalid_model_route",
                "model must be null for Harness default or an exact "
                "non-empty available route")
        model = (
            raw_model
            if harness in route_bindings.LIVE_NATIVE_HARNESSES
            else raw_model.strip()
        ) if isinstance(raw_model, str) else None
        if model is None:
            effort = None
    if effort_supplied:
        raw_effort = body.get("effort")
        if raw_effort is not None and (
                not isinstance(raw_effort, str)
                or not raw_effort.strip()
                or (
                    harness in route_bindings.LIVE_NATIVE_HARNESSES
                    and raw_effort != raw_effort.strip()
                )):
            return False, _flavor_default_error(
                (
                    "unsupported_native_option"
                    if harness in route_bindings.LIVE_NATIVE_HARNESSES
                    else "unsupported_thinking_level"
                ),
                "Thinking level must be null or a non-blank string",
                {"harness": harness, "model": model})
        effort = (
            raw_effort
            if harness in route_bindings.LIVE_NATIVE_HARNESSES
            else raw_effort.strip()
        ) if isinstance(raw_effort, str) else None
    if model is None and effort is not None:
        return False, _flavor_default_error(
            "unsupported_thinking_level",
            "Thinking control is unavailable for Harness default",
            {"harness": harness, "model": None,
             "requested_effort": effort})
    if harness == "vibe" and effort is not None:
        return False, _flavor_default_error(
            "unsupported_thinking_level",
            "Thinking control is unavailable for Vibe",
            {"harness": harness, "model": model,
             "requested_effort": effort})

    observed_route = None
    route_proof = None
    live_binding = None
    if model is not None:
        if (
            harness in route_bindings.LIVE_NATIVE_HARNESSES
            and (model_supplied or effort_supplied)
        ):
            try:
                live_binding, _ = route_bindings.resolve_live_native(
                    harness, model, effort
                )
                effort = live_binding["requested_effort"]
            except route_bindings.RouteResolutionError as exc:
                return False, _flavor_default_error(
                    exc.code, exc.message, exc.details)
        if harness not in route_bindings.LIVE_NATIVE_HARNESSES:
            row = con.execute(
                "SELECT * FROM model_routes WHERE harness=? AND selector=?",
                (harness, model),
            ).fetchone()
            observed_route = dict(row) if row else None
        if (
            harness not in route_bindings.LIVE_NATIVE_HARNESSES
            and harness != "vibe"
            and (model_supplied or effort_supplied)
        ):
            if observed_route is None or (
                    harness not in route_bindings.VERSION_KEYED_HARNESSES
                    and observed_route.get("availability") != "available"):
                return False, _flavor_default_error(
                    "invalid_model_route",
                    f"{model!r} is not an exact currently available route "
                    f"for {harness}; choose an available model or Harness "
                    "default")
            supported = _stored_supported_efforts(observed_route)
            if (
                not effort_supplied
                and effort not in supported
                and effort != route_bindings.DEFAULT_EFFORT
            ):
                # Decision #223: omitted/unselected effort is resolved by the
                # bind-time chain in _resolve_v2 (high where advertised, else
                # Model default) — no hard 422 for unadvertised omitted-high.
                effort = None
            try:
                route_proof = route_bindings._probe_controlled_route(
                    harness, model)
            except route_bindings.RouteResolutionError as exc:
                return False, _flavor_default_error(
                    exc.code, exc.message, exc.details)
    with db_driver.write_transaction(con, "flavor_default.set"):
        if (
            model is not None
            and (model_supplied or effort_supplied)
            and live_binding is None
        ):
            if harness == "vibe":
                if not _model_route_available_in_transaction(
                        con, observed_route, harness, model, None):
                    return False, _flavor_default_error(
                        "invalid_model_route",
                        f"{model!r} is not an exact currently available route "
                        f"for {harness}; choose an available model or Harness "
                        "default")
            else:
                try:
                    fresh_route = route_bindings._require_fresh_route(
                        con, observed_route, harness, model,
                        route_proof=route_proof,
                    )
                    resolved_binding, _ = route_bindings._resolve_v2(
                        fresh_route, harness, model, effort,
                        route_proof=route_proof,
                        runtime_status=route_proof._runtime_status,
                        runtime_scope={
                            "runtime": route_proof._runtime,
                            "runtime_identity": route_proof._runtime_identity,
                        },
                    )
                    effort = resolved_binding["requested_effort"]
                except route_bindings.RouteResolutionError as exc:
                    return False, _flavor_default_error(
                        exc.code, exc.message, exc.details)
        con.execute(
            "INSERT INTO flavor_defaults "
            "(flavor,harness,model,effort,is_default) "
            "VALUES (?,?,NULL,NULL,0) "
            "ON CONFLICT(flavor,harness) DO NOTHING",
            (flavor, harness))
        if model_supplied or effort_supplied:
            con.execute(
                "UPDATE flavor_defaults SET model=?,effort=? "
                "WHERE flavor=? AND harness=?",
                (model, effort, flavor, harness),
            )
        if body.get("is_default"):
            con.execute("UPDATE flavor_defaults SET is_default = (harness = ?) "
                        "WHERE flavor = ?", (harness, flavor))
    return True, None


# Board order: delivered work first, then the committed funnel read backward
# (most-active → farthest-out) — items move LEFT toward shipped as long_term
# matures to near_term, next, in_progress, shipped. brainstorm (idea inlet) and
# retired (taken off the board) are the right-hand end caps.
_ORDER = ["in_progress", "next", "near_term", "long_term", "brainstorm", "retired", "shipped"]
_LABEL = {"brainstorm": "Brainstorm", "in_progress": "In Progress", "next": "Next",
          "near_term": "Near Term", "long_term": "Long Term", "shipped": "Shipped",
          "retired": "Retired"}

_RUNTIME_FLAG_DEFAULTS = {
    "source_kind": "NULL",
    "source_key": "NULL",
    "source_generation": "NULL",
    "evidence_digest": "NULL",
    "management_state": "'human'",
    "severity": "'tracker'",
    "blocking_scope": "'feature'",
    "blocks_runtime": "1",
    "source_payload": "NULL",
}


def _flag_columns(con) -> set[str]:
    return {row[1] for row in con.execute("PRAGMA table_info(flags)")}


# Retirement (migration 0268). Same tolerance contract as the runtime-advisory
# flag columns above: the GUI assemblers must still assemble against a DB that
# predates the migration, reading every document as current. The projection
# lives in `document_retirement` — `sc context` reads through the same one.
_document_columns = document_retirement.document_columns
_retirement_projection = document_retirement.retirement_projection


def _runtime_flag_projection(
    columns: set[str], *, alias: str = "f", include_payload: bool = False
) -> str:
    names = list(_RUNTIME_FLAG_DEFAULTS)
    if not include_payload:
        names.remove("source_payload")
    return ", ".join(
        f"{alias}.{name}"
        if name in columns
        else f"{_RUNTIME_FLAG_DEFAULTS[name]} AS {name}"
        for name in names
    )


def get_roadmap(con) -> dict:
    feats = rows(con.execute(
        "SELECT r.feature_id, r.title, r.roadmap_status, r.sort_order, r.summary, "
        "r.project_id, p.title AS project_title, "
        "s.shortname AS owner FROM roadmap r "
        "LEFT JOIN shells s ON s.shell_id=r.owning_shell "
        "LEFT JOIN projects p ON p.project_id=r.project_id "
        "ORDER BY r.sort_order, r.feature_id"))
    # Roadmap tracks the development cycle = the SPECS, with each feature's DOCS
    # (kind='doc') listed underneath so specs and docs sit together. Docs are
    # read-only here (open-link only); the Documents tab is where they're edited.
    # kind DESC orders 'spec' before 'doc' within a feature.
    docs_by: dict[int, list] = {}
    for d in _decorate_retirement(con, rows(con.execute(
            "SELECT d.document_id, d.feature_id, d.kind, d.seq, d.title, d.frozen, "
            "d.frozen_date, " + _retirement_projection(_document_columns(con)) + ", "
            "d.render_path FROM documents d WHERE d.kind IN ('spec','doc') "
            "ORDER BY d.feature_id, d.kind DESC, d.seq"))):
        docs_by.setdefault(d["feature_id"], []).append(d)
    flags_by: dict[int, list] = {}
    runtime_filter = (
        "AND COALESCE(blocks_runtime,1)=1 "
        if "blocks_runtime" in _flag_columns(con)
        else ""
    )
    for f in rows(con.execute(
            "SELECT flag_id, feature_id, display_name, description FROM flags "
            "WHERE resolved=0 AND COALESCE(is_deleted,0)=0 "
            + runtime_filter
            + "AND feature_id IS NOT NULL")):
        flags_by.setdefault(f["feature_id"], []).append(f)
    # Spec tasks (implementation plan) attach per feature, ordered by spec then
    # seq so a multi-spec feature lists each spec's plan in order. Drives the
    # feature card's task checklist + side-bar colour in the UI.
    tasks_by: dict[int, list] = {}
    for t in rows(con.execute(
            "SELECT task_id, feature_id, document_id, seq, title, status "
            "FROM spec_tasks ORDER BY feature_id, document_id, seq")):
        tasks_by.setdefault(t["feature_id"], []).append(t)
    # Blocking edges: feature_id is blocked by each blocked_by. The Flow view
    # draws these as arrows; the feature card's "blocked by" editor sets them.
    blockers_by: dict[int, list] = {}
    for e in rows(con.execute(
            "SELECT feature_id, blocked_by FROM feature_blockers")):
        blockers_by.setdefault(e["feature_id"], []).append(e["blocked_by"])
    for f in feats:
        f["documents"] = docs_by.get(f["feature_id"], [])
        f["open_flags"] = flags_by.get(f["feature_id"], [])
        f["tasks"] = tasks_by.get(f["feature_id"], [])
        f["blockers"] = blockers_by.get(f["feature_id"], [])
    buckets = [{"status": s, "label": _LABEL[s],
                "features": [f for f in feats if f["roadmap_status"] == s]}
               for s in _ORDER]
    # Active work-streams, for the Board's per-project grouping + the feature
    # card's project picker. Each feature already carries project_id/project_title.
    projects = rows(con.execute(
        "SELECT project_id, shortname, title FROM projects "
        "WHERE COALESCE(is_deleted,0)=0 AND status='active' ORDER BY title"))
    return {"buckets": [b for b in buckets if b["features"]], "projects": projects}


def get_docs(con) -> dict:
    """Specs and docs for the Documents tab, with their feature and work-stream."""
    return {"docs": _decorate_retirement(con, rows(con.execute(
        "SELECT d.document_id, d.feature_id, d.kind, d.seq, d.title, d.frozen, "
        "d.frozen_date, " + _retirement_projection(_document_columns(con)) + ", "
        "r.title AS feature_title, r.project_id, p.title AS project_title "
        "FROM documents d "
        "LEFT JOIN roadmap r ON r.feature_id = d.feature_id "
        "LEFT JOIN projects p ON p.project_id = r.project_id "
        "WHERE d.kind IN ('spec', 'doc') "
        "ORDER BY p.title, r.title, d.kind DESC, d.seq, d.document_id")))}


def get_dependencies() -> dict:
    """The project's declared dependencies, read from its tracked manifests on
    every request. Nothing is indexed or cached between calls."""
    return project_dependencies.scan()


def get_flags(con) -> dict:
    flag_columns = _flag_columns(con)
    if set(_RUNTIME_FLAG_DEFAULTS).issubset(flag_columns):
        runtime_flags.reconcile_pending(con, REPO_ROOT)
    runtime_projection = _runtime_flag_projection(
        flag_columns, include_payload=True
    )
    flags = rows(con.execute(
        "SELECT f.flag_id, f.display_name, f.priority, f.description, f.created_date, "
        "f.resolved, f.resolved_date, f.resolution_notes, f.feature_id, "
        + runtime_projection + ", "
        "r.title AS feature_title FROM flags f LEFT JOIN roadmap r "
        "ON r.feature_id=f.feature_id WHERE COALESCE(f.is_deleted,0)=0 "
        "ORDER BY f.resolved, f.flag_id DESC"))
    for flag in flags:
        raw = flag.get("source_payload")
        if raw:
            try:
                flag["evidence"] = json.loads(raw)
            except json.JSONDecodeError:
                flag["evidence"] = None
        flag.pop("source_payload", None)
    features = rows(con.execute(
        "SELECT feature_id, title FROM roadmap ORDER BY sort_order, feature_id"))
    return {"flags": flags, "features": features}


# ── Token & session analytics (doc #11) ──────────────────────────────────────
# Read-time views over session_token_usage + the archive lifecycle columns.
# Timestamps are stored UTC; DAY-GROUPING IS THE CLIENT'S JOB (local-time days
# — FnB stance 2026-07-19), so /sessions returns a flat window + cursor, not
# server-grouped days. A "session card" is the usage rows grouped by
# (harness, harness_session_ref) — one harness session, possibly several
# models — enriched with shell identity via the attributed archive.

# Every usage row is datable through this (captured_at is always set), so
# windowing can never orphan a row with missing harness timestamps.
_ANALYTICS_TS = "COALESCE(u.started_at, u.ended_at, u.captured_at)"


def _analytics_where(q) -> tuple[str, list]:
    """AND-clause + params from the harness/provider/model/shell query params.
    Column names are hardcoded; values ride as bindings only."""
    conds, params = [], []
    for col in ("harness", "provider", "model"):
        v = (q.get(col, [""])[0] or "").strip()
        if v:
            conds.append(f"u.{col}=?")
            params.append(v)
    shell = (q.get("shell", [""])[0] or "").strip()
    if shell:
        conds.append("u.shell_id=?")
        params.append(int(shell))
    return ("".join(" AND " + c for c in conds)), params


def _card_status(statuses: str, archive_id) -> str:
    """One display status per card: any partial row wins, else no_usage (all
    rows), else ok; unattributed is the archive_id-NULL overlay, not a status."""
    parts = set((statuses or "").split(","))
    if "partial" in parts:
        return "partial"
    if parts == {"no_usage"}:
        return "no_usage"
    return "ok"


def get_analytics_sessions(con, q) -> dict:
    days = max(1, min(int(q.get("days", ["7"])[0]), 183))  # up to the UI's 6-month range chip
    before = (q.get("before", [""])[0] or "").strip() or None
    upper = before or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    lower = (datetime.fromisoformat(upper.replace("Z", "+00:00"))
             - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    where, params = _analytics_where(q)
    cards = rows(con.execute(
        f"SELECT u.harness, u.harness_session_ref, "
        f"MIN({_ANALYTICS_TS}) AS started_at, MAX(u.ended_at) AS ended_at, "
        f"MAX({analytics_retention.title_projection('u', engine=True)}) AS title, GROUP_CONCAT(DISTINCT u.model) AS models, "
        "GROUP_CONCAT(DISTINCT u.provider) AS providers, "
        "SUM(u.input_tokens) AS input_tokens, SUM(u.output_tokens) AS output_tokens, "
        "SUM(u.cache_read_tokens) AS cache_read_tokens, "
        "SUM(u.cache_write_tokens) AS cache_write_tokens, "
        "SUM(u.reasoning_tokens) AS reasoning_tokens, "
        "MAX(u.archive_id) AS archive_id, MAX(u.shell_id) AS shell_id, "
        "GROUP_CONCAT(DISTINCT u.status) AS statuses "
        f"FROM session_token_usage u "
        f"WHERE {_ANALYTICS_TS} >= ? AND {_ANALYTICS_TS} < ?{where} "
        "GROUP BY u.harness, u.harness_session_ref "
        "ORDER BY started_at DESC",
        [lower, upper] + params))
    # enrich from the attributed archive + shell in one pass
    aids = [c["archive_id"] for c in cards if c["archive_id"]]
    arch = {}
    if aids:
        marks = ",".join("?" for _ in aids)
        arch = {a["archive_id"]: dict(a) for a in con.execute(
            f"SELECT a.archive_id, a.session_id, s.shortname, "
            f"s.display_name, s.flavor FROM shell_memory_archives a "
            f"JOIN shells s ON s.shell_id=a.shell_id WHERE a.archive_id IN ({marks})",
            aids)}
    for c in cards:
        a = arch.get(c["archive_id"]) or {}
        c["shell"] = a.get("shortname")
        c["shell_session"] = a.get("session_id")
        c["status"] = _card_status(c.pop("statuses"), c["archive_id"])
        c["unattributed"] = c["archive_id"] is None
    older = con.execute(
        f"SELECT 1 FROM session_token_usage u WHERE {_ANALYTICS_TS} < ?{where} LIMIT 1",
        [lower] + params).fetchone()
    return {"sessions": cards, "next_before": lower if older else None}


def get_analytics_tokens(con, q) -> dict:
    where, params = _analytics_where(q)
    bounds, bparams = "", []
    frm = (q.get("from", [""])[0] or "").strip()
    to = (q.get("to", [""])[0] or "").strip()
    if frm:
        bounds += f" AND {_ANALYTICS_TS} >= ?"
        bparams.append(frm)
    if to:
        bounds += f" AND {_ANALYTICS_TS} < ?"
        bparams.append(to)
    sums = ("SUM(u.input_tokens) AS input, SUM(u.output_tokens) AS output, "
            "SUM(u.cache_read_tokens) AS cache_read, "
            "SUM(u.cache_write_tokens) AS cache_write, "
            "SUM(u.reasoning_tokens) AS reasoning")
    totals = dict(con.execute(
        f"SELECT {sums} FROM session_token_usage u WHERE 1=1{bounds}{where}",
        bparams + params).fetchone())
    group_by = (q.get("group_by", [""])[0] or "").strip()
    keys = {"day": f"substr({_ANALYTICS_TS}, 1, 10)",  # UTC day (totals are exact; day buckets are UTC)
            "model": "u.model", "provider": "u.provider", "harness": "u.harness"}
    series = []
    if group_by in keys:
        series = rows(con.execute(
            f"SELECT {keys[group_by]} AS key, {sums} FROM session_token_usage u "
            f"WHERE 1=1{bounds}{where} GROUP BY key ORDER BY key",
            bparams + params))
    return {"totals": totals, "series": series}


def get_analytics_usage(con, q) -> dict:
    """Behavioral reads for the Analytics tab's usage panels. `from`/`to`
    scope the favorites and shipped counts to the UI's selected window;
    shipped comparisons are at DAY granularity (substr to the date part)
    because the source columns mix `datetime('now')` (space-separated) and
    ISO-T formats — full-string comparison across the two lies about same-day
    ordering."""
    frm_param = (q.get("from", [""])[0] or "").strip()
    to_param = (q.get("to", [""])[0] or "").strip()
    frm = frm_param[:10]
    to = to_param[:10]
    window, wparams = "", []
    if frm:
        window += " AND substr({col}, 1, 10) >= ?"
        wparams.append(frm)
    if to:
        window += " AND substr({col}, 1, 10) <= ?"
        wparams.append(to)

    # favorite model per shell flavor — most sessions wins, read-time only
    fav_window, fparams = "", []
    if frm_param:
        fav_window += f" AND {_ANALYTICS_TS} >= ?"
        fparams.append(frm_param)
    if to_param:
        fav_window += f" AND {_ANALYTICS_TS} < ?"
        fparams.append(to_param)
    where, params = _analytics_where(q)
    fav: dict[str, dict] = {}
    for r in con.execute(
            "SELECT s.flavor, u.model, "
            "COUNT(DISTINCT u.harness || '|' || u.harness_session_ref) AS sessions "
            "FROM session_token_usage u JOIN shells s ON s.shell_id=u.shell_id "
            "WHERE u.model IS NOT NULL AND s.flavor IS NOT NULL"
            f"{fav_window}{where} GROUP BY s.flavor, u.model",
            fparams + params):
        if r["flavor"] not in fav or r["sessions"] > fav[r["flavor"]]["sessions"]:
            fav[r["flavor"]] = {"flavor": r["flavor"], "model": r["model"],
                                "sessions": r["sessions"]}

    # shipped in the window — updated_at is the read-time proxy for the flip
    # date (the status write is normally the row's last touch)
    features_shipped = rows(con.execute(
        "SELECT feature_id, title, updated_at FROM roadmap "
        "WHERE roadmap_status='shipped'" + window.format(col="updated_at") +
        " ORDER BY updated_at DESC", wparams))
    specs_shipped = rows(con.execute(
        "SELECT d.document_id, d.title, d.frozen_date, r.title AS feature_title "
        "FROM documents d LEFT JOIN roadmap r ON r.feature_id=d.feature_id "
        "WHERE d.kind='spec' AND d.frozen=1" + window.format(col="d.frozen_date") +
        " ORDER BY d.frozen_date DESC", wparams))
    # outstanding is a CURRENT-state number, never window-scoped: a shipped
    # feature with no doc-kind document yet (the docs-pending debt)
    docs_outstanding = rows(con.execute(
        "SELECT r.feature_id, r.title FROM roadmap r "
        "WHERE r.roadmap_status='shipped' AND NOT EXISTS "
        "(SELECT 1 FROM documents d WHERE d.feature_id=r.feature_id AND d.kind='doc') "
        "ORDER BY r.updated_at DESC"))
    return {"favorite_models": sorted(fav.values(), key=lambda f: f["flavor"]),
            "features_shipped": features_shipped, "specs_shipped": specs_shipped,
            "docs_outstanding": docs_outstanding}


def get_analytics_filters(con) -> dict:
    def distinct(col):
        return [r[0] for r in con.execute(
            f"SELECT DISTINCT {col} FROM session_token_usage "
            f"WHERE {col} IS NOT NULL ORDER BY {col}")]
    shells = rows(con.execute(
        "SELECT DISTINCT s.shell_id, s.shortname FROM session_token_usage u "
        "JOIN shells s ON s.shell_id=u.shell_id ORDER BY s.shortname"))
    return {"harnesses": distinct("harness"), "providers": distinct("provider"),
            "models": distinct("model"), "shells": shells}


# ── Provider quota (spec doc #57, superseding #49's account panel) ───────────
# Token analytics answers *what did we spend*; this answers *how much is left*.
# It calls quota_probes.dispatch.probe_all ONCE and owns nothing that call does:
# concurrency, the 5s per-probe timeout and one-provider-failure containment all
# live in the dispatcher, because containment is only checkable from the probe
# package. A second timeout layer here would be a bug, not defence in depth.
#
# The route is `quota`, never `usage` and no longer `accounts`. /analytics/usage
# already means token spend on this tab, and a second meaning on that word is a
# defect waiting to happen; `accounts` named the thing this response stopped
# carrying when decision #75 dropped account identity, and a path that describes
# a response's old shape misleads exactly the reader who trusts it.

QUOTA_TTL_SECONDS = 60      # toggling the two sections must not hammer three
                            # third-party endpoints; the refresh button bypasses it

# The TTL's clock: the last probe ATTEMPT, in this process — never the newest
# captured_at. A probe that identifies nobody (no credential file → `na`, or a
# provider erroring before it can name an account) writes NO rows, so a DB clock
# never advances and every arrival would re-probe, breaking the spec's own
# "toggling sections twice inside a minute performs one probe" in exactly the
# degraded case. The attempt is recorded whether or not it identifies anybody.
#
# Living in process, it RESETS ON A SERVER RESTART — the spec declares that
# ("a restart storm re-probes") and it is load-bearing, not merely tolerated:
# `providers` below dies with the same process, so the first arrival after a
# restart MUST probe or the response would carry an EMPTY per-provider status
# list, and the panel could not tell "nothing configured" from "every probe
# failed". Mixing a DB clock back in would reopen exactly that window. The claim
# is taken under the lock and before the probe runs, so two simultaneous
# arrivals collapse to one probe rather than racing to fire two.
_QUOTA_LOCK = threading.Lock()
_QUOTA_PROBE: dict = {"at": None, "providers": []}

# The conflict target is the EXPRESSION, character for character as migration
# 0096 declares the index: SQLite matches an upsert target against the index
# expression, not against a column list. Naming plain `scope` here raises "ON
# CONFLICT clause does not match any PRIMARY KEY or UNIQUE constraint" — so a
# mismatch fails loud instead of silently duplicating the panel's account-wide
# rows (session, weekly and five_hour are ALL scope-NULL) on every single probe.
_QUOTA_WINDOW_UPSERT = """
INSERT INTO harness_quota_window
    (account_pk, window_kind, scope, used_percent, used, limit_value,
     resets_at, captured_at, status, probe_version)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(account_pk, window_kind, COALESCE(scope, '')) DO UPDATE SET
    used_percent=excluded.used_percent, used=excluded.used,
    limit_value=excluded.limit_value, resets_at=excluded.resets_at,
    captured_at=excluded.captured_at, status=excluded.status,
    probe_version=excluded.probe_version
"""


def _quota_claim(force: bool) -> bool:
    """True when THIS caller should probe. `force` is the refresh button."""
    now = datetime.now(timezone.utc).timestamp()
    with _QUOTA_LOCK:
        last = _QUOTA_PROBE["at"]
        if not force and last and now - last < QUOTA_TTL_SECONDS:
            return False
        _QUOTA_PROBE["at"] = now
        return True


def _quota_upsert(con, accounts: list[dict]) -> int:
    """Land one probe_all result. Returns the window rows written.

    An account carrying no account_ref writes NO registry row: that is a
    provider with no credential file (`na` — the absence of a limit is not a
    limit of zero) or one that failed before it could name anyone. Such a row
    could never be matched again, and it holds no reading to show.

    THE REGISTRY ROW IS NOW NOTHING BUT A KEY — (account_pk, provider,
    account_ref) — so the upsert has nothing to update and DOES NOTHING on
    conflict. Everything it used to carry described WHICH ACCOUNT, which is the
    question a provider-level panel stops asking: account_label and is_current
    went with the cards that read them, plan is displayed nowhere and returned
    nowhere, and first_seen/last_seen lost their last reader when the newest
    reading came to be selected by the WINDOW's captured_at (see
    `_latest_readings`) rather than by the row's last_seen.

    Keeping them as cheap provenance would have been the wrong instinct:
    THESE TABLES ARE PROBE-REBUILDABLE CACHES, and provenance a single probe
    regenerates is not provenance (decision #75, migration 0097)."""
    named = [a for a in accounts if a.get("account_ref")]
    written = 0
    for acct in named:
        seen = acct["captured_at"]
        con.execute(
            "INSERT INTO harness_quota_account (provider, account_ref) "
            "VALUES (?, ?) ON CONFLICT(provider, account_ref) DO NOTHING",
            (acct["provider"], acct["account_ref"]))
        pk = con.execute(
            "SELECT account_pk FROM harness_quota_account WHERE provider=? AND account_ref=?",
            (acct["provider"], acct["account_ref"])).fetchone()[0]
        # An account with no windows (`unauth`, or an error after identification)
        # writes none, so the last known values stand with their own age — the
        # card reports staleness rather than a measured zero.
        for w in acct.get("windows") or []:
            con.execute(_QUOTA_WINDOW_UPSERT, (
                pk, w["window_kind"], w.get("scope"), w.get("used_percent"),
                w.get("used"), w.get("limit_value"), w.get("resets_at"),
                w.get("captured_at") or seen, w.get("status") or "ok",
                w.get("probe_version")))
            written += 1
    return written


def probe_quota_accounts(con) -> dict:
    """Probe every provider and land the result. One call to probe_all; the
    dispatcher never raises, so a dead provider costs its own card and nothing
    else."""
    notes: list[str] = []
    accounts = quota_dispatch.probe_all(notes.append)
    written = _quota_upsert(con, accounts)
    con.commit()
    # Per-provider status, including the providers that produced no registry row
    # at all: without it "no accounts" is indistinguishable from "every probe
    # failed", and the panel cannot tell the operator which one it is.
    providers = [{"provider": a["provider"], "status": a.get("status"),
                  "detail": a.get("detail")} for a in accounts]
    with _QUOTA_LOCK:
        _QUOTA_PROBE["providers"] = providers
    return {"providers": providers, "windows_written": written, "notes": notes}


def _latest_readings(con) -> dict:
    """provider -> {captured_at, windows[]}: the most recent reading each
    provider has produced, whichever account produced it.

    KEYED ON THE WINDOW'S captured_at, NOT the registry row's last_seen, and
    that is load-bearing rather than a detail. A row with no windows has no
    reading, so it cannot outrank one that has numbers — which is what makes
    the stale registry rows flag #196 minted from a guessed account_ref both
    unable to win and impossible to see, without a data migration to hunt them
    down. It is also literally what spec #57 asks for: the most recent reading
    by captured_at, regardless of which account produced it.

    Multiple accounts for one provider are not disambiguated. Under a
    provider-level panel "which account am I looking at" is not a question the
    surface answers, and decision #68's multi-account problem dissolves with
    it.

    A READING IS ONE CAPTURE, NOT EVERY WINDOW EVER SEEN. The window upsert
    updates and never deletes, so a kind the provider stops reporting keeps its
    row for good — and returning the accumulated set would file that row under
    the newest capture's age. That is spec #57's second empty-state wall
    crossed exactly: an hour-old figure presented as fresh under an "as of 1m
    ago" stamp. Every window of one probe run carries that run's captured_at
    (the probes stamp it once), so the newest capture's rows are precisely the
    rows whose captured_at equals the newest. A probe that failed writes no
    rows at all, which is why the degraded card still shows its whole last
    known reading — with that reading's own age."""
    groups: dict = {}
    for w in rows(con.execute(
            "SELECT a.provider AS provider, w.* FROM harness_quota_window w "
            "JOIN harness_quota_account a ON a.account_pk = w.account_pk "
            "ORDER BY w.window_kind, w.scope")):
        groups.setdefault((w.pop("provider"), w.pop("account_pk")), []).append(w)
    latest: dict = {}
    for (provider, _pk), windows in groups.items():
        captured_at = max(w["captured_at"] for w in windows)
        reading = [w for w in windows if w["captured_at"] == captured_at]
        if provider not in latest or captured_at > latest[provider]["captured_at"]:
            latest[provider] = {"captured_at": captured_at, "windows": reading}
    return latest


def get_analytics_quota(con, force: bool = False) -> dict:
    """One entry per provider — its windows, the age of the reading, and its
    status — probing first when the last probe ATTEMPT has aged past the TTL.
    `force` is POST /probe, the refresh button.

    NOTHING IN THIS RESPONSE IDENTIFIES THE OPERATOR: no label, no email, no
    account ref, no plan, no sign-in state (decision #75). account_ref stays in
    the DB as the upsert key and stops there.

    The entry list is built from the probe package's PROVIDERS, not from
    whatever the status list or the registry happens to hold. A provider that
    has never been probed must still render a card reading "no reading yet" —
    the operator has to be able to tell "not configured" from "not readable",
    and a list built from observed rows cannot express the first."""
    probe = probe_quota_accounts(con) if _quota_claim(force) else None
    latest = _latest_readings(con)
    # The per-provider status list KEEPS ITS MEANING and its source: it is what
    # distinguishes "nothing configured" from "the probe failed", and dropping
    # identity does not merge those two.
    status = {p["provider"]: p for p in
              ((probe or {}).get("providers") or list(_QUOTA_PROBE["providers"]))}
    providers = []
    for name in quota_dispatch.PROVIDERS:
        reading = latest.get(name) or {}
        providers.append({
            "provider": name,
            "status": status.get(name, {}).get("status"),
            "detail": status.get(name, {}).get("detail"),
            # The age of the numbers on the card, and it is never omitted: it
            # is the only thing that tells a stale reading from a fresh one.
            "captured_at": reading.get("captured_at"),
            "windows": reading.get("windows") or [],
        })
    return {"providers": providers,
            "ttl_seconds": QUOTA_TTL_SECONDS,
            "probed": probe is not None,
            "notes": (probe or {}).get("notes") or []}


# ── Mutations ─────────────────────────────────────────────────────────────────

def patch_columns(con, table, pk_col, pk, body, allowed, commit=True):
    # Column names come exclusively from `allowed` (caller-supplied hardcoded set).
    # Values are kept in a separate list so taint from body never reaches the
    # SQL string — only the parameterised bindings.
    cols = [col for col in sorted(allowed) if col in body]
    if not cols:
        return False, "no editable fields in payload"
    if "body" in body and not isinstance(body["body"], str):
        return False, "body must be a string"
    vals = [body[col] for col in cols]
    sets = ", ".join(f"{col}=?" for col in cols)
    try:
        cur = con.execute(f"UPDATE {table} SET {sets} WHERE {pk_col}=?",
                          tuple(vals) + (pk,))
    except db_driver.IntegrityError as e:
        # A trigger refused the write (e.g. the current_state length cap). Its
        # message routes the fix, so hand it back as a client error instead of
        # letting it surface as an unhandled 500 with the remedy buried.
        con.rollback()
        return False, str(e)
    if cur.rowcount == 0:
        return False, "not found"
    if commit:
        con.commit()
    return True, None


def _reaches_via_blockers(adj, start, target) -> bool:
    """Can `target` be reached from `start` by following blocked_by edges? Used
    to keep the blocker graph acyclic: if a candidate blocker already depends
    (transitively) on the feature, adding the edge would close a cycle."""
    seen, stack = set(), [start]
    while stack:
        n = stack.pop()
        if n == target:
            return True
        if n in seen:
            continue
        seen.add(n)
        stack.extend(adj.get(n, ()))
    return False


def set_blockers(con, feature_id, blocked_by):
    """Replace feature_id's entire blocker set (idempotent). Validates that every
    id exists, none is the feature itself, and no edge closes a cycle (app-level,
    since SQLite can't express it). Returns (ok, error)."""
    if con.execute("SELECT 1 FROM roadmap WHERE feature_id=?",
                   (feature_id,)).fetchone() is None:
        return False, "no such feature"
    try:
        ids = list(dict.fromkeys(int(b) for b in (blocked_by or [])))
    except (TypeError, ValueError):
        return False, "blocked_by must be a list of feature ids"
    if feature_id in ids:
        return False, "a feature cannot block itself"
    for b in ids:
        if con.execute("SELECT 1 FROM roadmap WHERE feature_id=?",
                       (b,)).fetchone() is None:
            return False, f"no such feature: {b}"
    # Cycle guard: rebuild adjacency WITHOUT feature_id's own edges (they're being
    # replaced), then reject any new blocker that can already reach feature_id.
    adj: dict[int, list] = {}
    for e in rows(con.execute(
            "SELECT feature_id, blocked_by FROM feature_blockers "
            "WHERE feature_id<>?", (feature_id,))):
        adj.setdefault(e["feature_id"], []).append(e["blocked_by"])
    for b in ids:
        if _reaches_via_blockers(adj, b, feature_id):
            return False, (f"that would create a cycle — feature {b} already "
                           f"depends on feature {feature_id}")
    con.execute("DELETE FROM feature_blockers WHERE feature_id=?", (feature_id,))
    con.executemany(
        "INSERT INTO feature_blockers (feature_id, blocked_by) VALUES (?, ?)",
        [(feature_id, b) for b in ids])
    con.commit()
    return True, None


def patch_shell(con, shell_id, body):
    """PATCH /api/shells/{id}. A display_name change (fixing a name that got
    wonked at creation) also re-stamps the system_prompt H1 — but ONLY when the
    H1 still exactly carries the creation-time render (`# <old name> — …`).
    That prefix is shell_factory machinery output, not shell curation; anything
    the shell has since made its own no longer matches and is never touched."""
    if "display_name" in body:
        dn = body["display_name"]
        if not isinstance(dn, str) or not dn.strip():
            return False, "display_name must be a non-empty string"
        body["display_name"] = dn = dn.strip()
        r = con.execute(
            "SELECT display_name, system_prompt FROM shells WHERE shell_id=?",
            (shell_id,)).fetchone()
        if r is None:
            return False, "not found"
        old_h1 = f"# {r['display_name']} — "
        if r["system_prompt"].startswith(old_h1):
            con.execute(
                "UPDATE shells SET system_prompt=? WHERE shell_id=?",
                (f"# {dn} — " + r["system_prompt"][len(old_h1):], shell_id))
    return patch_columns(con, "shells", "shell_id", shell_id, body,
                         SHELL_EDITABLE)


def document_render_path_conflict(
    con,
    candidate: dict,
    *,
    exclude_document_id: int | None = None,
) -> str | None:
    """Return a stable ownership error when a populated document path collides."""
    try:
        rel = flat_render.document_rel_path(candidate)
        flat_render._document_target(REPO_ROOT, rel, candidate["kind"])
    except (TypeError, ValueError) as exc:
        return str(exc)
    if not candidate.get("body"):
        return None
    candidate_path = Path(rel)
    rows = con.execute(
        "SELECT document_id,feature_id,kind,seq,title,body,render_path "
        "FROM documents WHERE body IS NOT NULL AND body != '' "
        "ORDER BY document_id"
    ).fetchall()
    for row in rows:
        if exclude_document_id is not None and row["document_id"] == exclude_document_id:
            continue
        if Path(flat_render.document_rel_path(row)) == candidate_path:
            owner = candidate.get("document_id") or "new document"
            return (
                f"duplicate document render path {str(candidate_path)!r}: "
                f"document IDs {row['document_id']} and {owner}"
            )
    return None


DOCUMENT_RETIRED_EDIT_REFUSAL = (
    "document is retired — undo the retirement first; only render_path may "
    "change on a retired document"
)


def _document_patch_status(error: str) -> int:
    """409 for a lifecycle refusal, 400 for a malformed payload."""
    return 409 if error == DOCUMENT_RETIRED_EDIT_REFUSAL else 400


def patch_document(
    con,
    doc_id,
    body,
    *,
    editor_surface,
    editor_shell_id=None,
):
    """Edit one document and atomically retain active-Sprint body evidence."""
    allowed = {"body", "title", "render_path"}
    cols = [col for col in sorted(allowed) if col in body]
    if not cols:
        return False, "no editable fields in payload"
    if "body" in body and not isinstance(body["body"], str):
        return False, "body must be a string"
    if "body" in body and not body["body"].strip():
        return False, "document body must not be empty"
    if editor_surface not in {"shell_api", "review_ui"}:
        raise ValueError("unknown document editor surface")
    try:
        with db_driver.write_transaction(con, "document.edit"):
            document = con.execute(
                "SELECT d.document_id,d.feature_id,d.kind,d.seq,d.title,d.body,"
                "d.render_path,d.frozen,"
                + _retirement_projection(_document_columns(con)) +
                " FROM documents d WHERE d.document_id=?",
                (doc_id,),
            ).fetchone()
            if document is None:
                return False, "no such document"
            # A frozen row's content is immutable; its render_path is a
            # location, not content. It stays editable so a frozen doc that
            # collides with or violates the managed render layout can be
            # moved without unfreezing (#629).
            if document["frozen"] and cols != ["render_path"]:
                return (
                    False,
                    (
                        "document is frozen — open the next spec, don't edit this "
                        "one (only render_path may change on a frozen document)"
                    ),
                )
            # Retirement is read-only for content EVERYWHERE, not just in
            # the GUI: a reader following an old link must find what was
            # retired, not a quietly revised version of it. render_path
            # still moves, on the same reasoning as the frozen rule above.
            if document["retired"] and cols != ["render_path"]:
                return False, DOCUMENT_RETIRED_EDIT_REFUSAL

            candidate = dict(document)
            candidate.update({column: body[column] for column in cols})
            conflict = document_render_path_conflict(
                con, candidate, exclude_document_id=doc_id
            )
            if conflict is not None:
                return False, conflict

            before_body = document["body"] or ""
            body_changed = "body" in body and body["body"] != document["body"]
            authority = "fnb"
            editor_shortname = None
            if editor_surface == "shell_api":
                editor = con.execute(
                    "SELECT shortname,flavor FROM shells WHERE shell_id=? "
                    "AND COALESCE(is_deleted,0)=0",
                    (editor_shell_id,),
                ).fetchone()
                if editor is None:
                    raise sprint_domain.SprintAuthorityError(
                        "document editor shell is unavailable"
                    )
                editor_shortname = str(editor["shortname"])
                authority = (
                    "planner" if editor["flavor"] == "planner" else "outside_authority"
                )

            vals = [body[col] for col in cols]
            sets = ", ".join(f"{col}=?" for col in cols)
            con.execute(
                f"UPDATE documents SET {sets} WHERE document_id=?",
                tuple(vals) + (doc_id,),
            )
            if not body_changed:
                return True, None

            after_body = body["body"] or ""
            before_sha256 = hashlib.sha256(before_body.encode()).hexdigest()
            after_sha256 = hashlib.sha256(after_body.encode()).hexdigest()
            bindings = con.execute(
                "SELECT s.sprint_id,s.originating_planner_shell_id,"
                "p.participant_id AS planner_participant_id,"
                "COALESCE(sh.is_deleted,1) AS planner_deleted "
                "FROM sprint_specs ss JOIN sprints s USING (sprint_id) "
                "LEFT JOIN sprint_participants p ON p.sprint_id=s.sprint_id "
                "AND p.shell_id=s.originating_planner_shell_id AND p.role='planner' "
                "LEFT JOIN shells sh ON sh.shell_id=s.originating_planner_shell_id "
                "WHERE ss.document_id=? AND s.lifecycle IN ('armed','paused') "
                "ORDER BY s.sprint_id",
                (doc_id,),
            ).fetchall()
            for binding in bindings:
                notification_state = "not_required"
                if authority == "outside_authority":
                    notification_state = (
                        "queued"
                        if binding["planner_participant_id"] is not None
                        and int(binding["planner_deleted"]) == 0
                        else "unavailable"
                    )
                payload = {
                    "document_id": doc_id,
                    "feature_id": document["feature_id"],
                    "before_sha256": before_sha256,
                    "after_sha256": after_sha256,
                    "editor_surface": editor_surface,
                    "editor_shell_id": editor_shell_id,
                    "editor_shortname": editor_shortname,
                    "authority": authority,
                    "notification_state": notification_state,
                }
                event_id = int(
                    con.execute(
                        "INSERT INTO sprint_events "
                        "(sprint_id,event_type,actor_kind,actor_shell_id,payload) "
                        "VALUES (?,'spec.body_edited',?,?,?)",
                        (
                            binding["sprint_id"],
                            authority if authority in {"planner", "fnb"} else "system",
                            editor_shell_id if authority == "planner" else None,
                            json.dumps(payload, sort_keys=True),
                        ),
                    ).lastrowid
                )
                if notification_state == "queued":
                    sprint_message_delivery.SprintMessageStore(con).send_in_transaction(
                        int(binding["sprint_id"]),
                        to_participant_id=int(binding["planner_participant_id"]),
                        message_kind="notification",
                        body=(
                            f"Sprint {binding['sprint_id']} governing document {doc_id} "
                            f"was edited by {editor_shortname} outside Planner authority "
                            f"({before_sha256[:12]} -> {after_sha256[:12]}). The edit was "
                            "allowed and recorded for Planner judgment."
                        ),
                        idempotency_key=f"_sc:system:spec-body-edited:{event_id}",
                        actionable=False,
                        declared_type="re-enter",
                    )
                elif notification_state == "unavailable":
                    con.execute(
                        "INSERT INTO sprint_events "
                        "(sprint_id,event_type,actor_kind,payload) "
                        "VALUES (?,'spec.edit_notification_unavailable','system',?)",
                        (
                            binding["sprint_id"],
                            json.dumps(
                                {
                                    "document_id": doc_id,
                                    "edit_event_id": event_id,
                                    "planner_shell_id": binding[
                                        "originating_planner_shell_id"
                                    ],
                                },
                                sort_keys=True,
                            ),
                        ),
                    )
        return True, None
    except db_driver.IntegrityError as exc:
        return False, str(exc)


def move_spec_to_feature(con, document_id: int, target_feature_id: int):
    """Move one active spec and its denormalized ownership links atomically."""
    try:
        with db_driver.write_transaction(con, "document.move_feature"):
            document = con.execute(
                "SELECT feature_id,kind,frozen FROM documents WHERE document_id=?",
                (document_id,),
            ).fetchone()
            if document is None:
                return None, 404, "no such document"
            if document["kind"] != "spec":
                return None, 409, "only spec documents can move between features"
            if document["frozen"]:
                return None, 409, "document is frozen — shipped history cannot move"
            source_feature_id = document["feature_id"]
            if source_feature_id is None:
                return None, 409, "spec is not attached to a source feature"
            if source_feature_id == target_feature_id:
                return None, 409, "spec already belongs to the target feature"

            target = con.execute(
                "SELECT roadmap_status FROM roadmap WHERE feature_id=?",
                (target_feature_id,),
            ).fetchone()
            if target is None:
                return None, 404, "no such target feature"
            if target["roadmap_status"] in {"shipped", "retired"}:
                return (
                    None,
                    409,
                    "target feature is terminal — choose an active roadmap feature",
                )

            sprint = con.execute(
                "SELECT sprint_id FROM sprint_specs WHERE document_id=? "
                "ORDER BY sprint_id LIMIT 1",
                (document_id,),
            ).fetchone()
            if sprint is not None:
                return (
                    None,
                    409,
                    f"spec is bound to Sprint #{sprint['sprint_id']} and cannot move",
                )

            target_seq = int(
                con.execute(
                    "SELECT COALESCE(MAX(seq),0)+1 FROM documents "
                    "WHERE feature_id=? AND kind='spec'",
                    (target_feature_id,),
                ).fetchone()[0]
            )
            con.execute(
                "UPDATE documents SET feature_id=?,seq=?,updated_at=datetime('now') "
                "WHERE document_id=?",
                (target_feature_id, target_seq, document_id),
            )
            tasks = con.execute(
                "UPDATE spec_tasks SET feature_id=? WHERE document_id=?",
                (target_feature_id, document_id),
            ).rowcount
            decisions = con.execute(
                "UPDATE shell_decisions SET feature_id=? WHERE document_id=?",
                (target_feature_id, document_id),
            ).rowcount
            return {
                "document_id": document_id,
                "source_feature_id": source_feature_id,
                "target_feature_id": target_feature_id,
                "target_seq": target_seq,
                "tasks_moved": tasks,
                "decisions_moved": decisions,
            }, 200, None
    except db_driver.IntegrityError as exc:
        return None, 409, str(exc)


# ── Document retirement (spec #251) ─────────────────────────────────────────
# Retirement is metadata ABOUT a document. The retire surface writes `retired`,
# `retired_date`, `superseded_by` and `updated_at` and NOTHING else, so frozen
# immutability (title/body/frozen/frozen_date) is untouched by construction.

# The chain rule is shared with `sc context` (scripts/document_retirement.py).
DOCUMENT_CHAIN_HOPS = document_retirement.DOCUMENT_CHAIN_HOPS
_resolve_current = document_retirement.resolve_current

# "the caller named no successor" is NOT "the caller asked for no successor".
# A bare `sc mem doc retire 204` replayed after an ambiguous timeout must read
# as the idempotent no-op it is, never as a request to drop the pointer that
# the first call wrote. The route passes this sentinel when the key is absent
# from the body; an explicit JSON `"superseded_by": null` still clears.
ABSENT = object()


def _document_chain_rows(con) -> dict:
    return {
        row["document_id"]: dict(row)
        for row in con.execute(
            "SELECT d.document_id, d.title, d.kind, d.seq, d.feature_id, "
            "d.render_path, "
            + _retirement_projection(_document_columns(con)) +
            " FROM documents d"
        ).fetchall()
    }


def document_retirement_view(con) -> dict:
    """Per-document retirement projection for every read surface.

    Maps document_id -> {superseded_by_title, current_document_id,
    current_title}. Only retired rows appear; a current document has no entry.
    """
    by_id = _document_chain_rows(con)
    view: dict = {}
    for document_id, row in by_id.items():
        if not row["retired"]:
            continue
        successor = by_id.get(row["superseded_by"]) if row["superseded_by"] else None
        current = (_resolve_current(by_id, row["superseded_by"])
                   if row["superseded_by"] else None)
        view[document_id] = {
            "superseded_by_title": successor["title"] if successor else None,
            "current_document_id": current["document_id"] if current else None,
            "current_title": current["title"] if current else None,
            "current_render_path": current["render_path"] if current else None,
        }
    return view


def _decorate_retirement(con, records: list) -> list:
    """Attach the retirement projection to already-serialized document rows."""
    view = document_retirement_view(con)
    for record in records:
        record.update(view.get(record.get("document_id"), {
            "superseded_by_title": None,
            "current_document_id": None,
            "current_title": None,
            "current_render_path": None,
        }))
    return records


def retire_document(con, document_id: int, superseded_by=ABSENT, undo: bool = False):
    """Retire, re-point, or un-retire one document.

    `superseded_by` is ABSENT when the caller named no successor, None when it
    explicitly asked for none. Returns (result, status, error) like
    move_spec_to_feature.
    """
    if undo and superseded_by is not ABSENT:
        return (
            None,
            400,
            "undo clears the retirement — it cannot also set a successor",
        )
    try:
        with db_driver.write_transaction(con, "document.retire"):
            document = con.execute(
                "SELECT document_id,kind,frozen,retired,retired_date,superseded_by "
                "FROM documents WHERE document_id=?",
                (document_id,),
            ).fetchone()
            if document is None:
                return None, 404, "no such document"

            if undo:
                # No dependency check by design: a document still pointing at
                # this one simply resolves to it as current again.
                if not document["retired"]:
                    return {
                        "document_id": document_id,
                        "retired": False,
                        "already_current": True,
                        "superseded_by": None,
                        "retired_date": None,
                    }, 200, None
                con.execute(
                    "UPDATE documents SET retired=0, retired_date=NULL, "
                    "superseded_by=NULL, updated_at=datetime('now') "
                    "WHERE document_id=?",
                    (document_id,),
                )
                return {
                    "document_id": document_id,
                    "retired": False,
                    "already_current": False,
                    "superseded_by": None,
                    "retired_date": None,
                }, 200, None

            # An open plan still owns this document: finish, move, or close it
            # before retiring. A frozen spec is shipped history and has no open
            # plan to protect, so the check is scoped to unfrozen specs.
            if not document["retired"] and document["kind"] == "spec" and not document["frozen"]:
                terminal = sorted(TERMINAL_TASK_STATUSES)
                open_tasks = con.execute(
                    "SELECT COUNT(*) FROM spec_tasks WHERE document_id=? "
                    "AND status NOT IN (" + ",".join("?" for _ in terminal) + ")",
                    (document_id, *terminal),
                ).fetchone()[0]
                if open_tasks:
                    return (
                        None,
                        409,
                        f"spec has {open_tasks} unfinished task(s) — finish, move, "
                        "or cancel the plan before retiring it",
                    )
                sprint = con.execute(
                    "SELECT sprint_id FROM sprint_specs WHERE document_id=? "
                    "ORDER BY sprint_id LIMIT 1",
                    (document_id,),
                ).fetchone()
                if sprint is not None:
                    return (
                        None,
                        409,
                        f"spec is bound to Sprint #{sprint['sprint_id']} and cannot "
                        "be retired",
                    )

            if superseded_by is not ABSENT and superseded_by is not None:
                try:
                    superseded_by = int(superseded_by)
                except (TypeError, ValueError):
                    return None, 400, "superseded_by must be an integer document id"
                if superseded_by == document_id:
                    return None, 409, "a document cannot supersede itself"
                successor = con.execute(
                    "SELECT document_id,retired FROM documents WHERE document_id=?",
                    (superseded_by,),
                ).fetchone()
                if successor is None:
                    return None, 409, f"no such successor document #{superseded_by}"
                if successor["retired"]:
                    return (
                        None,
                        409,
                        f"successor document #{superseded_by} is itself retired — "
                        "point at the current document",
                    )

            if document["retired"]:
                # Idempotent: a replay that names no successor, and one that
                # names the successor already recorded, are both the success
                # this already is. Only an explicit pointer — including an
                # explicit null — re-points, and never moves retired_date.
                if (superseded_by is ABSENT
                        or document["superseded_by"] == superseded_by):
                    return {
                        "document_id": document_id,
                        "retired": True,
                        "already_retired": True,
                        "superseded_by": document["superseded_by"],
                        "retired_date": document["retired_date"],
                    }, 200, None
                con.execute(
                    "UPDATE documents SET superseded_by=?, updated_at=datetime('now') "
                    "WHERE document_id=?",
                    (superseded_by, document_id),
                )
                return {
                    "document_id": document_id,
                    "retired": True,
                    "already_retired": True,
                    "repointed": True,
                    "superseded_by": superseded_by,
                    "retired_date": document["retired_date"],
                }, 200, None

            if superseded_by is ABSENT:
                superseded_by = None
            con.execute(
                "UPDATE documents SET retired=1, retired_date=date('now'), "
                "superseded_by=?, updated_at=datetime('now') WHERE document_id=?",
                (superseded_by, document_id),
            )
            retired_date = con.execute(
                "SELECT retired_date FROM documents WHERE document_id=?",
                (document_id,),
            ).fetchone()[0]
            return {
                "document_id": document_id,
                "retired": True,
                "already_retired": False,
                "superseded_by": superseded_by,
                "retired_date": retired_date,
            }, 200, None
    except db_driver.IntegrityError as exc:
        return None, 409, str(exc)


def create_flag(con, body):
    if not body.get("description"):
        return None, "description required"
    cur = con.execute(
        "INSERT INTO flags (display_name, description, priority, feature_id, shell_id) "
        "VALUES (?, ?, ?, ?, ?)",
        (body.get("display_name"), body["description"],
         body.get("priority", "Medium"), body.get("feature_id"),
         body.get("shell_id")))
    con.commit()
    return cur.lastrowid, None


def _slug(text: str) -> str:
    """title → kebab shortname: keep alnum, fold spaces/_-/ to single dashes."""
    out = []
    for ch in (text or "").lower().strip():
        if ch.isalnum():
            out.append(ch)
        elif ch in " -_/":
            out.append("-")
    slug = "".join(out).strip("-")
    while "--" in slug:
        slug = slug.replace("--", "-")
    return slug or "project"


def create_project(con, body):
    """Create a work-stream (projects row) from a title. shortname is slugified
    from the title, de-duped with a numeric suffix. Used by the roadmap Board's
    inline '＋ new work-stream' so features can be grouped without leaving the UI."""
    title = (body.get("title") or "").strip()
    if not title:
        return None, "title required"
    base = _slug(title)
    shortname, n = base, 2
    while con.execute("SELECT 1 FROM projects WHERE shortname=?",
                      (shortname,)).fetchone():
        shortname, n = f"{base}-{n}", n + 1
    cur = con.execute("INSERT INTO projects (shortname, title) VALUES (?, ?)",
                      (shortname, title))
    con.commit()
    return {"project_id": cur.lastrowid, "shortname": shortname, "title": title}, None


def resolve_project(con, spec):
    """shortname|id → projects row (or None). Shells assign work-streams by name."""
    if str(spec).isdigit():
        return con.execute(
            "SELECT project_id, shortname FROM projects WHERE project_id=? "
            "AND COALESCE(is_deleted,0)=0", (int(spec),)).fetchone()
    return con.execute(
        "SELECT project_id, shortname FROM projects WHERE LOWER(shortname)=LOWER(?) "
        "AND COALESCE(is_deleted,0)=0", (spec,)).fetchone()


def set_grant(con, sid, skill_id, granted) -> tuple[bool, str | None]:
    shell = con.execute(
        "SELECT flavor FROM shells WHERE shell_id=? AND COALESCE(is_deleted,0)=0",
        (sid,)).fetchone()
    if shell is None:
        return False, "no such shell"
    if shell["flavor"] is not None:
        return False, (
            f"shell belongs to flavor '{shell['flavor']}' — edit the flavor pack")
    if con.execute(
            "SELECT 1 FROM skills WHERE skill_id=? AND is_deleted=0",
            (skill_id,)).fetchone() is None:
        return False, "no such skill"
    if granted:
        con.execute("INSERT OR IGNORE INTO shell_skills (shell_id, skill_id) "
                    "VALUES (?, ?)", (sid, skill_id))
    else:
        con.execute("DELETE FROM shell_skills WHERE shell_id=? AND skill_id=?",
                    (sid, skill_id))
    con.commit()
    return True, None


def _known_flavors(con) -> set[str]:
    return {t["flavor"] for t in shell_factory.flavors()} | {
        r[0] for r in con.execute(
            "SELECT DISTINCT flavor FROM shells WHERE flavor IS NOT NULL")
    } | {
        r[0] for r in con.execute("SELECT DISTINCT flavor FROM flavor_skills")
    }


def set_flavor_grant(con, flavor, skill_id, granted) -> tuple[bool, str | None]:
    if flavor not in _known_flavors(con):
        return False, f"unknown flavor '{flavor}'"
    if con.execute(
            "SELECT 1 FROM skills WHERE skill_id=? AND is_deleted=0",
            (skill_id,)).fetchone() is None:
        return False, "no such skill"
    if granted:
        con.execute(
            "INSERT OR IGNORE INTO flavor_skills (flavor, skill_id) VALUES (?, ?)",
            (flavor, skill_id))
    else:
        con.execute(
            "DELETE FROM flavor_skills WHERE flavor=? AND skill_id=?",
            (flavor, skill_id))
    con.commit()
    return True, None


# Whitelisted maintenance scripts runnable from the GUI. Each is a fixed argv —
# the GUI passes only a registry KEY, never a command, so nothing arbitrary runs.
# Order = display order; `danger` ones prompt for confirmation in the UI.
_PY = sys.executable
_artifact_path = artifact_policy.content_path()
try:
    _ARTIFACT_DEST = _artifact_path.relative_to(REPO_ROOT)
except ValueError:
    _ARTIFACT_DEST = "the private instance snapshot"
_SCRIPTS = {
    "snapshot": ("Snapshot", f"Serialize the per-instance tables → {_ARTIFACT_DEST} "
                 "(deterministic, idempotent). Run after editing identity, roadmap, "
                 "docs, or flags so the change survives a rebuild.",
                 [_PY, str(ENGINE / "scripts/snapshot.py"), "--runtime-owned"], False),
    "render": ("Render flat", "Regenerate the flat _sc files under the active artifact root "
               "(specs_sc / docs_sc / skills_sc / roadmap_sc.md) from the DB. Incremental.",
               [_PY, str(ENGINE / "scripts/render.py"), "flat"], False),
    "seed_skills": ("Seed skills", "Upsert assets/skills/ into the live DB "
                    "(+ regenerate the seed migration — source repo only). Run "
                    "after authoring or editing a skill body.",
                    [_PY, str(ENGINE / "scripts/seed_skills.py")], False),
    "migrate": ("Migrate", "Apply any pending migrations to the live DB (ledger-tracked).",
                [_PY, str(ENGINE / "scripts/migrate.py"), str(DB_PATH)], False),
    "rebuild": ("Rebuild DB", "Rebuild shell_db.db from schema + migrations + snapshot "
                "(backs up the current DB first). Discards any DB edits you have NOT "
                "snapshotted.", [_PY, str(ENGINE / "scripts/rebuild.py")], True),
}


def script_list() -> list[dict]:
    return [{"key": k, "name": v[0], "desc": v[1], "danger": v[3]}
            for k, v in _SCRIPTS.items()]


def health_payload() -> dict:
    """Runtime identity plus the local artifact actions the UI may offer."""
    cfg = ports_mod.resolve()
    return {
        "ok": True,
        "repo": cfg.get("repo"),
        # Exact identity: a caller that resolved this port from its own repo
        # must be able to tell "this runtime is mine" from "a stranger holds my
        # port" before handing over a write command (snapshot.py). The name
        # alone is ambiguous between same-named checkouts; /api/shells already
        # publishes the root on this same loopback surface.
        "repo_root": str(REPO_ROOT),
        "port": cfg.get("port"),
        "artifact_mode": artifact_policy.mode(),
        "git_publication": False,
    }


def run_script(key: str) -> dict | None:
    spec = _SCRIPTS.get(key)
    if not spec:
        return None
    argv = spec[2]
    try:
        # The API is the engine's own GUI surface: its children run as the
        # engine (no shell token), whoever started the server, so the
        # serialization gate admits Save locally (see _serialize_guard.py).
        p = subprocess.run(argv, capture_output=True, text=True,
                           cwd=str(REPO_ROOT), timeout=180,
                           env=engine_identity.engine_internal_env())
        return {"ok": p.returncode == 0, "code": p.returncode,
                "output": (p.stdout + p.stderr).strip() or "(no output)"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "code": -1, "output": "timed out (>180s)"}


def run_snapshot_render() -> str:
    """The header 'save locally ⤓' shortcut — serialize then render."""
    with artifact_policy.content_write_lock():
        snap = run_script("snapshot")
        if not snap["ok"]:
            raise RuntimeError("snapshot failed:\n" + snap["output"])
        rend = run_script("render")
        if not rend["ok"]:
            raise RuntimeError("render failed:\n" + rend["output"])
    return (snap["output"] + "\n" + rend["output"]).strip()


# ONE serialization boundary for every path that writes the non-atomic
# snapshot/render outputs (content.sql + the flat-render mirror): mem doc writes
# (serialize_doc_write) and the header '/api/snapshot' shortcut. Held at the
# caller level. run_snapshot_render also takes the cross-process artifact lock,
# which serializes API writes against the first-class `sc skill` CLI writer.
_CONTENT_WRITE_LOCK = threading.Lock()


def serialize_doc_write() -> dict:
    """Re-snapshot + re-render after a mem doc write, so `sc mem doc add/edit/
    freeze` lands in the gitignored local artifact cache headlessly.
    The API is the engine's own surface (run_script drops shell identity), and a doc write
    is rare enough that the synchronous pair costs nothing that matters.
    Never raises: the DB write is already committed, so a serialize failure
    comes back as {"ok": False, ...} for the caller to surface instead."""
    with _CONTENT_WRITE_LOCK:
        try:
            return {"ok": True, "output": run_snapshot_render()}
        except RuntimeError as e:
            return {"ok": False, "output": str(e)}


# ── Publish: serialize → render → commit → push → open/update one PR ──────────
# Ephemeral-branch model: each publish (re)creates the local branch from HEAD,
# commits the serialized content + renders onto it, force-pushes, opens/updates
# ONE PR to main — then returns to main and DELETES the local branch. No merge:
# the open PR is the gate (the FnB merges on GitHub). The branch NAME is stable
# (one rolling PR) but the local branch is EPHEMERAL — rebuilt + dropped every
# publish — so the working tree is always left clean on main and branches never
# accumulate. Push + PR need a GitHub token (SC_GH_TOKEN / GH_TOKEN); `./sc
# launch` forwards it into the sandbox. Without a token the change is still
# COMMITTED locally (the unpushed branch is kept so the commit isn't lost) — only
# push/PR is skipped, with a clear message. Concurrent publishes — and every
# other content-write path — serialize on _CONTENT_WRITE_LOCK (one git index,
# one set of snapshot outputs), taken by the /api/publish endpoint.
BASE_BRANCH = "main"
PUBLISH_BRANCH = "sc_gui_content"
_STASH_MSG = "sc-publish: stray non-content work"
# The git-tracked text the DB rebuilds from + the flat renders. NOT the .db
# (gitignored). schema.sql + migrations are engine paths: TRACKED in the source
# repo, GITIGNORED in a fork (B7) — git_publish() filters ignored paths so the
# same list self-adapts (they stay in source, drop out in a fork, where the
# engine is a materialized dependency authored upstream). .sc-state/ is the
# fork-owned memory serialization + engine pin (always tracked).
PUBLISH_PATHS = [
    ".sc-state/content.sql",
    ".sc-state/engine.ref",
    ".super-coder/schema.sql",
    ".super-coder/migrations",
    "specs_sc", "docs_sc", "skills_sc", "roadmap_sc.md",
]
# Everything publish touches is REGENERATED from the live DB by snapshot+render —
# so a working-tree change to any of these paths is disposable: the next snapshot
# rewrites it identically from the source of truth. That is the lever that lets
# publish move branches safely even from a dirty/stranded tree.
REGENERABLE_PATHS = list(PUBLISH_PATHS)


def _git(*args):
    return subprocess.run(["git", *args], cwd=str(REPO_ROOT),
                          capture_output=True, text=True)


def _porcelain_paths(*pathspec) -> list[str]:
    """Tracked working-tree changes (optionally limited to pathspec), as repo-rel
    paths. Rename lines ('R  old -> new') yield the new path; untracked excluded."""
    r = _git("status", "--porcelain", "--untracked-files=no", "--", *pathspec)
    paths = []
    for line in r.stdout.splitlines():
        p = line[3:]
        if " -> " in p:
            p = p.split(" -> ", 1)[1]
        paths.append(p.strip().strip('"'))
    return paths


def _restore_regenerable(out: list) -> None:
    """Discard working-tree edits limited to the regenerable set so a branch
    switch can't fail on a dirty tree. snapshot rewrites them from the DB next."""
    # Restore only the concrete dirty paths, not the whole REGENERABLE_PATHS list:
    # `git checkout -- <pathspec>` is fatal on ANY non-matching pathspec (a fork
    # lacks some of these), which would abort the restore and reset nothing.
    dirty = _porcelain_paths(*REGENERABLE_PATHS)
    if dirty:
        _git("checkout", "--", *dirty)
        out.append(f"(reset {len(dirty)} regenerable file(s))")


def _unexpected_dirty() -> list[str]:
    """Dirty TRACKED files outside the regenerable set — real user work publish
    must never clobber. Used to refuse rather than reset an unexpected tree."""
    def _regen(p: str) -> bool:
        return any(p == r or p.startswith(r.rstrip("/") + "/")
                   for r in REGENERABLE_PATHS)
    return [p for p in _porcelain_paths() if not _regen(p)]


def _gh_token() -> str:
    env = (os.environ.get("SC_GH_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if env:
        return env
    # Host-run server (started directly, not via `./sc launch` which forwards
    # GH_TOKEN into the sandbox): fall back to the host's gh login so a web-authed
    # `gh auth login` "just works" with no token to export. Mirrors what `sc`
    # itself does. In the sandbox gh usually isn't installed, so this fails to ""
    # cleanly and the token simply comes from the forwarded env above.
    try:
        r = subprocess.run(["gh", "auth", "token"],
                           capture_output=True, text=True, timeout=10)
        if r.returncode == 0:
            return r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _origin_https() -> str | None:
    """origin URL as https (ssh `git@host:owner/repo` → https), so a token push
    needs no ssh keys in the container."""
    url = _git("remote", "get-url", "origin").stdout.strip()
    if not url:
        return None
    if url.startswith("git@"):
        url = "https://" + url.split("@", 1)[1].replace(":", "/", 1)
    if url.startswith("https://") and not url.endswith(".git"):
        url += ".git"
    return url


def _redact(s: str, token: str) -> str:
    return s.replace(token, "***") if token else s


def git_publish() -> dict:
    """Compatibility tombstone: generated-artifact Git publication is retired."""
    raise RuntimeError(
        "Git publication of generated artifacts is retired; save locally instead"
    )
    # The legacy implementation remains below for one upgrade window so old
    # installations can be diagnosed, but is deliberately unreachable.
    if not artifact_policy.tracks_local_artifacts():
        output = run_snapshot_render()
        message = (
            f"{output}\n✓ artifact_mode=local — state is durable under "
            ".sc-state/local/; no Git branch, commit, or PR was created"
        )
        log_event("publish", ok=True, pushed=False, pr_url=None, detail=message)
        return {"ok": True, "output": message, "pr_url": None, "local": True}
    out: list[str] = []
    # state survives into the finally so cleanup knows whether the commit reached
    # origin (safe to drop the local branch) or only exists locally (keep it).
    state: dict = {"ok": True, "pr_url": None, "pushed": False}
    try:
        # 1. Get onto a clean BASE and (re)create the ephemeral branch BEFORE any
        #    snapshot writes. The old order serialized first, which dirtied
        #    whatever branch the tree happened to be on; if a prior run had left it
        #    stranded on the publish branch, the next publish could then neither
        #    delete that branch (it was current) nor check out main (the dirty,
        #    regenerated content blocked it) — a self-perpetuating stuck state.
        #    Preparing the branch first means the serialize lands on the publish
        #    branch and can never block its own creation.
        if _prepare_branch(out, state):
            # 2. serialize the DB → git-tracked text + render the flat files.
            out.append(run_snapshot_render())
            # 3. stage → commit → push → open/update one PR.
            _publish_content(out, state)
    except Exception as e:
        state["ok"] = False
        out.append(f"✗ publish error: {e}")
    finally:
        # Always land back on main and drop the ephemeral local branch — runs even
        # if a step raised or returned early, so the tree never stays stranded on
        # the publish branch.
        _land_on_base(out, state)
        # Restore any stray non-content work stashed by _prepare_branch — only now,
        # once we're back on base, so it lands where it was taken from. Non-content
        # files are identical across base/publish tips, so pop can't conflict; if it
        # somehow does, keep the stash and tell the operator loudly rather than drop.
        if state.get("stashed"):
            n = state["stashed"]
            pop = _git("stash", "pop")
            if pop.returncode == 0:
                out.append(f"(restored {n} stashed non-content file(s))")
            else:
                out.append(f"⚠ {n} stashed non-content file(s) NOT restored — run "
                           f"'git stash pop' manually:\n{pop.stderr.strip()}")
    # Record the full end-to-end trace (success OR failure) so a publish that
    # "looked done" can be inspected after the fact — the gap that made the live
    # incident unexplainable. _land_on_base above appends to `out`, so log here.
    log_event("publish", ok=state["ok"], pushed=state["pushed"],
              pr_url=state["pr_url"], detail=out)
    return {"ok": state["ok"], "output": "\n".join(out), "pr_url": state["pr_url"]}


def _prepare_branch(out: list, state: dict) -> bool:
    """Land on a clean BASE_BRANCH and (re)create the ephemeral publish branch.
    Returns True only when the tree is sitting on a fresh PUBLISH_BRANCH ready for
    the snapshot. Recovers automatically from a tree stranded on a stale publish
    branch, but refuses (rather than clobbers) if unrelated user work is dirty."""
    # Stash real, non-regenerable changes out of the tree for the duration of the
    # publish — that's user work, not publishable content, and the branch moves
    # below would otherwise carry it along (or, if pre-staged, `git commit` would
    # sweep it into the content commit). Stashing isolates it; `git_publish`'s
    # finally pops it back after landing on base. A stray dirty file no longer
    # wedges publish (#283); it's restored untouched once publish is done.
    unexpected = _unexpected_dirty()
    if unexpected:
        st = _git("stash", "push", "-m", _STASH_MSG, "--", *unexpected)
        if st.returncode != 0:
            # Can't isolate the work — fall back to refusing rather than risk it.
            state["ok"] = False
            out.append("✗ working tree has non-content changes and they could not "
                       "be stashed — refusing to publish (commit or stash them "
                       "first):\n"
                       + "\n".join(f"  {p}" for p in unexpected[:20])
                       + ("\n  …" if len(unexpected) > 20 else "")
                       + f"\n  (git stash failed: {st.stderr.strip()})")
            return False
        state["stashed"] = len(unexpected)
        out.append(f"(stashed {len(unexpected)} non-content file(s); "
                   "restored after publish)")

    # Discard regenerable dirt so the checkout below can't fail on a dirty tree.
    _restore_regenerable(out)

    # Land on base. A prior crash/early-return can leave us on the publish branch.
    cur = _git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if cur != BASE_BRANCH:
        co = _git("checkout", BASE_BRANCH)
        if co.returncode != 0:
            state["ok"] = False
            out.append(f"✗ can't switch to {BASE_BRANCH} from {cur}:\n{co.stderr.strip()}")
            return False
        if cur == PUBLISH_BRANCH:
            out.append(f"(recovered onto {BASE_BRANCH} from stranded {PUBLISH_BRANCH})")
        else:
            out.append(f"(switched to {BASE_BRANCH} from {cur})")

    # Drop a stale local publish branch — now safe because it isn't the current
    # branch. The old code ran `branch -D` while still ON it: the delete failed,
    # its returncode was ignored, and it falsely logged "(dropped stale …)".
    if _git("rev-parse", "--verify", "--quiet",
            f"refs/heads/{PUBLISH_BRANCH}").returncode == 0:
        has_origin = _git("rev-parse", "--verify", "--quiet",
                          f"refs/remotes/origin/{PUBLISH_BRANCH}").returncode == 0
        rng = [f"{BASE_BRANCH}..{PUBLISH_BRANCH}"]
        if has_origin:
            rng.append(f"^origin/{PUBLISH_BRANCH}")
        unmerged = _git("log", "--oneline", *rng).stdout.strip()
        bd = _git("branch", "-D", PUBLISH_BRANCH)
        if bd.returncode != 0:
            state["ok"] = False
            out.append(f"✗ can't drop stale local {PUBLISH_BRANCH}:\n{bd.stderr.strip()}")
            return False
        if unmerged:
            n = len(unmerged.splitlines())
            out.append(f"(dropped stale local {PUBLISH_BRANCH}; it had {n} commit(s) "
                       "not on base or origin — publish regenerates content from the DB)")
        else:
            out.append(f"(dropped stale local {PUBLISH_BRANCH})")

    sw = _git("checkout", "-b", PUBLISH_BRANCH)
    if sw.returncode != 0:
        state["ok"] = False
        out.append(f"✗ can't create '{PUBLISH_BRANCH}':\n{sw.stderr.strip()}")
        return False
    out.append(f"on ephemeral branch {PUBLISH_BRANCH}")
    return True


def _publish_content(out: list, state: dict) -> None:
    # The ephemeral branch is already created clean from base by _prepare_branch,
    # and the snapshot+render has written the publishable content onto it.
    # 3. stage the publishable text + renders; commit if anything changed.
    #    Filter to paths that exist — `git add` is fatal on a missing pathspec, and
    #    a minimal fork may lack some (e.g. docs_sc/ before any doc is authored).
    #    Drop gitignored paths too: in a fork the engine (schema/migrations) is
    #    ignored, and `git add -- <ignored>` aborts the WHOLE add (staging
    #    nothing). check-ignore lets the same list serve source + fork.
    def _ignored(p: str) -> bool:
        return _git("check-ignore", "-q", "--", p).returncode == 0
    present = [p for p in PUBLISH_PATHS
              if (REPO_ROOT / p).exists() and not _ignored(p)]
    if present:
        _git("add", "--", *present)
    staged = _git("diff", "--cached", "--name-only").stdout.strip()
    if not staged:
        out.append(f"✓ no content changes vs {BASE_BRANCH} — nothing to publish")
        return
    n = len(staged.splitlines())
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    msg = (f"gui: publish content edits ({n} file{'s' if n != 1 else ''})\n\n"
           f"Serialized + rendered from the review GUI at {stamp}.\n\n"
           + "\n".join(f"- {f}" for f in staged.splitlines()))
    c = _git("commit", "-m", msg)
    if c.returncode != 0:
        state["ok"] = False
        out.append("✗ commit failed:\n" + (c.stderr or c.stdout).strip())
        return
    out.append(f"committed {n} file(s)")

    # 4. token gate: committed locally either way, but push/PR needs a token.
    token = _gh_token()
    if not token:
        out.append("⚠ committed locally, but no GH_TOKEN — can't push or open a "
                   "PR. Set SC_GH_TOKEN, or `./sc launch` with a host gh login.")
        return

    # 5. force-push: the branch is recreated from HEAD each publish (one commit
    #    ahead of main — the full current state), so it intentionally overwrites
    #    the prior rolling head. Only publish ever writes this branch, so --force
    #    is safe and force-with-lease's tracking-ref dance is unnecessary.
    url = _origin_https()
    if not url:
        state["ok"] = False
        out.append("✗ no 'origin' remote to push to.")
        return
    push_url = url.replace("https://", f"https://x-access-token:{token}@", 1)
    p = _git("push", "--force", push_url, f"{PUBLISH_BRANCH}:{PUBLISH_BRANCH}")
    if p.returncode != 0:
        state["ok"] = False
        out.append("✗ push failed:\n" + _redact((p.stderr or p.stdout).strip(), token))
        return
    state["pushed"] = True
    out.append(f"force-pushed {PUBLISH_BRANCH} → origin")

    # 6. upsert ONE PR — no merge; the open PR is the gate the FnB merges.
    env = {**os.environ, "GH_TOKEN": token}

    def gh(*args):
        return subprocess.run(["gh", *args], cwd=str(REPO_ROOT),
                              capture_output=True, text=True, env=env)

    pr_url = gh("pr", "view", PUBLISH_BRANCH, "--json", "url", "-q", ".url").stdout.strip()
    if not pr_url:
        cr = gh("pr", "create", "--base", BASE_BRANCH, "--head", PUBLISH_BRANCH,
                "--title", "GUI content edits",
                "--body", "Rolling PR for content edited via the Subfloor "
                "review GUI (roadmap, docs, flags, identity). Refreshed on each "
                "publish; merge to land on main.")
        if cr.returncode != 0:
            state["ok"] = False
            out.append("✗ PR create failed:\n" + _redact((cr.stderr or cr.stdout).strip(), token))
            return
        pr_url = cr.stdout.strip()
        out.append(f"opened PR: {pr_url}")
    else:
        out.append(f"updated PR: {pr_url}")
    state["pr_url"] = pr_url


def _land_on_base(out: list, state: dict) -> None:
    """Return to main and drop the ephemeral local branch — the pushed remote
    branch + its PR are what persist. If the commit was NOT pushed (no token /
    push failed), KEEP the local branch so its commit isn't lost; the live DB is
    still the source of truth and a later `snapshot` regenerates the same text."""
    now = _git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if now != BASE_BRANCH:
        # If a step raised after the snapshot but before the commit, the publish
        # branch is left dirty with regenerated content — discard it (the DB is
        # the source of truth) so the checkout can't fail and re-strand the tree.
        _restore_regenerable(out)
        co = _git("checkout", BASE_BRANCH)
        if co.returncode != 0:
            out.append(f"⚠ left on {now} — couldn't return to {BASE_BRANCH}:\n"
                       f"{co.stderr.strip()}")
            return
    local_exists = _git("rev-parse", "--verify", "--quiet",
                        f"refs/heads/{PUBLISH_BRANCH}").returncode == 0
    if local_exists and state["pushed"]:
        _git("branch", "-D", PUBLISH_BRANCH)
        out.append(f"↩ back on {BASE_BRANCH}; local {PUBLISH_BRANCH} cleaned up")
    elif local_exists:
        out.append(f"↩ back on {BASE_BRANCH}; kept local {PUBLISH_BRANCH} "
                   "(unpushed commit preserved)")
    else:
        out.append(f"↩ back on {BASE_BRANCH}")


# ── HTTP ──────────────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    server_version = "super-coder/1.0"

    def _send(self, code, payload, ctype="application/json", headers=None):
        # Bytes pass through untouched. Vendored assets are not all text — a
        # str-only sender would force the allowlist to exclude fonts and
        # images, which is a trap for the next person to vendor one.
        if isinstance(payload, (bytes, bytearray)):
            body = bytes(payload)
        else:
            body = (json.dumps(payload, default=_json_default)
                    if ctype.startswith("application/json")
                    else payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        # HEAD is the identical response minus the body, Content-Length
        # included (RFC 9110 9.3.2) — so the answer to "is this served?" is
        # generated from the same code that serves it and cannot drift.
        if self.command != "HEAD":
            self.wfile.write(body)

    def _redirect(self, location: str):
        self.send_response(302)
        self.send_header("Location", location)
        self.end_headers()

    def _not_modified(self, headers: dict):
        """304: the validators and cache directives, no body (RFC 9110 15.4.5)."""
        self.send_response(304)
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()

    def _if_none_match(self, etag: str) -> bool:
        """Does the client already hold this exact representation?

        Weak comparison, as RFC 9110 13.1.2 requires for If-None-Match: the
        `W/` prefix never affects the match, and the header carries a LIST —
        matching only a whole-header equality would 200 every browser that
        sends more than one tag.
        """
        raw = self.headers.get("If-None-Match", "")
        if not raw:
            return False
        candidates = [c.strip() for c in raw.split(",")]
        if "*" in candidates:
            return True
        return any(c.removeprefix("W/") == etag for c in candidates)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            return {}

    def log_message(self, *a):  # quiet
        pass

    def _fail(self, exc: Exception):
        """Unhandled handler error. The do_* methods swallow everything so one
        bad request can't kill the server thread — but a silent `400 {error:
        str(exc)}` hid genuine SERVER bugs behind a client-error status with no
        trace (a SELECT omitting a column read by key surfaced only as
        `{"error": "'feature_id'"}`, no stack, status 400). Log the full
        traceback to stderr and return 500 so it reads as a server fault."""
        # Write contention on the shared engine DB is not a fault of either
        # side — it's a retryable condition (#331: concurrent shell load
        # exhausts busy_timeout and SQLite raises 'database is locked').
        # Nothing was committed (the con rolls back on close), so tell the
        # client to retry instead of leaking the raw sqlite error as a 500.
        if isinstance(exc, db_driver.OperationalError) and (
                "locked" in str(exc) or "busy" in str(exc)):
            log_event("busy", ok=False, path=getattr(self, "path", "?"),
                      detail=[str(exc)])
            return self._send(503, {"error": "engine DB busy — retry",
                                    "retry_after": 2},
                              headers={"Retry-After": "2"})
        traceback.print_exc()
        # Also land it in the rolling log so a failed request is visible after the
        # fact, not only in stderr that may have scrolled away / not been captured.
        log_event("error", ok=False, path=getattr(self, "path", "?"),
                  detail=traceback.format_exc().strip().splitlines()[-15:])
        return self._send(500, {"error": str(exc)})

    # -- Bearer auth helpers --

    def _bearer_token(self) -> str:
        """Extract the raw Bearer token from the Authorization header, or ''."""
        authz = self.headers.get("Authorization", "")
        if authz[:7].lower() == "bearer ":
            return authz[7:].strip()
        return ""

    def _resolve_shell(self) -> tuple:
        """Resolve a Bearer token to a shell_id.

        Returns (shell_id, bad) where:
          bad=False, shell_id=None  — no token presented
          bad=True,  shell_id=None  — token presented but matched no shell → 401
          bad=False, shell_id=int   — valid token, shell resolved
        """
        token = self._bearer_token()
        if not token:
            return None, False
        con = db()
        try:
            row = con.execute(
                "SELECT shell_id FROM shells "
                "WHERE api_key=? AND COALESCE(is_deleted,0)=0",
                (token,)).fetchone()
        finally:
            con.close()
        if row is None:
            return None, True
        return row[0], False

    def _require_shell_auth(self):
        """Enforce Bearer auth — call at the top of any token-scoped route.

        Returns shell_id (int) on success. On failure, sends the 401 response
        and returns None — the caller must return immediately without further
        processing."""
        shell_id, bad = self._resolve_shell()
        if bad:
            self._send(401, {"error": "invalid or unknown token"})
            return None
        if shell_id is None:
            self._send(401, {"error": "Authorization: Bearer <token> required"})
            return None
        return shell_id

    def _require_browser_operator(self, con, what: str = "the Sprint board",
                                  confusion: str | None = None):
        """Accept the loopback browser operator and reject shell credentials.

        ``confusion`` names, ahead of the refusal, what a shell credential
        here would get wrong (Feature #91 E6)."""
        token = self._bearer_token()
        if token:
            shell = con.execute(
                "SELECT 1 FROM shells WHERE api_key=? AND COALESCE(is_deleted,0)=0",
                (token,),
            ).fetchone()
            if shell is None:
                self._send(401, {"error": {
                    "code": "unauthorized",
                    "message": "invalid browser authorization",
                    "details": {},
                }})
            else:
                self._send(403, {"error": {
                    "code": "fnb_operator_required",
                    "message": (f"{confusion}: " if confusion else "")
                    + f"{what} is owned by the browser FnB operator",
                    "details": {},
                }})
            return False
        # No Authorization header proves nothing (Feature #94): the operator
        # is the user a verified session cookie belongs to. `dispatch_http`
        # has already refused a request without one; this is the same check,
        # held where the route is, for a caller that did not come that way.
        operator = browser_gate.operator_session(
            self.headers,
            lambda user_id: con.execute(
                "SELECT 1 FROM users WHERE user_id=? AND is_active=1",
                (user_id,),
            ).fetchone() is not None,
        )
        if operator is None:
            self._send(401, browser_gate.sign_in_required_payload(),
                       headers={"Cache-Control": "no-store"})
            return False
        return True

    # The Harness cards' compaction routes (Feature #95, spec #275): operator
    # only, like the conversion Re-verify beside them. A refused setting is
    # answered with its code and field and writes nothing.
    def _harness_compaction(self, con, path: str, put: bool = False):
        if not self._require_browser_operator(con, "harness settings"):
            return None
        if put and not self._require_browser_mutation_origin(
                "harness settings changes"):
            return None
        try:
            if path == "/api/harnesses/compaction":
                return self._send(200, compaction_cards.cards(con))
            harness = unquote(path.strip("/").split("/")[2])
            if put:
                session = browser_gate.operator_session(
                    self.headers, lambda _user_id: True)
                saved = compaction_settings.save(
                    con, harness, self._body(),
                    user_id=session["user_id"] if session else None)
                return self._send(200, compaction_cards.card(con, saved))
            raw = parse_qs(urlparse(self.path).query).get("days", ["7"])[0]
            days = int(raw) if raw.isdigit() else 0
            return self._send(200, compaction_cards.card_data(con, harness, days))
        except compaction_settings.SettingsError as exc:
            return self._send(
                COMPACTION_REFUSAL_STATUS.get(exc.code, 400),
                {"error": {"code": exc.code, "message": exc.message,
                           "details": {"field": exc.field} if exc.field else {}}})

    def _sprint_board_error(self, exc: Exception):
        if isinstance(exc, sprint_board.ProjectionError):
            return self._send(exc.status, {"error": {
                "code": exc.code,
                "message": exc.message,
                "details": exc.details,
            }})
        return self._fail(exc)

    def _require_browser_mutation_origin(
            self, what: str = "Sprint lifecycle actions") -> bool:
        origin = self.headers.get("Origin")
        host = self.headers.get("Host") or ""
        if origin:
            parsed = urlparse(origin)
            if (
                parsed.scheme not in {"http", "https"}
                or parsed.netloc != host
                or parsed.path
                or parsed.params
                or parsed.query
                or parsed.fragment
            ):
                self._send(403, {"error": {
                    "code": "same_origin_required",
                    "message": f"{what} require the browser origin",
                    "details": {},
                }})
                return False
        if self.headers.get("Sec-Fetch-Site") not in {None, "same-origin", "none"}:
            self._send(403, {"error": {
                "code": "same_origin_required",
                "message": f"{what} require the browser origin",
                "details": {},
            }})
            return False
        return True

    def _sprint_board_mutation_error(self, exc: Exception):
        if isinstance(exc, sprint_domain.SprintAuthorityError):
            status, code = 403, "forbidden"
            details = {}
        elif isinstance(exc, sprint_domain.SprintConflictError):
            status, code = 409, "lifecycle_conflict"
            details = exc.details
        elif isinstance(
            exc, (sprint_domain.SprintStateError, sprint_domain.SprintInvariantError)
        ):
            status, code = 409, "lifecycle_conflict"
            details = {}
        elif isinstance(exc, KeyError):
            status, code = 404, "sprint_not_found"
            details = {}
        else:
            return self._fail(exc)
        return self._send(status, {"error": {
            "code": code,
            "message": str(exc).strip("'"),
            "details": details,
        }})

    # -- /sprint/* token-scoped collaboration endpoints --

    @staticmethod
    def _sprint_integer(body: dict, name: str) -> int:
        value = body.get(name)
        if isinstance(value, bool):
            raise ValueError(f"{name} must be a positive integer")
        try:
            value = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name} must be a positive integer") from exc
        if value <= 0:
            raise ValueError(f"{name} must be a positive integer")
        return value

    @staticmethod
    def _sprint_nonnegative_integer(body: dict, name: str) -> int:
        value = body.get(name)
        if isinstance(value, bool):
            raise ValueError(f"{name} must be a non-negative integer")
        try:
            value = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name} must be a non-negative integer") from exc
        if value < 0:
            raise ValueError(f"{name} must be a non-negative integer")
        return value

    @staticmethod
    def _sprint_optional_text(body: dict, name: str) -> str | None:
        value = body.get(name)
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError(f"{name} must be a string")
        return value

    @classmethod
    def _sprint_integer_list(cls, body: dict, name: str) -> list[int]:
        values = body.get(name)
        if not isinstance(values, list) or not values:
            raise ValueError(f"{name} must be a non-empty array")
        return list(
            dict.fromkeys(
                cls._sprint_integer({name: item}, name) for item in values
            )
        )

    @classmethod
    def _sprint_optional_integer_list(cls, body: dict, name: str) -> list[int]:
        values = body.get(name, [])
        if not isinstance(values, list):
            raise ValueError(f"{name} must be an array")
        return list(
            dict.fromkeys(
                cls._sprint_integer({name: item}, name) for item in values
            )
        )

    def _sprint_error(self, exc: Exception):
        if isinstance(exc, sprint_cleanup.SprintCleanupRequestError):
            return self._send(
                exc.status,
                {
                    "error": exc.detail,
                    "details": {"code": exc.code, **exc.context},
                },
            )
        if isinstance(exc, sprint_domain.BoundRevisionUnavailable):
            return self._send(409, {"error": str(exc), "details": exc.details})
        if isinstance(exc, sprint_domain.SprintAuthorityError):
            return self._send(403, {"error": str(exc)})
        if isinstance(exc, sprint_domain.SprintConflictError):
            return self._send(
                409,
                {"error": str(exc), "details": exc.details},
            )
        if isinstance(exc, sprint_domain.SprintPreflightError):
            body = {"error": str(exc)}
            if exc.code:
                body["details"] = {"code": exc.code, **exc.details}
            return self._send(422, body)
        if isinstance(exc, sprint_domain.SprintInvariantError):
            return self._send(409, {"error": str(exc)})
        if isinstance(exc, KeyError):
            return self._send(404, {"error": str(exc).strip("'")})
        if isinstance(exc, (ValueError, TypeError)):
            return self._send(400, {"error": str(exc)})
        return self._fail(exc)

    @staticmethod
    def _require_sprint_participant_or_admin(
        con, sprint_id: int, shell_id: int
    ) -> None:
        if con.execute(
            "SELECT 1 FROM sprints WHERE sprint_id=?", (sprint_id,)
        ).fetchone() is None:
            raise KeyError(f"unknown Sprint: {sprint_id}")
        row = con.execute(
            "SELECT s.flavor,EXISTS(SELECT 1 FROM sprint_participants p "
            "WHERE p.sprint_id=? AND p.shell_id=?) AS participates "
            "FROM shells s WHERE s.shell_id=?",
            (sprint_id, shell_id, shell_id),
        ).fetchone()
        if row is None or (not row["participates"] and row["flavor"] != "admin"):
            raise sprint_domain.SprintAuthorityError(
                "only a Sprint participant or FnB may read the Sprint board"
            )

    @staticmethod
    def _require_sprint_planner(con, sprint_id: int, shell_id: int) -> None:
        sprint = con.execute(
            "SELECT originating_planner_shell_id FROM sprints WHERE sprint_id=?",
            (sprint_id,),
        ).fetchone()
        if sprint is None:
            raise KeyError(f"unknown Sprint: {sprint_id}")
        if int(sprint["originating_planner_shell_id"]) != shell_id:
            raise sprint_domain.SprintAuthorityError(
                "only the owning Planner may trigger Sprint dispatch or monitoring"
            )

    @staticmethod
    def _sprint_planner_proxy(con, sprint_id: int, shell_id: int) -> int:
        row = con.execute(
            "SELECT sp.originating_planner_shell_id,caller.flavor "
            "FROM sprints sp JOIN shells caller ON caller.shell_id=? "
            "WHERE sp.sprint_id=?",
            (shell_id, sprint_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown Sprint: {sprint_id}")
        planner_shell_id = int(row["originating_planner_shell_id"])
        if shell_id != planner_shell_id and row["flavor"] != "admin":
            raise sprint_domain.SprintAuthorityError(
                "only the owning Planner or FnB may change the Sprint plan"
            )
        return planner_shell_id

    @staticmethod
    def _sprint_actor(
        con, sprint_id: int, shell_id: int
    ) -> sprint_domain.LifecycleActor:
        row = con.execute(
            "SELECT caller.flavor,sp.originating_planner_shell_id,"
            "EXISTS(SELECT 1 FROM sprint_participants p "
            "WHERE p.sprint_id=sp.sprint_id "
            "AND p.shell_id=caller.shell_id) participates "
            "FROM sprints sp JOIN shells caller ON caller.shell_id=? "
            "WHERE sp.sprint_id=?",
            (shell_id, sprint_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown Sprint: {sprint_id}")
        if row["flavor"] == "admin":
            return sprint_domain.LifecycleActor("fnb", shell_id)
        if int(row["originating_planner_shell_id"]) == shell_id:
            return sprint_domain.LifecycleActor("planner", shell_id)
        if row["participates"]:
            return sprint_domain.LifecycleActor("participant", shell_id)
        raise sprint_domain.SprintAuthorityError(
            "only a Sprint participant or FnB may change lifecycle"
        )

    def _declare_sprint(self, con, shell_id: int, body: dict) -> int:
        feature_id = self._sprint_integer(body, "feature_id")
        document_ids = self._sprint_optional_integer_list(body, "spec_document_ids")
        approval_ids = self._sprint_optional_integer_list(body, "spec_approval_ids")
        if not document_ids and not approval_ids:
            raise ValueError(
                "at least one spec_document_ids or spec_approval_ids selector is required"
            )
        participants = body.get("participants")
        if not isinstance(participants, list) or not participants:
            raise ValueError("participants must be a non-empty array")
        if body.get("merge_grant_enabled") is not True:
            raise sprint_domain.SprintInvariantError(
                "declaration requires an explicit Sprint merge grant"
            )

        caller = con.execute(
            "SELECT flavor FROM shells WHERE shell_id=? AND COALESCE(is_deleted,0)=0",
            (shell_id,),
        ).fetchone()
        requested_planner = body.get("planner_shell_id")
        planner_shell_id = (
            shell_id
            if requested_planner is None
            else self._sprint_integer(body, "planner_shell_id")
        )
        if caller is None or (
            caller["flavor"] != "admin"
            and (caller["flavor"] != "planner" or planner_shell_id != shell_id)
        ):
            raise sprint_domain.SprintAuthorityError(
                "only the originating Planner or FnB may declare a Sprint"
            )
        planner = con.execute(
            "SELECT 1 FROM shells WHERE shell_id=? AND flavor='planner' "
            "AND COALESCE(is_deleted,0)=0",
            (planner_shell_id,),
        ).fetchone()
        if planner is None:
            raise sprint_domain.SprintInvariantError(
                "originating Planner must be an active Planner shell"
            )

        normalized: list[dict] = []
        seen_shells: set[int] = set()
        for participant in participants:
            if not isinstance(participant, dict):
                raise ValueError("each participant must be an object")
            participant_shell_id = self._sprint_integer(
                participant, "shell_id"
            )
            role = participant.get("role")
            raw_harness = participant.get("harness")
            if role not in {"planner", "developer", "reviewer"}:
                raise ValueError(
                    "participant role must be planner, developer, or reviewer"
                )
            if not isinstance(raw_harness, str) or not raw_harness.strip():
                raise ValueError("participant harness is required")
            try:
                harness = route_bindings.normalize_harness(raw_harness)
            except route_bindings.RouteResolutionError as exc:
                raise sprint_domain.SprintPreflightError(
                    exc.message, code=exc.code, details=exc.details
                ) from exc
            model = participant.get("model")
            if model is not None and (
                not isinstance(model, str) or not model or model != model.strip()
            ):
                raise ValueError(
                    "participant model must be an exact non-empty selector"
                )
            effort = participant.get("effort")
            if effort is not None:
                if not isinstance(effort, str) or not effort.strip():
                    raise ValueError(
                        "participant effort must be non-empty when supplied"
                    )
                effort = effort.strip().lower()
            if effort is not None and (model is None or harness == "vibe"):
                raise sprint_domain.SprintPreflightError(
                    "Thinking control is unavailable for this route",
                    code="unsupported_thinking_level",
                    details={
                        "harness": harness,
                        "model": model,
                        "requested_effort": effort,
                    },
                )
            if participant_shell_id in seen_shells:
                raise ValueError("participant shells must be unique")
            seen_shells.add(participant_shell_id)
            normalized.append(
                {
                    "shell_id": participant_shell_id,
                    "role": role,
                    "harness": harness,
                    "model": model,
                    "effort": effort,
                    "route": participant.get("route"),
                }
            )
        if not any(
            item["shell_id"] == planner_shell_id and item["role"] == "planner"
            for item in normalized
        ):
            raise sprint_domain.SprintInvariantError(
                "originating Planner must be a Planner participant"
            )

        with db_driver.write_transaction(con, "sprint.declare"):
            if con.execute(
                "SELECT 1 FROM roadmap WHERE feature_id=?", (feature_id,)
            ).fetchone() is None:
                raise KeyError(f"unknown feature: {feature_id}")
            selected_specs: dict[int, dict] = {}
            for document_id in document_ids:
                document = con.execute(
                    "SELECT document_id,feature_id,kind,body FROM documents "
                    "WHERE document_id=?",
                    (document_id,),
                ).fetchone()
                if document is None:
                    raise KeyError(f"unknown Sprint spec document: {document_id}")
                selected_specs[document_id] = {
                    "document": document,
                    "approval_id": None,
                }
            approval_documents: set[int] = set()
            for approval_id in approval_ids:
                approval = con.execute(
                    "SELECT a.document_id,d.feature_id,d.kind,d.body "
                    "FROM sprint_spec_approvals a "
                    "JOIN documents d ON d.document_id=a.document_id "
                    "WHERE a.approval_id=?",
                    (approval_id,),
                ).fetchone()
                if approval is None:
                    raise KeyError(f"unknown Sprint spec approval: {approval_id}")
                approval_document_id = int(approval["document_id"])
                if approval_document_id in approval_documents:
                    raise ValueError(
                        "multiple spec approvals select the same document; use spec_document_ids"
                    )
                approval_documents.add(approval_document_id)
                selected_specs[approval_document_id] = {
                    "document": approval,
                    "approval_id": approval_id,
                }
            for selected in selected_specs.values():
                document = selected["document"]
                if (
                    document["kind"] != "spec"
                    or document["feature_id"] is None
                    or int(document["feature_id"]) != feature_id
                    or not isinstance(document["body"], str)
                    or not document["body"].strip()
                ):
                    raise sprint_domain.SprintInvariantError(
                        "declaration requires non-empty spec documents for its feature"
                    )
            active_shells = {
                int(row["shell_id"]): str(row["flavor"])
                for row in con.execute(
                    "SELECT shell_id,flavor FROM shells "
                    "WHERE COALESCE(is_deleted,0)=0"
                )
            }
            if not seen_shells.issubset(active_shells.keys()):
                raise sprint_domain.SprintInvariantError(
                    "Sprint participants must be active shells"
                )
            expected_flavors = {
                "planner": "planner",
                "developer": "dev",
                "reviewer": "reviewer",
            }
            if any(
                active_shells[item["shell_id"]] != expected_flavors[item["role"]]
                for item in normalized
            ):
                raise sprint_domain.SprintInvariantError(
                    "Sprint participant roles must match their shell flavors"
                )
            sprint_id = int(
                con.execute(
                    "INSERT INTO sprints "
                    "(feature_id,originating_planner_shell_id,merge_grant_enabled) "
                    "VALUES (?,?,1)",
                    (feature_id, planner_shell_id),
                ).lastrowid
            )
            con.executemany(
                "INSERT INTO sprint_specs "
                "(sprint_id,document_id,bound_revision_sha256,approval_id,"
                "bound_revision_body,bound_revision_legacy) VALUES (?,?,?,?,?,0)",
                (
                    (
                        sprint_id,
                        document_id,
                        hashlib.sha256(selected["document"]["body"].encode()).hexdigest(),
                        selected["approval_id"],
                        selected["document"]["body"],
                    )
                    for document_id, selected in selected_specs.items()
                ),
            )
            con.execute(
                "INSERT INTO sprint_spec_revision_history "
                "(sprint_id,document_id,generation,bound_revision_sha256,"
                "bound_revision_body,bound_revision_legacy,approval_id,"
                "actor_kind,actor_shell_id,reason,created_at) "
                "SELECT sprint_id,document_id,1,bound_revision_sha256,"
                "bound_revision_body,bound_revision_legacy,approval_id,?,?,"
                "'binding declared',included_at FROM sprint_specs "
                "WHERE sprint_id=?",
                (
                    "fnb" if caller["flavor"] == "admin" else "planner",
                    shell_id,
                    sprint_id,
                ),
            )
            con.executemany(
                "INSERT INTO sprint_participants "
                "(sprint_id,shell_id,role,harness,model,effort,route) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    (
                        sprint_id,
                        item["shell_id"],
                        item["role"],
                        item["harness"],
                        item["model"],
                        item["effort"],
                        item["route"],
                    )
                    for item in normalized
                ),
            )
            con.execute(
                "INSERT INTO sprint_events "
                "(sprint_id,event_type,actor_kind,actor_shell_id,payload) "
                "VALUES (?,'sprint.declared',?,?,?)",
                (
                    sprint_id,
                    "fnb" if caller["flavor"] == "admin" else "planner",
                    shell_id,
                    json.dumps(
                        {
                            "feature_id": feature_id,
                            "spec_document_ids": list(selected_specs),
                            **(
                                {"spec_approval_ids": approval_ids}
                                if approval_ids
                                else {}
                            ),
                            "participant_shell_ids": sorted(seen_shells),
                        },
                        sort_keys=True,
                    ),
                ),
            )
        return sprint_id

    def _sprint_get(self, path: str):
        shell_id = self._require_shell_auth()
        if shell_id is None:
            return
        parts = path.strip("/").split("/")
        con = db()
        try:
            if len(parts) == 5 and parts[2] == "spec-revisions":
                result = sprint_domain.SprintSpecRevisionStore(con).read(
                    int(parts[3]), int(parts[4]), caller_shell_id=shell_id
                )
                return self._send(200, result)
            if path == "/_sc/sprint/watcher-state":
                values = parse_qs(urlparse(self.path).query).get("sprint_id", [])
                if len(values) != 1:
                    raise ValueError("sprint_id query parameter is required once")
                try:
                    sprint_id = int(values[0])
                except ValueError as exc:
                    raise ValueError("sprint_id must be a positive integer") from exc
                state = sprint_pr_watcher.WatcherStateStore(con).for_sprint(sprint_id)
                return self._send(200, state)
            if len(parts) == 4 and parts[2] == "cleanup-runs":
                try:
                    sprint_id = int(parts[3])
                except ValueError as exc:
                    raise ValueError("Sprint id must be a positive integer") from exc
                if sprint_id <= 0:
                    raise ValueError("Sprint id must be a positive integer")
                return self._send(
                    200,
                    sprint_cleanup.SprintCleanupRecoveryStore(con).status(
                        sprint_id, shell_id
                    ),
                )
            if len(parts) != 4:
                return self._send(404, {"error": "not found"})
            if parts[2] == "approvals":
                approvals = sprint_domain.SprintSpecApprovalStore(
                    con
                ).for_document(int(parts[3]))
                return self._send(200, {"approvals": approvals})
            sprint_id = int(parts[2])
            if parts[3] == "inbox":
                messages = sprint_message_delivery.SprintMessageStore(con).inbox(
                    sprint_id, shell_id
                )
                return self._send(
                    200,
                    {"sprint_id": sprint_id, "messages": [dict(row) for row in messages]},
                )
            if parts[3] == "board":
                # Read-only projection of the whole Sprint (lifecycle,
                # participants + current routes, work units, dependencies,
                # PRs) for its own participants; the FnB browser board reads
                # the same projection over /api/sprints/<id>.
                self._require_sprint_participant_or_admin(con, sprint_id, shell_id)
                return self._send(
                    200, sprint_board.SprintBoardProjection(con).board(sprint_id)
                )
            store = sprint_close.SprintCloseStore(con)
            if parts[3] == "report":
                query = parse_qs(urlparse(self.path).query)
                limit = int(
                    query.get(
                        "limit", [str(sprint_close.DEFAULT_SECTION_LIMIT)]
                    )[0]
                )
                packet = store.compile_evidence_packet(
                    sprint_id, shell_id, section_limit=limit
                )
                return self._send(200, {"evidence_packet": packet})
            if parts[3] == "timeline":
                return self._send(200, store.timeline(sprint_id, shell_id))
            return self._send(404, {"error": "not found"})
        except Exception as exc:
            return self._sprint_error(exc)
        finally:
            con.close()

    def _sprint_post(self, path: str, body: dict):
        shell_id = self._require_shell_auth()
        if shell_id is None:
            return
        con = db()
        try:
            if path == "/_sc/sprint/qaqc":
                receipt = sprint_domain.SprintSpecApprovalStore(con).record(
                    self._sprint_integer(body, "document_id"),
                    shell_id,
                    verdict=body.get("verdict") or "",
                    findings_document_id=(
                        self._sprint_integer(body, "findings_document_id")
                        if body.get("findings_document_id") is not None
                        else None
                    ),
                )
                return self._send(201 if receipt.created else 200, {
                    "approval_id": receipt.approval_id,
                    "revision_sha256": receipt.revision_sha256,
                    "verdict": receipt.verdict,
                    "created": receipt.created,
                })
            if path == "/_sc/sprint/declare":
                sprint_id = self._declare_sprint(con, shell_id, body)
                return self._send(201, {"sprint_id": sprint_id})
            sprint_id = self._sprint_integer(body, "sprint_id")
            if path == "/_sc/sprint/cleanup-runs":
                adopt_legacy = body.get("adopt_legacy", False)
                if not isinstance(adopt_legacy, bool):
                    raise ValueError("adopt_legacy must be a boolean")
                receipt = sprint_cleanup.SprintCleanupRecoveryStore(con).recover(
                    sprint_id,
                    shell_id,
                    idempotency_key=body.get("idempotency_key") or "",
                    adopt_legacy=adopt_legacy,
                )
                return self._send(201 if receipt.created else 200, {
                    "cleanup_request_id": receipt.request_id,
                    "created": receipt.created,
                    "action": receipt.action,
                    "sprint_id": receipt.sprint_id,
                    "target_ids": list(receipt.target_ids),
                    "cleanup": sprint_cleanup.SprintCleanupRecoveryStore.projection_dict(
                        receipt.projection
                    ),
                })
            if path == "/_sc/sprint/plan-unit":
                planner_shell_id = self._sprint_planner_proxy(
                    con, sprint_id, shell_id
                )
                unit_id = sprint_domain.SprintWorkUnitStore(con).create(
                    sprint_id,
                    planner_shell_id,
                    assigned_shell_id=self._sprint_integer(
                        body, "assigned_shell_id"
                    ),
                    reviewer_shell_id=self._sprint_integer(
                        body, "reviewer_shell_id"
                    ),
                    title=body.get("title") or "",
                    expected_output=body.get("expected_output") or "",
                    task_ids=self._sprint_integer_list(body, "task_ids"),
                    planned_wave=int(body.get("planned_wave", 0)),
                    dependency_ids=(
                        self._sprint_integer_list(body, "dependency_ids")
                        if body.get("dependency_ids")
                        else ()
                    ),
                    output_kind=body.get("output_kind") or "code",
                )
                return self._send(201, {"work_unit_id": unit_id})
            if path == "/_sc/sprint/arm":
                planner_shell_id = self._sprint_planner_proxy(
                    con, sprint_id, shell_id
                )
                try:
                    wake_ids = sprint_domain.SprintLifecycleStore(con).arm(
                        sprint_id,
                        planner_shell_id,
                        conformance_reviewer_shell_id=self._sprint_integer(
                            body, "conformance_reviewer_shell_id"
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    if "idx_sprints_single_armed" not in str(exc):
                        raise
                    raise sprint_domain.SprintInvariantError(
                        "another Sprint is already armed"
                    ) from exc
                owner = con.execute(
                    "SELECT conformance_reviewer_shell_id,"
                    "conformance_owner_generation FROM sprints WHERE sprint_id=?",
                    (sprint_id,),
                ).fetchone()
                bindings = [
                    {
                        "participant_id": int(row["participant_id"]),
                        "control_state": str(row["control_state"]),
                        "route_revision": int(row["route_revision"]),
                        "binding_digest": str(row["binding_digest"]),
                        "harness_version": str(row["harness_version"]),
                        "harness_support_state": str(
                            row["harness_support_state"]
                        ),
                    }
                    for row in con.execute(
                        "SELECT participant.participant_id,binding.control_state,"
                        "binding.route_revision,binding.binding_digest,"
                        "binding.harness_version,binding.harness_support_state "
                        "FROM sprint_participants participant "
                        "JOIN sprint_participant_route_bindings binding "
                        "ON binding.binding_id=participant.active_route_binding_id "
                        "WHERE participant.sprint_id=? "
                        "ORDER BY participant.participant_id",
                        (sprint_id,),
                    )
                ]
                return self._send(200, {
                    "wake_ids": wake_ids,
                    "conformance_reviewer_shell_id": int(owner[0]),
                    "conformance_owner_generation": int(owner[1]),
                    "participant_bindings": bindings,
                })
            if path == "/_sc/sprint/rebind-spec":
                receipt = sprint_domain.SprintSpecRevisionStore(con).rebind(
                    sprint_id,
                    self._sprint_integer(body, "document_id"),
                    self._sprint_actor(con, sprint_id, shell_id),
                    expected_revision_sha256=(
                        self._sprint_optional_text(
                            body, "expected_revision_sha256"
                        )
                        or ""
                    ),
                    reason=self._sprint_optional_text(body, "reason") or "",
                )
                return self._send(200, {
                    "sprint_id": receipt.sprint_id,
                    "document_id": receipt.document_id,
                    "old_revision_sha256": receipt.old_revision_sha256,
                    "new_revision_sha256": receipt.new_revision_sha256,
                    "revision_id": receipt.revision_id,
                    "generation": receipt.generation,
                    "changed": receipt.changed,
                })
            if path == "/_sc/sprint/replan-unit":
                planner_shell_id = self._sprint_planner_proxy(
                    con, sprint_id, shell_id
                )
                changed = sprint_domain.SprintWorkUnitStore(con).replan(
                    sprint_id,
                    self._sprint_integer(body, "work_unit_id"),
                    planner_shell_id,
                    assigned_shell_id=(
                        self._sprint_integer(body, "assigned_shell_id")
                        if body.get("assigned_shell_id") is not None
                        else None
                    ),
                    reviewer_shell_id=(
                        self._sprint_integer(body, "reviewer_shell_id")
                        if body.get("reviewer_shell_id") is not None
                        else None
                    ),
                    title=self._sprint_optional_text(body, "title"),
                    expected_output=self._sprint_optional_text(
                        body, "expected_output"
                    ),
                    task_ids=(
                        self._sprint_integer_list(body, "task_ids")
                        if "task_ids" in body
                        else None
                    ),
                    planned_wave=(
                        self._sprint_nonnegative_integer(body, "planned_wave")
                        if body.get("planned_wave") is not None
                        else None
                    ),
                    dependency_ids=(
                        self._sprint_optional_integer_list(body, "dependency_ids")
                        if "dependency_ids" in body
                        else None
                    ),
                    output_kind=self._sprint_optional_text(body, "output_kind"),
                )
                return self._send(200, {"changed": changed})
            if path == "/_sc/sprint/recall-unit":
                planner_shell_id = self._sprint_planner_proxy(
                    con, sprint_id, shell_id
                )
                changed = sprint_domain.SprintWorkUnitStore(con).recall(
                    sprint_id,
                    self._sprint_integer(body, "work_unit_id"),
                    planner_shell_id,
                    reason=self._sprint_optional_text(body, "reason") or "",
                )
                return self._send(200, {"changed": changed})
            if path == "/_sc/sprint/reroute-participant":
                planner_shell_id = self._sprint_planner_proxy(
                    con, sprint_id, shell_id
                )
                receipt = sprint_domain.SprintParticipantStore(con).reroute(
                    sprint_id,
                    planner_shell_id,
                    participant_shell_id=self._sprint_integer(
                        body, "participant_shell_id"
                    ),
                    harness=self._sprint_optional_text(body, "harness") or "",
                    model=self._sprint_optional_text(body, "model"),
                    effort=self._sprint_optional_text(body, "effort"),
                    route=self._sprint_optional_text(body, "route"),
                )
                return self._send(200, {
                    "changed": receipt.changed,
                    "binding_status": receipt.binding_status,
                    "control_state": receipt.control_state,
                    "route_revision": receipt.route_revision,
                    "binding_digest": receipt.binding_digest,
                    "harness_version": receipt.harness_version,
                    "harness_support_state": receipt.harness_support_state,
                })
            if path == "/_sc/sprint/complete-unit":
                completion_receipt = sprint_domain.SprintWorkUnitStore(
                    con
                ).complete(
                    sprint_id,
                    self._sprint_integer(body, "work_unit_id"),
                    shell_id,
                    result=body.get("result") or "",
                )
                return self._send(200, {
                    "sprint_id": completion_receipt.sprint_id,
                    "work_unit_id": completion_receipt.work_unit_id,
                    "disposition": completion_receipt.disposition,
                    "completed_at": completion_receipt.completed_at,
                    "output_kind": completion_receipt.output_kind,
                    "stored_result_length": completion_receipt.stored_result_length,
                    "stored_result_sha256": completion_receipt.stored_result_sha256,
                    "changed": completion_receipt.changed,
                    "idempotent": completion_receipt.idempotent,
                    "wake_ids": list(completion_receipt.wake_ids),
                    "created_wake_ids": list(completion_receipt.created_wake_ids),
                    "reused_wake_ids": list(completion_receipt.reused_wake_ids),
                })
            if path == "/_sc/sprint/cancel-unit":
                planner_shell_id = self._sprint_planner_proxy(
                    con, sprint_id, shell_id
                )
                changed = sprint_domain.SprintWorkUnitStore(con).cancel(
                    sprint_id,
                    self._sprint_integer(body, "work_unit_id"),
                    planner_shell_id,
                    reason=body.get("reason") or "",
                )
                return self._send(200, {"changed": changed})
            if path == "/_sc/sprint/resolve-unit":
                planner_shell_id = self._sprint_planner_proxy(
                    con, sprint_id, shell_id
                )
                changed = sprint_domain.SprintWorkUnitStore(con).resolve(
                    sprint_id,
                    self._sprint_integer(body, "work_unit_id"),
                    planner_shell_id,
                    target=self._sprint_optional_text(body, "target") or "",
                    reason=self._sprint_optional_text(body, "reason") or "",
                )
                return self._send(200, {"changed": changed})
            if path == "/_sc/sprint/inbox-read":
                message_id = self._sprint_integer(body, "message_id")
                disposition = sprint_message_delivery.SprintMessageStore(
                    con
                ).mark_read(
                    message_id,
                    shell_id,
                    sprint_id=sprint_id,
                )
                return self._send(
                    200,
                    {
                        "message_id": message_id,
                        "read": True,
                        "disposition": disposition,
                    },
                )
            if path == "/_sc/sprint/inbox-decline":
                message_id = sprint_message_delivery.SprintMessageStore(con).decline(
                    self._sprint_integer(body, "message_id"),
                    shell_id,
                    body.get("reason") or "",
                    sprint_id=sprint_id,
                )
                return self._send(200, {"result_message_id": message_id})
            if path == "/_sc/sprint/send":
                receipt = sprint_message_delivery.SprintMessageStore(con).relay(
                    sprint_id,
                    from_shell_id=shell_id,
                    to_shortname=body.get("to") or "",
                    body=body.get("body") or "",
                    idempotency_key=body.get("idempotency_key") or "",
                    intent=body.get("intent", "information"),
                    requires_reply=body.get("requires_reply", False),
                    work_unit_id=(
                        self._sprint_integer(body, "work_unit_id")
                        if body.get("work_unit_id") is not None
                        else None
                    ),
                    sprint_level=body.get("sprint_level", False),
                    reply_to_message_id=(
                        self._sprint_integer(body, "reply_to_message_id")
                        if body.get("reply_to_message_id") is not None
                        else None
                    ),
                )
                return self._send(201 if receipt.message_created else 200, {
                    "message_id": receipt.message_id,
                    "wake_id": receipt.wake_id,
                    "message_created": receipt.message_created,
                    "wake_state": receipt.wake_state,
                    "conversation_id": receipt.conversation_id,
                })
            if path == "/_sc/sprint/register-pr":
                receipt = sprint_pr_watcher.SprintPRWatcher(
                    con, repo_root=REPO_ROOT
                ).register(
                    sprint_id,
                    owner_shell_id=shell_id,
                    repository=body.get("repository") or "",
                    pr_number=self._sprint_integer(body, "pr_number"),
                    work_unit_ids=self._sprint_integer_list(
                        body, "work_unit_ids"
                    ),
                )
                return self._send(201 if receipt.created else 200, {
                    "registered_pr_id": receipt.registered_pr_id,
                    "created": receipt.created,
                })
            if path == "/_sc/sprint/reconcile-pr":
                receipt = sprint_pr_watcher.SprintPRWatcher(
                    con, repo_root=REPO_ROOT
                ).reconcile_aborted_registration(
                    sprint_id,
                    actor=self._sprint_actor(con, sprint_id, shell_id),
                    repository=body.get("repository") or "",
                    pr_number=self._sprint_integer(body, "pr_number"),
                    work_unit_id=self._sprint_integer(body, "work_unit_id"),
                    reason=body.get("reason") or "",
                )
                return self._send(200, {
                    "registered_pr_id": receipt.registered_pr_id,
                    "changed": receipt.changed,
                    "from_sprint_id": receipt.from_sprint_id,
                    "normalized_state": receipt.normalized_state,
                    "head_sha": receipt.head_sha,
                    "merge_sha": receipt.merge_sha,
                    "completed_work_unit_ids": list(
                        receipt.completed_work_unit_ids
                    ),
                })
            if path == "/_sc/sprint/pause":
                receipt = sprint_recovery.SprintRecoveryCoordinator(
                    con, repo_root=REPO_ROOT
                ).pause(
                    sprint_id,
                    self._sprint_actor(con, sprint_id, shell_id),
                    reason=body.get("reason") or "",
                )
                return self._send(200, {
                    "changed": receipt.changed,
                    "report_id": receipt.report_id,
                    "interrupt_run_ids": list(receipt.interrupt_run_ids),
                    "notification_conversation_ids": list(
                        receipt.notification_conversation_ids
                    ),
                })
            if path == "/_sc/sprint/resume":
                receipt = sprint_recovery.SprintRecoveryCoordinator(
                    con, repo_root=REPO_ROOT
                ).resume(
                    sprint_id,
                    self._sprint_actor(con, sprint_id, shell_id),
                    reason=body.get("reason"),
                    conformance_reviewer_shell_id=(
                        self._sprint_integer(body, "conformance_reviewer_shell_id")
                        if body.get("conformance_reviewer_shell_id") is not None
                        else None
                    ),
                )
                owner = con.execute(
                    "SELECT conformance_reviewer_shell_id,"
                    "conformance_owner_generation FROM sprints WHERE sprint_id=?",
                    (sprint_id,),
                ).fetchone()
                return self._send(200, {
                    "changed": receipt.changed,
                    "conformance_reviewer_shell_id": int(owner[0]),
                    "conformance_owner_generation": int(owner[1]),
                    "dispatched_wake_ids": list(receipt.dispatched_wake_ids),
                    "reentered_wake_ids": list(receipt.reentered_wake_ids),
                    "requeued_wake_ids": list(receipt.requeued_wake_ids),
                    "projected_work_unit_ids": list(
                        receipt.projected_work_unit_ids
                    ),
                    "resolved_review_message_ids": list(
                        receipt.resolved_review_message_ids
                    ),
                    "spec_drift_document_ids": list(
                        receipt.spec_drift_document_ids
                    ),
                    "anomalies": list(receipt.anomalies),
                })
            if path == "/_sc/sprint/complete":
                report_body = body.get("final_report")
                report_key = body.get("idempotency_key")
                if (report_body is None) != (report_key is None):
                    raise ValueError(
                        "final_report and idempotency_key must be provided together"
                    )
                receipt = sprint_close.SprintCloseStore(con).complete(
                    sprint_id,
                    shell_id,
                    reason=body.get("reason"),
                    terminal_outcome=body.get("terminal_outcome"),
                    final_report=report_body,
                    idempotency_key=report_key,
                )
                cleanup_projection = sprint_cleanup.SprintCleanupTargetStore(
                    con
                ).project(sprint_id)
                return self._send(200, {
                    "changed": receipt.changed,
                    "report_id": receipt.report_id,
                    "report_created": receipt.report_created,
                    "cleanup": sprint_cleanup.SprintCleanupRecoveryStore.projection_dict(
                        cleanup_projection
                    ),
                })
            if path == "/_sc/sprint/abort":
                receipt = sprint_recovery.SprintRecoveryCoordinator(
                    con, repo_root=REPO_ROOT
                ).abort(
                    sprint_id,
                    self._sprint_actor(con, sprint_id, shell_id),
                    reason=body.get("reason") or "",
                    terminal_outcome=body.get("terminal_outcome") or "aborted",
                )
                return self._send(200, {
                    "changed": receipt.changed,
                    "report_id": receipt.report_id,
                    "interrupt_run_ids": list(receipt.interrupt_run_ids),
                    "notification_conversation_ids": list(
                        receipt.notification_conversation_ids
                    ),
                })
            if path == "/_sc/sprint/review-request":
                receipt = sprint_review_loop.SprintReviewLoopStore(
                    con, repo_root=REPO_ROOT
                ).request_review(
                    sprint_id,
                    self._sprint_integer(body, "registered_pr_id"),
                    shell_id,
                    intent=body.get("intent"),
                    readiness=body.get("readiness"),
                    idempotency_key=body.get("idempotency_key") or "",
                )
                return self._send(201 if receipt.created else 200, {
                    "work_unit_id": receipt.work_unit_id,
                    "message_id": receipt.message_id,
                    "wake_id": receipt.wake_id,
                    "created": receipt.created,
                })
            if path == "/_sc/sprint/review-record":
                receipt = sprint_review_loop.SprintReviewLoopStore(
                    con, repo_root=REPO_ROOT
                ).record_review(
                    sprint_id,
                    self._sprint_integer(body, "registered_pr_id"),
                    shell_id,
                    verdict=body.get("verdict") or "",
                    body=body.get("body") or "",
                    idempotency_key=body.get("idempotency_key") or "",
                )
                return self._send(201 if receipt.created else 200, {
                    "work_unit_id": receipt.work_unit_id,
                    "conversation_id": receipt.conversation_id,
                    "message_id": receipt.message_id,
                    "wake_id": receipt.wake_id,
                    "disposition": receipt.disposition,
                    "created": receipt.created,
                    "sprint_paused": receipt.sprint_paused,
                })
            if path == "/_sc/sprint/merge-authorize":
                authorization = sprint_review_loop.SprintReviewLoopStore(
                    con, repo_root=REPO_ROOT
                ).authorize_merge(
                    sprint_id,
                    self._sprint_integer(body, "registered_pr_id"),
                    shell_id,
                )
                return self._send(200, {
                    "registered_pr_id": authorization.registered_pr_id,
                    "repository": authorization.repository,
                    "pr_number": authorization.pr_number,
                    "head_sha": authorization.head_sha,
                })
            if path == "/_sc/sprint/dispatch":
                self._require_sprint_planner(con, sprint_id, shell_id)
                released = sprint_domain.SprintWorkUnitStore(con).dispatch_ready(
                    sprint_id
                )
                return self._send(200, {"wake_ids": released})
            if path == "/_sc/sprint/monitor":
                self._require_sprint_planner(con, sprint_id, shell_id)
                return self._send(200, sprint_monitor_response(con, sprint_id))
            if path == "/_sc/sprint/conformance":
                receipt = sprint_close.SprintCloseStore(con).record_conformance(
                    sprint_id,
                    shell_id,
                    body=body.get("body") or "",
                    final_report=body.get("final_report") or "",
                    reason=body.get("reason") or "",
                    terminal_outcome=body.get("terminal_outcome") or "",
                    idempotency_key=body.get("idempotency_key") or "",
                )
                cleanup_projection = sprint_cleanup.SprintCleanupTargetStore(
                    con
                ).project(sprint_id)
                return self._send(201 if receipt.created else 200, {
                    "report_id": receipt.report_id,
                    "final_report_id": receipt.final_report_id,
                    "planner_message_id": receipt.planner_message_id,
                    "planner_wake_id": receipt.planner_wake_id,
                    "completed": receipt.completed,
                    "created": receipt.created,
                    "cleanup": sprint_cleanup.SprintCleanupRecoveryStore.projection_dict(
                        cleanup_projection
                    ),
                })
            return self._send(404, {"error": "not found"})
        except Exception as exc:
            return self._sprint_error(exc)
        finally:
            con.close()

    # -- authenticated shell CLI catalogue reads --

    def _shell_catalog_get(self, path: str):
        if self._require_shell_auth() is None:
            return
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query, keep_blank_values=True)
        con = db()
        try:
            if path == "/_sc/skills":
                if query:
                    return self._send(400, {"error": "skills takes no filters"})
                return self._send(200, get_cli_skills(con))
            if path == "/_sc/model-routes":
                unknown = set(query) - {"harness", "selector"}
                repeated = [name for name, values in query.items() if len(values) != 1]
                empty = [name for name, values in query.items() if not values[0]]
                if unknown or repeated or empty:
                    return self._send(400, {
                        "error": "model route filters must be one non-empty "
                                 "harness and/or selector",
                    })
                return self._send(200, get_model_routes(
                    con,
                    harness=(query.get("harness") or [None])[0],
                    selector=(query.get("selector") or [None])[0],
                ))
            return self._send(404, {"error": "not found"})
        except Exception as exc:
            return self._fail(exc)
        finally:
            con.close()

    def _browser_shell_post(self, body):
        sid = self._require_shell_auth()
        if sid is None:
            return
        if body.get('action') not in ('status', 'open'):
            return self._send(403, {'error': (
                f'{BROWSER_OWNERSHIP_CONFUSION}. Browser setup, lifecycle and arm '
                'are owned by the FnB; shells may use status and open.')})
        con = db()
        try:
            row = con.execute('SELECT shortname FROM shells WHERE shell_id=?', (sid,)).fetchone()
            if body.get('action') == 'open':
                if set(body) - {'action', 'harness', 'sandbox'}:
                    return self._send(400, {'error': 'Browser open accepts no configuration overrides'})
                granted = con.execute(
                    "SELECT 1 FROM resolved_shell_skills ss JOIN skills s USING(skill_id) "
                    "WHERE ss.shell_id=? AND s.name='drive_browser' AND s.is_deleted=0", (sid,)
                ).fetchone()
                if not granted:
                    return self._send(403, {'error': 'Browser open requires the drive_browser grant'})
                result = browser_mod.open_profile(harness=body.get('harness'), sandbox=bool(body.get('sandbox')))
            else:
                result = browser_mod.status(harness=body.get('harness'), sandbox=bool(body.get('sandbox')))
            config = browser_mod.read()
            if config and result.get('supported'):
                result['proxy_url'] = f"http://127.0.0.1:{config['proxy_port']}/mcp/{row['shortname'].upper()}"
                result['tab_group'] = f"Playwright · Subfloor {row['shortname'].upper()}"
                result['output_dir'] = str(browser_mod.private() / 'sessions')
            return self._send(200, result)
        except (ValueError, OSError) as exc:
            return self._send(503, {'state': 'failed', 'error': str(exc)})
        finally:
            con.close()

    # -- /_sc/search — token-scoped web search (doc #215) --

    def _search_post(self, body: dict):
        """A shell searches through the host: the stored key never leaves this
        process. Errors are {error: <secret-free message>, code} at the status
        web_search picked, so `sc search` prints them verbatim."""
        if self._require_shell_auth() is None:
            return
        max_results = body.get("max_results", web_search_mod.DEFAULT_MAX_RESULTS)
        depth = body.get("depth", "basic")
        try:
            out = web_search_mod.search(
                str(body.get("query") or ""),
                max_results=max_results, depth=depth)
        except ValueError as exc:
            return self._send(400, {"error": str(exc), "code": "bad_request"})
        except web_search_mod.WebSearchError as exc:
            return self._send(exc.status, {"error": exc.message, "code": exc.code})
        return self._send(200, out)

    def _context_get(self):
        """GET /_sc/context?task=<id>|work_unit=<id>[&worktree=&seat=&branch=]
        (doc #187): one read-only six-part projection of a task or Sprint work
        unit from existing relations. `--task` is the shared planning-read
        posture; `--work-unit` is the assigned Developer or an Admin (FnB
        recovery) shell. The optional runtime facts are what the launcher
        exported into the calling shell; the server never discovers them.
        No write, no event, no telemetry."""
        sid = self._require_shell_auth()
        if sid is None:
            return
        q = parse_qs(urlparse(self.path).query)
        selectors = {}
        for key in ("task", "work_unit"):
            values = q.get(key, [])
            if len(values) > 1 or (values and not values[0].isdigit()):
                return self._send(400, {"error": f"{key} must be one positive integer",
                                        "code": "bad_request"})
            if values:
                selectors[key] = int(values[0])
        runtime = {k: q[k][0] for k in ("worktree", "seat", "branch") if q.get(k)}
        con = db()
        try:
            out = task_context.project(
                con, task_id=selectors.get("task"),
                work_unit_id=selectors.get("work_unit"),
                caller_shell_id=sid, repo_root=REPO_ROOT,
                runtime=runtime)
        except task_context.ContextError as exc:
            return self._send(exc.status, {"error": exc.message, "code": exc.code})
        except Exception as e:
            return self._fail(e)
        finally:
            con.close()
        return self._send(200, out)

    def _runs_request(self, path: str, *, post: bool = False):
        from runs import RunLimitError, RunStore

        operator = path.startswith('/api/')
        con = db()
        try:
            if operator:
                if not self._require_browser_operator(con, "runs"):
                    return
                if post and not self._require_browser_mutation_origin("run controls"):
                    return
                sid = None
            else:
                sid = self._require_shell_auth()
                if sid is None:
                    return
            store = RunStore(con, ENGINE)
            from run_attachments import RunAttachments
            attachments = RunAttachments(con)
            parts = path.strip('/').split('/')
            if operator and not post and parts[2:] == ['prs']:
                query = parse_qs(urlparse(self.path).query)
                return self._send(200, attachments.prs(int(query.get('shell_id', ['0'])[0])))
            if operator and not post and parts[2:] == ['processes']:
                from run_processes import observe
                query = parse_qs(urlparse(self.path).query)
                conversation_id = query.get('conversation_id', [''])[0]
                return self._send(200, observe(con, conversation_id))
            if len(parts) == 2:
                if not post:
                    query = parse_qs(urlparse(self.path).query)
                    owner = int(query['shell_id'][0]) if operator and query.get('shell_id') else sid
                    filters = {'kind': query.get('kind', [None])[0],
                               'exclude_kind': query.get('exclude_kind', [None])[0],
                               'state': query.get('state', [None])[0]}
                    limit = query.get('limit', ['200'])[0]
                    listed = store.list(owner, **filters, limit=int(limit) if limit.isdecimal() else 200)
                    attention = con.execute(
                        "SELECT count(*) FROM runs WHERE (? IS NULL OR owner_shell_id=?) "
                        "AND (state='running' OR wake_state='blocked')", (owner, owner),
                    ).fetchone()[0]
                    return self._send(200, {'runs': listed, 'total': store.count(owner, **filters),
                                            'attention_count': attention,
                                            'limits': store.limits(owner, fleet=operator)})
                if operator:
                    raise PermissionError('registration requires shell authentication')
                return self._send(201, store.register(sid, self._body()))
            rid = int(parts[2])
            if post and parts[3:] == ['attach']:
                return self._send(200, attachments.attach(rid, sid, self._body()))
            row = store.get(rid, sid)
            if not post and parts[3:] == ['attachment-targets']:
                return self._send(200, {'targets': attachments.targets(row['owner_shell_id'])})
            if len(parts) == 3 and not post:
                return self._send(200, row)
            action = parts[3] if len(parts) == 4 else ''
            if action == 'native-origin' and not post:
                return self._send(200, store.native_origin(rid, sid))
            if action == 'tail' and not post:
                # Only the registered engine path is read, never caller input.
                log = Path(row['evidence_path'])
                if not log.is_file():
                    return self._send(200, {'text': '', 'evidence_pruned': True})
                with log.open('rb') as handle:
                    handle.seek(max(0, log.stat().st_size - 65536))
                    text = handle.read(65536).decode(errors='replace')
                return self._send(200, {'text': text, 'evidence_pruned': False})
            if action == 'result' and not post:
                return self._send(200, store.result(rid, sid))
            if action == 'kill' and post:
                return self._send(200, store.kill(rid, sid))
            if operator:
                raise PermissionError('run execution writes require owner authentication')
            if post and action == 'running':
                return self._send(200, store.running(rid, sid, self._body()))
            if post and action == 'terminal':
                return self._send(200, store.terminal(rid, sid, self._body()))
            if post and action == 'receipt':
                return self._send(200, store.receipt(rid, sid, self._body()))
            if post and action == 'facts':
                return self._send(200, store.facts(rid, sid, self._body()))
            if post and action == 'clean':
                return self._send(200, store.clean(rid, sid, self._body()))
            if post and action == 'prune-evidence':
                return self._send(200, store.prune_evidence(rid, sid))
            return self._send(404, {'error': 'unknown run action'})
        except RunLimitError as exc:
            return self._send(429, {'error': str(exc)})
        except PermissionError as exc:
            return self._send(403, {'error': str(exc)})
        except KeyError as exc:
            return self._send(404, {'error': str(exc)})
        except (ValueError, TypeError) as exc:
            return self._send(409 if 'conflict' in str(exc) else 400, {'error': str(exc)})
        finally:
            con.close()

    # -- /mem/* token-scoped shell memory endpoints --

    def _mem_get(self, path: str):
        sid = self._require_shell_auth()
        if sid is None:
            return
        parts = path.strip("/").split("/")  # e.g. ["_sc","mem","documents","7"]
        con = db()
        try:
            if path == "/_sc/mem/whoami":
                r = con.execute(
                    "SELECT shell_id, shortname, display_name, flavor "
                    "FROM shells WHERE shell_id=?",
                    (sid,)).fetchone()
                identity = dict(r) if r else {"shell_id": sid}
                identity["seat"] = run_seat.live_seat(identity.get("shortname", ""), identity.get("flavor"))
                return self._send(200, identity)

            if path == "/_sc/mem/delivery-audit":
                actor = con.execute(
                    "SELECT flavor FROM shells WHERE shell_id=? "
                    "AND COALESCE(is_deleted,0)=0",
                    (sid,),
                ).fetchone()
                if actor is None or actor[0] != "planner":
                    return self._send(403, {"error": {
                        "code": "planner_only_delivery_audit",
                        "message": ("flag_sweep's close and open rules are "
                                    "Planner-owned; delivery audit is available "
                                    "only to Planner"),
                        "details": {},
                    }})
                return self._send(200, get_delivery_audit(con))

            if path == "/_sc/mem/state":
                r = con.execute("SELECT current_state FROM shells WHERE shell_id=?",
                                (sid,)).fetchone()
                return self._send(200, {"current_state": (r[0] if r else None)})

            if path in ("/_sc/mem/seed", "/_sc/mem/lns"):
                kind = "seed" if path.endswith("/seed") else "lns"
                entries = rows(con.execute(
                    "SELECT entry_id, kind, body, entry_date, source_tag "
                    "FROM shell_identity_entries "
                    "WHERE shell_id=? AND kind=? AND COALESCE(is_deleted,0)=0 "
                    "AND retired_at IS NULL ORDER BY entry_date, entry_id",
                    (sid, kind)))
                return self._send(200, {"entries": entries})

            if path == "/_sc/mem/decisions":
                # Index, not library (#274): the log grows unbounded and the
                # planning skills pull it every session. Default = ACTIVE rows
                # only (superseded ones are history, not live constraints), no
                # rationale, newest-first, capped — with counts so the client
                # can say what was hidden. ?all=1 = full log incl. superseded
                # (still no rationale); /decisions/<id> = the full row.
                #
                # Shared on READ (#318/#340, the flags precedent): decisions
                # coordinate the project — a planner's design lock cited in a
                # kickoff message must resolve from every seat, or shells
                # accuse each other of phantom citations. Rows are tagged with
                # the author's shortname; writes stay token-scoped.
                q = parse_qs(urlparse(self.path).query)
                if q.get("all", ["0"])[0] in ("1", "true"):
                    ds = rows(con.execute(
                        "SELECT d.decision_id, d.decision, d.priority, d.decision_date, "
                        "d.parent_decision_id, "
                        "(SELECT s.shortname FROM shells s WHERE s.shell_id=d.shell_id) "
                        " AS shortname, "
                        "(SELECT c.decision_id FROM shell_decisions c "
                        " WHERE c.parent_decision_id=d.decision_id "
                        " AND COALESCE(c.is_deleted,0)=0 "
                        " ORDER BY c.decision_id DESC LIMIT 1) AS superseded_by "
                        "FROM shell_decisions d "
                        "WHERE COALESCE(d.is_deleted,0)=0 "
                        "ORDER BY d.decision_date, d.decision_id"))
                    return self._send(200, {"decisions": ds, "all": True})
                active_sql = (
                    "FROM shell_decisions d "
                    "WHERE COALESCE(d.is_deleted,0)=0 "
                    "AND NOT EXISTS (SELECT 1 FROM shell_decisions c "
                    " WHERE c.parent_decision_id=d.decision_id "
                    " AND COALESCE(c.is_deleted,0)=0)")
                total_active = con.execute(
                    "SELECT COUNT(*) " + active_sql).fetchone()[0]
                superseded = con.execute(
                    "SELECT COUNT(*) FROM shell_decisions d "
                    "WHERE COALESCE(d.is_deleted,0)=0 "
                    "AND EXISTS (SELECT 1 FROM shell_decisions c "
                    " WHERE c.parent_decision_id=d.decision_id "
                    " AND COALESCE(c.is_deleted,0)=0)").fetchone()[0]
                ds = rows(con.execute(
                    "SELECT d.decision_id, d.decision, d.priority, d.decision_date, "
                    "d.parent_decision_id, "
                    "(SELECT s.shortname FROM shells s WHERE s.shell_id=d.shell_id) "
                    " AS shortname " + active_sql +
                    " ORDER BY d.decision_id DESC LIMIT ?",
                    (DECISIONS_INDEX_CAP,)))
                return self._send(200, {"decisions": ds,
                                        "total_active": total_active,
                                        "superseded": superseded})

            if len(parts) == 4 and parts[2] == "decisions":
                # Single decision WITH rationale — the library half of the split.
                # Fleet-wide by id (#318/#340): cross-shell citations resolve.
                did = int(parts[3])
                r = con.execute(
                    "SELECT d.decision_id, d.decision, d.rationale, d.priority, "
                    "d.decision_date, d.parent_decision_id, "
                    "d.feature_id, d.document_id, "
                    "(SELECT s.shortname FROM shells s WHERE s.shell_id=d.shell_id) "
                    " AS shortname, "
                    "(SELECT title FROM roadmap WHERE feature_id=d.feature_id) "
                    " AS feature_title, "
                    "(SELECT title FROM documents WHERE document_id=d.document_id) "
                    " AS document_title, "
                    "(SELECT c.decision_id FROM shell_decisions c "
                    " WHERE c.parent_decision_id=d.decision_id "
                    " AND COALESCE(c.is_deleted,0)=0 "
                    " ORDER BY c.decision_id DESC LIMIT 1) AS superseded_by "
                    "FROM shell_decisions d "
                    "WHERE d.decision_id=? "
                    "AND COALESCE(d.is_deleted,0)=0", (did,)).fetchone()
                if r is None:
                    return self._send(404, {"error": "no such decision"})
                return self._send(200, {"decision": dict(r)})

            if path == "/_sc/mem/flags":
                # Shared: flags coordinate the project, not one shell's memory —
                # default to every open flag in the fleet. Resolved history is
                # available only for one feature so this surface cannot become
                # an unbounded fleet-wide history dump.
                q = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                if not q:
                    where = "COALESCE(f.resolved,0)=0"
                    params = ()
                else:
                    unknown = set(q) - {"feature", "resolved"}
                    repeated = [name for name, values in q.items() if len(values) != 1]
                    if unknown or repeated or q.get("resolved") != ["1"]:
                        return self._send(400, {
                            "error": "flag history needs one feature=<id> and resolved=1",
                        })
                    raw_feature = (q.get("feature") or [""])[0]
                    if not raw_feature.isdigit() or int(raw_feature) < 1:
                        return self._send(400, {
                            "error": "flag history needs one positive feature=<id>",
                        })
                    where = "f.feature_id=? AND COALESCE(f.resolved,0)=1"
                    params = (int(raw_feature),)
                runtime_projection = _runtime_flag_projection(_flag_columns(con))
                fs = rows(con.execute(
                    "SELECT f.flag_id, f.display_name, f.priority, f.description, "
                    "f.feature_id, f.created_date, f.resolved, f.resolved_date, "
                    "f.resolution_notes, " + runtime_projection + ", "
                    "s.shortname AS owner, r.title AS feature_title "
                    "FROM flags f "
                    "LEFT JOIN shells s ON s.shell_id=f.shell_id "
                    "LEFT JOIN roadmap r ON r.feature_id=f.feature_id "
                    f"WHERE {where} AND COALESCE(f.is_deleted,0)=0 "
                    "ORDER BY f.created_date, f.flag_id", params))
                return self._send(200, {"flags": fs})

            if len(parts) == 4 and parts[2] == "flags":
                # One flag by id, RESOLVED ONES INCLUDED — the list above is
                # open-only, so it cannot answer "what am I about to close?"
                # (#149). `sc mem flag close` reads this before it writes, and
                # a row that is already resolved carries the notes the closer
                # would otherwise overwrite.
                fid = int(parts[3])
                runtime_projection = _runtime_flag_projection(_flag_columns(con))
                r = con.execute(
                    "SELECT f.flag_id, f.display_name, f.priority, f.description, "
                    "f.feature_id, f.created_date, f.resolved, f.resolved_date, "
                    "f.resolution_notes, " + runtime_projection + ", "
                    "(SELECT s.shortname FROM shells s WHERE s.shell_id=f.shell_id) "
                    " AS owner, "
                    "(SELECT title FROM roadmap WHERE feature_id=f.feature_id) "
                    " AS feature_title "
                    "FROM flags f WHERE f.flag_id=? "
                    "AND COALESCE(f.is_deleted,0)=0", (fid,)).fetchone()
                if r is None:
                    return self._send(404, {"error": "no such flag"})
                return self._send(200, {"flag": dict(r)})

            if path == "/_sc/mem/roadmap":
                # The board is shared, not per-shell — return all live features.
                rm = rows(con.execute(
                    "SELECT feature_id, title, roadmap_status, summary, project_id, "
                    "sort_order FROM roadmap WHERE roadmap_status != 'retired' "
                    "ORDER BY sort_order, feature_id"))
                return self._send(200, {"roadmap": rm})

            if len(parts) == 4 and parts[2] == "roadmap":
                # One feature by id, RETIRED ONES INCLUDED — the board above
                # hides them, so it cannot answer "what is feature N?" for a
                # citation that outlived its feature. Carries what a planner
                # otherwise assembles from three reads: the work-stream, the
                # dependency set, and the feature's documents (no bodies).
                fid = int(parts[3])
                r = con.execute(
                    "SELECT r.feature_id, r.title, r.roadmap_status, r.summary, "
                    "r.project_id, r.sort_order, "
                    "(SELECT p.shortname FROM projects p "
                    " WHERE p.project_id=r.project_id) AS project "
                    "FROM roadmap r WHERE r.feature_id=?", (fid,)).fetchone()
                if r is None:
                    return self._send(404, {"error": "no such feature"})
                feature = dict(r)
                feature["blocked_by"] = [e[0] for e in con.execute(
                    "SELECT blocked_by FROM feature_blockers WHERE feature_id=? "
                    "ORDER BY blocked_by", (fid,))]
                feature["documents"] = rows(con.execute(
                    "SELECT document_id, kind, seq, title, frozen FROM documents "
                    "WHERE feature_id=? ORDER BY kind DESC, seq, document_id",
                    (fid,)))
                return self._send(200, {"feature": feature})

            if path == "/_sc/mem/narrative" or (
                    len(parts) == 4 and parts[2] == "narrative"):
                # The caller's OWN session archives only: every query here is
                # scoped to the token's shell, so another shell's archive id
                # answers exactly like one that does not exist.
                q = parse_qs(urlparse(self.path).query)
                r = con.execute(
                    "SELECT active_archive_id FROM shells WHERE shell_id=?",
                    (sid,)).fetchone()
                active_id = r[0] if r else None

                def shaped(a) -> dict:
                    return {
                        "archive_id": a[0], "session_id": a[1], "date": a[2],
                        "lines": _narrative_line_count(a[3]),
                        "stub": _narrative_is_stub(a[3]),
                        "active": a[0] == active_id, "narrative": a[3]}

                def scan(where: str, params: tuple, limit: int = -1):
                    # A lazy cursor, newest first: a caller that stops early
                    # never loads the bodies it did not reach.
                    return con.execute(
                        "SELECT archive_id, session_id, date, full_narrative "
                        "FROM shell_memory_archives "
                        f"WHERE shell_id=? AND {where} "
                        "ORDER BY archive_id DESC LIMIT ?",
                        (sid, *params, limit))

                def archives(where: str, params: tuple, limit: int = 1) -> list:
                    return [shaped(a) for a in scan(where, params, limit)]

                def previous() -> list:
                    # The newest earlier session that recorded something: an
                    # archive holding nothing past its session-start line has
                    # no handoff to read, so it is skipped. Stops at the
                    # first hit — only a run of stubs is ever read past.
                    cur = scan("(? IS NULL OR archive_id < ?)",
                               (active_id, active_id))
                    try:
                        for a in cur:
                            if not _narrative_is_stub(a[3]):
                                return [shaped(a)]
                        return []
                    finally:
                        cur.close()

                if len(parts) == 4:
                    # Digits only (so no sign), and inside SQLite's signed
                    # 64-bit rowid range: anything else cannot name a row.
                    raw = parts[3]
                    wanted = int(raw) if raw.isascii() and raw.isdigit() \
                        and len(raw) <= 19 else 0
                    found = (archives("archive_id=?", (wanted,))
                             if 1 <= wanted <= 2**63 - 1 else [])
                    if not found:
                        return self._send(404, {
                            "error": "no such archive among your sessions"})
                    return self._send(200, found[0])
                if q.get("list", ["0"])[0] == "1":
                    found = archives("1=1", (), NARRATIVE_INDEX_CAP)
                    for a in found:
                        del a["narrative"]
                    return self._send(200, {"archives": found,
                                            "limit": NARRATIVE_INDEX_CAP})
                if q.get("prev", ["0"])[0] == "1":
                    found = previous()
                    if not found:
                        return self._send(404, {
                            "error": "no session archive before the active one"})
                    return self._send(200, found[0])
                found = archives("archive_id=?", (active_id,))
                out = found[0] if found else {
                    "archive_id": None, "session_id": None, "date": None,
                    "lines": 0, "stub": True, "active": False,
                    "narrative": None}
                prev = previous()
                out["previous"] = ({k: prev[0][k] for k in
                                    ("archive_id", "session_id", "date", "lines")}
                                   if prev else None)
                return self._send(200, out)

            if path == "/_sc/mem/messages":
                # ?direction=sent — the caller's OUTBOUND view (#333): after an
                # ambiguous send timeout, "check-before-resend" needs a way to
                # see whether the write landed. Default stays the inbox.
                q = parse_qs(urlparse(self.path).query)
                if q.get("direction", ["inbox"])[0] == "sent":
                    msgs = rows(con.execute(
                        "SELECT m.message_id, m.to_shell_id, "
                        "s.shortname AS to_shortname, m.kind, m.body, "
                        "m.created_at, m.read_at FROM shell_messages m "
                        "JOIN shells s ON s.shell_id = m.to_shell_id "
                        "WHERE m.from_shell_id=? "
                        "AND m.kind IN ('shell','task','result') "
                        "ORDER BY m.created_at DESC, m.message_id DESC "
                        "LIMIT 50", (sid,)))
                    return self._send(200, {"messages": msgs, "direction": "sent"})
                msgs = rows(con.execute(
                    "SELECT m.message_id, m.from_shell_id, "
                    "s.shortname AS from_shortname, m.kind, m.body, "
                    "m.created_at, m.read_at FROM shell_messages m "
                    "LEFT JOIN shells s ON s.shell_id = m.from_shell_id "
                    "WHERE m.to_shell_id=? "
                    "AND m.kind IN ('shell','task','result') "
                    "ORDER BY m.read_at IS NOT NULL, m.created_at DESC, "
                    "m.message_id DESC LIMIT 50",
                    (sid,)))
                return self._send(200, {"messages": msgs})

            # ── shared planning reads (not per-shell, like /roadmap) ──────────
            # The dev cycle is collaborative: a shell authoring a spec, planning
            # tasks, or handing off a review needs to see the shared work-streams,
            # documents, task plans, and the peer roster — none of which are its
            # own private memory. These mirror the raw SELECTs the docs/spec/
            # review skills used to run against shell_db.db, so no shell needs a
            # direct DB path to do its job.

            if path == "/_sc/mem/projects":
                ps = rows(con.execute(
                    "SELECT project_id, shortname, title, status, standing, purpose "
                    "FROM projects WHERE COALESCE(is_deleted,0)=0 ORDER BY shortname"))
                return self._send(200, {"projects": ps})

            if path == "/_sc/mem/shells":
                # Roster — resolve a peer's shortname (e.g. a commit trailer's
                # display_name → shortname for a review handoff) or its flavor.
                # Not secret: shells already address each other by shortname.
                sh = rows(con.execute(
                    "SELECT shell_id, shortname, display_name, flavor FROM shells "
                    "WHERE COALESCE(is_deleted,0)=0 ORDER BY shell_id"))
                return self._send(200, {"shells": sh})

            if path == "/_sc/mem/documents":
                # List documents (no body), with each doc's task_count so the
                # spec skill can tell active (has tasks) from backlog. Optional
                # ?feature=<id> scopes to one feature.
                q = parse_qs(urlparse(self.path).query)
                feat = q.get("feature", [None])[0]
                sql = ("SELECT d.document_id, d.feature_id, d.kind, d.seq, d.title, "
                       "d.frozen, d.frozen_date, "
                       + _retirement_projection(_document_columns(con)) +
                       ", (SELECT COUNT(*) FROM spec_tasks t "
                       "WHERE t.document_id=d.document_id) AS task_count FROM documents d")
                params: tuple = ()
                if feat is not None:
                    sql += " WHERE d.feature_id=?"
                    params = (int(feat),)
                sql += " ORDER BY d.feature_id, d.kind, d.seq"
                # Retired rows stay in the payload — hiding is a reader's
                # choice (`sc mem get documents` hides by default, --retired
                # shows), never a truth the API withholds.
                return self._send(200, {"documents": _decorate_retirement(
                    con, rows(con.execute(sql, params)))})

            if len(parts) == 4 and parts[2] == "documents":
                # Single document WITH body — the spec skill loads this to read.
                # A retired document ALWAYS reads: an old link must land on the
                # content plus a pointer at what is current now.
                did = int(parts[3])
                r = con.execute(
                    "SELECT d.document_id, d.feature_id, d.kind, d.seq, d.title, "
                    "d.body, d.frozen, d.frozen_date, "
                    + _retirement_projection(_document_columns(con)) +
                    ", d.render_path FROM documents d WHERE d.document_id=?",
                    (did,)).fetchone()
                if r is None:
                    return self._send(404, {"error": "no such document"})
                return self._send(200, {
                    "document": _decorate_retirement(con, [dict(r)])[0]})

            if path == "/_sc/mem/tasks":
                # A spec's task plan, by ?doc=<id> (the spec skill) or ?feature=<id>.
                q = parse_qs(urlparse(self.path).query)
                doc = q.get("doc", [None])[0]
                feat = q.get("feature", [None])[0]
                if doc is not None:
                    where, params = "document_id=?", (int(doc),)
                elif feat is not None:
                    where, params = "feature_id=?", (int(feat),)
                else:
                    return self._send(400, {"error": "tasks needs ?doc=<id> or ?feature=<id>"})
                ts = rows(con.execute(
                    "SELECT task_id, feature_id, document_id, seq, title, description, "
                    "status, completed_date, resolution_notes FROM spec_tasks WHERE " + where +
                    " ORDER BY seq", params))
                return self._send(200, {"tasks": ts})

            if len(parts) == 4 and parts[2] == "tasks":
                # One task by id — a task id from a message or a wake needs no
                # prior knowledge of its spec or feature to be read.
                r = con.execute(
                    "SELECT task_id, feature_id, document_id, seq, title, description, "
                    "status, completed_date, resolution_notes FROM spec_tasks "
                    "WHERE task_id=?", (int(parts[3]),)).fetchone()
                if r is None:
                    return self._send(404, {"error": "no such task"})
                return self._send(200, {"task": dict(r)})

            return self._send(404, {"error": "not found"})
        except ValueError:
            return self._send(400, {"error": "invalid id"})
        except Exception as e:
            return self._fail(e)
        finally:
            con.close()

    # -- authenticated Planner skill catalogue mutations (`sc skill` API lane) --

    def _skills_mutation_post(self, path: str, body: dict):
        """Route POST /_sc/skills/<action> for a launched Planner shell.

        Planner-only; every local CLI rule is enforced server-side via the
        shared skill module so a launched shell reaches the same catalogue
        state that a host Admin sees.
        """
        sid = self._require_shell_auth()
        if sid is None:
            return
        con = db()
        try:
            try:
                _resolve_planner_shell(con, sid)
            except SkillApiError as exc:
                return self._send(exc.status, {"error": str(exc)})
            if path == "/_sc/skills/put":
                status, result = _skills_mutation_report(
                    api_skill_put, con, body.get("content"))
                return self._send(status, result)
            if path == "/_sc/skills/grant":
                status, result = _skills_mutation_report(
                    api_skill_grant, con, body.get("name"), body.get("shells"))
                return self._send(status, result)
            if path == "/_sc/skills/revoke":
                status, result = _skills_mutation_report(
                    api_skill_revoke, con, body.get("name"), body.get("shells"))
                return self._send(status, result)
            if path == "/_sc/skills/rm":
                status, result = _skills_mutation_report(
                    api_skill_rm, con, body.get("name"))
                return self._send(status, result)
            if path == "/_sc/skills/retire":
                status, result = _skills_mutation_report(
                    api_skill_retire, con, body.get("name"))
                return self._send(status, result)
            if path == "/_sc/skills/unretire":
                status, result = _skills_mutation_report(
                    api_skill_unretire, con, body.get("name"))
                return self._send(status, result)
            return self._send(404, {"error": "not found"})
        except Exception as e:
            return self._fail(e)
        finally:
            con.close()

    def _skills_mutation_assign(self, body: dict):
        """PUT /_sc/skills/assign — grant {name, shell} or revoke {name, shell, granted:false}."""
        sid = self._require_shell_auth()
        if sid is None:
            return
        con = db()
        try:
            try:
                _resolve_planner_shell(con, sid)
            except SkillApiError as exc:
                return self._send(exc.status, {"error": str(exc)})
            name = body.get("name")
            shell = body.get("shell") if body.get("shell") is not None else body.get("shells")
            granted = bool(body.get("granted", True))
            if shell is None:
                return self._send(400, {"error": "shell (or shells) is required"})
            if isinstance(shell, list):
                fn = api_skill_grant if granted else api_skill_revoke
                status, result = _skills_mutation_report(fn, con, name, shell)
                return self._send(status, result)
            fn = api_skill_grant if granted else api_skill_revoke
            status, result = _skills_mutation_report(fn, con, name, [shell])
            return self._send(status, result)
        except Exception as e:
            return self._fail(e)
        finally:
            con.close()

    @staticmethod
    def _shell_id_param(value) -> "int | None":
        """A recipient `to_shell_id` as an exact SQLite integer, or None.

        Only a JSON integer or a plain decimal string counts. `int()` alone
        would turn 1.9 into 1 and True into 1, routing the message to a
        different shell, and an out-of-range integer fails at bind time."""
        if isinstance(value, bool):
            return None
        if isinstance(value, str):
            text = value.strip()
            digits = text[1:] if text[:1] in ("+", "-") else text
            if not (digits.isascii() and digits.isdigit() and len(digits) <= 19):
                return None
            value = int(text)
        if not isinstance(value, int):
            return None
        if not -(2 ** 63) <= value < 2 ** 63:
            return None
        return value

    @staticmethod
    def _recipient_live(con, to_sid: int) -> bool:
        """A new message or wake goes only to an existing, undeleted shell —
        the same rule the shortname path applies (`to`)."""
        return con.execute(
            "SELECT 1 FROM shells WHERE shell_id=? AND COALESCE(is_deleted,0)=0",
            (to_sid,)).fetchone() is not None

    def _send_shell_wake(self, con, sid: int, to_sid: int, msg: str,
                         kind: str, dk: "str | None"):
        """`sc mem message send --wake`: an FnB-directed wake into the
        recipient's ACTIVE chat. It never opens a chat — no active chat is a
        refusal — and it writes no inbox row, so nothing echoes back to the
        sender. A repeat dedupe_key returns the original wake."""
        if kind != "shell":
            return self._send(400, {"error": "a wake carries no kind; drop --kind"})
        if dk is None:
            return self._send(400, {"error": "a wake needs a dedupe_key"})
        key = f"shell-wake:{sid}:{dk}"
        repeat = con.execute(
            "SELECT 1 FROM wake_message WHERE idempotency_key=?", (key,)
        ).fetchone()
        if repeat is None and not self._recipient_live(con, to_sid):
            return self._send(404, {
                "error": f"recipient shell_id {to_sid} unknown or deleted"})
        if repeat is None:
            to_name = con.execute(
                "SELECT shortname FROM shells WHERE shell_id=?", (to_sid,)
            ).fetchone()[0]
            # Decision #424: a wake never injects into a terminal session and
            # never starts a browser turn beside one. The seat is read from
            # the recipient's flavor and live process markers, never the
            # sender's environment.
            seat = wake_seat.cli_seat(con, to_sid)
            if seat is not None:
                return self._send(409, {"error": (
                    f"{to_name} is in a CLI session ({seat} seat) — engine "
                    "wakes never reach a terminal; send a normal message "
                    "instead (drop --wake)")})
            if active_chat_registry.get(con, to_sid) is None:
                return self._send(409, {"error": (
                    f"{to_name} has no active chat — a wake delivers to an active "
                    "chat only; send a normal message instead (drop --wake)")})
        sender = con.execute(
            "SELECT shortname FROM shells WHERE shell_id=?", (sid,)
        ).fetchone()[0]
        receipt = sprint_message_delivery.SprintMessageStore(con).send_to_shell(
            to_sid,
            message_kind="notification",
            body=(f"Wake from {sender}, sent on the FnB's direction. Act on it; "
                  f"do not reply just to acknowledge.\n\n{msg}"),
            idempotency_key=key,
            sender_shell_id=sid,
            declared_type="re-enter",
        )
        return self._send(201 if receipt.created else 200, {
            "message_id": receipt.message_id,
            "wake_id": receipt.wake_id,
            "wake": True,
            "duplicate": not receipt.created,
        })

    def _mem_post(self, path: str, body: dict):
        sid = self._require_shell_auth()
        if sid is None:
            return
        con = db()
        try:
            if path == "/_sc/mem/state":
                try:
                    con.execute("UPDATE shells SET current_state=? WHERE shell_id=?",
                                ((body.get("body") or ""), sid))
                except db_driver.IntegrityError as e:   # the 300-char cap
                    con.rollback()
                    return self._send(400, {"error": str(e)})
                con.commit()
                return self._send(200, {"ok": True})

            if path == "/_sc/mem/title":
                try:
                    receipt = conversation_routes.title_active_chat(
                        con, sid, body.get("title"))
                except conversation_routes.ApiError as e:
                    return self._send(400, {"error": e.message})
                return self._send(200, receipt)

            # The curation stamp (migration 0100). Unconditional by design: a
            # sweep that finds a clean set and retires NOTHING still clears the
            # counter, or the advisory would stand forever on a shell that has
            # done the work. This is the case a MAX(retired_at) signal would
            # have shipped broken.
            if path == "/_sc/mem/lns/curated":
                con.execute(
                    "UPDATE shells SET lns_curated_at=datetime('now') WHERE shell_id=?",
                    (sid,))
                con.commit()
                return self._send(200, {"ok": True})

            if path == "/_sc/mem/telemetry":
                # Hook ingest (claude SessionEnd, v1): the harness POSTs its
                # session ref at exit; the server validates it points INTO that
                # harness's own data dir (never an arbitrary path), then runs
                # that parser's incremental sweep inline — the just-ended
                # session is exactly what changed. The boot-time sweep remains
                # the backstop for missed hooks.
                harness = (body.get("harness") or "").strip()
                ref = (body.get("harness_session_ref") or "").strip()
                if harness not in token_parsers.HARNESSES:
                    return self._send(400, {"error": f"unknown harness '{harness}'"})
                if not ref:
                    return self._send(400, {"error": "harness_session_ref required"})
                if ref.startswith("/") or ref.startswith("~"):
                    try:
                        mod = __import__(f"token_parsers.{harness}", fromlist=[harness])
                    except ImportError:
                        return self._send(400, {"error": f"no parser for '{harness}'"})
                    # Sanity gate only — the ref is NEVER opened (the sweep
                    # rescans the harness's own data dir); pure string
                    # normalization keeps the user value out of every
                    # filesystem call (CodeQL py/path-injection).
                    base = getattr(mod, "DATA_DIR", None)
                    rp = os.path.normpath(os.path.expanduser(ref))
                    if base is None or not rp.startswith(str(base) + os.sep):
                        return self._send(400, {"error": "ref outside the harness data dir"})
                return self._send(200, analytics.sweep(only=harness, quiet=True))

            if path in ("/_sc/mem/seed", "/_sc/mem/lns"):
                kind = "seed" if path == "/_sc/mem/seed" else "lns"
                b = (body.get("body") or "").strip()
                if not b:
                    return self._send(400, {"error": "body required"})
                # L&S supersession: the missing verb. Five of one shell's twenty
                # entries NAMED the entry they duplicated and added anyway —
                # `lns` offered exactly one verb, so the reconciliation the shell
                # had already done had nowhere to land. Retire FIRST, then
                # insert: a supersede at 20/20 must succeed (the freed slot is
                # the point), and both halves ride one transaction so a rejected
                # insert can never leave the old entries retired for nothing.
                retired: list[int] = []
                if kind == "lns" and body.get("supersedes"):
                    try:
                        retired = [int(i) for i in body["supersedes"]]
                    except (TypeError, ValueError):
                        return self._send(400, {"error": "supersedes must be entry ids"})
                    for eid in retired:
                        if not con.execute(
                                "SELECT 1 FROM shell_identity_entries "
                                "WHERE entry_id=? AND shell_id=? AND kind='lns' "
                                "AND is_deleted=0 AND retired_at IS NULL",
                                (eid, sid)).fetchone():
                            return self._send(404, {
                                "error": f"entry #{eid} is not one of your active "
                                         "L&S entries — `sc mem get lns` lists them"})
                    con.execute(
                        "UPDATE shell_identity_entries SET retired_at=datetime('now') "
                        "WHERE entry_id IN (%s)" % ",".join("?" * len(retired)),
                        tuple(retired))
                try:
                    cur = con.execute(
                        "INSERT INTO shell_identity_entries "
                        "(shell_id, kind, body, entry_date, source_tag) VALUES (?, ?, ?, ?, ?)",
                        (sid, kind, b,
                         body.get("entry_date") or None,
                         body.get("source_tag") or None))
                except db_driver.IntegrityError as e:
                    # A cap trigger (count or length) fired. That is a client
                    # error carrying its own remedy, not a server fault — a 500
                    # would read as "the engine broke" and bury the routing
                    # instruction the message exists to deliver.
                    con.rollback()
                    return self._send(400, {"error": str(e)})
                con.commit()
                return self._send(201, {"entry_id": cur.lastrowid,
                                        "retired": retired})

            if path == "/_sc/mem/decisions":
                d = (body.get("decision") or "").strip()
                if not d:
                    return self._send(400, {"error": "decision required"})
                # Optional why-audit links (#0047). document_id is a refinement of
                # feature_id — a doc rolls up to a feature — so when only the doc
                # is given, derive feature_id from it (the audit-by-feature query
                # then works even for a doc-only link). Both validated: a typo'd
                # id would silently break the audit, so 404 instead of bad data.
                feature_id = body.get("feature_id") or None
                document_id = body.get("document_id") or None
                if document_id is not None:
                    doc = con.execute(
                        "SELECT feature_id FROM documents WHERE document_id=?",
                        (document_id,)).fetchone()
                    if doc is None:
                        return self._send(404, {"error": f"no document {document_id}"})
                    if feature_id is None:
                        feature_id = doc["feature_id"]
                if feature_id is not None and con.execute(
                        "SELECT 1 FROM roadmap WHERE feature_id=?",
                        (feature_id,)).fetchone() is None:
                    return self._send(404, {"error": f"no feature {feature_id}"})
                cur = con.execute(
                    "INSERT INTO shell_decisions "
                    "(shell_id, decision, rationale, priority, decision_date, "
                    " parent_decision_id, feature_id, document_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (sid, d,
                     body.get("rationale") or None,
                     body.get("priority") or "M",
                     body.get("decision_date") or None,
                     body.get("parent_decision_id") or None,
                     feature_id, document_id))
                con.commit()
                return self._send(201, {"decision_id": cur.lastrowid,
                                        "feature_id": feature_id,
                                        "document_id": document_id})

            if path == "/_sc/mem/flags":
                desc = (body.get("description") or "").strip()
                if not desc:
                    return self._send(400, {"error": "description required"})
                cur = con.execute(
                    "INSERT INTO flags (shell_id, display_name, description, priority, feature_id) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (sid,
                     body.get("display_name") or None,
                     desc,
                     body.get("priority") or "Medium",
                     body.get("feature_id") or None))
                con.commit()
                return self._send(201, {"flag_id": cur.lastrowid})

            if path == "/_sc/mem/roadmap":
                title = (body.get("title") or "").strip()
                if not title:
                    return self._send(400, {"error": "title required"})
                pid = None
                if body.get("project"):  # optional work-stream by shortname|id
                    pr = resolve_project(con, body["project"])
                    if pr is None:
                        return self._send(404, {"error": f"no project '{body['project']}'"})
                    pid = pr["project_id"]
                cur = con.execute(
                    "INSERT INTO roadmap (title, summary, roadmap_status, sort_order, owning_shell, project_id) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (title,
                     body.get("summary") or None,
                     body.get("roadmap_status") or "brainstorm",
                     body.get("sort_order") or 0,
                     sid, pid))
                con.commit()
                return self._send(201, {"feature_id": cur.lastrowid})

            if path == "/_sc/mem/tasks":
                title = (body.get("title") or "").strip()
                fid, did, seq = body.get("feature_id"), body.get("document_id"), body.get("seq")
                if not title or did is None:
                    return self._send(400, {"error": (
                        "document_id and title required (feature_id and seq "
                        "are inferred from the document when omitted)")})
                did = int(did)
                # The spec already names its feature: omitted, it is read off
                # the document; given, it must agree. A frozen spec is not
                # special here — its plan is still worked after it ships.
                d = con.execute(
                    "SELECT feature_id FROM documents WHERE document_id=?",
                    (did,)).fetchone()
                if fid is None:
                    if d is None:
                        return self._send(404, {"error": "no such document"})
                    if d[0] is None:
                        return self._send(400, {"error": (
                            f"document #{did} has no feature — pass feature_id")})
                    fid = d[0]
                elif d is not None and d[0] is not None and int(fid) != d[0]:
                    return self._send(409, {"error": (
                        f"document #{did} belongs to feature #{d[0]}, not "
                        f"#{int(fid)} — pass --feature {d[0]} or omit it")})
                # One statement reads the next free slot and writes it, so two
                # concurrent adds cannot be handed the same number.
                try:
                    cur = con.execute(
                        "INSERT INTO spec_tasks (feature_id, document_id, seq, title, description, shell_id) "
                        "VALUES (?, ?, COALESCE(?, (SELECT COALESCE(MAX(seq), 0) + 1 "
                        "FROM spec_tasks WHERE document_id=?)), ?, ?, ?)",
                        (int(fid), did, int(seq) if seq is not None else None, did,
                         title, body.get("description") or None, sid))
                except sqlite3.IntegrityError as exc:
                    con.rollback()
                    if "UNIQUE" not in str(exc) or seq is None:
                        raise
                    free = con.execute(
                        "SELECT COALESCE(MAX(seq), 0) + 1 FROM spec_tasks "
                        "WHERE document_id=?", (did,)).fetchone()[0]
                    return self._send(409, {"error": (
                        f"seq {int(seq)} is already taken in document #{did}'s "
                        f"plan — omit --seq for the next free slot ({free})")})
                seq = con.execute(
                    "SELECT seq FROM spec_tasks WHERE task_id=?",
                    (cur.lastrowid,)).fetchone()[0]
                con.commit()
                return self._send(201, {"task_id": cur.lastrowid,
                                        "feature_id": int(fid), "seq": seq})

            if path == "/_sc/mem/docs":
                # feature_id is OPTIONAL — standalone (feature-less) docs are part
                # of the contract: the docs/onboard skills and `sc mem doc add`
                # document them, and forks carry them. The seq scope is per
                # (feature, kind), with NULL its own scope (`IS ?` matches NULL).
                if not isinstance(body.get("body"), str) or not body["body"].strip():
                    return self._send(400, {"error": "document body must be a non-empty string"})
                fid = body.get("feature_id")
                fid = int(fid) if fid is not None else None
                kind = body.get("kind") or "spec"
                conflict_error = None
                document_id = None
                with db_driver.write_transaction(con, "document.add"):
                    seq = body.get("seq")
                    if seq is None:
                        seq = con.execute(
                            "SELECT COALESCE(MAX(seq),0)+1 FROM documents "
                            "WHERE feature_id IS ? AND kind=?",
                            (fid, kind),
                        ).fetchone()[0]
                    candidate = {
                        "document_id": None,
                        "feature_id": fid,
                        "kind": kind,
                        "seq": seq,
                        "title": (body.get("title") or "").strip() or None,
                        "body": body.get("body") or None,
                        "render_path": body.get("render_path") or None,
                    }
                    conflict = document_render_path_conflict(con, candidate)
                    if conflict is not None:
                        conflict_error = conflict
                    else:
                        cur = con.execute(
                            "INSERT INTO documents "
                            "(feature_id, kind, seq, title, body, render_path) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            (
                                fid,
                                kind,
                                seq,
                                candidate["title"],
                                candidate["body"],
                                candidate["render_path"],
                            ),
                        )
                        document_id = cur.lastrowid
                if conflict_error is not None:
                    return self._send(409, {"error": conflict_error})
                return self._send(201, {
                    "document_id": document_id,
                    "serialize": serialize_doc_write(),
                })

            if path == "/_sc/mem/narrative":
                text = (body.get("text") or "").strip()
                if not text:
                    return self._send(400, {"error": "text required"})
                r = con.execute("SELECT active_archive_id FROM shells WHERE shell_id=?",
                                (sid,)).fetchone()
                aid = r[0] if r else None
                if not aid:
                    return self._send(409, {"error": "no active session archive"})
                row = con.execute(
                    "SELECT full_narrative FROM shell_memory_archives WHERE archive_id=?",
                    (aid,)).fetchone()
                existing = (row[0] or "") if row else ""
                con.execute(
                    "UPDATE shell_memory_archives SET full_narrative=? WHERE archive_id=?",
                    ((existing + "\n" + text) if existing else text, aid))
                con.commit()
                return self._send(200, {"ok": True})

            if path == "/_sc/mem/messages":
                unknown = sorted(
                    set(body)
                    - {"to", "to_shell_id", "body", "kind", "dedupe_key", "wake"}
                )
                if unknown:
                    return self._send(400, {
                        "error": "unknown message field(s): " + ", ".join(unknown)
                    })
                msg = (body.get("body") or "").strip()
                kind = (body.get("kind") or "shell").strip()
                if kind not in MESSAGE_KINDS:
                    return self._send(400, {"error": f"kind must be one of {', '.join(sorted(MESSAGE_KINDS))}"})
                to_sid = body.get("to_shell_id")
                if to_sid is None and body.get("to"):
                    r = con.execute(
                        "SELECT shell_id FROM shells WHERE LOWER(shortname)=LOWER(?) "
                        "AND COALESCE(is_deleted,0)=0", (body["to"],)).fetchone()
                    if r is None:
                        return self._send(404, {"error": f"recipient shortname '{body['to']}' unknown"})
                    to_sid = r[0]
                if to_sid is None or not msg:
                    return self._send(400, {"error": "to (shortname) or to_shell_id, and body, required"})
                to_sid = self._shell_id_param(to_sid)
                if to_sid is None:
                    return self._send(400, {"error": "to_shell_id must be an integer"})
                dk = (body.get("dedupe_key") or "").strip() or None
                wake = body.get("wake", False)
                if not isinstance(wake, bool):
                    return self._send(400, {"error": "wake must be a boolean"})
                if wake:
                    return self._send_shell_wake(con, sid, int(to_sid), msg, kind, dk)
                # Idempotent send (#333): a client timeout after the server-side
                # write left the sender unable to tell delivered from lost, and
                # blind resends duplicated fleet-wide. The client stamps each
                # send invocation with a dedupe_key; a resend of the same key
                # returns the original row instead of inserting a twin. The
                # unique index (from_shell_id, dedupe_key) backstops the
                # check-then-insert race.
                if dk is not None:
                    r = con.execute(
                        "SELECT message_id FROM shell_messages "
                        "WHERE from_shell_id=? AND dedupe_key=?", (sid, dk)).fetchone()
                    if r is not None:
                        return self._send(200, {"message_id": r[0], "duplicate": True})
                # Checked after the dedupe lookup so a retry of a delivered send
                # still answers with its original row.
                if not self._recipient_live(con, to_sid):
                    return self._send(404, {
                        "error": f"recipient shell_id {to_sid} unknown or deleted"})
                try:
                    cur = con.execute(
                        "INSERT INTO shell_messages "
                        "(from_shell_id,to_shell_id,body,kind,dedupe_key) "
                        "VALUES (?,?,?,?,?)",
                        (sid, int(to_sid), msg, kind, dk))
                    message_id = cur.lastrowid
                    con.commit()
                except db_driver.IntegrityError:
                    con.rollback()
                    r = con.execute(
                        "SELECT message_id FROM shell_messages "
                        "WHERE from_shell_id=? AND dedupe_key=?", (sid, dk)).fetchone()
                    if r is None:
                        raise
                    return self._send(200, {"message_id": r[0], "duplicate": True})
                return self._send(201, {"message_id": message_id})

            if path == "/_sc/mem/projects":
                shortname = (body.get("shortname") or "").strip()
                title = (body.get("title") or "").strip()
                if not shortname or not title:
                    return self._send(400, {"error": "shortname and title required"})
                try:
                    cur = con.execute(
                        "INSERT INTO projects (shortname, title, purpose, standing, status) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (shortname, title, body.get("purpose"), body.get("standing"),
                         body.get("status") or "active"))
                except db_driver.IntegrityError as e:
                    return self._send(409, {"error": str(e)})
                pid = cur.lastrowid
                con.execute(
                    "INSERT INTO project_shells (project_id, shell_id, role) VALUES (?, ?, ?)",
                    (pid, sid, body.get("role")))
                con.commit()
                return self._send(201, {"project_id": pid, "shortname": shortname})

            if path == "/_sc/mem/oriented":
                con.execute("UPDATE shells SET bootstrapped=1 WHERE shell_id=?", (sid,))
                con.commit()
                return self._send(200, {"ok": True})

            return self._send(404, {"error": "not found"})
        except Exception as e:
            return self._fail(e)
        finally:
            con.close()

    def _mem_patch(self, path: str):
        sid = self._require_shell_auth()
        if sid is None:
            return
        body = self._body()
        parts = path.strip("/").split("/")  # parts[0]='_sc', parts[1]='mem'
        con = db()
        try:
            # PATCH /_sc/mem/identity-entries/{id}/retire
            if len(parts) == 5 and parts[2] == "identity-entries" and parts[4] == "retire":
                eid = int(parts[3])
                if not con.execute(
                        "SELECT 1 FROM shell_identity_entries "
                        "WHERE entry_id=? AND shell_id=? AND is_deleted=0",
                        (eid, sid)).fetchone():
                    return self._send(404, {"error": "no such entry"})
                con.execute(
                    "UPDATE shell_identity_entries SET retired_at=datetime('now') WHERE entry_id=?",
                    (eid,))
                con.commit()
                return self._send(200, {"ok": True})

            # PATCH /_sc/mem/flags/{id}
            # Shared: flags coordinate a project, not one shell's memory — any
            # authenticated shell may resolve/edit any flag. Authorship stays
            # on the row's shell_id (set at open).
            if len(parts) == 4 and parts[2] == "flags":
                fid = int(parts[3])
                management_state = (
                    "management_state"
                    if "management_state" in _flag_columns(con)
                    else "'human' AS management_state"
                )
                target = con.execute(
                        f"SELECT {management_state} FROM flags WHERE flag_id=? "
                        "AND COALESCE(is_deleted,0)=0", (fid,)).fetchone()
                if not target:
                    return self._send(404, {"error": "no such flag"})
                if target["management_state"] == "system":
                    return self._send(409, {"error": {
                        "code": "managed_flag",
                        "message": "runtime advisories can be cleared only by lifecycle evidence",
                        "details": {"flag_id": fid},
                    }})
                if body.get("resolved"):
                    body.setdefault("resolved_date", date.today().isoformat())
                # Append to the description in ONE statement (#288 follow-on).
                # `description` replaces the whole body, so growing a long-lived
                # tracker flag meant fetch → concatenate → rewrite in the
                # client, and two shells doing that concurrently lose one
                # edit. Server-side `||` has no read to lose.
                add = body.pop("append_description", None)
                if add:
                    con.execute(
                        "UPDATE flags SET description = "
                        "COALESCE(description,'') || ? WHERE flag_id=?",
                        (add, fid))
                    con.commit()
                    if not any(c in body for c in FLAG_EDITABLE | {"resolved_date"}):
                        return self._send(200, {"ok": True})
                ok, err = patch_columns(con, "flags", "flag_id", fid, body,
                                        FLAG_EDITABLE | {"resolved_date"})
                return self._send(200 if ok else 400, {"ok": ok, "error": err})

            # PATCH /_sc/mem/roadmap/{id}
            # Shared board (matches the fleet-wide GET /roadmap): any shell may
            # advance a feature it did not author — planner→dev handoff needs
            # this. owning_shell records the author and is left untouched.
            if len(parts) == 4 and parts[2] == "roadmap":
                fid = int(parts[3])
                if not con.execute(
                        "SELECT 1 FROM roadmap WHERE feature_id=?",
                        (fid,)).fetchone():
                    return self._send(404, {"error": "no such feature"})
                # work-stream assignment: shortname|id|none → project_id
                if "project" in body:
                    spec = body.pop("project")
                    if str(spec).lower() in ("none", "-", ""):
                        body["project_id"] = None
                    else:
                        pr = resolve_project(con, spec)
                        if pr is None:
                            return self._send(404, {"error": f"no project '{spec}'"})
                        body["project_id"] = pr["project_id"]
                # dependency set: replace via the cycle-checked helper
                if "blocked_by" in body:
                    ok, err = set_blockers(con, fid, body.pop("blocked_by"))
                    if not ok:
                        return self._send(400, {"ok": False, "error": err})
                    if not body:
                        return self._send(200, {"ok": True})
                ok, err = patch_columns(con, "roadmap", "feature_id", fid,
                                        body, ROADMAP_EDITABLE | {"project_id"})
                return self._send(200 if ok else 400, {"ok": ok, "error": err})

            # PATCH /_sc/mem/projects/{id|shortname}
            if len(parts) == 4 and parts[2] == "projects":
                pr = resolve_project(con, parts[3])
                if pr is None:
                    return self._send(404, {"error": f"no project '{parts[3]}'"})
                ok, err = patch_columns(con, "projects", "project_id", pr["project_id"],
                                        body, {"standing", "status"})
                return self._send(200 if ok else 400, {"ok": ok, "error": err})

            # PATCH /_sc/mem/tasks/{id}
            # Shared: a spec's task plan is collaborative (the builder starts/
            # completes tasks the planner laid in). shell_id records who added
            # the task and is left untouched. 'cancelled' (#342) is the honest
            # terminal state for a task overtaken by a feature split/re-scope;
            # resolution_notes says why (mirrors flag close --notes).
            if len(parts) == 4 and parts[2] == "tasks":
                tid = int(parts[3])
                if not con.execute(
                        "SELECT 1 FROM spec_tasks WHERE task_id=?",
                        (tid,)).fetchone():
                    return self._send(404, {"error": "no such task"})
                if "status" in body and body["status"] not in TASK_STATUSES:
                    return self._send(400, {"error": f"status must be one of "
                                            f"{', '.join(sorted(TASK_STATUSES))}"})
                if "title" in body:
                    # same invariant as task add — an edit may not blank the title
                    body["title"] = (body.get("title") or "").strip()
                    if not body["title"]:
                        return self._send(400, {"error": "title must be non-empty"})
                if body.get("status") == "done":
                    body.setdefault("completed_date", date.today().isoformat())
                ok, err = patch_columns(con, "spec_tasks", "task_id", tid,
                                        body, {"status", "title", "description",
                                               "completed_date", "resolution_notes"})
                return self._send(200 if ok else 400, {"ok": ok, "error": err})

            # PATCH /_sc/mem/docs/{id}/feature — move one active spec while
            # preserving its identity and plan. This must precede the bare
            # /docs/{id} check.
            if len(parts) == 5 and parts[2] == "docs" and parts[4] == "feature":
                did = int(parts[3])
                target = body.get("feature_id")
                if target is None:
                    return self._send(400, {"error": "feature_id required"})
                try:
                    target = int(target)
                except (TypeError, ValueError):
                    return self._send(400, {"error": "feature_id must be an integer"})
                result, status, error = move_spec_to_feature(con, did, target)
                if error:
                    return self._send(status, {"ok": False, "error": error})
                return self._send(200, {
                    "ok": True,
                    **result,
                    "serialize": serialize_doc_write(),
                })

            # PATCH /_sc/mem/docs/{id}/retire — must precede the bare /docs/{id}
            # check. Shared authority, exactly like freeze: any shell may retire
            # any document. Writes only the three retirement columns, so a frozen
            # row's title/body/frozen/frozen_date are untouched.
            if len(parts) == 5 and parts[2] == "docs" and parts[4] == "retire":
                did = int(parts[3])
                # ABSENT when the key is missing, so a replayed bare retire —
                # and a malformed or empty body — can never clear a pointer an
                # earlier call wrote. An explicit null still clears.
                result, status, error = retire_document(
                    con, did,
                    body["superseded_by"] if "superseded_by" in body else ABSENT,
                    bool(body.get("undo")),
                )
                if error:
                    return self._send(status, {"ok": False, "error": error})
                return self._send(200, {
                    "ok": True,
                    **result,
                    "serialize": serialize_doc_write(),
                })

            # PATCH /_sc/mem/docs/{id}/freeze — must precede the bare /docs/{id} check
            # Shared: specs/docs are collaborative (matches the fleet-wide GET
            # /documents); any shell may freeze/edit regardless of the feature's
            # authoring shell.
            if len(parts) == 5 and parts[2] == "docs" and parts[4] == "freeze":
                did = int(parts[3])
                r = con.execute(
                    "SELECT frozen FROM documents WHERE document_id=?",
                    (did,)).fetchone()
                if r is None:
                    return self._send(404, {"error": "no such document"})
                if r[0]:
                    # Idempotent (SC-013): a retry after an ambiguous timeout —
                    # the freeze committed but the response was lost — must read
                    # as the success it was, not a 409. The re-serialize also
                    # heals any drift a lost post-freeze serialize left behind.
                    return self._send(200, {"ok": True, "already_frozen": True,
                                            "serialize": serialize_doc_write()})
                con.execute(
                    "UPDATE documents SET frozen=1, frozen_date=date('now') WHERE document_id=?",
                    (did,))
                con.commit()
                return self._send(200, {
                    "ok": True,
                    "serialize": serialize_doc_write(),
                })

            # PATCH /_sc/mem/docs/{id}
            if len(parts) == 4 and parts[2] == "docs":
                did = int(parts[3])
                ok, err = patch_document(
                    con,
                    did,
                    body,
                    editor_surface="shell_api",
                    editor_shell_id=sid,
                )
                if not ok:
                    return self._send(
                        _document_patch_status(err), {"ok": ok, "error": err})
                return self._send(200, {
                    "ok": ok,
                    "serialize": serialize_doc_write(),
                })

            # PATCH /_sc/mem/messages/{id}/read
            if len(parts) == 5 and parts[2] == "messages" and parts[4] == "read":
                mid = int(parts[3])
                if not con.execute(
                        "SELECT 1 FROM shell_messages WHERE message_id=? "
                        "AND to_shell_id=? "
                        "AND kind IN ('shell','task','result')",
                        (mid, sid)).fetchone():
                    return self._send(404, {"error": "no such message"})
                con.execute(
                    "UPDATE shell_messages SET read_at=datetime('now') WHERE message_id=?",
                    (mid,))
                con.commit()
                return self._send(200, {"ok": True})

            return self._send(404, {"error": "not found"})
        except ValueError:
            return self._send(400, {"error": "invalid id"})
        except Exception as e:
            return self._fail(e)
        finally:
            con.close()

    # -- static + GET --

    def _serve_vendor(self, path: str):
        """GET/HEAD a vendored asset, resolved against the tree as it is NOW.

        Headers match the shell files': `no-cache` plus a content-derived
        ETag, and the same 304. The tag is computed over raw bytes, which is
        byte-identical to the text path for the current vendor set, so nothing
        re-downloads on rollout.
        """
        hit, ctype_or_reason = _resolve_vendor(unquote(path[len("/vendor/"):]))
        if hit is None:
            # Name the gate. The old two 404 shapes (JSON route-miss vs
            # `not built`) were what made the outage diagnosable at all, and a
            # per-request resolver collapses that distinction — so replace it
            # deliberately rather than losing it. Loopback-only surface: the
            # reason costs nothing and is half of what this route is for.
            return self._send(404, ctype_or_reason, "text/plain")
        data = hit.read_bytes()
        headers = {
            "Cache-Control": "no-cache",
            "ETag": '"%s"' % hashlib.sha256(data).hexdigest()[:32],
        }
        if self._if_none_match(headers["ETag"]):
            return self._not_modified(headers)
        return self._send(200, data, ctype_or_reason, headers=headers)

    def _serve_local_file(self, path: str):
        """GET one on-disk file a shell linked in chat (`_LOCAL_FILE_TYPES`).
        The path after the prefix is absolute, so a page's relative links
        resolve to its sibling files through this same route. The path is
        re-read with `urlsplit`: `urlparse` drops everything after a `;` in
        the last segment, so `asset;v2.png` would have named `asset`."""
        path = urlsplit(self.path).path
        data, ctype_or_reason = _read_local_file(
            unquote(path[len("/api/local-file"):]))
        if data is None:
            return self._send(404, ctype_or_reason, "text/plain")
        return self._send(200, data, ctype_or_reason, headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": _LOCAL_FILE_CSP,
            "X-Content-Type-Options": "nosniff",
        })

    def do_HEAD(self):
        """Vendored assets answer HEAD; everything else keeps the 405.

        The app shell probes its own `<script src="/vendor/…">` tags with HEAD
        to tell "not executed yet" from "the floor cannot serve this build"
        (spec #48). Against a server that 405s the method, every healthy
        script reads as a broken floor — the probe would manufacture exactly
        the dishonest report it exists to replace. HEAD on the API is not a
        contract this server offers, so the narrow route is the whole fix.
        """
        path = urlparse(self.path).path
        if not path.startswith("/vendor/"):
            # Same body the shim's send_error would have produced, sent the
            # way HEAD requires: headers only, no bytes after them.
            return self._send(405, {"error": "method not allowed"})
        return self._serve_vendor(path)

    def do_GET(self):
        path = urlparse(self.path).path
        if path.startswith("/vendor/"):
            return self._serve_vendor(path)
        if path in _STATIC:
            fname, ctype = _STATIC[path]
            f = UI_DIR / fname
            if not f.exists():
                return self._send(404, "not built", "text/plain")
            text = f.read_text()
            # Freshness (spec #43 U3): `no-cache` means revalidate, not
            # don't-store — every navigation asks, and the ETag answers 304
            # from the client's own copy when nothing changed. Without this a
            # heuristically-cached app.js survived an engine update until the
            # operator hard-refreshed, which is what issue 3 actually was.
            # Content-derived, so a rebuild that produces identical bytes
            # still revalidates cheaply.
            headers = {
                "Cache-Control": "no-cache",
                "ETag": '"%s"' % hashlib.sha256(text.encode()).hexdigest()[:32],
            }
            # Restrictive CSP on the app shell (spec #20 Security): vendored
            # scripts/styles + same-origin connections only, no inline script.
            if fname in _PAGES:
                headers["Content-Security-Policy"] = _CSP
            if fname == "index.html":
                # Loading the app is "use": re-issue the session cookie with a
                # fresh lifetime (the engine never expires a session; a
                # browser drops a cookie after about 400 days).
                headers.update(browser_gate.renewal_headers(self.headers))
            if self._if_none_match(headers["ETag"]):
                return self._not_modified(headers)
            return self._send(200, text, ctype, headers=headers)
        if path in ("/_sc/model-routes", "/_sc/skills"):
            return self._shell_catalog_get(path)
        if path == "/_sc/context":
            return self._context_get()
        if path in ('/_sc/runs', '/api/runs') or path.startswith(('/_sc/runs/', '/api/runs/')):
            return self._runs_request(path)
        if path.startswith("/_sc/mem/"):
            return self._mem_get(path)
        if path.startswith("/_sc/sprint/"):
            return self._sprint_get(path)
        if not path.startswith("/api/"):
            return self._send(404, {"error": "not found"})
        if path.startswith("/api/local-file/"):
            return self._serve_local_file(path)
        # git-hygiene is a live filesystem/git read — no DB, computed on demand
        # (the UI refresh button is the only trigger). `?fetch=1` does the network
        # fetch for accurate behind-counts + fresh PR state; the default skips it
        # so the initial tab load is snappy.
        if urlparse(self.path).path == "/api/git-state":
            q = parse_qs(urlparse(self.path).query)
            fetch = q.get("fetch", ["0"])[0] in ("1", "true", "yes")
            try:
                state = git_hygiene.compute(fetch=fetch)
                # A subagent's worktree is named for its run, not for a shell:
                # say which run it is and which shell launched it.
                from runs import RunStore
                con = db()
                try:
                    RunStore(con, ENGINE).label_worktrees(state["worktrees"])
                finally:
                    con.close()
                return self._send(200, state)
            except Exception as e:
                return self._fail(e)
        # Rolling webapp event log — no DB, just the last LOG_MAX_EVENTS events.
        # Newest-first for the reader; reachable from the browser/curl so you don't
        # have to shell into the sandbox to see what a publish/snapshot did.
        if path == "/api/logs":
            return self._send(200, {"events": list(reversed(read_log())),
                                    "max": LOG_MAX_EVENTS})
        if path == "/api/auth/status":
            # Open (browser_gate.OPEN_ROUTES): what the sign-in page needs
            # before anyone is signed in. No secret. The authority is
            # the host engine-ops service; a signed-in caller also has its
            # cookie renewed.
            try:
                payload = browser_gate.auth_status(
                    self.path, self.headers, engine_ops.discovery(
                        in_container() or bool(os.environ.get("SC_SANDBOX"))),
                    _active_user)
            except Exception as e:
                return self._fail(e)
            headers = {"Cache-Control": "no-store"}
            if payload["signed_in"]:
                headers.update(browser_gate.renewal_headers(self.headers))
            return self._send(200, payload, headers=headers)
        if path == "/api/models":
            q = parse_qs(urlparse(self.path).query)
            try:
                catalog = model_catalog.catalog(
                    refresh=q.get("refresh", ["0"])[0] in ("1", "true"),
                    connection_factory=db)
                if any(
                    (catalog.get("harnesses", {}).get(harness) or {}).get("models")
                    for harness in route_bindings.VERSION_KEYED_HARNESSES
                ):
                    con = db()
                    try:
                        catalog = model_route_previews(con, catalog)
                    finally:
                        con.close()
                return self._send(200, catalog)
            except Exception as e:
                return self._fail(e)
        con = db()
        try:
            if path == "/api/health":
                return self._send(200, health_payload())
            if path == "/api/shells":
                # repo_root rides along for the browser chat rail: admin
                # shells are CLI-only there, and the notice shows the exact
                # `cd <repo_root> && subfloor enter <shortname>` to run instead.
                return self._send(200, {"shells": get_shells(con),
                                        "repo_root": str(REPO_ROOT)})
            if path == "/api/shell-templates":
                return self._send(200, {"templates": shell_factory.flavors()})
            if path == "/api/flavor-defaults":
                return self._send(200, get_flavor_defaults(con))
            if path == "/api/harnesses/compaction" or (
                    path.startswith("/api/harnesses/")
                    and path.endswith("/compaction-data")):
                return self._harness_compaction(con, path)
            if path.startswith("/api/shells/"):
                sid = int(path.rsplit("/", 1)[1])
                shell = get_shell(con, sid)
                return self._send(200 if shell else 404,
                                  shell or {"error": "no such shell"})
            if path == "/api/skills":
                return self._send(200, get_skills(con))
            if path.startswith("/api/skills/"):
                kid = int(path.rsplit("/", 1)[1])
                r = con.execute(
                    "SELECT skill_id, name, description, category, command, "
                    "common, content FROM skills WHERE skill_id=? AND is_deleted=0",
                    (kid,)).fetchone()
                if r is None:
                    return self._send(404, {"error": "no such skill"})
                return self._send(200, tag_origin([dict(r)])[0])
            if path == "/api/roadmap":
                return self._send(200, get_roadmap(con))
            if path == "/api/sprints":
                if not self._require_browser_operator(con):
                    return None
                q = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                try:
                    result = sprint_board.SprintBoardProjection(con).list_sprints(
                        lifecycle=q.get("lifecycle", [None])[0],
                        limit=sprint_board.parse_limit(q.get("limit", [None])[0]),
                        cursor=q.get("cursor", [None])[0],
                    )
                except Exception as exc:
                    return self._sprint_board_error(exc)
                return self._send(200, result)
            if path.startswith("/api/sprints/"):
                if not self._require_browser_operator(con):
                    return None
                parts = path.strip("/").split("/")
                try:
                    if len(parts) not in {3, 4, 5}:
                        raise sprint_board.ProjectionError(
                            404, "not_found", "resource not found"
                        )
                    sprint_id = int(parts[2])
                    if sprint_id <= 0:
                        raise ValueError
                except ValueError:
                    return self._send(404, {"error": {
                        "code": "sprint_not_found",
                        "message": "Sprint not found",
                        "details": {},
                    }})
                q = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                projection = sprint_board.SprintBoardProjection(con)
                try:
                    if len(parts) == 5 and parts[3] == "spec-revisions":
                        try:
                            document_id = int(parts[4])
                            if document_id <= 0:
                                raise ValueError
                        except ValueError as exc:
                            raise sprint_board.ProjectionError(
                                422,
                                "validation_error",
                                "document_id must be a positive integer",
                                {"document_id": parts[4]},
                            ) from exc
                        if con.execute(
                            "SELECT 1 FROM sprints WHERE sprint_id=?", (sprint_id,)
                        ).fetchone() is None:
                            raise sprint_board.ProjectionError(
                                404, "sprint_not_found", "Sprint not found"
                            )
                        try:
                            result = sprint_domain.SprintSpecRevisionStore(con).read(
                                sprint_id, document_id, fnb=True
                            )
                        except KeyError as exc:
                            raise sprint_board.ProjectionError(
                                404,
                                "spec_revision_not_found",
                                "governing revision not found",
                                {
                                    "sprint_id": sprint_id,
                                    "document_id": document_id,
                                },
                            ) from exc
                    elif len(parts) == 3:
                        result = projection.board(sprint_id)
                    elif parts[3] == "events":
                        result = projection.events(
                            sprint_id,
                            limit=sprint_board.parse_limit(q.get("limit", [None])[0]),
                            cursor=q.get("cursor", [None])[0],
                            work_unit_id=sprint_board.parse_work_unit_id(
                                q.get("work_unit_id", [None])[0]
                            ),
                        )
                    elif parts[3] == "summaries":
                        result = projection.summaries(
                            sprint_id,
                            limit=sprint_board.parse_limit(q.get("limit", [None])[0]),
                            cursor=q.get("cursor", [None])[0],
                            work_unit_id=sprint_board.parse_work_unit_id(
                                q.get("work_unit_id", [None])[0]
                            ),
                        )
                    else:
                        raise sprint_board.ProjectionError(
                            404, "not_found", "resource not found"
                        )
                except sprint_domain.BoundRevisionUnavailable as exc:
                    details = dict(exc.details)
                    code = str(details.pop("code"))
                    return self._send(409, {"error": {
                        "code": code,
                        "message": str(exc),
                        "details": details,
                    }})
                except Exception as exc:
                    return self._sprint_board_error(exc)
                return self._send(200, result)
            if path == "/api/docs":
                return self._send(200, get_docs(con))
            if path == "/api/dependencies":
                return self._send(200, get_dependencies())
            if path.startswith("/api/documents/"):
                parts = path.strip("/").split("/")   # api documents {id} [open]
                did = int(parts[2])
                if len(parts) == 4 and parts[3] == "open":
                    r = con.execute("SELECT body FROM documents WHERE document_id=?",
                                    (did,)).fetchone()
                    if r is None:
                        return self._send(404, {"error": "no such document"})
                    return self._redirect(mdc_url(r["body"]))
                r = con.execute("SELECT * FROM documents WHERE document_id=?",
                                (did,)).fetchone()
                return self._send(200 if r else 404,
                                  dict(r) if r else {"error": "no such document"})
            if path == "/api/flags":
                return self._send(200, get_flags(con))
            if path == "/api/analytics/sessions":
                q = parse_qs(urlparse(self.path).query)
                return self._send(200, get_analytics_sessions(con, q))
            if path == "/api/analytics/tokens":
                q = parse_qs(urlparse(self.path).query)
                return self._send(200, get_analytics_tokens(con, q))
            if path == "/api/analytics/usage":
                q = parse_qs(urlparse(self.path).query)
                return self._send(200, get_analytics_usage(con, q))
            if path == "/api/analytics/filters":
                return self._send(200, get_analytics_filters(con))
            if path == "/api/analytics/quota":
                # Arrival at #analytics-quota, or the settings drawer's Tokens
                # section opening. Probes only when this process's last probe
                # ATTEMPT is older than the TTL — never at boot, never on a
                # timer, never from the Token Analytics section.
                return self._send(200, get_analytics_quota(con))
            if path == "/api/scripts":
                return self._send(200, {"scripts": script_list()})
            if path == "/api/services":
                # The Scripts page's Services panel: configured / running /
                # persistent per broker + sidecar. Status reads work from the
                # host and the sandbox alike (bind-mounted sockets).
                return self._send(200, services_mod.list_services())
            if path == "/api/vm":
                return self._send(200, {"vm": vm_mod.read()})
            if path == "/api/browser":
                if not self._require_browser_operator(
                        con, "browser configuration",
                        confusion=BROWSER_OWNERSHIP_CONFUSION):
                    return
                return self._send(200, {**browser_mod.status(), "config": browser_mod.read(),
                    "defaults": browser_mod.defaults()})
            if path == "/api/engine-ops":
                # Where the host-side engine-ops service is, and whether it
                # answers. The browser calls that service directly; this API
                # runs none of its verbs (spec #270 Engine controls).
                if not self._require_browser_operator(con, "engine operations"):
                    return
                return self._send(200, engine_ops.discovery(
                    in_container() or bool(os.environ.get("SC_SANDBOX"))))
            if path == "/api/engine-ops/update-check":
                # Whether `./sc update` would move the engine: the Engine
                # drawer's update badge. Read-only git, cached per ref.
                if not self._require_browser_operator(con, "engine operations"):
                    return
                return self._send(200, engine_update.check())
            if path == "/api/engine-ops/harness-versions":
                # Drawer demand only. The fixed, bounded probes observe this
                # review runtime, including the still-running Docker image.
                if not self._require_browser_operator(con, "engine operations"):
                    return
                version_probe = model_catalog.harness_versions
                with ThreadPoolExecutor(max_workers=len(version_probe.HARNESSES)) as pool:
                    observed = dict(zip(version_probe.HARNESSES,
                                        pool.map(version_probe.probe, version_probe.HARNESSES)))
                return self._send(200, {
                    "versions": observed,
                    "runtime": model_catalog.harness_versions.runtime_scope()["runtime"],
                })
            if path == "/api/web-search":
                # Status only — configured / provider / last-four hint / when.
                # The key itself never crosses this boundary (doc #215).
                if not self._require_browser_operator(con, "web search config"):
                    return
                return self._send(200, web_search_mod.status())
            if path in ("/api/ts", "/api/pm2"):
                # The operator's host-private policy. In the sandbox only its
                # broker can read it.
                key = path.rsplit("/", 1)[1]
                mod = ts_mod if key == "ts" else pm2_mod
                if not os.environ.get("SC_SANDBOX"):
                    return self._send(200, {key: mod.read()})
                try:
                    return self._send(200, {key: mod.broker_call("GET", f"/{key}").get(key)})
                except ConnectionError:
                    return self._send(503, {
                        "ok": False,
                        "output": f"the {key} policy is read through the host "
                                  f"{key}-broker; start it with ./sc {key}-broker-up "
                                  "on the host."})
            if path == "/api/ts/status":
                # Live tailnet view. Needs the host node, so proxy to the
                # ts-broker in the sandbox; call directly on the no-docker host.
                if os.environ.get("SC_SANDBOX"):
                    try:
                        return self._send(200, ts_mod.broker_call("GET", "/status"))
                    except ConnectionError:
                        return self._send(503, {
                            "ok": False,
                            "output": "tailnet status needs the host ts-broker — "
                                      "start it with `./sc ts-broker-up` on the host."})
                return self._send(200, ts_mod.do_status())
            if path == "/api/pm2/status":
                # Live process view. Needs the host's pm2, so proxy to the
                # pm2-broker in the sandbox; call directly on the no-docker host.
                if os.environ.get("SC_SANDBOX"):
                    try:
                        return self._send(200, pm2_mod.broker_call("GET", "/status"))
                    except ConnectionError:
                        return self._send(503, {
                            "ok": False,
                            "output": "pm2 status needs the host pm2-broker — "
                                      "start it with `./sc pm2-broker-up` on the host."})
                return self._send(200, pm2_mod.do_status())
            return self._send(404, {"error": "not found"})
        except Exception as e:
            return self._fail(e)
        finally:
            con.close()

    def do_POST(self):
        path = urlparse(self.path).path
        if path.startswith("/_sc/skills/"):
            # Planner-owned fork-local skill catalogue, retire/unretire included
            # (PUT /_sc/skills/retire/{name} routes to the same Planner check).
            try:
                return self._skills_mutation_post(path, self._body())
            except Exception as exc:  # noqa: BLE001 — _fail handles reporting
                return self._fail(exc)
        if path in ('/_sc/runs', '/api/runs') or path.startswith(('/_sc/runs/', '/api/runs/')):
            return self._runs_request(path, post=True)
        if path.startswith("/_sc/mem/"):
            return self._mem_post(path, self._body())
        if path.startswith("/_sc/sprint/"):
            return self._sprint_post(path, self._body())
        if path == "/_sc/browser":
            return self._browser_shell_post(self._body())
        if path == "/_sc/search":
            return self._search_post(self._body())
        con = db()
        try:
            if path == "/api/harnesses/claude/conversion/verify":
                if not self._require_browser_operator(con, "harness conversion verification"):
                    return
                if not self._require_browser_mutation_origin("harness conversion verification"):
                    return
                return self._send(200, seat_conversion.ensure(force=True))
            if path == "/api/browser":
                if not self._require_browser_operator(
                        con, "browser configuration",
                        confusion=BROWSER_OWNERSHIP_CONFUSION):
                    return
                if not self._require_browser_mutation_origin("browser configuration changes"):
                    return
                body = self._body()
                action = body.get('action')
                try:
                    if action == 'validate':
                        result = browser_mod.link(body.get('config', {}), save=False)
                    elif action == 'link':
                        result = browser_mod.link(body.get('config', {}))
                        browser_mod.set_grants(con, True)
                    elif action in ('doctor', 'open', 'arm', 'disarm', 'up', 'down', 'disable'):
                        result = browser_mod.operate(action)
                        if action == 'disable':
                            browser_mod.set_grants(con, False)
                    else:
                        return self._send(400, {'error': 'unknown browser action'})
                except (ValueError, OSError, subprocess.SubprocessError) as exc:
                    return self._send(400, {'state': 'failed', 'error': str(exc)})
                return self._send(200, result)
            if path == "/api/web-search/validate":
                # Test-before-save: probe Tavily with the IN-PROGRESS key (or
                # the stored one when none is supplied). A failed probe is a
                # normal result the UI renders red — 200 with {ok:false}.
                if not self._require_browser_operator(con, "web search config"):
                    return
                candidate = self._body().get("api_key")
                if candidate is not None and not isinstance(candidate, str):
                    return self._send(400, {"error": "api_key must be a string"})
                return self._send(200, web_search_mod.validate(candidate))
            if path == "/api/flags":
                fid, err = create_flag(con, self._body())
                return self._send(400 if err else 201,
                                  {"error": err} if err else {"flag_id": fid})
            if path == "/api/projects":
                proj, err = create_project(con, self._body())
                return self._send(400 if err else 201,
                                  {"error": err} if err else proj)
            # POST /api/shells/{id}/inbox/drain  {through_message_id}
            parts = path.split("/")
            if (len(parts) == 6 and parts[1:3] == ["api", "shells"]
                    and parts[3].isdigit() and parts[4:] == ["inbox", "drain"]):
                if not self._require_browser_operator(con, "inbox drain"):
                    return
                if not self._require_browser_mutation_origin("inbox drains"):
                    return
                sid = int(parts[3])
                through = self._body().get("through_message_id")
                if isinstance(through, bool) or not isinstance(through, int):
                    return self._send(400, {"error": "through_message_id must be an integer"})
                if not con.execute(
                        "SELECT 1 FROM shells WHERE shell_id=? "
                        "AND COALESCE(is_deleted,0)=0", (sid,)).fetchone():
                    return self._send(404, {"error": "no such shell"})
                return self._send(200, drain_shell_inbox(con, sid, through))
            if path == "/api/shells":
                body = self._body()
                if not body.get("name") or "flavor" not in body:
                    return self._send(400, {"error": "name and shell type required"})
                flavor = body.get("flavor") or None
                try:
                    sid = shell_factory.create_shell(
                        con, flavor=flavor, name=body["name"],
                        shortname=body.get("shortname"), partner=body.get("partner"))
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                con.commit()
                sn = con.execute(
                    "SELECT shortname FROM shells WHERE shell_id=?", (sid,)).fetchone()[0]
                return self._send(201, {"shell_id": sid, "shortname": sn})
            if path == "/api/flavor-defaults":
                ok, err = set_flavor_default(con, self._body())
                if ok:
                    return self._send(200, {"ok": True})
                status = 422 if err["code"] in {
                    "invalid_model_route",
                    "unsupported_thinking_level",
                    "thinking_evidence_missing",
                    "thinking_evidence_stale",
                    "route_unavailable",
                } else 400
                return self._send(status, {"error": err})
            if path == "/api/analytics/sweep":
                # GUI Analytics tab load — incremental, so steady-state is
                # cheap; sweep opens its own connection.
                return self._send(200, analytics.sweep(quiet=True))
            if path == "/api/analytics/quota/probe":
                # The refresh button — always re-probes, TTL or not.
                return self._send(200, get_analytics_quota(con, force=True))
            if path == "/api/snapshot":
                try:
                    with _CONTENT_WRITE_LOCK:
                        out = run_snapshot_render()
                except Exception as e:
                    # run_snapshot_render raises on a failed serialize/render; log
                    # the failure before re-raising so it's in the rolling log too.
                    log_event("snapshot", ok=False, detail=str(e))
                    raise
                log_event("snapshot", ok=True, detail=out)
                return self._send(200, {"output": out})
            if path == "/api/publish":
                return self._send(410, {
                    "error": {
                        "code": "publish_retired",
                        "message": "Git publication of generated artifacts is "
                        "retired; use /api/snapshot to save locally",
                        "details": {},
                    }
                })
            if path.startswith("/api/scripts/"):
                script_key = path.rsplit("/", 1)[1]
                if script_key == "snapshot":
                    with _CONTENT_WRITE_LOCK, artifact_policy.content_write_lock():
                        r = run_script(script_key)
                else:
                    r = run_script(script_key)
                if r is None:
                    return self._send(404, {"error": "no such script"})
                return self._send(200 if r["ok"] else 500, r)
            if path.startswith("/api/services/"):
                # /api/services/<key>/<up|down|install|uninstall> — one fixed
                # dispatcher verb per (key, action); the body may carry
                # {"init": true} for the sidecar's enable-and-start. Refused in
                # the sandbox with the host command (brokers are host processes).
                parts = path.split("/")
                if len(parts) != 5:
                    return self._send(404, {"error": "not found"})
                r = services_mod.run(parts[3], parts[4],
                                     init=bool(self._body().get("init")))
                if r is None:
                    return self._send(404, {"error": "no such service or action"})
                if r["code"] == "host_required":
                    return self._send(503, r)
                if r["code"] == "not_configured":
                    return self._send(409, r)
                return self._send(200 if r["ok"] else 500, r)
            if path.startswith("/api/vm/validate/"):
                # Run ONE live check against the candidate config in the body, so
                # the wizard can test-before-save. A failed check is a normal
                # result the UI renders red — 200 with {ok:false}, not an error.
                #
                # The checks run virsh/ssh, which only work on the HOST. In the
                # sandbox we can't reach the VM, so proxy to the host vm-broker
                # over its unix socket; on the no-docker host path, call directly.
                check = path.rsplit("/", 1)[1]
                cfg = self._body().get("vm") or {}
                if os.environ.get("SC_SANDBOX"):
                    try:
                        r = vm_mod.broker_call("POST", f"/validate/{check}", {"vm": cfg})
                    except ConnectionError:
                        return self._send(503, {
                            "ok": False, "check": check,
                            "output": "live checks need the host vm-broker — start it "
                                      "with `./sc vm-broker-up` on the host, then retry."})
                    if r.get("error") == "no such check":
                        return self._send(404, {"error": "no such check"})
                    return self._send(200, r)
                r = vm_mod.validate(check, cfg)
                if r is None:
                    return self._send(404, {"error": "no such check"})
                return self._send(200, r)
            if path.startswith("/api/ts/validate/"):
                # One live tailnet check against the operator's saved policy;
                # a candidate block is refused (decision #479). The checks run
                # the tailscale CLI, which only works on the HOST; in the
                # sandbox, proxy to the ts-broker.
                check = path.rsplit("/", 1)[1]
                if "ts" in self._body():
                    return self._send(403, _POLICY_HOST_ONLY)
                if os.environ.get("SC_SANDBOX"):
                    try:
                        r = ts_mod.broker_call("POST", f"/validate/{check}", {})
                    except ConnectionError:
                        return self._send(503, {
                            "ok": False, "check": check,
                            "output": "live checks need the host ts-broker — start it "
                                      "with `./sc ts-broker-up` on the host, then retry."})
                    if r.get("error") == "no such check":
                        return self._send(404, {"error": "no such check"})
                    return self._send(200, r)
                cfg = ts_mod.read()
                if not cfg:
                    return self._send(200, {"ok": False, "check": check,
                                            "output": broker_policy_mod.unconfigured("ts")})
                r = ts_mod.validate(check, cfg)
                if r is None:
                    return self._send(404, {"error": "no such check"})
                return self._send(200, r)
            if path.startswith("/api/pm2/validate/"):
                # One live check against the operator's saved policy; a
                # candidate block is refused (decision #479). The checks run
                # pm2 + fetch the app's local port, which only work on the
                # HOST; in the sandbox, proxy to the pm2-broker. Mirror of ts.
                check = path.rsplit("/", 1)[1]
                if "pm2" in self._body():
                    return self._send(403, _POLICY_HOST_ONLY)
                if os.environ.get("SC_SANDBOX"):
                    try:
                        r = pm2_mod.broker_call("POST", f"/validate/{check}", {})
                    except ConnectionError:
                        return self._send(503, {
                            "ok": False, "check": check,
                            "output": "live checks need the host pm2-broker — start it "
                                      "with `./sc pm2-broker-up` on the host, then retry."})
                    if r.get("error") == "no such check":
                        return self._send(404, {"error": "no such check"})
                    return self._send(200, r)
                cfg = pm2_mod.read()
                if not cfg:
                    return self._send(200, {"ok": False, "check": check,
                                            "output": broker_policy_mod.unconfigured("pm2")})
                r = pm2_mod.validate(check, cfg)
                if r is None:
                    return self._send(404, {"error": "no such check"})
                return self._send(200, r)
            return self._send(404, {"error": "not found"})
        except Exception as e:
            return self._fail(e)
        finally:
            con.close()

    def do_PATCH(self):
        path = urlparse(self.path).path
        if path.startswith("/_sc/mem/"):
            return self._mem_patch(path)
        body = self._body()
        con = db()
        try:
            if path.startswith("/api/sprints/") and path.count("/") == 3:
                if not self._require_browser_operator(con):
                    return None
                if not self._require_browser_mutation_origin():
                    return None
                try:
                    sprint_id = int(path.rsplit("/", 1)[1])
                except ValueError:
                    sprint_id = 0
                if sprint_id <= 0:
                    return self._send(404, {"error": {
                        "code": "sprint_not_found",
                        "message": "Sprint not found",
                        "details": {},
                    }})
                if not isinstance(body, dict):
                    return self._send(422, {"error": {
                        "code": "validation_error",
                        "message": "request body must be a JSON object",
                        "details": {},
                    }})
                unknown = sorted(set(body) - {"lifecycle", "reason"})
                if unknown:
                    return self._send(422, {"error": {
                        "code": "validation_error",
                        "message": "unknown field(s): " + ", ".join(unknown),
                        "details": {"fields": unknown},
                    }})
                target = body.get("lifecycle")
                if target not in {"paused", "armed", "aborted"}:
                    return self._send(422, {"error": {
                        "code": "validation_error",
                        "message": "lifecycle must be paused, armed, or aborted",
                        "details": {"field": "lifecycle"},
                    }})
                reason = body.get("reason")
                if not isinstance(reason, str) or not reason.strip():
                    return self._send(422, {"error": {
                        "code": "validation_error",
                        "message": "reason must be a nonblank string",
                        "details": {"field": "reason"},
                    }})
                reason = reason.strip()
                if len(reason) > 2000:
                    return self._send(422, {"error": {
                        "code": "validation_error",
                        "message": "reason must be at most 2000 characters",
                        "details": {"field": "reason"},
                    }})
                try:
                    coordinator = sprint_recovery.SprintRecoveryCoordinator(
                        con, repo_root=REPO_ROOT
                    )
                    actor = sprint_domain.LifecycleActor("fnb")
                    if target == "paused":
                        changed = coordinator.pause(
                            sprint_id, actor, reason=reason
                        ).changed
                    elif target == "armed":
                        changed = coordinator.resume(
                            sprint_id, actor, reason=reason
                        ).changed
                    else:
                        changed = coordinator.abort(
                            sprint_id, actor, reason=reason
                        ).changed
                    sprint = sprint_board.SprintBoardProjection(con).board(sprint_id)["sprint"]
                except Exception as exc:
                    return self._sprint_board_mutation_error(exc)
                return self._send(200, {"changed": changed, "sprint": sprint})
            if path.startswith("/api/shells/") and path.count("/") == 3:
                sid = int(path.rsplit("/", 1)[1])
                ok, err = patch_shell(con, sid, body)
                return self._send(200 if ok else 400, {"ok": ok, "error": err})
            if path.startswith("/api/flags/"):
                fid = int(path.rsplit("/", 1)[1])
                target = con.execute(
                    "SELECT management_state FROM flags WHERE flag_id=? "
                    "AND COALESCE(is_deleted,0)=0",
                    (fid,),
                ).fetchone()
                if target is None:
                    return self._send(404, {"error": "no such flag"})
                if target["management_state"] == "system":
                    return self._send(409, {"error": {
                        "code": "managed_flag",
                        "message": "runtime advisories can be cleared only by lifecycle evidence",
                        "details": {"flag_id": fid},
                    }})
                if body.get("resolved"):
                    from datetime import date
                    body.setdefault("resolved_date", date.today().isoformat())
                ok, err = patch_columns(con, "flags", "flag_id", fid, body,
                                        FLAG_EDITABLE | {"resolved_date"})
                return self._send(200 if ok else 400, {"ok": ok, "error": err})
            if path.startswith("/api/roadmap/"):
                rid = int(path.rsplit("/", 1)[1])
                ok, err = patch_columns(con, "roadmap", "feature_id", rid, body,
                                        ROADMAP_EDITABLE)
                return self._send(200 if ok else 400, {"ok": ok, "error": err})
            if path.startswith("/api/documents/"):
                if not self._require_browser_operator(con):
                    return None
                if not self._require_browser_mutation_origin():
                    return None
                did = int(path.rsplit("/", 1)[1])
                ok, err = patch_document(
                    con, did, body, editor_surface="review_ui"
                )
                return self._send(
                    200 if ok else _document_patch_status(err),
                    {"ok": ok, "error": err})
            return self._send(404, {"error": "not found"})
        except Exception as e:
            return self._fail(e)
        finally:
            con.close()

    def do_PUT(self):
        # grant toggles:
        #   PUT /api/flavors/{flavor}/skills/{skill_id}  {granted: bool}
        #   PUT /api/shells/{id}/skills/{skill_id}        {granted: bool}
        # vm block:     PUT /api/vm  {vm: {...}}  (persists to instance.json)
        # ts / pm2:     PUT /api/ts, PUT /api/pm2 are refused (403): that
        #               policy is host-private, set with the host CLI (#479)
        path = urlparse(self.path).path
        parts = path.strip("/").split("/")
        if len(parts) == 4 and parts[:3] == ["_sc", "skills", "retire"]:
            # PUT /_sc/skills/retire/{name} {retired: bool=true} — the same
            # Planner-owned lane as POST /_sc/skills/{retire|unretire}; one
            # owner, so both routes authorize identically (Feature #91 E3).
            try:
                retired = self._body().get("retired", True)
                if not isinstance(retired, bool):
                    # "false" is truthy; a string must not silently retire.
                    return self._send(400, {"error": "retired must be a JSON boolean"})
                action = "retire" if retired else "unretire"
                return self._skills_mutation_post(
                    f"/_sc/skills/{action}", {"name": unquote(parts[3])})
            except Exception as exc:  # noqa: BLE001
                return self._fail(exc)
        if len(parts) == 4 and parts[:3] == ["_sc", "skills", "assign"]:
            try:
                return self._skills_mutation_assign(self._body())
            except Exception as exc:  # noqa: BLE001
                return self._fail(exc)
        con = db()
        try:
            if len(parts) == 3 and parts[:2] == ["_sc", "runtime-flags"]:
                supplied = self.headers.get(runtime_flags.TOKEN_HEADER, "")
                if not runtime_flags.token_matches(REPO_ROOT, supplied):
                    return self._send(401, runtime_flags.error(
                        "unauthorized",
                        "managed runtime advisory authorization is required",
                    ))
                status, payload = runtime_flags.put_runtime_flag(
                    con, parts[2], self._body()
                )
                return self._send(status, payload)
            if (len(parts) == 4 and parts[:2] == ["api", "harnesses"]
                    and parts[3] == "compaction"):
                return self._harness_compaction(con, path, put=True)
            if len(parts) == 5 and parts[1] == "flavors" and parts[3] == "skills":
                ok, err = set_flavor_grant(
                    con, parts[2], int(parts[4]),
                    bool(self._body().get("granted")))
                if ok:
                    try:
                        skill_projection.reconcile_flavors(con, [parts[2]])
                    except skill_projection.ProjectionError as exc:
                        error = skill_projection.partial_failure_message(
                            f"flavor {parts[2]} skill toggle", exc
                        )
                        return self._send(500, {
                            "ok": False, "committed": True, "error": error,
                        })
                return self._send(200 if ok else 404,
                                  {"ok": ok, "error": err})
            if len(parts) == 5 and parts[1] == "shells" and parts[3] == "skills":
                shell_id = int(parts[2])
                ok, err = set_grant(
                    con, shell_id, int(parts[4]),
                    bool(self._body().get("granted")))
                if ok:
                    try:
                        skill_projection.reconcile_assignment_targets(
                            con, [shell_id]
                        )
                    except skill_projection.ProjectionError as exc:
                        error = skill_projection.partial_failure_message(
                            f"shell {shell_id} skill toggle", exc
                        )
                        return self._send(500, {
                            "ok": False, "committed": True, "error": error,
                        })
                status = 200 if ok else (
                    409 if err and "edit the flavor pack" in err else 404)
                return self._send(status, {"ok": ok, "error": err})
            if path == "/api/vm":
                vm = self._body().get("vm")
                if vm is not None and not isinstance(vm, dict):
                    return self._send(400, {"error": "vm must be an object"})
                return self._send(200, {"ok": True, "vm": vm_mod.write(vm)})
            if path in ("/api/ts", "/api/pm2"):
                return self._send(403, _POLICY_HOST_ONLY)
            if path == "/api/web-search":
                # Set or rotate: replaces the stored key atomically; the next
                # /_sc/search reads the new one. Operator + same-origin only.
                if not self._require_browser_operator(con, "web search config"):
                    return
                if not self._require_browser_mutation_origin("web search config changes"):
                    return
                api_key = self._body().get("api_key")
                if not isinstance(api_key, str):
                    return self._send(400, {"error": "api_key must be a string"})
                try:
                    st = web_search_mod.write(api_key)
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})
                return self._send(200, {"ok": True, **st})
            # PUT /api/roadmap/{id}/blockers  {blocked_by: [ids]} — replace the
            # feature's blocker set (empty list clears it).
            if len(parts) == 4 and parts[1] == "roadmap" and parts[3] == "blockers":
                ok, err = set_blockers(con, int(parts[2]),
                                       self._body().get("blocked_by"))
                return self._send(200 if ok else 400, {"ok": ok, "error": err})
            return self._send(404, {"error": "not found"})
        except Exception as e:
            return self._fail(e)
        finally:
            con.close()

    def do_DELETE(self):
        # DELETE /api/shells/{id} — soft-delete a shell (flip is_deleted=1).
        # Matches the house pattern (skill.py): every read path filters on
        # COALESCE(is_deleted,0)=0, so this hides the shell everywhere without
        # touching its child rows, and frees the admin singleton slot.
        path = urlparse(self.path).path
        con = db()
        try:
            if path == "/api/web-search":
                if not self._require_browser_operator(con, "web search config"):
                    return
                if not self._require_browser_mutation_origin("web search config changes"):
                    return
                return self._send(200, {"ok": True, **web_search_mod.clear()})
            if path.startswith("/api/shells/") and path.count("/") == 3:
                sid = int(path.rsplit("/", 1)[1])
                cur = con.execute(
                    "UPDATE shells SET is_deleted=1 "
                    "WHERE shell_id=? AND COALESCE(is_deleted,0)=0", (sid,))
                con.commit()
                if cur.rowcount == 0:
                    return self._send(404, {"error": "no such shell"})
                return self._send(200, {"ok": True, "shell_id": sid})
            return self._send(404, {"error": "not found"})
        except Exception as e:
            return self._fail(e)
        finally:
            con.close()


# ---------------------------------------------------------------------------
# asyncio transport integration
#
# The stdlib ThreadingHTTPServer loop is replaced by api/transport.py's
# one-port HTTP+WS multiplex. Every existing route below is UNTOUCHED: the
# shim re-hydrates a Handler instance from a parsed request and captures its
# response, so the route logic keeps running exactly as written (now on the
# transport's executor threads instead of ThreadingHTTPServer's threads).

class _ShimHandler(Handler):
    """A Handler driven without a socket: the transport feeds the parsed
    request in, response bytes/status are captured instead of written."""

    def __init__(self, method: str, path: str, headers_raw: str, body: bytes):
        # Deliberately NOT super().__init__ (that would run socket handling).
        self.command = method
        self.path = path
        self.requestline = f"{method} {path} HTTP/1.1"
        self.request_version = "HTTP/1.1"
        self.close_connection = True
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.headers = http.client.parse_headers(io.BytesIO(headers_raw.encode("latin-1")))
        self._shim_status = 200
        self._shim_headers: list = []

    # -- BaseHTTPRequestHandler response plumbing, captured --------------------
    def log_request(self, code="-", size="-"):  # noqa: D102
        pass

    def send_response_only(self, code, message=None):  # noqa: D102
        self._shim_status = code

    def send_header(self, keyword, value):  # noqa: D102
        self._shim_headers.append((keyword, value))

    def end_headers(self):  # noqa: D102
        pass

    def send_error(self, code, message=None, explain=None):
        self._shim_status = code
        self._shim_headers = [("Content-Type", "application/json")]
        self.wfile = io.BytesIO()
        self.wfile.write(json.dumps({"error": message or code}).encode())

    # log_request/log_message already quiet via Handler.log_message.


def _live_shell_token(token: str) -> bool:
    """Whether a Bearer token is a live shell's API key (for the gate)."""
    con = db()
    try:
        return con.execute(
            "SELECT 1 FROM shells WHERE api_key=? AND COALESCE(is_deleted,0)=0",
            (token,)).fetchone() is not None
    finally:
        con.close()


def _active_user(user_id: int) -> bool:
    """Whether a session's user is an active engine user (for the gate)."""
    con = db()
    try:
        return con.execute(
            "SELECT 1 FROM users WHERE user_id=? AND is_active=1",
            (user_id,)).fetchone() is not None
    finally:
        con.close()


def _gate(method: str, path: str, headers_raw: str) -> tuple | None:
    """The sign-in gate's refusal for this request, or None to let it through.

    Fails closed: if the check itself cannot run (the engine DB is busy while
    a session's user or a Bearer's shell is looked up), the request is
    refused with a retryable 503. It is never let through undecided.
    """
    try:
        verdict = browser_gate.authorize(
            method, path, conversation_routes._parse_headers(headers_raw),
            _live_shell_token, _active_user)
    except Exception:  # noqa: BLE001 — undecided is refused
        traceback.print_exc()
        body = b"" if method == "HEAD" else json.dumps(browser_gate.error_payload(
            "gate_unavailable",
            "the sign-in check could not run — retry")).encode()
        return 503, [("Content-Type", "application/json"),
                     ("Cache-Control", "no-store"), ("Retry-After", "2")], body
    return None if verdict.allowed else verdict.response


def dispatch_http(method: str, path: str, headers_raw: str,
                  body: bytes) -> tuple:
    """The transport's HTTP entry: route one request, return
    (status, [(header, value)], body bytes). Focused retained routes go to
    their own modules; everything else runs through the shimmed Handler."""
    # THE gate (Feature #94, spec #271): default deny, decided before any
    # route below is chosen. Nothing above this line answers a request.
    refusal = _gate(method, path, headers_raw)
    if refusal is not None:
        return refusal
    parsed = urlparse(path)
    # Before the review suffix checks below: `urlparse` drops a `;…` from the
    # last segment, so a sibling asset named `review-targets;v2.png` would
    # otherwise be taken for the review API.
    if conversation_routes.is_relative_file(urlsplit(path).path):
        return _serve_conversation_file(method, path, headers_raw)
    if parsed.path == "/api/diagnostics/request-timing":
        return request_timing.handle(method, headers_raw)
    if (
        parsed.path.startswith("/api/review-targets/")
        or parsed.path.startswith("/api/review-observations/")
        or (
            parsed.path.startswith("/api/conversations/")
            and parsed.path.endswith(("/review-targets", "/review-observations"))
        )
    ):
        return review_routes.handle(method, path, headers_raw, body)
    if parsed.path.startswith("/api/conversations"):
        return conversation_routes.handle(method, path, headers_raw, body)
    handler = _ShimHandler(method, path, headers_raw, body)
    try:
        route = getattr(handler, f"do_{method}", None)
        if route is None:
            handler.send_error(405, "method not allowed")
        else:
            route()
    except Exception as exc:  # noqa: BLE001 — mirrors the old server's per-request isolation
        traceback.print_exc()
        handler._shim_status = 500
        handler._shim_headers = [("Content-Type", "application/json")]
        handler.wfile = io.BytesIO(str(exc).encode())
    return (handler._shim_status, handler._shim_headers,
            handler.wfile.getvalue())


async def _ws_unavailable(reader, writer, head_raw: bytes) -> None:
    writer.write(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n"
                 b"Connection: close\r\n\r\n")
    try:
        await writer.drain()
    finally:
        writer.close()


# Filesystem artifacts a container RUNTIME creates inside the container — not
# configuration this process, its operator, or a stray shell can assert. Docker
# writes /.dockerenv; podman and the other OCI runtimes write /run/.containerenv.
_CONTAINER_MARKERS = ("/.dockerenv", "/run/.containerenv")
_PID1_CGROUP = Path("/proc/1/cgroup")


def in_container() -> bool:
    """Positive evidence that this process runs inside a container, observed
    rather than asserted (spec #26, conformance finding SC-149).

    What it checks, in order of trustworthiness: a runtime-created marker file
    (`/.dockerenv`, `/run/.containerenv`), then PID 1's cgroup path naming a
    container runtime — the cgroup-v1-shaped fallback for runtimes that write
    no marker. Both are artifacts of the runtime that built the sandbox.

    What it ESTABLISHES: a container filesystem and cgroup context — this
    process runs inside something a container runtime built. That is NOT a
    distinct network namespace. `--network=host` shares the host's namespace
    and passes every check here, so `0.0.0.0` under this exemption is not
    guaranteed to be the container's own wildcard.

    The loopback boundary therefore rests on an operator PRECONDITION, not on
    a verified property: that the engine was launched by `./sc launch`, which
    publishes `-p 127.0.0.1:PORT:PORT` (`sc:1206-1207`) and does not pass
    `--network=host`. Nothing observable from in here can confirm it — the
    publish mapping is host-side and invisible without the docker socket — and
    a stated assumption is not a verified one. Deliberately do not add a
    namespace probe to close that gap: a check that fails open would be worse
    than an honest narrow one, and claiming more than is verified is the
    defect this replaced (SC-149, then SC-154 one layer up).

    What the check does buy: the exemption now costs a deliberate launch
    outside `./sc launch`, where the `SC_SANDBOX` check it replaces cost an
    `export`.
    """
    if any(os.path.exists(m) for m in _CONTAINER_MARKERS):
        return True
    try:
        cgroup = _PID1_CGROUP.read_text()
    except OSError:
        return False
    return any(tag in cgroup for tag in
               ("/docker/", "/docker-", "containerd", "/lxc/", "kubepods"))


def require_loopback_bind(bind: str) -> None:
    """Spec #26 Failure Modes: a non-loopback bind refuses to start, because
    the Interface hands a browser session to anything that can present an
    allowed `Host` and a same-origin `Origin` — headers a REMOTE client
    chooses freely. On a host, a non-loopback bind therefore turns automatic
    minting into remote authority, and no other fence stands behind it.

    The sandbox is the one legitimate non-loopback bind: `./sc launch` sets
    SC_BIND=0.0.0.0 (`sc:1198`) so docker can publish the port, and the
    boundary is the `-p 127.0.0.1:PORT:PORT` mapping (`sc:1206-1207`) —
    loopback-only on the host provided that is how the container was launched,
    which is a precondition this process cannot check (see `in_container()`).
    Refusing 0.0.0.0 unconditionally would make the sandbox unlaunchable while
    removing no real exposure.

    That exception is gated on `in_container()`, NOT on SC_SANDBOX. The
    original amendment keyed it on the env var and conformance finding SC-149
    was right to reject it: an environment variable is a CLAIM that a boundary
    exists, and setting `SC_SANDBOX=1` does not create a publish mapping, so
    `SC_SANDBOX=1 SC_BIND=0.0.0.0` on a bare host opened a listener the spec
    asserted was fenced. Where the boundary cannot be positively observed, the
    refusal applies — see `in_container()` for exactly how far the observation
    reaches.
    """
    host = (bind or "").strip().strip("[]")
    if host.lower() == "localhost":
        return
    try:
        if ipaddress.ip_address(host).is_loopback:
            return
    except ValueError:
        pass
    if in_container():
        return
    sys.exit(
        f"server: refusing to start — SC_BIND={bind!r} is not a loopback "
        "address and this process is not in a container (spec #26). The "
        "Interface mints a browser session for any caller that can set Host "
        "and Origin, so a non-loopback bind would expose it to the network. "
        "Unset SC_BIND or set it to 127.0.0.1. SC_SANDBOX no longer grants "
        "this exception — it is a claim, not a boundary. Remote access needs "
        "a separately authenticated boundary (e.g. a tailnet), not a wider "
        "bind."
    )


# Every port this process's listening sockets actually hold, reported by the
# transport once it is bound (`_on_bound`). Not the port that was asked for,
# and not always one: `--port 0` asks the kernel to choose, and on a
# dual-stack bind (`SC_BIND=localhost`) it chooses one for IPv4 and another
# for IPv6. Empty until the bind. The engine CLI credential is published
# under each of these ports and no other.
_LISTEN_PORTS: tuple[int, ...] = ()


def _on_bound(ports) -> None:
    """The transport's `on_bound`: the ports the listening sockets hold."""
    global _LISTEN_PORTS
    _LISTEN_PORTS = tuple(ports)


def publish_cli_credential() -> None:
    """Publish this process's engine CLI token, owner-only, under run/, as
    the credential of every port it bound.

    Called only after the listener is bound, and keyed by port, so the file
    for a port always names the token of the server holding it. The same
    token goes under each port this server holds: a caller reaches one server
    whichever of its sockets it calls. A second server of this checkout on
    another port publishes its own file and does not touch these. Nothing
    removes a file, at startup or at shutdown: another port's may belong to a
    live server, and a token with no server behind it opens nothing.

    Loud, and not fatal, whatever goes wrong, and port by port: one port's
    failure does not stop the next port's file, and none of them stops the
    server. With no token published for a port the CLI routes still take a
    shell token, and `./sc snapshot` says that no credential is published
    for that port.
    """
    token, ports = browser_gate.CLI_TOKEN, _LISTEN_PORTS

    def loud(port, exc) -> None:
        print("server: could NOT publish the engine CLI credential for port "
              f"{port} ({type(exc).__name__}: {exc}). The server is running; "
              "`./sc snapshot` and `./sc update` will be refused by it on "
              "that port until the next restart publishes one.", flush=True)

    if not token:
        return loud(None, RuntimeError("no token was minted"))
    if not ports:
        return loud(None, RuntimeError(
            "the transport did not report the bound port"))
    for port in ports:
        try:
            cli_credential.publish(token, port)
        except Exception as exc:  # noqa: BLE001 — never a reason to stop serving
            loud(port, exc)


def _on_listening() -> None:
    """What may happen only once this process holds the port."""
    publish_cli_credential()
    start_runtime_services()


def start_runtime_services() -> None:
    """Start commit-woken conversations and Sprint/engine services."""
    broker = conversation_broker.start_service(
        DB_PATH,
        launch_preparer=conversation_launch.ConversationLaunchPreparer(DB_PATH),
    )
    conversation_reaper.start_service(DB_PATH, native_interrupt=broker.interrupt)
    runtime = sprint_runtime.start_service(DB_PATH)
    if not runtime.wait_ready():
        runtime.stop()
        raise RuntimeError(
            "Sprint runtime did not complete its first successful cycle"
        )
    if not runtime.is_alive():
        runtime.stop()
        raise RuntimeError("Sprint runtime died during startup")
    sprint_pr_watcher.start_service(DB_PATH, repo_root=REPO_ROOT)
    conversation_retention.start_service(DB_PATH, REPO_ROOT)


def sprint_monitor_response(
    con: sqlite3.Connection,
    sprint_id: int,
) -> dict[str, object]:
    """Reconcile unread pickup once, then return compatible runtime projections."""
    requeued = sprint_domain.SprintLifecycleStore(con).reconcile_unread_pickup(
        sprint_id,
        trigger="monitor",
    )
    health = sprint_board.SprintBoardProjection(con).board(sprint_id).get("health", {})
    return {
        # Always empty: decisions #126/#127/#130 retired the liveness
        # evaluator this key used to carry outcomes from.  The key is kept so
        # existing clients and skills keep reading a stable response shape.
        "outcomes": [],
        "pickup": sprint_board.pickup_projection(
            con,
            sprint_id,
            requeued_wake_ids=requeued,
            include_exhausted=False,
        ),
        "runtime": sprint_runtime.runtime_status(con),
        "health": health,
    }


def _run_server(port: int) -> int:
    # The app shell's socket sources are port-exact (see `_csp`), so bind the
    # policy to the port actually being served before any request can render it.
    global _CSP
    _CSP = _csp(port, ports_mod.stored_engine_ops_port())
    if not DB_PATH.exists():
        sys.exit(f"server: no DB at {DB_PATH} — run `./sc rebuild` first.")
    require_current_schema(DB_PATH)
    try:
        analytics.expire_history(DB_PATH)
    except Exception:  # noqa: BLE001 — analytics maintenance can retry independently of API startup
        logging.getLogger(__name__).warning(
            "Analytics history expiry deferred. Retry on the next analytics sweep or scheduled cleanup.")
    # Provision API keys at startup: every shell needs an api_key to reach this
    # server's token-scoped routes, but shells created before migration 0027 (or
    # on a fork that never ran the one-off backfill) come up NULL-keyed and would
    # silently fall back to direct-DB. The running API owns key provisioning — so
    # ensure it here, idempotently, on every boot. Reuses the same minting the
    # auth path resolves against; a `make launch/restart` thus self-heals keys
    # (no separate `./sc update` step). New shells are still keyed at creation.
    backfill_shell_api_keys.backfill(str(DB_PATH))
    # Runtime Admin credentials (spec #30 req 11, #516): one owner-only
    # artifact per Admin shell, so a host Admin seat without injected
    # SC_API_BASE/SC_API_TOKEN can still reach this API through `sc mem`
    # discovery. Rewritten on every boot, right after the key backfill — an
    # api_key rotation is picked up here. Lives under the gitignored,
    # never-snapshotted .super-coder/run/.
    mem_credentials.provision(str(DB_PATH), f"http://127.0.0.1:{port}")
    # The engine CLI credential (Feature #94): a fresh token every boot. It
    # is minted here, in memory only, so the gate knows it before the first
    # request. It is PUBLISHED only once this process holds the port
    # (`_on_listening`): a duplicate startup that loses the bind must not
    # replace the file the surviving server's callers read.
    global _LISTEN_PORTS
    _LISTEN_PORTS = ()           # known only once the sockets are bound
    browser_gate.CLI_TOKEN = cli_credential.mint()
    # Bind 127.0.0.1 by default (the host stance: localhost-only, operator owns
    # network controls). In the container set SC_BIND=0.0.0.0 so docker can
    # publish the port — the jail is the `-p 127.0.0.1:PORT:PORT` mapping, which
    # keeps it loopback-only on the host regardless of the in-container bind.
    bind = os.environ.get("SC_BIND", "127.0.0.1")
    require_loopback_bind(bind)
    import transport  # noqa: E402  (api/ — asyncio one-port multiplex)

    async def _serve():
        # Browser-native conversations are commit-woken, not interval-polled.
        # Startup/lease timers inside the broker exist only for bounded crash
        # reconciliation. Task #94 calls notify_commit() after its transaction.
        # The callback runs after the TCP bind succeeds, so a losing duplicate
        # server process cannot dispatch a queued prompt before bind refusal.
        def _start_runtime_services():
            conversation_broker.start_service(
                DB_PATH,
                launch_preparer=conversation_launch.ConversationLaunchPreparer(
                    DB_PATH
                ),
            )
            sprint_pr_watcher.start_service(DB_PATH, repo_root=REPO_ROOT)

        oom_watcher = sandbox_resources.OomKillWatcher()
        if in_container():
            oom_watcher.start()
        try:
            await transport.serve(
                bind,
                port,
                dispatch_http,
                _ws_unavailable,
                on_bound=_on_bound,
                on_started=_on_listening,
                stream_handler=conversation_routes.stream_events,
            )
        finally:
            oom_watcher.stop()
            conversation_retention.stop_service()
            conversation_reaper.stop_service()

    print(
        f"Subfloor review layer starting on 127.0.0.1:{port} "
        f"(bind {bind}, DB: {DB_PATH.name})"
    )
    try:
        asyncio.run(_serve())
    except KeyboardInterrupt:
        pass
    return 0


def main(argv):
    # A server started from inside a subagent's process tree is not that
    # subagent; every chat it launches would otherwise inherit the run id.
    os.environ.pop("SC_JOB_AGENT_RUN", None)
    try:
        agent_scratch.configure_process(engine=ENGINE)
    except OSError as exc:
        sys.exit(f"server: {exc}")
    # server.log is stdout+stderr as the dispatcher redirected them; stamp both
    # before the first line is written. basicConfig carries no time of its own
    # — the writer adds one per line, once.
    log_lines.install()
    logging.basicConfig(
        level=logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    port = None
    if "--port" in argv:
        port = int(argv[argv.index("--port") + 1])
    if port is None:
        port = ports_mod.resolve().get("port", 8800)
    try:
        instance_state.active_database_path(ENGINE)
        state = instance_state.maintenance_state(ENGINE)
        # `_run_server` retains the combined on_started=_on_listening callback
        # (which runs start_runtime_services) while this outer scope retains
        # runtime ownership.
        with state_relocation.shared_runtime(state, command="api-server"):
            return _run_server(port)
    except instance_state.MaintenanceCutoverRequired as exc:
        sys.exit(f"server: {exc}")
    except state_relocation.MaintenanceBusy as exc:
        sys.exit(f"server: {exc}")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
