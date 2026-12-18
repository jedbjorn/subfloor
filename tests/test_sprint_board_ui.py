"""Sprints v2 header, priority selection, routing, and polling lifecycle."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / ".super-coder" / "ui" / "app.js").read_text()
INDEX = (ROOT / ".super-coder" / "ui" / "index.html").read_text()
STYLE = (ROOT / ".super-coder" / "ui" / "style.css").read_text()
SPRINT_BLOCK = APP[APP.index("function receiptRows"):APP.index("async function attachRun")] + APP[
    APP.index("const SPRINTS_REFRESH_MS"):
    APP.index("// ── Tabs + boot")
]
NATIVE_OPTION_LABEL = APP[
    APP.index("function nativeOptionLabel"):
    APP.index("function liveNativeHarnessBlock")
]
ROUTER_AT = APP.index("let lastRoutedHash")
ROUTER = APP[
    ROUTER_AT:
    APP.index('document.querySelectorAll("nav button").forEach', ROUTER_AT)
]

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is required")


def run_js(script: str) -> dict:
    proc = subprocess.run(
        ["node", "-e", script], text=True, capture_output=True, check=False
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


HEALTH_BOARD_HARNESS = r"""
class FakeElement {
  constructor(tag) {
    this.tagName = tag; this.nodeType = 1; this.children = []; this._text = "";
    this.className = ""; this.dataset = {}; this.attributes = {}; this.isConnected = false;
    this.scrollWidth = 1200; this.scrollHeight = 500; this.open = false;
    this.hidden = false; this.disabled = false;
    this.classList = {toggle() {}};
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; this._text = ""; }
  set textContent(value) { this._text = String(value ?? ""); this.children = []; }
  get textContent() { return this._text + this.children.map(
    (node) => typeof node === "string" ? node : (node.textContent || "")).join(""); }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  querySelectorAll() { return []; }
  getBoundingClientRect() { return {left: 0, right: 100, top: 0, height: 50}; }
}
globalThis.document = {
  hidden: false,
  createElement: (tag) => new FakeElement(tag),
  createTextNode: (text) => ({nodeType: 3, textContent: String(text ?? "")}),
  createElementNS: (_ns, tag) => new FakeElement(tag),
};
globalThis.window = {addEventListener() {}, removeEventListener() {}};
globalThis.requestAnimationFrame = () => {};
globalThis.SVGNS = "svg";
const el = (tag, props = {}, ...kids) => {
  const node = Object.assign(new FakeElement(tag), props);
  node.append(...kids.map((kid) => kid?.nodeType ? kid : document.createTextNode(kid ?? "")));
  return node;
};
const opened = [];
function openModal(options) { opened.push(options); return () => {}; }
"""


def test_global_header_leads_with_chats_sprints_shells_and_keeps_remaining_order():
    nav = INDEX[INDEX.index("<nav>"):INDEX.index("</nav>")]
    names = [
        "interface", "sprints", "shells", "roadmap", "docs", "flags",
        "worktrees", "dependencies", "analytics", "scripts",
    ]
    positions = [nav.index(f'data-tab="{name}"') for name in names]
    assert positions == sorted(positions)
    assert nav.count('data-tab="sprints"') == 1
    assert INDEX.count('id="view-sprints"') == 1


def test_sprint_modals_follow_action_and_viewer_footer_contracts():
    action = SPRINT_BLOCK[
        SPRINT_BLOCK.index("function openSprintActionModal"):
        SPRINT_BLOCK.index("function sprintActionButtons")
    ]
    detail = SPRINT_BLOCK[
        SPRINT_BLOCK.index("function openSprintUnitModal"):
        SPRINT_BLOCK.index("function sprintWorkUnitCard")
    ]
    assert "openActionModal" in action
    assert "dismissNode: cancel" in action
    assert "actionNode: confirmButton" in action
    assert "footerStart:" in detail
    assert "footerEnd: closeButton" in detail
    assert "footNodes" not in action + detail


def test_prepared_controlled_route_keeps_its_thinking_level_without_a_binding():
    script = HEALTH_BOARD_HARNESS + NATIVE_OPTION_LABEL + SPRINT_BLOCK + r"""
const rows = sprintParticipantRoutes([
  {
    role: "developer", shortname: "DEV2", harness: "codex", model: "gpt-5.4",
    binding_status: "unbound-intent", control_state: null, effective_effort: null,
    intent_control_state: "controlled", intent_effective_effort: "high",
    route_revision: null, binding_digest: null,
  },
  {
    role: "reviewer", shortname: "REV1", harness: "codex", model: "gpt-5.4",
    binding_status: "bound", control_state: "controlled", effective_effort: "xhigh",
    intent_control_state: "controlled", intent_effective_effort: "xhigh",
    route_revision: 2, binding_digest: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    harness_support_state: "tested", harness_version: "codex-cli 0.147.0",
  },
  {
    role: "developer", shortname: "DEV3", harness: "vibe", model: "vibe-model",
    binding_status: "bound", control_state: "native-uncontrolled", effective_effort: null,
    intent_control_state: "native-uncontrolled", intent_effective_effort: null,
    route_revision: 1, binding_digest: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    harness_support_state: "best-effort", harness_version: "vibe dev-build",
  },
  {
    role: "developer", shortname: "DEV4", harness: "codex", model: null,
    binding_status: "unbound-intent", control_state: null, effective_effort: null,
    intent_control_state: "harness-default", intent_effective_effort: null,
    route_revision: null, binding_digest: null,
  },
  {
    role: "developer", shortname: "DEV5", harness: "opencode",
    model: "ollama-cloud/glm-5.2",
    binding_status: "bound", control_state: "controlled", effective_effort: null,
    intent_control_state: "controlled", intent_effective_effort: null,
    route_revision: 3,
    binding_digest: "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
  },
  {
    role: "reviewer", shortname: "REV2", harness: "kimi",
    model: "kimi-k2.6",
    binding_status: "unbound-intent", control_state: null, effective_effort: null,
    intent_control_state: "controlled", intent_effective_effort: "MAX.Future",
    route_revision: null, binding_digest: null,
  },
]);
console.log(JSON.stringify(rows.children.map((row) => row.textContent)));
"""
    assert run_js(script) == [
        "developer DEV2codex · gpt-5.4Thinking level: high · unbound intent",
        "reviewer REV1codex · gpt-5.4Thinking level: xhigh · route r2 · aaaaaaaaaaaa… · Support: tested (codex-cli 0.147.0)",
        "developer DEV3vibe · vibe-modelThinking control unavailable · route r1 · bbbbbbbbbbbb… · Support: best-effort (vibe dev-build)",
        "developer DEV4codex · Harness defaultThinking control unavailable · unbound intent",
        "developer DEV5opencode · ollama-cloud/glm-5.2Thinking level: Harness default · route r3 · cccccccccccc…",
        "reviewer REV2kimi · kimi-k2.6Thinking level: MAX.Future · unbound intent",
    ]


def test_priority_selection_is_armed_then_latest_paused_then_prepared_then_terminal():
    script = SPRINT_BLOCK + r"""
const base = [
  {sprint_id: 1, lifecycle: "completed", created_at: "2026-08-01 12:00:00"},
  {sprint_id: 2, lifecycle: "prepared", created_at: "2026-08-01 10:00:00"},
  {sprint_id: 3, lifecycle: "paused", paused_at: "2026-08-01 09:00:00"},
  {sprint_id: 4, lifecycle: "paused", paused_at: "2026-08-01 11:00:00"},
  {sprint_id: 5, lifecycle: "armed", created_at: "2026-07-31 00:00:00"},
];
console.log(JSON.stringify({
  armed: sprintPriority(base).sprint_id,
  paused: sprintPriority(base.filter((x) => x.lifecycle !== "armed")).sprint_id,
  prepared: sprintPriority(base.filter((x) => !["armed", "paused"].includes(x.lifecycle))).sprint_id,
  terminal: sprintPriority(base.filter((x) => x.lifecycle === "completed")).sprint_id,
}));
"""
    assert run_js(script) == {"armed": 5, "paused": 4, "prepared": 2, "terminal": 1}


def test_sprint_selector_truncates_to_a_fifty_character_display_label():
    script = r"""
class FakeElement {
  constructor(tag) {
    this.tagName = tag; this.nodeType = 1; this.children = []; this._text = "";
  }
  append(...nodes) { this.children.push(...nodes); }
  set textContent(value) { this._text = String(value ?? ""); this.children = []; }
  get textContent() { return this._text + this.children.map(
    (child) => typeof child === "string" ? child : child.textContent).join(""); }
}
globalThis.document = {
  createElement: (tag) => new FakeElement(tag),
  createTextNode: (text) => ({nodeType: 3, textContent: String(text ?? "")}),
};
globalThis.location = {hash: ""};
const el = (tag, props = {}, ...kids) => {
  const node = Object.assign(new FakeElement(tag), props);
  for (const kid of kids)
    node.append(kid?.nodeType ? kid : document.createTextNode(kid ?? ""));
  return node;
};
""" + SPRINT_BLOCK + r"""
const short = {sprint_id: 1, lifecycle: "armed", feature: {title: "Polish"}};
const long = {sprint_id: 27, lifecycle: "completed", feature: {
  title: "A deliberately long feature title that must not stretch the selector",
}};
const shell = sprintPageShell([short, long], 1);
const selector = shell.node.children[0].children[0];
const options = selector.children;
console.log(JSON.stringify({
  short: {text: options[0].textContent, title: options[0].title},
  long: {text: options[1].textContent, title: options[1].title},
}));
"""
    result = run_js(script)
    assert result["short"] == {
        "text": "Sprint 1 · armed · Polish",
        "title": "Sprint 1 · armed · Polish",
    }
    assert result["long"]["title"] == (
        "Sprint 27 · completed · A deliberately long feature title "
        "that must not stretch the selector"
    )
    assert len(result["long"]["text"]) == 50
    assert result["long"]["text"].endswith("…")
    assert result["long"]["text"] == result["long"]["title"][:49] + "…"


def test_hash_router_preserves_empty_shells_and_exact_sprint_and_roadmap_feature_routes():
    state = r"""
let shellTab = "harness", roadmapView = "board", roadmapFeatureId = null;
let sprintRouteId = null, anView = "tokens";
let chatRouteShell = "", chatRouteConversation = "", chatRouteMode = "chat";
let chatModeController = null;
const SHELL_TAB_HASH = {harness: "shells"};
const VIEWS = {shells: 1, interface: 1, sprints: 1, roadmap: 1, analytics: 1};
const shown = [];
function show(tab) { shown.push(tab); }
globalThis.location = {hash: ""};
"""
    script = state + ROUTER + r"""
const seen = [];
for (const hash of ["", "#sprints", "#sprints/27", "#sprints/nope", "#roadmap-feature-31"]) {
  location.hash = hash;
  routeFromHash();
  seen.push({hash, tab: shown.at(-1), sprint: Number.isNaN(sprintRouteId) ? "invalid" : sprintRouteId,
             feature: roadmapFeatureId});
}
console.log(JSON.stringify({seen}));
"""
    assert run_js(script)["seen"] == [
        {"hash": "", "tab": "shells", "sprint": None, "feature": None},
        {"hash": "#sprints", "tab": "sprints", "sprint": None, "feature": None},
        {"hash": "#sprints/27", "tab": "sprints", "sprint": 27, "feature": None},
        {"hash": "#sprints/nope", "tab": "sprints", "sprint": "invalid", "feature": None},
        {"hash": "#roadmap-feature-31", "tab": "roadmap", "sprint": "invalid", "feature": 31},
    ]


def test_polling_stops_off_tab_or_hidden_and_visible_sprints_schedule_once():
    script = r"""
let timers = [], cleared = [];
globalThis.setTimeout = (fn, ms) => { timers.push(ms); return timers.length; };
globalThis.clearTimeout = (id) => cleared.push(id);
globalThis.document = {hidden: false};
function renderSprints() {}
""" + SPRINT_BLOCK + r"""
activeTab = "sprints";
sprintScheduleRefresh({}, 1);
const visible = {timers: [...timers], active: sprintPollTimer};
activeTab = "shells";
sprintScheduleRefresh({}, 2);
const offTab = {timers: [...timers], active: sprintPollTimer};
activeTab = "sprints";
document.hidden = true;
sprintScheduleRefresh({}, 3);
console.log(JSON.stringify({visible, offTab, hidden: {timers, active: sprintPollTimer}, cleared}));
"""
    result = run_js(script)
    assert result["visible"] == {"timers": [5000], "active": 1}
    assert result["offTab"] == {"timers": [5000], "active": None}
    assert result["hidden"] == {"timers": [5000], "active": None}
    assert result["cleared"] == [1]


def test_board_renders_five_exact_columns_cancelled_distinction_and_focus_wiring():
    harness = r"""
class FakeElement {
  constructor(tag) {
    this.tagName = tag; this.nodeType = 1; this.children = []; this._text = "";
    this.className = ""; this.dataset = {}; this.attributes = {}; this.isConnected = false;
    this.scrollWidth = 1200; this.scrollHeight = 500;
    this.classList = {
      toggle: (name, on) => {
        const names = new Set(this.className.split(" ").filter(Boolean));
        if (on) names.add(name); else names.delete(name);
        this.className = [...names].join(" ");
      },
    };
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; this._text = ""; }
  set textContent(value) { this._text = String(value ?? ""); this.children = []; }
  get textContent() { return this._text + this.children.map(
    (x) => typeof x === "string" ? x : (x.textContent || "")).join(""); }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  querySelectorAll() { return []; }
  getBoundingClientRect() { return {left: 0, right: 100, top: 0, height: 50}; }
}
globalThis.document = {
  hidden: false,
  createElement: (tag) => new FakeElement(tag),
  createTextNode: (text) => ({nodeType: 3, textContent: String(text ?? "")}),
  createElementNS: (_ns, tag) => new FakeElement(tag),
};
globalThis.window = {addEventListener() {}, removeEventListener() {}};
globalThis.requestAnimationFrame = () => {};
globalThis.SVGNS = "svg";
const el = (tag, props = {}, ...kids) => {
  const node = Object.assign(new FakeElement(tag), props);
  for (const kid of kids) node.append(kid?.nodeType ? kid : document.createTextNode(kid ?? ""));
  return node;
};
function openModal() { return () => {}; }
"""
    script = harness + SPRINT_BLOCK + r"""
const person = (shortname) => ({shell_id: 1, shortname, current_conversation_id: null});
const unit = (id, column, disposition, deps = []) => ({
  work_unit_id: id, title: `Unit ${id}`, expected_output: `Output ${id}`,
  output_kind: "code", completion_result: disposition === "cancelled" ? "No longer needed" : null,
  planned_wave: id, disposition, column, created_at: "2026-08-01 10:00:00",
  updated_at: "2026-08-01 10:00:00", completed_at: null,
  developer: person("DEV1"), reviewer: person("REV1"), task_ids: [], tasks: [],
  prerequisite_ids: deps, dependent_ids: [], pull_requests: [], messages: [],
});
const snapshot = {
  sprint: {sprint_id: 9, feature: {feature_id: 31, title: "Board"},
    planner: {shortname: "PLN1"}, lifecycle: "armed", created_at: "2026-08-01 10:00:00",
    armed_at: "2026-08-01 10:01:00", paused_at: null, completed_at: null,
    aborted_at: null, terminal_outcome: null},
  specs: [],
  work_units: [unit(1,"done","cancelled"), unit(2,"review","fixing",[1]),
    unit(3,"dev","active"), unit(4,"waiting","ready"), unit(5,"blocked","blocked")],
  dependencies: [{work_unit_id: 2, depends_on_work_unit_id: 1}],
};
const root = sprintBoardNode(snapshot);
function all(node, pred, out = []) {
  if (node?.nodeType === 1 && pred(node)) out.push(node);
  for (const child of node?.children || []) all(child, pred, out);
  return out;
}
const columns = all(root, (node) => node.tagName === "section");
const cards = all(root, (node) => node.dataset.unitId);
console.log(JSON.stringify({
  headings: columns.map((column) => column.children[0].textContent),
  cards: cards.map((card) => card.textContent),
  focusParity: cards.every((card) => typeof card.onfocus === "function" && typeof card.onmouseenter === "function"),
}));
"""
    result = run_js(script)
    assert result["headings"] == ["Done1", "Review1", "Dev1", "Waiting1", "Blocked1"]
    assert any("Cancelled — not completed" in text for text in result["cards"])
    assert any("Depends: U1" in text and "fixing" in text for text in result["cards"])
    assert result["focusParity"] is True


def test_board_surfaces_runtime_failure_and_bounded_pickup_recovery_without_transcript():
    harness = r"""
class FakeElement {
  constructor(tag) {
    this.tagName = tag; this.nodeType = 1; this.children = []; this._text = "";
    this.className = ""; this.dataset = {}; this.attributes = {}; this.isConnected = false;
    this.scrollWidth = 1200; this.scrollHeight = 500;
    this.classList = {toggle() {}};
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; this._text = ""; }
  set textContent(value) { this._text = String(value ?? ""); this.children = []; }
  get textContent() { return this._text + this.children.map(
    (x) => typeof x === "string" ? x : (x.textContent || "")).join(""); }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  querySelectorAll() { return []; }
  getBoundingClientRect() { return {left: 0, right: 100, top: 0, height: 50}; }
}
globalThis.document = {
  hidden: false,
  createElement: (tag) => new FakeElement(tag),
  createTextNode: (text) => ({nodeType: 3, textContent: String(text ?? "")}),
  createElementNS: (_ns, tag) => new FakeElement(tag),
};
globalThis.window = {addEventListener() {}, removeEventListener() {}};
globalThis.requestAnimationFrame = () => {};
globalThis.SVGNS = "svg";
const el = (tag, props = {}, ...kids) => {
  const node = Object.assign(new FakeElement(tag), props);
  for (const kid of kids) node.append(kid?.nodeType ? kid : document.createTextNode(kid ?? ""));
  return node;
};
function openModal() { return () => {}; }
"""
    script = harness + SPRINT_BLOCK + r"""
const person = (shortname) => ({shell_id: 1, shortname, current_conversation_id: null});
const recovery = {
  sprint_id: 9, participant_id: 3, shell: "DEV1", role: "developer",
  work_unit_id: 4, message_id: 71, wake_id: 81, conversation_id: "cv_dead",
  run_state: "unknown", error_code: "HARNESS_SESSION_DISCOVERY_FAILED",
  failure_class: "native_unknown", attempt_count: 1,
  recovery_instruction: "Inspect the pause report, repair the named route or service, then use an authorized resume.",
};
const unit = {
  work_unit_id: 4, title: "Pickup", expected_output: "Output", output_kind: "code",
  completion_result: null, planned_wave: 1, disposition: "ready", column: "waiting",
  created_at: "2026-08-01 10:00:00", updated_at: "2026-08-01 10:00:00",
  completed_at: null, developer: person("DEV1"), reviewer: person("REV1"),
  task_ids: [], tasks: [], prerequisite_ids: [], dependent_ids: [], pull_requests: [],
  messages: [], pickup: recovery,
  delivery: {state: "runtime_unavailable", runtime_state: "stale", wake_id: 81, attempt_count: 0},
};
const snapshot = {
  sprint: {sprint_id: 9, feature: {feature_id: 31, title: "Board"},
    planner: {shortname: "PLN1"}, lifecycle: "paused", created_at: "2026-08-01 10:00:00",
    armed_at: "2026-08-01 10:01:00", paused_at: "2026-08-01 10:02:00",
    completed_at: null, aborted_at: null, terminal_outcome: null},
  specs: [], work_units: [unit], dependencies: [],
  runtime: {state: "stale", beat_at: "2026-08-01 10:00:00", interval_seconds: 5},
  pickup: {action: "paused", requeued_wake_ids: [], pause_reason: "wake_pickup_unknown", exhausted: recovery},
};
const root = sprintBoardNode(snapshot);
console.log(JSON.stringify({text: root.textContent}));
"""
    text = run_js(script)["text"]
    assert "Runtime stale" in text
    assert "HARNESS_SESSION_DISCOVERY_FAILED" in text
    assert "DEV1" in text and "developer" in text
    assert "U4" in text and "message 71" in text and "wake 81" in text
    assert "attempt 1" in text
    assert "authorized resume" in text
    assert "Runtime stale — wake 81 has 0 delivery attempts" in text
    assert "Traceback" not in text


def test_participant_conversation_link_uses_existing_interface_route():
    script = r"""
class FakeElement { constructor(tag) { this.tagName = tag; this.nodeType = 1; } }
globalThis.document = {
  createElement: (tag) => new FakeElement(tag),
  createTextNode: (text) => ({nodeType: 3, textContent: String(text)}),
};
const el = (tag, props = {}) => Object.assign(new FakeElement(tag), props);
""" + SPRINT_BLOCK + r"""
const linked = sprintParticipantLink({shortname: "DEV 1", current_conversation_id: "cv_abc"});
const plain = sprintParticipantLink({shortname: "REV1", current_conversation_id: null});
console.log(JSON.stringify({href: linked.href, label: linked.textContent, plain: plain.tagName}));
"""
    assert run_js(script) == {
        "href": "#interface/DEV%201/cv_abc/chat",
        "label": "DEV 1",
        "plain": "span",
    }


def test_lifecycle_actions_are_exact_and_terminal_sprints_have_none():
    harness = r"""
class FakeElement {
  constructor(tag) { this.tagName = tag; this.nodeType = 1; this.children = []; this.className = ""; }
  append(...nodes) { this.children.push(...nodes); }
  set textContent(value) { this._text = String(value ?? ""); this.children = []; }
  get textContent() { return (this._text || "") + this.children.map((node) => node.textContent || "").join(""); }
}
globalThis.document = {
  createElement: (tag) => new FakeElement(tag),
  createTextNode: (text) => ({nodeType: 3, textContent: String(text ?? "")}),
};
const el = (tag, props = {}, ...kids) => {
  const node = Object.assign(new FakeElement(tag), props);
  node.append(...kids.map((kid) => kid?.nodeType ? kid : document.createTextNode(kid ?? "")));
  return node;
};
"""
    script = harness + SPRINT_BLOCK + r"""
const labels = (lifecycle) => sprintActionButtons({lifecycle}).children.map((node) => node.textContent);
console.log(JSON.stringify({
  prepared: labels("prepared"), armed: labels("armed"), paused: labels("paused"),
  completed: labels("completed"), aborted: labels("aborted"),
}));
"""
    assert run_js(script) == {
        "prepared": ["Abort Sprint"],
        "armed": ["Pause Sprint", "Abort Sprint"],
        "paused": ["Resume Sprint", "Abort Sprint"],
        "completed": [],
        "aborted": [],
    }


def test_all_lifecycle_fixtures_render_exact_badge_actions_times_and_terminal_outcome():
    harness = r"""
class FakeElement {
  constructor(tag) {
    this.tagName = tag; this.nodeType = 1; this.children = []; this.className = "";
    this.dataset = {}; this.attributes = {}; this.isConnected = false;
    this.scrollWidth = 1200; this.scrollHeight = 500; this.open = false;
    this.hidden = false; this.disabled = false;
    this.classList = {toggle() {}};
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; this._text = ""; }
  set textContent(value) { this._text = String(value ?? ""); this.children = []; }
  get textContent() { return (this._text || "") + this.children.map(
    (node) => node.textContent || "").join(""); }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  querySelectorAll() { return []; }
  getBoundingClientRect() { return {left: 0, right: 100, top: 0, height: 50}; }
}
globalThis.document = {
  createElement: (tag) => new FakeElement(tag),
  createTextNode: (text) => ({nodeType: 3, textContent: String(text ?? "")}),
  createElementNS: (_ns, tag) => new FakeElement(tag),
};
globalThis.window = {addEventListener() {}, removeEventListener() {}};
globalThis.requestAnimationFrame = () => {};
globalThis.SVGNS = "svg";
const el = (tag, props = {}, ...kids) => {
  const node = Object.assign(new FakeElement(tag), props);
  node.append(...kids.map((kid) => kid?.nodeType ? kid : document.createTextNode(kid ?? "")));
  return node;
};
function openModal() { return () => {}; }
"""
    script = harness + SPRINT_BLOCK + r"""
const expected = {
  prepared: {actions: ["Abort Sprint"], times: ["Created:", "Elapsed:"], outcome: false},
  armed: {actions: ["Pause Sprint", "Abort Sprint"], times: ["Created:", "Armed:", "Elapsed:"], outcome: false},
  paused: {actions: ["Resume Sprint", "Abort Sprint"], times: ["Created:", "Armed:", "Paused:", "Elapsed:"], outcome: false},
  completed: {actions: [], times: ["Created:", "Armed:", "Completed:", "Elapsed:"], outcome: true},
  aborted: {actions: [], times: ["Created:", "Armed:", "Aborted:", "Elapsed:"], outcome: true},
};
const actual = {};
for (const lifecycle of Object.keys(expected)) {
  const terminal = ["completed", "aborted"].includes(lifecycle);
  const sprint = {
    sprint_id: 9, feature: {feature_id: 31, title: "Board"}, planner: {shortname: "PLN1"},
    lifecycle, created_at: "2026-08-01 10:00:00",
    armed_at: lifecycle === "prepared" ? null : "2026-08-01 10:01:00",
    paused_at: lifecycle === "paused" ? "2026-08-01 10:02:00" : null,
    completed_at: lifecycle === "completed" ? "2026-08-01 10:03:00" : null,
    aborted_at: lifecycle === "aborted" ? "2026-08-01 10:03:00" : null,
    terminal_outcome: terminal ? `${lifecycle} outcome` : null,
  };
  const root = sprintBoardNode({sprint, specs: [], work_units: [], dependencies: []});
  const header = root.children[0];
  actual[lifecycle] = {
    badge: header.children[0].children[1].textContent,
    actions: header.children[3].children.map((node) => node.textContent),
    times: header.children[2].children.map((node) => node.textContent.split(" ")[0]),
    outcome: header.children.some((node) => node.className === "sprint-terminal-outcome"),
  };
}
console.log(JSON.stringify({actual, expected}));
"""
    result = run_js(script)
    for lifecycle, expected in result["expected"].items():
        assert result["actual"][lifecycle] == {"badge": lifecycle, **expected}


def test_board_renders_every_aggregate_health_badge_even_without_roots():
    script = HEALTH_BOARD_HARNESS + SPRINT_BLOCK + r"""
const labels = {};
for (const condition of [
  "staged", "progressing", "waiting_dependency", "waiting_external",
  "waiting_decision", "attention", "infrastructure", "paused", "terminal",
]) {
  const lifecycle = condition === "staged" ? "prepared"
    : condition === "paused" ? "paused" : condition === "terminal" ? "completed" : "armed";
  const sprint = {
    sprint_id: 9, feature: {feature_id: 31, title: "Board"}, planner: {shortname: "PLN1"},
    lifecycle, created_at: "2026-08-10 10:00:00", armed_at: "2026-08-10 10:01:00",
    paused_at: lifecycle === "paused" ? "2026-08-10 10:02:00" : null,
    completed_at: lifecycle === "completed" ? "2026-08-10 10:03:00" : null,
    aborted_at: null, terminal_outcome: null,
  };
  const health = {condition, age_seconds: condition === "progressing" ? 45 : null,
    root_causes: [], root_cause_count: 0, root_causes_truncated: false};
  const root = sprintBoardNode({sprint, health, specs: [], work_units: [], dependencies: []});
  const heading = root.children[0].children[0];
  labels[condition] = {
    lifecycle: heading.children[1].textContent,
    health: heading.children[2].textContent,
    age: heading.children[3].textContent,
    rootStrip: root.children[0].children.some((node) => node.className === "sprint-health-strip"),
  };
}
console.log(JSON.stringify(labels));
"""
    assert run_js(script) == {
        "staged": {"lifecycle": "prepared", "health": "Staged", "age": "Episode age unavailable", "rootStrip": False},
        "progressing": {"lifecycle": "armed", "health": "Progressing", "age": "Episode 45s", "rootStrip": False},
        "waiting_dependency": {"lifecycle": "armed", "health": "Waiting on dependency", "age": "Episode age unavailable", "rootStrip": False},
        "waiting_external": {"lifecycle": "armed", "health": "Waiting externally", "age": "Episode age unavailable", "rootStrip": False},
        "waiting_decision": {"lifecycle": "armed", "health": "Decision waiting", "age": "Episode age unavailable", "rootStrip": False},
        "attention": {"lifecycle": "armed", "health": "Needs attention", "age": "Episode age unavailable", "rootStrip": False},
        "infrastructure": {"lifecycle": "armed", "health": "Infrastructure failure", "age": "Episode age unavailable", "rootStrip": False},
        "paused": {"lifecycle": "paused", "health": "Paused", "age": "Episode age unavailable", "rootStrip": False},
        "terminal": {"lifecycle": "completed", "health": "Terminal", "age": "Episode age unavailable", "rootStrip": False},
    }


def test_unit_health_chip_and_modal_keep_episode_fact_and_capacity_ages_distinct():
    script = HEALTH_BOARD_HARNESS + SPRINT_BLOCK + r"""
Date.now = () => Date.parse("2026-08-10T10:05:00Z");
const person = (shortname) => ({shell_id: 1, shortname, current_conversation_id: null});
const unit = {
  work_unit_id: 12, title: "Fan in", expected_output: "Visible health", output_kind: "code",
  completion_result: null, planned_wave: 3, disposition: "planned", column: "waiting",
  developer: person("DEV3"), reviewer: person("REV1"), task_ids: [], tasks: [],
  prerequisite_ids: [9, 10], dependent_ids: [], pull_requests: [], messages: [{
    message_id: 441, kind: "notification", body: "Decision needed", created_at: "2026-08-10T10:01:00Z",
    read_at: "2026-08-10T10:02:00Z", sender: {shortname: "REV1"}, recipient: {shortname: "PLN1"},
  }],
  health: {
    condition: "waiting_dependency", cause: "dependency_wait", since: "2026-08-10T10:03:00Z",
    age_seconds: 120, owner: {mode: "single", participants: [{role: "planner", shortname: "PLN1"}]},
    last_evidence: {kind: "pr_transition", id: 812, at: "2026-08-10T10:00:00Z"},
    next_expected_event: {code: "upstream_recovery", detail: "all upstream roots recover"},
    waiting_on_work_unit_ids: [9, 10], root_work_unit_ids: [9, 11], message_refs: [{message_id: 441}],
    activity: "unknown", unreadable_signals: [],
    capacity: {provider: "openai", state: "available", age_seconds: 30, reset_at: "2026-08-10T11:00:00Z"},
  },
};
const snapshot = {sprint: {sprint_id: 9, lifecycle: "armed"}, work_units: [unit]};
const card = sprintWorkUnitCard(unit, snapshot);
card.onclick();
console.log(JSON.stringify({card: card.textContent, modal: opened[0].bodyNode.textContent}));
"""
    result = run_js(script)
    assert "Waiting on dependencydependency_wait2m (120s)" in result["card"]
    assert "Waiting on U9, U10 · Root causes U9, U11" in result["card"]
    assert "episode age2m (120s)" in result["modal"]
    assert "pr transition #812" in result["modal"]
    assert "fact 5m (300s) old" in result["modal"]
    assert "upstream_recovery: all upstream roots recover" in result["modal"]
    assert "Capacity: openai · available · reading 30s old" in result["modal"]
    assert "Message 441" in result["modal"]


def test_mixed_health_roots_render_stable_scope_owner_closeout_and_drilldown_evidence():
    script = HEALTH_BOARD_HARNESS + SPRINT_BLOCK + r"""
const roots = [
  {root_id: "work_unit:12:watcher_missing", scope: "work_unit", work_unit_id: 12,
    condition: "infrastructure", cause: "watcher_missing", since: "2026-08-10T10:00:00Z", age_seconds: 1900,
    message_refs: [], owner: {mode: "single", participants: [{role: "developer", shortname: "DEV3"}]},
    last_evidence: {kind: "pr_transition", id: 812, at: "2026-08-10T10:00:00Z"},
    next_expected_event: {code: "watcher_observed", detail: "the watcher records a fresh transition"}},
  {root_id: "sprint:closeout:901", scope: "sprint", work_unit_id: null,
    condition: "attention", cause: "conformance_idle", since: "2026-08-10T10:01:00Z", age_seconds: 1800,
    message_refs: [{message_id: 450}, {message_id: 451}], owner: {mode: "any", participants: [
      {role: "reviewer", shortname: "REV1"}, {role: "reviewer", shortname: "REV2"}]},
    last_evidence: {kind: "lifecycle_event", id: 901, at: "2026-08-10T10:01:00Z"},
    next_expected_event: {code: "conformance_recorded", detail: "a Reviewer records conformance"}},
  {root_id: "sprint:message:441", scope: "sprint", work_unit_id: null,
    condition: "waiting_decision", cause: "reply_waiting", since: "2026-08-10T10:02:00Z", age_seconds: 60,
    message_refs: [{message_id: 441}], owner: {mode: "single", participants: [{role: "planner", shortname: "PLN1"}]},
    last_evidence: {kind: "message_read", id: 441, at: "2026-08-10T10:02:00Z"},
    next_expected_event: {code: "linked_reply", detail: "PLN1 sends a linked reply"}},
];
const unit = {work_unit_id: 12, title: "Root", expected_output: "Root", output_kind: "code",
  completion_result: null, planned_wave: 1, disposition: "active", column: "dev",
  developer: {shortname: "DEV3"}, reviewer: {shortname: "REV1"}, task_ids: [], tasks: [],
  prerequisite_ids: [], dependent_ids: [], pull_requests: [], messages: []};
const snapshot = {
  sprint: {sprint_id: 9, feature: {feature_id: 31, title: "Board"}, planner: {shortname: "PLN1"},
    lifecycle: "armed", created_at: "2026-08-10 10:00:00", armed_at: "2026-08-10 10:00:00",
    paused_at: null, completed_at: null, aborted_at: null, terminal_outcome: null},
  health: {condition: "infrastructure", age_seconds: 1900, root_causes: roots,
    root_cause_count: 4, root_causes_truncated: true},
  specs: [], work_units: [unit], dependencies: [],
};
const board = sprintBoardNode(snapshot);
function all(node, pred, out = []) {
  if (node?.nodeType === 1 && pred(node)) out.push(node);
  for (const child of node?.children || []) all(child, pred, out);
  return out;
}
const rootButtons = all(board, (node) => node.className.includes("sprint-health-root "));
rootButtons[2].onclick();
const drilldown = opened[0].bodyNode;
const messageButton = all(drilldown, (node) =>
  node.className.split(" ").includes("sprint-health-message-ref"))[0];
console.log(JSON.stringify({
  ids: rootButtons.map((node) => node.dataset.rootId),
  texts: rootButtons.map((node) => node.textContent),
  strip: all(board, (node) => node.className === "sprint-health-strip")[0].textContent,
  drilldown: drilldown.textContent,
  messageTitle: messageButton.title,
}));
"""
    result = run_js(script)
    assert result["ids"] == [
        "work_unit:12:watcher_missing",
        "sprint:closeout:901",
        "sprint:message:441",
    ]
    assert "Infrastructure failureU12watcher_missing" in result["texts"][0]
    assert "Needs attentionSprint closeoutconformance_idle" in result["texts"][1]
    assert "reviewer REV1 or reviewer REV2" in result["texts"][1]
    assert "Decision waitingSprintreply_waiting" in result["texts"][2]
    assert "Health roots (4)Showing 3 of 4" in result["strip"]
    assert "root idsprint:message:441" in result["drilldown"]
    assert "next eventlinked_reply: PLN1 sends a linked reply" in result["drilldown"]
    assert "Message 441" in result["drilldown"]
    assert result["messageTitle"] == "Open bounded detail for message 441"


def test_health_message_modal_uses_exact_projection_for_unit_sprint_and_old_waits():
    script = HEALTH_BOARD_HARNESS + SPRINT_BLOCK + r"""
const snapshot = {
  sprint: {sprint_id: 9},
  work_units: [{work_unit_id: 12, messages: [{
    message_id: 501, kind: "notification", body: "Sparse audit copy",
    created_at: "2026-08-10T10:00:00Z",
  }]}],
  health_messages: [
    {message_id: 501, scope: "work_unit", work_unit_id: 12, kind: "notification",
      body: "Unit question", intent: "question", requires_reply: true,
      reply_to_message_id: null, linked_reply_message_ids: [], linked_reply_count: 0,
      linked_replies_truncated: false, created_at: "2026-08-10T10:00:00Z",
      delivered_at: null, read_at: null, sender: {shortname: "PLN1"},
      recipient: {shortname: "DEV3"}},
    {message_id: 502, scope: "sprint", work_unit_id: null, kind: "notification",
      body: "Sprint decision", intent: "decision", requires_reply: true,
      reply_to_message_id: null, linked_reply_message_ids: [], linked_reply_count: 0,
      linked_replies_truncated: false, created_at: "2026-08-10T10:01:00Z",
      delivered_at: "2026-08-10T10:02:00Z", read_at: "2026-08-10T10:03:00Z",
      sender: {shortname: "PLN1"}, recipient: {shortname: "REV1"}},
    {message_id: 401, scope: "work_unit", work_unit_id: 12, kind: "notification",
      body: "Old blocker beyond audit history", intent: "blocker", requires_reply: true,
      reply_to_message_id: null, linked_reply_message_ids: [], linked_reply_count: 0,
      linked_replies_truncated: false, created_at: "2026-08-10T08:00:00Z",
      delivered_at: "2026-08-10T08:01:00Z", read_at: null,
      sender: {shortname: "PLN1"}, recipient: {shortname: "DEV3"}},
  ],
};
const unitRoot = {root_id: "work_unit:12:reply_unread", scope: "work_unit", work_unit_id: 12};
const sprintRoot = {root_id: "sprint:message:502", scope: "sprint", work_unit_id: null};
openSprintHealthMessageModal(501, unitRoot, snapshot);
openSprintHealthMessageModal(502, sprintRoot, snapshot);
openSprintHealthMessageModal(401, unitRoot, snapshot);
console.log(JSON.stringify(opened.map((modal) => modal.bodyNode.textContent)));
"""
    unit, sprint, old = run_js(script)
    assert "scopeWork unit U12" in unit
    assert "routePLN1 → DEV3" in unit
    assert "intentquestionrequires replyyes" in unit
    assert "reply toNonelinked repliesNone" in unit
    assert "deliveredNot deliveredreadUnread" in unit
    assert unit.endswith("Bounded message bodyUnit question")
    assert "information" not in unit

    assert "scopeSprint" in sprint
    assert "routePLN1 → REV1" in sprint
    assert "intentdecisionrequires replyyes" in sprint
    assert "deliveredNot delivered" not in sprint
    assert "readUnread" not in sprint
    assert sprint.endswith("Bounded message bodySprint decision")
    assert "information" not in sprint

    assert "scopeWork unit U12" in old
    assert "intentblockerrequires replyyes" in old
    assert "readUnread" in old
    assert old.endswith("Bounded message bodyOld blocker beyond audit history")
    assert "Sparse audit copy" not in old
    assert "information" not in old


def test_plural_root_path_highlighting_selects_each_upstream_branch_and_not_downstream_edges():
    script = HEALTH_BOARD_HARNESS + SPRINT_BLOCK + r"""
const unit = (id, roots) => ({work_unit_id: id, health: {root_work_unit_ids: roots}});
const units = [unit(1, [1]), unit(2, [1]), unit(3, [3]), unit(4, [3]), unit(5, [1, 3]), unit(6, [1, 3])];
const dependencies = [
  {depends_on_work_unit_id: 1, work_unit_id: 2},
  {depends_on_work_unit_id: 3, work_unit_id: 4},
  {depends_on_work_unit_id: 2, work_unit_id: 5},
  {depends_on_work_unit_id: 4, work_unit_id: 5},
  {depends_on_work_unit_id: 5, work_unit_id: 6},
];
console.log(JSON.stringify({
  fanIn: [...sprintHealthPathEdgeKeys(5, units, dependencies)].sort(),
  firstRoot: [...sprintHealthPathEdgeKeys(1, units, dependencies)].sort(),
  noRoot: [...sprintHealthPathEdgeKeys(99, units, dependencies)].sort(),
}));
"""
    assert run_js(script) == {
        "fanIn": ["1:2", "2:5", "3:4", "4:5"],
        "firstRoot": ["1:2", "2:5", "5:6"],
        "noRoot": [],
    }


def test_global_and_scoped_audit_feeds_do_not_read_until_expanded():
    harness = r"""
class FakeElement {
  constructor(tag) {
    this.tagName = tag; this.nodeType = 1; this.children = []; this.open = false;
    this.hidden = false; this.disabled = false; this.className = "";
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  set textContent(value) { this._text = String(value ?? ""); this.children = []; }
  get textContent() { return this._text || ""; }
}
globalThis.document = {
  createElement: (tag) => new FakeElement(tag),
  createTextNode: (text) => ({nodeType: 3, textContent: String(text ?? "")}),
};
const el = (tag, props = {}, ...kids) => {
  const node = Object.assign(new FakeElement(tag), props);
  node.append(...kids.map((kid) => kid?.nodeType ? kid : document.createTextNode(kid ?? "")));
  return node;
};
const calls = [];
async function api(path) { calls.push(path); return {items: [], next_cursor: null}; }
function toast() {}
"""
    script = harness + SPRINT_BLOCK + r"""
(async () => {
  sprintSelectedId = 9;
  const globalFeeds = sprintFeedsNode(9);
  const scoped = sprintScopedFeed(9, 27, "events", "Unit events");
  const before = [...calls];
  globalFeeds.children[0].open = true;
  globalFeeds.children[0].ontoggle();
  scoped.open = true;
  scoped.ontoggle();
  await new Promise((resolve) => setTimeout(resolve, 0));
  console.log(JSON.stringify({before, after: calls}));
})();
"""
    assert run_js(script) == {
        "before": [],
        "after": [
            "/sprints/9/events?limit=50",
            "/sprints/9/events?limit=50&work_unit_id=27",
        ],
    }


def test_feed_row_accordion_survives_refresh_repaint_by_stable_identity():
    harness = r"""
class FakeElement {
  constructor(tag) {
    this.tagName = tag; this.nodeType = 1; this.children = []; this.open = false;
    this.hidden = false; this.disabled = false; this.className = "";
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  set textContent(value) { this._text = String(value ?? ""); this.children = []; }
  get textContent() { return this._text || ""; }
}
globalThis.document = {
  createElement: (tag) => new FakeElement(tag),
  createTextNode: (text) => ({nodeType: 3, textContent: String(text ?? "")}),
};
const el = (tag, props = {}, ...kids) => {
  const node = Object.assign(new FakeElement(tag), props);
  node.append(...kids.map((kid) => kid?.nodeType ? kid : document.createTextNode(kid ?? "")));
  return node;
};
let call = 0;
async function api() {
  call += 1;
  return call === 1
    ? {items: [{event_id: 1, actor: {kind: "system"}, type: "work_unit.ready",
        created_at: "2026-08-01 10:00:00", details: {work_unit_id: 1}}], next_cursor: null}
    : {items: [{event_id: 2, actor: {kind: "system"}, type: "review.approved",
        created_at: "2026-08-01 10:01:00", details: {work_unit_id: 1}}], next_cursor: null};
}
function toast() {}
"""
    script = harness + SPRINT_BLOCK + r"""
(async () => {
  sprintSelectedId = 9;
  const feeds = sprintFeedsNode(9);
  feeds.children[0].open = true;
  feeds.children[0].ontoggle();
  await new Promise((resolve) => setTimeout(resolve, 0));
  sprintFeedRefs.events.list.children[0].open = true;
  sprintFeedRefs.events.list.children[0].ontoggle();
  await sprintLoadFeed("events", {refresh: true});
  console.log(JSON.stringify({
    rowOpenStates: sprintFeedRefs.events.list.children.map((row) => row.open),
    remembered: [...sprintFeedState.events.openRows],
  }));
})();
"""
    assert run_js(script) == {
        "rowOpenStates": [False, True],
        "remembered": ["event:1"],
    }


def test_failed_refresh_keeps_last_good_snapshot_with_retry_and_continued_polling():
    harness = r"""
let timers = [];
globalThis.setTimeout = (_fn, ms) => { timers.push(ms); return timers.length; };
globalThis.clearTimeout = () => {};
class FakeElement {
  constructor(tag) { this.tagName = tag; this.nodeType = 1; this.children = []; this.className = ""; }
  append(...nodes) { this.children.push(...nodes); }
  set textContent(value) { this._text = String(value ?? ""); this.children = []; }
  get textContent() { return (this._text || "") + this.children.map((node) => node.textContent || "").join(""); }
}
globalThis.document = {
  hidden: false,
  createElement: (tag) => new FakeElement(tag),
  createTextNode: (text) => ({nodeType: 3, textContent: String(text ?? "")}),
};
const el = (tag, props = {}, ...kids) => {
  const node = Object.assign(new FakeElement(tag), props);
  node.append(...kids.map((kid) => kid?.nodeType ? kid : document.createTextNode(kid ?? "")));
  return node;
};
function renderSprints() {}
"""
    script = harness + SPRINT_BLOCK + r"""
activeTab = "sprints";
sprintSelectedId = 9;
sprintLastGoodId = 9;
const board = new FakeElement("main");
board.firstChild = {id: "last-good"};
board.prepend = (node) => board.children.unshift(node);
board.querySelector = () => null;
const kept = sprintKeepLastGood(board, sprintRenderGeneration, new Error("offline"));
console.log(JSON.stringify({
  kept,
  oldStillMounted: board.firstChild.id,
  notice: board.children[0].textContent,
  retryLabel: board.children[0].children[1].textContent,
  timers,
}));
"""
    result = run_js(script)
    assert result["kept"] is True
    assert result["oldStillMounted"] == "last-good"
    assert "last good Sprint snapshot" in result["notice"]
    assert result["retryLabel"] == "Retry now"
    assert result["timers"] == [5000]


def test_late_feed_response_cannot_cross_contaminate_a_newly_selected_sprint():
    harness = r"""
class FakeElement {
  constructor(tag) { this.tagName = tag; this.nodeType = 1; this.children = []; this.open = false; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  set textContent(value) { this._text = String(value ?? ""); this.children = []; }
  get textContent() { return this._text || ""; }
}
globalThis.document = {
  createElement: (tag) => new FakeElement(tag),
  createTextNode: (text) => ({nodeType: 3, textContent: String(text ?? "")}),
};
const el = (tag, props = {}, ...kids) => {
  const node = Object.assign(new FakeElement(tag), props);
  node.append(...kids.map((kid) => kid?.nodeType ? kid : document.createTextNode(kid ?? "")));
  return node;
};
let resolveOld;
async function api() { return new Promise((resolve) => { resolveOld = resolve; }); }
function toast() {}
"""
    script = harness + SPRINT_BLOCK + r"""
(async () => {
  sprintSelectedId = 9;
  const old = sprintFeedsNode(9);
  old.children[0].open = true;
  old.children[0].ontoggle();
  sprintSelectedId = 10;
  sprintFeedsNode(10);
  resolveOld({items: [{event_id: 99}], next_cursor: "old-tail"});
  await new Promise((resolve) => setTimeout(resolve, 0));
  console.log(JSON.stringify({selected: sprintFeedSprintId, items: sprintFeedState.events.items}));
})();
"""
    assert run_js(script) == {"selected": 10, "items": []}


def test_wide_and_narrow_visual_contract_keeps_five_fixed_columns_scrollable():
    assert "#view-sprints { max-width: none; }" in STYLE
    assert ".sprint-board-scroll { overflow-x: auto;" in STYLE
    assert "grid-template-columns: repeat(5, minmax(230px, 1fr))" in STYLE
    narrow = STYLE[STYLE.index("@media (max-width: 760px)"):]
    assert ".sprint-board-canvas { min-width: 1180px; }" in narrow
    assert 'svg.setAttribute("aria-hidden", "true")' in SPRINT_BLOCK
    assert 'card.onfocus = () => highlight(id, true)' in SPRINT_BLOCK
    assert 'root.querySelector?.(`[data-unit-id="${focusedUnitId}"]`)?.focus()' in SPRINT_BLOCK


def test_sprint_board_is_one_compact_unified_surface():
    assert 'className: "sprint-board-head"' in SPRINT_BLOCK
    assert 'className: "card sprint-board-head"' not in SPRINT_BLOCK
    assert 'className: "sprint-feed"' in SPRINT_BLOCK
    assert 'className: "card sprint-feed"' not in SPRINT_BLOCK
    assert ".sprint-board-view {" in STYLE
    assert "border: 1px solid var(--line); border-radius: var(--r);" in STYLE
    assert 'grid-template-areas: "heading heading" "context actions" "times actions";' in STYLE
    assert ".sprint-actions { grid-area: actions; align-self: start;" in STYLE
    assert ".sprint-board-scroll { overflow-x: auto;" in STYLE
    assert "border-top: 1px solid var(--line); background: var(--bg);" in STYLE
    assert ".sprint-feeds { display: grid; gap: 0; margin: 0;" in STYLE
    assert ".sprint-feed + .sprint-feed { border-top: 1px solid var(--line); }" in STYLE
    narrow = STYLE[STYLE.index("@media (max-width: 760px)"):]
    assert 'grid-template-areas: "heading" "context" "times" "actions";' in narrow
    assert ".sprint-actions { justify-content: flex-start; }" in narrow


def test_sprint_selector_is_centered_at_the_redline_width():
    assert (
        ".sprint-toolbar { display: flex; justify-content: center; "
        "margin-bottom: .8rem; }"
    ) in STYLE
    assert ".sprint-selector { width: min(50ch, 100%); max-width: 100%; }" in STYLE
