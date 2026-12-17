"""Real DOM regression for the Engine drawer; all network and verbs are stubbed."""

import html
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest


APP = (Path(__file__).resolve().parents[1] / ".super-coder/ui/app.js").read_text()
CHROMIUM = shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")


def between(start, end):
    begin = APP.index(start)
    return APP[begin:APP.index(end, begin)]


@pytest.mark.skipif(CHROMIUM is None, reason="Chromium is not installed")
def test_engine_drawer_cancel_and_expanded_log_survive_actual_dom_repaints():
    source = "\n".join((
        between("const el =", "const esc ="),
        between("async function api(", "// ── Session loss"),
        "function isSignInRequired() { return false; }",
        "function goToSignIn() { throw new Error('unexpected sign-in'); }",
        between("async function sessionFetch(", "// An EventSource"),
        between("let modalSequence = 0;", "// Unified edit modal"),
        between("// Engine: version facts", "// Account (spec #271)").replace(
            "const ENGINE_FOLLOW_MS = 2000;", "const ENGINE_FOLLOW_MS = 25;"),
    ))
    scenario = r"""
const service = "http://127.0.0.1:8857";
const ops = {
  update: {cli: "./sc update", stops_engine: true, takes_effect: "now"},
  restart: {cli: "./sc restart", stops_engine: true, takes_effect: "now"},
  "update-harnesses": {cli: "./sc update-harnesses", stops_engine: false, takes_effect: "now"},
};
const stamp = "2026-01-01T00:00:00Z";
const finished = (op) => ({op, state: "finished", started_at: stamp,
  finished_at: stamp, ok: true, exit_code: 0});
const running = (op) => ({op, state: "running", started_at: stamp, ok: null});
let state = {runtime: "host", ops, running: false, operation: finished("restart"),
  engine_ref: "abc123", log_tail: "old log", recovery_cli: "./sc launch"};
let releaseCheck;
const check = new Promise((resolve) => { releaseCheck = resolve; });
const reply = (data, status = 200) => ({ok: status >= 200 && status < 300,
  status, statusText: String(status), json: async () => data,
  clone() { return this; }});
window.fetch = async (url, init = {}) => {
  url = String(url);
  if (url === "/api/engine-ops") return reply({url: service, runtime: "host", ops});
  if (url === "/api/engine-ops/update-check") return check;
  if (url === "/api/engine-ops/harness-versions") return reply({versions: {claude: "2.0.0"}});
  if (url === "/api/flavor-defaults") return reply({harness_status: {
    claude: {installed: true, enabled: true, healthy: true}}});
  if (url === "/api/health") return reply({ok: true});
  if (url === service + "/auth/status") return reply({pinned: true, signed_in: true});
  if (url === service + "/status") return reply(state);
  if (url === service + "/ops/update-harnesses" && init.method === "POST") {
    state = {...state, running: true, operation: running("update-harnesses")};
    return reply({started: true, operation: state.operation}, 202);
  }
  throw new Error("unexpected fetch " + url);
};
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const controls = () => [...document.querySelectorAll(".engine-controls button")];
const result = {};
window.onerror = (message) => { result.error = String(message); };
window.onunhandledrejection = (event) => { result.error = String(event.reason); };
(async () => {
  const mount = document.getElementById("drawer");
  const close = renderDrawerEngine(mount);
  await pause(80);
  result.initial = controls().length === 3 && controls().every((button) => !button.disabled);
  controls()[0].click();
  await pause(20);
  releaseCheck(reply({state: "current", installed: "a".repeat(40),
    upstream: "a".repeat(40), branch: "main"}));
  await pause(40);
  result.disabledDuringModal = controls().every((button) => button.disabled);
  document.querySelector(".modal-foot-start button").click();
  await pause(40);
  result.enabledAfterCancel = controls().every((button) => !button.disabled);
  controls()[2].click();
  document.querySelector(".modal-foot-end button").click();
  await pause(50);
  const log = document.querySelector(".engine-log");
  log.open = true;
  state = {...state, log_tail: "new log"};
  await pause(70);
  result.expandedWhilePolling = document.querySelector(".engine-log").open;
  state = {...state, running: false, operation: finished("update-harnesses")};
  await pause(70);
  result.expandedAfterCompletion = document.querySelector(".engine-log").open;
  result.newLog = document.querySelector(".engine-log pre").textContent;
  result.enabledAfterCompletion = controls().every((button) => !button.disabled);
  close();
  document.getElementById("result").textContent = JSON.stringify(result);
})().catch((error) => {
  result.error = String(error);
  document.getElementById("result").textContent = JSON.stringify(result);
});
"""
    with tempfile.TemporaryDirectory() as temp:
        page = Path(temp) / "drawer.html"
        page.write_text("<!doctype html><meta charset='utf-8'><div id='drawer'></div>"
                        "<pre id='result'></pre><script>" + source + scenario + "</script>")
        proc = subprocess.run([
            CHROMIUM, "--headless", "--no-sandbox", "--disable-gpu",
            "--disable-background-networking", "--no-first-run",
            "--disable-dev-shm-usage", f"--user-data-dir={Path(temp) / 'profile'}",
            "--virtual-time-budget=3000", "--dump-dom", page.as_uri(),
        ], capture_output=True, text=True, timeout=25)
    assert proc.returncode == 0, proc.stderr
    found = re.search(r'<pre id="result">(.*?)</pre>', proc.stdout, re.S)
    assert found, proc.stdout[-2000:] + proc.stderr[-1000:]
    result = json.loads(html.unescape(found.group(1)))
    assert result == {"initial": True, "disabledDuringModal": True,
                      "enabledAfterCancel": True, "expandedWhilePolling": True,
                      "expandedAfterCompletion": True, "newLog": "new log",
                      "enabledAfterCompletion": True}
