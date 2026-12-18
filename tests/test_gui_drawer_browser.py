"""Real DOM regression for the Engine drawer; all network and verbs are stubbed."""

import os
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path

import pytest


APP = (Path(__file__).resolve().parents[1] / ".super-coder/ui/app.js").read_text()
PLAYWRIGHT = Path(__file__).resolve().parents[1] / ".super-coder/browser/node_modules/playwright"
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
window.fixture = {
  mount: document.getElementById("drawer"),
  releaseCheck: () => releaseCheck(reply({state: "current", installed: "a".repeat(40),
    upstream: "a".repeat(40), branch: "main"})),
  setLog: (value) => { state = {...state, log_tail: value}; },
  finish: () => { state = {...state, running: false, operation: finished("update-harnesses")}; },
};
window.fixture.close = renderDrawerEngine(window.fixture.mount);
"""
    driver = r"""
const assert = require('node:assert/strict');
const {chromium} = require(process.argv[1]);
(async () => {
  const browser = await chromium.launch({executablePath: process.argv[2], headless: true});
  let page;
  try {
    page = await browser.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(String(error)));
    await page.goto(process.argv[3]);
    const wait = async (label, predicate) => {
      try { await page.waitForFunction(predicate, null, {timeout: 4000, polling: 20}); }
      catch (error) { throw new Error(`${label}: ${error.message}`); }
    };
    await wait('initial controls enabled', () => {
      const buttons = [...document.querySelectorAll('.engine-controls button')];
      return buttons.length === 3 && buttons.every(button => !button.disabled);
    });
    await page.locator('.engine-controls button').first().click();
    await page.locator('.modal-foot-start button').waitFor({timeout: 4000});
    // The delayed update check repaints controls while the confirmation is open.
    await page.evaluate(() => {
      fixture.beforeCheck = document.querySelector('.engine-controls button');
      fixture.releaseCheck();
    });
    await wait('delayed check repaint while modal is open', () => {
      const buttons = [...document.querySelectorAll('.engine-controls button')];
      return !fixture.beforeCheck.isConnected && buttons.length === 3 &&
        buttons.every(button => button.disabled) &&
        !!document.querySelector('.modal-foot-start button');
    });
    await page.locator('.modal-foot-start button').click();
    await wait('controls enabled after cancel', () => {
      const buttons = [...document.querySelectorAll('.engine-controls button')];
      return buttons.length === 3 && buttons.every(button => !button.disabled);
    });
    await page.locator('.engine-controls button').nth(2).click();
    await page.locator('.modal-foot-end button').click();
    await wait('operation running', () => {
      const buttons = [...document.querySelectorAll('.engine-controls button')];
      return buttons.length === 3 && buttons.every(button => button.disabled) &&
        document.querySelector('.engine-banner')?.textContent.includes('running');
    });
    await page.evaluate(() => {
      fixture.logBeforePoll = document.querySelector('.engine-log');
      fixture.logBeforePoll.open = true;
      fixture.setLog('new log');
    });
    await wait('progress repaint keeps expanded log', () => {
      const log = document.querySelector('.engine-log');
      return log && log !== fixture.logBeforePoll && log.open &&
        log.querySelector('pre')?.textContent === 'new log';
    });
    await page.evaluate(() => {
      fixture.logBeforeCompletion = document.querySelector('.engine-log');
      fixture.finish();
    });
    await wait('completion repaint keeps expanded log and enables controls', () => {
      const log = document.querySelector('.engine-log');
      const buttons = [...document.querySelectorAll('.engine-controls button')];
      return log && log !== fixture.logBeforeCompletion && log.open &&
        log.querySelector('pre')?.textContent === 'new log' &&
        buttons.length === 3 && buttons.every(button => !button.disabled) &&
        document.querySelector('.engine-banner')?.textContent.includes('finished');
    });
    assert.deepEqual(errors, [], 'page errors');
    await page.evaluate(() => fixture.close());
    console.log('drawer repaint checks passed');
  } catch (error) {
    const detail = page ? await page.evaluate(() => ({
      banner: document.querySelector('.engine-banner')?.textContent,
      modal: !!document.querySelector('.modal-foot-start button'),
      controls: [...document.querySelectorAll('.engine-controls button')].map(b => b.disabled),
      log: document.querySelector('.engine-log')?.outerHTML,
    })).catch(() => ({})) : {};
    throw new Error(`${error.message}; DOM: ${JSON.stringify(detail)}`);
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    assert shutil.which("node") and PLAYWRIGHT.is_dir(), (
        "Chromium browser test requires Node Playwright. Run: "
        "npm install --prefix .super-coder/browser --ignore-scripts --no-audit --no-fund --package-lock=false")
    with tempfile.TemporaryDirectory() as temp:
        page = Path(temp) / "drawer.html"
        page.write_text("<!doctype html><meta charset='utf-8'><div id='drawer'></div>"
                        "<script>" + source + scenario + "</script>")
        proc = subprocess.Popen([
            "node", "-e", driver, str(PLAYWRIGHT), CHROMIUM, page.as_uri(),
        ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            stdout, stderr = proc.communicate(timeout=25)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            stdout, stderr = proc.communicate()
            pytest.fail(f"Playwright Chromium drawer check exceeded 25s; stdout={stdout[-1000:]}; "
                        f"stderr={stderr[-2000:]}")
    assert proc.returncode == 0, stderr + stdout
    assert stdout.strip() == "drawer repaint checks passed", stdout
