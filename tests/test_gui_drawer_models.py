"""Drawer contents and model refresh contracts for spec 270.

The Tokens and Models sections of the settings drawer, the Configure
"Refresh models" control, and the catalogue read that "＋ Chat" issues without
waiting on it. String contracts over app.js and style.css, plus node runs of
the real functions against a minimal fake DOM and a recording fetch.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / ".super-coder" / "ui"
APP = (UI / "app.js").read_text()
STYLE = (UI / "style.css").read_text()

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is required")

LITERAL = re.compile(r"#[0-9a-fA-F]{3,8}\b|\b(?:rgba?|hsla?)\(")


def between(start: str, end: str) -> str:
    begin = APP.index(start)
    return APP[begin:APP.index(end, begin)]


API = between("async function api(", "function requestKey()")
# The quota helpers the drawer shares with the Analytics → Provider Quota view.
QUOTA_HELPERS = between("const AN_PROVIDER_LABEL =", "function anWindowRow(")
CATALOGUE = between("let modelCatalogue = null;", "async function renderDefaultModels")
DRAWER_BLOCK = between("// ── Settings drawer: Tokens, Models, Engine", "// ── Analytics ──")
TOKENS = DRAWER_BLOCK[DRAWER_BLOCK.index("// Tokens: how close each provider"):
                      DRAWER_BLOCK.index("// Models: what the server says")]
MODELS = DRAWER_BLOCK[DRAWER_BLOCK.index("// Models: what the server says"):
                      DRAWER_BLOCK.index("// Engine: version facts")]
ENGINE = DRAWER_BLOCK[DRAWER_BLOCK.index("// Engine: version facts"):
                      DRAWER_BLOCK.index("// Account (spec #271)")]
WATCH = DRAWER_BLOCK[DRAWER_BLOCK.index("const CATALOGUE_WATCH_MS"):]
NEW_CHAT = between("  newChat.onclick = async () => {", "  configure.onclick = async () => {")
RENDER_NEW = between("async function chatRenderNew(", "function chatTranscriptPageItems")

FAKE_DOM = r"""
class FakeElement {
  constructor(tag) {
    this.tagName = tag.toUpperCase(); this.nodeType = 1; this.children = [];
    this.className = ""; this.attributes = {}; this.parentElement = null;
    this._text = ""; this.disabled = false; this.style = {};
  }
  remove() {
    if (this.parentElement)
      this.parentElement.children = this.parentElement.children.filter((node) => node !== this);
    this.parentElement = null;
  }
  focus() {}
  // Like the DOM, assigning textContent replaces the children.
  get textContent() { return this._text; }
  set textContent(value) { this.children = []; this._text = String(value); }
  append(...nodes) {
    for (const node of nodes) {
      this.children.push(node);
      if (node?.nodeType === 1) node.parentElement = this;
    }
  }
  // Like a real <select>, replacing the options drops the current selection.
  replaceChildren(...nodes) { this.children = []; this._value = undefined; this.append(...nodes); }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  get options() { return all(this, (node) => node.tagName === "OPTION"); }
  get value() {
    if (this.tagName !== "SELECT") return this._value ?? "";
    const options = this.options;
    if (options.some((option) => option.value === this._value)) return this._value;
    return (options.find((option) => option.selected) || options[0])?.value ?? "";
  }
  set value(next) { this._value = next; }
}
function all(node, predicate, out = []) {
  for (const child of node?.children || []) {
    if (child?.nodeType === 1 && predicate(child)) out.push(child);
    all(child, predicate, out);
  }
  return out;
}
function el(tag, props = {}, ...kids) {
  const node = new FakeElement(tag);
  Object.assign(node, props);
  for (const kid of kids)
    node.append(typeof kid === "string" ? {nodeType: 3, textContent: kid} : kid);
  return node;
}
const text = (node) => node.nodeType === 3 ? node.textContent
  : node.children.length ? node.children.map(text).join("") : node.textContent;
const tick = () => new Promise((resolve) => setImmediate(resolve));
"""


# The router state and browser globals the new-chat watch reads.
WATCH_ENV = r"""
let activeTab = "interface";
const cleared = [];
globalThis.clearTimeout = (id) => { cleared.push(id); };
// What the router's show() does on the way to any other view.
const leaveChats = () => { activeTab = "shells"; stopCatalogueWatch(); };
"""


def run_js(script: str) -> dict:
    proc = subprocess.run(["node", "-e", script], text=True, capture_output=True, check=False)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


# ── String contracts ──────────────────────────────────────────────────────────

def test_drawer_sections_are_filled_by_assignment_in_this_lane():
    for mount, render in [("drawer-tokens", "renderDrawerTokens"),
                          ("drawer-models", "renderDrawerModels"),
                          ("drawer-engine", "renderDrawerEngine")]:
        assert f'["{mount}", {render}]' in DRAWER_BLOCK
        assert f"function {render}(mount" in DRAWER_BLOCK
    assert "DRAWER_SECTIONS.find((section) => section.id === id).render = render" in DRAWER_BLOCK


def test_token_section_reads_the_stored_quota_and_never_probes_or_sweeps():
    assert 'api("/analytics/quota").then(' in TOKENS
    # The forced probe and the sweep both stay in the full Analytics view.
    assert "/analytics/quota/probe" not in DRAWER_BLOCK
    assert APP.count('api("/analytics/quota/probe", "POST")') == 1
    assert "/analytics/sessions" not in DRAWER_BLOCK
    assert "/analytics/sweep" not in DRAWER_BLOCK
    assert APP.count('api("/analytics/sweep", "POST")') == 1
    assert 'href: "#analytics-quota"' in TOKENS
    assert "link.onclick = () => close();" in TOKENS
    # The retired token-count table leaves nothing behind.
    for retired in ("drawerTokenSummary", "DRAWER_TOKEN_DAYS", "drawer-tok-"):
        assert retired not in APP and retired not in STYLE


def test_drawer_thresholds_are_its_own_and_the_full_view_keeps_80_and_95():
    assert 'return shown >= 90 ? " red" : shown >= 75 ? " amber" : "";' in TOKENS
    # The figure classified is the figure displayed: both round to one decimal.
    assert "const shown = Math.round(pct * 10) / 10;" in TOKENS
    assert 'const anPct = (pct) => pct == null ? "n/a" : Math.round(pct * 10) / 10 + "%";' in APP
    assert ('const anQuotaClass = (pct) => pct == null ? "" '
            ': pct >= 95 ? " red" : pct >= 80 ? " amber" : "";') in APP
    assert "anQuotaClass(" not in TOKENS
    # Amber and red are the existing theme tokens, so both themes follow.
    assert ".drawer-quota-pct.amber { color: var(--warn); }" in STYLE
    assert ".drawer-quota-pct.red { color: var(--danger-strong); }" in STYLE


def test_models_section_shows_server_freshness_and_refreshes_on_demand():
    assert "const age = catalogueAge(catalog.fetched_at);" in MODELS
    assert "catalogueAge(catalog.refresh_completed_at)" in MODELS
    assert "catalog.stale_reason" in MODELS
    for reason in ("ttl", "generation_mismatch", "local_source_changed"):
        assert f"  {reason}: " in MODELS
    assert 'textContent: "Refresh models"' in MODELS
    assert "await read(true);" in MODELS and "loadModelCatalogue(refreshing)" in MODELS
    assert 'refresh ? "/models?refresh=1" : "/models"' in CATALOGUE


def test_engine_section_talks_to_the_authority_with_the_session_and_nothing_else():
    request = ENGINE[ENGINE.index("async function engineOpsRequest"):
                     ENGINE.index("const ENGINE_PIN_CLI")]
    assert 'const init = { method, credentials: "include", signal };' in request
    assert 'init.headers = { "Content-Type": "application/json" };' in request
    assert "sessionFetch(base + path, init)" in request
    assert "Authorization" not in ENGINE.replace("never an Authorization header", "")
    # The one call site for the authority: nothing else in the file builds a
    # request to it.
    assert APP.count('credentials: "include"') == 1
    assert 'engineOpsRequest(base, "/auth/status", "GET", {}, signal)' in ENGINE
    # Discovery goes through the review API; the verbs never do.
    assert 'api("/engine-ops", "GET", undefined, {}, signal)' in ENGINE
    assert 'engineOpsRequest(url, "/ops/" + op, "POST", {}, signal)' in ENGINE
    assert 'api("/ops' not in APP and "/api/ops" not in APP
    assert 'api("/health", "GET", undefined, {}, signal)' in ENGINE
    for op, cli in [("update", "./sc update"), ("restart", "./sc restart"),
                    ("update-harnesses", "./sc update-harnesses")]:
        assert f'"{cli}"' in ENGINE and f'["{op}", "' in ENGINE
    # Wording comes from the ops facts; nothing branches on the runtime name.
    assert '"docker"' not in ENGINE and '"host"' not in ENGINE
    assert "const typed = Boolean(facts.stops_engine);" in ENGINE


def test_configure_refresh_and_new_chat_use_only_the_server_stale_flag():
    assert 'textContent: "Refresh models"' in RENDER_NEW
    assert "const refreshed = currentCatalogue(await loadModelCatalogue(true));" in RENDER_NEW
    assert 'el("div", { className: "chat-refresh-row" }, refreshModels, refreshNote)' in RENDER_NEW
    assert "watchCatalogueOnNewChat();" in NEW_CHAT
    assert "await watchCatalogueOnNewChat" not in APP
    assert NEW_CHAT.index("watchCatalogueOnNewChat();") < NEW_CHAT.index("chatCreateConversation(shell)")
    # No client-side staleness rule: no clock, TTL or timestamp comparison.
    assert "if (!catalog.stale || catalogueWatch || !catalogueWatchInView()) return;" in WATCH
    # Leaving Chats cancels the watch from the router itself.
    show = between("function show(tab)", "// Hash routing:")
    assert 'if (tab !== "interface") {\n    stopCatalogueWatch();' in show
    for clock in ("Date.", "fetched_at", "refresh_completed_at", "ttl"):
        assert clock not in WATCH


def test_lane_css_block_closes_the_stylesheet_and_uses_tokens_only():
    block = STYLE[STYLE.index("/* ── Drawer contents and model refresh (spec 270)"):]
    assert block.count("\n/* ") == 2, "the lane block, its Engine part and Account close style.css"
    assert not LITERAL.search(block)
    for selector in (".drawer-quota", ".drawer-quota-pct", ".drawer-link",
                     ".drawer-model-state.stale", ".chat-refresh-models", ".chat-refresh-note",
                     ".engine-banner.warn", ".engine-log pre", ".engine-cli", ".engine-confirm"):
        assert selector + " " in block or selector + ":" in block
    declared = set(re.findall(r"(--[\w-]+):", STYLE))
    assert set(re.findall(r"var\((--[\w-]+)\)", block)) <= declared


# ── Behaviour under node ──────────────────────────────────────────────────────

# A fixed clock: reset countdowns and reading ages are exact, not near a
# rounding boundary that the wall clock can cross between two statements.
FIXED_CLOCK = r"""
const NOW = Date.parse("2026-03-04T12:00:00Z");
Date.now = () => NOW;
const at = (ms) => new Date(NOW + ms).toISOString();
"""


@needs_node
def test_token_section_renders_weekly_and_reported_5_hour_percent_used_from_one_get():
    script = FAKE_DOM + FIXED_CLOCK + API + QUOTA_HELPERS + TOKENS + r"""
const calls = [];
const win = (window_kind, used_percent, extra = {}) => ({window_kind, used_percent, ...extra});
const providers = [
  // Two weekly windows listed out of order, a 5-hour window, and a session
  // window the reported five_hour supersedes (one window never shows twice).
  {provider: "anthropic", status: "ok", captured_at: at(-5 * 60e3),
   windows: [win("weekly_scoped", 91.26, {scope: "opus"}), win("five_hour", 99),
             win("weekly", 74.94, {resets_at: at(3 * 3600e3 + 10 * 60e3)}), win("session", 100)]},
  // A weekly window whose percent the provider did not report.
  {provider: "openai", status: "ok", captured_at: at(-2 * 3600e3),
   windows: [win("weekly", null), win("five_hour", 97)]},
  // Kimi uses the same percent-used direction as the full view.
  {provider: "moonshot", status: "ok", captured_at: null, windows: [win("weekly", 28)]},
  // No weekly window but a 5-hour one, and an unlabelled provider with none.
  {provider: "other", status: "unauth", windows: [win("five_hour", 96)]},
  {provider: "idle", status: "na"},
];
globalThis.fetch = async (url, init) => {
  calls.push([init.method, url]);
  return {ok: true, json: async () => ({providers})};
};
(async () => {
  const mount = el("div");
  let closed = 0;
  renderDrawerTokens(mount, {close: () => { closed += 1; }});
  const loading = text(mount.children[0]);
  await tick(); await tick();
  const table = mount.children[0];
  const cells = table.children.map(text);
  const pctClasses = table.children.filter((n) => n.className.includes("drawer-quota-pct"))
    .slice(1).map((n) => n.className);
  const link = mount.children[mount.children.length - 1];
  link.onclick();
  console.log(JSON.stringify({calls, loading, tableClass: table.className, cells, pctClasses,
    note: text(mount.children[1]), sections: mount.children.length,
    href: link.href, linkText: text(link), closed}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    assert run_js(script) == {
        "calls": [["GET", "/api/analytics/quota"]],
        "loading": "Loading…",
        "tableClass": "drawer-quota",
        "cells": ["Limit", "Resets", "Used",
                  "Claude · weekly", "in 3h 10m", "74.9%",
                  "Claude · weekly · opus", "—", "91.3%",
                  "Claude · 5-hour", "—", "99%",
                  "Codex · weekly", "—", "n/a",
                  "Codex · 5-hour", "—", "97%",
                  "Kimi · weekly", "—", "28%",
                  "other · weekly", "—", "n/a",
                  "other · 5-hour", "—", "96%",
                  "idle · weekly", "—", "n/a"],
        "pctClasses": ["drawer-quota-pct", "drawer-quota-pct red", "drawer-quota-pct red",
                       "drawer-quota-pct", "drawer-quota-pct red", "drawer-quota-pct",
                       "drawer-quota-pct", "drawer-quota-pct red", "drawer-quota-pct"],
        # The oldest reading's age stands for the whole section.
        "note": "as of 2h ago", "sections": 3,
        "href": "#analytics-quota", "linkText": "Open full analytics →", "closed": 1,
    }


@needs_node
def test_drawer_colour_follows_the_displayed_figure_at_both_thresholds():
    script = QUOTA_HELPERS + TOKENS + r"""
const cases = [null, undefined, 0, 74.94, 74.96, 75, 89.94, 89.96, 90, 100, 140];
console.log(JSON.stringify(cases.map((pct) => [anPct(pct), drawerQuotaClass(pct)])));
"""
    assert run_js(script) == [
        ["n/a", ""], ["n/a", ""], ["0%", ""],
        # 74.94 reads 74.9% and stays plain; 74.96 reads 75% and is amber.
        ["74.9%", ""], ["75%", " amber"], ["75%", " amber"],
        # 89.94 reads 89.9% and stays amber; 89.96 reads 90% and is red.
        ["89.9%", " amber"], ["90%", " red"], ["90%", " red"],
        ["100%", " red"], ["140%", " red"],
    ]


@needs_node
def test_drawer_quota_rows_label_scopes_and_never_invent_a_number():
    script = FAKE_DOM + QUOTA_HELPERS + TOKENS + r"""
const rows = drawerQuotaRows([
  {provider: "anthropic", windows: [
    {window_kind: "weekly_scoped", used_percent: 80}, {window_kind: "weekly", used_percent: 0},
    {window_kind: "weekly", used_percent: 12, scope: "sonnet", resets_at: "2026-03-04T12:00:00Z"}]},
  {provider: "moonshot", windows: [{window_kind: "short", used_percent: 50}]},
  {provider: "openai", windows: [{window_kind: "weekly"}]},
]);
console.log(JSON.stringify({rows, none: drawerQuotaRows(undefined)}));
"""
    assert run_js(script) == {
        "rows": [
            {"name": "Claude · weekly", "pct": 0, "resets_at": None},
            {"name": "Claude · weekly · sonnet", "pct": 12, "resets_at": "2026-03-04T12:00:00Z"},
            {"name": "Claude · weekly · scoped", "pct": 80, "resets_at": None},
            # A short window is not a 5-hour one: weekly n/a, and nothing else.
            {"name": "Kimi · weekly", "pct": None, "resets_at": None},
            {"name": "Codex · weekly", "pct": None, "resets_at": None},
        ],
        "none": [],
    }


def _probe_windows():
    """Each provider's windows exactly as its real probe normalizer stores them,
    from the sanitized captures in tests/fixtures/quota_probes/."""
    import copy
    import sys
    sys.path.insert(0, str(ROOT / ".super-coder" / "scripts"))
    from quota_probes import anthropic, moonshot, openai

    fixtures = ROOT / "tests" / "fixtures" / "quota_probes"
    def load(name):
        return json.loads((fixtures / name).read_text())

    def log(_line):
        return None

    at ="2026-07-25T20:00:00Z"
    claude = load("anthropic_usage.json")
    codex = load("openai_usage.json")
    # The two-window plan shape: a 5-hour primary beside a weekly secondary.
    codex_5h = copy.deepcopy(codex)
    codex_5h["rate_limit"]["secondary_window"] = codex_5h["rate_limit"]["primary_window"]
    codex_5h["rate_limit"]["primary_window"] = {
        "used_percent": 41, "limit_window_seconds": 18000, "reset_at": 1785020400}
    kimi = load("moonshot_usages.json")
    kimi_weekly_only = {k: v for k, v in kimi.items() if k != "limits"}
    return {
        # Live shape on 2026-11-13: `five_hour` null and no session entry.
        "claude_idle": anthropic._windows(
            [i for i in claude["limits"] if i["kind"] != "session"], at, log),
        "claude": anthropic._windows(claude["limits"], at, log),
        "codex": openai._windows(codex["rate_limit"], codex, at, log),
        "codex_5h": openai._windows(codex_5h["rate_limit"], codex_5h, at, log),
        "kimi": moonshot._windows(kimi, at, log),
        "kimi_weekly_only": moonshot._windows(kimi_weekly_only, at, log),
    }


@needs_node
def test_drawer_shows_a_5_hour_row_only_where_each_probe_reported_one():
    shapes = _probe_windows()
    # Claude's 5-hour window is limits[kind=session]; the capture's own
    # five_hour block carries the same percent and reset.
    claude = json.loads((ROOT / "tests/fixtures/quota_probes/anthropic_usage.json").read_text())
    session = next(i for i in claude["limits"] if i["kind"] == "session")
    assert claude["five_hour"]["utilization"] == session["percent"]
    assert claude["five_hour"]["resets_at"] == session["resets_at"]
    provider = {"claude_idle": "anthropic", "claude": "anthropic", "codex": "openai",
                "codex_5h": "openai", "kimi": "moonshot", "kimi_weekly_only": "moonshot"}
    script = FAKE_DOM + QUOTA_HELPERS + TOKENS + f"""
const shapes = {json.dumps(shapes)};
const provider = {json.dumps(provider)};
const out = {{}};
for (const [shape, windows] of Object.entries(shapes))
  out[shape] = drawerQuotaRows([{{provider: provider[shape], windows}}])
    .map((r) => [r.name, anPct(r.pct), r.resets_at]);
console.log(JSON.stringify(out));
"""
    assert run_js(script) == {
        "claude_idle": [
            ["Claude · weekly", "36%", "2026-08-01T06:00:00Z"],
            ["Claude · weekly · Fable", "47%", "2026-08-01T05:59:59Z"]],
        "claude": [
            ["Claude · weekly", "36%", "2026-08-01T06:00:00Z"],
            ["Claude · weekly · Fable", "47%", "2026-08-01T05:59:59Z"],
            ["Claude · 5-hour", "47%", "2026-07-25T23:10:00Z"]],
        "codex": [
            ["Codex · weekly", "2%", "2026-08-01T22:18:28Z"],
            ["Codex · weekly · GPT-5.3-Codex-Spark", "0%", "2026-08-01T22:58:31Z"]],
        "codex_5h": [
            ["Codex · weekly", "2%", "2026-08-01T22:18:28Z"],
            ["Codex · weekly · GPT-5.3-Codex-Spark", "0%", "2026-08-01T22:58:31Z"],
            ["Codex · 5-hour", "41%", "2026-07-25T23:00:00Z"]],
        "kimi": [
            ["Kimi · weekly", "97%", "2026-07-29T11:38:20Z"],
            ["Kimi · 5-hour", "0%", "2026-07-26T00:38:20Z"]],
        "kimi_weekly_only": [
            ["Kimi · weekly", "97%", "2026-07-29T11:38:20Z"]],
    }


@needs_node
def test_token_section_reports_no_reading_and_a_failed_read():
    # What the server returns before any probe has read anything: every
    # provider it knows, with no reading time and no windows.
    script = FAKE_DOM + FIXED_CLOCK + API + QUOTA_HELPERS + TOKENS + r"""
let fail = false;
const providers = ["anthropic", "openai", "moonshot"].map((provider) => (
  {provider, status: null, detail: null, captured_at: null, windows: []}));
globalThis.fetch = async () => fail
  ? {ok: false, statusText: "boom", json: async () => ({error: "db locked"})}
  : {ok: true, json: async () => ({providers, ttl_seconds: 60, probed: false, notes: []})};
(async () => {
  const unread = el("div");
  renderDrawerTokens(unread, {close() {}});
  await tick(); await tick();
  fail = true;
  const failed = el("div");
  renderDrawerTokens(failed, {close() {}});
  await tick(); await tick();
  console.log(JSON.stringify({
    unread: unread.children.map((node) => node.className),
    cells: unread.children[0].children.map(text),
    coloured: unread.children[0].children.map((n) => n.className).filter((c) => /amber|red/.test(c)),
    failed: failed.children.map(text)}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    assert run_js(script) == {
        # Rows and the link only: with no reading there is no "as of" line.
        "unread": ["drawer-quota", "drawer-link"],
        "cells": ["Limit", "Resets", "Used",
                  "Claude · weekly", "—", "n/a", "Codex · weekly", "—", "n/a",
                  "Kimi · weekly", "—", "n/a"],
        "coloured": [],
        "failed": ["quota error: db locked", "Open full analytics →"],
    }
    assert "No probe has run yet." not in TOKENS


@needs_node
def test_token_section_paints_nothing_once_closed_whether_the_read_lands_or_fails():
    script = FAKE_DOM + FIXED_CLOCK + API + QUOTA_HELPERS + TOKENS + r"""
const pending = [];
globalThis.fetch = () => new Promise((resolve) => pending.push(resolve));
const providers = [{provider: "anthropic", status: "ok", captured_at: at(-60e3),
  windows: [{window_kind: "weekly", used_percent: 95}]}];
(async () => {
  const landed = el("div"), failed = el("div"), open = el("div");
  const closeLanded = renderDrawerTokens(landed, {close() {}});
  const closeFailed = renderDrawerTokens(failed, {close() {}});
  renderDrawerTokens(open, {close() {}});
  closeLanded(); closeFailed();
  pending[0]({ok: true, json: async () => ({providers})});
  pending[1]({ok: false, statusText: "boom", json: async () => ({error: "db locked"})});
  pending[2]({ok: false, statusText: "boom", json: async () => ({error: "db locked"})});
  await tick(); await tick(); await tick();
  console.log(JSON.stringify({landed: landed.children.map(text),
    failed: failed.children.map(text), open: open.children.map(text)}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    assert run_js(script) == {
        "landed": ["Loading…", "Open full analytics →"],
        "failed": ["Loading…", "Open full analytics →"],
        # The same failure on a section still open does paint.
        "open": ["quota error: db locked", "Open full analytics →"],
    }


@needs_node
def test_models_section_paints_stale_reason_and_refresh_requests_refresh_1():
    script = FAKE_DOM + API + CATALOGUE + MODELS + r"""
const calls = [], responses = [];
function toast() {}
globalThis.fetch = async (url) => {
  calls.push(url);
  return {ok: true, json: async () => responses.shift()};
};
const recent = new Date(Date.now() - 5 * 60000).toISOString();
responses.push({catalogue_generation: "a", stale: true, stale_reason: "ttl",
  fetched_at: "2020-01-01T00:00:00+00:00", harnesses: {}});
responses.push({catalogue_generation: "b", stale: false, fetched_at: recent,
  refresh_completed_at: recent, harnesses: {}});
responses.push({catalogue_generation: "b", stale: true, stale_reason: "odd_reason",
  fetched_at: recent, refresh_completed_at: recent, harnesses: {}});
(async () => {
  const mount = el("div");
  renderDrawerModels(mount);
  await tick(); await tick();
  const [age, state, attempt, actions] = mount.children;
  const button = actions.children[0];
  const first = {age: age.textContent.split(" · ")[0], state: state.textContent, cls: state.className};
  const pending = button.onclick();
  const during = {disabled: button.disabled, label: button.textContent};
  await pending;
  const second = {age: age.textContent.split(" · ")[0], state: state.textContent,
    cls: state.className, disabled: button.disabled, label: button.textContent};
  await button.onclick();
  const third = {state: state.textContent, cls: state.className, attempt: attempt.textContent};
  console.log(JSON.stringify({calls, first, during, second, third,
    never: catalogueFreshness({stale: false}).age}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script)
    assert result["calls"] == ["/api/models", "/api/models?refresh=1", "/api/models?refresh=1"]
    assert re.fullmatch(r"Fetched \d+ d ago", result["first"]["age"])
    assert result["first"]["state"] == "Stale — the cache is older than its time-to-live"
    assert result["first"]["cls"] == "drawer-model-state stale"
    assert result["during"] == {"disabled": True, "label": "Refreshing…"}
    assert result["second"] == {"age": "Fetched 5 min ago", "state": "Current",
                                "cls": "drawer-model-state", "disabled": False,
                                "label": "Refresh models"}
    assert result["third"] == {"state": "Stale — odd_reason", "cls": "drawer-model-state stale",
                               "attempt": "The refresh did not complete."}
    assert result["never"] == "Never fetched"


@needs_node
def test_new_chat_issues_the_catalogue_get_and_creates_without_waiting_for_it():
    script = FAKE_DOM + API + CATALOGUE + WATCH_ENV + WATCH + r"""
const calls = [], notices = [];
function toast(message) { notices.push(message); }
// The catalogue read never answers: creation must finish regardless.
globalThis.fetch = (url) => { calls.push(url); return new Promise(() => {}); };
const location = {};
const shell = {shortname: "DEV1"};
const selectedConversation = null;
const newChat = {disabled: false, textContent: "＋ Chat"};
const configure = {disabled: false};
const chatCloseForSwitch = async () => true;
const chatWithShellRelease = (run) => run();
const chatCreateConversation = async () => { calls.push("create"); return {conversation_id: "cv_1"}; };
const chatHash = (shortname, id) => `interface/${shortname}/${id}`;
const chatBusyToast = (error) => { throw error; };
""" + NEW_CHAT + r"""
(async () => {
  await newChat.onclick();
  console.log(JSON.stringify({calls, hash: location.hash, notices}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    assert run_js(script) == {
        "calls": ["/api/models", "create"],
        "hash": "interface/DEV1/cv_1",
        "notices": [],
    }


@needs_node
@pytest.mark.parametrize("scenario,expected", [
    # fresh answer: no notice, no polling
    ("fresh", {"notices": 0, "reads": 1, "timers": 0, "watching": False}),
    # stale, then fresh on the third poll: one notice, reload, stop
    ("recovers", {"notices": 1, "reads": 4, "timers": 3, "watching": False}),
    # stale forever (and one failed read): stops at the cap without a second notice
    ("gives_up", {"notices": 1, "reads": 21, "timers": 20, "watching": False}),
    # two clicks while stale: one watch, one notice
    ("double", {"notices": 1, "reads": 4, "timers": 2, "watching": False}),
])
def test_stale_catalogue_gets_one_notice_and_one_bounded_watch(scenario, expected):
    script = WATCH_ENV + WATCH + r"""
const SCENARIO = "__SCENARIO__";
const notices = [], timers = [];
let reads = 0, scheduled = 0;
function toast(message) { notices.push(message); }
globalThis.setTimeout = (fn, ms) => { scheduled += 1; timers.push([fn, ms]); };
async function loadModelCatalogue(refresh) {
  if (refresh) throw new Error("the watch must never force a refresh");
  reads += 1;
  if (SCENARIO === "fresh") return {stale: false};
  if (SCENARIO === "recovers") return {stale: reads < 4};
  if (SCENARIO === "double") return {stale: reads < 4};
  if (reads === 5) throw new Error("transient");
  return {stale: true};
}
const settle = async () => { for (let i = 0; i < 5; i++) await new Promise((r) => setImmediate(r)); };
(async () => {
  watchCatalogueOnNewChat();
  if (SCENARIO === "double") watchCatalogueOnNewChat();
  await settle();
  const delays = new Set();
  while (timers.length) {
    const [fn, ms] = timers.shift();
    delays.add(ms);
    fn();
    await settle();
  }
  console.log(JSON.stringify({notices: notices.length, reads, timers: scheduled,
    watching: catalogueWatch !== null, delays: [...delays], limit: CATALOGUE_WATCH_LIMIT,
    notice: notices[0] || null}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script.replace("__SCENARIO__", scenario))
    assert {key: result[key] for key in expected} == expected
    assert result["limit"] == 20
    if expected["timers"]:
        assert result["delays"] == [3000]
        assert result["notice"] == "Model catalogue is stale — refreshing in the background."


@needs_node
def test_configure_refresh_repaints_pickers_and_keeps_valid_selections():
    script = FAKE_DOM + r"""
const CHAT_HARNESS_DEFAULT_VALUE = "__sc_harness_default__";
const CHAT_HARNESSES_FROM_SERVER = () => ["claude", "codex"];
const chatHarnessUnavailableReason = () => "";
const refreshes = [], responses = [], efforts = [];
const currentCatalogue = (response) => response;   // nothing is superseded in this test
let dropdownRefreshes = 0;
async function loadModelCatalogue(refresh = false) {
  refreshes.push(refresh);
  const next = responses.shift();
  if (next instanceof Error) throw next;
  return next;
}
function chatModelOptions(select, catalog, harness, defaultModel) {
  select.replaceChildren(el("option", {value: "", textContent: "default " + defaultModel}));
  for (const model of catalog.harnesses?.[harness]?.models || [])
    select.append(el("option", {value: model.id, textContent: model.id}));
}
function chatModelDropdown(select) {
  return {root: el("div", {}, select), refresh: () => { dropdownRefreshes += 1; }};
}
function renderNativeOptionControl(select, harness, catalog, model, preferred) {
  efforts.push({harness, model, preferred: preferred ?? null,
    models: (catalog.harnesses?.[harness]?.models || []).map((entry) => entry.id)});
  select.replaceChildren(...["", "low", "medium", "high"].map((value) => el("option", {
    value, textContent: value || "default", selected: value === (preferred || "")})));
  return {disabled: false, requiresConfirmation: false, native: true,
    selected: preferred || null, guidance: "ok"};
}
const catalogue = (...ids) => ({stale: false, harnesses: {
  codex: {models: ids.map((id) => ({id}))}, claude: {models: [{id: "opus"}]}}});
""" + RENDER_NEW + r"""
(async () => {
  const host = el("div");
  const defaults = {flavors: {dev: [
    {harness: "claude", is_default: true, model: "opus", effort: "medium"},
    {harness: "codex", model: "gpt-a", effort: "low"},
  ]}, harness_status: {}};
  await chatRenderNew(host, {flavor: "dev", display_name: "Dev"}, defaults, catalogue("gpt-a", "gpt-b"));
  const form = host.children[0];
  const [harnessSelect, effortSelect] = all(form, (n) => n.tagName === "SELECT"
    && n.parentElement === form);
  const modelSelect = all(form, (n) => n.tagName === "SELECT" && n.parentElement !== form)[0];
  const title = all(form, (n) => n.tagName === "INPUT")[0];
  const button = all(form, (n) => n.className === "chat-refresh-models")[0];
  const note = all(form, (n) => n.className === "chat-refresh-note")[0];
  const state = () => ({harness: harnessSelect.value, model: modelSelect.value,
    effort: effortSelect.value, title: title.value, note: note.textContent,
    button: [button.disabled, button.textContent], last: efforts[efforts.length - 1]});

  // The operator picks a non-default harness, model, thinking level and title.
  harnessSelect.value = "codex"; harnessSelect.onchange();
  modelSelect.value = "gpt-b"; modelSelect.onchange();
  effortSelect.value = "high"; effortSelect.onchange();
  title.value = "My chat";
  const before = state();

  responses.push(catalogue("gpt-b", "gpt-c"));
  const pending = button.onclick();
  const during = [button.disabled, button.textContent];
  await pending;
  const kept = state();

  responses.push(catalogue("gpt-c"));
  await button.onclick();
  const dropped = state();

  responses.push({...catalogue("gpt-c"), stale: true});
  await button.onclick();
  const stale = state().note;

  responses.push(new Error("offline"));
  await button.onclick();
  const failed = state();

  console.log(JSON.stringify({refreshes, before, during, kept, dropped, stale, failed,
    dropdownRefreshes, role: note.role}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script)
    assert result["refreshes"] == [True, True, True, True]
    assert result["during"] == [True, "Refreshing…"]
    assert result["role"] == "status"
    assert result["before"]["model"] == "gpt-b" and result["before"]["effort"] == "high"
    # Still offered: harness, model, thinking level and title all survive, and
    # the pickers are repainted from the new catalogue.
    assert result["kept"] == {
        "harness": "codex", "model": "gpt-b", "effort": "high", "title": "My chat",
        "note": "Models refreshed.", "button": [False, "Refresh models"],
        "last": {"harness": "codex", "model": "gpt-b", "preferred": "high",
                 "models": ["gpt-b", "gpt-c"]},
    }
    # No longer offered: fall back to the shell default route, and say so.
    assert result["dropped"] == {
        "harness": "codex", "model": "", "effort": "low", "title": "My chat",
        "note": "Models refreshed — the selected model is no longer offered.",
        "button": [False, "Refresh models"],
        "last": {"harness": "codex", "model": "gpt-a", "preferred": "low", "models": ["gpt-c"]},
    }
    assert result["stale"] == "The refresh did not complete; showing the last catalogue."
    assert result["failed"]["note"] == "Refresh failed: offline"
    assert result["failed"]["button"] == [False, "Refresh models"]
    assert result["failed"]["title"] == "My chat"
    # first paint, harness change, then one repaint per successful refresh
    assert result["dropdownRefreshes"] == 5


# ── Acceptance criterion 5: a forced-stale cache file, end to end ─────────────

@needs_node
def test_forced_stale_cache_file_reports_stale_and_new_chat_does_not_wait(tmp_path):
    """The server half and the client half of criterion 5, joined on one payload.

    A cache file older than its TTL is written to temporary state; the function
    GET /api/models serves answers `stale: true` and asks for a background
    refresh (stubbed: no network, no live instance). That exact answer is then
    handed, late, to the real "＋ Chat" handler.
    """
    import sys
    from unittest import mock

    sys.path.insert(0, str(ROOT / ".super-coder" / "api"))
    sys.path.insert(0, str(ROOT / ".super-coder" / "scripts"))
    import model_catalog as mc

    cache = tmp_path / "model_catalog.json"
    cache.write_text(json.dumps({
        "v": mc.PAYLOAD_VERSION, "fetched_at": "2020-01-01T00:00:00+00:00",
        "stale": False, "sources": [], "harnesses": {
            "codex": {"models": [{"id": "gpt-old", "availability": "available"}]}},
    }))
    with mock.patch.object(mc, "CACHE", cache), \
            mock.patch.object(mc, "_start_background_refresh") as refresh:
        served = mc.catalog(env={}, opencode_provider=lambda: [])
    assert served["stale"] is True
    assert served["stale_reason"] == "ttl"
    assert refresh.call_count == 1, "a stale read starts the server's own refresh"
    assert json.loads(cache.read_text())["stale"] is False, "the read does not rewrite the cache"

    script = FAKE_DOM + API + CATALOGUE + WATCH_ENV + WATCH + r"""
const SERVED = __SERVED__;
const calls = [], notices = [], timers = [];
let answerModels;
function toast(message) { notices.push(message); }
globalThis.setTimeout = (fn, ms) => { timers.push(ms); };
globalThis.fetch = (url) => {
  calls.push(url);
  return new Promise((resolve) => { answerModels = () => resolve({ok: true, json: async () => SERVED}); });
};
const location = {};
const shell = {shortname: "DEV1"};
const selectedConversation = null;
const newChat = {disabled: false, textContent: "＋ Chat"};
const configure = {disabled: false};
const chatCloseForSwitch = async () => true;
const chatWithShellRelease = (run) => run();
const chatCreateConversation = async () => { calls.push("create"); return {conversation_id: "cv_1"}; };
const chatHash = (shortname, id) => `interface/${shortname}/${id}`;
const chatBusyToast = (error) => { throw error; };
""" + NEW_CHAT + r"""
(async () => {
  await newChat.onclick();
  const created = {calls: [...calls], hash: location.hash, notices: [...notices]};
  answerModels();                       // the catalogue answers only now
  for (let i = 0; i < 10; i++) await new Promise((resolve) => setImmediate(resolve));
  console.log(JSON.stringify({created, notices, timers, adopted: modelCatalogue.stale}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script.replace("__SERVED__", json.dumps(served)))
    assert result["created"] == {"calls": ["/api/models", "create"],
                                 "hash": "interface/DEV1/cv_1", "notices": []}
    assert result["notices"] == ["Model catalogue is stale — refreshing in the background."]
    assert result["timers"] == [3000], "one bounded watch is armed"
    assert result["adopted"] is True


# ── Review findings on PR 1774 ────────────────────────────────────────────────

STALE_NOTICE = "Model catalogue is stale — refreshing in the background."


@needs_node
@pytest.mark.parametrize("scenario,expected", [
    # already off Chats when the new-chat path reaches the catalogue: no request at all
    ("before_request", {"notices": [], "reads": 0, "scheduled": 0, "cleared": [], "generation": None}),
    # left while the first read was out; it comes back stale: no notice, nothing armed
    ("before_answer", {"notices": [], "reads": 1, "scheduled": 0, "cleared": [], "generation": "g1"}),
    # left while the first read was out; it comes back fresh with a new model:
    # adopted silently, with no "New models available!" off-view
    ("first_read_brings_models", {"notices": [], "reads": 2, "scheduled": 0, "cleared": [],
                                  "generation": "g2"}),
    # armed, then left: the timer is cancelled at once and a stray firing reads nothing
    ("leave_armed", {"notices": [STALE_NOTICE], "reads": 1, "scheduled": 1, "cleared": [1],
                     "generation": "g1"}),
    # left while a poll's read was out; it comes back fresh with a new model:
    # adopted silently, no notice, no further timer
    ("poll_brings_models", {"notices": [STALE_NOTICE], "reads": 2, "scheduled": 1, "cleared": [1],
                            "generation": "g2"}),
    # back on Chats, a new click starts exactly one new watch; the old timer stays dead
    ("again", {"notices": [STALE_NOTICE, STALE_NOTICE], "reads": 2, "scheduled": 2,
               "cleared": [1], "generation": "g1"}),
    # control: the same fresh answer on Chats does announce the new model
    ("stays", {"notices": [STALE_NOTICE, "New models available!\ncodex: b"], "reads": 2,
               "scheduled": 1, "cleared": [1], "generation": "g2"}),
])
def test_new_chat_watch_is_silent_and_idle_once_the_operator_leaves_chats(scenario, expected):
    script = API + CATALOGUE + WATCH_ENV + WATCH + r"""
const SCENARIO = "__SCENARIO__";
const notices = [], timers = [], answers = [];
let scheduled = 0;
function toast(message) { notices.push(message); }
globalThis.setTimeout = (fn, ms) => { scheduled += 1; timers.push(fn); return scheduled; };
globalThis.fetch = () => new Promise((resolve) =>
  answers.push((catalog) => resolve({ok: true, json: async () => catalog})));
const settle = async () => { for (let i = 0; i < 8; i++) await new Promise((r) => setImmediate(r)); };
const models = (...ids) => ({codex: {models: ids.map((id) => ({id, availability: "available"}))}});
const stale = {catalogue_generation: "g1", stale: true, stale_reason: "ttl",
  fetched_at: "2026-01-01T00:00:00.000000+00:00", harnesses: models("a")};
const fresh = {catalogue_generation: "g2", stale: false,
  fetched_at: "2026-01-02T00:00:00.000000+00:00", harnesses: models("a", "b")};
let reads = 0;
const answer = async (catalog) => { reads += 1; answers.shift()(catalog); await settle(); };
(async () => {
  if (SCENARIO === "before_request") { leaveChats(); watchCatalogueOnNewChat(); await settle(); }
  else if (SCENARIO === "before_answer") { watchCatalogueOnNewChat(); leaveChats(); await answer(stale); }
  else if (SCENARIO === "first_read_brings_models") {
    const known = loadModelCatalogue(); await answer({...stale, stale: false}); await known;
    watchCatalogueOnNewChat(); leaveChats(); await answer(fresh);
  } else {
    watchCatalogueOnNewChat(); await answer(stale);          // armed
    if (SCENARIO === "leave_armed" || SCENARIO === "again") {
      leaveChats(); timers[0](); await settle();             // a cancelled timer firing anyway
    }
    if (SCENARIO === "poll_brings_models") { timers[0](); await settle(); leaveChats(); await answer(fresh); }
    if (SCENARIO === "stays") { timers[0](); await settle(); await answer(fresh); }
    if (SCENARIO === "again") {
      activeTab = "interface";
      watchCatalogueOnNewChat(); await answer(stale);
      timers[0](); await settle();                           // the first watch's timer stays dead
    }
  }
  console.log(JSON.stringify({notices, reads, pendingRequests: answers.length, scheduled, cleared,
    generation: modelCatalogue ? modelCatalogue.catalogue_generation : null}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script.replace("__SCENARIO__", scenario))
    assert {key: result[key] for key in expected} == expected
    assert result["pendingRequests"] == 0, "no catalogue request is issued beyond those answered"


@needs_node
def test_new_chat_issues_no_catalogue_request_after_leaving_during_the_close_step():
    script = FAKE_DOM + API + CATALOGUE + WATCH_ENV + WATCH + r"""
const calls = [], notices = [];
function toast(message) { notices.push(message); }
globalThis.fetch = (url) => { calls.push(url); return new Promise(() => {}); };
const location = {};
const shell = {shortname: "DEV1"};
const selectedConversation = {conversation_id: "cv_old"};
const newChat = {disabled: false, textContent: "＋ Chat"};
const configure = {disabled: false};
let closed;
const chatCloseForSwitch = () => new Promise((resolve) => { closed = () => resolve(true); });
const chatWithShellRelease = (run) => run();
const chatCreateConversation = async () => { calls.push("create"); return {conversation_id: "cv_1"}; };
const chatHash = (shortname, id) => `interface/${shortname}/${id}`;
const chatBusyToast = (error) => { throw error; };
""" + NEW_CHAT + r"""
(async () => {
  const clicked = newChat.onclick();     // waits on closing the previous chat
  leaveChats();                          // the operator goes to Shells meanwhile
  closed();
  await clicked;
  console.log(JSON.stringify({calls, notices}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    assert run_js(script) == {"calls": ["create"], "notices": []}


DRAWER_HELPER = between("const DRAWER_FOCUSABLE", "// The operator's settings drawer")


@needs_node
def test_closing_the_drawer_releases_catalogue_listeners_and_pending_paints():
    script = FAKE_DOM + API + QUOTA_HELPERS + CATALOGUE + TOKENS + MODELS + DRAWER_HELPER + r"""
globalThis.document = {body: el("body"), activeElement: null};
function toast() {}
let hold = false;
const held = [];
const payload = (url) => url.startsWith("/api/models")
  ? {catalogue_generation: "g1", stale: false, fetched_at: new Date().toISOString(), harnesses: {}}
  : {providers: [{provider: "anthropic", status: "ok", captured_at: new Date().toISOString(),
      windows: [{window_kind: "weekly", used_percent: 5}]}]};
globalThis.fetch = (url) => new Promise((resolve) => {
  const deliver = () => resolve({ok: true, json: async () => payload(url)});
  if (hold) held.push(deliver); else deliver();
});
const settle = async () => { for (let i = 0; i < 6; i++) await tick(); };
const sections = [
  {id: "drawer-tokens", label: "Tokens", render: renderDrawerTokens},
  {id: "drawer-models", label: "Models", render: renderDrawerModels},
];
const open = () => openDrawer({title: "Settings", sections});
const texts = (overlay) => all(overlay, (n) => n.className === "drawer-mount")
  .map((mount) => text(mount.children[0]).split(" · ")[0]);
(async () => {
  // 100 open/close cycles against one unchanged cached generation.
  let peak = 0;
  for (let i = 0; i < 100; i++) {
    const close = open();
    await settle();
    peak = Math.max(peak, modelCatalogueListeners.size);
    close();
  }
  const afterCycles = modelCatalogueListeners.size;

  // Close while both opening reads are still out, then let them answer.
  hold = true;
  const close = open();
  const overlay = document.body.children[0];
  const whileOpen = {texts: texts(overlay), listeners: modelCatalogueListeners.size};
  close();
  for (const deliver of held) deliver();
  await settle();
  // A later adoption elsewhere must not reach the closed section either.
  hold = false;
  globalThis.fetch = async () => ({ok: true, json: async () => ({catalogue_generation: "g2",
    stale: true, stale_reason: "ttl", fetched_at: "2020-01-01T00:00:00.000Z", harnesses: {}})});
  modelCatalogue = null;
  await loadModelCatalogue();
  console.log(JSON.stringify({peak, afterCycles, whileOpen, afterClose: texts(overlay),
    listeners: modelCatalogueListeners.size, detached: document.body.children.length}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    assert run_js(script) == {
        "peak": 1, "afterCycles": 0,
        "whileOpen": {"texts": ["Loading…", "Loading…"], "listeners": 1},
        "afterClose": ["Loading…", "Loading…"],
        "listeners": 0, "detached": 0,
    }


@needs_node
def test_models_section_never_paints_a_superseded_response():
    script = FAKE_DOM + API + CATALOGUE + MODELS + r"""
const calls = [], answers = [];
function toast() {}
globalThis.fetch = (url) => {
  calls.push(url);
  return new Promise((resolve) => answers.push((catalog) => resolve({ok: true, json: async () => catalog})));
};
const settle = async () => { for (let i = 0; i < 5; i++) await tick(); };
const now = new Date().toISOString();
const old = {catalogue_generation: "g1", stale: true, stale_reason: "ttl",
  fetched_at: "2020-01-01T00:00:00.000Z", refresh_completed_at: "2020-01-01T00:00:00.000Z", harnesses: {}};
const fresh = (generation) => ({catalogue_generation: generation, stale: false,
  fetched_at: now, refresh_completed_at: now, harnesses: {}});
const shown = (mount) => ({age: mount.children[0].textContent.split(" · ")[0],
  state: mount.children[1].textContent});
(async () => {
  // Refresh is pressed while the opening read is still out, and answers first.
  const first = el("div");
  renderDrawerModels(first);                       // answers[0]: the opening read
  const button = all(first, (n) => n.tagName === "BUTTON")[0];
  const refreshing = button.onclick();             // answers[1]: the refresh
  answers[1](fresh("g2")); await refreshing; await settle();
  const afterRefresh = shown(first);
  answers[0](old); await settle();                 // the opening read lands late
  const afterLateRead = shown(first);

  // Reopen: a new section paints the stale answer it got, then follows a
  // refresh that some other view completes.
  first.isConnected = false;
  const second = el("div");
  renderDrawerModels(second);                      // answers[2]
  answers[2]({...old, catalogue_generation: "g2"}); await settle();
  const reopened = shown(second);
  const elsewhere = loadModelCatalogue(true);      // answers[3]
  answers[3]({...fresh("g3"), refresh_completed_at: new Date(Date.now() + 1000).toISOString()});
  await elsewhere; await settle();
  console.log(JSON.stringify({calls, afterRefresh, afterLateRead, reopened,
    afterElsewhere: shown(second), closedSectionUntouched: shown(first),
    generation: modelCatalogue.catalogue_generation}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script)
    current = {"age": "Fetched just now", "state": "Current"}
    assert result["afterRefresh"] == current
    assert result["afterLateRead"] == current, "a late opening read must not undo the refresh"
    assert result["reopened"]["state"] == "Stale — the cache is older than its time-to-live"
    assert result["afterElsewhere"] == current
    assert result["closedSectionUntouched"] == current
    assert result["generation"] == "g3"


@needs_node
def test_configure_refresh_ignores_a_superseded_catalogue_response():
    script = FAKE_DOM + API + CATALOGUE + r"""
const CHAT_HARNESS_DEFAULT_VALUE = "__sc_harness_default__";
const CHAT_HARNESSES_FROM_SERVER = () => ["codex"];
const chatHarnessUnavailableReason = () => "";
const answers = [], painted = [];
function toast() {}
globalThis.fetch = () => new Promise((resolve) =>
  answers.push((catalog) => resolve({ok: true, json: async () => catalog})));
function chatModelOptions(select, catalog, harness) {
  painted.push((catalog.harnesses[harness].models).map((model) => model.id));
  select.replaceChildren(el("option", {value: ""}));
}
function chatModelDropdown(select) { return {root: el("div", {}, select), refresh() {}}; }
function renderNativeOptionControl(select) {
  select.replaceChildren(el("option", {value: ""}));
  return {disabled: false, requiresConfirmation: false, native: true, selected: null, guidance: ""};
}
const catalogue = (generation, at, ...ids) => ({catalogue_generation: generation, stale: false,
  fetched_at: at, refresh_completed_at: at, harnesses: {codex: {models: ids.map((id) => ({id}))}}});
""" + RENDER_NEW + r"""
(async () => {
  const older = catalogue("g1", "2026-01-01T00:00:00.000000+00:00", "gpt-old");
  const newer = catalogue("g2", "2026-01-02T00:00:00.000000+00:00", "gpt-old", "gpt-new");
  const first = loadModelCatalogue(); answers[0](older); await first;
  const second = loadModelCatalogue(); answers[1](newer); await second;   // the page now holds g2
  const host = el("div");
  await chatRenderNew(host, {flavor: "dev", display_name: "Dev"},
    {flavors: {dev: [{harness: "codex", is_default: true, model: "gpt-old"}]}, harness_status: {}},
    modelCatalogue);
  const button = all(host, (n) => n.className === "chat-refresh-models")[0];
  const note = all(host, (n) => n.className === "chat-refresh-note")[0];
  const refreshing = button.onclick();
  answers[2](older);                              // a superseded generation answers the refresh
  await refreshing;
  console.log(JSON.stringify({painted, note: note.textContent,
    generation: modelCatalogue.catalogue_generation}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script)
    assert result["generation"] == "g2"
    assert result["painted"] == [["gpt-old", "gpt-new"], ["gpt-old", "gpt-new"]], \
        "the pickers repaint from the page's catalogue, not the superseded answer"
    assert result["note"] == "Models refreshed."


@needs_node
def test_failed_refresh_keeps_the_age_of_the_last_successful_fetch():
    script = FAKE_DOM + API + CATALOGUE + MODELS + r"""
const responses = [];
function toast() {}
globalThis.fetch = async () => ({ok: true, json: async () => responses.shift()});
const threeDays = new Date(Date.now() - 3 * 864e5).toISOString();
const good = {catalogue_generation: "g1", stale: false, fetched_at: threeDays,
  refresh_completed_at: threeDays, harnesses: {}};
// What the server returns when the fetch fails: the old catalogue, a new
// completion time, `stale` and the error.
const failed = {...good, stale: true, stale_reason: "ttl", error: "catalog offline",
  refresh_completed_at: new Date().toISOString()};
responses.push(good, failed);
(async () => {
  const mount = el("div");
  renderDrawerModels(mount);
  await tick(); await tick();
  const lines = () => mount.children.slice(0, 3).map((node) => node.textContent.split(" · ")[0]);
  const before = lines();
  await all(mount, (n) => n.tagName === "BUTTON")[0].onclick();
  console.log(JSON.stringify({before, after: lines(),
    noAttempt: catalogueFreshness(good).attempt,
    undated: catalogueFreshness({...failed, refresh_completed_at: null}).attempt}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script)
    assert result["before"] == ["Fetched 3 d ago", "Current", ""]
    assert result["after"] == ["Fetched 3 d ago",
                               "Stale — the cache is older than its time-to-live",
                               "Last refresh failed just now: catalog offline"]
    assert result["noAttempt"] == ""
    assert result["undated"] == "Last refresh failed: catalog offline"


# ── Engine section ────────────────────────────────────────────────────────────

HOST_OPS = {
    "update": {"cli": "./sc update", "stops_engine": True,
               "ends_sessions": "browser", "takes_effect": "now"},
    "restart": {"cli": "./sc restart", "stops_engine": True,
                "ends_sessions": "browser", "takes_effect": "now"},
    "update-harnesses": {"cli": "./sc update-harnesses", "stops_engine": False,
                         "ends_sessions": "none", "takes_effect": "now"},
}
DOCKER_OPS = {
    "update": {**HOST_OPS["update"], "ends_sessions": "all"},
    "restart": {**HOST_OPS["restart"], "ends_sessions": "all"},
    "update-harnesses": {**HOST_OPS["update-harnesses"], "takes_effect": "next_restart"},
}
RUNS = {op: f"Runs {facts['cli']} on the host." for op, facts in HOST_OPS.items()}
STOPS = "The engine stops while this runs. This page reconnects when it returns."
FAILED_UPDATE = "A failed update leaves the engine stopped. Recover with ./sc launch."


@needs_node
def test_confirmation_text_follows_the_ops_facts():
    script = ENGINE + r"""
const HOST = __HOST__, DOCKER = __DOCKER__;
const view = (liveSessions) => ({liveSessions, recoveryCli: "./sc launch"});
const live = {count: 4, browser: 1, indeterminate: 0};
const lines = (ops, op, liveSessions) => engineConfirmLines(op, ops[op], view(liveSessions));
console.log(JSON.stringify({
  hostUpdate: lines(HOST, "update", live),
  hostRestart: lines(HOST, "restart", live),
  hostHarness: lines(HOST, "update-harnesses", live),
  dockerUpdate: lines(DOCKER, "update", live),
  dockerRestart: lines(DOCKER, "restart", {count: 4, browser: 1, indeterminate: 2}),
  dockerHarness: lines(DOCKER, "update-harnesses", live),
  hostRestartNoCount: lines(HOST, "restart", null),
  dockerRestartNoCount: lines(DOCKER, "restart", null),
  noRecovery: engineConfirmLines("update", HOST.update, {liveSessions: live, recoveryCli: null}),
}));
"""
    result = run_js(script.replace("__HOST__", json.dumps(HOST_OPS))
                    .replace("__DOCKER__", json.dumps(DOCKER_OPS)))
    browser = "Browser chats end; terminal sessions keep running. 1 browser chat live now."
    assert result == {
        "hostUpdate": [RUNS["update"], STOPS, browser, FAILED_UPDATE],
        "hostRestart": [RUNS["restart"], STOPS, browser],
        "hostHarness": [RUNS["update-harnesses"]],
        "dockerUpdate": [RUNS["update"], STOPS, "All live sessions end. 4 sessions live now.",
                         FAILED_UPDATE],
        "dockerRestart": [RUNS["restart"], STOPS, "All live sessions end. 4 sessions live now.",
                          "2 more harness processes could not be attributed."],
        "dockerHarness": [RUNS["update-harnesses"],
                          "The change takes effect at the next restart; "
                          "the running engine is unchanged until then."],
        "hostRestartNoCount": [RUNS["restart"], STOPS,
                               "Browser chats end; terminal sessions keep running. "
                               "The live count is unavailable."],
        "dockerRestartNoCount": [RUNS["restart"], STOPS,
                                 "All live sessions end. The live count is unavailable."],
        "noRecovery": [RUNS["update"], STOPS, browser,
                       "A failed update leaves the engine stopped."],
    }


@needs_node
def test_engine_stopping_operations_need_the_name_typed_and_others_a_plain_confirm():
    script = FAKE_DOM + ENGINE + r"""
const HOST = __HOST__;
let modal = null, closes = 0;
function openActionModal(options) { modal = options; return () => { closes += 1; }; }
const view = {liveSessions: null, recoveryCli: "./sc launch"};
(async () => {
  const out = {};
  for (const [op, text, expected] of [["restart", "restart", true], ["update", " update ", true],
                                      ["restart", "RESTART", null], ["update-harnesses", null, true]]) {
    const answer = engineConfirm(op, "Label " + op, HOST[op], view);
    const input = all(modal.bodyNode, (n) => n.tagName === "INPUT")[0] || null;
    const row = {title: modal.title, typed: Boolean(input), initiallyDisabled: modal.actionNode.disabled,
      danger: modal.actionNode.className, prompt: input ? input.ariaLabel : null,
      paragraphs: all(modal.bodyNode, (n) => n.tagName === "P").length};
    if (input) { input.value = text; input.oninput(); }
    row.afterTyping = modal.actionNode.disabled;
    modal.actionNode.onclick();              // ignored while disabled
    if (expected === null) modal.dismissNode.onclick();
    row.answer = await answer;
    out[op + ":" + text] = row;
  }
  console.log(JSON.stringify({out, closes}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script.replace("__HOST__", json.dumps(HOST_OPS)))
    assert result["closes"] == 4
    out = result["out"]
    assert out["restart:restart"] == {
        "title": "Label restart", "typed": True, "initiallyDisabled": True,
        "danger": "act primary danger", "prompt": "Type restart to confirm",
        "paragraphs": 3, "afterTyping": False, "answer": True}
    assert out["update: update "]["answer"] is True and out["update: update "]["paragraphs"] == 4
    assert out["restart:RESTART"]["afterTyping"] is True
    assert out["restart:RESTART"]["answer"] is False
    assert out["update-harnesses:null"] == {
        "title": "Label update-harnesses", "typed": False, "initiallyDisabled": False,
        "danger": "act primary", "prompt": None, "paragraphs": 1,
        "afterTyping": False, "answer": True}


ENGINE_HARNESS = FAKE_DOM + API + ENGINE + r"""
const SERVICE = "http://127.0.0.1:8857";
const HOST = __HOST__;
const finished = (op, code, startedAt) => ({op, state: "finished", cli: HOST[op].cli, pid: 7,
  started_at: startedAt, finished_at: startedAt, exit_code: code, ok: code === 0,
  log: "x.log", detach: "session", error: null});
const running = (op, startedAt) => ({...finished(op, null, startedAt), state: "running",
  finished_at: null, ok: null});
const server = {
  health: true, route: true, serviceUp: true, post: null, defaults: null, versions: null,
  check: null, discoveryRead: null, authRead: null, statusRead: null, healthRead: null,
  discovery: {port: 8857, url: SERVICE, up: true, up_source: "probe", runtime: "host",
    ops: HOST, recovery_cli: "./sc launch", start_cli: "./sc launch"},
  status: {ok: true, service: "engine-ops", runtime: "host", ops: HOST, recovery_cli: "./sc launch",
    running: false, operation: finished("update-harnesses", 0, "2026-01-01T00:00:00Z"),
    log_tail: "old log", log_truncated: false, log_tail_limit: 16384,
    engine_ref: "abc123", live_sessions: {count: 3, browser: 1, indeterminate: 0}},
  auth: {ok: true, pinned: true, gui_origin: "http://127.0.0.1:8837", enrolled: true,
    signed_in: true, user: {user_id: 1, username: "operator"},
    session: {id: "s1", device: "desk", current: true}, retry_after: 0,
    setup_cli: "./sc auth user add <username>"},
};
const serviceRequests = [], apiRequests = [], notices = [], navigations = [];
globalThis.location = {origin: "http://127.0.0.1:8837", hostname: "127.0.0.1",
  pathname: "/", search: "", hash: "#shells",
  assign: (url) => { navigations.push(url); }};
let ticks = 0, onTick = null, confirmAnswer = true, confirms = [];
function toast(message) { notices.push(message); }
async function loadModelCatalogue() {
  return {verification: {harnesses: {claude: {observed_version: "2.1.0"}}}};
}
engineConfirm = async (op, label, facts, view) => { confirms.push(op); return confirmAnswer; };
const realSetTimeout = globalThis.setTimeout;
globalThis.setTimeout = (fn, ms) => {
  if (ms !== ENGINE_FOLLOW_MS) return realSetTimeout(fn, ms);
  ticks += 1; if (onTick) onTick(ticks); Promise.resolve().then(fn);
};
const json = (status, data) => {
  const response = {ok: status >= 200 && status < 300, status,
    statusText: String(status), json: async () => data};
  response.clone = () => response;
  return response;
};
const SIGN_IN_REQUIRED = {error: {code: "sign_in_required", message: "sign in", details: {}}};
globalThis.fetch = async (url, init = {}) => {
  if (url.startsWith(SERVICE)) {
    const path = url.slice(SERVICE.length);
    serviceRequests.push({path, method: init.method || "GET", credentials: init.credentials,
      headers: Object.keys(init.headers || {}), body: init.body ?? null});
    if (!server.serviceUp) throw new TypeError("Failed to fetch");
    if (path === "/auth/status") return server.authRead ? server.authRead(init) : json(200, server.auth);
    if (!server.auth.signed_in) return json(401, SIGN_IN_REQUIRED);
    if (path === "/status") return server.statusRead ? server.statusRead(init) : json(200, server.status);
    return server.post(path, init);
  }
  apiRequests.push(url);
  if (!server.health) throw new TypeError("Failed to fetch");
  if (url === "/api/health") return server.healthRead ? server.healthRead(init) : json(200, {ok: true});
  if (url === "/api/engine-ops")
    return server.discoveryRead ? server.discoveryRead(init)
      : server.route ? json(200, server.discovery) : json(404, {error: "not found"});
  if (url === "/api/engine-ops/update-check") return server.check
    ? server.check() : json(200, {state: "unknown"});
  if (url === "/api/engine-ops/harness-versions") return server.versions
    ? server.versions() : json(200, {versions: {}});
  if (url === "/api/flavor-defaults" && server.defaults) return server.defaults();
  if (url === "/api/flavor-defaults") return json(200, {harness_status: {
    claude: {installed: true, enabled: true, healthy: true},
    kimi: {installed: false, enabled: false, healthy: false}}});
  throw new Error("unexpected request " + url);
};
const settle = async () => { for (let i = 0; i < 400; i++) await new Promise((r) => setImmediate(r)); };
const snap = (mount) => {
  const [facts, harnesses, banner, last, controls] = mount.children;
  const details = all(last, (n) => n.tagName === "DETAILS")[0];
  return {
    facts: facts.children.map(text), harnesses: harnesses.children.map(text),
    banner: banner.textContent, tone: banner.className,
    last: last.children.length ? text(last.children[0]) : null,
    log: details ? {open: Boolean(details.open), summary: text(details.children[0]),
      text: text(details.children[1])} : null,
    controls: controls.children.map((row) => ({label: row.children[0].textContent,
      disabled: row.children[0].disabled, cli: row.children[1] ? text(row.children[1]) : null})),
  };
};
const press = (mount, label) => all(mount, (n) => n.tagName === "BUTTON")
  .find((button) => button.textContent === label).onclick();
const open = async () => { const mount = el("div"); renderDrawerEngine(mount); await settle(); return mount; };
const finish = (value) => console.log(JSON.stringify(value));
""".replace("__HOST__", json.dumps(HOST_OPS))

LOCAL_TIME = r" · [^·]+$"


@needs_node
def test_engine_section_shows_facts_and_enables_controls_when_the_service_answers():
    script = ENGINE_HARNESS + r"""
(async () => {
  const mount = await open();
  finish({view: snap(mount), serviceRequests, apiRequests: [...new Set(apiRequests)].sort()});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script)
    view = result["view"]
    assert view["facts"] == ["Engine ref", "abc123", "Runtime", "host"]
    assert view["harnesses"] == ["claude", "version unknown · ready", "kimi", "version unknown · not installed"]
    assert view["banner"] == "" and view["tone"] == "engine-banner"
    assert re.sub(LOCAL_TIME, "", view["last"]) == "update-harnesses — finished, exit 0"
    assert view["log"] == {"open": False, "summary": "Log tail", "text": "old log"}
    assert view["controls"] == [
        {"label": "Update engine", "disabled": False, "cli": None},
        {"label": "Restart engine", "disabled": False, "cli": None},
        {"label": "Update harnesses", "disabled": False, "cli": None},
    ]
    # The one request to the service: no headers, no body, credentials omitted.
    # Sign-in state first (no session needed), then the status that needs one.
    # Both carry the cookie and no header.
    assert result["serviceRequests"] == [
        {"path": "/auth/status", "method": "GET", "credentials": "include", "headers": [], "body": None},
        {"path": "/status", "method": "GET", "credentials": "include", "headers": [], "body": None}]
    assert result["apiRequests"] == [
        "/api/engine-ops", "/api/engine-ops/harness-versions",
        "/api/engine-ops/update-check", "/api/flavor-defaults"]


@needs_node
def test_delayed_update_badge_during_confirmation_restores_controls_on_cancel():
    script = ENGINE_HARNESS + r"""
let answerConfirm, answerCheck;
engineConfirm = () => new Promise((resolve) => { answerConfirm = resolve; });
server.check = () => new Promise((resolve) => { answerCheck = resolve; });
(async () => {
  const mount = await open();
  press(mount, "Update engine"); await settle();
  answerCheck(json(200, {state: "current", installed: "a".repeat(40),
    upstream: "a".repeat(40), branch: "main"}));
  await settle();
  const during = snap(mount).controls.map((c) => c.disabled);
  answerConfirm(false); await settle();
  finish({during, after: snap(mount).controls.map((c) => c.disabled),
    posts: serviceRequests.filter((r) => r.method === "POST").length});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    assert run_js(script) == {"during": [True, True, True],
                              "after": [False, False, False], "posts": 0}


@needs_node
def test_initial_hung_engine_read_exits_loading_and_keeps_recovery_actionable():
    script = ENGINE_HARNESS + r"""
const timer = globalThis.setTimeout;
globalThis.setTimeout = (fn, ms) => ms === ENGINE_REQUEST_MS
  ? setImmediate(fn) : timer(fn, ms);
server.discoveryRead = () => new Promise(() => {});
(async () => {
  const mount = await open();
  finish({banner: snap(mount).banner, controls: snap(mount).controls});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script)
    assert result["banner"] == (
        "Engine status did not answer. Check the engine-ops service and reopen this drawer.")
    assert all(control["disabled"] for control in result["controls"])


@needs_node
def test_explicit_surface_version_survives_old_version_endpoint():
    script = ENGINE_HARNESS + r"""
server.defaults = () => json(200, {harness_status: {claude: {installed: true,
  enabled: true, healthy: true, version: "claude 4.0.0",
  conversion: {version: "obsolete"}}}});
server.versions = () => json(404, {error: "not found"});
(async () => { const mount = await open(); finish({harnesses: snap(mount).harnesses});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    assert run_js(script)["harnesses"] == ["claude", "claude 4.0.0 · ready"]


@needs_node
@pytest.mark.parametrize("route", ["auth", "status"])
def test_initial_authority_500_shows_status_retry_without_private_error_or_post(route):
    script = ENGINE_HARNESS + r"""
const route = __ROUTE__;
const failed = () => json(500, {error: {code: "internal_error", message: "boom"}});
if (route === "auth") server.authRead = failed;
else server.statusRead = failed;
(async () => {
  const mount = await open();
  // Even a forced handler invocation cannot submit from this state.
  await press(mount, "Update engine"); await settle();
  finish({view: snap(mount), posts: serviceRequests.filter((request) =>
    request.method === "POST").length});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script.replace("__ROUTE__", json.dumps(route)))
    assert result["view"]["banner"] == (
        "Engine status could not be read (HTTP 500). Reopen the drawer to retry.")
    assert "boom" not in result["view"]["banner"]
    assert [control["disabled"] for control in result["view"]["controls"]] == [True] * 3
    assert result["posts"] == 0


@needs_node
@pytest.mark.parametrize("setup,banner,service_calls", [
    ("server.serviceUp = false;",
     "The engine-ops service is not running. Start it with ./sc launch.", 1),
    ("server.discovery = {...server.discovery, port: null, url: null, up: false,"
     " up_source: 'unallocated'};",
     "The engine-ops service is not running. Start it with ./sc launch.", 0),
    ("server.route = false;",
     "Engine controls are unavailable on this engine. Use the CLI:", 0),
])
def test_engine_controls_are_disabled_with_their_cli_when_the_service_is_absent(
    setup, banner, service_calls,
):
    script = ENGINE_HARNESS + setup + r"""
(async () => {
  const mount = await open();
  await press(mount, "Restart engine");   // a disabled button's handler never fires in a browser
  finish({view: snap(mount), posts: serviceRequests.filter((r) => r.method === "POST").length});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script)
    view = result["view"]
    assert view["banner"] == banner
    assert view["last"] is None and view["log"] is None
    assert view["controls"] == [
        {"label": "Update engine", "disabled": True, "cli": "./sc update"},
        {"label": "Restart engine", "disabled": True, "cli": "./sc restart"},
        {"label": "Update harnesses", "disabled": True, "cli": "./sc update-harnesses"},
    ]
    assert view["facts"] == ["Engine ref", "unavailable", "Runtime",
                             "unavailable" if "route" in setup else "host"]
    # Even if the handler ran, a service that is gone is re-read, never posted to.
    assert result["posts"] == 0


@needs_node
@pytest.mark.parametrize("lost_response", [False, True])
def test_restart_reconnects_after_the_engine_returns(lost_response):
    script = ENGINE_HARNESS + r"""
const LOST = __LOST__;
let installed = "claude 1.0.0";
server.versions = () => json(200, {versions: {claude: installed}});
server.post = (path) => {
  server.status = {...server.status, running: true, operation: running("restart", "2026-02-02T00:00:00Z")};
  if (LOST) throw new TypeError("Failed to fetch");
  return json(202, {started: true, operation: server.status.operation});
};
const seen = [];
(async () => {
  const mount = await open();
  onTick = (tick) => {
    seen.push(snap(mount).banner);
    if (tick === 1) { server.health = false; server.serviceUp = false; }   // engine and service go down
    if (tick === 4) {                                                      // both return, operation done
      server.health = true; server.serviceUp = true;
      installed = "claude 2.0.0";
      server.status = {...server.status, running: false, log_tail: "restart log",
        operation: finished("restart", 0, "2026-02-02T00:00:00Z")};
    }
  };
  press(mount, "Restart engine");
  await settle();
  finish({view: snap(mount), seen: [...new Set(seen)], ticks, confirms, notices,
    posts: serviceRequests.filter((r) => r.method === "POST")});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script.replace("__LOST__", json.dumps(lost_response)))
    assert result["confirms"] == ["restart"]
    assert result["posts"] == [
        {"path": "/ops/restart", "method": "POST", "credentials": "include",
         "headers": ["Content-Type"], "body": "{}"}]
    assert result["seen"] == ["Engine restarting…"]
    assert result["ticks"] == 4
    assert result["notices"] == []
    view = result["view"]
    assert view["banner"] == "restart finished." and view["tone"] == "engine-banner ok"
    assert re.sub(LOCAL_TIME, "", view["last"]) == "restart — finished, exit 0"
    assert view["log"] == {"open": False, "summary": "Log tail", "text": "restart log"}
    assert view["harnesses"][1] == "claude 2.0.0 · ready"
    assert [control["disabled"] for control in view["controls"]] == [False, False, False]


@needs_node
def test_failed_update_reports_the_stopped_engine_recovery_and_log():
    script = ENGINE_HARNESS + r"""
server.post = () => {
  server.status = {...server.status, running: true, operation: running("update", "2026-02-02T00:00:00Z")};
  return json(202, {started: true, operation: server.status.operation});
};
(async () => {
  const mount = await open();
  onTick = (tick) => {
    if (tick === 1) server.health = false;            // the review server stops and stays down
    if (tick === 3) server.status = {...server.status, running: false, log_tail: "boom\nline 2",
      log_truncated: true, operation: finished("update", 1, "2026-02-02T00:00:00Z")};
  };
  press(mount, "Update engine");
  await settle();
  finish({view: snap(mount), ticks, notices});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script)
    view = result["view"]
    assert result["ticks"] == 3 and result["notices"] == []
    assert view["banner"] == ("update did not complete (failed, exit 1). "
                              "The engine is stopped; recover with ./sc launch.")
    assert view["tone"] == "engine-banner warn"
    assert view["log"] == {"open": True, "summary": "Log tail (truncated)", "text": "boom\nline 2"}
    assert re.sub(LOCAL_TIME, "", view["last"]) == "update — failed, exit 1"


@needs_node
def test_follow_preserves_expanded_log_and_reports_finished_update_while_review_is_down():
    script = ENGINE_HARNESS + r"""
server.post = () => {
  server.status = {...server.status, running: true,
    operation: running("update", "2026-02-02T00:00:00Z")};
  return json(202, {started: true, operation: server.status.operation});
};
const seen = [];
(async () => {
  const mount = await open();
  onTick = (tick) => {
    if (tick === 1) all(mount, (n) => n.tagName === "DETAILS")[0].open = true;
    if (tick === 2) server.status = {...server.status, log_tail: "new log"};
    if (tick === 3) { server.health = false; server.status = {...server.status,
      running: false, operation: finished("update", 0, "2026-02-02T00:00:00Z")}; }
    if (tick === 9) server.health = true;
    seen.push(snap(mount));
  };
  press(mount, "Update engine"); await settle();
  finish({seen: seen.map((x) => x.banner), view: snap(mount), ticks});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script)
    assert result["ticks"] == 9
    assert any("finished; waiting for the review API" in line for line in result["seen"])
    assert result["view"]["banner"] == "update finished."
    assert result["view"]["log"]["open"] is True
    assert result["view"]["log"]["text"] == "new log"


@needs_node
def test_a_409_shows_the_running_operation_instead_of_an_error():
    script = ENGINE_HARNESS + r"""
const other = running("update", "2026-03-03T00:00:00Z");
server.post = () => json(409, {operation: other,
  error: {code: "engine_op_running", message: "engine operation update is running", details: {op: "update"}}});
const seen = [];
(async () => {
  const mount = await open();
  onTick = (tick) => {
    seen.push(snap(mount));
    if (tick === 2) server.status = {...server.status, running: false,
      operation: finished("update", 0, "2026-03-03T00:00:00Z")};
  };
  press(mount, "Update harnesses");
  await settle();
  finish({during: seen[0], view: snap(mount), notices});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script)
    assert result["notices"] == []
    during = result["during"]
    assert during["banner"] == "Engine restarting…" and during["tone"] == "engine-banner busy"
    assert during["last"].startswith("update — running")
    assert [control["disabled"] for control in during["controls"]] == [True, True, True]
    assert result["view"]["banner"] == "update finished."


@needs_node
def test_follow_switches_to_a_different_active_operation_and_reenables_controls():
    script = ENGINE_HARNESS + r"""
server.post = () => json(202, {started: true,
  operation: running("update-harnesses", "2026-08-08T00:00:00Z")});
(async () => {
  const mount = await open();
  onTick = (tick) => {
    if (tick === 1) server.status = {...server.status, running: true,
      operation: running("restart", "2026-08-08T00:00:01Z")};
    if (tick === 2) server.status = {...server.status, running: false,
      operation: finished("restart", 0, "2026-08-08T00:00:01Z")};
  };
  press(mount, "Update harnesses"); await settle();
  finish({view: snap(mount), ticks});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script)
    assert result["ticks"] == 2
    assert result["view"]["banner"] == "restart finished."
    assert [control["disabled"] for control in result["view"]["controls"]] == [False] * 3


@needs_node
@pytest.mark.parametrize("accepted", [True, False])
def test_same_second_harness_follow_refreshes_after_partial_failure_and_ignores_stale_status(accepted):
    script = ENGINE_HARNESS + r"""
const accepted = __ACCEPTED__;
const stamp = "2026-01-01T00:00:00Z"; // same as the prior completed operation
let oldRead;
let reads = 0;
let oldVersions;
let versionReads = 0;
server.versions = () => {
  versionReads += 1;
  if (versionReads === 1) return new Promise((resolve) => { oldVersions = resolve; });
  return json(200, {versions: {claude: "claude 3.0.0"}});
};
server.defaults = () => {
  reads += 1;
  if (reads === 1) return new Promise((resolve) => { oldRead = resolve; });
  return json(200, {harness_status: {claude: {installed: true, enabled: true,
    healthy: false, unavailable_reason: "needs attention", conversion: {version: "stale"}}}});
};
server.post = () => {
  server.status = {...server.status, running: true, operation: running("update-harnesses", stamp)};
  return json(202, accepted ? {started: true, operation: server.status.operation} : {started: true});
};
(async () => {
  const mount = await open();
  onTick = (tick) => {
    if (tick === 2) server.status = {...server.status, running: false,
      operation: finished("update-harnesses", 1, stamp)};
  };
  press(mount, "Update harnesses");
  press(mount, "Update harnesses"); // stale DOM handler also sees the in-flight guard
  await settle();
  const after = snap(mount);
  oldRead(json(200, {harness_status: {claude: {installed: true, enabled: true, healthy: true}}}));
  oldVersions(json(200, {versions: {claude: "claude 2.0.0"}}));
  await settle();
  finish({after, final: snap(mount), reads, versionReads, ticks,
    posts: serviceRequests.filter((r) => r.method === "POST").length});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script.replace("__ACCEPTED__", json.dumps(accepted)))
    assert result["posts"] == 1 and result["ticks"] == 2
    assert result["reads"] == result["versionReads"] == 2
    assert result["after"]["banner"] == "update-harnesses did not complete (failed, exit 1)."
    assert result["final"]["harnesses"] == ["claude", "claude 3.0.0 · needs attention"]


@needs_node
@pytest.mark.parametrize("op,label", [("update", "Update engine"),
                                      ("update-harnesses", "Update harnesses")])
def test_lost_update_post_reply_follows_without_replay_even_during_review_downtime(op, label):
    script = ENGINE_HARNESS + r"""
const op = __OP__, label = __LABEL__;
let installed = "claude 1.0.0";
server.versions = () => json(200, {versions: {claude: installed}});
server.post = () => {
  server.status = {...server.status, running: true, operation: running(op, "2026-06-06T00:00:00Z")};
  throw new TypeError("reply lost");
};
(async () => {
  const mount = await open();
  const seen = [];
  onTick = (tick) => {
    seen.push(snap(mount).banner);
    if (tick === 1) server.health = false;
    if (tick === 3) { server.health = true; installed = "claude 2.0.0";
      server.status = {...server.status, running: false,
      operation: finished(op, 0, "2026-06-06T00:00:00Z")}; }
  };
  press(mount, label);
  await settle();
  finish({view: snap(mount), seen, posts: serviceRequests.filter((r) => r.method === "POST").length,
    ticks});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script.replace("__OP__", json.dumps(op))
                    .replace("__LABEL__", json.dumps(label)))
    assert result["posts"] == 1 and result["ticks"] == 3
    assert result["view"]["banner"] == f"{op} finished."
    assert result["view"]["harnesses"][1] == "claude 2.0.0 · ready"
    assert not any("did not start" in banner for banner in result["seen"])


@needs_node
def test_docker_harness_update_completion_says_activation_waits_for_restart():
    script = ENGINE_HARNESS + r"""
const docker = __DOCKER__;
server.status = {...server.status, runtime: "docker", ops: docker};
server.discovery = {...server.discovery, runtime: "docker", ops: docker};
server.versions = () => json(200, {versions: {claude: "claude 1.0.0"}});
server.post = () => {
  server.status = {...server.status, running: true,
    operation: running("update-harnesses", "2026-07-07T00:00:00Z")};
  return json(202, {started: true, operation: server.status.operation});
};
(async () => {
  const mount = await open();
  onTick = () => { server.status = {...server.status, running: false,
    operation: finished("update-harnesses", 0, "2026-07-07T00:00:00Z")}; };
  press(mount, "Update harnesses"); await settle();
  finish({banner: snap(mount).banner, runtime: snap(mount).facts[3],
    harnesses: snap(mount).harnesses});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script.replace("__DOCKER__", json.dumps(DOCKER_OPS)))
    assert result == {"banner": "update-harnesses finished. It takes effect at the next restart.",
                      "runtime": "docker", "harnesses": ["claude", "claude 1.0.0 · ready",
                                                          "kimi", "version unknown · not installed"]}


@needs_node
def test_hung_harness_post_is_bounded_and_does_not_repeat_the_operation():
    script = ENGINE_HARNESS + r"""
const timer = globalThis.setTimeout;
globalThis.setTimeout = (fn, ms) => ms === ENGINE_REQUEST_MS
  ? setImmediate(fn) : timer(fn, ms);
let aborts = 0;
server.post = (_path, init) => new Promise((_resolve, reject) => {
  init.signal.addEventListener("abort", () => { aborts += 1;
    reject(new DOMException("aborted", "AbortError")); }, {once: true});
});
(async () => {
  const mount = await open();
  press(mount, "Update harnesses");
  await settle();
  finish({view: snap(mount), posts: serviceRequests.filter((r) => r.method === "POST").length,
    ticks, aborts});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script)
    assert result["posts"] == 1 and result["ticks"] == 5 and result["aborts"] == 1
    assert result["view"]["banner"] == (
        "Could not confirm whether update-harnesses started. "
        "Check the operation status before trying again.")


@needs_node
@pytest.mark.parametrize("stage", ["fetch", "body"])
def test_eight_hung_status_reads_are_aborted_then_one_accepted_update_recovers(stage):
    script = ENGINE_HARNESS + r"""
const stage = __STAGE__;
const timer = globalThis.setTimeout;
globalThis.setTimeout = (fn, ms) => ms === ENGINE_REQUEST_MS
  ? setImmediate(fn) : timer(fn, ms);
let active = false, hung = false, aborts = 0, outstanding = 0;
const pending = (signal) => new Promise((_resolve, reject) => {
  outstanding += 1;
  signal.addEventListener("abort", () => { aborts += 1; outstanding -= 1;
    reject(new DOMException("aborted", "AbortError")); }, {once: true});
});
server.statusRead = (init) => {
  if (!hung) return json(200, server.status);
  if (stage === "fetch") return pending(init.signal);
  return {...json(200, {}), json: () => pending(init.signal)};
};
server.post = () => {
  active = true;
  server.status = {...server.status, running: true,
    operation: running("update-harnesses", "2026-09-09T00:00:00Z")};
  return json(202, {started: true, operation: server.status.operation});
};
(async () => {
  const mount = await open();
  onTick = (tick) => {
    hung = active && tick <= 8;
    if (tick === 9) server.status = {...server.status, running: false,
      operation: finished("update-harnesses", 0, "2026-09-09T00:00:00Z")};
  };
  press(mount, "Update harnesses"); await settle();
  finish({aborts, outstanding, ticks, banner: snap(mount).banner,
    posts: serviceRequests.filter((r) => r.method === "POST").length});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script.replace("__STAGE__", json.dumps(stage)))
    assert result == {"aborts": 8, "outstanding": 0, "ticks": 9,
                      "banner": "update-harnesses finished.", "posts": 1}


@needs_node
@pytest.mark.parametrize("route", ["discovery", "auth"])
@pytest.mark.parametrize("stage", ["fetch", "body"])
def test_initial_nested_reads_abort_transport_or_body(route, stage):
    script = ENGINE_HARNESS + r"""
const route = __ROUTE__, stage = __STAGE__;
const timer = globalThis.setTimeout;
globalThis.setTimeout = (fn, ms) => ms === ENGINE_REQUEST_MS
  ? setImmediate(fn) : timer(fn, ms);
let aborts = 0;
const pending = (signal) => new Promise((_resolve, reject) => {
  signal.addEventListener("abort", () => { aborts += 1;
    reject(new DOMException("aborted", "AbortError")); }, {once: true});
});
const hang = (init) => stage === "fetch" ? pending(init.signal)
  : {...json(200, {}), json: () => pending(init.signal)};
if (route === "discovery") server.discoveryRead = hang;
else server.authRead = hang;
(async () => {
  const mount = await open();
  finish({aborts, banner: snap(mount).banner,
    posts: serviceRequests.filter((r) => r.method === "POST").length});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script.replace("__ROUTE__", json.dumps(route))
                    .replace("__STAGE__", json.dumps(stage)))
    assert result == {"aborts": 1, "posts": 0,
                      "banner": "Engine status did not answer. Check the engine-ops service and reopen this drawer."}


@needs_node
def test_follow_aborts_hung_health_read_then_recovers_without_repost():
    script = ENGINE_HARNESS + r"""
const timer = globalThis.setTimeout;
globalThis.setTimeout = (fn, ms) => ms === ENGINE_REQUEST_MS
  ? setImmediate(fn) : timer(fn, ms);
let aborts = 0;
server.healthRead = (init) => ticks === 1 ? new Promise((_resolve, reject) => {
  init.signal.addEventListener("abort", () => { aborts += 1;
    reject(new DOMException("aborted", "AbortError")); }, {once: true});
}) : json(200, {ok: true});
server.post = () => {
  server.status = {...server.status, running: true,
    operation: running("update-harnesses", "2026-09-10T00:00:00Z")};
  return json(202, {started: true, operation: server.status.operation});
};
(async () => {
  const mount = await open();
  onTick = (tick) => { if (tick === 2) server.status = {...server.status, running: false,
    operation: finished("update-harnesses", 0, "2026-09-10T00:00:00Z")}; };
  press(mount, "Update harnesses"); await settle();
  finish({aborts, ticks, banner: snap(mount).banner,
    posts: serviceRequests.filter((r) => r.method === "POST").length});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    assert run_js(script) == {"aborts": 1, "ticks": 2,
                              "banner": "update-harnesses finished.", "posts": 1}


@needs_node
@pytest.mark.parametrize("condition", ["unpinned", "unpinned_status", "refused"])
@pytest.mark.parametrize("review_down", [False, True])
def test_follow_uses_authoritative_pin_or_refusal_guidance(condition, review_down):
    script = ENGINE_HARNESS + r"""
const condition = __CONDITION__, reviewDown = __REVIEW_DOWN__;
server.post = () => {
  server.status = {...server.status, running: true,
    operation: running("update-harnesses", "2026-10-10T00:00:00Z")};
  return json(202, {started: true, operation: server.status.operation});
};
(async () => {
  const mount = await open();
  onTick = (tick) => {
    if (tick !== 1) return;
    if (reviewDown) server.health = false;
    if (condition === "unpinned" || condition === "unpinned_status") {
      const unpinned = {...server.auth, pinned: false, reason: "Origin pin was removed.",
        pin_cli: "./sc auth origin", setup_cli: null};
      if (condition === "unpinned") server.auth = unpinned;
      if (reviewDown || condition === "unpinned_status")
        server.statusRead = () => json(200, unpinned);
    } else if (reviewDown) server.statusRead = () =>
      json(403, {error: {code: "origin_refused", message: "wrong origin"}});
    else server.authRead = () =>
      json(403, {error: {code: "origin_refused", message: "wrong origin"}});
  };
  press(mount, "Update harnesses"); await settle();
  finish({view: snap(mount), ticks,
    posts: serviceRequests.filter((r) => r.method === "POST").length});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script.replace("__CONDITION__", json.dumps(condition))
                    .replace("__REVIEW_DOWN__", json.dumps(review_down)))
    assert result["ticks"] == 1 and result["posts"] == 1
    assert result["view"]["banner"] == (
        "Origin pin was removed. On the host, run ./sc auth origin."
        if condition.startswith("unpinned")
        else "The host authority refused this page: origin_refused: wrong origin")
    assert [control["disabled"] for control in result["view"]["controls"]] == [True] * 3


@needs_node
@pytest.mark.parametrize("route,review_down", [
    ("auth", False), ("status", False), ("status", True),
])
def test_one_transient_authority_500_does_not_end_accepted_follow(route, review_down):
    script = ENGINE_HARNESS + r"""
const route = __ROUTE__, reviewDown = __DOWN__;
const err = () => json(500, {error: {code: "internal_error", message: "boom"}});
server.post = () => {
  server.status = {...server.status, running: true,
    operation: running("update-harnesses", "2026-10-10T00:00:00Z")};
  return json(202, {started: true, operation: server.status.operation});
};
const seen = [];
(async () => {
  const mount = await open();
  onTick = (tick) => {
    seen.push(snap(mount).banner);
    if (tick === 1) {
      if (reviewDown) server.health = false;
      if (route === "auth") server.authRead = err;
      else server.statusRead = err;
    }
    if (tick === 2) {
      server.health = true; server.authRead = null; server.statusRead = null;
      server.status = {...server.status, running: false,
        operation: finished("update-harnesses", 0, "2026-10-10T00:00:00Z")};
    }
  };
  press(mount, "Update harnesses"); await settle();
  const view = snap(mount);
  finish({ticks, seen, banner: view.banner,
    disabled: view.controls.map((control) => control.disabled),
    posts: serviceRequests.filter((request) => request.method === "POST").length});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script.replace("__ROUTE__", json.dumps(route))
                    .replace("__DOWN__", json.dumps(review_down)))
    assert result["ticks"] == 2 and result["posts"] == 1
    assert result["banner"] == "update-harnesses finished."
    assert result["disabled"] == [False, False, False]
    assert not any("refused" in banner or "boom" in banner for banner in result["seen"])


@needs_node
def test_refused_or_unanswered_requests_are_reported_in_place():
    script = ENGINE_HARNESS + r"""
(async () => {
  const out = {};
  const mount = await open();
  server.post = () => json(403, {error: {code: "same_origin_required", message: "origin refused", details: {}}});
  await press(mount, "Restart engine"); await settle();
  out.refused = snap(mount).banner;
  server.post = () => json(500, {error: {code: "engine_op_start_failed", message: "no runner", details: {}}});
  await press(mount, "Update engine"); await settle();
  out.startFailed = snap(mount).banner;
  // No answer leaves acceptance uncertain for either operation.
  server.post = () => { throw new TypeError("Failed to fetch"); };
  await press(mount, "Update harnesses"); await settle();
  out.unanswered = snap(mount).banner;
  out.enabled = snap(mount).controls.map((control) => control.disabled);
  confirmAnswer = false;
  const before = serviceRequests.length;
  await press(mount, "Restart engine"); await settle();
  out.cancelledRequests = serviceRequests.length - before;
  finish({out, ticks, notices});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script)
    assert result["out"] == {
        "refused": "restart was not started: same_origin_required: origin refused",
        "startFailed": "update was not started: engine_op_start_failed: no runner",
        "unanswered": "Could not confirm whether update-harnesses started. Check the operation status before trying again.",
        "enabled": [False, False, False],
        "cancelledRequests": 0,
    }
    assert result["ticks"] == 5 and result["notices"] == []


@needs_node
def test_a_lost_request_is_uncertain_and_active_engine_keeps_waiting():
    script = ENGINE_HARNESS + r"""
(async () => {
  const mount = await open();
  server.post = () => { throw new TypeError("Failed to fetch"); };   // dropped before it arrived
  press(mount, "Restart engine"); await settle();
  const neverStarted = {banner: snap(mount).banner, ticks};
  ticks = 0;
  const close = renderDrawerEngine(mount);
  await settle();
  server.post = () => {
    server.status = {...server.status, running: true, operation: running("restart", "2026-04-04T00:00:00Z")};
    return json(202, {started: true, operation: server.status.operation});
  };
  onTick = (tick) => { if (tick === 155) close(); };
  press(mount, "Restart engine"); await settle();
  finish({neverStarted, stuck: {banner: snap(mount).banner, tone: snap(mount).tone, ticks},
    limit: 150});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = run_js(script)
    assert result["neverStarted"] == {"banner": "Could not confirm whether restart started. Check the operation status before trying again.", "ticks": 5}
    assert result["stuck"] == {"banner": "Engine restarting…",
                               "tone": "engine-banner busy", "ticks": 155}
    assert result["limit"] == 150


@needs_node
def test_closing_the_drawer_ends_the_engine_section():
    script = ENGINE_HARNESS + r"""
server.post = () => {
  server.status = {...server.status, running: true, operation: running("restart", "2026-05-05T00:00:00Z")};
  return json(202, {started: true, operation: server.status.operation});
};
(async () => {
  // Closed while an operation is being followed: the wait ends, nothing more is read or painted.
  const mount = el("div");
  const cleanup = renderDrawerEngine(mount);
  await settle();
  let atClose = null;
  onTick = (tick) => {
    if (tick === 3) { cleanup(); atClose = {service: serviceRequests.length, api: apiRequests.length}; }
  };
  press(mount, "Restart engine");
  await settle();
  const followed = {ticks, banner: snap(mount).banner,
    readsAfterClose: serviceRequests.length - atClose.service + apiRequests.length - atClose.api};

  // Closed before the opening reads answer: the section stays as it was.
  onTick = null;
  const second = el("div");
  renderDrawerEngine(second)();
  await settle();
  finish({followed, second: {banner: snap(second).banner, harnesses: snap(second).harnesses},
    cleanupIsAFunction: typeof cleanup === "function"});
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    assert run_js(script) == {
        "followed": {"ticks": 3, "banner": "Engine restarting…", "readsAfterClose": 0},
        "second": {"banner": "Loading…", "harnesses": []},
        "cleanupIsAFunction": True,
    }


TOAST = between("// A sticky toast stays until", "function setStatus(")


@needs_node
def test_new_models_notice_stays_until_its_close_button_is_clicked():
    # The announcement is too valuable to time out: it asks for a sticky toast.
    assert 'toast(`New models available!\\n${added.join("\\n")}`, { sticky: true })' in CATALOGUE
    script = FAKE_DOM + TOAST + r"""
const timers = [];
globalThis.setTimeout = (fn, ms) => { timers.push(ms); return timers.length; };
FakeElement.prototype.prepend = function (node) { this.children.unshift(node); node.parentElement = this; };
FakeElement.prototype.classList = null;
const body = new FakeElement("body");
globalThis.document = {body};
const withClassList = (node) => { node.classList = {add: (c) => { node.className += " " + c; }}; return node; };
const realEl = el;
el = (...args) => withClassList(realEl(...args));
toast("plain notice");
toast("New models available!\ncodex: b", {sticky: true});
const [plain, sticky] = body.children;
const close = sticky.children.find((node) => node.className === "toast-close");
const before = body.children.length;
close.onclick();
console.log(JSON.stringify({timers: timers.length, before, after: body.children.length,
  left: body.children.map(text), stickyClass: sticky.className, label: close.ariaLabel}));
"""
    result = run_js(script.replace("function el(", "let el = function (", 1))
    assert result == {"timers": 1, "before": 2, "after": 1, "left": ["plain notice"],
                      "stickyClass": "toast toast-sticky", "label": "Dismiss"}
    assert ".toast-close:hover" in STYLE
