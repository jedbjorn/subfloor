"""Minimal browser-native conversation UI contracts."""

from __future__ import annotations

import ast
import json
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".super-coder" / "scripts"))

import activity_monitor
import conversation_events
from conversation_events import CONVERSATION_EVENT_TYPES

APP = (ROOT / ".super-coder" / "ui" / "app.js").read_text()
MODEL_SEARCH = APP[
    APP.index("const modelSearchFold"):
    APP.index("// Unified list search box")
]
INDEX = (ROOT / ".super-coder" / "ui" / "index.html").read_text()
STYLE = (ROOT / ".super-coder" / "ui" / "style.css").read_text()
POLL_BLOCK = APP[
    APP.index("  let historyPollInFlight = false;"):
    APP.index(
        "  chatHistoryPollTimer = setInterval(pollHistory, CHAT_HISTORY_POLL_MS);"
    ) + len("  chatHistoryPollTimer = setInterval(pollHistory, CHAT_HISTORY_POLL_MS);")
]
WAKE_INDICATOR = APP[
    APP.index("function chatWakePendingIndicator"):
    APP.index("function chatPaintShellStatus")
]
SHELL_INDICATORS = APP[
    APP.index("function chatUnreadBadge(shell, onDrained)"):
    APP.index("function chatHeaderLabel(conversation)")
]


def run_js(script: str) -> dict:
    proc = subprocess.run(
        ["node", "-e", script], text=True, capture_output=True, check=False
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
@pytest.mark.parametrize("events", [
    ["popstate", "hashchange"], ["hashchange", "popstate"],
])
def test_hash_navigation_renders_interface_once(events):
    routing = APP[APP.index("function show(tab)"):
                  APP.index('document.addEventListener("visibilitychange"')]
    script = """
const window = new EventTarget();
const location = {hash: ""};
const document = {querySelectorAll: () => [], body: {classList: {toggle() {}}}};
const VIEWS = {shells: ["shells"], interface: ["interface"]};
const SHELL_TAB_HASH = {harness: "shells"};
const $ = () => ({});
const chatStopReads = () => {}, chatStopStream = () => {};
const chatStopHistoryPoll = () => {}, chatStopReview = () => {};
const sprintStopPolling = () => {}, setDocumentTitle = () => {};
const stopCatalogueWatch = () => {};
let activeTab, shellTab, chatRouteShell, chatRouteConversation, chatRouteMode;
let chatModeController = null, renders = 0;
const renderInterface = () => { renders++; };
const load = (tab) => { if (tab === "interface") renderInterface(); };
""" + routing + """
routeFromHash();
location.hash = "#interface/dev/cv_1";
""" + "\n".join(
        f'window.dispatchEvent(new Event("{event}"));' for event in events
    ) + """
const first = renders;
window.dispatchEvent(new Event("popstate"));
const sameHash = renders;
location.hash = "#interface/dev/cv_2";
window.dispatchEvent(new Event("popstate"));
window.dispatchEvent(new Event("hashchange"));
console.log(JSON.stringify({first, sameHash, second: renders}));
"""
    assert run_js(script) == {"first": 1, "sameHash": 1, "second": 2}


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_diff_pushstate_and_back_forward_route_changed_hash_once():
    routing = APP[APP.index("let lastRoutedHash"):
                  APP.index('document.addEventListener("visibilitychange"')]
    select_mode = APP[APP.index("  const selectMode = (mode) =>"):
                      APP.index("  chatModeButton.onclick =")]
    script = """
const window = new EventTarget();
const document = {querySelectorAll: () => []};
const location = {hash: "#interface/dev/cv_1"};
let chatRouteShell, chatRouteConversation, chatRouteMode, currentMode = "chat";
let renders = 0;
const modes = [];
const show = () => { renders++; };
let chatModeController = null;
const conversation = {shell: {shortname: "dev"}, conversation_id: "cv_1"};
const chatModeHash = (shell, id, mode) =>
  `interface/${shell}/${id}${mode === "diff" ? "/diff" : ""}`;
const history = {pushState: (_, __, hash) => { location.hash = hash; }};
""" + routing + select_mode + """
routeFromHash();
chatModeController = {shell: "dev", conversationId: "cv_1", setMode(mode) {
  currentMode = mode;
  modes.push(mode);
}};
selectMode("diff");
window.dispatchEvent(new Event("popstate"));
location.hash = "#interface/dev/cv_1";
window.dispatchEvent(new Event("popstate"));
window.dispatchEvent(new Event("hashchange"));
location.hash = "#interface/dev/cv_1/diff";
window.dispatchEvent(new Event("popstate"));
window.dispatchEvent(new Event("hashchange"));
console.log(JSON.stringify({renders, modes, currentMode}));
"""
    assert run_js(script) == {
        "renders": 1, "modes": ["diff", "chat", "diff"], "currentMode": "diff",
    }


def assert_conversation_event_writers_bound():
    writers = set()
    for directory in ("scripts", "api"):
        for path in (ROOT / ".super-coder" / directory).rglob("*.py"):
            tree = ast.parse(path.read_text())
            parents = {
                child: parent for parent in ast.walk(tree)
                for child in ast.iter_child_nodes(parent)
            }
            for node in ast.walk(tree):
                # Discover SQL inserts independently of helper names. Require
                # validation on the actual bound value, including dynamic types.
                if (isinstance(node, ast.Constant)
                        and isinstance(node.value, str)
                        and re.search(
                            r"\b(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|"
                            r"REPLACE\s+INTO|UPDATE)\s+conversation_events\b",
                            node.value, re.IGNORECASE,
                        )):
                    function = parents[node]
                    while not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        assert function in parents, path
                        function = parents[function]
                    writer = (str(path.relative_to(ROOT / ".super-coder")), function.name)
                    writers.add(writer)
                    call = parents[node]
                    assert (isinstance(call, ast.Call)
                            and getattr(call.func, "attr", "") == "execute"
                            and call.args[0] is node), writer
                    if writer == ("scripts/conversation_retention.py", "_expire_target"):
                        # Retention is the only one-way payload update. Pin both
                        # the SQL and its binding so it cannot change event type,
                        # identity, order, or append unvalidated events.
                        assert node.value == (
                            "UPDATE conversation_events SET content_expired_at=?,payload=("
                            "SELECT payload FROM conversation_retention_event_metadata WHERE event_id=?) "
                            "WHERE event_id=?"
                        ), writer
                        assert len(call.args) == 2 and not call.keywords, writer
                        assert ast.unparse(call.args[1]) == "(stamp, key, key)", writer
                        continue
                    insert = re.fullmatch(
                        r"\s*INSERT INTO conversation_events\s*\(([^)]+)\)"
                        r"\s*VALUES\s*\(([^)]+)\)\s*",
                        node.value, re.IGNORECASE,
                    )
                    assert insert, writer
                    columns, values = [
                        [part.strip() for part in group.split(",")]
                        for group in insert.groups()
                    ]
                    event_index = columns.index("event_type")
                    assert values[event_index] == "?", (
                        writer, "event_type must be a validated bound parameter",
                    )
                    parameters = call.args[1]
                    assert isinstance(parameters, (ast.Tuple, ast.List)), writer
                    event_type = parameters.elts[values[:event_index].count("?")]
                    assert (isinstance(event_type, ast.Call)
                            and ast.unparse(event_type.func)
                            == "conversation_events.require_event_type"
                            and len(event_type.args) == 1), (
                        writer, "event_type must use canonical validation",
                    )
                    argument = event_type.args[0]
                    if isinstance(argument, ast.Constant):
                        assert argument.value in CONVERSATION_EVENT_TYPES, (
                            writer, argument.value,
                        )

                # Also catch unlisted literals passed to generic writers before
                # they reach the runtime guard. Adapter/dynamic values pass
                # through the same validated SQL parameter checked above.
                if not isinstance(node, ast.Call):
                    continue
                name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                if name not in ("_append_event", "finish_run"):
                    continue
                arguments = list(node.args) + [
                    kw.value for kw in node.keywords if kw.arg == "event_type"
                ]
                for argument in arguments:
                    if (isinstance(argument, ast.Constant)
                            and isinstance(argument.value, str)):
                        assert argument.value in CONVERSATION_EVENT_TYPES, path
    return writers


def test_server_event_writers_use_canonical_conversation_type_set():
    assert assert_conversation_event_writers_bound() == {
        ("api/conversation_routes.py", "_append_event"),
        ("scripts/activity_monitor.py", "_append_closed_event"),
        ("scripts/conversation_broker.py", "_append_event"),
        ("scripts/conversation_reaper.py", "_append_event"),
        ("scripts/conversation_retention.py", "_expire_target"),
        ("scripts/sprint_participant_chats.py", "_append_created_event"),
        ("scripts/sprint_participant_chats.py", "_append_event"),
        ("scripts/sprint_runtime.py", "enqueue_conversation_turn"),
    }


@pytest.mark.parametrize("writer,old,new", [
    ("activity_monitor.py", 'require_event_type("conversation.closed")',
     'require_event_type("conversation.archived")'),
    ("sprint_runtime.py", 'require_event_type("message.accepted")',
     'require_event_type("conversation.archived")'),
    ("sprint_participant_chats.py", 'require_event_type("conversation.created")',
     'require_event_type("conversation.archived")'),
    ("activity_monitor.py", 'conversation_events.require_event_type("conversation.closed")',
     '"conversation.archived"'),
    ("activity_monitor.py", '"VALUES (?,?,?,?,?)"',
     '"VALUES (?, ?, \'conversation.archived\', ?, ?)"'),
    ("conversation_broker.py", "conversation_events.require_event_type(event_type)",
     "event_type"),
    ("conversation_retention.py", "UPDATE conversation_events SET content_expired_at=?,payload=(",
     "UPDATE conversation_events SET event_type=?,payload=("),
    ("conversation_retention.py", "(stamp, key, key)", "(stamp, key, stamp)"),
])
def test_event_writer_binding_rejects_unlisted_direct_sql_and_unvalidated_dynamic_types(
    monkeypatch, writer, old, new,
):
    path = ROOT / ".super-coder" / "scripts" / writer
    read_text = Path.read_text
    original = read_text(path)
    assert old in original
    mutated = original.replace(old, new, 1)

    def read_mutated(self, *args, **kwargs):
        return mutated if self == path else read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_mutated)
    with pytest.raises(AssertionError, match=writer):
        test_server_event_writers_use_canonical_conversation_type_set()


def load_event_writer(path, name, source):
    tree = ast.parse(source)
    function = next(node for node in ast.walk(tree)
                    if isinstance(node, ast.FunctionDef) and node.name == name)
    function.decorator_list = []
    namespace = {"conversation_events": conversation_events, "json": json}
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(path), "exec"), namespace)
    return namespace[name]


def test_direct_sql_writer_rejects_unlisted_type_before_insert():
    path = ROOT / ".super-coder" / "scripts" / "activity_monitor.py"
    source = path.read_text().replace('"conversation.closed"', '"conversation.archived"')
    writer = load_event_writer(path, "_append_closed_event", source)
    with sqlite3.connect(":memory:") as con:
        con.execute(
            "CREATE TABLE conversation_events (conversation_id TEXT, sequence INTEGER, "
            "event_type TEXT, payload TEXT, run_id INTEGER)"
        )
        with pytest.raises(ValueError, match="conversation.archived"):
            writer(
                con, chat_id="cv_probe", run_id=1, ceiling_seconds=3600,
            )
        assert con.execute("SELECT COUNT(*) FROM conversation_events").fetchone()[0] == 0
        activity_monitor.ActivityMonitor._append_closed_event(
            con, chat_id="cv_probe", run_id=1, ceiling_seconds=3600,
        )
        assert con.execute("SELECT event_type FROM conversation_events").fetchone()[0] == (
            "conversation.closed"
        )


@pytest.mark.parametrize("relative_path,arguments", [
    ("api/conversation_routes.py", {"conversation_id": "cv_probe"}),
    ("scripts/conversation_broker.py", {
        "conversation_id": "cv_probe", "message_id": None, "run_id": None,
    }),
    ("scripts/conversation_reaper.py", {"candidate": SimpleNamespace(
        conversation_id="cv_probe", message_id=None, run_id=None,
    )}),
    ("scripts/sprint_participant_chats.py", {"conversation_id": "cv_probe"}),
])
def test_dynamic_sql_writers_reject_unlisted_type_before_insert(relative_path, arguments):
    path = ROOT / ".super-coder" / relative_path
    writer = load_event_writer(path, "_append_event", path.read_text())
    with sqlite3.connect(":memory:") as con:
        con.execute(
            "CREATE TABLE conversation_events (conversation_id TEXT, sequence INTEGER, "
            "event_type TEXT, payload TEXT, message_id INTEGER, run_id INTEGER)"
        )
        with pytest.raises(ValueError, match="conversation.archived"):
            writer(con, event_type="conversation.archived", payload={}, **arguments)
        assert con.execute("SELECT COUNT(*) FROM conversation_events").fetchone()[0] == 0


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_stream_listeners_bind_server_types_and_non_display_events_advance_sequence():
    stream = APP[APP.index("function chatOpenStream("):
                 APP.index("function chatModelOptions(")]
    reducer = APP[APP.index("  const reduceEvent = (event) =>"):
                  APP.index("  chatOpenStream(\n", APP.index("  const reduceEvent = (event) =>"))]
    script = """
let chatSource, chatRenderGeneration = 7;
const chatStopStream = () => {};
const startSessionWatch = () => ({errored() {}, opened() {}, signedOut() {}});
class EventSource {
  constructor() { this.listeners = {}; }
  addEventListener(type, handler) { this.listeners[type] = handler; }
  emit(type, sequence) {
    this.listeners[type]({data: JSON.stringify({event_type: type, sequence,
      message_id: 1, run_id: 2, payload: {}})});
  }
}
const requests = [];
const chatApi = (url) => { requests.push(url); };
const reconcileTranscript = () => chatApi("/transcript");
const refresh = () => chatApi("/messages");
const paint = () => {};
const user = {item_id: "message:1", state: "queued"};
const transcriptState = {lastSequence: 40, items: new Map([[user.item_id, user]]),
  order: [user.item_id], dirty: new Set()};
const messages = [{message_id: 1, state: "queued"}];
const conversation = {state: "queued", active_run_id: null};
""" + stream + reducer + """
const source = chatOpenStream("cv_1", 7, 40, reduceEvent, () => {});
const sequences = [];
for (const [type, sequence] of [["run.deferred", 41], ["run.reaped", 42],
                               ["session.started", 43]]) {
  source.emit(type, sequence);
  sequences.push(transcriptState.lastSequence);
}
console.log(JSON.stringify({types: Object.keys(source.listeners), sequences,
  requests, itemCount: transcriptState.items.size, state: conversation.state,
  messageState: messages[0].state, userState: user.state}));
"""
    result = run_js(script)
    # Every conversation event type, plus the gate's own notice that the
    # session has ended (spec 271), which is not a conversation event.
    assert set(result.pop("types")) == CONVERSATION_EVENT_TYPES | {"sign_in_required"}
    assert result == {
        "sequences": [41, 42, 43], "requests": [], "itemCount": 1,
        "state": "queued", "messageState": "queued", "userState": "queued",
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_message_state_refresh_requests_newest_hundred_messages():
    refresh = APP[APP.index("async function chatRefreshConversation("):
                  APP.index("function chatOpenStream(")]
    script = """
let chatRenderGeneration = 7;
const urls = [];
const chatApi = async (url) => {
  urls.push(url);
  return url.includes("/messages?")
    ? {items: [{message_id: 105, state: "completed"}]} : {conversation_id: "cv_1"};
};
""" + refresh + """
(async () => {
  let updated;
  await chatRefreshConversation("cv_1", 7, (conversation, messages) => {
    updated = {conversation, messages};
  });
  console.log(JSON.stringify({urls, updated}));
})();
"""
    assert run_js(script) == {
        "urls": ["/conversations/cv_1", "/conversations/cv_1/messages?order=desc&limit=100"],
        "updated": {"conversation": {"conversation_id": "cv_1"},
                    "messages": [{"message_id": 105, "state": "completed"}]},
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
@pytest.mark.parametrize("phase", ["headers", "body"])
def test_chat_reads_timeout_cancel_and_retry_without_timing_out_mutations(phase):
    helpers = APP[APP.index("// ── Session loss (spec #271)"):
                  APP.index("// The API refuses request bodies")]
    script = helpers + r"""
const phase = PHASE;
const timers = new Map();
let timerId = 0;
globalThis.setTimeout = (callback, delay) => {
  if (delay !== CHAT_READ_TIMEOUT_MS) throw new Error("unexpected timer");
  timers.set(++timerId, callback);
  return timerId;
};
globalThis.clearTimeout = (id) => timers.delete(id);
const requests = [];
let stall = true;
globalThis.fetch = async (url, options) => {
  requests.push({url, method: options.method, cancellable: !!options.signal});
  const pending = () => new Promise((resolve, reject) => {
    const abort = () => reject(new DOMException("aborted", "AbortError"));
    if (options.signal.aborted) abort();
    else options.signal.addEventListener("abort", abort, {once: true});
  });
  if (stall && phase === "headers") return pending();
  return {ok: true, json: () => stall ? pending() : Promise.resolve({items: []})};
};
(async () => {
  const controller = new AbortController();
  const timeout = chatRead("/conversations/fixture/transcript", controller.signal);
  await new Promise(setImmediate);
  [...timers.values()][0]();
  let timeoutCode;
  try { await timeout; } catch (error) { timeoutCode = error.code; }
  const afterTimeout = timers.size;
  const cancelled = chatRead("/conversations/fixture/transcript", controller.signal);
  await new Promise(setImmediate);
  controller.abort();
  let cancelName;
  try { await cancelled; } catch (error) { cancelName = error.name; }
  const afterCancel = timers.size;
  let preCancelled;
  try { await chatRead("/conversations/fixture/transcript", controller.signal); }
  catch (error) { preCancelled = error.name; }
  stall = false;
  const retry = await chatRead("/conversations/fixture/transcript", new AbortController().signal);
  const mutation = await chatApi("/conversations/fixture/messages", "POST", {text: "send"}, "key");
  console.log(JSON.stringify({
    timeoutCode, afterTimeout, cancelName, afterCancel, preCancelled,
    retry, mutation, remainingTimers: timers.size, requests,
  }));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script.replace("PHASE", json.dumps(phase)))
    assert result == {
        "timeoutCode": "READ_TIMEOUT",
        "afterTimeout": 0,
        "cancelName": "AbortError",
        "afterCancel": 0,
        "preCancelled": "AbortError",
        "retry": {"items": []},
        "mutation": {"items": []},
        "remainingTimers": 0,
        "requests": [
            {"url": "/api/conversations/fixture/transcript", "method": "GET",
             "cancellable": True}
        ] * 4 + [
            {"url": "/api/conversations/fixture/messages", "method": "POST",
             "cancellable": False}
        ],
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
@pytest.mark.parametrize("cancel_availability", [False, True])
def test_transcript_paints_before_availability_and_keeps_safe_retry_controls(cancel_availability):
    state_helpers = APP[APP.index("function chatTranscriptPageItems"):
                        APP.index("function chatTranscriptEvictPage")]
    availability = APP[APP.index("function chatHarnessUnavailableReason"):
                       APP.index("function chatStartedLabel")]
    render_open = APP[APP.index("async function chatRenderOpen"):
                      APP.index("async function renderInterface")]
    stop_reads = APP[APP.index("function chatStopReads"):
                     APP.index("function chatStopHistoryPoll")]
    load_start = APP.index("  const loadTranscript = async () => {")
    load_transcript = APP[load_start:APP.index("  await loadTranscript();", load_start)]
    script = r"""
class Element {
  constructor(tag, props) {
    Object.assign(this, {tag, children: [], hidden: false}, props);
    this.classList = {toggle() {}, add() {}, remove() {}};
  }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  insertBefore(child, next) { this.children.splice(this.children.indexOf(next), 0, child); }
  setAttribute() {}
}
const el = (tag, props, ...children) => {
  const node = new Element(tag, props); node.append(...children); return node;
};
const all = (node) => node instanceof Element
  ? [node, ...node.children.flatMap(all)] : [];
const host = el("section", {}), pane = host;
const readController = new AbortController(), readSignal = readController.signal;
let chatReadController = readController;
const generation = 1, selectedId = "cv_fixture";
let chatRenderGeneration = 1, chatRouteMode = "chat", chatModeController = null;
let chatNewChatAction = null;
const CHAT_MODES = ["chat", "diff"];
const document = {body: el("body", {}), hidden: false, addEventListener() {}};
const frames = [];
const requestAnimationFrame = (callback) => { frames.push(callback); return frames.length; };
const cancelAnimationFrame = () => {};
const flush = () => { while (frames.length) frames.shift()(); };
const chatReviewWorkspace = () => ({setMode() {}});
const chatQueuedCount = () => 0;
const chatStartedLabel = () => "started";
const chatHeaderLabel = () => "header";
const chatConversationName = () => "fixture";
const chatTranscriptAtBottom = () => true;
const chatPaintContextMeter = () => {};
const CHAT_COMPACT_TOOLTIP = "";
const chatCompactButtonState = () => ({visible: false, disabled: true,
  pending: false, label: "Compact", title: ""});
const chatColdReturnDue = () => false;
const chatColdReturnable = () => true;
const chatColdReturnClock = (coldReturn, now, previous) => coldReturn || previous;
const chatKeepCompactionRequest = (next, previous) => next || previous;
const chatFlushTranscript = (node, state) => {
  node.textContent = [...state.items.values()].map((item) => item.text).join("\n");
};
const streams = [];
const chatOpenStream = (id) => streams.push(id);
const refreshWakeIndicators = () => {};
const conversation = {conversation_id: selectedId, route: {harness: "codex"},
  shell: {shortname: "dev", display_name: "Dev"}};
const snapshot = {conversation_id: selectedId, projection_version: 3, through_sequence: 10,
  controls: {conversation_state: "running", conversation_version: 1, active_run_id: null},
  items: [{item_id: "message:1", kind: "user", message_id: 1, text: "long chat content"}]};
const requests = [], checks = [];
let failTranscript = true;
const chatRead = (path) => {
  requests.push(path);
  if (path.endsWith("/transcript")) {
    if (failTranscript) return Promise.reject(new Error("Loading took too long. Please retry."));
    return Promise.resolve(snapshot);
  }
  if (path !== "/flavor-defaults") throw new Error("unexpected read " + path);
  return new Promise((resolve, reject) => checks.push({resolve, reject}));
};
""" + state_helpers + availability + stop_reads + render_open + load_transcript + r"""
(async () => {
  await loadTranscript();
  const retry = all(host).find((node) => node.textContent === "Retry");
  if (!retry || streams.length) throw new Error("missing safe transcript Retry");
  failTranscript = false;
  await retry.onclick();
  flush();
  const transcript = all(host).find((node) => node.className === "chat-transcript");
  const send = all(host).find((node) => node.textContent === "Send");
  const stop = all(host).find((node) => node.className === "act danger chat-stop");
  const whilePending = {text: transcript.textContent, sendDisabled: send.disabled,
    stopDisabled: stop.disabled, streams: [...streams]};
  if (CANCEL_AVAILABILITY) {
    chatStopReads();
    checks[0].resolve({harness_status: {codex: {installed: true, enabled: true,
      healthy: true, surfaces: {browser: true}}}});
    await new Promise(setImmediate);
    console.log(JSON.stringify({whilePending, sendDisabled: send.disabled, requests}));
    return;
  }
  checks[0].reject(new Error("availability timed out"));
  await new Promise(setImmediate);
  const availabilityRetry = all(host).find((node) => node.textContent === "Retry availability check");
  const failed = {sendDisabled: send.disabled, retryHidden: availabilityRetry.hidden};
  const retryCheck = availabilityRetry.onclick();
  checks[1].resolve({harness_status: {codex: {installed: true, enabled: true,
    healthy: true, surfaces: {browser: true}}}});
  await retryCheck;
  console.log(JSON.stringify({whilePending, failed, sendDisabled: send.disabled,
    retryHidden: availabilityRetry.hidden, requests}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script.replace("CANCEL_AVAILABILITY", json.dumps(cancel_availability)))
    expected = {
        "whilePending": {"text": "long chat content", "sendDisabled": True,
                         "stopDisabled": False, "streams": ["cv_fixture"]},
        "sendDisabled": cancel_availability,
        "requests": ["/conversations/cv_fixture/transcript"] * 2 + ["/flavor-defaults"],
    }
    if not cancel_availability:
        expected.update(failed={"sendDisabled": True, "retryHidden": False}, retryHidden=True)
        expected["requests"].append("/flavor-defaults")
    assert result == expected


def test_interface_is_a_first_class_reload_safe_view():
    assert '<button data-tab="interface">Chats</button>' in INDEX
    assert 'id="view-interface"' in INDEX
    assert 'interface: ["#view-interface", renderInterface]' in APP
    assert 'raw === "interface" || raw.startsWith("interface/")' in APP
    assert "chatRouteShell = decodeURIComponent(shell)" in APP
    assert "chatRouteConversation = decodeURIComponent(conversation)" in APP


def test_chat_local_file_links_open_the_scoped_source_viewer():
    engine_path = re.search(r"^const ENGINE_PATH = .*$", APP, re.MULTILINE).group(0)
    parser = engine_path + "\n" + APP[
        APP.index("function chatLocalFileTarget"):
        APP.index("async function openChatSourceModal")
    ]
    script = parser + r"""
const anchor = (href) => ({ getAttribute: () => href });
console.log(JSON.stringify({
  line: chatLocalFileTarget(anchor("/tmp/work/app.py:42")),
  column: chatLocalFileTarget(anchor("/tmp/work/app.py:42:7")),
  encoded: chatLocalFileTarget(anchor("/tmp/my%20work/app.py:9")),
  external: chatLocalFileTarget(anchor("https://example.com/file.py:2")),
  network: chatLocalFileTarget(anchor("//example.com/file.py:2")),
  root: chatLocalFileTarget(anchor("/")),
  page: chatLocalFileTarget(anchor("/index.html")),
  vendor: chatLocalFileTarget(anchor("/vendor/marked.umd.js")),
  route: chatLocalFileTarget(anchor("/api/local-file/tmp/a.html")),
}));
"""
    result = run_js(script)
    assert result == {
        "line": {"path": "/tmp/work/app.py", "line": 42, "column": None},
        "column": {"path": "/tmp/work/app.py", "line": 42, "column": 7},
        "encoded": {"path": "/tmp/my work/app.py", "line": 9, "column": None},
        "external": None,
        "network": None,
        "root": None,
        "page": None,
        "vendor": None,
        "route": None,
    }
    assert "/source?path=${encodeURIComponent(target.path)}" in APP
    assert "event.preventDefault()" in APP
    assert "chatWireLocalFileLinks(body, conversation)" in APP
    assert ".chat-source-line.selected" in STYLE


def test_admin_shells_stay_on_the_rail_but_chat_is_cli_only():
    interface = APP[APP.index("async function renderInterface"):
                    APP.index("// ── Tabs + boot")]
    # The rail never filters admin out — the notice replaces the pane instead,
    # and it hands over the exact terminal commands (repo_root from /api/shells).
    assert "chatAdminCliOnly(shell)" in interface
    assert "disabled: adminCliOnly" in interface
    assert "chatAdminCliOnlyNotice(shell, repoRoot)" in interface
    assert "repo_root: repoRoot" in interface
    assert '(shell?.flavor || "") === "admin"' in APP
    assert "cd ${repoRoot" in APP
    assert "subfloor enter ${shell.shortname}" in APP
    assert ".chat-admin-cli-only" in STYLE
    assert ".chat-admin-commands" in STYLE


def test_open_chat_restore_matches_the_flat_shell_projection():
    assert "item.shell_id === openConversation.shell.shell_id" in APP
    assert (
        "shells.find((item) => item.shell.shell_id "
        "=== openConversation.shell.shell_id)"
        not in APP
    )


def test_sprint_badge_enters_the_current_conversation_without_a_wake():
    badge = APP[APP.index("function chatSprintBadge"):
                APP.index("function chatPaintShellStatus")]
    assert "sprint.current_conversation_id" in badge
    assert "location.hash = chatHash(" in badge
    assert "chatApi(" not in badge
    assert "Sprint ${sprint.sprint_id}" in badge
    assert "${sprint.role} · ${sprint.disposition}" in badge
    assert "chat-sprint-meta" not in badge
    assert "chat-sprint-pill" not in APP
    assert ".chat-sprint-pill" not in STYLE
    assert ".chat-sprint-badge" in STYLE
    badge_style = STYLE[
        STYLE.index(".chat-sprint-badge {"):STYLE.index(".chat-sprint-badge:hover")
    ]
    assert "position: absolute" not in badge_style
    assert "pointer-events: auto" in badge_style
    assert "color: var(--warn)" in badge_style


def test_shell_card_orders_left_identity_and_right_status_cluster():
    interface = APP[APP.index("async function renderInterface"):
                    APP.index("// ── Tabs + boot")]
    identity = interface[interface.index("const identity = el("):
                         interface.index("const button = el(")]
    assert identity.index('className: "chat-shell-shortname"') < identity.index(
        'className: "chat-shell-identity-separator"'
    ) < identity.index('className: "chat-shell-name"')

    status = interface[interface.index('const status = el("span"'):
                       interface.index("rail.append(shellRow)")]
    assert 'className: "chat-shell-status"' in status
    assert "chatPaintShellIndicators(statusItem, item)" in status
    assert "shellStatusItems.set" in status
    assert "chatPaintShellIndicators(target, next)" in interface

    status_style = STYLE[STYLE.index(".chat-shell-status {"):
                         STYLE.index(".chat-sprint-badge {")]
    assert "grid-column: 2" in status_style
    assert "justify-self: end" in status_style
    assert "pointer-events: none" in status_style


def test_future_pending_wake_renders_a_red_clock_with_approximate_tooltip():
    script = r"""
function el(tag, props = {}, ...children) {
  return { tag, ...props, text: children.join("") };
}
""" + WAKE_INDICATOR + r"""
const now = Date.parse("2099-07-31T12:00:00Z");
const future = chatWakePendingIndicator(
  { pending_wake_available_at: "2099-07-31 12:00:15" }, now);
const expired = chatWakePendingIndicator(
  { pending_wake_available_at: "2099-07-31 11:59:59" }, now);
const malformed = chatWakePendingIndicator(
  { pending_wake_available_at: "not-a-date" }, now);
console.log(JSON.stringify({ future, expired, malformed }));
"""
    result = run_js(script)
    assert result == {
        "future": {
            "tag": "span",
            "className": "chat-shell-wake",
            "title": "wake message pending — delivering in ~15s",
            "ariaLabel": "wake message pending — delivering in ~15s",
            "text": "◷",
        },
        "expired": None,
        "malformed": None,
    }
    wake_style = STYLE[
        STYLE.index(".chat-shell-wake {"):
        STYLE.index("}", STYLE.index(".chat-shell-wake {")) + 1
    ]
    assert "color: var(--danger-strong)" in wake_style
    assert "--danger-strong: #ef545f;" in STYLE


def test_pending_wake_indicator_refreshes_without_a_new_polling_loop():
    interface = APP[APP.index("async function renderInterface"):
                    APP.index("// ── Tabs + boot")]
    assert 'const shellProjectionRequest = api("/shells")' in POLL_BLOCK
    assert "const { shells: nextShells } = await shellProjectionRequest" in POLL_BLOCK
    assert "paintShellIndicators(nextShells)" in POLL_BLOCK
    assert "refreshWakeIndicators" in interface
    assert "onWakeDelivered(conversation.shell.shell_id)" in APP
    assert APP.count("setInterval(pollHistory, CHAT_HISTORY_POLL_MS)") == 1


def test_shell_indicator_poll_adds_changes_and_removes_sprint_badges():
    script = r"""
class FakeElement {
  constructor(tag) {
    this.tag = tag;
    this.nodeType = 1;
    this.children = [];
    this.className = "";
    this.hidden = false;
    this.classList = {
      toggle: (name, on) => {
        const names = new Set(this.className.split(" ").filter(Boolean));
        if (on) names.add(name); else names.delete(name);
        this.className = [...names].join(" ");
      },
    };
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  get textContent() {
    return this.children.map((child) =>
      typeof child === "string" ? child : child.textContent).join("");
  }
}
const el = (tag, props = {}, ...children) => {
  const node = Object.assign(new FakeElement(tag), props);
  node.append(...children);
  return node;
};
globalThis.location = {hash: ""};
const chatHash = (shell, conversation) => `${shell}/${conversation}`;
""" + SHELL_INDICATORS + r"""
const target = {row: new FakeElement("div"), status: new FakeElement("span")};

chatPaintShellIndicators(target, {
  shortname: "DEV1",
  sprint: {sprint_id: 12, role: "developer", disposition: "assigned",
           current_conversation_id: "cv12"},
});
const first = {
  rowClass: target.row.className,
  status: target.status.textContent,
};

chatPaintShellIndicators(target, {
  shortname: "DEV1",
  sprint: {sprint_id: 13, role: "reviewer", disposition: "review",
           current_conversation_id: "cv13"},
});
const changedBadge = target.status.children[0];
changedBadge.onclick();
const changed = {
  rowClass: target.row.className,
  status: target.status.textContent,
  title: changedBadge.title,
  hash: location.hash,
};

chatPaintShellIndicators(target, {shortname: "DEV1", sprint: null});
const removed = {
  rowClass: target.row.className,
  status: target.status.textContent,
  hidden: target.status.hidden,
};
console.log(JSON.stringify({first, changed, removed}));
"""
    result = run_js(script)
    assert result == {
        "first": {
            "rowClass": "has-assignment",
            "status": "Sprint 12",
        },
        "changed": {
            "rowClass": "has-assignment",
            "status": "Sprint 13",
            "title": "Sprint 13 · reviewer · review",
            "hash": "DEV1/cv13",
        },
        "removed": {
            "rowClass": "",
            "status": "",
            "hidden": True,
        },
    }


def test_sprint_conversations_are_not_closed_by_normal_chat_controls():
    interface = APP[APP.index("const CHAT_HARNESSES"):
                    APP.index("// ── Tabs + boot")]
    close_for_switch = interface[
        interface.index("async function chatCloseForSwitch"):
        interface.index("function chatBubble")
    ]
    assert 'if (conversation.scope === "sprint") return true' in close_for_switch
    assert 'const sprintScoped = conversation.scope === "sprint"' in interface
    assert (
        "const sprintManaged = Boolean(conversation.sprint_managed)" in interface
    )
    assert "close.hidden = sprintManaged" in interface
    assert "hidden: Boolean(conversation.sprint_managed)" in interface


def test_start_chat_has_default_and_configured_paths_without_terminal_controls():
    interface = APP[APP.index("const CHAT_HARNESSES"):
                    APP.index("// ── Tabs + boot")]
    assert "const CHAT_HARNESSES_FROM_SERVER = (defaults)" in interface
    assert "defaults.harness_status" in interface
    assert "status.surfaces?.browser" in interface
    assert ': LEGACY_CHAT_HARNESSES;' in interface
    assert "const availableHarnesses = CHAT_HARNESSES_FROM_SERVER(defaults);" in interface
    assert 'shell.flavor === "conductor"' not in interface
    assert 'const CHAT_CONFIGURE_ROUTE = "configure"' in interface
    assert 'textContent: "＋ Chat"' in interface
    assert 'textContent: "Configure"' in interface
    assert "() => chatCreateConversation(shell));" in interface
    # Spec 270: "＋ Chat" reads the catalogue without waiting on it, and
    # Configure can refresh the pickers in place.
    assert "    watchCatalogueOnNewChat();  // fire-and-forget" in interface
    assert "await watchCatalogueOnNewChat" not in APP
    assert 'textContent: "Refresh models"' in interface
    assert "const refreshed = currentCatalogue(await loadModelCatalogue(true));" in interface
    assert "{ shell_id: shell.shell_id, ...fields }" in interface
    assert "chatRouteConversation === CHAT_CONFIGURE_ROUTE" in interface
    assert "await chatRenderNew(pane, shell, defaults, catalog)" in interface
    assert "Use shell default" in interface
    assert "Use harness default" in interface
    assert 'const CHAT_HARNESS_DEFAULT_VALUE = "__sc_harness_default__"' in interface
    assert "No connected provider models available" in interface
    assert "connected providers" in interface
    assert 'ariaLabel: "Thinking level"' in interface
    assert 'el("label", { className: "k" }, "Thinking level")' in interface
    assert "renderNativeOptionControl(" in interface
    assert "unavailable\n        || model" in interface
    assert "exactRouteMissing" not in interface
    assert "effortState.requiresConfirmation" in interface
    assert "(!effortState.native && !effortState.selected)" in interface
    assert "Refresh & verify Default Models before saving this route." in APP
    assert '"Start chat"' in interface
    assert "harness: harnessSelect.value" in interface
    assert "if (modelSelect.value) body.model = modelSelect.value" in interface
    assert "body.model = null" in interface
    assert "if (effortSelect.value) body.effort = effortSelect.value" in interface
    assert "xterm" not in interface.lower()
    assert "tmux" not in interface.lower()
    assert 'textContent: "Attach"' not in interface


def test_model_picker_labels_do_not_expose_harness_support_confidence():
    options = MODEL_SEARCH + APP[
        APP.index("function chatModelOptions"):
        APP.index("function chatCreateConversation")
    ]
    script = r"""
const CHAT_HARNESS_DEFAULT_VALUE = "__sc_harness_default__";
const el = (tag, props) => ({tag, ...props});
const select = {options: [], replaceChildren() { this.options = []; },
  append(option) { this.options.push(option); }};
""" + options + r"""
chatModelOptions(select, {harnesses: {codex: {models: [
  {id: "gpt-5.6-sol", availability: "available", harness_support_state: "best-effort"},
  {id: "gpt-hidden", availability: "unavailable", harness_support_state: "tested"},
]}}}, "codex", "gpt-5.6-sol");
console.log(JSON.stringify(select.options));
"""
    assert run_js(script) == [
        {"tag": "option", "value": "", "textContent": "Use shell default — gpt-5.6-sol"},
        {"tag": "option", "value": "__sc_harness_default__", "textContent": "Use harness default"},
        {"tag": "option", "value": "gpt-5.6-sol", "textContent": "gpt-5.6-sol"},
    ]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_model_search_folds_punctuation_and_case_and_matches_every_term():
    script = MODEL_SEARCH + r"""
const fields = ["ollama-cloud/glm-5.3-flash", "GLM 5.3 Flash", "glm", "ollama-cloud"];
console.log(JSON.stringify({
  spaced: modelSearchHit("glm 5-3 flash", fields),
  squashed: modelSearchHit("GLM5.3", fields),
  reordered: modelSearchHit("flash glm", fields),
  provider: modelSearchHit("ollama cloud", fields),
  dotted: modelSearchHit("5.3", fields),
  typo: modelSearchHit("glmm", fields),
  otherModel: modelSearchHit("glm 5.1", fields),
  spanning: modelSearchHit("flashglm", fields),
  empty: modelSearchHit("   ", fields),
  missing: modelSearchHit("", [null, undefined]),
}));
"""
    assert run_js(script) == {
        "spaced": True,
        "squashed": True,
        "reordered": True,
        "provider": True,
        "dotted": True,
        "typo": False,
        "otherModel": False,
        "spanning": False,
        "empty": True,
        "missing": True,
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_model_picker_groups_by_family_and_filters_on_the_search_query():
    options = MODEL_SEARCH + APP[
        APP.index("function chatModelOptions"):
        APP.index("function chatCreateConversation")
    ]
    script = r"""
const CHAT_HARNESS_DEFAULT_VALUE = "__sc_harness_default__";
const el = (tag, props) => ({tag, ...props, kids: [],
  append(node) { this.kids.push(node); }});
const select = {options: [], replaceChildren() { this.options = []; },
  append(node) { this.options.push(node); }};
""" + options + r"""
const catalog = {harnesses: {opencode: {models: [
  {id: "ollama-cloud/glm-5.3", availability: "available", family: "glm", provider: "ollama-cloud"},
  {id: "ollama-cloud/glm-5.1", availability: "available", family: "glm", provider: "ollama-cloud"},
  {id: "ollama-cloud/deepseek-v4-pro", availability: "available", family: "deepseek", provider: "ollama-cloud"},
  {id: "halo/ornith1.5-35b", availability: "available", provider: "halo"},
  {id: "halo/hidden", availability: "unavailable", provider: "halo"},
]}}};
const shape = () => select.options.map((node) => node.tag === "optgroup"
  ? [node.label, node.kids.map((kid) => kid.value)]
  : [node.value, node.textContent, Boolean(node.disabled)]);
chatModelOptions(select, catalog, "opencode", null);
const grouped = shape();
chatModelOptions(select, catalog, "opencode", null, "GLM");
const filtered = shape();
chatModelOptions(select, catalog, "opencode", null, "halo");
const byProvider = shape();
chatModelOptions(select, catalog, "opencode", null, "nothing-here");
const empty = shape();
console.log(JSON.stringify({grouped, filtered, byProvider, empty}));
"""
    assert run_js(script) == {
        "grouped": [
            ["", "Use harness default", False],
            ["glm", ["ollama-cloud/glm-5.3", "ollama-cloud/glm-5.1"]],
            ["deepseek", ["ollama-cloud/deepseek-v4-pro"]],
            ["halo/ornith1.5-35b", "halo/ornith1.5-35b", False],
        ],
        "filtered": [
            ["", "Use harness default", False],
            ["glm", ["ollama-cloud/glm-5.3", "ollama-cloud/glm-5.1"]],
        ],
        "byProvider": [
            ["", "Use harness default", False],
            ["halo/ornith1.5-35b", "halo/ornith1.5-35b", False],
        ],
        "empty": [
            ["", "Use harness default", False],
            ["", 'No models match "nothing-here"', True],
        ],
    }


def test_start_chat_uses_the_searchable_dropdown_over_the_hidden_select():
    new_chat = APP[APP.index("async function chatRenderNew"):
                   APP.index("function chatTranscriptPageItems")]
    assert "const modelDropdown = chatModelDropdown(modelSelect, describeModel);" in new_chat
    assert "modelDropdown.refresh();" in new_chat
    assert '"Model"), modelDropdown.root,' in new_chat
    assert "modelSelect.onchange = () => paintEfforts();" in new_chat


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_configure_keeps_a_chosen_thinking_level_until_the_model_changes():
    renderer = APP[APP.index("function nativeOptionLabel"):
                   APP.index("function dmModelPicker")]
    configure = APP[APP.index("async function chatRenderNew"):
                    APP.index("function chatTranscriptPageItems")]
    script = r"""
const CHAT_HARNESS_DEFAULT_VALUE = "__sc_harness_default__";
class Node {
  constructor(tag, props = {}) {
    this.tag = tag; this.children = []; this._value = undefined;
    Object.assign(this, props);
  }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = [...children]; this._value = undefined; }
  get value() { return this._value === undefined
    ? (this.children.find((child) => child.selected)
      || this.children.find((child) => child.tag === "option"))?.value || ""
    : this._value; }
  set value(value) { this._value = value; }
}
const el = (tag, props = {}, ...children) => {
  const node = new Node(tag, props); node.append(...children); return node;
};
function chatModelDropdown(select) { return {root: el("div", {}, select), refresh() {}}; }
function chatModelOptions(select, catalog, harness, defaultModel) {
  select.replaceChildren(el("option", {value: ""}));
  for (const model of catalog.harnesses[harness].models)
    select.append(el("option", {value: model.id}));
}
function chatHarnessUnavailableReason() { return null; }
function CHAT_HARNESSES_FROM_SERVER() { return ["codex"]; }
function chatBusyToast() {}
function chatWithShellRelease(action) { return action(); }
function chatCreateConversation(_shell, body) { submitted = body; return Promise.resolve({conversation_id: "1"}); }
function chatHash() { return "chat/1"; }
let submitted = null;
const location = {hash: ""};
""" + renderer + configure + r"""
(async () => {
  const host = el("div");
  const defaults = {flavors: {dev: [{harness: "codex", model: "gpt-a",
    effort: "medium", is_default: true}]}, harness_status: {}};
  const catalog = {stale: false, harnesses: {codex: {models: [
    {id: "gpt-a", availability: "available", supported_efforts: ["low", "medium", "high"],
     execution_evidence: {accepted: true}},
    {id: "gpt-b", availability: "available", supported_efforts: ["low", "high"],
     execution_evidence: {accepted: true}},
  ]}}};
  await chatRenderNew(host, {flavor: "dev", display_name: "Dev"}, defaults, catalog);
  const form = host.children[0];
  const model = form.children.find((node) => node.tag === "div"
    && node.children.some((child) => child.tag === "select"))?.children[0];
  const effort = form.children.find((node) => node.ariaLabel === "Thinking level");
  const initial = effort.value;
  effort.value = "low"; effort.onchange();
  const chosen = effort.value;
  model.value = "gpt-b"; model.onchange();
  const switched = effort.value;
  effort.value = "low"; effort.onchange();
  await form.onsubmit({preventDefault() {}});
  console.log(JSON.stringify({initial, chosen, switched, submitted}));
})();
"""
    result = run_js(script)
    assert result["initial"] == "medium"
    assert result["chosen"] == "low"
    assert result["switched"] == "high"
    assert result["submitted"]["model"] == "gpt-b"
    assert result["submitted"]["effort"] == "low"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_model_dropdown_opens_with_search_on_top_and_picks_through_the_select():
    source = MODEL_SEARCH + APP[
        APP.index("function chatModelDropdown"):
        APP.index("function chatCreateConversation")
    ]
    script = r"""
class Node {
  constructor(tag) {
    this.tagName = tag.toUpperCase(); this.children = []; this.isConnected = true;
    this.classes = new Set();
    this.classList = {
      toggle: (name, on) => { on ? this.classes.add(name) : this.classes.delete(name); },
    };
  }
  append(...kids) { for (const kid of kids) this.children.push(kid); }
  replaceChildren(...kids) { this.children = [...kids]; }
  focus() { focused.push(this.className); }
  contains(node) { return node === this || this.children.some((kid) => kid.contains?.(node)); }
  dispatchEvent(event) { changes.push(event.type + ":" + this.value); }
  get options() {
    return this.children.flatMap((kid) => kid.tagName === "OPTGROUP" ? kid.children : [kid]);
  }
  get selectedIndex() { return this.options.findIndex((o) => o.value === this.value); }
}
const focused = []; const changes = [];
const document = { addEventListener() {}, removeEventListener() {} };
const el = (tag, props = {}, ...kids) => {
  const node = Object.assign(new Node(tag), tag === "input" ? {value: ""} : {}, props);
  node.append(...kids.map((kid) => kid instanceof Node ? kid : {text: kid}));
  return node;
};
""" + source + r"""
const select = el("select");
const group = el("optgroup", {label: "glm"});
group.append(el("option", {value: "ollama-cloud/glm-5.3", textContent: "ollama-cloud/glm-5.3"}),
             el("option", {value: "ollama-cloud/glm-5.1", textContent: "ollama-cloud/glm-5.1"}));
select.append(el("option", {value: "", textContent: "Use harness default"}), group,
              el("option", {value: "halo/ornith", textContent: "halo/ornith"}));
select.value = "";
const meta = {"halo/ornith": "ornith halo"};
const dd = chatModelDropdown(select, (id) => meta[id] || "");
const [trigger, panel, hiddenSelect] = dd.root.children;
const [search, list] = panel.children;
const rows = () => list.children.map((n) =>
  n.className === "dm-sect" ? "#" + n.children[0].text
  : n.className === "dm-note" ? "!" + n.children[0].text
  : (n.classes.has("dm-highlight") ? "*" : "") + n.children[0].children[0].text);
const out = {order: [trigger.className, search.className.split(" ")[0], list.className.split(" ")[0]],
  hiddenSelect: hiddenSelect.hidden, closedLabel: trigger.textContent, panelHidden: panel.hidden};
trigger.onclick();
out.opened = {panelHidden: panel.hidden, expanded: trigger.ariaExpanded, rows: rows(), focused: focused.slice()};
search.value = "halo"; search.oninput();
out.byProvider = rows();
search.value = "zzz"; search.oninput();
out.empty = rows();
search.value = "glm"; search.oninput();
search.onkeydown({key: "ArrowDown", preventDefault() {}});
search.onkeydown({key: "Enter", preventDefault() {}});
out.picked = {value: select.value, label: trigger.textContent, panelHidden: panel.hidden,
  changes, searchCleared: search.value};
console.log(JSON.stringify(out));
"""
    assert run_js(script) == {
        "order": ["chat-model-trigger", "dm-search", "dm-cardlist"],
        "hiddenSelect": True,
        "closedLabel": "Use harness default",
        "panelHidden": True,
        "opened": {
            "panelHidden": False,
            "expanded": "true",
            "rows": ["*Use harness default", "#glm", "ollama-cloud/glm-5.3",
                     "ollama-cloud/glm-5.1", "halo/ornith"],
            "focused": ["dm-search chat-model-search"],
        },
        "byProvider": ["*halo/ornith"],
        "empty": ['!No models match "zzz"'],
        "picked": {
            "value": "ollama-cloud/glm-5.1",
            "label": "ollama-cloud/glm-5.1",
            "panelHidden": True,
            "changes": ["change:ollama-cloud/glm-5.1"],
            "searchCleared": "",
        },
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_missing_retained_harness_status_disables_composer():
    availability = APP[
        APP.index("function chatHarnessUnavailableReason"):
        APP.index("function chatStartedLabel")
    ]
    script = availability + r"""
const conversation = {route: {harness: "codex", model: "gpt-test"}};
console.log(JSON.stringify({
  missing: chatOpenHarnessUnavailableReason(conversation, null),
  disabled: chatHarnessUnavailableReason({
    installed: true, enabled: false, healthy: false,
    surfaces: {browser: true}, unavailable_reason: "HARNESS_DISABLED",
  }),
  healthy: chatHarnessUnavailableReason({
    installed: true, enabled: true, healthy: true,
    surfaces: {browser: true}, unavailable_reason: null,
  }),
}));
"""

    assert run_js(script) == {
        "missing": "HARNESS_UNAVAILABLE",
        "disabled": "HARNESS_DISABLED",
        "healthy": None,
    }


def test_retained_unavailable_harness_keeps_controls_but_not_composer():
    interface = APP[APP.index("const CHAT_HARNESSES"):
                    APP.index("// ── Tabs + boot")]
    open_chat = interface[
        interface.index("async function chatRenderOpen"):
        interface.index("async function renderInterface")
    ]
    assert 'chatRead("/flavor-defaults", readSignal)' in open_chat
    assert "Checking harness availability…" in open_chat
    assert "Retry availability check" in open_chat
    assert "history remains readable" not in open_chat
    assert "unavailable.textContent = unavailableReason || \"\"" in open_chat
    assert "composer.disabled = Boolean(unavailableReason)" in open_chat
    assert "send.disabled = Boolean(unavailableReason)" in open_chat
    assert (
        'stop.disabled = (conversation.state !== "running" && !lingering)'
        in open_chat
    )
    assert "close.disabled = sprintManaged || closed || closing" in open_chat
    assert 'textContent: "Analytics"' in open_chat
    assert "chatReviewWorkspace(reviewHost, conversation)" in open_chat
    assert ".chat-harness-unavailable" in STYLE


def test_transcript_streams_normalized_events_and_reconnects_natively():
    interface = APP[APP.index("const CHAT_HARNESSES"):
                    APP.index("// ── Tabs + boot")]
    assert "new EventSource" in interface
    assert '"assistant.delta"' in interface
    assert '"tool.started"' in interface
    assert '"permission.requested"' in interface
    assert '"input.requested"' in interface
    assert "source.onerror" in interface
    assert "reconnecting" in interface
    assert "mdBlock(body)" in interface


def test_reasoning_streams_as_distinct_assistant_segments_without_approval_ui():
    interface = APP[APP.index("const CHAT_HARNESSES"):
                    APP.index("// ── Tabs + boot")]
    reducer = interface[
        interface.index("const reduceEvent = (event) =>"):
        interface.index("chatOpenStream(", interface.index(
            "const reduceEvent = (event) =>"))
    ]
    assert 'event.payload?.segment === "reasoning"' in reducer
    assert "previousSegment !== segment" in reducer
    assert "anchor = sequence" in reducer
    assert "assistantSegments.delete(event.run_id)" in reducer
    assert 'bubble.classList.add("chat-reasoning")' in interface
    assert 'isReasoning ? "Reasoning"' in interface
    assert 'el("details", { className: "chat-reasoning-disclosure" }' in interface
    assert 'el("summary", {}, "Reasoning")' in interface
    assert "disclosure.append(summary, content)" in interface
    assert "disclosure.ontoggle = () => chatCollapseOtherReasoning(disclosure)" in interface
    assert ".chat-bubble.chat-assistant.chat-reasoning" in STYLE
    assert ".chat-reasoning-disclosure" in STYLE
    reasoning_style = STYLE[
        STYLE.index(".chat-reasoning-disclosure {"):
        STYLE.index(".chat-bubble.chat-activity")
    ]
    assert 'content: "▸"' in reasoning_style
    assert "summary::-webkit-details-marker" in reasoning_style
    assert ".chat-reasoning-disclosure[open] > summary::before" in reasoning_style
    assert "transform: rotate(90deg)" in reasoning_style
    assert "approval control" not in interface.lower()
    assert "approval button" not in interface.lower()


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_reasoning_disclosures_allow_only_one_open_section():
    interface = APP[APP.index("const CHAT_HARNESSES"):
                    APP.index("// ── Tabs + boot")]
    helper = interface[
        interface.index("function chatCollapseOtherReasoning"):
        interface.index("function chatBubble")
    ]
    script = r"""
const first = {open: true};
const second = {open: true};
let queries = 0;
global.document = {
  querySelectorAll(selector) {
    if (selector !== ".chat-reasoning-disclosure[open]") throw new Error(selector);
    queries += 1;
    return [first, second];
  },
};
""" + helper + r"""
chatCollapseOtherReasoning(second);
const openingSecond = {first: first.open, second: second.open, queries};
first.open = true;
second.open = false;
chatCollapseOtherReasoning(second);
console.log(JSON.stringify({openingSecond, closingSecond: {
  first: first.open, second: second.open, queries,
}}));
"""
    assert run_js(script) == {
        "openingSecond": {"first": False, "second": True, "queries": 1},
        "closingSecond": {"first": True, "second": False, "queries": 1},
    }


def test_transcript_installs_snapshot_then_coalesces_keyed_live_updates():
    interface = APP[APP.index("const CHAT_HARNESSES"):
                    APP.index("// ── Tabs + boot")]
    keyed = interface[interface.index("function chatCreateTranscriptState"):
                      interface.index("async function renderInterface")]

    assert "snapshot.projection_version !== 3" in interface
    assert "chatTranscriptPageItems(snapshot)" in keyed
    assert "items.has(item.item_id)" in interface
    assert "nodes: new Map()" in keyed
    assert "dirty: new Set(items.keys())" in keyed
    assert "transcript.replaceChildren(...nodes)" in keyed
    assert "chatUpdateTranscriptNode(node, item, retry, conversation)" in keyed
    assert 'node.querySelector(".chat-assistant-body")' in keyed
    assert "body.replaceChildren(...rendered.childNodes)" in keyed
    assert "if (transcriptState.frame !== null) return" in keyed
    assert "transcriptState.frame = requestAnimationFrame" in keyed
    assert 'if (currentMode !== "chat")' in keyed
    assert "transcriptState.hiddenDirty = true" in keyed
    assert "sequence !== transcriptState.lastSequence + 1" in keyed
    assert "if (reconcilePromise" in keyed
    assert "`run:${runId}:assistant:${anchor}`" in keyed
    assert "assistant.text += event.payload?.text || \"\"" in keyed
    assert 'type === "usage"' in keyed
    assert "assistant.context_tokens = contextTokens" in keyed
    assert "transcriptState.throughSequence" in keyed
    assert "/events?after=${afterSequence}" in interface
    assert "/transcript`" in keyed
    assert "/messages?limit=100" not in interface[
      interface.index("const loadTranscript = async"):
      interface.index("await loadTranscript()")
    ]


def test_transcript_window_keeps_five_twenty_turn_pages_and_live_tail():
    helpers = APP[
        APP.index("function chatTranscriptPageItems"):
        APP.index("function chatTranscriptItemNode")
    ]
    script = r"""
const CHAT_TRANSCRIPT_PAGE_TURNS = 20;
const CHAT_TRANSCRIPT_MAX_PAGES = 5;
""" + helpers + r"""
function snapshot(conversationId, first, last, olderCursor) {
  return {
    conversation_id: conversationId,
    projection_version: 3,
    through_sequence: 140,
    controls: {active_run_id: null},
    older_cursor: olderCursor,
    truncation: last < 140 ? {reason: "turn_limit"} : null,
    items: Array.from({length: last - first + 1}, (_, offset) => {
      const turn = first + offset;
      return {
        item_id: `message:${turn}`,
        kind: "user",
        order_sequence: turn,
        message_id: turn,
        run_id: null,
        text: `prompt ${turn}`,
        state: "completed",
      };
    }),
  };
}
const state = chatCreateTranscriptState(snapshot("cv_test", 121, 140, "c120"));
for (const [first, last, cursor] of [
  [101, 120, "c100"], [81, 100, "c80"], [61, 80, "c60"],
  [41, 60, "c40"], [21, 40, "c20"], [1, 20, null],
]) chatMergeOlderTranscriptPage(state, snapshot("cv_test", first, last, cursor));

let overlap = "";
try {
  chatMergeOlderTranscriptPage(state, snapshot("cv_test", 1, 20, null));
} catch (error) { overlap = error.message; }

const beforeLiveUsers = state.order.filter(
  (id) => state.items.get(id)?.kind === "user",
).length;
state.items.set("message:141", {
  item_id: "message:141", kind: "user", order_sequence: 141,
  message_id: 141, run_id: null, text: "prompt 141", state: "queued",
});
chatTrackLiveTranscriptItem(state, "message:141", true);
const users = state.order.filter((id) => state.items.get(id)?.kind === "user");
console.log(JSON.stringify({
  pages: state.pages.length,
  beforeLiveUsers,
  users: users.length,
  hasOldest: state.items.has("message:1"),
  hasTailStart: state.items.has("message:121"),
  hasLive: state.items.has("message:141"),
  displaced: state.windowDisplaced,
  overlap,
}));
"""
    assert run_js(script) == {
        "pages": 5,
        "beforeLiveUsers": 100,
        "users": 81,
        "hasOldest": False,
        "hasTailStart": True,
        "hasLive": True,
        "displaced": True,
        "overlap": "Transcript history page overlaps loaded turns.",
    }


def test_transcript_history_load_is_retryable_and_preserves_scroll_anchor():
    keyed = APP[
        APP.index("function chatCreateTranscriptState"):
        APP.index("async function renderInterface")
    ]
    assert "CHAT_TRANSCRIPT_PAGE_TURNS = 20" in APP
    assert "CHAT_TRANSCRIPT_MAX_PAGES = 5" in APP
    assert "if (!cursor || pageState.olderLoading) return" in keyed
    assert "chatMergeOlderTranscriptPage(pageState, snapshot)" in keyed
    assert "pageState.olderError = error" in keyed
    assert "state.pendingPrepend" in keyed
    assert "anchor.offsetTop - anchorOffset" in keyed
    assert 'className: "chat-transcript-history"' in keyed
    assert 'className: "chat-transcript-window-gap"' in keyed
    assert "await reconcileTranscript(true)" in keyed
    assert ".chat-transcript-history" in STYLE
    assert ".chat-transcript-window-gap" in STYLE


def test_segmented_transcript_source_contract_is_versioned_and_run_scoped():
    interface = APP[APP.index("const CHAT_HARNESSES"):
                    APP.index("// ── Tabs + boot")]
    keyed = interface[interface.index("function chatCreateTranscriptState"):
                      interface.index("async function renderInterface")]

    assert "snapshot.projection_version !== 3" in interface
    assert "chatTranscriptPageItems(snapshot)" in keyed
    assert "assistant_cursor" in keyed
    assert "segment_anchor_sequence" in keyed
    assert "tool.started" in keyed
    assert "tool.completed" in keyed
    assert "permission.requested" in keyed
    assert "input.requested" in keyed
    assert ":assistant:${" in keyed


def test_connection_status_is_attached_to_transcript_without_visible_copy():
    interface = APP[APP.index("const CHAT_HARNESSES"):
                    APP.index("// ── Tabs + boot")]
    assert 'let streamStatus = "connecting"' in interface
    assert 'source.onopen = () => { watch.opened(); onState("connected"); };' in interface
    assert 'source.onerror = () => { onState("reconnecting"); watch.errored(); };' in interface
    assert "transcriptHost.title = `Connection: ${connectionLabel}`" in interface
    assert "`Conversation transcript; connection ${connectionLabel.toLowerCase()}`" in interface
    assert '"stream-disconnected"' in interface
    assert 'const state = el("div", { className: "chat-pane-state" })' not in interface
    assert "state.replaceChildren(chatStatePill" not in interface
    assert 'className: "chat-stream-state"' not in interface
    assert ".chat-stream-state" not in STYLE
    assert ".chat-state.state-idle.stream-disconnected" not in STYLE


def test_transcript_hides_routine_tools_but_keeps_actionable_activity():
    interface = APP[APP.index("const CHAT_HARNESSES"):
                    APP.index("// ── Tabs + boot")]
    reducer = interface[interface.index("const reduceEvent = (event) =>"):
                        interface.index("chatOpenStream(", interface.index(
                            "const reduceEvent = (event) =>"))]
    activity = reducer[
        reducer.index('} else if ([\n      "permission.requested"'):
        reducer.index("transcriptState.lastSequence = sequence")
    ]
    assert '"tool.started"' not in activity
    assert '"tool.completed"' not in activity
    assert '"permission.requested"' in activity
    assert '"input.requested"' in activity
    assert '"run.failed"' in activity
    assert '"run.interrupted"' in activity
    assert '"run.unknown"' in activity


def test_transcript_follow_pauses_for_reading_and_offers_jump_to_latest():
    interface = APP[APP.index("const CHAT_HARNESSES"):
                    APP.index("// ── Tabs + boot")]
    assert (
        "transcript.scrollHeight - transcript.scrollTop "
        "- transcript.clientHeight <= 32"
    ) in interface
    assert "const previousTop = transcript.scrollTop" in interface
    assert "transcript.scrollTop = followTail" in interface
    assert "? transcript.scrollHeight" in interface
    assert ": anchor?.isConnected ? anchor.offsetTop - anchorOffset : previousTop" in interface
    assert "const followTail = shouldFollow()" in interface
    assert 'className: "chat-jump-latest"' in interface
    assert 'ariaLabel: "Jump to latest message"' in interface
    assert "transcript.onscroll = updateTranscriptFollow" in interface
    assert "jumpToLatest.hidden = followTranscriptTail" in interface
    assert "transcript.scrollTop = transcript.scrollHeight" in interface


def test_composer_is_retry_safe_and_has_turn_controls():
    interface = APP[APP.index("const CHAT_HARNESSES"):
                    APP.index("// ── Tabs + boot")]
    assert "chatPendingSend.key" in interface
    assert "retry keeps this exact send" in interface
    assert 'event.key === "Enter" && !event.shiftKey' in interface
    assert "function chatQueuedCount(messages)" in interface
    assert 'className: "chat-queue-state"' in interface
    assert 'queueState.textContent = `${queued} queued`' in interface
    assert 'conversation.state !== "running"' in interface
    assert 'type === "run.started") message.state = "running"' in interface
    assert 'textContent: "Interrupt"' not in interface
    assert 'textContent: "Retry"' in interface
    assert 'textContent: "Close"' in interface
    assert 'textContent: "Analytics"' in interface
    assert 'textContent: "Stop"' in interface
    stop_control = interface[
        interface.index("const stop ="):
        interface.index("const pending =", interface.index("const stop ="))
    ]
    assert 'title: "Interrupt the active turn"' in stop_control
    assert "disabled: true" not in stop_control
    stop_handler = interface[
        interface.index("stop.onclick ="):
        interface.index("composer.onkeydown", interface.index("stop.onclick ="))
    ]
    assert 'conversation.state !== "running"' in stop_handler
    assert "if (!stopRequest) stopRequest = { key: requestKey() }" in stop_handler
    assert "/interruptions`" in stop_handler
    assert '"POST", {}, stopRequest.key' in stop_handler
    assert "stopRequest = null" in stop_handler
    assert (
        'stop.disabled = (conversation.state !== "running" && !lingering)\n'
        "      || closing || Boolean(stopRequest)"
        in interface
    )
    assert 'stop.textContent = stopRequest ? "Stopping…" : "Stop"' in interface
    assert (
        '["run.completed", "run.failed", "run.interrupted", "run.unknown"]'
        in interface
    )
    assert 'className: "chat-title-button"' in interface
    assert 'title: "Rename conversation"' in interface
    assert 'textContent: "Rename"' not in interface
    assert "actions.append(analytics, close)" in interface
    assert "/interruptions" in interface
    close_handler = interface[
        interface.index("close.onclick ="):
        interface.index("actions.append", interface.index("close.onclick ="))
    ]
    assert "confirm(" not in close_handler
    assert "const latest = await chatApi(" in close_handler
    assert "{ version: latest.version, state: \"closed\" }" in close_handler
    assert 'close.textContent = "Closing…"' in close_handler
    assert "const closing = !closed && Boolean(conversation.close_requested_at)" in interface
    assert "close.disabled = sprintManaged || closed || closing" in interface
    assert 'close.textContent = closing ? "Closing…" : "Close"' in interface
    assert '"conversation.close.requested"' in interface
    assert "chatCloseForSwitch(selectedConversation)" in interface
    assert "Finish the current turn and queued messages before switching chats." in interface
    assert 'item.state !== "closed"' in interface
    shell_switch = interface[
        interface.index('button.onclick = () => {', interface.index("chat-shell-name")):
        interface.index("rail.append(shellRow);", interface.index("chat-shell-name"))
    ]
    assert "chatCloseForSwitch" not in shell_switch


def test_closed_chat_composer_offers_reopen():
    interface = APP[APP.index("const CHAT_HARNESSES"):
                    APP.index("// ── Tabs + boot")]
    assert "const reopenable = closed && !sprintScoped" in interface
    assert "composer.disabled = Boolean(unavailableReason)" in interface
    assert "|| closing || (closed && !reopenable)" in interface
    assert "send.disabled = Boolean(unavailableReason)" in interface
    assert (
        "This conversation is closed — send a message to reopen it."
        in interface
    )
    assert '"conversation.reopened"' in interface
    reopen_reduce = interface[
        interface.index('if (type === "conversation.reopened")'):
        interface.index('if (["run.completed", "run.failed"',
                        interface.index(
                            'if (type === "conversation.reopened")'))
    ]
    assert 'conversation.state = "idle"' in reopen_reduce
    assert "conversation.closed_at = null" in reopen_reduce
    assert "conversation.close_requested_at = null" in reopen_reduce


def test_chat_switch_refetches_authoritative_version_before_close():
    interface = APP[APP.index("const CHAT_HARNESSES"):
                    APP.index("// ── Tabs + boot")]
    close_for_switch = interface[
        interface.index("async function chatCloseForSwitch"):
        interface.index("function chatBubble")
    ]
    assert "const latest = await chatApi(" in close_for_switch
    assert 'if (latest.state === "closed") return true' in close_for_switch
    assert '["idle", "waiting", "error"].includes(latest.state)' in close_for_switch
    assert "{ version: latest.version, state: \"closed\" }" in close_for_switch
    assert "Object.assign(conversation, closed)" in close_for_switch
    assert "{ version: conversation.version" not in close_for_switch


def test_conversation_identity_uses_shell_context_and_neutral_user_label():
    interface = APP[APP.index("const CHAT_HARNESSES"):
                    APP.index("// ── Tabs + boot")]
    assert 'kind === "user" ? "You"' in interface
    assert "chatShellLabel(conversation)" in interface
    assert "chatHeaderLabel(conversation)" in interface
    assert "chatStartedLabel(conversation)" in interface
    assert '"Untitled chat"' in interface
    assert 'className: "chat-history-context"' in interface
    assert 'className: "chat-shell-shortname"' in interface
    assert "chatPaintShellState(button, openByShell.get(item.shell_id))" in interface


def test_message_bubbles_show_local_creation_time_and_omit_invalid_values():
    helper = APP[
        APP.index("function chatMessageTimeLabel"):
        APP.index("function chatShellLabel")
    ]
    bubble = APP[
        APP.index("function chatContextTokenLabel"):
        APP.index("function chatTranscriptAtBottom")
    ]
    script = r"""
process.env.TZ = "UTC";
function el(tag, props = {}, ...children) {
  return {
    tag, ...props, children,
    classList: { add() {} },
    append(...items) { this.children.push(...items); },
  };
}
function mdBlock(body) { return el("div", { className: "md" }, body); }
function chatShellLabel() { return "Shell"; }
const fmt = (value) => value.toLocaleString("en-US");
""" + helper + bubble + r"""
const createdAt = "2026-08-06T06:17:00+02:00";
const user = chatBubble("user", "hello", "completed", null, createdAt);
const userWithTokens = chatBubble("user", "hello", "", null, createdAt, 12345);
const assistant = chatBubble("assistant", "hello", "", null, createdAt, 12345);
const assistantWithoutTokens = chatBubble("assistant", "hello", "", null, createdAt);
const activity = chatBubble("activity", "working");
console.log(JSON.stringify({
  valid: chatMessageTimeLabel(createdAt),
  missing: chatMessageTimeLabel(null),
  invalid: chatMessageTimeLabel("not-a-time"),
  header: {
    className: user.children[0].className,
    who: user.children[0].children[0].children[0],
    timeTag: user.children[0].children[1].tag,
    timeClass: user.children[0].children[1].className,
    dateTime: user.children[0].children[1].dateTime,
    time: user.children[0].children[1].children[0],
  },
  activityHeaderItems: activity.children[0].children.length,
  assistantToken: {
    className: assistant.children.at(-1).className,
    text: assistant.children.at(-1).children[0],
  },
  userHasToken: userWithTokens.children.some(
    (child) => child.className === "chat-context-tokens"),
  assistantWithoutTokensHasToken: assistantWithoutTokens.children.some(
    (child) => child.className === "chat-context-tokens"),
}));
"""
    assert run_js(script) == {
        "valid": "04:17",
        "missing": "",
        "invalid": "",
        "header": {
            "className": "chat-bubble-head",
            "who": "You",
            "timeTag": "time",
            "timeClass": "chat-message-time",
            "dateTime": "2026-08-06T06:17:00+02:00",
            "time": "04:17",
        },
        "activityHeaderItems": 1,
        "assistantToken": {
            "className": "chat-context-tokens",
            "text": "12k tok",
        },
        "userHasToken": False,
        "assistantWithoutTokensHasToken": False,
    }
    transcript_item = APP[
        APP.index("function chatTranscriptItemNode"):
        APP.index("function chatUpdateTranscriptNode")
    ]
    assert "item.created_at" in transcript_item


def test_shell_rail_mail_badge_only_renders_for_unread_messages():
    helper = APP[
        APP.index("function chatUnreadBadge(shell, onDrained)"):
        APP.index("function chatHeaderLabel(conversation)")
    ]
    script = r"""
const document = {
  createElement(tag) {
    return {
      tag, nodeType: 1, children: [],
      append(...children) { this.children.push(...children); },
    };
  },
  createTextNode(value) { return { nodeType: 3, textContent: String(value) }; },
};
const el = (t, props = {}, ...kids) => {
  const n = Object.assign(document.createElement(t), props);
  for (const k of kids) n.append(k?.nodeType ? k : document.createTextNode(k ?? ""));
  return n;
};
""" + helper + r"""
const none = chatUnreadBadge({ unread_message_count: 0 });
const badge = chatUnreadBadge({ unread_message_count: 3 });
console.log(JSON.stringify({
  none,
  badge: {
    tag: badge.tag,
    type: badge.type,
    className: badge.className,
    title: badge.title,
    ariaLabel: badge.ariaLabel,
    faces: badge.children.map((face) => [face.className, face.children[0].textContent]),
    clickable: typeof badge.onclick,
  },
}));
"""
    assert run_js(script) == {
        "none": None,
        "badge": {
            "tag": "button",
            "type": "button",
            "className": "chat-shell-mail",
            "title": "3 unread messages — click to mark all read",
            "ariaLabel": "3 unread messages — mark all read",
            "faces": [["mail-idle", "📩"], ["mail-drain", "✕"]],
            "clickable": "function",
        },
    }
    interface = APP[
        APP.index("async function renderInterface"):
        APP.index("// ── Tabs + boot")
    ]
    assert "const mail = chatUnreadBadge(shell, (left) =>" in SHELL_INDICATORS
    assert "chatPaintShellIndicators(statusItem, item)" in interface
    assert ".chat-shell-mail" in STYLE
    assert ".chat-shell-mail:hover .mail-drain" in STYLE
    assert "pointer-events: auto" in STYLE[STYLE.index(".chat-shell-mail {"):]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_mail_badge_drain_confirm_posts_seen_id_and_repaints():
    script = r"""
class FakeElement {
  constructor(tag) {
    this.tag = tag;
    this.nodeType = 1;
    this.children = [];
    this.className = "";
    this.attrs = {};
    this.classList = { toggle: (name, on) => {
      const names = new Set(this.className.split(" ").filter(Boolean));
      if (on) names.add(name); else names.delete(name);
      this.className = [...names].join(" ");
    } };
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  setAttribute(k, v) { this.attrs[k] = v; }
  closest(selector) { return selector === ".chat-shell-row" ? target.row : null; }
  getBoundingClientRect() { return this.rect || { left: 0, top: 0, bottom: 0, height: 120 }; }
  remove() { document.body.children = document.body.children.filter((n) => n !== this); }
  focus() { document.activeElement = this; }
  click() { return this.onclick?.(); }
  get isConnected() { return true; }
  get textContent() {
    return this.children.map((c) => typeof c === "string" ? c : c.textContent).join("");
  }
}
const document = { body: new FakeElement("body"), activeElement: null };
const el = (tag, props = {}, ...children) => {
  const node = Object.assign(new FakeElement(tag), props);
  node.style = {};
  node.append(...children);
  return node;
};
const innerHeight = 800;
let modalSequence = 0;
const calls = [];
const toasts = [];
const api = async (path, method, body) => {
  calls.push({ path, method, body });
  return { drained: 30, unread_message_count: 1, max_unread_message_id: 91 };
};
const toast = (msg) => toasts.push(msg);
const chatHash = () => "";
""" + SHELL_INDICATORS + r"""
const target = { row: new FakeElement("div"), status: new FakeElement("span") };
const shell = {
  shell_id: 7, shortname: "DEV2", unread_message_count: 30, max_unread_message_id: 88,
};
target.row.rect = { left: 10, top: 700, bottom: 740 };
chatPaintShellIndicators(target, shell);
target.status.children[0].onclick();
const lowRow = { ...document.body.children[0].children[0].style };
document.body.children[0].closeModal();
target.row.rect = { left: 10, top: 300, bottom: 340 };
target.status.children[0].onclick();
const overlay = document.body.children[0];
const panel = overlay.children[0];
const [cancel, confirm] = panel.children[2].children;
const opened = {
  overlay: overlay.className,
  role: panel.attrs.role,
  title: panel.children[0].textContent,
  body: panel.children[1].textContent,
  focused: document.activeElement === confirm,
  underRow: { ...panel.style },
  lowRow,
};
panel.onkeydown({ key: "Enter", target: confirm, preventDefault() {} });
(async () => {
  await new Promise((r) => setTimeout(r, 0));
  console.log(JSON.stringify({
    opened,
    calls,
    toasts,
    closed: document.body.children.length === 0,
    status: target.status.textContent,
    hasMail: target.row.className,
    cancelLabel: cancel.textContent,
  }));
})();
"""
    assert run_js(script) == {
        "opened": {
            "overlay": "modal-overlay slide-confirm-overlay",
            "role": "alertdialog",
            "title": "Drain DEV2's inbox?",
            "body": (
                "Mark 30 unread messages read. They stay in history; "
                "the shell will not see them in its check."
            ),
            "focused": True,
            "underRow": {"left": "10px", "top": "346px"},
            "lowRow": {"left": "10px", "top": "574px"},
        },
        "calls": [{
            "path": "/shells/7/inbox/drain",
            "method": "POST",
            "body": {"through_message_id": 88},
        }],
        "toasts": ["DEV2: 30 marked read"],
        "closed": True,
        "status": "📩✕",
        "hasMail": "has-mail",
        "cancelLabel": "Cancel",
    }
    assert "from { transform: translateX(-110%); opacity: 0; }" in STYLE


def test_interface_owns_scroll_with_fixed_history_and_conversation_controls():
    assert "body.interface-view { height: 100dvh; overflow: hidden; }" in STYLE
    assert "height: calc(100dvh - 52px);" in STYLE
    assert ".chat-layout {" in STYLE
    assert "height: 100%; min-height: 0; background: var(--panel2);" in STYLE
    assert ".chat-rail { padding: .8rem .6rem; overflow-y: auto; }" in STYLE
    assert "min-height: 0; overflow: hidden; background: var(--panel);" in STYLE
    assert (
        ".chat-history-list { flex: 1 1 auto; min-height: 0; "
        "overflow-y: auto; padding: .5rem; }"
    ) in STYLE
    assert "height: 100%; overflow-y: auto;" in STYLE


def test_shell_rail_hides_labels_but_retains_ordered_flavor_dividers():
    interface = APP[APP.index("async function renderInterface"):
                    APP.index("// ── Tabs + boot")]
    assert (
        '"admin", "planner", "dev", "reviewer", "devops"'
    ) in APP
    assert '"cartographer"' not in APP
    assert "const shells = allShells;" in interface
    assert "const orderedShells = orderedFlavors.flatMap" in interface
    assert "for (const item of orderedShells)" in interface
    assert 'const flavor = item.flavor || "bespoke"' in interface
    assert "previousFlavor && flavor !== previousFlavor" in interface
    assert 'className: "chat-shell-divider", role: "separator"' in interface
    assert 'className: "chat-shell-group"' not in interface
    assert ".chat-shell-group" not in STYLE
    assert ".chat-shell-divider" in STYLE
    assert ".sprint-board" in STYLE
    assert ".an-sprint" not in STYLE


def test_history_metadata_and_all_shell_accents_poll_without_repainting_interface():
    interface = APP[APP.index("const CHAT_HARNESSES"):
                    APP.index("// ── Tabs + boot")]
    assert "const CHAT_HISTORY_POLL_MS = 2000" in interface
    assert "if (chatHistoryPollTimer) clearInterval(chatHistoryPollTimer)" in interface
    assert "const historyItems = new Map()" in interface
    assert "const shellItems = new Map()" in interface
    assert "historyItems.set(conversation.conversation_id, item)" in interface
    assert "shellItems.set(item.shell_id, button)" in interface
    assert "`/conversations?open=true&limit=100${suffix}`" in interface
    assert "generation !== chatRenderGeneration || !chatHistoryPollTimer" in interface
    assert "historyItems.get(conversation.conversation_id)" in interface
    assert "chatPaintHistoryItem(item, conversation)" in interface
    assert "item.name.textContent = chatConversationName(conversation)" in interface
    assert "chatPaintStar(item.star, Boolean(conversation.starred))" in interface
    assert "selectedConversation = acceptSummary(conversation)" in interface
    assert "const nextOpenByShell = new Map()" in interface
    assert "nextOpenByShell.set(" in interface
    assert "for (const [shellId, button] of shellItems)" in interface
    assert "chatPaintShellState(button, nextOpenByShell.get(shellId))" in interface
    assert "if (document.hidden || historyPollInFlight) return" in interface
    assert "finally { historyPollInFlight = false; }" in interface
    assert "setInterval(pollHistory, CHAT_HISTORY_POLL_MS)" in interface
    poll = interface[interface.index("const pollHistory = async"):
                     interface.index("chatHistoryPollTimer = setInterval")]
    assert "renderInterface(" not in poll


def test_interface_arrival_defers_configuration_and_phases_history_requests():
    interface = APP[APP.index("async function renderInterface"):
                    APP.index("// ── Tabs + boot")]
    loader = APP[APP.index("function chatLoadConfiguration"):
                     APP.index("function chatStopStream")]
    open_chat = interface[interface.index("const loadTranscript = async"):
                          interface.index("await loadTranscript()")]

    assert "/models" not in open_chat
    assert "/flavor-defaults" not in open_chat
    assert 'api("/flavor-defaults")' in loader
    assert "loadModelCatalogue()" in loader
    assert "if (chatConfigurationPromise) return chatConfigurationPromise" in loader
    assert "chatConfigurationPromise = null" in loader
    assert "request.then(clear, clear)" in loader
    assert "let chatConfiguration =" not in APP
    assert "let chatHarnessDefaults" not in APP
    assert 'chatApi("/conversations?open=true&limit=100")' in interface
    assert "starred=false&limit=20" in interface
    assert "starred=true&limit=100" in interface
    assert "const recentPage = await recentRequest" in interface
    assert "loadStars();" in interface
    assert "await loadStars()" not in interface
    assert 'textContent: "Retry"' in interface
    assert "chatRenderNew(pane, shell, defaults, catalog)" in interface


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
@pytest.mark.parametrize("state", [None, "idle", "closed", "running", "sprint"])
def test_new_chat_request_log_skips_configuration_and_closes_before_create(state):
    api_helpers = APP[APP.index("async function api("):
                      APP.index("// Bound reads only:")]
    catalogue = APP[APP.index("let modelCatalogue = null;"):
                    APP.index("async function renderDefaultModels")]
    loader = APP[APP.index("let chatConfigurationPromise = null;"):
                 APP.index("function chatStopStream")]
    close = APP[APP.index("async function chatCloseForSwitch"):
                APP.index("function chatContextTokenLabel")]
    create = APP[APP.index("function chatCreateConversation"):
                 APP.index("async function reviewObservationApi")]
    release = APP[APP.index("async function chatWithShellRelease"):
                  APP.index("function chatModeHash")]
    handler = APP[APP.index("  newChat.onclick = async"):
                  APP.index("  configure.onclick = async")]
    # Spec 270: one catalogue read rides along, un-awaited; the configuration
    # load (flavor defaults) still stays out of the path.
    watch = APP[APP.index("const CATALOGUE_WATCH_MS"):
                APP.index("// ── Analytics ──")]
    script = api_helpers + catalogue + watch + loader + close + create + release + r"""
const state = STATE;
const requests = [], notices = [];
const shell = {shell_id: "sh_dev", shortname: "DEV1"};
let activeTab = "interface";
const selectedConversation = state === null ? null : {
  conversation_id: "cv_old", state: state === "sprint" ? "running" : state,
  scope: state === "sprint" ? "sprint" : "interactive", version: 1,
};
const newChat = {}, configure = {};
globalThis.location = {hash: ""};
const chatHash = (shortname, id) => `${shortname}/${id}`;
function toast(message) { notices.push(message); }
function chatBusyToast(error) { throw error; }
let finishClose;
globalThis.fetch = async (url, options) => {
  requests.push({url, method: options.method,
    body: options.body ? JSON.parse(options.body) : null});
  if (url === "/api/conversations/cv_old") {
    if (options.method === "PATCH")
      return new Promise((resolve) => { finishClose = () => resolve({
        ok: true, json: async () => ({...selectedConversation, state: "closed", version: 3}),
      }); });
    return {ok: true, json: async () => ({...selectedConversation, version: 2})};
  }
  if (url === "/api/conversations" && options.method === "POST")
    return {ok: true, json: async () => ({conversation_id: "cv_new"})};
  if (url === "/api/models")
    return {ok: true, json: async () => ({stale: false, harnesses: {}})};
  throw new Error("unexpected request " + url);
};
""" + handler + r"""
(async () => {
  const pending = newChat.onclick();
  await new Promise(setImmediate);
  const beforeClose = {requests: [...requests], hash: location.hash};
  if (finishClose) finishClose();
  await pending;
  console.log(JSON.stringify({requests, beforeClose, notices, hash: location.hash}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script.replace("STATE", json.dumps(state)))
    read = {"url": "/api/conversations/cv_old", "method": "GET", "body": None}
    close_request = {
        "url": "/api/conversations/cv_old", "method": "PATCH",
        "body": {"version": 2, "state": "closed"},
    }
    create_request = {
        "url": "/api/conversations", "method": "POST",
        "body": {"shell_id": "sh_dev"},
    }
    expected = [] if state in (None, "sprint") else [read]
    if state == "idle":
        expected.append(close_request)
        assert result["beforeClose"] == {"requests": expected, "hash": ""}
    if state != "running":
        expected.append({"url": "/api/models", "method": "GET", "body": None})
        expected.append(create_request)
    assert result["requests"] == expected
    assert result["hash"] == ("" if state == "running" else "DEV1/cv_new")
    assert bool(result["notices"]) is (state == "running")


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
@pytest.mark.parametrize("first_response", ["/api/models", "/api/flavor-defaults"])
@pytest.mark.parametrize("already_configuring", [False, True])
def test_configure_open_requests_cached_catalogue_and_defaults_concurrently(
    first_response, already_configuring,
):
    api_helpers = APP[APP.index("async function api("):
                      APP.index("function requestKey()")]
    catalogue = APP[APP.index("let modelCatalogue = null;"):
                    APP.index("async function renderDefaultModels")]
    loader = APP[APP.index("let chatConfigurationPromise = null;"):
                 APP.index("function chatStopStream")]
    handler = APP[APP.index("  configure.onclick = async"):
                  APP.index("  side.append(", APP.index("  configure.onclick = async"))]
    start = APP.index("  if (configuring) {", APP.index("async function renderInterface"))
    configuring = APP[start:APP.index("  if (!selectedId) {", start)]
    script = api_helpers + catalogue + loader + r"""
const configure = {}, root = {}, shell = {shortname: "DEV1"};
const CHAT_CONFIGURE_ROUTE = "configure";
const chatRouteConversation = ALREADY_CONFIGURING ? CHAT_CONFIGURE_ROUTE : "";
const selectedConversation = null;
const chatCloseForSwitch = async () => true;
const chatHash = (shortname, id) => `${shortname}/${id}`;
globalThis.location = {hash: ""};
const pane = {replaceChildren() {}};
const el = () => ({});
const generation = 1, chatRenderGeneration = 1;
const requests = [], rendered = [], notices = [];
const pendingResponses = new Map();
globalThis.fetch = (url, options) => {
  requests.push({url, method: options.method});
  return new Promise((resolve) => pendingResponses.set(url, resolve));
};
function respond(url) {
  const data = url === "/api/models"
    ? {catalogue_generation: "generation-a", stale: false, harnesses: {}}
    : {flavors: {}};
  pendingResponses.get(url)({ok: true, json: async () => data});
}
function toast(message) { notices.push(message); }
async function chatRenderNew(pane, shell, defaults, catalog) {
  rendered.push({defaults, catalog});
}
let rendering;
function renderInterface(root) {
  rendering = (async () => {
    const configuring = true;
""" + configuring + r"""
  })();
}
""" + handler + r"""
(async () => {
  await configure.onclick();
  if (!ALREADY_CONFIGURING) renderInterface(root);
  const shared = chatLoadConfiguration();
  await new Promise(setImmediate);
  const beforeResponses = {requests: [...requests], rendered: rendered.length};
  respond(FIRST_RESPONSE);
  await new Promise(setImmediate);
  const afterFirst = {requests: [...requests], rendered: rendered.length};
  respond(FIRST_RESPONSE === "/api/models" ? "/api/flavor-defaults" : "/api/models");
  await Promise.all([rendering, shared]);
  console.log(JSON.stringify({beforeResponses, afterFirst, requests, rendered, notices,
    hash: location.hash}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script.replace("ALREADY_CONFIGURING", json.dumps(already_configuring))
                    .replace("FIRST_RESPONSE", json.dumps(first_response)))
    requests = [
        {"url": "/api/models", "method": "GET"},
        {"url": "/api/flavor-defaults", "method": "GET"},
    ]
    assert result["beforeResponses"] == {"requests": requests, "rendered": 0}
    assert result["afterFirst"] == {"requests": requests, "rendered": 0}
    assert result["requests"] == requests
    assert result["rendered"] == [{
        "defaults": {"flavors": {}},
        "catalog": {"catalogue_generation": "generation-a", "stale": False,
                    "harnesses": {}},
    }]
    assert result["notices"] == []
    assert result["hash"] == ("" if already_configuring else "DEV1/configure")


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_ordinary_catalogue_generation_reports_only_new_available_models_once():
    api_helpers = APP[APP.index("async function api("):
                      APP.index("function requestKey()")]
    catalogue = APP[APP.index("let modelCatalogue = null;"):
                    APP.index("async function renderDefaultModels")]
    loader = APP[APP.index("let chatConfigurationPromise = null;"):
                 APP.index("function chatStopStream")]
    script = api_helpers + catalogue + loader + r"""
const calls = [], notices = [];
let current = {catalogue_generation: "generation-a", stale: false, harnesses: {
  codex: {models: [{id: "old", availability: "available"}]},
}};
globalThis.fetch = async (url) => {
  calls.push(url);
  if (url !== "/api/models" && url !== "/api/flavor-defaults")
    throw new Error("unexpected request " + url);
  return {ok: true, json: async () => url === "/api/models" ? current : {flavors: {}}};
};
function toast(message) { notices.push(message); }
(async () => {
  const [first, shared] = await Promise.all([chatLoadConfiguration(), chatLoadConfiguration()]);
  const initialNotices = [...notices];
  await chatLoadConfiguration();
  current = {...current, catalogue_generation: "generation-b", harnesses: {codex: {models: [
    ...current.harnesses.codex.models,
    {id: "new", availability: "available"},
    {id: "hidden", availability: "advisory"},
  ]}}};
  await chatLoadConfiguration();
  await chatLoadConfiguration();
  current = {...current, catalogue_generation: "generation-c", stale: true,
    harnesses: {...current.harnesses, claude: {models: [{id: "newer", availability: "available"}]}}};
  await chatLoadConfiguration();
  const staleNotices = [...notices];
  current = {...current, stale: false};
  await chatLoadConfiguration();
  console.log(JSON.stringify({calls, notices, initialNotices, staleNotices, shared: first === shared}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script)
    assert result["shared"] is True
    assert result["calls"] == ["/api/models", "/api/flavor-defaults"] * 6
    assert result["initialNotices"] == []
    assert result["staleNotices"] == ["New models available!\ncodex: new"]
    assert result["notices"] == [
        "New models available!\ncodex: new",
        "New models available!\nclaude: newer",
    ]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
@pytest.mark.parametrize("newer_refresh", [False, True])
@pytest.mark.parametrize("older_starts_first", [False, True])
def test_superseded_catalogue_response_preserves_newer_toast_baseline(
    newer_refresh, older_starts_first,
):
    api_helpers = APP[APP.index("async function api("):
                      APP.index("function requestKey()")]
    catalogue = APP[APP.index("let modelCatalogue = null;"):
                    APP.index("async function renderDefaultModels")]
    script = api_helpers + catalogue + r"""
const calls = [], notices = [], responses = [];
const oldCatalog = {catalogue_generation: "generation-a", stale: false, harnesses: {
  codex: {models: [
    {id: "old", availability: "available"},
    {id: "retired", availability: "available"},
  ]},
}};
const newCatalog = {catalogue_generation: "generation-b", stale: false, harnesses: {
  codex: {models: [
    {id: "old", availability: "available"},
    {id: "new", availability: "available"},
  ]},
}};
globalThis.fetch = (url) => {
  calls.push(url);
  return new Promise((resolve) => responses.push((catalog) => resolve({
    ok: true, json: async () => catalog,
  })));
};
function toast(message) { notices.push(message); }
function snapshot() {
  return {notices: [...notices], generation: modelCatalogue.catalogue_generation};
}
(async () => {
  const initial = loadModelCatalogue();
  responses[0](oldCatalog);
  await initial;
  const initialNotices = [...notices];
  const firstRead = loadModelCatalogue(OLDER_STARTS_FIRST ? false : NEWER_REFRESH);
  const secondRead = loadModelCatalogue(OLDER_STARTS_FIRST ? NEWER_REFRESH : false);
  const olderRead = OLDER_STARTS_FIRST ? firstRead : secondRead;
  const newerRead = OLDER_STARTS_FIRST ? secondRead : firstRead;
  const beforeResponses = {calls: [...calls], notices: [...notices]};
  responses[OLDER_STARTS_FIRST ? 2 : 1](newCatalog);
  await newerRead;
  const afterNewerRead = snapshot();
  responses[OLDER_STARTS_FIRST ? 1 : 2](oldCatalog);
  await olderRead;
  const afterOlderRead = snapshot();
  const repeatedRead = loadModelCatalogue();
  responses[3](newCatalog);
  await repeatedRead;
  console.log(JSON.stringify({calls, initialNotices, beforeResponses,
    afterNewerRead, afterOlderRead, afterRepeatedRead: snapshot()}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script.replace("NEWER_REFRESH", json.dumps(newer_refresh))
                    .replace("OLDER_STARTS_FIRST", json.dumps(older_starts_first)))
    newer_request = "/api/models?refresh=1" if newer_refresh else "/api/models"
    requests = ["/api/models"] + (["/api/models", newer_request] if older_starts_first
                                  else [newer_request, "/api/models"])
    expected = {"notices": ["New models available!\ncodex: new"],
                "generation": "generation-b"}
    assert result["initialNotices"] == []
    assert result["beforeResponses"] == {"calls": requests, "notices": []}
    assert result["afterNewerRead"] == expected
    assert result["afterOlderRead"] == expected
    assert result["afterRepeatedRead"] == expected
    assert result["calls"] == requests + ["/api/models"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_cached_catalogue_read_does_not_supersede_deferred_refresh():
    api_helpers = APP[APP.index("async function api("):
                      APP.index("function requestKey()")]
    catalogue = APP[APP.index("let modelCatalogue = null;"):
                    APP.index("async function renderDefaultModels")]
    script = api_helpers + catalogue + r"""
const calls = [], notices = [], responses = [];
const oldCatalog = {catalogue_generation: "generation-a", stale: false, harnesses: {
  codex: {models: [{id: "old", availability: "available"}]},
}};
const newCatalog = {...oldCatalog, catalogue_generation: "generation-b", harnesses: {
  codex: {models: [...oldCatalog.harnesses.codex.models,
    {id: "new", availability: "available"}]},
}};
globalThis.fetch = (url) => {
  calls.push(url);
  return new Promise((resolve) => responses.push((catalog) => resolve({
    ok: true, json: async () => catalog,
  })));
};
function toast(message) { notices.push(message); }
function snapshot() {
  return {notices: [...notices], generation: modelCatalogue.catalogue_generation};
}
(async () => {
  const initial = loadModelCatalogue();
  responses[0](oldCatalog);
  await initial;
  const refresh = loadModelCatalogue(true);
  const cachedRead = loadModelCatalogue();
  const beforeResponses = {calls: [...calls], ...snapshot()};
  responses[2](oldCatalog);
  await cachedRead;
  const afterCachedRead = snapshot();
  responses[1](newCatalog);
  await refresh;
  const afterRefresh = snapshot();
  const repeatedRefresh = loadModelCatalogue(true);
  // Even an explicit refresh cannot diff or replace the same generation.
  responses[3]({...newCatalog, harnesses: {codex: {models: [
    ...newCatalog.harnesses.codex.models,
    {id: "same-generation", availability: "available"},
  ]}}});
  await repeatedRefresh;
  console.log(JSON.stringify({calls, beforeResponses, afterCachedRead, afterRefresh,
    afterRepeatedRefresh: snapshot(), baseline: modelCatalogue}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script)
    requests = ["/api/models", "/api/models?refresh=1", "/api/models"]
    assert result["beforeResponses"] == {
        "calls": requests, "notices": [], "generation": "generation-a",
    }
    assert result["afterCachedRead"] == {"notices": [], "generation": "generation-a"}
    expected = {"notices": ["New models available!\ncodex: new"],
                "generation": "generation-b"}
    assert result["afterRefresh"] == expected
    assert result["afterRepeatedRefresh"] == expected
    assert result["baseline"]["harnesses"]["codex"]["models"] == [
        {"id": "old", "availability": "available"},
        {"id": "new", "availability": "available"},
    ]
    assert result["calls"] == requests + ["/api/models?refresh=1"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
@pytest.mark.parametrize("generation_time", ["refresh_completed_at", "fetched_at"])
def test_unseen_older_catalogue_generation_preserves_baseline(generation_time):
    api_helpers = APP[APP.index("async function api("):
                      APP.index("function requestKey()")]
    catalogue = APP[APP.index("let modelCatalogue = null;"):
                    APP.index("async function renderDefaultModels")]
    script = api_helpers + catalogue + r"""
const calls = [], notices = [], responses = [];
const baseline = {catalogue_generation: "generation-m", stale: false,
  fetched_at: "2026-09-30T12:00:00+00:00",
  [GENERATION_TIME]: "2026-09-30T13:00:00.000002+00:00",
  harnesses: {codex: {models: [{id: "old", availability: "available"}]}},
};
const older = {...baseline, catalogue_generation: "generation-z",
  fetched_at: "2026-09-30T14:00:00+00:00",
  [GENERATION_TIME]: "2026-09-30T13:00:00.000001+00:00",
  harnesses: {codex: {models: [{id: "retired", availability: "available"}]}},
};
const newer = {...baseline, catalogue_generation: "generation-a",
  [GENERATION_TIME]: "2026-09-30T13:00:00.000003+00:00",
  harnesses: {codex: {models: [...baseline.harnesses.codex.models,
    {id: "new", availability: "available"}]}},
};
globalThis.fetch = (url) => {
  calls.push(url);
  return new Promise((resolve) => responses.push((catalog) => resolve({
    ok: true, json: async () => catalog,
  })));
};
function toast(message) { notices.push(message); }
(async () => {
  const initial = loadModelCatalogue();
  const olderRead = loadModelCatalogue();
  responses[0](baseline);
  await initial;
  responses[1](older);
  await olderRead;
  const afterOlderRead = {notices: [...notices], baseline: modelCatalogue};
  const newerRead = loadModelCatalogue();
  responses[2](newer);
  await newerRead;
  console.log(JSON.stringify({calls, afterOlderRead, notices,
    generation: modelCatalogue.catalogue_generation}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script.replace("GENERATION_TIME", json.dumps(generation_time)))
    assert result["afterOlderRead"]["notices"] == []
    assert result["afterOlderRead"]["baseline"]["catalogue_generation"] == "generation-m"
    assert result["afterOlderRead"]["baseline"]["harnesses"]["codex"]["models"] == [
        {"id": "old", "availability": "available"},
    ]
    assert result["notices"] == ["New models available!\ncodex: new"]
    assert result["generation"] == "generation-a"
    assert result["calls"] == ["/api/models"] * 3


def test_history_more_and_deep_links_are_keyed_and_failure_isolated():
    interface = APP[APP.index("async function renderInterface"):
                    APP.index("// ── Tabs + boot")]

    assert "const detailRequest = deepLinked" in interface
    assert "chatApi(`/conversations/${chatRouteConversation}`)" in interface
    assert "selectedConversation.shell.shortname !== chatRouteShell" in interface
    assert "history.replaceState(" in interface
    assert "const summaries = new Map()" in interface
    assert "const historyItems = new Map()" in interface
    assert "const starredIds = new Set()" in interface
    assert "if (moreInFlight || !moreCursor) return" in interface
    assert "const requestedCursor = moreCursor" in interface
    assert "moreCursor = requestedCursor" in interface
    assert 'more.textContent = "Retry"' in interface
    assert "if (!recentIds.includes(conversation.conversation_id))" in interface
    assert "selected ? [selected] : []" in interface
    assert "if (starsInFlight) return" in interface
    assert "Starred chats unavailable" in interface


def test_history_poll_only_reconciles_open_pages_without_advancing_history():
    interface = APP[APP.index("async function renderInterface"):
                    APP.index("// ── Tabs + boot")]
    poll = interface[interface.index("const pollHistory = async"):
                     interface.index(
                       "chatHistoryPollTimer = setInterval",
                       interface.index("const pollHistory = async"),
                     )]

    assert "`/conversations?open=true&limit=100${suffix}`" in poll
    assert "cursor = page.next_cursor" in poll
    assert "starred=true" not in poll
    assert "starred=false" not in poll
    assert "moreCursor" not in poll
    assert "renderInterface(" not in poll
    assert "historyItems.get(conversation.conversation_id)" in poll
    assert "chatPaintShellState(button, nextOpenByShell.get(shellId))" in poll


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_history_poll_reconciles_selected_conversation_after_it_closes():
    script = r"""
globalThis.document = {hidden: false};
let scheduled = null;
globalThis.setInterval = (callback) => { scheduled = callback; return 1; };
const calls = [];
const shellCalls = [];
const painted = [];
let openPoll = 0;
async function chatApi(path) {
  calls.push(path);
  if (path === "/conversations?open=true&limit=100") {
    openPoll += 1;
    return openPoll === 1
      ? {items: [{conversation_id: "cv1", state: "running", version: 2,
          shell: {shell_id: 7}}], next_cursor: null}
      : {items: [], next_cursor: null};
  }
  if (path === "/conversations/cv1")
    return {conversation_id: "cv1", state: "closed", version: 3,
      shell: {shell_id: 7}};
  throw new Error(`unexpected request: ${path}`);
}
async function api(path) {
  shellCalls.push(path);
  if (path === "/shells") return {shells: []};
  throw new Error(`unexpected API request: ${path}`);
}
const historyItems = new Map([["cv1", {id: "selected"}]]);
const shellItems = new Map([[7, {}]]);
const acceptSummary = (conversation) => conversation;
const chatPaintHistoryItem = (item, conversation) => {
  painted.push([item.id, conversation.state, conversation.version]);
};
const chatPaintShellState = () => {};
const paintWakeIndicators = () => {};
let selectedConversation = {
  conversation_id: "cv1", state: "idle", version: 1, shell: {shell_id: 7},
};
const generation = 4;
let chatRenderGeneration = 4;
let chatHistoryPollTimer = 1;
const CHAT_HISTORY_POLL_MS = 2000;
""" + POLL_BLOCK + r"""
(async () => {
  await scheduled();
  await scheduled();
  await scheduled();
  console.log(JSON.stringify({
    calls, shellCalls, painted, selected: selectedConversation,
  }));
})().catch((error) => {
  console.error(error.stack || error);
  process.exit(1);
});
"""
    result = run_js(script)
    assert result["calls"] == [
        "/conversations?open=true&limit=100",
        "/conversations?open=true&limit=100",
        "/conversations/cv1",
        "/conversations?open=true&limit=100",
    ]
    assert result["shellCalls"] == ["/shells", "/shells", "/shells"]
    assert result["painted"] == [
        ["selected", "running", 2],
        ["selected", "closed", 3],
    ]
    assert result["selected"]["state"] == "closed"
    assert result["selected"]["version"] == 3


def test_history_card_has_independent_durable_star_button():
    interface = APP[APP.index("const CHAT_HARNESSES"):
                    APP.index("// ── Tabs + boot")]
    history = interface[interface.index('const history = el("div"'):
                        interface.index("const renderHistory =")]

    assert 'const card = el("div", {' in history
    assert 'className: "chat-history-open"' in history
    assert 'className: "chat-history-star"' in history
    assert "open.append(context, name, state)" in history
    assert "card.append(open, star)" in history
    assert "event.stopPropagation()" in history
    assert '{ version: current.version, starred: !current.starred }' in history
    assert "acceptSummary(updated)" in history
    assert "renderHistory()" in history
    assert 'button.textContent = starred ? "★" : "☆"' in interface
    assert 'button.setAttribute("aria-pressed", String(starred))' in interface
    assert ".chat-history-star:hover, .chat-history-star.starred" in STYLE
    assert "color: var(--star); opacity: 1;" in STYLE
    assert "--star: #f4cf4a;" in STYLE


def test_working_state_is_plain_animated_transcript_text_not_a_header_pill():
    interface = APP[APP.index("const CHAT_HARNESSES"):
                    APP.index("// ── Tabs + boot")]
    transcript = interface[interface.index("function chatFlushTranscript"):
                           interface.index("async function chatRenderOpen")]
    header = interface[interface.index("async function chatRenderOpen"):
                       interface.index("async function submit()")]
    indicator_style = STYLE[STYLE.index(".chat-working-indicator {"):
                            STYLE.index("}", STYLE.index(".chat-working-indicator {"))]

    assert 'indicator.append("<Working>", chatWorkingDots())' in interface
    assert 'className: "chat-working-indicator"' in interface
    assert 'role: "status"' in interface
    tail = interface[interface.index("function chatPaintTranscriptTail"):
                     interface.index("const CHAT_SHELL_STATE_CLASSES")]
    assert 'transcript.dataset.conversationState = conversation.state || "idle"' in transcript
    assert "chatPaintTranscriptTail(transcript)" in transcript
    assert 'if (state === "running" && !working)' in tail
    assert "transcript.append(chatWorkingIndicator())" in tail
    assert "chatStatePill(conversation.state)" not in transcript
    assert "header.append(title, queueState, actions)" in header
    assert "chatStatePill(conversation.state)" not in header
    assert "border" not in indicator_style
    assert "background" not in indicator_style


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_idle_chat_with_live_runs_shows_a_still_grey_waiting_line():
    tail = APP[APP.index("let chatRunWaits"):
               APP.index("const CHAT_SHELL_STATE_CLASSES")]
    style = STYLE[STYLE.index(".chat-waiting-indicator {"):
                  STYLE.index("}", STYLE.index(".chat-waiting-indicator {"))]
    assert "color: var(--dim)" in style
    assert "animation" not in style
    script = r"""
const el = (tag, props = {}) => ({ tag, ...props });
const chatWorkingIndicator = () => ({ className: "chat-working-indicator" });
const transcript = {
  dataset: {}, kids: [],
  append(node) { this.kids.push(node); },
  querySelector(selector) {
    return this.kids.find((node) => selector === `.${node.className}`) || null;
  },
};
""" + tail + r"""
const remove = (node) => { node.remove = () => {
  transcript.kids = transcript.kids.filter((kid) => kid !== node); }; };
const paint = (state, waits) => {
  transcript.dataset.conversationState = state;
  chatRunWaits = waits;
  transcript.kids.forEach(remove);
  chatPaintTranscriptTail(transcript);
  return transcript.kids.map((node) => node.textContent || node.className);
};
console.log(JSON.stringify({
  agent: paint("idle", {agents: 1, jobs: 0}),
  job: paint("idle", {agents: 0, jobs: 1}),
  both: paint("waiting", {agents: 2, jobs: 1}),
  running: paint("running", {agents: 1, jobs: 1}),
  backToIdle: paint("idle", {agents: 0, jobs: 3}),
  nothingLive: paint("idle", {agents: 0, jobs: 0}),
  closed: paint("closed", {agents: 1, jobs: 0}),
}));
"""
    assert run_js(script) == {
        "agent": ["Waiting on agent"],
        "job": ["Waiting on job"],
        "both": ["Waiting on 2 agents and job"],
        "running": ["chat-working-indicator"],
        "backToIdle": ["Waiting on 3 jobs"],
        "nothingLive": [],
        "closed": [],
    }


def test_shell_accent_colors_cover_idle_working_waiting_and_error_states():
    interface = APP[APP.index("const CHAT_HARNESSES"):
                    APP.index("// ── Tabs + boot")]
    assert '"state-idle", "state-queued", "state-running"' in interface
    assert '"state-waiting", "state-error"' in interface
    assert 'button.classList.add("active-chat", `state-${state}`)' in interface
    assert ".chat-shell.state-idle { --shell-state-color: var(--ok); }" in STYLE
    assert ".chat-shell.state-queued," in STYLE
    assert ".chat-shell.state-running," in STYLE
    assert ".chat-shell.state-waiting { --shell-state-color: var(--accent); }" in STYLE
    assert ".chat-shell.state-error { --shell-state-color: var(--danger); }" in STYLE
    assert "--danger: #ef7d86;" in STYLE


def test_redline_chat_text_is_one_pixel_larger():
    assert "font-size: 15px;" in STYLE[STYLE.index(".chat-shell {"):
                                      STYLE.index(".chat-shell:hover")]
    assert "background: var(--panel); font-size: 15px;" in STYLE
    assert "font-size: calc(.62rem + 1px)" in STYLE


def test_history_header_places_configure_under_identity_and_centers_chat_action():
    interface = APP[APP.index('side.append(el("div", { className: "chat-history-head" }'):
                    APP.index('const history = el("div"', APP.index(
                        'side.append(el("div", { className: "chat-history-head" }'))]
    assert 'className: "chat-history-shell"' in interface
    assert "configure)," in interface
    assert "newChat));" in interface
    assert 'className: "chat-history-actions"' not in interface
    assert ".chat-history-head > .act" in STYLE
    assert "display: block; background: transparent;" in STYLE


def test_layout_retains_shell_rail_chat_history_and_bubble_transcript():
    for selector in (
        ".chat-layout",
        ".chat-rail",
        ".chat-history",
        ".chat-transcript",
        ".chat-bubble.chat-user",
        ".chat-bubble.chat-assistant",
        ".chat-context-tokens",
        ".chat-composer",
        ".chat-jump-latest",
        ".chat-jump-latest[hidden]",
        ".chat-compose-actions .chat-stop:disabled",
        ".chat-title-button",
        ".chat-shell.active-chat::before",
        ".chat-working-indicator",
        ".chat-history-open",
        ".chat-history-star",
    ):
        assert selector in STYLE
    assert "grid-template-columns: 280px 270px minmax(0, 1fr)" in STYLE
    bubble = STYLE[STYLE.index(".chat-bubble {"):
                   STYLE.index(".chat-bubble.chat-activity")]
    assert "max-width: min(840px, 85%)" in bubble
    assert "min-width: min(640px, 65%)" in bubble
    assert ".chat-working-dots" in STYLE
    assert "@keyframes chat-working-dot" in STYLE
    assert ".chat-queue-state" in STYLE


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_state_pill_shows_a_lingering_process_as_background_work():
    pill = APP[APP.index("function chatWorkingDots"):
               APP.index("function chatWorkingIndicator")]
    script = r"""
const el = (tag, props = {}, ...kids) => ({
  tag, ...props, kids: [...kids],
  append(...more) { this.kids.push(...more); },
});
""" + pill + r"""
const shape = (pill) => [pill.className, pill.textContent ?? pill.kids[0]];
const background = chatStatePill("idle", {pid: 4242, lingering: true});
console.log(JSON.stringify({
  lingering: shape(background),
  animated: background.kids.length === 2,
  explained: background.title.startsWith("pid 4242"),
  idle: shape(chatStatePill("idle", {pid: 4242, lingering: false})),
  noProcess: shape(chatStatePill("idle")),
  running: shape(chatStatePill("running", {pid: 4242, lingering: false})),
}));
"""
    assert run_js(script) == {
        "lingering": [
            "chat-state state-idle lingering",
            "working in background",
        ],
        "animated": True,
        "explained": True,
        "idle": ["chat-state state-idle", "idle"],
        "noProcess": ["chat-state state-idle", "idle"],
        "running": ["chat-state state-running", "working"],
    }


def test_stop_stays_available_while_a_process_lingers():
    interface = APP[APP.index("const CHAT_HARNESSES"):
                    APP.index("// ── Tabs + boot")]
    assert (
        "const lingering = Boolean(conversation.process?.lingering)" in interface
    )
    stop_handler = interface[
        interface.index("stop.onclick ="):
        interface.index("composer.onkeydown", interface.index("stop.onclick ="))
    ]
    assert (
        'if (conversation.state !== "running" && !conversation.process?.lingering)'
        in stop_handler
    )
    assert "/interruptions`" in stop_handler
    history = APP[APP.index("function chatPaintHistoryItem"):
                  APP.index("function chatQueuedCount")]
    assert (
        'chatStatePill(conversation.state || "idle", conversation.process)'
        in history
    )
    assert "item.state.className !== next.className" in history
    assert ".chat-state.lingering" in STYLE


def test_run_resumed_puts_the_message_and_chat_back_to_running():
    interface = APP[APP.index("const CHAT_HARNESSES"):
                    APP.index("// ── Tabs + boot")]
    assert '"run.resumed"' in interface
    assert (
        'if (message && type === "run.resumed") message.state = "running"'
        in interface
    )
    resumed = interface[
        interface.index('if (type === "run.resumed") {'):
        interface.index('if (type === "conversation.updated"')
    ]
    assert 'conversation.state = "running"' in resumed
    assert "conversation.active_run_id = event.run_id" in resumed


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_shell_busy_toast_names_the_holding_chat_and_pid():
    busy = APP[APP.index("function chatBusyToast"):
               APP.index("function chatModeHash")]
    script = r"""
const toasted = [];
const el = (tag, props = {}, ...kids) => ({
  tag, ...props, kids: [...kids],
  append(...more) { this.kids.push(...more); },
});
const toast = (msg) => toasted.push(msg);
const location = { hash: "" };
const chatHash = (shortname, id) => `interface/${shortname}/${id}`;
""" + busy + r"""
chatBusyToast({
  code: "SHELL_BUSY",
  message: "held",
  details: {conversation_id: "cv_b", pid: 4242},
}, "dev");
const named = toasted[0];
named.kids[1].onclick();
chatBusyToast({code: "VALIDATION_ERROR", message: "bad", details: {}}, "dev");
console.log(JSON.stringify({
  text: named.kids[0],
  link: named.kids[1].textContent,
  hash: location.hash,
  plain: toasted[1],
}));
"""
    assert run_js(script) == {
        "text": "SHELL_BUSY: cv_b (pid 4242) still holds this shell — ",
        "link": "open that chat",
        "hash": "interface/dev/cv_b",
        "plain": "VALIDATION_ERROR: bad",
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_cli_held_shell_is_killed_only_on_confirmation_then_retried():
    flow = APP[APP.index("function chatShellReleaseWarning"):
               APP.index("function chatModeHash")]
    script = r"""
const posted = [];
let answer = true;
const prompts = [];
const confirm = (text) => { prompts.push(text); return answer; };
const chatApi = async (path, method, body) => { posted.push({path, method, body}); };
const busy = (details) => Object.assign(new Error("shell 'dev' has a live CLI session"),
  {code: "SHELL_BUSY", details});
const holders = [{pid: 4242, start_ticks: 990, orphaned: "client-gone", claimed: false}];
""" + flow + r"""
(async () => {
  let calls = 0;
  const action = async () => { calls += 1; if (calls === 1) throw busy({shell_id: 1, holders}); return "ok"; };
  const result = await chatWithShellRelease(action);

  answer = false;
  let declined = null;
  await chatWithShellRelease(async () => { throw busy({shell_id: 1, holders}); })
    .catch((error) => { declined = error.code; });

  let browser = null;
  await chatWithShellRelease(async () => {
    throw busy({shell_id: 1, conversation_id: "cv_b", pid: 7, holders});
  }).catch((error) => { browser = error.code; });

  console.log(JSON.stringify({result, calls, posted, declined, browser,
    prompts: prompts.length, warned: prompts[0].includes("pid 4242 (orphaned — client-gone)")}));
})();
"""
    assert run_js(script) == {
        "result": "ok",
        "calls": 2,
        "posted": [{
            "path": "/conversations/shell-release",
            "method": "POST",
            "body": {"shell_id": 1, "holders": [{"pid": 4242, "start_ticks": 990}]},
        }],
        "declined": "SHELL_BUSY",
        "browser": "SHELL_BUSY",
        "prompts": 2,
        "warned": True,
    }


def test_dropped_images_upload_raw_and_enter_the_message_as_paths():
    helpers = APP[
        APP.index("// ── Session loss (spec #271)"):
        APP.index("function toast(msg")
    ]
    script = helpers + r"""
const el = () => { throw new Error("small images must not be re-encoded"); };
const calls = [];
globalThis.fetch = async (url, init) => {
  calls.push({ url, headers: init.headers, body: init.body });
  return { ok: true, json: async () => ({ path: "/repo/shared/chat-uploads/x.png" }) };
};
(async () => {
  const file = new Blob([new Uint8Array([137, 80, 78, 71])], { type: "image/png" });
  const fitted = await chatFitImage(file);
  await chatApi("/conversations/cv_1/uploads", "POST", fitted);
  await chatApi("/conversations/cv_1/messages", "POST", { text: "hi" }, "k");
  console.log(JSON.stringify({
    same: fitted === file,
    rawBodyIsBlob: calls[0].body === file,
    rawHeaders: calls[0].headers,
    jsonBody: calls[1].body,
    jsonHeaders: calls[1].headers,
  }));
})();
"""
    result = run_js(script)
    assert result["same"] and result["rawBodyIsBlob"]
    assert result["rawHeaders"] == {}
    assert result["jsonBody"] == '{"text":"hi"}'
    assert result["jsonHeaders"] == {
        "Content-Type": "application/json", "Idempotency-Key": "k",
    }

    interface = APP[APP.index("const CHAT_HARNESSES"):
                    APP.index("// ── Tabs + boot")]
    attach = interface[
        interface.index("async function uploadFiles(files)"):
        interface.index("composer.onkeydown", interface.index("async function uploadFiles"))
    ]
    assert "/uploads`" in attach
    assert "?name=${encodeURIComponent(file.name" in attach
    assert 'if (kind === "image")' in attach
    assert "imageAttachments.push" in attach
    assert "[file: ${path}]" in attach
    assert "composerRow.ondrop =" in attach
    assert "composer.onpaste =" in attach
    assert "|| uploading > 0" in interface
    assert ".chat-composer.drop-target .chat-composer-field" in STYLE


@pytest.mark.parametrize("source", ["paste", "drop"])
def test_image_chips_remove_only_selected_image_and_survive_send_failure(source):
    composer = APP[APP.index('  const composer = el("textarea", {'):
                   APP.index('  const send = el("button",')]
    upload = APP[APP.index("  async function uploadFiles(files)"):
                 APP.index("  composer.onkeydown")]
    submit = APP[APP.index("  async function submit() {"):
                 APP.index("  send.onclick = submit;")]
    close = APP[APP.index("  close.onclick = async () => {"):
                APP.index("  actions.append(analytics, close);")]
    script = r"""
function el(tag, props = {}, ...children) {
  return Object.assign({tag, children, value: "", disabled: false,
    focus() {}, replaceChildren(...nodes) { this.children = nodes; }}, props);
}
const composerRow = {classList: {add() {}, remove() {}}};
let conversation = {conversation_id: "cv_1", state: "idle"};
const send = {disabled: false};
const close = {disabled: false};
const pending = {};
const messages = [];
const transcriptState = {items: new Map(), dirty: new Set(), lastSequence: 0};
const chatTrackLiveTranscriptItem = () => {};
let uploading = 0;
let chatPendingSend = null;
const requestKey = () => "send-key";
const paint = () => { send.disabled = uploading > 0; };
const refresh = () => {};
const toast = () => {};
const chatFitImage = async (file) => file;
const chatWithShellRelease = (action) => action();
const posted = [];
let failSend = true;
const chatApi = async (url, method, body, key) => {
  if (url.includes("/uploads")) return {path: `/uploads/${body.name}`,
    kind: body.type.startsWith("image/") ? "image" : "file"};
  if (!url.endsWith("/messages")) return {...conversation, version: 1,
    state: method === "PATCH" ? "closed" : conversation.state};
  posted.push({text: body.text, key});
  if (failSend) throw {code: "OFFLINE", message: "offline"};
  return {message: {message_id: 1, text: body.text, state: "queued"}};
};
""" + composer + upload + submit + close + r"""
(async () => {
  composer.value = "Look at these";
  const files = [
    {name: "first.png", type: "image/png"},
    {name: "second.png", type: "image/png"},
  ];
  let prevented = false;
  const event = {preventDefault() { prevented = true; },
    clipboardData: {files}, dataTransfer: {files, types: ["Files"]}};
  if (SOURCE === "paste") composer.onpaste(event);
  else composerRow.ondrop(event);
  await new Promise((resolve) => setImmediate(resolve));
  const labels = () => attachmentChips.children.map((chip) => chip.children[0].textContent
    || chip.children[0].children[0]);
  const initial = {labels: labels(), text: composer.value, prevented};
  attachmentChips.children[0].children[1].onclick();
  const removed = {labels: labels(), text: composer.value};
  await submit();
  const failed = {labels: labels(), text: composer.value, hidden: attachmentChips.hidden};
  failSend = false;
  await submit();
  const sent = {labels: labels(), text: composer.value, hidden: attachmentChips.hidden};
  await uploadFiles(files.slice(0, 1));
  await submit();
  const imageOnly = posted.pop().text;
  await uploadFiles([{name: "notes.txt", type: "text/plain"}, ...files.slice(0, 1)]);
  const next = {labels: labels(), text: composer.value};
  await close.onclick();
  console.log(JSON.stringify({initial, removed, failed, sent, imageOnly, posted, next,
    closed: {labels: labels(), hidden: attachmentChips.hidden, state: conversation.state}}));
})();
"""
    script = script.replace("SOURCE", json.dumps(source))
    result = run_js(script)
    assert result == {
        "initial": {"labels": ["image 1", "image 2"], "text": "Look at these", "prevented": True},
        "removed": {"labels": ["image 2"], "text": "Look at these"},
        "failed": {"labels": ["image 2"], "text": "Look at these", "hidden": False},
        "sent": {"labels": [], "text": "", "hidden": True},
        "imageOnly": "[image: /uploads/first.png]",
        "posted": [{"text": "Look at these [image: /uploads/second.png]", "key": "send-key"}] * 2,
        "next": {"labels": ["image 1"], "text": "[file: /uploads/notes.txt] "},
        "closed": {"labels": [], "hidden": True, "state": "closed"},
    }

    assert ".chat-attachment-chip:hover .chat-attachment-remove" in STYLE
    assert ".chat-attachment-chip:focus-within .chat-attachment-remove" in STYLE
