// Drives a disposable headless Chromium over the DevTools protocol for
// tests/test_chat_file_links_browser.py. No Playwright: Node's own WebSocket
// talks CDP to the system Chromium. One JSON plan in argv, one JSON report on
// stdout. The profile directory is the caller's temporary directory.
"use strict";

const { spawn } = require("node:child_process");

const plan = JSON.parse(process.argv[2]);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function launch() {
  const proc = spawn(plan.chrome, [
    "--headless=new",
    "--remote-debugging-port=0",
    `--user-data-dir=${plan.profile}`,
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-gpu",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-sync",
    "--disable-component-update",
    "--mute-audio",
    "--window-size=1280,2000",
    ...(plan.noSandbox ? ["--no-sandbox"] : []),
    "about:blank",
  ], { stdio: ["ignore", "ignore", "pipe"] });
  const ws = new Promise((resolve, reject) => {
    let log = "";
    const timer = setTimeout(() => reject(new Error(`no DevTools endpoint: ${log}`)), 30000);
    proc.stderr.on("data", (chunk) => {
      log += chunk;
      const match = log.match(/DevTools listening on (ws:\/\/\S+)/);
      if (match) { clearTimeout(timer); resolve(match[1]); }
    });
    proc.on("exit", (code) => { clearTimeout(timer); reject(new Error(`chromium exited ${code}: ${log}`)); });
  });
  return { proc, ws };
}

async function connect(url) {
  const ws = new WebSocket(url);
  await new Promise((resolve, reject) => { ws.onopen = resolve; ws.onerror = reject; });
  let seq = 0;
  const pending = new Map();
  const listeners = new Set();
  ws.onmessage = (message) => {
    const data = JSON.parse(message.data);
    if (data.id && pending.has(data.id)) {
      const { resolve, reject } = pending.get(data.id);
      pending.delete(data.id);
      if (data.error) reject(new Error(`${data.error.message} (${data.error.code})`));
      else resolve(data.result);
      return;
    }
    for (const listener of [...listeners]) listener(data);
  };
  const send = (method, params = {}, sessionId) => new Promise((resolve, reject) => {
    const id = ++seq;
    pending.set(id, { resolve, reject });
    ws.send(JSON.stringify({ id, method, params, ...(sessionId ? { sessionId } : {}) }));
  });
  const waitFor = (predicate, ms, what) => new Promise((resolve, reject) => {
    const timer = setTimeout(() => { listeners.delete(listener); reject(new Error(`timed out: ${what}`)); }, ms);
    const listener = (event) => {
      if (!predicate(event)) return;
      clearTimeout(timer);
      listeners.delete(listener);
      resolve(event);
    };
    listeners.add(listener);
  });
  return { ws, send, waitFor, listeners };
}

async function evaluate(cdp, sessionId, expression) {
  const result = await cdp.send("Runtime.evaluate", {
    expression, returnByValue: true, awaitPromise: true,
  }, sessionId);
  if (result.exceptionDetails)
    throw new Error(`page error: ${JSON.stringify(result.exceptionDetails)}`);
  return result.result.value;
}

async function settledPage(cdp, targetId) {
  const { sessionId } = await cdp.send("Target.attachToTarget", { targetId, flatten: true });
  for (let i = 0; i < 100; i += 1) {
    const state = await evaluate(cdp, sessionId,
      "location.href !== 'about:blank' && document.readyState === 'complete'");
    if (state) break;
    await sleep(100);
  }
  return sessionId;
}

const PAGE_STATE = `(() => ({
  href: location.pathname + location.search,
  status: performance.getEntriesByType("navigation")[0]?.responseStatus ?? null,
  title: document.title,
  text: (document.body?.innerText || "").slice(0, 400),
  links: [...document.querySelectorAll("a[href]")].map((a) => a.getAttribute("href")),
  openerIsNull: window.opener === null,
  images: [...document.images].map((image) => image.complete && image.naturalWidth > 0),
}))()`;

async function main() {
  const { proc, ws: wsUrl } = launch();
  const report = { clicks: [] };
  let cdp;
  try {
    cdp = await connect(await wsUrl);
    await cdp.send("Target.setDiscoverTargets", { discover: true });
    await cdp.send("Storage.setCookies", { cookies: [{
      name: plan.cookie.name, value: plan.cookie.value, url: plan.origin,
      httpOnly: true, sameSite: "Strict",
    }] });
    const { targetId: mainTarget } = await cdp.send("Target.createTarget", { url: "about:blank" });
    const { sessionId } = await cdp.send("Target.attachToTarget", { targetId: mainTarget, flatten: true });
    await cdp.send("Page.enable", {}, sessionId);
    await cdp.send("Runtime.enable", {}, sessionId);
    const errors = [];
    cdp.listeners.add((event) => {
      if (event.sessionId !== sessionId) return;
      if (event.method === "Runtime.exceptionThrown")
        errors.push(event.params.exceptionDetails.exception?.description
          || event.params.exceptionDetails.text);
      if (event.method === "Runtime.consoleAPICalled" && event.params.type === "error")
        errors.push(event.params.args.map((arg) => arg.value ?? arg.description).join(" "));
    });
    const loaded = cdp.waitFor((event) => event.method === "Page.loadEventFired"
      && event.sessionId === sessionId, 20000, "harness load");
    await cdp.send("Page.navigate", { url: `${plan.origin}/` }, sessionId);
    await loaded;
    report.render = await evaluate(cdp, sessionId, "window.harness.render()");
    report.fetchedBeforeClicks = await evaluate(cdp, sessionId,
      "performance.getEntriesByType('resource').map((entry) => new URL(entry.name).pathname)");

    for (const click of plan.clicks) {
      const point = await evaluate(cdp, sessionId,
        `window.harness.pointAt(${JSON.stringify(click.bubble)}, ${JSON.stringify(click.text)}, `
        + `${Number(click.nth || 0)})`);
      if (!point) { report.clicks.push({ ...click, error: "anchor not found" }); continue; }
      const opened = cdp.waitFor((event) => event.method === "Target.targetCreated"
        && event.params.targetInfo.type === "page"
        && event.params.targetInfo.targetId !== mainTarget, click.expect === "tab" ? 10000 : 1500,
        `new tab for ${click.text}`).catch(() => null);
      for (const type of ["mousePressed", "mouseReleased"]) {
        await cdp.send("Input.dispatchMouseEvent", {
          type, x: point.x, y: point.y, button: "left", clickCount: 1,
        }, sessionId);
      }
      const created = await opened;
      const entry = { ...click, anchorHref: point.href };
      if (created) {
        const tab = created.params.targetInfo.targetId;
        const tabSession = await settledPage(cdp, tab);
        entry.tab = await evaluate(cdp, tabSession, PAGE_STATE);
        // A link on the opened page (the miss page's project copy), clicked
        // like an operator would, in the same tab.
        if (click.follow) {
          const at = await evaluate(cdp, tabSession, `(() => {
            const node = document.querySelector(${JSON.stringify(click.follow)});
            if (!node) return null;
            const rect = node.getBoundingClientRect();
            return { x: rect.left + 4, y: rect.top + rect.height / 2 };
          })()`);
          if (at) {
            const before = entry.tab.href;
            for (const type of ["mousePressed", "mouseReleased"]) {
              await cdp.send("Input.dispatchMouseEvent", {
                type, x: at.x, y: at.y, button: "left", clickCount: 1,
              }, tabSession);
            }
            for (let i = 0; i < 100; i += 1) {
              const moved = await evaluate(cdp, tabSession,
                `location.pathname + location.search !== ${JSON.stringify(before)}`
                + " && document.readyState === 'complete'").catch(() => false);
              if (moved) break;
              await sleep(100);
            }
            entry.followed = await evaluate(cdp, tabSession, PAGE_STATE);
          } else {
            entry.followed = null;
          }
        }
        await cdp.send("Target.closeTarget", { targetId: tab });
      }
      entry.modal = await evaluate(cdp, sessionId,
        `window.harness.modalState(${click.expect === "modal"})`);
      await evaluate(cdp, sessionId, "window.harness.closeModals()");
      report.clicks.push(entry);
    }
    report.signIn = await evaluate(cdp, sessionId, "window.harness.signIn");
    report.toasts = await evaluate(cdp, sessionId, "window.harness.toasts");
    report.errors = errors;
  } finally {
    try { cdp?.ws.close(); } catch { /* already gone */ }
    proc.kill("SIGKILL");
  }
  process.stdout.write(JSON.stringify(report) + "\n");
}

main().catch((error) => {
  process.stderr.write(String(error?.stack || error) + "\n");
  process.exit(1);
});
