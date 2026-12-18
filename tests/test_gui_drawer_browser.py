"""Real DOM regression for the Engine drawer; all network and verbs are stubbed."""

import contextlib
import json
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

# Browser start-up and the drawer scenario get separate budgets. On GitHub
# runners the first test in a shard to start a real Chromium is slow and
# varies: one run took 45 s just to open its page and was still navigating
# to the local fixture file when a 60 s setup budget ran out, while later
# Chromium tests in the same shard take 1.5-4 s and this scenario alone runs
# well under 1 s. Setup gets 120 s, about twice the slowest start seen; the
# scenario keeps its own tight limits.
SETUP_MS = 120_000     # node + Playwright load, launch, page, navigation, first paint
SCENARIO_MS = 20_000   # every drawer step after setup, together
STEP_MS = 4_000        # each drawer step: a click, a repaint, an evaluate
CLOSE_MS = 5_000       # browser.close()
# The outer limit only catches a driver that stops answering; every slow or
# failed phase above reports itself, by name, before this is reached.
DRIVER_S = (SETUP_MS + SCENARIO_MS + CLOSE_MS) / 1000 + 15


def stop(proc):
    """End the driver's own process group and collect what it printed.

    SIGTERM first: Playwright then closes the Chromium it launched, which runs
    in its own session that a signal to this group never reaches. SIGKILL if
    the driver does not exit in time. Nothing outside the group is signalled.
    """
    for sig in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, sig)
        try:
            return proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            continue
    return "", "(driver output unavailable: its pipes stayed open after SIGKILL)"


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
const t0 = Date.now();
const elapsed = () => Date.now() - t0;
// Progress is written as it happens (stderr writes to a pipe are synchronous
// on Linux), so even a driver killed from outside names the step it was in.
const note = (text) => process.stderr.write(`[${elapsed()}ms] ${text}\n`);
const [playwright, executablePath, url, budgets] = process.argv.slice(1);
const {setupMs, scenarioMs, stepMs, closeMs} = JSON.parse(budgets);
// Runs one named phase. The timer is a backstop for calls Playwright does not
// bound itself (evaluate, newPage, close); where Playwright has a timeout it
// gets the same bound and fires first, so its call log is what fails.
const within = async (label, ms, work) => {
  let timer;
  try {
    return await Promise.race([work(), new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(`no answer within ${ms}ms`)), ms + 1000);
    })]);
  } catch (error) {
    if (error instanceof Error) error.message = `${label}: ${error.message}`;
    throw error;
  } finally { clearTimeout(timer); }
};
const assert = require('node:assert/strict');
const {chromium} = require(playwright);
note('playwright loaded');
(async () => {
  const setupLeft = () => setupMs - elapsed();
  let browser, page, failed = false;
  const errors = [];
  try {
    const setup = (label, run) => {
      const ms = setupLeft();
      if (ms <= 0) throw new Error(`setup: ${label}: setup budget of ${setupMs}ms spent`);
      note(`setup: ${label}`);
      return within(`setup: ${label}`, ms, () => run(ms));
    };
    browser = await setup('launch Chromium', ms => chromium.launch({executablePath, headless: true, timeout: ms}));
    page = await setup('open page', () => browser.newPage());
    page.on('pageerror', error => errors.push(String(error)));
    await setup('load drawer fixture', ms => page.goto(url, {timeout: ms}));
    // The first painted frame lays out text and starts the compositor, so
    // that cold-start cost lands here and not in the first drawer step.
    await setup('first painted frame', () => page.evaluate(() => document.fonts.ready.then(
      () => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))))));
    const scenarioStart = elapsed();
    note(`setup done in ${scenarioStart}ms`);
    page.setDefaultTimeout(stepMs);
    const step = (label, run) => {
      const ms = Math.min(stepMs, scenarioMs - (elapsed() - scenarioStart));
      if (ms <= 0) throw new Error(`${label}: scenario budget of ${scenarioMs}ms spent`);
      note(`step: ${label}`);
      return within(label, ms, () => run(ms));
    };
    const wait = (label, predicate) => step(label, ms =>
      page.waitForFunction(predicate, null, {timeout: ms, polling: 20}));
    const click = (label, locator) => step(label, ms => locator.click({timeout: ms}));
    const evaluate = (label, script) => step(label, () => page.evaluate(script));

    await wait('initial controls enabled', () => {
      const buttons = [...document.querySelectorAll('.engine-controls button')];
      return buttons.length === 3 && buttons.every(button => !button.disabled);
    });
    await click('open update confirmation', page.locator('.engine-controls button').first());
    await step('update confirmation shown', ms =>
      page.locator('.modal-foot-start button').waitFor({timeout: ms}));
    // The delayed update check repaints controls while the confirmation is open.
    await evaluate('release delayed update check', () => {
      fixture.beforeCheck = document.querySelector('.engine-controls button');
      fixture.releaseCheck();
    });
    await wait('delayed check repaint while modal is open', () => {
      const buttons = [...document.querySelectorAll('.engine-controls button')];
      return !fixture.beforeCheck.isConnected && buttons.length === 3 &&
        buttons.every(button => button.disabled) &&
        !!document.querySelector('.modal-foot-start button');
    });
    await click('cancel update confirmation', page.locator('.modal-foot-start button'));
    await wait('controls enabled after cancel', () => {
      const buttons = [...document.querySelectorAll('.engine-controls button')];
      return buttons.length === 3 && buttons.every(button => !button.disabled);
    });
    await click('open update-harnesses confirmation', page.locator('.engine-controls button').nth(2));
    await click('confirm update-harnesses', page.locator('.modal-foot-end button'));
    await wait('operation running', () => {
      const buttons = [...document.querySelectorAll('.engine-controls button')];
      return buttons.length === 3 && buttons.every(button => button.disabled) &&
        document.querySelector('.engine-banner')?.textContent.includes('running');
    });
    await evaluate('expand log and publish progress', () => {
      fixture.logBeforePoll = document.querySelector('.engine-log');
      fixture.logBeforePoll.open = true;
      fixture.setLog('new log');
    });
    await wait('progress repaint keeps expanded log', () => {
      const log = document.querySelector('.engine-log');
      return log && log !== fixture.logBeforePoll && log.open &&
        log.querySelector('pre')?.textContent === 'new log';
    });
    await evaluate('finish operation', () => {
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
    await evaluate('close drawer', () => fixture.close());
    note(`scenario done in ${elapsed() - scenarioStart}ms`);
    console.log('drawer repaint checks passed');
  } catch (error) {
    failed = true;
    const detail = page ? await within('DOM snapshot', 2000, () => page.evaluate(() => ({
      banner: document.querySelector('.engine-banner')?.textContent,
      modal: !!document.querySelector('.modal-foot-start button'),
      confirm: document.querySelector('.modal-foot-end button')?.disabled,
      controls: [...document.querySelectorAll('.engine-controls button')].map(b => b.disabled),
      log: document.querySelector('.engine-log')?.outerHTML,
    }))).catch(e => ({unavailable: e.message})) : {};
    console.error(`${error.message || error}\nDOM: ${JSON.stringify(detail)}\npage errors: ${JSON.stringify(errors)}`);
  }
  if (browser) {
    note('closing browser');
    try { await within('browser.close', closeMs, () => browser.close()); }
    catch (error) {
      console.error(String(error));
      failed = true;
    }
  }
  note('done');
  // Exit now rather than when the last handle closes: the exit hook kills
  // anything Playwright launched that is still running.
  process.exit(failed ? 1 : 0);
})();
"""
    assert shutil.which("node") and PLAYWRIGHT.is_dir(), (
        "Chromium browser test requires Node Playwright. Run: "
        "npm install --prefix .super-coder/browser --ignore-scripts --no-audit --no-fund --package-lock=false")
    with tempfile.TemporaryDirectory() as temp:
        page = Path(temp) / "drawer.html"
        page.write_text("<!doctype html><meta charset='utf-8'><div id='drawer'></div>"
                        "<script>" + source + scenario + "</script>")
        budgets = json.dumps({"setupMs": SETUP_MS, "scenarioMs": SCENARIO_MS,
                              "stepMs": STEP_MS, "closeMs": CLOSE_MS})
        proc = subprocess.Popen([
            "node", "-e", driver, str(PLAYWRIGHT), CHROMIUM, page.as_uri(), budgets,
        ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            stdout, stderr = proc.communicate(timeout=DRIVER_S)
        except subprocess.TimeoutExpired:
            stdout, stderr = stop(proc)
            pytest.fail(f"Playwright Chromium drawer driver stopped answering after {DRIVER_S:.0f}s; "
                        f"the last step it named is still running.\nstdout={stdout[-1000:]}\n"
                        f"stderr={stderr[-4000:]}")
        finally:
            if proc.poll() is None:
                stop(proc)
    assert proc.returncode == 0, f"exit {proc.returncode}\nstderr={stderr[-4000:]}\nstdout={stdout[-1000:]}"
    assert stdout.strip() == "drawer repaint checks passed", f"stdout={stdout}\nstderr={stderr[-4000:]}"
