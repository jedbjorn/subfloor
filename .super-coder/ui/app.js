// Subfloor review UI — vanilla JS, no build step. Talks to the same-origin
// stdlib API. Read everything; edit only what the laws and freeze rules allow.

const $ = (s, r = document) => r.querySelector(s);
const el = (t, props = {}, ...kids) => {
  const n = Object.assign(document.createElement(t), props);
  for (const k of kids) n.append(k?.nodeType ? k : document.createTextNode(k ?? ""));
  return n;
};
const esc = (s) => (s ?? "").replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));

// Forgiving model search. Both sides fold to lowercase letters + digits only,
// then every whitespace-separated term of the query must appear in one of the
// folded fields: "glm 5-3 flash", "GLM5.3", and "flash glm" all reach
// ollama-cloud/glm-5.3-flash. Fields fold separately so a term never spans two.
const modelSearchFold = (value) =>
  String(value ?? "").toLowerCase().replace(/[^\p{L}\p{N}]+/gu, "");
function modelSearchHit(query, fields) {
  const terms = String(query ?? "").split(/\s+/).map(modelSearchFold).filter(Boolean);
  if (!terms.length) return true;
  const haystack = fields.map(modelSearchFold).join("|");
  return terms.every((term) => haystack.includes(term));
}

// Unified list search box — identical look + placement (first element under the
// header) on every page that filters a list (Roadmap board, Docs, Flags).
// `onq(value)` fires on each keystroke; the caller owns the persisted query
// string so the box keeps its value across re-renders.
function searchBar(placeholder, value, onq) {
  const input = el("input", { type: "text", className: "search", placeholder, value });
  input.oninput = () => onq(input.value);
  return input;
}

// Feature-less items group under this label on Docs and Flags; it always sorts
// to the BOTTOM of the grouped list (linked groups first, in their natural
// order). Array.sort is stable, so non-unlinked groups keep their order.
const UNLINKED = "— unlinked —";
const unlinkedLast = (entries) =>
  entries.sort((a, b) => (a[0] === UNLINKED ? 1 : 0) - (b[0] === UNLINKED ? 1 : 0));

// A link or image a shell wrote to a page, picture, video or PDF on disk —
// `file:///abs/path` or `/dir/abs/path` — becomes the server's
// `/api/local-file/<abs path>` route (decision #498): a browser will not follow
// `file://` from an http page, and a bare path would hit this server's own
// routes. Only the suffixes that route serves are rewritten (keep this list in
// step with `_LOCAL_FILE_TYPES` in api/server.py), so a code citation such as
// `/repo/app.py:42` still reaches the chat source viewer. A root-relative path
// needs a directory, which leaves the engine's own `/index.html` alone.
const LOCAL_FILE_SUFFIX = /\.(html?|png|jpe?g|gif|webp|avif|svg|mp4|webm|mov|pdf)$/i;
const ENGINE_PATH = /^\/(api|_sc|vendor)(\/|$)/;
function localFileRoute(url) {
  let path = url.replace(/^file:\/\/(localhost)?/i, "");
  try { path = decodeURIComponent(path); } catch { /* keep it as written */ }
  if (!path.startsWith("/") || !LOCAL_FILE_SUFFIX.test(path)) return null;
  return "/api/local-file" + path.split("/").map(encodeURIComponent).join("/");
}
// Whether a link is a disk path at all is decided on the part before any
// `#`/`?` — a `/` inside a query (`/signin.html?next=/index.html`) is not a
// directory. Then a `#` or `?` is URI syntax when the part before it is a
// served file (`report.pdf#page=2`), and part of the filename when only the
// whole is (`shots/a#1.png`).
function localFileHref(href) {
  const tailAt = href.search(/[?#]/);
  const head = tailAt < 0 ? href : href.slice(0, tailAt);
  const isFileUrl = /^file:\/\//i.test(head);
  if (!isFileUrl && (!/^\/[^/]+\/./.test(head) || ENGINE_PATH.test(head))) return href;
  const split = tailAt < 0 ? null : localFileRoute(head);
  if (split) return split + href.slice(tailAt);
  const routed = localFileRoute(href);
  if (routed) return routed;
  // A local `file:///` link to code or Markdown (`file:///repo/app.py:3`)
  // becomes its plain absolute path, which the chat source viewer opens;
  // DOMPurify would drop the `file:` URL. `file://host/…` names another
  // machine and is left as written, for DOMPurify to drop.
  if (isFileUrl && tailAt < 0) {
    const path = href.replace(/^file:\/\/(localhost)?/i, "");
    if (/^\/[^/]+\/./.test(path) && !ENGINE_PATH.test(path)) return path;
  }
  return href;
}

// Markdown → sanitized HTML via the vendored marked + DOMPurify (the same
// pipeline as dos-arch's MarkdownBlock). The hooks are global to the DOMPurify
// singleton, so they are registered exactly once. Disk links are rewritten
// before DOMPurify validates the URL (it drops `file:`), which covers raw HTML
// `<a>`/`<img>` as well as markdown. Every link but an in-app `#` anchor opens
// in a new tab with rel=noopener.
marked.setOptions({ gfm: true, breaks: true });
// `[Open](/work/out/Release review.html)`: CommonMark ends a link destination
// at the first space, so a shell's path with an unescaped space would render as
// literal brackets. A destination that is a disk path (absolute, `./`,
// `file://` or `dir/…`) ending in a file name is taken whole. Anything marked's
// own link tokenizer accepts (titles with escapes, `<…>`, web URLs) is
// returned exactly as marked parses it, so a valid link or image renders as it
// always did. Block code and code spans are tokenized before any inline
// extension can see them.
const MD_SPACED_PATH_LINK =
  /^(!?)\[([^\[\]\n]+)\]\(((?:file:\/\/(?:localhost)?)?(?:\.?\/)?[^\s()<>"`]+(?: +[^\s()<>"`]+)+?)\)/;
marked.use({ extensions: [{
  name: "spacedPathLink",
  level: "inline",
  start(src) {
    const at = src.search(/!?\[[^\[\]\n]+\]\([^()\n<>"`]* /);
    return at < 0 ? undefined : at;
  },
  tokenizer(src) {
    const match = MD_SPACED_PATH_LINK.exec(src);
    if (!match) return undefined;
    // Valid Markdown (`![Shot](/a.png 'Bob\'s shot')`) is marked's to parse.
    const valid = this.lexer.tokenizer.link(src);
    if (valid) return valid;
    const destination = match[3];
    // A spaced image embed is not valid Markdown; it stays the literal text
    // marked always showed. Turning it into an <img> would fetch the file
    // before anyone asked for it.
    if (match[1]) return { type: "text", raw: match[0], text: match[0] };
    if (/^[a-z][a-z0-9+.-]*:/i.test(destination) && !/^file:\/\//i.test(destination))
      return undefined;
    if (!destination.includes("/")
      || !/\.[A-Za-z0-9]{1,12}(?::[1-9]\d*(?::[1-9]\d*)?)?$/.test(destination))
      return undefined;
    return {
      type: "link",
      raw: match[0],
      href: encodeURI(destination).replace(/%25/g, "%"),
      title: null,
      text: match[2],
      tokens: this.lexer.inlineTokens(match[2]),
    };
  },
}] });
DOMPurify.addHook("uponSanitizeAttribute", (_node, data) => {
  if (data.attrName === "href" || data.attrName === "src")
    data.attrValue = localFileHref(data.attrValue);
});
DOMPurify.addHook("afterSanitizeAttributes", (node) => {
  if (node.tagName !== "A" || !node.hasAttribute("href")) return;
  if (node.getAttribute("href").startsWith("#")) {
    node.removeAttribute("target");
    return;
  }
  node.setAttribute("target", "_blank");
  node.setAttribute("rel", "noopener noreferrer");
});
function mdBlock(text) {
  const div = el("div", { className: "md" });
  if (text) div.innerHTML = DOMPurify.sanitize(
    marked.parse(String(text)), { USE_PROFILES: { html: true } });
  div.querySelectorAll("pre").forEach(addCopyButton);
  return div;
}
// Copy-to-clipboard on every rendered code block. The copied text is the
// <pre>'s content captured before the button joins it. Promise-wrapped so a
// non-secure origin (no navigator.clipboard) still lands on "copy failed".
function addCopyButton(pre) {
  const text = pre.textContent;
  const btn = el("button", { className: "md-copy", type: "button", title: "copy to clipboard" }, "⧉");
  btn.onclick = () => Promise.resolve()
    .then(() => navigator.clipboard.writeText(text))
    .then(() => toast("copied"), () => toast("copy failed"));
  pre.append(btn);
}

async function api(path, method = "GET", body, extraHeaders = {}, signal) {
  const r = await sessionFetch("/api" + path, {
    method, signal, headers: {
      ...(body ? { "Content-Type": "application/json" } : {}),
      ...extraHeaders,
    },
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await r.json().catch((error) => {
    if (signal?.aborted) throw error;
    return {};
  });
  // maintenance scripts report failure as {ok:false, output:<step trace>} with no
  // `error` key — the trace names the refusing guard and the remedy, so it is
  // the message, not statusText.
  if (!r.ok) {
    const err = data.error;
    const message = typeof err === "object" && err
      ? [err.code, err.message].filter(Boolean).join(": ")
      : (err || data.output || r.statusText);
    throw new Error(message);
  }
  return data;
}

// ── Session loss (spec #271) ────────────────────────────────────────────────
// The review server answers a request without a valid session with
// `401 {"error":"sign_in_required"}`; the host authority answers
// `401 {"error":{"code":"sign_in_required"}}`. Either means the session was
// revoked or has gone: the operator is sent to the sign-in screen with the
// place they were at as `next`, instead of seeing "offline" or an error toast.
const SIGN_IN_PATH = "/signin.html";
let leavingForSignIn = false;
// `next` is honoured only as a path on this origin, and what is validated is
// the value that will be navigated to, after the URL parser has normalised
// it: "/a/..//host" and "/%2e//host" both normalise to "//host", which a
// browser reads as another origin. The result must start with exactly one
// "/", hold no backslash or control character, and parse back to itself on
// this origin. Anything else falls back to "/".
const NEXT_UNSAFE = /[\\\u0000-\u001f\u007f]/;
const NEXT_LOCAL = /^\/(?![\/\\])/;
function safeNext(raw, origin) {
  if (typeof raw !== "string" || NEXT_UNSAFE.test(raw) || !NEXT_LOCAL.test(raw)) return "/";
  let url;
  try { url = new URL(raw, origin); } catch { return "/"; }
  if (url.origin !== origin) return "/";
  const path = url.pathname + url.search + url.hash;
  if (NEXT_UNSAFE.test(path) || !NEXT_LOCAL.test(path)) return "/";
  let again;
  try { again = new URL(path, origin); } catch { return "/"; }
  if (again.origin !== origin || again.pathname + again.search + again.hash !== path) return "/";
  return again.pathname === "/signin.html" ? "/" : path;
}
function signInUrl() {
  return SIGN_IN_PATH + "?next=" + encodeURIComponent(
    safeNext(location.pathname + location.search + location.hash, location.origin));
}
function goToSignIn() {
  if (leavingForSignIn) return;   // many requests can fail at once; leave once
  leavingForSignIn = true;
  location.assign(signInUrl());
}
function isSignInRequired(status, data) {
  const error = data?.error;
  return status === 401
    && (error === "sign_in_required" || error?.code === "sign_in_required");
}
// Every request this page makes goes through here: it is the only fetch call
// in the file. On sign_in_required the page is leaving, so the caller is left
// waiting rather than handed an error to report.
async function sessionFetch(url, init) {
  const response = await fetch(url, init);
  if (response.status === 401) {
    const data = await response.clone().json().catch(() => null);
    if (isSignInRequired(401, data)) {
      goToSignIn();
      return new Promise(() => {});
    }
  }
  return response;
}
// An EventSource reports an error with no status, and reconnects by itself,
// so a revoked session and a network drop look the same from there. The
// stream therefore has one owned watch (sessionWatch) that asks the open
// auth-status route what the error meant. Three answers, kept apart:
//   "in"       the server answered and the session holds
//   "out"      the server answered `signed_in: false`: go to sign-in
//   "unknown"  anything else: unreachable, an error status, a malformed body
// Unknown is never read as "in". The gate also says so directly, with a
// `sign_in_required` event on the stream before it closes it; that event goes
// to sign-in without a probe.
//
// One watch per live stream, holding at most one timer and one probe.
// Stopping or replacing the stream cancels it, so nothing asks about a
// stream that is gone. Probes are spaced by the watch's wait: five seconds,
// doubling to a minute while the answer stays unknown or the server keeps
// refusing the stream.
//
// The watch never gives up while its stream is the live one. A stream the
// server refuses while the session holds is reopened at that growing wait,
// which settles at one attempt a minute, so a server that recovers is picked
// up within a minute with no reload. A closed stream therefore always has an
// attempt scheduled, which is what the "Reconnecting" label claims. Three
// wake-ups bring the next attempt forward instead of adding a timer: the tab
// becoming visible, the browser coming back online, and the operator sending
// a message.
//
// The probe belongs to the watch too. Stopping or replacing the stream aborts
// a probe that is still out, so there is never more than one status request
// in flight for the page; and a probe that gets no answer within
// SESSION_PROBE_TIMEOUT_MS is aborted and counted as "unknown", so a stalled
// route cannot hold the one probe slot.
const SESSION_PROBE_MIN_MS = 5000;
const SESSION_PROBE_MAX_MS = 60000;
const SESSION_PROBE_TIMEOUT_MS = 10000;
let sessionWatch = null;
let sessionProbedAt = -Infinity;
function stopSessionWatch() {
  if (!sessionWatch) return;
  const watch = sessionWatch;
  sessionWatch = null;
  clearTimeout(watch.timer);
  if (watch.abortProbe) watch.abortProbe();
}
async function probeSession(signal) {
  try {
    const response = await sessionFetch("/api/auth/status", { signal });
    if (!response.ok) return "unknown";
    const status = await response.json();
    return status?.signed_in === true ? "in" : status?.signed_in === false ? "out" : "unknown";
  } catch { return "unknown"; }
}
function wakeSessionWatch() {
  if (sessionWatch) sessionWatch.wake();
}
// `closed()` says whether the browser has given up on the stream (the server
// refused it); `reopen()` opens a fresh one. `wait` carries over from the
// stream this one replaced, and resets when a stream opens.
function startSessionWatch({ closed, reopen, wait = SESSION_PROBE_MIN_MS }) {
  stopSessionWatch();
  const watch = { timer: null, probing: false, wait };
  sessionWatch = watch;
  const live = () => sessionWatch === watch && !leavingForSignIn;
  const schedule = (delay) => {
    if (watch.timer || watch.probing || !live()) return;   // one pending, never a queue
    watch.timer = setTimeout(run, Math.max(0, delay));
  };
  const run = async () => {
    watch.timer = null;
    if (!live()) return;
    watch.probing = true;
    sessionProbedAt = Date.now();
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), SESSION_PROBE_TIMEOUT_MS);
    watch.abortProbe = () => { clearTimeout(timeout); controller.abort(); };
    const outcome = await probeSession(controller.signal);
    clearTimeout(timeout);
    watch.abortProbe = null;
    watch.probing = false;
    if (!live()) return;   // stopped or replaced meanwhile: its answer is nobody's
    if (outcome === "out") {
      stopSessionWatch();
      goToSignIn();
      return;
    }
    if (outcome === "unknown") {
      // Not evidence either way: back off, and keep asking only while the
      // stream is closed, since a stream the browser is still retrying
      // raises its own next error.
      watch.wait = Math.min(watch.wait * 2, SESSION_PROBE_MAX_MS);
      if (closed()) schedule(watch.wait);
      return;
    }
    if (!closed()) { watch.wait = SESSION_PROBE_MIN_MS; return; }
    // Signed in, yet the server refused the stream: reopen it, further apart
    // each time up to the ceiling, for as long as this stream is the live one.
    reopen({ wait: Math.min(watch.wait * 2, SESSION_PROBE_MAX_MS) });
  };
  // Bring the pending attempt forward (never sooner than the minimum gap
  // since the last probe). Only a stream the browser has given up on needs
  // it: an open stream has nothing pending, and one the browser is still
  // retrying comes back by itself.
  watch.wake = () => {
    if (!live() || watch.probing || !closed()) return;
    clearTimeout(watch.timer);
    watch.timer = null;
    schedule(sessionProbedAt + SESSION_PROBE_MIN_MS - Date.now());
  };
  return {
    // Every stream error lands here; it asks at most once per wait.
    errored: () => schedule(sessionProbedAt + watch.wait - Date.now()),
    // An open stream has nothing pending: a probe timer left from before it
    // connected is dropped with the back-off.
    opened: () => {
      clearTimeout(watch.timer);
      watch.timer = null;
      watch.wait = SESSION_PROBE_MIN_MS;
    },
    signedOut: () => { if (live()) { stopSessionWatch(); goToSignIn(); } },
  };
}

function requestKey() {
  return globalThis.crypto?.randomUUID?.()
    || `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

async function chatApi(path, method = "GET", body, idempotencyKey, signal) {
  // A Blob (a dropped file) travels as raw bytes; everything else is JSON.
  const raw = body instanceof Blob;
  const headers = body === undefined || raw ? {} : { "Content-Type": "application/json" };
  if (idempotencyKey) headers["Idempotency-Key"] = idempotencyKey;
  let response;
  try {
    response = await sessionFetch("/api" + path, {
      method, headers, signal,
      body: body === undefined || raw ? body : JSON.stringify(body),
    });
  } catch (cause) {
    if (signal?.aborted) throw cause;
    const error = new Error("The conversation service could not be reached.");
    error.code = "NETWORK_ERROR";
    error.cause = cause;
    throw error;
  }
  const data = await response.json().catch((cause) => {
    if (signal?.aborted) throw cause;
    return {};
  });
  if (!response.ok) {
    const detail = data.error || {};
    const error = new Error(detail.message || response.statusText);
    error.code = detail.code || "CONVERSATION_REQUEST_FAILED";
    error.details = detail.details || {};
    error.status = response.status;
    throw error;
  }
  return data;
}

// Bound reads only: a timed-out mutation may already have reached the server.
const CHAT_READ_TIMEOUT_MS = 30_000;
async function chatRead(path, signal) {
  const request = new AbortController();
  const cancel = () => request.abort();
  signal?.addEventListener("abort", cancel, { once: true });
  if (signal?.aborted) cancel();
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    request.abort();
  }, CHAT_READ_TIMEOUT_MS);
  try {
    return await chatApi(path, "GET", undefined, undefined, request.signal);
  } catch (cause) {
    if (!timedOut || signal?.aborted) throw cause;
    const error = new Error("Loading took too long. Please retry.");
    error.code = "READ_TIMEOUT";
    throw error;
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", cancel);
  }
}

// The API refuses request bodies over 8 MiB; only an image above that is
// re-encoded (downscaled JPEG), so ordinary screenshots arrive byte-exact.
const CHAT_IMAGE_MAX_BYTES = 8 * 1024 * 1024;
const CHAT_IMAGE_MAX_EDGE = 2400;
async function chatFitImage(file) {
  if (file.size <= CHAT_IMAGE_MAX_BYTES) return file;
  const bitmap = await createImageBitmap(file);
  const scale = Math.min(1, CHAT_IMAGE_MAX_EDGE / Math.max(bitmap.width, bitmap.height));
  const canvas = el("canvas", {
    width: Math.round(bitmap.width * scale),
    height: Math.round(bitmap.height * scale),
  });
  canvas.getContext("2d").drawImage(bitmap, 0, 0, canvas.width, canvas.height);
  return new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", 0.9));
}

// A sticky toast stays until its ✕ is clicked: for news too valuable to miss.
function toast(msg, { sticky = false } = {}) {
  const t = el("div", { className: "toast" }, msg);
  document.body.append(t);
  if (sticky) {
    t.classList.add("toast-sticky");
    const x = el("button", { className: "toast-close", type: "button", textContent: "✕",
      title: "Dismiss", ariaLabel: "Dismiss" });
    x.onclick = () => t.remove();
    t.prepend(x);
    return;
  }
  // Multi-line maintenance traces need longer than one-liners.
  setTimeout(() => t.remove(), Math.min(12000, Math.max(4000, String(msg).length * 30)));
}
function setStatus(s) { $("#status").textContent = s; }

// ── Skill sections ──────────────────────────────────────────────────────────
// Grouping rule for Skill Assignments. "Repo
// skills" are fork-local (origin='repo', derived server-side from the snapshot
// rule: name not under engine assets/skills) and always lead; engine skills
// section by their category.
const SECTION_ORDER = ["repo", "substrate", "craft"];
const SECTION_LABEL = { repo: "Repo skills", substrate: "Substrate", craft: "Craft", other: "Other" };
const SECTION_NOTE = {
  repo: "Authored in this repo — not engine catalogue. Durable in the local engine DB and gitignored snapshot; see the local_skill_management skill.",
};
const sectionOf = (s) => (s.origin === "repo" ? "repo" : (s.category || "other"));
const sectionLabel = (k) => SECTION_LABEL[k] || k.charAt(0).toUpperCase() + k.slice(1);

function groupSkills(skills, { alwaysRepo = false } = {}) {
  const by = {};
  if (alwaysRepo) by.repo = [];   // surface the section even when empty
  for (const s of skills) (by[sectionOf(s)] ||= []).push(s);
  const keys = [
    ...SECTION_ORDER.filter((k) => k in by),
    ...Object.keys(by).filter((k) => !SECTION_ORDER.includes(k)).sort(),
  ];
  return keys.map((k) => ({ key: k, label: sectionLabel(k), skills: by[k] }));
}

// ── Shells ──────────────────────────────────────────────────────────────────
// dos-arch-style viewer (ported from dos-arch shell_core/ui /shells): sticky
// identity sub-header (pill shell picker + role/mandate), then Harness |
// Skill Assignments | Default Models | Runs sub-tabs. Flat panels,
// accordions, popover pickers, and a unified edit modal.
let selectedShell = null;
let shellTab = "harness";     // 'harness' | 'assignments' | 'models' | 'runs'
let shellRenderEpoch = 0;     // discard stale async renders after re-navigation
const SHELL_TAB_HASH = {
  harness: "shells",
  assignments: "shells-skill-assignments",
  models: "shells-default-models",
  runs: "shells-runs",
};

// Rough token estimator — BPE-ish, ~15% off for English; the tilde in the
// readout makes the approximation explicit. No bundled tokenizer.
const approxTokens = (s) => Math.ceil((s || "").length / 4);
const fmt = (n) => n.toLocaleString();
const microlabel = (text) => el("span", { className: "microlabel" }, text);

function statRow(pairs) {
  const r = el("div", { className: "stat-row" });
  for (const [k, v] of pairs) r.append(el("span", { className: "stat" }, k + " ", el("b", {}, v)));
  return r;
}

// On/off switch — a styled checkbox; onChange gets (next, input) so a failed
// write can flip the control back.
function toggleSwitch(checked, onChange) {
  const cb = el("input", { type: "checkbox", checked });
  cb.onchange = () => onChange(cb.checked, cb);
  return el("label", { className: "switch" }, cb, el("span", { className: "slider" }));
}

// Vanilla port of dos-arch's GlassDropdown: pill trigger + solid-grey popover.
// One document-level mousedown handler (registered at boot) closes any open
// .gmenu the click landed outside of.
function glassDropdown({ items, value, onChange }) {
  const wrap = el("div", { className: "gdrop" });
  const cur = items.find((i) => i.value === value);
  const btn = el("button", { className: "gdrop-btn", type: "button" });
  btn.append(el("span", { className: "gdrop-label" }, cur ? cur.label : "—"),
    el("span", { className: "gdrop-caret" }, "⇅"));
  // gmenu-fit: the menu matches the trigger's width (long labels ellipsize)
  const menu = el("div", { className: "gmenu gmenu-fit", hidden: true });
  for (const it of items) {
    const row = el("button", { className: "gmenu-row" + (it.value === value ? " active-row" : ""), type: "button" });
    row.append(el("span", { className: "gmenu-name" }, it.label));
    if (it.caption) row.append(el("span", { className: "gmenu-cap" }, it.caption));
    row.onclick = () => { menu.hidden = true; onChange(it.value); };
    menu.append(row);
  }
  btn.onclick = () => { menu.hidden = !menu.hidden; };
  wrap.append(btn, menu);
  return wrap;
}

// Modal base (dos-arch dialog): overlay click or Esc closes; header carries
// the title + an optional readout; footer content uses explicit physical
// start/end slots. Returns the close function.
let modalSequence = 0;
function openModal({
  title, headExtra, bodyNode, footerStart, footerEnd, width = 650, height = 700,
}) {
  const priorFocus = document.activeElement;
  const overlay = el("div", { className: "modal-overlay" });
  let closed = false;
  const close = () => {
    if (closed) return;
    closed = true;
    overlay.remove();
    if (priorFocus?.isConnected && typeof priorFocus.focus === "function") priorFocus.focus();
  };
  overlay.closeModal = close;
  overlay.onmousedown = (e) => { if (e.target === overlay) close(); };
  const dlg = el("div", { className: "modal" });
  const titleId = `modal-title-${++modalSequence}`;
  dlg.setAttribute("role", "dialog");
  dlg.setAttribute("aria-modal", "true");
  dlg.setAttribute("aria-labelledby", titleId);
  dlg.style.width = width + "px";
  dlg.style.height = height + "px";
  const head = el("div", { className: "modal-head" },
    el("div", { className: "modal-title", id: titleId }, title));
  if (headExtra) head.append(headExtra);
  dlg.append(head, el("div", { className: "modal-body" }, bodyNode));
  if (footerStart || footerEnd) {
    const foot = el("div", { className: "modal-foot" });
    if (footerStart) foot.append(el("div", { className: "modal-foot-start" }, footerStart));
    if (footerEnd) foot.append(el("div", { className: "modal-foot-end" }, footerEnd));
    dlg.append(foot);
  }
  overlay.append(dlg);
  document.body.append(overlay);
  return close;
}

// Action dialogs name intent instead of physical position. Dismissal is always
// first/left and the primary or destructive action is always last/right.
function openActionModal({ dismissNode, actionNode, ...modal }) {
  return openModal({ ...modal, footerStart: dismissNode, footerEnd: actionNode });
}

// Unified edit modal — 650×700, Cancel bottom-left / Save bottom-right,
// live ~tokens / chars readout in the header.
function openEditModal({ title, value, onSave }) {
  const counter = el("div", { className: "modal-count" });
  const ta = el("textarea", { value: value || "" });
  const upd = () => { counter.textContent = `~${fmt(approxTokens(ta.value))} tokens / ${fmt(ta.value.length)} chars`; };
  ta.oninput = upd; upd();
  const save = el("button", { className: "act primary", type: "button", textContent: "Save" });
  const cancel = el("button", { className: "act", type: "button", textContent: "Cancel" });
  const close = openActionModal({
    title, headExtra: counter, bodyNode: ta, dismissNode: cancel, actionNode: save,
  });
  save.onclick = async () => {
    save.disabled = true; save.textContent = "Saving…";
    try { await onSave(ta.value); close(); }
    catch (e) { toast("error: " + e.message); save.disabled = false; save.textContent = "Save"; }
  };
  cancel.onclick = close;
  ta.focus();
}

// Slide-over drawer (spec #270): one panel entering from the right, the
// sibling of openModal. Its overlay is a .modal-overlay carrying closeModal,
// so the single Esc handler at boot closes it topmost-first with no second
// listener; a mousedown on the backdrop closes it too. `sections` is an
// ordered list of { id, label, render }: each becomes a labelled block whose
// body element carries the id, so a caller (or a later lane) fills the mount
// with replaceChildren without touching the label. render(mount, { close })
// is optional — a section without one stays empty but labelled. A render may
// return a function; it runs once when the drawer closes, so a section can
// release listeners and stop late answers from painting.
// onClose runs once, on every close path. Returns the close function.
// Keyboard focus stays inside the panel while it is open: Tab from the last
// control wraps to the first, Shift+Tab from the first wraps to the last, and
// a Tab that starts outside the panel is pulled in.
const DRAWER_FOCUSABLE = "button, [href], input, select, textarea, [tabindex]";
function openDrawer({ title, sections = [], width = 380, onClose }) {
  const priorFocus = document.activeElement;
  const overlay = el("div", { className: "modal-overlay drawer-overlay" });
  let closed = false;
  const cleanups = [];
  const close = () => {
    if (closed) return;
    closed = true;
    overlay.remove();
    for (const cleanup of cleanups) { try { cleanup(); } catch { /* one section's cleanup never blocks close */ } }
    if (onClose) onClose();
    if (priorFocus?.isConnected && typeof priorFocus.focus === "function") priorFocus.focus();
  };
  overlay.closeModal = close;
  overlay.onmousedown = (e) => { if (e.target === overlay) close(); };
  const panel = el("aside", { className: "drawer" });
  overlay.onkeydown = (e) => {
    if (e.key !== "Tab") return;
    const stops = [...panel.querySelectorAll(DRAWER_FOCUSABLE)].filter((node) =>
      !node.disabled && node.tabIndex !== -1 && !node.closest?.("[hidden]"));
    const first = stops[0], last = stops[stops.length - 1];
    const active = document.activeElement;
    let target = null;
    if (!stops.length) target = panel;
    else if (!panel.contains(active)) target = e.shiftKey ? last : first;
    else if (e.shiftKey && active === first) target = last;
    else if (!e.shiftKey && active === last) target = first;
    if (!target) return;
    e.preventDefault();
    target.focus();
  };
  panel.tabIndex = -1;
  panel.setAttribute("role", "dialog");
  panel.setAttribute("aria-modal", "true");
  panel.setAttribute("aria-labelledby", "drawer-title");
  panel.style.width = width + "px";
  const dismiss = el("button", { className: "drawer-close", type: "button", textContent: "✕" });
  dismiss.setAttribute("aria-label", "Close drawer");
  dismiss.onclick = close;
  const body = el("div", { className: "drawer-body" });
  for (const section of sections) {
    const mount = el("div", { className: "drawer-mount", id: section.id });
    body.append(el("section", { className: "drawer-section" },
      el("h3", { className: "drawer-label" }, section.label), mount));
    if (section.render) {
      try {
        const cleanup = section.render(mount, { close });
        if (typeof cleanup === "function") cleanups.push(cleanup);
      }
      catch (e) { mount.replaceChildren(el("div", { className: "drawer-note" }, "error: " + e.message)); }
    }
  }
  panel.append(
    el("div", { className: "drawer-head" },
      el("div", { className: "drawer-title", id: "drawer-title" }, title), dismiss),
    body);
  overlay.append(panel);
  document.body.append(overlay);
  dismiss.focus();
  return close;
}

// The operator's settings drawer: five mounts in a fixed order. This lane
// fills Appearance; Tokens, Models and Engine are filled by assigning a
// render(mount, { close }) function to their entry in DRAWER_SECTIONS.
const DRAWER_SECTIONS = [
  { id: "drawer-appearance", label: "Appearance", render: renderDrawerAppearance },
  { id: "drawer-tokens", label: "Tokens", render: null },
  { id: "drawer-models", label: "Models", render: null },
  { id: "drawer-engine", label: "Engine", render: null },
  { id: "drawer-account", label: "Account", render: null },
];
// The header button toggles: a second press closes the open drawer.
let closeSettingsDrawer = null;
function openSettingsDrawer() {
  if (closeSettingsDrawer) { closeSettingsDrawer(); return; }
  closeSettingsDrawer = openDrawer({
    title: "Settings", sections: DRAWER_SECTIONS,
    onClose: () => { closeSettingsDrawer = null; },
  });
}

// Appearance: System | Light | Dark. theme.js owns storage and the pre-paint
// application (window.scTheme); this is only the control.
const THEME_CHOICES = [["system", "System"], ["light", "Light"], ["dark", "Dark"]];
function renderDrawerAppearance(mount) {
  const theme = window.scTheme;
  const group = el("div", { className: "filters seg theme-choice" });
  group.setAttribute("role", "radiogroup");
  group.setAttribute("aria-label", "Theme");
  const note = el("div", { className: "drawer-note" });
  const paint = () => {
    const picked = theme ? theme.choice() : "system";
    for (const b of group.children) {
      const on = b.dataset.theme === picked;
      b.classList.toggle("on", on);
      b.setAttribute("aria-checked", String(on));
    }
    note.textContent = !theme ? "Theme control unavailable: theme.js did not load."
      : picked === "system" ? `Following the system setting (${theme.resolved()}).`
      : "Saved in this browser.";
  };
  for (const [value, label] of THEME_CHOICES) {
    const b = el("button", { className: "chip", type: "button", textContent: label });
    b.dataset.theme = value;
    b.setAttribute("role", "radio");
    b.disabled = !theme;
    b.onclick = () => { theme.set(value); paint(); };
    group.append(b);
  }
  paint();
  mount.replaceChildren(group, note);
}

// Read-only skill-content viewer — 800×650, rendered markdown with a raw
// toggle bottom-left, char/~token readout in the header.
async function openSkillContentModal(skill) {
  try {
    const full = await api("/skills/" + skill.skill_id);
    const counter = el("div", { className: "modal-count" },
      `~${fmt(approxTokens(full.content || ""))} tokens / ${fmt((full.content || "").length)} chars`);
    const body = el("div", { className: "modal-md" });
    const rendered = mdBlock(full.content || "(no content)");
    const raw = el("pre", { className: "raw-pre", hidden: true }, full.content || "");
    body.append(rendered, raw);
    const rawBtn = el("button", { className: "act", type: "button", textContent: "raw" });
    rawBtn.onclick = () => {
      raw.hidden = !raw.hidden;
      rendered.hidden = !raw.hidden;
      rawBtn.textContent = raw.hidden ? "raw" : "rendered";
    };
    const closeBtn = el("button", { className: "act", type: "button", textContent: "Close" });
    const close = openModal({
      title: skill.name, headExtra: counter, bodyNode: body,
      footerStart: rawBtn, footerEnd: closeBtn,
      width: 800, height: 650,
    });
    closeBtn.onclick = close;
  } catch (e) { toast("error: " + e.message); }
}

// New-shell form in a 600×300 modal — Cancel bottom-left, Create bottom-right.
function openNewShellModal(templates, root) {
  const fl = el("select", {});
  for (const t of templates)
    fl.append(el("option", { value: t.flavor, textContent: `${t.flavor} — ${t.role}` }));
  fl.append(el("option", {
    value: "",
    textContent: "Bespoke — custom skill pack",
  }));
  const nm = el("input", { type: "text", placeholder: "name (e.g. Arch)" });
  const create = el("button", { className: "act primary", type: "button", textContent: "Create" });
  const cancel = el("button", { className: "act", type: "button", textContent: "Cancel" });
  const form = el("div", { className: "modal-form" },
    el("span", { className: "k" }, "shell type"), fl,
    el("span", { className: "k" }, "name"), nm);
  const close = openActionModal({ title: "New shell", bodyNode: form,
    dismissNode: cancel, actionNode: create, width: 600, height: 300 });
  create.onclick = async () => {
    if (!nm.value.trim()) return toast("name required");
    create.disabled = true; create.textContent = "Creating…";
    try {
      const r = await api("/shells", "POST", {
        flavor: fl.value || null,
        name: nm.value.trim(),
      });
      selectedShell = r.shell_id;
      close(); setStatus(`shell created — ${r.shortname}`); renderShells(root);
    } catch (e) { toast("error: " + e.message); create.disabled = false; create.textContent = "Create"; }
  };
  cancel.onclick = close;
  nm.focus();
}

// Runs use the same rows in the shell drawer and operator fleet view.
const runStamp = (value) =>
  Date.parse(String(value || "").replace(" ", "T") + (/Z$|[+-]\d\d:\d\d$/.test(value || "") ? "" : "Z"));
const runAge = (value) => {
  const stamp = runStamp(value);
  if (!Number.isFinite(stamp)) return "—";
  const seconds = Math.max(0, Math.floor((Date.now() - stamp) / 1000));
  return seconds < 60 ? `${seconds}s` : seconds < 3600 ? `${Math.floor(seconds / 60)}m` : `${Math.floor(seconds / 3600)}h`;
};
// GUI lists show the newest LIST_LIMIT rows; the API reports the full total.
const LIST_LIMIT = 20;
const countLabel = (shown, total) => (total > shown ? `${shown} of ${total}` : `${shown}`);
function receiptRows(receipts) {
  return el("div", { className: "run-receipts" }, ...(receipts || []).map((receipt) => {
    const summary = receipt.summary;
    const log = el("a", { href: receipt.log_url, target: "_blank", rel: "noopener" }, receipt.evidence_pruned ? "Log pruned" : "Log");
    log.onclick = (event) => event.stopPropagation();
    return el("div", { className: "run-receipt", title: "Run evidence supplements GitHub checks; it does not satisfy the merge gate." },
      el("span", {}, `Run #${receipt.run_id} · ${receipt.hook || receipt.kind} · ${(receipt.commit || "unknown commit").slice(0, 12)} · ${receipt.state} · exit ${receipt.exit_code ?? "unknown"}`),
      el("span", {}, summary ? `${summary.passed} passed · ${summary.failed} failed · ${summary.errors} errors · ${summary.skipped} skipped` : "Test summary unavailable"),
      el("span", { className: receipt.ancestry === "stale" ? "warning" : "muted" }, receipt.ancestry === "current" ? "Ancestor of PR head" : receipt.ancestry === "stale" ? "Stale: not an ancestor of PR head" : "PR ancestry unknown"), log);
  }));
}
async function attachRun(run, refresh) {
  try {
    const { targets } = await api(`/runs/${run.run_id}/attachment-targets`);
    if (!targets.length) return toast("No PRs or work units owned by this run's shell.");
    const select = el("select", { ariaLabel: "Receipt target" }, ...targets.map((target, index) => el("option", { value: String(index) }, target.label)));
    const attach = el("button", { className: "act primary", type: "button" }, "Attach");
    const cancel = el("button", { className: "act", type: "button" }, "Cancel");
    const close = openModal({ title: `Attach run #${run.run_id}`, bodyNode: select, footerEnd: el("div", {}, cancel, attach) });
    cancel.onclick = close;
    attach.onclick = async () => {
      const target = targets[Number(select.value)];
      attach.disabled = true;
      try {
        await api(`/runs/${run.run_id}/attach`, "POST", { [target.kind]: target.id, ...(target.repository ? { repository: target.repository } : {}) });
        close(); await refresh(); toast("Run attached");
      } catch (error) { toast(error.message); attach.disabled = false; }
    };
  } catch (error) { toast(error.message); }
}
const RUN_LIVE = ["registered", "running"];
const runSpan = (value) => {
  const seconds = Math.max(0, Math.floor(value));
  if (seconds < 60) return `${seconds}s`;
  const pad = (n) => String(n).padStart(2, "0");
  return seconds < 3600 ? `${Math.floor(seconds / 60)}m${pad(seconds % 60)}s`
    : `${Math.floor(seconds / 3600)}h${pad(Math.floor((seconds % 3600) / 60))}m`;
};
// Elapsed and remaining time, from the ledger's start time and time limit. A
// finished run states how long it ran and its limit.
function runClock(run, now = Date.now()) {
  const start = runStamp(run.started_at || run.created_at);
  const limit = Number(run.timeout_seconds) > 0 ? Number(run.timeout_seconds) : null;
  if (!Number.isFinite(start)) return limit ? `limit ${runSpan(limit)}` : "no time limit";
  if (RUN_LIVE.includes(run.state)) {
    const elapsed = Math.max(0, (now - start) / 1000);
    if (!limit) return `elapsed ${runSpan(elapsed)} · no time limit`;
    return elapsed >= limit ? `elapsed ${runSpan(elapsed)} · past its limit of ${runSpan(limit)}`
      : `elapsed ${runSpan(elapsed)} · ${runSpan(limit - elapsed)} left of ${runSpan(limit)}`;
  }
  const end = runStamp(run.finished_at);
  if (!Number.isFinite(end)) return "run time not recorded" + (limit ? ` · limit ${runSpan(limit)}` : "");
  const ran = `ran ${runSpan((end - start) / 1000)}`;
  return limit ? `${ran} of ${runSpan(limit)} limit` : ran;
}
// One timer keeps the clocks of live rows current between refreshes.
const runClocks = new Set();
let runClockTimer = null;
function runClockNode(run) {
  const node = el("span", { className: "run-clock" }, runClock(run));
  if (!RUN_LIVE.includes(run.state)) return node;
  runClocks.add({ node, run });
  runClockTimer ??= setInterval(() => {
    for (const clock of runClocks) {
      if (clock.node.isConnected) clock.node.textContent = runClock(clock.run);
      else runClocks.delete(clock);
    }
    if (!runClocks.size) { clearInterval(runClockTimer); runClockTimer = null; }
  }, 1000);
  return node;
}
const runTerminal = (run) => {
  try { return JSON.parse(run.terminal_json || "null") || {}; } catch { return {}; }
};
// A probe run is a watcher. Its form and condition are read from the ledger's
// argv, as `sc job list --kind probe` reads them.
function runWatch(run) {
  if (run.kind !== "probe") return null;
  const argv = Array.isArray(run.argv) ? run.argv : [];
  if (argv[0] === "sc" && argv[1] === "job" && argv[2] === "watch" && ["pr", "timer"].includes(argv[3])) {
    const options = {};
    for (let i = 4; i + 1 < argv.length; i += 2) options[argv[i]] = argv[i + 1];
    if (argv[3] === "timer") return { form: "timer", condition: `${options["--after"] ?? "?"} seconds pass` };
    return { form: "pr", condition: `PR #${options["--pr"] ?? "?"}`
      + (options["--repository"] ? ` in ${options["--repository"]}` : "")
      + ": checks settle (green or red), or it is merged or closed" };
  }
  return { form: "until", condition: argv[argv.length - 1] || "" };
}
const runAttemptText = (attempt) => (attempt && Number.isInteger(attempt.number)
  ? `Last attempt ${attempt.number}: exit ${attempt.exit_code}`
    + (String(attempt.excerpt || "").trim() ? ` · ${String(attempt.excerpt).trim()}` : "")
  : "");
// A live watcher's attempts are the lines of its log; the ledger holds only the final one.
async function runLastAttempt(run, node) {
  try {
    const { text } = await api(`/runs/${run.run_id}/tail`);
    const last = String(text || "").trim().split("\n").pop();
    node.textContent = runAttemptText(JSON.parse(last || "null")) || "No attempt yet.";
  } catch { node.textContent = "Last attempt not readable."; }
}
const runTokens = (usage) => (usage ? (usage.input_tokens || 0) + (usage.output_tokens || 0) : null);
const RUN_TOKEN_BASIS = "Input plus output tokens, as the usage sweep read them. Cache reads and "
  + "cache writes are not included here; the Analytics tab counts them as well.";
// A continued subagent is one thread: every run of it works in the first run's
// worktree, so that path groups them. The list is newest first, so the first
// run met is the latest and the rest fold beneath it.
function runThreads(runs) {
  const threads = [], byWorktree = new Map();
  for (const run of runs) {
    const key = run.kind === "agent" && run.agent?.worktree;
    const thread = key && byWorktree.get(key);
    if (thread) { thread.earlier.push(run); continue; }
    const made = { head: run, earlier: [] };
    if (key) byWorktree.set(key, made);
    threads.push(made);
  }
  return threads;
}
// The limits are stated once at the head of a list. A list at a limit says so in words.
// `part` limits it to the half a split drawer lists: "agents" or "watchers".
function runLimitsLine(limits, shell, shells = [], part = null) {
  if (!limits?.agents || !limits?.watchers) return null;
  const agents = part === "watchers" ? null : limits.agents;
  const watchers = part === "agents" ? null : limits.watchers;
  const name = (id) => shells.find((s) => String(s.shell_id) === String(id))?.shortname || `shell ${id}`;
  const who = shell ? (shell.shortname || `shell ${shell.shell_id}`) : null;
  const facts = [], full = [];
  if (who && limits.agents.shell_live != null) {
    if (agents) {
      facts.push(`Subagents: ${agents.shell_live} of ${agents.per_shell} live for ${who} · ${agents.install_live} of ${agents.per_install} on this install.`);
      if (agents.shell_live >= agents.per_shell) full.push(`${who} is at its limit of ${agents.per_shell} live subagents.`);
    }
    if (watchers) {
      facts.push(`Watchers: ${watchers.shell_live} of ${watchers.per_shell} live for ${who}.`);
      if (watchers.shell_live >= watchers.per_shell) full.push(`${who} is at its limit of ${watchers.per_shell} live watchers.`);
    }
  } else {
    if (agents) facts.push(`Subagents: ${agents.install_live} of ${agents.per_install} live on this install; one shell may run ${agents.per_shell}.`);
    if (watchers) facts.push(`Watchers: ${watchers.install_live} live on this install; one shell may run ${watchers.per_shell}.`);
    for (const [id, count] of Object.entries(agents?.by_shell || {}))
      if (count >= agents.per_shell) full.push(`${name(id)} is at its limit of ${agents.per_shell} live subagents.`);
    for (const [id, count] of Object.entries(watchers?.by_shell || {}))
      if (count >= watchers.per_shell) full.push(`${name(id)} is at its limit of ${watchers.per_shell} live watchers.`);
  }
  if (agents && agents.install_live >= agents.per_install) full.push(`This install is at its limit of ${agents.per_install} live subagents.`);
  const line = el("div", { className: "run-limits" + (full.length ? " run-limits-full" : "") }, facts.join(" "));
  if (full.length) line.append(el("strong", {}, ` ${full.join(" ")} A further launch is refused until one ends.`));
  return line;
}
async function showRunResult(run) {
  try {
    const found = await api(`/runs/${run.run_id}/result`);
    const facts = found.agent || {};
    const body = el("div", { className: "run-result" },
      el("div", { className: "muted" }, [`${found.state} · exit ${found.exit_code ?? "—"}`,
        facts.harness, facts.requested_model, `effort ${facts.effective_effort || "default"}`,
        found.result_bytes != null ? `${found.result_bytes} bytes` : null].filter(Boolean).join(" · ")),
      el("pre", { className: "run-log" }, found.available ? found.text : "No result is recorded yet."));
    if (found.truncated) body.append(el("div", { className: "warning" },
      "Truncated: the first 256 KiB are shown. The full text is result.md beside the run's log."));
    const close = el("button", { className: "act", type: "button" }, "Close");
    const dismiss = openModal({ title: `Result of run #${run.run_id} · ${run.label}`, bodyNode: body, footerEnd: close });
    close.onclick = dismiss;
  } catch (error) { toast(error.message); }
}
// `thread` is given for the row at the head of a thread; a folded earlier run has
// none and is marked `folded`.
function runRow(run, shells, refresh, thread = null, folded = false) {
  const owner = shells.find((s) => s.shell_id === run.owner_shell_id);
  const live = RUN_LIVE.includes(run.state);
  const terminal = runTerminal(run);
  const agent = run.kind === "agent" ? run.agent : null;
  const watch = runWatch(run);
  const row = el("article", { className: "run-row" + (thread ? "" : " run-row-earlier"), ariaLabel: `Run ${run.run_id}` });
  row.append(el("div", { className: "run-heading" },
    el("strong", {}, `#${run.run_id} ${run.label}`),
    el("span", { className: `run-state run-state-${run.state}` }, run.state)));
  const body = el("div", { className: "run-body" });
  body.append(el("div", { className: "run-facts" },
    `${owner?.shortname || run.owner_shell_id} · ${run.kind} · ${runAge(run.started_at || run.created_at)} · exit ${run.exit_code ?? "—"}`,
    el("span", { className: `run-wake run-wake-${run.wake_state}`, title: run.delivery_error || run.last_error || "" }, `Wake: ${run.wake_state}`)));
  if (agent) body.append(el("div", { className: "run-detail" },
    `${agent.harness} · ${agent.requested_model} · effort ${agent.effective_effort || "default"}`
    + (agent.continues_run_id ? ` · continues run #${agent.continues_run_id}` : "")));
  if (watch) body.append(el("div", { className: "run-detail" }, `watch ${watch.form} · ${watch.condition}`));
  body.append(el("div", { className: "run-detail" }, runClockNode(run)));
  if (watch && watch.form !== "timer") {
    const attempt = el("div", { className: "run-detail run-attempt" },
      runAttemptText(terminal.probe_attempt) || (live ? "Reading the last attempt…" : "No attempt was recorded."));
    if (live) runLastAttempt(run, attempt);
    body.append(attempt);
  }
  // Tokens arrive with a usage sweep, not with the wake. A continued thread's
  // tokens are counted on its first run, so the thread's latest row shows them,
  // and the folded first run says its figure is the thread's. The basis is
  // input + output only; the Analytics tab also counts cache reads and writes.
  if (agent && (thread || agent.usage_json)) {
    const root = Number(/agent-(\d+)$/.exec(agent.worktree || "")?.[1]);
    const threaded = folded || Boolean(thread && (thread.earlier.length || agent.continues_run_id));
    const tokens = el("div", { className: "run-detail run-tokens", title: RUN_TOKEN_BASIS });
    const paint = (usage) => {
      const total = runTokens(usage);
      tokens.textContent = total == null ? "Input + output tokens: not read yet (they arrive with a usage sweep)"
        : threaded ? `Input + output tokens: ${total} for this thread, counted on run #${root}`
          : `Input + output tokens: ${total}`;
    };
    const first = thread ? [run, ...thread.earlier].find((r) => r.run_id === root) : run;
    paint(first?.agent?.usage_json);
    // The thread's first run may lie beyond the rows this list loaded.
    if (!first && Number.isInteger(root))
      api(`/runs/${root}`).then((found) => paint(found.agent?.usage_json), () => {});
    body.append(tokens);
  }
  // The engine's own note on how the run ended. For a lost subagent it says
  // what the engine found of the harness process at that time.
  if (terminal.spawn_error) body.append(el("div", { className: "run-note" },
    `${run.state === "lost" ? "When the run was marked lost" : "Reason"}: ${terminal.spawn_error}`));
  if (run.wake_state === "blocked" && run.last_error) body.append(el("div", { className: "run-note" }, run.last_error));
  row.append(body);
  const actions = el("div", { className: "run-actions" });
  const tail = el("button", { className: "act", type: "button" }, "Tail");
  tail.onclick = async () => {
    try {
      const evidence = await api(`/runs/${run.run_id}/tail`);
      const close = el("button", { className: "act", type: "button" }, "Close");
      const dismiss = openModal({ title: `Run #${run.run_id} · ${run.label}`,
        bodyNode: el("pre", { className: "run-log" }, evidence.evidence_pruned ? "Evidence was pruned." : evidence.text || "No output yet."), footerEnd: close });
      close.onclick = dismiss;
    } catch (error) { toast(error.message); }
  };
  actions.append(tail);
  if (agent) {
    const result = el("button", { className: "act", type: "button" }, "Result");
    result.onclick = () => showRunResult(run);
    actions.append(result);
  }
  const copy = el("button", { className: "act", type: "button" }, "Copy status command");
  copy.onclick = () => Promise.resolve().then(() => navigator.clipboard.writeText(`sc job status ${run.run_id}`))
    .then(() => toast("copied"), () => toast("copy failed"));
  actions.append(copy);
  if (live) {
    const kill = el("button", { className: "act danger", type: "button" }, "Kill");
    kill.onclick = async () => {
      if (!confirm(`Kill run #${run.run_id} (${run.label})?`)) return;
      kill.disabled = true;
      try { await api(`/runs/${run.run_id}/kill`, "POST", {}); await refresh(); }
      catch (error) { toast(error.message); }
      finally { kill.disabled = false; }
    };
    actions.append(kill);
  } else {
    const attach = el("button", { className: "act", type: "button" }, "Attach receipt");
    attach.onclick = () => attachRun(run, refresh);
    actions.append(attach);
  }
  row.append(actions);
  return row;
}
function renderRunRows(host, runs, shells, refresh, { limits = null, shell = null, part = null, empty = "No runs." } = {}) {
  host.replaceChildren();
  const line = runLimitsLine(limits, shell, shells, part);
  if (line) host.append(line);
  if (!runs.length) { host.append(el("div", { className: "muted" }, empty)); return; }
  for (const thread of runThreads(runs)) {
    host.append(runRow(thread.head, shells, refresh, thread));
    if (!thread.earlier.length) continue;
    const count = thread.earlier.length;
    host.append(el("details", { className: "run-thread" },
      el("summary", {}, `${count} earlier run${count === 1 ? "" : "s"} of this subagent`),
      ...thread.earlier.map((run) => runRow(run, shells, refresh, null, true))));
  }
}
function renderProcessTile(host, snapshot) {
  host.replaceChildren();
  if (!snapshot?.pid && !snapshot?.indeterminate) return;
  host.append(el("strong", {}, "Turn processes"),
    el("div", { className: "muted" }, `Observed ${runAge(snapshot.observed_at)} ago · ${snapshot.indeterminate || 0} indeterminate · ${snapshot.omitted || 0} omitted`));
  for (const process of snapshot.processes || []) host.append(el("div", { className: "run-process", title: process.cmdline },
    el("span", {}, `${process.pid} · ${process.comm} · ${Math.floor(process.age_s)}s`),
    el("code", {}, process.cmdline)));
  if (!snapshot.processes?.length) host.append(el("div", { className: "muted" }, "No live processes observed."));
}
async function renderRunsFleet(host, shells, badge) {
  const filters = el("div", { className: "run-filters" });
  const list = el("div", { className: "run-list" });
  let runs = [], limits = null;
  const select = (label, options) => {
    const node = el("select", { ariaLabel: label });
    node.append(el("option", { value: "" }, `All ${label.toLowerCase()}`));
    for (const [value, name] of options) node.append(el("option", { value }, name));
    filters.append(node);
    node.onchange = () => refresh();
    return node;
  };
  const shell = select("Shells", shells.map((s) => [String(s.shell_id), s.shortname || s.display_name]));
  const kind = select("Kinds", ["job", "agent", "probe", "devkit"].map((s) => [s, s]));
  const state = select("States", ["registered", "running", "done", "failed", "timeout", "killed", "lost"].map((s) => [s, s]));
  const paint = () => renderRunRows(list, runs.filter((r) => (!shell.value || String(r.owner_shell_id) === shell.value)
    && (!kind.value || r.kind === kind.value) && (!state.value || r.state === state.value)), shells, refresh,
    { limits, shell: shells.find((s) => String(s.shell_id) === shell.value) || null });
  const caption = el("p", { className: "muted" });
  let refreshEpoch = 0;
  const refresh = async () => {
    const epoch = ++refreshEpoch;
    const query = new URLSearchParams({ limit: LIST_LIMIT });
    if (shell.value) query.set("shell_id", shell.value);
    if (kind.value) query.set("kind", kind.value);
    if (state.value) query.set("state", state.value);
    try {
      const result = await api(`/runs?${query}`);
      if (!host.isConnected || epoch !== refreshEpoch) return;
      runs = result.runs;
      limits = result.limits;
      caption.textContent = `Newest ${countLabel(runs.length, result.total)} matching runs.`;
      // The tab always counts the fleet, even when its rows are filtered.
      const count = shell.value ? await api("/runs?limit=1") : result;
      if (!host.isConnected || epoch !== refreshEpoch) return;
      badge.textContent = `Runs (${count.attention_count})`;
      paint();
    } catch (error) { list.replaceChildren(el("div", { className: "error" }, error.message)); }
  };
  const button = el("button", { className: "act", type: "button" }, "Refresh");
  button.onclick = refresh;
  filters.append(button);
  host.append(el("h2", {}, "Runs"), caption, filters, list);
  await refresh();
}
async function renderConversionStatus(host) {
  host.replaceChildren(el("div", { className: "muted" }, "Loading harness status…"));
  // The compaction settings of the four compacting harnesses come from one
  // added call (spec #275); its failure shows inside each card and never
  // hides the conversion content.
  const compaction = api("/harnesses/compaction").then(
    (value) => ({ value }), (error) => ({ error }));
  try {
    const { harness_status: statuses = {} } = await api("/flavor-defaults");
    if (!host.isConnected) return;
    const { value: settings, error: settingsError } = await compaction;
    if (!host.isConnected) return;
    const cards = Object.fromEntries((settings?.harnesses || []).map((card) => [card.harness, card]));
    host.replaceChildren(el("h3", {}, "Harnesses"));
    const rerender = () => renderConversionStatus(host);
    for (const [harness, status] of Object.entries(statuses))
      host.append(harnessCard(harness, status?.conversion, cards[harness], settingsError, rerender));
  } catch (error) { host.replaceChildren(el("div", { className: "error" }, error.message)); }
}

const CONVERSION_EXPLANATIONS = {
  rewrite: "Background calls become durable jobs.",
  "deny-only": "Background calls are refused; use sc job.",
  disarmed: "Conversion is off; use sc job manually.",
};

function conversionSection(harness, evidence, rerender) {
  const section = el("section", { className: "hc-section hc-conversion" }, el("h4", {}, "Background conversion"));
  if (!evidence) {
    section.append(el("div", { className: "muted" }, "No conversion hook; use sc job for durable GUI work."));
    return section;
  }
  section.append(el("div", {}, `${evidence.version || "version unverified"} · ${evidence.tier}`),
    el("div", {}, CONVERSION_EXPLANATIONS[evidence.tier] || "Conversion status unavailable."),
    el("div", { className: "muted" }, `Verified: ${evidence.verified_at || "never"}`));
  if (evidence.error) section.append(el("div", { className: "error" }, evidence.error));
  const verify = el("button", { className: "act", type: "button" }, "Re-verify");
  verify.onclick = async () => {
    verify.disabled = true; verify.textContent = "Verifying…";
    try { await api(`/harnesses/${harness}/conversion/verify`, "POST", {}); await rerender(); }
    catch (error) { toast(error.message); verify.disabled = false; verify.textContent = "Re-verify"; }
  };
  section.append(verify);
  return section;
}

// ── Harness cards: compaction settings and data (Feature #95, spec #275) ─────
// The Claude, Codex, Kimi and OpenCode cards add Compaction settings and
// Compaction data sections; Vibe's card has conversion only. Settings are
// install-wide and save on change; data is computed by the engine on request.
const CC_HARNESSES = ["claude", "codex", "kimi", "opencode"];
const CC_LABELS = {
  claude: "Claude (Anthropic)",
  codex: "Codex (OpenAI)",
  kimi: "Kimi (Moonshot)",
  opencode: "One setting for every model provider behind OpenCode",
};
// The Analytics view's quota card per provider; OpenCode has none.
const CC_QUOTA = { claude: "anthropic", codex: "openai", kimi: "moonshot" };
const CC_TIPS = {
  auto: "Compacts a chat when its context reaches the trigger size, checked after each turn.",
  idle: "Compacts a large chat that has gone quiet, before the provider's cache expires, so your next message is cheap.",
};
const CC_CAUSES = ["harness", "threshold", "idle", "operator"];
const CC_EXPANDED_KEY = "sc.harness-cards.expanded";

function ccExpanded() {
  try { return new Set(JSON.parse(globalThis.localStorage.getItem(CC_EXPANDED_KEY) || "[]")); }
  catch { return new Set(); }
}
function ccRemember(harness, open) {
  try {
    const set = ccExpanded();
    if (open) set.add(harness); else set.delete(harness);
    globalThis.localStorage.setItem(CC_EXPANDED_KEY, JSON.stringify([...set]));
  } catch { /* the browser refused storage: the card still works */ }
}
const ccK = (n) => n == null ? "not reported" : n >= 1000 ? `${Math.round(n / 1000)}k` : String(n);
const ccPct = (x) => `${Math.round(x * 100)}%`;

function ccSummary(card) {
  const auto = card.auto_enabled ? `Auto compaction on at ${ccK(card.effective_trigger ?? card.trigger_tokens)}` : "Auto compaction off";
  const idle = card.idle_after_minutes == null ? "Idle compaction off" : `Idle compaction after ${card.idle_after_minutes} min`;
  const count = card.week_compactions ?? 0;
  return `${auto} · ${idle} · ${count} compaction${count === 1 ? "" : "s"} this week`;
}

// A focusable info control beside a setting's name: the tooltip opens on
// hover and on keyboard focus (style.css .cc-info).
function ccInfo(harness, key, name) {
  const id = `cc-tip-${harness}-${key}`;
  return el("span", { className: "cc-info", tabIndex: 0, role: "button",
    ariaLabel: `About ${name}`, title: CC_TIPS[key] },
  "i", el("span", { className: "cc-tip", role: "tooltip", id }, CC_TIPS[key]));
}

function ccSources(card, fields) {
  return el("span", { className: "muted cc-source" },
    fields.map(([field, label]) => `${label}: ${card.sources?.[field] || "default"}`).join(" · "));
}

// The engine never compacts on its own below its floor (90,000 tokens): a
// value under it, from the environment or an older row, is raised to it.
function ccFloorNote(card, field) {
  const raised = field === "trigger_tokens" ? card.trigger_raised_to_floor : card.idle_min_raised_to_floor;
  if (!raised) return null;
  return el("span", { className: "cc-floor" },
    `In effect: ${ccK(card.floor_tokens)}, raised to the engine floor (the engine never compacts below ${ccK(card.floor_tokens)})`);
}

function ccSettings(state, flash) {
  const { harness, card } = state;
  const section = el("section", { className: "hc-section cc-settings" }, el("h4", {}, "Compaction settings"),
    el("div", { className: "muted" }, "Applies to every shell's browser chats on this install."));
  const off = !card.manual_trigger;
  if (off) section.append(el("div", { className: "cc-unavailable" }, card.unavailable_reason));
  const statuses = {};
  const status = (field) => (statuses[field] = el("span", { className: "cc-status", ariaLive: "polite" }));
  const save = async (field, value) => {
    const line = statuses[field];
    line.className = "cc-status"; line.textContent = "Saving…";
    try {
      const saved = await api(`/harnesses/${harness}/compaction`, "PUT", { [field]: value });
      state.card = { ...card, ...saved, week_compactions: card.week_compactions };
      // The repaint keeps the figures already shown, then reloads them: a
      // new trigger or idle size changes the figures read against it.
      state.paint({ field, text: "Saved" });
      await ccLoadData(state);
    } catch (error) { line.className = "cc-status error"; line.textContent = error.message; }
  };
  const whole = (input) => {
    const raw = String(input.value).replace(/[,_\s]/g, "");
    return /^\d+$/.test(raw) ? Number(raw) : input.value;
  };

  const autoSwitch = el("input", { type: "checkbox", className: "cc-switch", checked: !!card.auto_enabled, disabled: off });
  autoSwitch.onchange = () => save("auto_enabled", !!autoSwitch.checked);
  const trigger = el("input", { type: "number", className: "cc-number", min: card.min_tokens, step: 1000, value: String(card.trigger_tokens), disabled: off });
  trigger.onchange = () => save("trigger_tokens", whole(trigger));
  section.append(el("div", { className: "cc-setting cc-auto" },
    el("span", { className: "cc-name" }, "Auto compaction"), ccInfo(harness, "auto", "Auto compaction"),
    el("label", {}, autoSwitch, " On"), status("auto_enabled"),
    el("label", {}, "Trigger ", trigger, " tokens"), status("trigger_tokens"),
    ...[ccFloorNote(card, "trigger_tokens")].filter(Boolean),
    ccSources(card, [["auto_enabled", "switch"], ["trigger_tokens", "trigger"]])));

  const wait = el("select", { className: "cc-wait", disabled: off });
  wait.append(el("option", { value: "" }, "Off"));
  for (const minutes of card.idle_choices || []) wait.append(el("option", { value: String(minutes) }, `${minutes} min`));
  wait.value = card.idle_after_minutes == null ? "" : String(card.idle_after_minutes);
  wait.onchange = () => save("idle_after_minutes", wait.value === "" ? null : Number(wait.value));
  const size = el("input", { type: "number", className: "cc-number", min: card.min_tokens, step: 1000, value: String(card.idle_min_tokens), disabled: off });
  size.onchange = () => save("idle_min_tokens", whole(size));
  section.append(el("div", { className: "cc-setting cc-idle" },
    el("span", { className: "cc-name" }, "Idle compaction"), ccInfo(harness, "idle", "Idle compaction"),
    el("label", {}, "Wait ", wait), status("idle_after_minutes"),
    el("label", {}, "Idle size ", size, " tokens"), status("idle_min_tokens"),
    ...[ccFloorNote(card, "idle_min_tokens")].filter(Boolean),
    ccSources(card, [["idle_after_minutes", "wait"], ["idle_min_tokens", "idle size"]])));

  section.append(el("div", { className: "muted cc-life" },
    `Cache life: ${card.cache_life_minutes} min${card.cache_life_measured ? "" : " (cache life not measured)"}; a fixed engine value, not a setting.`));
  const applies = el("ul", { className: "cc-applies" });
  for (const part of card.applies || [])
    applies.append(el("li", { className: part.available ? "" : "muted" }, `${part.label}: ${part.note}`));
  section.append(el("div", { className: "cc-name" }, "What applies to this harness"), applies);
  if (flash && statuses[flash.field]) statuses[flash.field].textContent = flash.text;
  return section;
}

function ccDataRows(d) {
  const ctx = d.context || {};
  const trigger = d.settings?.trigger_tokens;
  const gaps = d.cold_by_gap || {};
  const cold = d.cold_returns || {};
  const cost = d.compaction_cost || {};
  const payoff = d.idle_payoff || {};
  return [
    ["Chats, model requests", `${d.chats} chats · ${d.requests} model requests`],
    ["Median context per request", ctx.median_tokens == null ? "no readings" : ccK(ctx.median_tokens)],
    [`Requests at or above the trigger (${ccK(trigger)})`, ctx.share_at_or_above_trigger == null ? "no readings"
      : `${ccPct(ctx.share_at_or_above_trigger)} (${ctx.at_or_above_trigger} of ${ctx.readings})`],
    ["Warm share: cache reads of input", !d.warm_share?.reported ? "not reported"
      : d.warm_share.share == null ? "no requests" : ccPct(d.warm_share.share)],
    ["Cold rate by idle gap", !gaps.reported ? `not reported${gaps.note ? ` (${gaps.note})` : ""}`
      : (gaps.buckets || []).map((b) => `${b.label}: ${b.rate == null ? "–" : ccPct(b.rate)} (${b.cold} of ${b.requests})`).join(" · "),
      `A request is cold when under ${ccPct(gaps.cold_share_under ?? 0.5)} of its input was read from the cache; the gap is the time since the chat's previous request.`],
    ["Cold returns at or above the idle size", !cold.reported ? "not reported"
      : `${cold.count} · tokens re-read ${cold.tokens_reread == null ? "not reported" : ccK(cold.tokens_reread)}`,
      "A request after a gap of at least the cache life; tokens re-read are its uncached input plus cache writes."],
    ["Compactions by cause, median before → after", CC_CAUSES.map((cause) => {
      const c = d.compactions?.by_cause?.[cause] || { count: 0 };
      const sizes = c.count && (c.median_before != null || c.median_after != null)
        ? ` (${ccK(c.median_before)} → ${ccK(c.median_after)})` : "";
      return `${cause} ${c.count}${sizes}`;
    }).join(" · ")],
    ["Idle compactions that paid off", `${payoff.followed ?? 0} followed by a message within 24 h · ${payoff.not_followed ?? 0} not followed`
      + (payoff.pending ? ` · ${payoff.pending} still within 24 h` : "")],
    ["Compaction cost", !cost.reported ? "not reported" : !cost.requests ? "none"
      : `${ccK(cost.total)} tokens over ${cost.requests} engine compaction request${cost.requests === 1 ? "" : "s"}`],
  ];
}

function ccData(state) {
  const { harness } = state;
  const section = el("section", { className: "hc-section cc-data" }, el("h4", {}, "Compaction data"));
  const switcher = el("div", { className: "cc-days" });
  for (const days of [7, 30]) {
    // Not .active-tab: its underline is absolutely positioned and would
    // span the page from a button that is not a containing block.
    const button = el("button", { type: "button", className: "act", ariaPressed: String(days === state.days) }, `${days} days`);
    button.onclick = () => { state.days = days; state.figures = null; state.paint(); return ccLoadData(state); };
    switcher.append(button);
  }
  // A repaint (after a save) shows the figures already loaded for this
  // period rather than going back to "Loading…".
  const shown = state.figures?.days === state.days ? state.figures.table : null;
  state.dataBody = shown
    ? el("div", { className: "cc-data-body" }, shown)
    : el("div", { className: "cc-data-body muted" }, "Loading…");
  section.append(switcher, state.dataBody);
  if (CC_QUOTA[harness])
    section.append(el("a", { className: "cc-quota", href: "#analytics-quota" },
      `Provider quota (${CC_QUOTA[harness]}) on the Analytics view →`));
  return section;
}

async function ccLoadData(state) {
  const body = state.dataBody, days = state.days;
  try {
    const d = await api(`/harnesses/${state.harness}/compaction-data?days=${days}`);
    if (body !== state.dataBody || days !== state.days) return;
    const table = el("dl", { className: "cc-figures" });
    for (const [label, value, caption] of ccDataRows(d)) {
      const dd = el("dd", {}, value);
      if (caption) dd.append(el("div", { className: "muted cc-caption" }, caption));
      table.append(el("dt", {}, label), dd);
    }
    state.figures = { days, table };
    body.className = "cc-data-body"; body.replaceChildren(table);
  } catch (error) {
    if (body !== state.dataBody) return;
    body.className = "cc-data-body error"; body.textContent = error.message;
  }
}

// One harness card: a header (name, provider, one summary line) that
// expands to its sections — Background conversion, then, on the compacting
// harnesses, Compaction settings and Compaction data. The browser remembers
// which cards are open; a compacting card reloads its saved row and its data
// each time it is expanded.
function harnessCard(harness, evidence, card, loadError, rerender) {
  const compacting = CC_HARNESSES.includes(harness);
  const host = el("div", { className: "harness-card" });
  const state = { harness, card, days: 7, open: ccExpanded().has(harness), dataBody: null };
  const loaded = compacting && !!card;
  state.paint = (flash) => {
    const summary = el("span", { className: "hc-summary muted" },
      evidence ? `Conversion ${evidence.tier}` : "No conversion hook");
    if (loaded) summary.append(` · ${ccSummary(state.card)}`);
    const head = el("button", { type: "button", className: "hc-head", ariaExpanded: String(state.open) },
      el("span", { className: "hc-chevron", ariaHidden: "true" }, state.open ? "▾" : "▸"),
      el("span", { className: "hc-title" }, el("strong", { className: "hc-name" }, harness),
        ...(compacting ? [" ", el("span", { className: "muted cc-label" }, CC_LABELS[harness])] : [])),
      summary);
    if (compacting && !card) head.append(el("span", { className: "error hc-error" },
      `Compaction settings unavailable: ${loadError?.message || "not returned"}`));
    head.onclick = () => {
      state.open = !state.open; ccRemember(harness, state.open); state.paint();
      if (state.open && loaded) return ccOpen(state);
    };
    host.replaceChildren(head);
    if (!state.open) return;
    const body = el("div", { className: "hc-body" }, conversionSection(harness, evidence, rerender));
    if (loaded) body.append(ccSettings(state, flash), ccData(state));
    host.append(body);
  };
  state.paint();
  if (state.open && loaded) ccLoadData(state);
  return host;
}

// Expanding reloads the saved row (another tab may have saved since), then
// the data for the selected period.
async function ccOpen(state) {
  try {
    const { harnesses = [] } = await api("/harnesses/compaction");
    const fresh = harnesses.find((card) => card.harness === state.harness);
    if (fresh) state.card = fresh;
  } catch { /* the settings already shown stand; the next expand retries */ }
  if (!state.open) return;
  state.paint();
  await ccLoadData(state);
}

async function renderShells(root) {
  const epoch = ++shellRenderEpoch;
  const { shells } = await api("/shells");
  if (epoch !== shellRenderEpoch) return;
  const { templates } = await api("/shell-templates");
  if (epoch !== shellRenderEpoch) return;
  root.replaceChildren();
  if (!shells.length) { root.append(el("div", { className: "card muted" }, "No shells.")); return; }
  if (selectedShell == null || !shells.find((s) => s.shell_id === selectedShell))
    selectedShell = shells[0].shell_id;
  const s = await api("/shells/" + selectedShell);
  if (epoch !== shellRenderEpoch) return;
  root.replaceChildren();

  // sticky identity sub-header
  const sub = el("div", { className: "subbar" });
  const idy = el("div", { className: "subbar-id" });
  idy.append(glassDropdown({
    items: shells.map((x) => ({
      value: x.shell_id, label: x.display_name,
      caption: x.shortname ? "/" + x.shortname : (x.flavor || ""),
    })),
    value: selectedShell,
    onChange: (v) => { selectedShell = Number(v); renderShells(root); },
  }));
  if (s.role) idy.append(el("div", { className: "kv" }, microlabel("Role"), el("span", {}, s.role)));
  if (s.mandate) idy.append(el("div", { className: "kv" }, microlabel("Mandate"), el("span", {}, s.mandate)));
  sub.append(idy);

  // new shell — modal trigger
  const newBtn = el("button", { className: "act", type: "button", textContent: "＋ New shell" });
  newBtn.onclick = () => openNewShellModal(templates, root);
  sub.append(newBtn);

  // rename shell — fix a display_name that got wonked at creation
  const renBtn = el("button", { className: "act", type: "button", textContent: "✎ Rename" });
  renBtn.onclick = async () => {
    const name = (prompt("New display name", s.display_name) || "").trim();
    if (!name || name === s.display_name) return;
    try {
      await api("/shells/" + selectedShell, "PATCH", { display_name: name });
      setStatus("shell renamed — " + name); renderShells(root);
    } catch (e) { toast("error: " + e.message); }
  };
  sub.append(renBtn);

  // delete shell — soft-delete the selected shell, then re-render
  const delBtn = el("button", { className: "act", type: "button", textContent: "✕ Delete shell" });
  delBtn.onclick = async () => {
    if (!confirm("Delete shell “" + s.display_name + "”?")) return;
    await api("/shells/" + selectedShell, "DELETE");
    selectedShell = null;
    renderShells(root);
  };
  sub.append(delBtn);
  // Default Models is fork-global config — the shell-scoped header (picker,
  // role/mandate, ＋New shell) is greyed out and inert there, not load-bearing.
  if (shellTab === "assignments" || shellTab === "models" || shellTab === "runs")
    sub.classList.add("subbar-inert");
  root.append(sub);

  // Harness is scoped to the selected shell. Skill Assignments and
  // Default Models are fork-global views nested here to keep shell setup in
  // one place. Hash navigation gives every section a reload-safe URL.
  const tabs = el("div", { className: "vtabs" });
  let runsBadge;
  for (const [key, label] of [["harness", "Harness"],
                              ["assignments", "Skill Assignments"],
                              ["models", "Default Models"], ["runs", "Runs"]]) {
    const b = el("button", { className: shellTab === key ? "active-tab" : "", type: "button", textContent: label });
    if (key === "runs") runsBadge = b;
    b.onclick = () => { location.hash = SHELL_TAB_HASH[key]; };
    tabs.append(b);
  }
  root.append(tabs);

  const pane = el("div", {
    className: "shell-pane" + (shellTab === "assignments" ? " skill-assignments" : ""),
  });
  root.append(pane);
  if (shellTab !== "runs") api("/runs?limit=1").then(({ attention_count }) => {
    if (epoch === shellRenderEpoch) runsBadge.textContent = `Runs (${attention_count})`;
  }).catch(() => { runsBadge.title = "Run count unavailable"; });
  if (shellTab === "runs") renderRunsFleet(pane, shells, runsBadge);
  else if (shellTab === "harness") renderHarness(pane, s);
  else if (shellTab === "models") renderDefaultModels(pane, s);
  else renderSkillAssignments(pane);
}

// Default Models — the flavor_defaults launch matrix: per flavor, a model per
// harness and ONE starred default harness (the two launch defaults run.py
// resolves at boot). Fork-global config — the selected shell's flavor leads,
// but the matrix is the same from any shell.
//
// One shared harness-first picker for Default Models.
// Focus opens Harness default + every exact locally available route for that
// harness. Search only filters that list; it is never itself a selectable
// value. Arrow keys move the highlight, Enter chooses it, and Escape/outside
// click closes without changing the current selection.

function nativeOptionLabel(optionId) {
  return optionId == null || optionId === "" ? "Harness default" : optionId;
}

function liveNativeHarnessBlock(harness, catalog) {
  if (harness !== "opencode") return null;
  const block = catalog.harnesses?.[harness];
  return block?.authority === "harness-live" && !block.stale && !block.error
    ? block : null;
}

function thinkingLevelState(harness, catalog, model, preferred = null) {
  if (harness === "vibe") return {
    disabled: true, selected: "", supported: [], native: false,
    requiresConfirmation: false,
    label: "Thinking control unavailable",
    guidance: "Vibe uses its native thinking behavior.",
  };
  if (!model) return {
    disabled: true, selected: "", supported: [], native: false,
    requiresConfirmation: false, label: "Harness default",
    guidance: "The harness chooses both model and thinking level.",
  };
  const block = catalog.harnesses?.[harness];
  const route = (block?.models || [])
    .find((candidate) => candidate.id === model);
  const liveBlock = liveNativeHarnessBlock(harness, catalog);
  if (harness === "opencode") {
    if (!liveBlock || !route || route.availability !== "available") return {
      disabled: true, selected: "", supported: [], native: true,
      requiresConfirmation: false,
      label: "Live options unavailable",
      guidance: block?.error
        ? `Current ${harness} discovery failed: ${block.error}`
        : `Retry ${harness} discovery before selecting this route.`,
    };
    const supported = [...(route.native_option_ids || [])];
    const requested = preferred == null || preferred === "" ? null : preferred;
    const disappeared = requested !== null && !supported.includes(requested);
    const selected = disappeared ? "" : requested || "";
    const support = route.harness_support_state
      ? ` Support: ${route.harness_support_state}`
        + (route.harness_version ? ` (${route.harness_version}).` : ".")
      : "";
    return {
      disabled: false, selected, supported, native: true,
      requiresConfirmation: disappeared,
      label: disappeared ? "Selection disappeared" : nativeOptionLabel(selected),
      guidance: disappeared
        ? `${requested} is no longer advertised for ${model}. Confirm Harness default or choose a current native option.`
        : selected
          ? `Native option ${selected} is advertised for ${model}.${support}`
          : `${model} uses the harness's current default.${support}`,
    };
  }
  const versionKeyed = ["claude", "codex", "kimi"].includes(harness);
  const evidence = route?.execution_evidence;
  if (versionKeyed && !evidence?.accepted) return {
    disabled: true, selected: "", supported: [], native: false,
    requiresConfirmation: false,
    rejectionCode: evidence?.code || "thinking_evidence_missing",
    label: evidence?.code === "thinking_evidence_stale" ? "Refresh required" : "Route unavailable",
    guidance: evidence?.message
      ? `${evidence.code}: ${evidence.message}`
      : "Execution-seat evidence is unavailable. Refresh models before saving this route.",
  };
  // Spec #160: the reserved Model default is always offered for a controlled
  // exact route, alongside its freshly proven named values.
  const supported = [
    "default",
    ...(route?.supported_efforts || []).filter((effort) => effort !== "default"),
  ];
  const fresh = Boolean(
    route && route.availability === "available"
    && (versionKeyed ? evidence?.accepted : !catalog.stale));
  // Decision #223: preselect the bind-time fallback chain — a stored effort
  // (manual override) wins, then high where advertised, then the reserved
  // Model default; no selection only when nothing is advertised.  Options
  // stay listed whenever the route advertises any levels.
  const selected = supported.includes(preferred)
    ? preferred
    : supported.includes("high")
      ? "high"
      : supported.includes("default") ? "default" : "";
  const support = route?.harness_support_state
    ? ` Support: ${route.harness_support_state}`
      + (route.harness_version ? ` (${route.harness_version}).` : ".")
    : "";
  if (!fresh) return {
    disabled: true, selected, supported, native: false,
    requiresConfirmation: false,
    label: selected ? thinkingLevelLabel(selected) : "Refresh required",
    guidance: "Refresh & verify Default Models before saving this route.",
  };
  return {
    disabled: false, selected, supported, native: false,
    requiresConfirmation: false,
    label: selected ? thinkingLevelLabel(selected) : "Choose Thinking level",
    guidance: !selected
      ? "Choose a supported Thinking level before saving."
      : selected === "default"
        ? `${model} runs at its own model-default thinking level.${support}`
        : `Thinking level ${selected} is proven for ${model}.${support}`,
  };
}

function thinkingLevelLabel(effort) {
  return effort === "default" ? "Model default" : effort;
}

function renderNativeOptionControl(select, harness, catalog, model, preferred = null) {
  const state = thinkingLevelState(harness, catalog, model, preferred);
  select.replaceChildren();
  if (state.native && !state.disabled) {
    if (state.requiresConfirmation) select.append(el("option", {
      value: "__sc_native_confirmation_required__",
      textContent: "Selection disappeared — confirm a choice",
      selected: true, disabled: true,
    }));
    select.append(el("option", {
      value: "", textContent: nativeOptionLabel(null),
      selected: !state.requiresConfirmation && !state.selected,
    }));
    for (const optionId of state.supported) select.append(el("option", {
      value: optionId,
      textContent: nativeOptionLabel(optionId),
      selected: !state.requiresConfirmation && optionId === state.selected,
    }));
  } else if (!state.supported.length) {
    select.append(el("option", {
      value: "", textContent: state.label, selected: true,
    }));
  } else {
    if (!state.selected) select.append(el("option", {
      value: "", textContent: "Choose Thinking level", selected: true,
      disabled: true,
    }));
    for (const effort of state.supported) select.append(el("option", {
      value: effort,
      textContent: thinkingLevelLabel(effort),
      selected: effort === state.selected,
    }));
  }
  select.disabled = state.disabled;
  select.title = state.guidance;
  return state;
}

function dmModelPicker(harness, cat, row, save, onRouteChanged = () => {}) {
  const data = cat.harnesses?.[harness] || { models: [] };
  const currentRoute = (data.models || []).find((m) => m.id === row.model);
  const liveBlock = liveNativeHarnessBlock(harness, cat);
  const currentAvailable = !row.model || (
    currentRoute && currentRoute.availability === "available"
      && (currentRoute.execution_evidence?.accepted || !cat.stale || Boolean(liveBlock))
      && currentRoute.execution_evidence?.accepted !== false);
  const current = el("span", {
    className: "dm-current" + (row.model ? "" : " dm-unset") +
      (currentAvailable ? "" : " dm-stale"),
    textContent: row.model
      ? row.model + (currentAvailable ? "" : " (stale)")
      : "Harness default",
    title: currentAvailable
      ? (currentRoute
        ? `${currentRoute.availability} · ${currentRoute.source || "unknown source"}`
        : "")
      : "This stored route is unavailable. Choose an available model or Harness default before launch.",
  });
  const input = el("input", { className: "dm-search",
                              placeholder: "Search models for " + harness,
                              role: "combobox", ariaExpanded: "false" });
  const results = el("div", { className: "dm-results", hidden: true });
  let open = false, highlighted = 0, choices = [];
  // Moving the highlight must never go through paint(). paint() rebuilds every
  // card node, so a repaint driven by hover destroys the card under the cursor
  // — mousedown lands on one node, the rebuild detaches it, mouseup lands on
  // its replacement, and with no common ancestor the browser never fires a
  // click. That is why picking a model by mouse did nothing and only
  // search-then-Enter worked. The highlight is presentational: move it in
  // place. paint() stays for changes that genuinely alter the list.
  let applyHighlight = () => {};
  const setHighlight = (i) => { highlighted = i; applyHighlight(); };

  const close = () => {
    open = false; highlighted = 0; input.value = "";
    input.ariaExpanded = "false"; paint();
  };
  const pick = async (value) => {
    try {
      const result = await save(value);
      if (result && Object.prototype.hasOwnProperty.call(result, "effort")) {
        row.effort = result.effort;
        row.effective_effort = result.effort;
      }
    } catch (e) {
      current.title = e.message;
      return;
    }
    row.model = value || null;
    current.textContent = value || "Harness default";
    current.classList.toggle("dm-unset", !value);
    current.classList.remove("dm-stale");
    onRouteChanged();
    close();
  };
  const routeSub = (m) => {
    if (liveBlock) {
      const count = (m.native_option_ids || []).length;
      return [`live · ${count} native option${count === 1 ? "" : "s"}`,
        m.harness_version, m.source].filter(Boolean).join(" · ");
    }
    const efforts = m.supported_efforts || [];
    const route = efforts.includes("high")
      ? "local · high-effort route" : "local route";
    return [route, m.harness_support_state, m.harness_version, m.source, m.release_date]
      .filter(Boolean).join(" · ");
  };

  const paint = () => {
    results.textContent = "";
    applyHighlight = () => {};   // the list this closed over is detached now
    if (!open) { results.hidden = true; return; }
    const q = input.value.trim();
    const hit = (m) => modelSearchHit(q, [m.id, m.name, m.family]);
    const models = (data.models || []).filter(
      (m) => m.availability === "available" && hit(m)
        && (m.execution_evidence?.accepted || !cat.stale || Boolean(liveBlock))
        && m.execution_evidence?.accepted !== false);
    choices = [
      ...(modelSearchHit(q, ["harness default"])
        ? [{ value: null, label: "Harness default", sub: "clear the model override" }]
        : []),
      ...models.map((m) => ({ value: m.id, label: m.id, sub: routeSub(m) })),
    ];
    highlighted = Math.max(0, Math.min(highlighted, choices.length - 1));
    results.append(el("div", { className: "dm-sect" },
      `${models.length} available model${models.length === 1 ? "" : "s"} for ${harness}`));
    const list = el("div", { className: "dm-cardlist", role: "listbox" });
    choices.forEach((choice, i) => {
      const card = el("button", {
        className: "dm-mcard", type: "button", role: "option",
        title: choice.value || "Harness default",
      });
      card.append(el("b", {}, choice.label),
        el("span", { className: "dm-mcard-sub" }, choice.sub));
      card.onmouseenter = () => setHighlight(i);
      card.onclick = () => pick(choice.value);
      list.append(card);
    });
    applyHighlight = () => {
      // Index loop, not forEach — `children` is a live HTMLCollection in the
      // browser and has no forEach, so an array method would silently no-op.
      for (let j = 0; j < list.children.length; j += 1) {
        const node = list.children[j];
        node.classList.toggle("dm-highlight", j === highlighted);
        node.ariaSelected = String(j === highlighted);
      }
      list.children[highlighted]?.scrollIntoView({ block: "nearest" });
    };
    results.append(list);
    applyHighlight();
    results.hidden = false;
  };

  input.onfocus = () => {
    if (!open) { open = true; highlighted = 0; input.ariaExpanded = "true"; paint(); }
  };
  input.oninput = () => { highlighted = 0; paint(); };
  input.onkeydown = (e) => {
    if (e.key === "Escape") { close(); input.blur(); return; }
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      const delta = e.key === "ArrowDown" ? 1 : -1;
      setHighlight(Math.max(0, Math.min(highlighted + delta, choices.length - 1)));
      return;
    }
    if (e.key === "Enter" && choices[highlighted]) {
      e.preventDefault();
      pick(choices[highlighted].value);
    }
  };
  // outside click collapses; chips/cards live inside `results`, so picks land
  // first. Self-unregisters once this render generation is detached.
  const outside = (e) => {
    if (!results.isConnected) { document.removeEventListener("mousedown", outside); return; }
    if (open && e.target !== input && !results.contains(e.target)) close();
  };
  document.addEventListener("mousedown", outside);
  return { current, input, results };
}

let modelCatalogue = null;
const supersededModelCatalogueGenerations = new Set();
// Views that display the catalogue hear every adoption, whichever request
// caused it. Whoever adds a listener removes it when its view closes.
const modelCatalogueListeners = new Set();
// What a view should show for a response it received: a response whose
// generation was superseded while it was in flight yields the page's catalogue.
function currentCatalogue(response) {
  return modelCatalogue
    && supersededModelCatalogueGenerations.has(response.catalogue_generation)
    ? modelCatalogue : response;
}

// `announce` is asked when the answer arrives, not when the request leaves: a
// caller whose view has gone by then still gets the catalogue adopted, but
// the "New models available!" notice stays silent.
async function loadModelCatalogue(refresh = false, { announce = () => true } = {}) {
  const catalog = await api(refresh ? "/models?refresh=1" : "/models");
  const generation = catalog.catalogue_generation;
  const baselineGeneration = modelCatalogue?.catalogue_generation;
  // Reads of an unchanged generation cannot supersede an in-flight refresh.
  // IDs are opaque: remember replaced generations and use publication times
  // to recognize older generations that this page has not seen before.
  if (generation && modelCatalogue) {
    if (generation === baselineGeneration
        || supersededModelCatalogueGenerations.has(generation)) return catalog;
    // Match the backend's UTC ISO timestamp ordering without losing microseconds
    // to Date.parse; the generation ID breaks ties only at identical timestamps.
    const completedAt = catalog.refresh_completed_at || catalog.fetched_at;
    const baselineCompletedAt = modelCatalogue.refresh_completed_at || modelCatalogue.fetched_at;
    if (completedAt && baselineCompletedAt && (completedAt < baselineCompletedAt
        || (completedAt === baselineCompletedAt && baselineGeneration
          && generation < baselineGeneration))) {
      supersededModelCatalogueGenerations.add(generation);
      return catalog;
    }
  }
  const generationChanged = generation && generation !== baselineGeneration;
  if (modelCatalogue && !catalog.stale && (refresh || generationChanged)) {
    const known = new Set(Object.entries(modelCatalogue.harnesses || {}).flatMap(
      ([harness, block]) => (block.models || []).map((model) => `${harness}/${model.id}`)));
    const added = Object.entries(catalog.harnesses || {}).flatMap(
      ([harness, block]) => (block.models || [])
        .filter((model) => model.availability === "available"
          && !known.has(`${harness}/${model.id}`))
        .map((model) => `${harness}: ${model.id}`));
    if (added.length && announce()) toast(`New models available!\n${added.join("\n")}`, { sticky: true });
  }
  // A failed refresh must not consume the baseline for the next successful read.
  if (!catalog.stale || !modelCatalogue) {
    if (baselineGeneration && generationChanged)
      supersededModelCatalogueGenerations.add(baselineGeneration);
    modelCatalogue = catalog;
    for (const listener of [...modelCatalogueListeners]) listener(catalog);
  }
  return catalog;
}

async function renderDefaultModels(root, s, catalogOverride = null) {
  root.textContent = "";
  let fd;
  try { fd = await api("/flavor-defaults"); }
  catch (e) { root.append(el("div", { className: "vpanel" }, "flavor-defaults error: " + e.message)); return; }
  let cat = { harnesses: {}, sources: [], fetched_at: null, stale: true };
  if (catalogOverride) cat = catalogOverride;
  else try { cat = await loadModelCatalogue(); } catch { /* picker shows Harness default only */ }

  const head = el("div", { className: "viewer-head" }, microlabel("Default Models"));
  const refresh = el("button", { className: "act", type: "button", textContent: "↻ Refresh & verify" });
  refresh.onclick = async () => {
    refresh.disabled = true;
    setStatus("refreshing model catalog and harnesses…");
    let refreshed = null;
    try {
      refreshed = await loadModelCatalogue(true);
      const verification = refreshed.verification || {};
      const warnings = refreshed.stale || verification.error || verification.route_error
        || Object.values(verification.harnesses || {}).some(
          (status) => status.error || status.support_state === "best-effort")
        || (verification.defaults || []).some((route) => route.runnable === false);
      setStatus(warnings
        ? "refresh complete — review verification warnings"
        : "model catalog and harnesses verified");
    } catch (e) {
      toast("catalog refresh error: " + e.message);
      setStatus("catalog and harness verification failed");
    }
    await renderDefaultModels(root, s, refreshed);
  };
  head.append(refresh);
  root.append(head);
  const when = cat.fetched_at ? new Date(cat.fetched_at).toLocaleString() : "never";
  root.append(el("div", { className: "dm-meta" },
    `catalog: ${(cat.sources || []).join(" + ") || "none"} · as of ${when}`
    + (cat.stale ? " (stale — live refresh failed)" : "")));

  const verification = cat.verification;
  if (!verification) {
    root.append(el("div", { className: "dm-meta" },
      "harnesses: not verified — use Refresh & verify on this fork"));
  } else {
    const panel = el("div", { className: "vpanel dm-verify" });
    panel.append(el("div", { className: "acc-group" }, "Fork verification"));
    const checked = verification.checked_at
      ? new Date(verification.checked_at).toLocaleString() : "unknown";
    panel.append(el("div", { className: "dm-meta dm-verify-meta" },
      `${verification.runtime || "runtime"} · checked ${checked}`));
    const harnessOrder = [...new Set([
      ...(fd.harnesses || []), ...Object.keys(verification.harnesses || {}),
    ])];
    for (const harness of harnessOrder) {
      const status = (verification.harnesses || {})[harness] || {};
      const verdict = status.error || [status.compatibility, status.support_state]
        .filter(Boolean).join(" · ") || (status.observed_version || status.version
          ? "detected" : "not checked");
      const stateClass = status.error ? "dm-verify-bad"
        : status.support_state === "best-effort" ? "dm-verify-warn"
          : "dm-verify-ok";
      panel.append(el("div", { className: "dm-verify-row" },
        el("span", { className: "dm-harness" }, harness),
        el("span", { className: "dm-current" },
          status.observed_version || status.version || "not installed"),
        el("span", { className: `dm-verify-state ${stateClass}` }, verdict)));
    }
    const summary = verification.summary || {};
    panel.append(el("div", { className: "dm-meta dm-verify-summary" },
      `harnesses: ${summary.harnesses_ready || 0}/${summary.harnesses_checked || 0} ready`
      + ` · exact defaults: ${summary.exact_routes_runnable || 0}/${summary.exact_routes || 0} runnable`
      + ` · harness-selected: ${summary.harness_defaults || 0}`));
    if (verification.error || verification.route_error) {
      panel.append(el("div", { className: "dm-verify-failure" },
        verification.error || verification.route_error));
    }
    for (const route of (verification.defaults || []).filter(
      (candidate) => candidate.runnable === false)) {
      panel.append(el("div", { className: "dm-verify-failure" },
        `${route.flavor} · ${route.harness} · ${route.model || "Harness default"}`
        + ` — ${route.reason || route.state}`));
    }
    root.append(panel);
  }

  // App-wide config: flavors in a stable alphabetical order (no shell-scoped
  // emphasis — the shell header above is inert on this tab), one card per
  // flavor with docs-style separation between cards.
  const flavors = Object.keys(fd.flavors).sort();
  const defaultHarnesses = new Set(fd.default_harnesses || fd.harnesses || []);
  for (const flavor of flavors) {
    const byHarness = Object.fromEntries((fd.flavors[flavor] || []).map((r) => [r.harness, r]));
    const panel = el("div", { className: "vpanel dm-card" });
    panel.append(el("div", { className: "acc-group" }, flavor));
    for (const h of fd.harnesses) {
      const row = byHarness[h] || { model: null, is_default: false };
      const star = el("input", { type: "radio", name: "dm-star-" + flavor,
                                 title: "star = default harness at launch" });
      star.checked = row.is_default;
      star.disabled = !defaultHarnesses.has(h);
      if (star.disabled) {
        star.title = "model configuration only — no interactive launch surface";
      }
      star.onchange = async () => {
        try {
          await api("/flavor-defaults", "POST", { flavor, harness: h, is_default: true });
          toast(`default harness: ${flavor} → ${h}`);
        } catch (e) { toast("error: " + e.message); }
        renderDefaultModels(root, s);   // reflect the sibling un-star
      };
      const thinking = el("select", {
        className: "dm-thinking",
        ariaLabel: `Thinking level for ${flavor} ${h}`,
      });
      let thinkingState;
      const paintThinking = () => {
        const preferred = row.effort ?? row.effective_effort;
        thinkingState = renderNativeOptionControl(
          thinking, h, cat, row.model, preferred);
      };
      thinking.onchange = async () => {
        if (!row.model || thinkingState.disabled) return;
        if (thinkingState.requiresConfirmation
            && thinking.value === "__sc_native_confirmation_required__") return;
        const effort = thinkingState.native ? thinking.value || null : thinking.value;
        if (!thinkingState.native && !effort) return;
        thinking.disabled = true;
        try {
          await api("/flavor-defaults", "POST", {
            flavor, harness: h, model: row.model, effort,
          });
          row.effort = effort;
          row.effective_effort = effort;
          row.effort_state = "controlled";
          toast(`${flavor} · ${h} · Thinking level → ${effort || "Harness default"}`);
        } catch (e) {
          toast("error: " + e.message);
        }
        paintThinking();
      };
      const picker = dmModelPicker(h, cat, row, async (value) => {
        try {
          if (!value) {
            await api("/flavor-defaults", "POST", {
              flavor, harness: h, model: null, effort: null,
            });
            row.effort_state = "harness-default";
            toast(`${flavor} · ${h} → (harness default)`);
            return { effort: null };
          }
          if (h === "vibe") {
            await api("/flavor-defaults", "POST", {
              flavor, harness: h, model: value, effort: null,
            });
            row.effort_state = "unavailable";
            toast(`${flavor} · ${h} → ${value}`);
            return { effort: null };
          }
          const state = thinkingLevelState(
            h, cat, value, row.effort ?? row.effective_effort);
          if (state.disabled) throw new Error(state.guidance);
          if (state.requiresConfirmation) {
            row.effort_state = "selection-required";
            toast(`Confirm Harness default or choose a native option to save ${value}.`);
            return { pending: true };
          }
          const effort = state.native ? state.selected || null : state.selected;
          await api("/flavor-defaults", "POST", {
            flavor, harness: h, model: value, effort,
          });
          row.effort_state = "controlled";
          toast(`${flavor} · ${h} → ${value} · ${effort || "Harness default"}`);
          return { effort };
        } catch (e) { toast("error: " + e.message); throw e; }
      }, paintThinking);
      paintThinking();
      panel.append(el("div", { className: "dm-row" },
        star, el("span", { className: "dm-harness" }, h),
        picker.current, picker.input, thinking));
      panel.append(picker.results);   // full-width, collapsed until typed into
    }
    root.append(panel);
  }
  root.append(el("div", { className: "dm-note" },
    "★ = default harness at launch. Model overrides must be exact locally available routes; Harness default clears the override."));
}

// Harness — the shell's surfaces as grouped accordions: Operational
// (current_state is the one editable field — the API exposes nothing else),
// then the law-curated identity (read-only by design, Laws 2–4 / 7), then the
// record. Char/token readout spans everything below it.
function renderHarness(root, s) {
  const conversion = el("section", { className: "conversion-status" });
  root.append(conversion);
  renderConversionStatus(conversion);
  const groups = [{ title: "Operational", items: [
    { label: "CURRENT STATE", text: s.current_state || "", editable: true },
    ...(s.system_prompt ? [{ label: "SYSTEM PROMPT", text: s.system_prompt }] : []),
  ] }];

  const idy = [];
  if (s.seed?.length) idy.push({
    label: `SEED (${s.seed.length})`,
    text: s.seed.map((e) => e.body).join("\n"),
    node: entryList(s.seed.map((e) => ({ d: e.entry_date, body: e.body }))),
  });
  if (s.lns?.length) idy.push({
    label: `LESSONS & STANCES (${s.lns.length})`,
    text: s.lns.map((e) => e.body).join("\n"),
    node: entryList(s.lns.map((e) => ({ body: e.body }))),
  });
  if (s.lineage_seed) idy.push({ label: "LINEAGE SEED", text: s.lineage_seed });
  if (idy.length) groups.push({ title: "Identity — law-curated, read-only", items: idy });

  if (s.decisions?.length) groups.push({ title: "Record", items: [{
    label: `RECENT DECISIONS (${s.decisions.length})`,
    text: s.decisions.map((e) => e.decision).join("\n"),
    node: entryList(s.decisions.map((e) => ({
      d: `${e.decision_date || ""} ${e.priority || ""}`.trim(), body: e.decision }))),
  }] });

  const all = groups.flatMap((g) => g.items);
  root.append(
    el("div", { className: "viewer-head" }, microlabel("Harness")),
    statRow([["Char Count", fmt(all.reduce((n, x) => n + x.text.length, 0))],
             ["Est. Tokens", "~" + fmt(approxTokens(all.map((x) => x.text).join("")))]]));

  const panel = el("div", { className: "vpanel acc-panel" });
  for (const g of groups) {
    panel.append(el("div", { className: "acc-group" }, g.title));
    for (const sec of g.items) panel.append(accordion(sec, s));
  }
  root.append(panel);
}

function entryList(entries) {
  const box = el("div", {});
  for (const e of entries) box.append(el("div", { className: "seed-entry" },
    ...(e.d ? [el("div", { className: "d", textContent: e.d })] : []),
    mdBlock(e.body)));
  return box;
}

function accordion(sec, s) {
  const d = el("details", { className: "acc" });
  d.append(el("summary", {}, el("span", { className: "acc-label" }, sec.label)));
  const body = el("div", { className: "acc-body" });
  if (sec.editable) {
    const pen = el("button", { className: "pencil", type: "button", title: "Edit current_state", textContent: "✎" });
    pen.onclick = () => openEditModal({
      title: "current_state — " + s.display_name,
      value: s.current_state,
      onSave: async (v) => {
        await api("/shells/" + s.shell_id, "PATCH", { current_state: v });
        setStatus("saved current_state"); load("shells");
      },
    });
    body.append(pen);
  }
  body.append(sec.node || (sec.text ? mdBlock(sec.text) : el("div", { className: "acc-text" }, "—")));
  d.append(body);
  return d;
}

// ── Skill Assignments (catalogue, sectioned) ─────────────────────────────────
async function renderSkillAssignments(root) {
  const { skills, shells, flavors } = await api("/skills");
  const bespokeShells = shells.filter((sh) => !sh.flavor);
  root.replaceChildren();
  root.append(el("div", { className: "muted" },
    "Assign each skill once per standard flavor. Every shell of that flavor inherits the same pack. Bespoke shells remain individually assignable."));
  for (const sec of groupSkills(skills, { alwaysRepo: true })) {
    const wrap = el("div", { className: "bucket" });
    const h = el("h2", {}, `${sec.label} `, el("span", { className: "count" }, String(sec.skills.length)));
    wrap.append(h);
    if (SECTION_NOTE[sec.key]) wrap.append(el("div", { className: "muted note" }, SECTION_NOTE[sec.key]));
    if (!sec.skills.length) {
      wrap.append(el("div", { className: "card muted" },
        "No repo skills yet — author one with the local_skill_management skill (file → seed → grant → snapshot)."));
      root.append(wrap);
      continue;
    }
    const card = el("div", { className: "card skills" });
    for (const s of sec.skills) card.append(skillRow(s, flavors, bespokeShells));
    wrap.append(card);
    root.append(wrap);
  }
}

function skillRow(s, flavors, bespokeShells) {
  const row = el("details", { className: "skill" });
  // collapsed row stays quiet: mono name + truncated description, no badges —
  // origin/section is the group header, grants live in the expanded body
  const head = el("summary", { className: "skill-head" });
  head.append(
    el("b", { className: "skill-name mono" }, s.name),
    el("span", { className: "muted desc", textContent: (s.description || "").split("\n")[0] }));
  row.append(head);

  const body = el("div", { className: "skill-body" });
  if (s.command) body.append(el("div", { className: "tag" }, "command: ", el("code", {}, s.command)));

  // One row per standard flavor, then one row per Bespoke shell.
  const gr = el("div", { className: "grants" });
  gr.append(el("label", { className: "k", textContent: "assigned to" }));
  const list = el("div", { className: "grant-list" });
  list.append(el("div", { className: "k", textContent: "Standard flavors" }));
  for (const fl of flavors) {
    const sw = toggleSwitch(s.granted_flavors.includes(fl.flavor), async (next, cb) => {
      try {
        await api(`/flavors/${encodeURIComponent(fl.flavor)}/skills/${s.skill_id}`,
          "PUT", { granted: next });
        setStatus(`${fl.flavor} flavor pack updated`);
        const i = s.granted_flavors.indexOf(fl.flavor);
        if (next && i < 0) s.granted_flavors.push(fl.flavor);
        if (!next && i >= 0) s.granted_flavors.splice(i, 1);
      } catch (e) { toast("error: " + e.message); cb.checked = !next; }
    });
    list.append(el("div", { className: "grant-row" },
      sw,
      el("span", { className: "grant-name" }, fl.flavor,
        el("span", { className: "muted", textContent: fl.role ? " · " + fl.role : "" }))));
  }
  if (bespokeShells.length)
    list.append(el("div", { className: "k", textContent: "Bespoke shells" }));
  for (const sh of bespokeShells) {
    const sw = toggleSwitch(s.granted_shells.includes(sh.shell_id), async (next, cb) => {
      try {
        await api(`/shells/${sh.shell_id}/skills/${s.skill_id}`, "PUT", { granted: next });
        setStatus(`${sh.display_name} Bespoke pack updated`);
        const i = s.granted_shells.indexOf(sh.shell_id);
        if (next && i < 0) s.granted_shells.push(sh.shell_id);
        if (!next && i >= 0) s.granted_shells.splice(i, 1);
      } catch (e) { toast("error: " + e.message); cb.checked = !next; }
    });
    list.append(el("div", { className: "grant-row" },
      sw,
      el("span", { className: "grant-name" }, sh.display_name,
        el("span", { className: "muted",
          textContent: sh.shortname ? " /" + sh.shortname : "" }))));
  }
  gr.append(list);
  body.append(gr);

  // full procedure body opens in the viewer modal (800×650)
  const view = el("button", { className: "act", textContent: "view content" });
  view.onclick = () => openSkillContentModal(s);
  body.append(view);
  row.append(body);
  return row;
}

// ── Roadmap ───────────────────────────────────────────────────────────────────
// Board order: the committed funnel (in_progress → long_term), then brainstorm/
// retired, with delivered (shipped) parked at the bottom of the list.
const STATUSES = ["in_progress", "next", "near_term", "long_term", "brainstorm", "retired", "shipped"];
const SLABEL = { brainstorm: "Brainstorm", in_progress: "In Progress", next: "Next", near_term: "Near Term", long_term: "Long Term", shipped: "Shipped", retired: "Retired" };
// The five stages that sequence (carry dependency edges). brainstorm/retired are
// excluded from the Flow graph and the blocker editor — they don't relate yet.
const FLOW_STAGES = ["in_progress", "next", "near_term", "long_term", "shipped"];
let roadmapFilter = null;            // null = show all (default); single-select
let roadmapView = "board";           // "board" | "flow"
let roadmapFeatureId = null;          // exact #roadmap-feature-<id> modal route
let roadmapQuery = "";               // board search; persists across re-renders
const roadmapCollapsed = new Set();  // statuses whose section is collapsed

// All features in the sequencing stages, flattened — the candidate pool for a
// feature's "blocked by" picker and the node set of the Flow graph.
function flowCandidates(buckets) {
  const out = [];
  for (const b of buckets) if (FLOW_STAGES.includes(b.status))
    for (const f of b.features) out.push(f);
  return out;
}

async function renderRoadmap(root) {
  const { buckets, projects = [] } = await api("/roadmap");
  root.replaceChildren();

  // Search rides first under the header — but only on the Board sub-view. Flow
  // is a dependency graph, not a list to scan, so it carries no search box.
  // drawBoard (defined below, hoisted) repaints just the results on keystroke so
  // the box keeps focus.
  if (roadmapView === "board") {
    root.append(searchBar("search features…", roadmapQuery, (v) => { roadmapQuery = v; drawBoard(); }));
  }

  // Board ⇄ Flow segmented toggle. The sub-view rides in the URL hash (#roadmap =
  // board, #roadmap-flow = flow) so it's deep-linkable and refresh-stable;
  // routeFromHash sets roadmapView and re-renders.
  const toggle = el("div", { className: "filters centered seg view-toggle" });
  for (const [mode, label] of [["board", "Board"], ["flow", "Flow"]]) {
    const b = el("button", { className: "chip" + (roadmapView === mode ? " on" : ""), textContent: label });
    b.onclick = () => { location.hash = mode === "flow" ? "roadmap-flow" : "roadmap"; };
    toggle.append(b);
  }
  root.append(toggle);

  if (roadmapView === "flow") { await renderRoadmapFlow(root, buckets, projects); return; }

  const candidates = flowCandidates(buckets);

  // separated pill filters, centered; re-click the active one to clear → show all
  const bar = el("div", { className: "filters centered" });
  for (const s of STATUSES) {
    const chip = el("button", { className: "chip" + (roadmapFilter === s ? " on" : ""), textContent: SLABEL[s] });
    chip.onclick = () => {
      roadmapFilter = roadmapFilter === s ? null : s;
      renderRoadmap(root);
    };
    bar.append(chip);
  }
  root.append(bar);

  // Results repaint in place: filter to the single selected status, then narrow
  // by the search query (feature title / work-stream). The Board is a
  // workload-per-horizon view (status sections); work-stream grouping lives in
  // the Flow view, not here.
  const results = el("div", {});
  root.append(results);
  function drawBoard() {
    const q = roadmapQuery.trim().toLowerCase();
    const byStatus = roadmapFilter ? buckets.filter((b) => b.status === roadmapFilter) : buckets;
    const shown = q
      ? byStatus
          .map((b) => ({ ...b, features: b.features.filter((f) =>
            `${f.title || ""} #${f.feature_id} ${f.project_title || ""}`.toLowerCase().includes(q)) }))
          .filter((b) => b.features.length)
      : byStatus;
    results.replaceChildren();
    if (!shown.length) {
      results.append(el("div", { className: "muted" },
        q ? "No features match." : "No features in the selected stage."));
      return;
    }
    for (const b of shown) {
      const sec = el("div", { className: "bucket" + (roadmapCollapsed.has(b.status) ? " collapsed" : "") });
      const h = el("h2", {}, b.label, el("span", { className: "count" }, String(b.features.length)));
      h.onclick = () => {
        roadmapCollapsed.has(b.status) ? roadmapCollapsed.delete(b.status) : roadmapCollapsed.add(b.status);
        drawBoard();
      };
      sec.append(h);
      for (const f of b.features) sec.append(featureCard(f, candidates, projects));
      results.append(sec);
    }
  }
  drawBoard();
  if (roadmapFeatureId !== null) {
    const requested = roadmapFeatureId;
    roadmapFeatureId = null;
    const feature = buckets.flatMap((bucket) => bucket.features)
      .find((item) => item.feature_id === requested);
    if (feature) openFeatureModal(feature, candidates, projects);
    else toast(`feature #${requested} not found`);
  }
}

// Flow view: one section per work-stream (project). Inside a section the
// work-stream's features lay out left→right by planning stage (the sequence),
// and an SVG overlay wires dependencies (prerequisite → dependent). Pure DOM +
// measured coordinates — no diagram library. Work-streams are the user's
// "feature" (e.g. "Meeting Intelligence" = the mi-capture project); unassigned
// features collect in a trailing "Ungrouped" section. Shipped features are
// excluded from the Flow view entirely — it's for what's still in play; shipped
// work lives on in Board view (and stays depend-on-able in its blocker picker).
const SVGNS = "http://www.w3.org/2000/svg";
async function renderRoadmapFlow(root, buckets, projects = []) {
  const stageOf = {};
  for (const b of buckets) if (FLOW_STAGES.includes(b.status))
    for (const f of b.features) stageOf[f.feature_id] = b.status;
  // Full sequencing pool including shipped — shipped renders as a wire-free
  // "done" list in the leftmost column of each work-stream (see buildFlowGraph).
  const feats = flowCandidates(buckets);
  // The blocker/depends-on picker in the modal still spans every sequencing
  // feature, shipped included.
  const candidates = feats;
  if (!feats.length) {
    root.append(el("div", { className: "muted" }, "No features in the sequencing stages yet."));
    return;
  }


  // Group the sequencing features by work-stream (project_id; null = ungrouped).
  const byProj = new Map();   // key (project_id | null) → { title, features }
  for (const f of feats) {
    const key = f.project_id ?? null;
    if (!byProj.has(key)) byProj.set(key, { title: f.project_title || null, features: [] });
    byProj.get(key).features.push(f);
  }
  const order = projects.map((p) => p.project_id).filter((id) => byProj.has(id));
  for (const key of byProj.keys()) if (key !== null && !order.includes(key)) order.push(key);
  if (byProj.has(null)) order.push(null);

  let anyEdge = false;
  for (const key of order) {
    const grp = byProj.get(key);
    if (grp.features.every((f) => stageOf[f.feature_id] === "shipped")) continue;
    const title = key === null ? "Ungrouped" : (grp.title || ("project #" + key));
    const section = el("div", { className: "flow-stream" });
    section.append(el("h2", { className: "flow-stream-head" }, title));
    const { wrap, edges } = buildFlowGraph(grp.features, stageOf, candidates, projects);
    anyEdge = anyEdge || edges > 0;
    section.append(wrap);
    root.append(section);
  }

  root.append(el("div", { className: "muted flow-hint" }, anyEdge
    ? "Wires run prerequisite → dependent (what must come first). Set a feature's “depends on” in Board view."
    : "No dependencies set — wire one by opening a feature in Board view and setting its “depends on”."));
}

// Build one work-stream's graph: stage columns scoped to `features`, plus an SVG
// overlay wiring dependency edges (prerequisite → dependent) whose endpoints are
// both in this set. Returns { wrap element, edges count }.
function buildFlowGraph(features, stageOf, candidates = [], projects = []) {
  const shownIds = new Set(features.map((f) => f.feature_id));
  const wrap = el("div", { className: "flow-wrap" });
  const inner = el("div", { className: "flow-inner" });
  const svg = document.createElementNS(SVGNS, "svg");
  svg.setAttribute("class", "flow-wires");
  const cols = el("div", { className: "flow-cols" });

  // Column order puts shipped LEFT as a wire-free "done" list; the four
  // sequencing stages follow left→right toward the horizon. (FLOW_STAGES keeps
  // shipped last for the data model; this is purely the Flow column layout.)
  const COL_ORDER = ["shipped", "in_progress", "next", "near_term", "long_term"];
  const cardOf = {};   // feature_id → card element, for wire endpoints
  for (const s of COL_ORDER) {
    const inStage = features.filter((f) => stageOf[f.feature_id] === s);
    if (!inStage.length) continue;
    const col = el("div", { className: "flow-col " + s });
    col.append(el("div", { className: "flow-col-head" }, SLABEL[s]));
    for (const f of inStage) {
      const card = el("div", { className: "flow-card " + s });
      card.dataset.fid = String(f.feature_id);
      // Shipped titles are concatenated to a reasonable length (full name in the
      // tooltip) — these cards are a compact list, not the wired sequence.
      const full = f.title || "(untitled)";
      const shown = s === "shipped" && full.length > 32 ? full.slice(0, 31).trimEnd() + "…" : full;
      card.append(el("div", { className: "flow-card-title", title: `#${f.feature_id} ${full}` }, shown,
        el("span", { className: "idnum" }, " #" + f.feature_id)));
      // Shipped cards are a title-only "done" list — no owner pill, flag count,
      // or doc links. The other stages carry the full meta + doc rows.
      if (s !== "shipped") {
        const m = el("div", { className: "flow-card-meta" });
        if (f.owner) m.append(el("span", { className: "pill " + s }, f.owner));
        if (f.open_flags?.length) m.append(el("span", { className: "pill warn" }, f.open_flags.length + " ⚑"));
        if (m.childNodes.length) card.append(m);
        // md-converter open-links, one per spec/doc (same /open redirect the Board
        // card uses). Compact: "spec v1 ↗" / "doc ↗".
        const docs = f.documents || [];
        if (docs.length) {
          const dl = el("div", { className: "flow-card-docs" });
          for (const d of docs) dl.append(el("a", {
            className: "flow-doc-link", href: "/api/documents/" + d.document_id + "/open",
            target: "_blank", rel: "noopener",
            title: `#${d.document_id}${d.title ? " " + d.title : ""}`,
            textContent: (d.kind === "doc" ? "doc" : `${d.kind} v${d.seq}`) + " ↗" }));
          card.append(dl);
        }
      }
      // Click anywhere on the card (except a doc link) opens the edit modal.
      card.onclick = (e) => { if (e.target.closest("a")) return; openFeatureModal(f, candidates, projects); };
      col.append(card);
      cardOf[f.feature_id] = card;
    }
    cols.append(col);
  }

  inner.append(svg, cols);
  wrap.append(inner);

  // Dependency edges (prerequisite → dependent), endpoints both in this section.
  // Shipped cards are a wire-free "done" list — skip any edge that touches a
  // shipped node on EITHER end (a done prerequisite isn't worth drawing, and a
  // shipped dependent would point backward from the left-hand list).
  const edgeList = [];
  for (const f of features) for (const b of (f.blockers || []))
    if (shownIds.has(b) && stageOf[b] !== "shipped" && stageOf[f.feature_id] !== "shipped")
      edgeList.push([b, f.feature_id]);

  // Draw once the columns have laid out. Coordinates are relative to .flow-inner;
  // connect the source card's right edge to the target's left, horizontal-tangent.
  const draw = () => {
    if (!inner.isConnected) return;
    const base = inner.getBoundingClientRect();
    const w = inner.scrollWidth, h = inner.scrollHeight;
    svg.setAttribute("width", w); svg.setAttribute("height", h);
    svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
    const arrow = document.createElementNS(SVGNS, "marker");
    arrow.setAttribute("id", "flowArrow");
    arrow.setAttribute("viewBox", "0 0 8 8");
    arrow.setAttribute("refX", "7"); arrow.setAttribute("refY", "4");
    arrow.setAttribute("markerWidth", "6"); arrow.setAttribute("markerHeight", "6");
    arrow.setAttribute("orient", "auto-start-reverse");
    const head = document.createElementNS(SVGNS, "path");
    head.setAttribute("d", "M0 0 L8 4 L0 8 z");
    head.setAttribute("fill", "context-stroke");
    arrow.append(head);
    const defs = document.createElementNS(SVGNS, "defs");
    defs.append(arrow);
    svg.replaceChildren(defs);
    for (const [from, to] of edgeList) {
      const a = cardOf[from], z = cardOf[to];
      if (!a || !z) continue;
      const ra = a.getBoundingClientRect(), rz = z.getBoundingClientRect();
      const x1 = ra.right - base.left, y1 = ra.top - base.top + ra.height / 2;
      const x2 = rz.left  - base.left, y2 = rz.top - base.top + rz.height / 2;
      const dx = Math.max(40, Math.abs(x2 - x1) * 0.4);
      const path = document.createElementNS(SVGNS, "path");
      path.setAttribute("d", `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`);
      path.setAttribute("class", "flow-wire");
      path.setAttribute("marker-end", "url(#flowArrow)");
      path.dataset.from = String(from); path.dataset.to = String(to);
      svg.append(path);
    }
  };
  requestAnimationFrame(draw);

  // Redraw on resize; the listener removes itself once this section is replaced.
  const onResize = () => { inner.isConnected ? draw() : window.removeEventListener("resize", onResize); };
  window.addEventListener("resize", onResize);

  // Hover a card → spotlight its incident wires and the cards they touch.
  for (const card of Object.values(cardOf)) {
    card.onmouseenter = () => {
      const fid = card.dataset.fid;
      const lit = new Set([fid]);
      wrap.classList.add("flow-hover");
      for (const p of svg.querySelectorAll(".flow-wire")) {
        const on = p.dataset.from === fid || p.dataset.to === fid;
        p.classList.toggle("lit", on);
        if (on) { lit.add(p.dataset.from); lit.add(p.dataset.to); }
      }
      for (const id in cardOf) cardOf[id].classList.toggle("lit", lit.has(id));
    };
    card.onmouseleave = () => {
      wrap.classList.remove("flow-hover");
      for (const p of svg.querySelectorAll(".flow-wire")) p.classList.remove("lit");
      for (const id in cardOf) cardOf[id].classList.remove("lit");
    };
  }

  return { wrap, edges: edgeList.length };
}

// The editable form for one feature: title / status / project / summary /
// depends-on, then tasks, then specs and docs in their own sections, then open
// flags. Returns { node, save } — `node` carries no Save button (the caller
// supplies one: inline in the Board card, or the modal footer), and `save()`
// performs the PATCH + blockers PUT. Shared by the Board card's inline expand
// and the click-to-open edit modal so there is exactly one editor.
function featureForm(f, candidates = [], projects = []) {
  const body = el("div", { className: "feature-body" });

  // editable: title / status / summary / sort
  const title = el("input", { type: "text", value: f.title || "" });
  const status = el("select", {});
  for (const s of STATUSES) status.append(el("option", { value: s, selected: s === f.roadmap_status, textContent: s }));
  const summary = el("textarea", { value: f.summary || "", rows: 7 });

  // project (work-stream) picker — drives the Board's grouping. Options: none,
  // each active work-stream, then "＋ new…" which creates one inline (POST) and
  // selects it without a reload, so unsaved title/summary edits survive.
  const project = el("select", { className: "project-select" });
  const NEW = "__new__";
  project.append(el("option", { value: "", selected: !f.project_id, textContent: "— none —" }));
  for (const p of projects) project.append(el("option", {
    value: String(p.project_id), selected: p.project_id === f.project_id, textContent: p.title }));
  const newOpt = el("option", { value: NEW, textContent: "＋ new work-stream…" });
  project.append(newOpt);
  let prevProject = project.value;
  project.onchange = async () => {
    if (project.value !== NEW) { prevProject = project.value; return; }
    const name = (prompt("New work-stream name:") || "").trim();
    if (!name) { project.value = prevProject; return; }
    try {
      const p = await api("/projects", "POST", { title: name });
      const opt = el("option", { value: String(p.project_id), textContent: p.title });
      project.insertBefore(opt, newOpt);
      project.value = String(p.project_id);
      prevProject = project.value;
    } catch (e) { project.value = prevProject; toast("error: " + e.message); }
  };

  // "depends on" editor — a multi-select of OTHER sequencing-stage features this
  // one must come after (stored as blocker edges; the Flow view wires them).
  // Only shown for the five real stages; brainstorm/retired don't relate yet.
  const realStage = FLOW_STAGES.includes(f.roadmap_status);
  let blockerSelect = null;
  if (realStage) {
    const others = candidates.filter((c) => c.feature_id !== f.feature_id);
    if (others.length) {
      blockerSelect = el("select", { multiple: true, className: "blocker-select",
        size: Math.min(6, others.length) });
      const cur = new Set(f.blockers || []);
      for (const c of others) blockerSelect.append(el("option", {
        value: String(c.feature_id), selected: cur.has(c.feature_id),
        textContent: `#${c.feature_id} ${c.title || "(untitled)"}` }));
    }
  }

  const gridKids = [
    el("span", { className: "k" }, "title"), title,
    el("span", { className: "k" }, "status"), status,
    el("span", { className: "k" }, "project"), project,
    el("span", { className: "k" }, "summary"), summary,
  ];
  if (blockerSelect) gridKids.push(
    el("span", { className: "k" }, "depends on"), blockerSelect);
  body.append(el("div", { className: "grid2" }, ...gridKids));

  // tasks — the spec's implementation plan, in order; done = checked + struck
  const tasks = f.tasks || [];
  const doneCount = tasks.filter((t) => t.status === "done").length;
  if (tasks.length) {
    body.append(el("label", { className: "k", textContent: `tasks (${doneCount}/${tasks.length})` }));
    const ul = el("ul", { className: "task-list" });
    for (const t of tasks) {
      const done = t.status === "done";
      const li = el("li", { className: done ? "done" : (t.status === "in_progress" ? "wip" : "") });
      li.append(el("span", { className: "box", textContent: done ? "☑" : "☐" }));
      li.append(el("span", { className: "t" }, t.title || ""));
      ul.append(li);
    }
    body.append(ul);
  }

  // documents — specs (editable/frozen per state) and docs (read-only here; the
  // Documents tab is where docs are edited) shown in their own labelled sections.
  const docs = f.documents || [];
  const specs = docs.filter((d) => d.kind !== "doc");
  const reads = docs.filter((d) => d.kind === "doc");
  if (specs.length) {
    const sec = el("div", { className: "doc-section" });
    sec.append(el("label", { className: "k", textContent: "specs" }));
    for (const d of specs) sec.append(docBlock(d, { readOnly: false }));
    body.append(sec);
  }
  if (reads.length) {
    const sec = el("div", { className: "doc-section" });
    sec.append(el("label", { className: "k", textContent: "docs" }));
    for (const d of reads) sec.append(docBlock(d, { readOnly: true }));
    body.append(sec);
  }

  // open flags = blockers
  if (f.open_flags?.length) {
    const fl = el("div", {});
    fl.append(el("label", { className: "k", textContent: "blockers (open flags)" }));
    for (const x of f.open_flags) fl.append(el("div", { className: "tag" }, `${x.display_name || ""} ${x.description || ""}`));
    body.append(fl);
  }

  const save = async () => {
    await api("/roadmap/" + f.feature_id, "PATCH",
              { title: title.value, roadmap_status: status.value, summary: summary.value,
                project_id: project.value && project.value !== NEW ? Number(project.value) : null });
    if (blockerSelect) {
      const ids = [...blockerSelect.selectedOptions].map((o) => Number(o.value));
      await api("/roadmap/" + f.feature_id + "/blockers", "PUT", { blocked_by: ids });
    }
  };

  return { node: body, save };
}

// Click-to-open edit modal — the same editor as the Board card's inline expand,
// reachable from any card (small Flow cards, shipped cards, and the Board card's
// ⤢ button). Cancel bottom-left / Save bottom-right; reloads the roadmap on save.
function openFeatureModal(f, candidates = [], projects = []) {
  const { node, save } = featureForm(f, candidates, projects);
  const saveBtn = el("button", { className: "act primary", type: "button", textContent: "Save" });
  const cancel = el("button", { className: "act", type: "button", textContent: "Cancel" });
  const close = openActionModal({
    title: (f.title || "(untitled)") + "  #" + f.feature_id,
    bodyNode: node, dismissNode: cancel, actionNode: saveBtn,
    width: 680, height: 720,
  });
  saveBtn.onclick = async () => {
    saveBtn.disabled = true; saveBtn.textContent = "Saving…";
    try { await save(); close(); setStatus("feature saved"); load("roadmap"); }
    catch (e) { toast("error: " + e.message); saveBtn.disabled = false; saveBtn.textContent = "Save"; }
  };
  cancel.onclick = close;
}

function featureCard(f, candidates = [], projects = []) {
  // Expandable box: collapsed shows title + status/owner pills + a one-line
  // summary preview; expanded reveals the editable fields, docs, and blockers.
  // The ⤢ button in the head opens the same editor in a modal.
  const c = el("details", { className: "card feature" });
  // Side-bar colour: shipped specs are grey regardless of plan state. Otherwise
  // by spec-task (implementation plan) completion — all done = green, any still
  // open = sunset orange. No tasks (and not shipped) = no side bar.
  const tasks = f.tasks || [];
  const doneCount = tasks.filter((t) => t.status === "done").length;
  if (f.roadmap_status === "shipped") c.classList.add("shipped-bar");
  else if (tasks.length) c.classList.add("has-tasks", doneCount === tasks.length ? "tasks-done" : "tasks-open");
  const sum = el("summary", { className: "feature-head" });
  sum.append(el("span", { className: "feature-title" }, f.title || "(untitled)",
    el("span", { className: "idnum" }, " #" + f.feature_id)));
  const meta = el("span", { className: "feature-meta" });
  meta.append(el("span", { className: "pill " + f.roadmap_status, textContent: SLABEL[f.roadmap_status] || f.roadmap_status }));
  if (f.owner) meta.append(el("span", { className: "pill " + f.roadmap_status, textContent: f.owner }));
  if (f.open_flags?.length) meta.append(el("span", { className: "pill warn", textContent: f.open_flags.length + " ⚑" }));
  // modal trigger — preventDefault/stopPropagation so it doesn't toggle <details>
  const openBtn = el("button", { className: "act ghost feature-open", type: "button",
    title: "open in editor", textContent: "⤢" });
  openBtn.onclick = (e) => { e.preventDefault(); e.stopPropagation(); openFeatureModal(f, candidates, projects); };
  meta.append(openBtn);
  sum.append(meta);
  c.append(sum);
  if (f.summary) c.append(el("div", { className: "feature-preview muted" }, f.summary));

  const { node, save } = featureForm(f, candidates, projects);
  const saveBtn = el("button", { className: "act", textContent: "save feature" });
  saveBtn.onclick = async () => {
    try { await save(); setStatus("feature saved"); load("roadmap"); }
    catch (e) { toast("error: " + e.message); }
  };
  node.append(saveBtn);
  c.append(node);
  return c;
}

// The retired-document banner: when it was retired and what is current now.
// current_document_id is the server's chain resolution (first non-retired
// document, bounded) — a pointer whose target is gone degrades to its bare id.
function retirementBanner(d) {
  const when = d.retired_date || "date unknown";
  const note = el("div", { className: "lock-note retired-note" });
  if (!d.superseded_by) {
    note.append(`retired ${when} — withdrawn, no successor. Read-only.`);
    return note;
  }
  const targetId = d.current_document_id ?? d.superseded_by;
  const targetTitle = d.current_document_id
    ? (d.current_title || `document #${targetId}`)
    : `document #${targetId}`;
  note.append(`retired ${when} — superseded. Current: `);
  note.append(el("a", {
    href: "/api/documents/" + targetId + "/open",
    target: "_blank", rel: "noopener", textContent: targetTitle,
  }));
  note.append(` #${targetId}. Read-only.`);
  return note;
}

// A document row: the primary action OPENS it rendered in md-converter (the
// markdown rides in the URL via /open → ?c=). No inline raw-markdown expand.
// Non-frozen docs get an explicit "edit" toggle; frozen ones are read-only.
function docBlock(d, { readOnly = false } = {}) {
  const wrap = el("div", { className: "docrow" + (d.retired ? " retired" : "") });
  const label = d.kind === "doc"
    ? d.title || "(untitled)"
    : `v${d.seq}${d.frozen ? " · frozen " + (d.frozen_date || "") : ""}: ${d.title || "(untitled)"}`;
  const open = el("a", {
    className: "act primary", href: "/api/documents/" + d.document_id + "/open",
    target: "_blank", rel: "noopener", textContent: "open in md-converter ↗",
  });
  const head = el("div", { className: "docrow-head" },
    el("span", { className: "pill doc-kind", textContent: d.kind === "spec" ? "Spec" : "Doc" }),
    el("span", { className: "docrow-label" }, label,
      el("span", { className: "idnum" }, " #" + d.document_id)), open);
  wrap.append(head);

  // A retired document opens read-only behind a banner naming what is current
  // now — the successor resolved through the chain, as a link. A reader who
  // landed here from an old link leaves with the current document.
  if (d.retired) {
    wrap.append(retirementBanner(d));
    return wrap;
  }

  if (readOnly) return wrap;   // open-link only — no edit toggle, no lock-note

  if (!d.frozen) {
    const box = el("div", { hidden: true });
    // The textarea and save stay disabled until THIS document's body GET has
    // resolved: an editor revealed early lets a fast edit + save PATCH a body
    // it never loaded, and the late GET then overwrites what was typed.
    const ta = el("textarea", { rows: 14, disabled: true, placeholder: "loading…" });
    const save = el("button", { className: "act primary", textContent: "save doc", disabled: true });
    save.onclick = async () => {
      if (!ta.dataset.loaded) return;   // never submit a body the editor did not load
      try { await api("/documents/" + d.document_id, "PATCH", { body: ta.value }); setStatus("doc saved"); }
      catch (e) { toast("error: " + e.message); }
    };
    const edit = el("button", { className: "act", textContent: "edit" });
    let loading = false;   // one body GET at a time — a re-toggle never races a second one
    edit.onclick = async () => {
      box.hidden = !box.hidden;
      if (box.hidden || ta.dataset.loaded || loading) return;
      loading = true;
      try {
        const full = await api("/documents/" + d.document_id);
        ta.value = full.body || ""; ta.dataset.loaded = "1";
        ta.placeholder = ""; ta.disabled = false; save.disabled = false;
      } catch (e) {
        // A failed load closes the editor; the next "edit" click retries.
        box.hidden = true; toast("error: " + e.message);
      } finally { loading = false; }
    };
    head.append(edit);
    box.append(ta, save);
    wrap.append(box);
  } else {
    wrap.append(el("div", { className: "lock-note", textContent: "frozen — read-only. Open the next spec, don't edit this one." }));
  }
  return wrap;
}

// ── Docs ──────────────────────────────────────────────────────────────────────
let docsQuery = "";   // persists across re-renders so the search box keeps its value
let docsShowRetired = false;   // retired docs are history — hidden until asked for
const docsExpanded = new Set();   // work-streams opened by the reader

async function renderDocs(root) {
  const { docs } = await api("/docs");
  root.replaceChildren();
  if (!docs.length) {
    root.append(el("div", { className: "card muted" },
      "No specs or docs yet."));
    return;
  }

  // Search by document number, type, title, feature, or work-stream. Matching
  // sections open while searching without changing the reader's saved toggles.
  const search = searchBar("search specs and docs…", docsQuery, (v) => { docsQuery = v; draw(); });
  // show-retired toggle: retired docs are superseded history, so they stay out
  // of the list until a reader asks for them.
  const retiredCount = docs.filter((d) => d.retired).length;
  const bar = el("div", { className: "filters seg" });
  // No retired docs = nothing to reveal; an always-on "(0)" chip is noise.
  if (retiredCount) {
    const retiredChip = el("button", {
      className: "chip" + (docsShowRetired ? " on" : ""),
      textContent: `show retired (${retiredCount})`,
    });
    retiredChip.onclick = () => {
      docsShowRetired = !docsShowRetired;
      retiredChip.classList.toggle("on", docsShowRetired);
      draw();
    };
    bar.append(retiredChip);
  }
  const results = el("div", {});
  const draw = () => {
    const q = docsQuery.trim().toLowerCase();
    const visible = docsShowRetired ? docs : docs.filter((d) => !d.retired);
    const matched = q ? visible.filter((d) => (
      `${d.kind} #${d.document_id} ${d.title || ""} ${d.feature_title || ""} ` +
      `#${d.feature_id ?? ""} ${d.project_title || ""}`
    ).toLowerCase().includes(q)) : visible;
    results.replaceChildren();
    if (!matched.length) {
      results.append(el("div", { className: "muted" }, "No specs or docs match."));
      return;
    }
    const streams = new Map();
    for (const d of matched) {
      const id = d.project_id ?? null;
      if (!streams.has(id)) streams.set(id, { title: d.project_title || "Unassigned", features: new Map() });
      const features = streams.get(id).features;
      const featureId = d.feature_id ?? null;
      if (!features.has(featureId)) features.set(featureId, { title: d.feature_title, docs: [] });
      features.get(featureId).docs.push(d);
    }
    const ordered = [...streams.entries()].sort((a, b) => {
      if (a[0] === null) return b[0] === null ? 0 : 1;
      if (b[0] === null) return -1;
      return a[1].title.localeCompare(b[1].title);
    });
    for (const [id, stream] of ordered) {
      const key = String(id);
      const count = [...stream.features.values()].reduce((n, f) => n + f.docs.length, 0);
      const section = el("details", { className: "docs-stream", open: Boolean(q) || docsExpanded.has(key) });
      const summary = el("summary", {}, stream.title,
        el("span", { className: "count", textContent: String(count) }));
      summary.onclick = () => {
        if (docsQuery.trim()) return;
        if (section.open) docsExpanded.delete(key);
        else docsExpanded.add(key);
      };
      section.append(summary);
      const body = el("div", { className: "docs-stream-body" });
      const features = [...stream.features.entries()].sort((a, b) => {
        if (a[0] === null) return b[0] === null ? 0 : 1;
        if (b[0] === null) return -1;
        return (a[1].title || "").localeCompare(b[1].title || "");
      });
      for (const [featureId, feature] of features) {
        const card = el("div", { className: "card" });
        card.append(el("h2", {}, featureId === null
          ? UNLINKED : `${feature.title || "Feature"} #${featureId}`));
        for (const d of feature.docs) card.append(docBlock(d));
        body.append(card);
      }
      section.append(body);
      results.append(section);
    }
  };
  root.append(search, bar, results);
  draw();
}

// ── Flags ──────────────────────────────────────────────────────────────────────
let flagFilter = "open";   // open | resolved | all — persists across re-renders
let flagQuery = "";        // flags search; persists across re-renders

// Shared create/edit flag form — roomy description, dismissal left, action right.
function openFlagModal(features, flag = null) {
  const editing = Boolean(flag);
  const name = el("input", {
    type: "text", placeholder: "display name (e.g. SC-001)", value: flag?.display_name || "",
  });
  const desc = el("textarea", {
    rows: 8, placeholder: "[Area] description | Blocker for: …", value: flag?.description || "",
  });
  const feat = el("select", {});
  feat.append(el("option", {
    value: "", selected: flag?.feature_id == null, textContent: "— no feature —",
  }));
  for (const f of features) feat.append(el("option", {
    value: f.feature_id,
    selected: String(f.feature_id) === String(flag?.feature_id),
    textContent: `#${f.feature_id} ${f.title}`,
  }));
  const prio = el("select", {});
  for (const p of ["High", "Medium", "Low"]) prio.append(el("option", {
    value: p, selected: p === (flag?.priority || "Medium"), textContent: p,
  }));
  const actionLabel = editing ? "Save" : "Create";
  const action = el("button", {
    className: "act primary", type: "button", textContent: actionLabel,
  });
  const cancel = el("button", { className: "act", type: "button", textContent: "Cancel" });
  const form = el("div", { className: "modal-form" },
    el("span", { className: "k" }, "name"), name,
    el("span", { className: "k" }, "description"), desc,
    el("span", { className: "k" }, "feature"), feat,
    el("span", { className: "k" }, "priority"), prio);
  const close = openActionModal({
    title: editing ? `Edit flag #${flag.flag_id}` : "New flag",
    bodyNode: form, dismissNode: cancel, actionNode: action,
    width: 600, height: 520,
  });
  action.onclick = async () => {
    if (!desc.value) return toast("description required");
    action.disabled = true; action.textContent = editing ? "Saving…" : "Creating…";
    const payload = {
      display_name: name.value || null,
      description: desc.value,
      feature_id: feat.value || null,
      priority: prio.value,
    };
    try {
      await api(editing ? "/flags/" + flag.flag_id : "/flags", editing ? "PATCH" : "POST", payload);
      close(); setStatus(editing ? "flag saved" : "flag created"); load("flags");
    } catch (e) {
      toast("error: " + e.message);
      action.disabled = false; action.textContent = actionLabel;
    }
  };
  cancel.onclick = close;
  desc.focus();
}

async function renderFlags(root) {
  const { flags, features } = await api("/flags");
  root.replaceChildren();

  // unified search bar — first under the header; repaints results in place on
  // keystroke (draw, below) so the box keeps focus
  const search = searchBar("search flags…", flagQuery, (v) => { flagQuery = v; draw(); });
  root.append(search);

  // open | resolved | all segmented toggle + the new-flag modal trigger
  const bar = el("div", { className: "filters seg" });
  for (const [key, label] of [["open", "Open"], ["resolved", "Resolved"], ["all", "All"]]) {
    const chip = el("button", { className: "chip" + (flagFilter === key ? " on" : ""), textContent: label });
    chip.onclick = () => { flagFilter = key; renderFlags(root); };
    bar.append(chip);
  }
  const newBtn = el("button", { className: "act newflag", type: "button", textContent: "＋ New flag" });
  newBtn.onclick = () => openFlagModal(features);
  root.append(el("div", { className: "flagbar" }, bar, newBtn));

  // results repaint in place: filter by the toggle, then narrow by the query
  // (name / #id / description / feature), grouped by feature with unlinked last
  const results = el("div", {});
  root.append(results);
  function draw() {
    const q = flagQuery.trim().toLowerCase();
    const byToggle = flags.filter((f) =>
      flagFilter === "all" ? true : flagFilter === "resolved" ? f.resolved : !f.resolved);
    const shown = q
      ? byToggle.filter((f) =>
          `${f.display_name || ""} #${f.flag_id} ${f.description || ""} ${f.feature_title || ""} #${f.feature_id ?? ""}`
            .toLowerCase().includes(q))
      : byToggle;
    results.replaceChildren();
    if (!shown.length) {
      results.append(el("div", { className: "muted" }, q ? "No flags match." : "No flags in this view."));
      return;
    }
    const byFeat = {};
    for (const f of shown)
      (byFeat[f.feature_title ? `${f.feature_title} #${f.feature_id}` : UNLINKED] ||= []).push(f);
    for (const [title, list] of unlinkedLast(Object.entries(byFeat))) {
      const c = el("div", { className: "card" });
      c.append(el("h2", {}, title));
      for (const f of list) c.append(flagRow(f, features));
      results.append(c);
    }
  }
  draw();
}

function flagRow(f, features) {
  // Expandable: collapsed row shows the priority badge + title + #id;
  // expanding reveals the full description, linked items as cards, and the
  // resolution note (resolved) or the resolve action (open).
  const managed = f.management_state === "system";
  const advisory = f.severity === "advisory";
  const row = el("details", { className: "flag" + (f.resolved ? " resolved" : "")
    + (advisory ? " advisory" : "") });
  const head = el("summary", { className: "flag-head" });
  const prio = f.priority || "—";
  head.append(advisory
    ? el("span", { className: "pill info" }, "Advisory")
    : el("span", { className: "pill prio-" + prio.toLowerCase() }, prio));
  const d = el("span", { className: "desc" });
  d.append(el("b", {}, f.display_name || "Flag"),
    el("span", { className: "flag-num" }, " #" + f.flag_id));
  head.append(d);
  if (managed) head.append(el("span", { className: "pill" }, "System-managed"));
  row.append(head);

  const body = el("div", { className: "flag-body" });

  // Longer description, full text (no longer shown on the collapsed row).
  if (f.description) body.append(el("div", { className: "flag-desc" }, f.description));
  if (advisory) body.append(el("div", { className: "tag" },
    "Does not block runtime or shell entry"));

  // Linked items as small cards. Today a flag links to at most one feature.
  const links = [];
  if (f.feature_title) links.push(["feature", f.feature_title]);
  if (links.length) {
    const lc = el("div", { className: "flag-links" });
    for (const [k, v] of links) lc.append(el("div", { className: "link-card" },
      el("span", { className: "link-k" }, k), el("span", { className: "link-v" }, v)));
    body.append(lc);
  }

  const actions = el("div", { className: "flag-actions" });
  if (f.resolved) {
    body.append(el("div", { className: "tag" }, `resolved ${f.resolved_date || ""} — ${f.resolution_notes || ""}`));
  } else if (!managed) {
    const btn = el("button", { className: "act", type: "button", textContent: "resolve" });
    btn.onclick = async () => {
      const notes = prompt("Resolution notes:");
      if (notes === null) return;
      try { await api("/flags/" + f.flag_id, "PATCH", { resolved: 1, resolution_notes: notes }); setStatus("flag resolved"); load("flags"); }
      catch (e) { toast("error: " + e.message); }
    };
    actions.append(btn);
  }
  if (!managed) {
    const edit = el("button", { className: "act flag-edit", type: "button", textContent: "edit" });
    edit.onclick = (e) => {
      e.preventDefault(); e.stopPropagation();
      openFlagModal(features, f);
    };
    actions.append(edit);
  }
  body.append(actions);
  row.append(body);
  return row;
}

// ── Scripts ─────────────────────────────────────────────────────────────────────
async function renderScripts(view) {
  const { scripts } = await api("/scripts");
  view.replaceChildren();
  // Two columns: the script + configuration cards, and the Services panel
  // beside them (host brokers + the Postgres sidecar as toggles).
  const root = el("div", { className: "scripts-main" });
  const services = el("aside", { className: "services-panel" });
  view.append(el("div", { className: "scripts-layout" }, root, services));
  renderServicesPanel(services);
  root.append(el("div", { className: "muted" },
    "Run a maintenance script. Output appears below it. Per-instance DB edits → Save locally to refresh the ignored snapshot and flat renders."));

  // Windows Test VM — opt-in. Links this fork to an operator-run Windows VM
  // for installer/system-level testing. Config lives in instance.json (no
  // secrets — a key PATH only); every field is live-tested before save.
  const vmc = el("div", { className: "card" });
  vmc.append(el("h2", {}, "Windows Test VM",
    el("span", { className: "pill", textContent: " opt-in" })));
  vmc.append(el("div", { className: "muted" },
    "Link this fork to a Windows VM you already run, for high-fidelity installer/system-level testing. " +
    "Bring your own booted, licensed Windows 10/11 guest; adoption is two commands — the bootstrap line in the " +
    "guest console, then `./sc vm adopt --domain <domain> --ssh-user <account>` on the host, which provisions the " +
    "guest and writes this block for you. This wizard hand-links a guest you already prepared (`./sc vm init`). " +
    "Every field is validated live before it saves."));
  const vmbtn = el("button", { className: "act primary", textContent: "configure…" });
  vmbtn.onclick = openWinVmModal;
  vmc.append(vmbtn);
  root.append(vmc);

  const bc = el("div", { className: "card" });
  const bs = el("div", { className: "muted" }, "loading…");
  const refreshBrowser = async () => {
    try { bs.textContent = browserStatusText(await api("/browser")); }
    catch (e) { bs.textContent = e.message; }
  };
  const configureBrowser = el("button", { className: "act primary", textContent: "configure…" });
  configureBrowser.onclick = () => openBrowserModal(refreshBrowser);
  const refreshBrowserButton = el("button", { className: "act", textContent: "refresh status" });
  refreshBrowserButton.onclick = refreshBrowser;
  bc.append(el("h2", {}, "Browser", el("span", { className: "pill" }, " opt-in")),
    el("div", { className: "muted" }, "Drive your dedicated Chromium Subfloor profile. You open the profile and approve each new shell connection."),
    bs, configureBrowser, refreshBrowserButton);
  root.append(bc);
  refreshBrowser();

  // Web Search — opt-in. One Tavily API key, held host-side in a 0600 file
  // under the private instance root (never instance.json, the DB, or a
  // render). Shells search through `./sc search` → the engine API, so the key
  // never reaches a shell. Write-only here: status shows a last-four hint.
  const wsc = el("div", { className: "card" });
  wsc.append(el("h2", {}, "Web Search",
    el("span", { className: "pill", textContent: " opt-in" })));
  const wsStatus = el("div", { className: "muted" }, "loading…");
  wsc.append(el("div", { className: "muted" },
    "Give every shell `./sc search` (Tavily). The API key is stored on the host only and is never shown again once saved — " +
    "set it, test it, rotate it, or clear it here."));
  wsc.append(wsStatus);
  const wsbtn = el("button", { className: "act primary", textContent: "configure…" });
  wsbtn.onclick = () => openWebSearchModal(() => refreshWebSearchStatus(wsStatus));
  wsc.append(wsbtn);
  root.append(wsc);
  refreshWebSearchStatus(wsStatus);

  for (const s of scripts) {
    const c = el("div", { className: "card" });
    const h = el("h2", {}, s.name);
    if (s.danger) h.append(el("span", { className: "pill warn", textContent: " danger" }));
    c.append(h, el("div", { className: "muted" }, s.desc));
    const out = el("pre", { className: "doc-body", hidden: true });
    const run = el("button", { className: "act" + (s.danger ? "" : " primary"), textContent: "run" });
    run.onclick = async () => {
      if (s.danger && !confirm(`Run "${s.name}"?\n\n${s.desc}`)) return;
      run.disabled = true; setStatus("running " + s.key + "…");
      try {
        const r = await sessionFetch("/api/scripts/" + s.key, { method: "POST" });
        const data = await r.json();
        out.hidden = false; out.textContent = data.output || "(done)";
        setStatus(data.ok ? s.key + " ✓" : s.key + " failed (" + data.code + ")");
      } catch (e) { out.hidden = false; out.textContent = "error: " + e.message; }
      finally { run.disabled = false; }
    };
    c.append(run, out);
    root.append(c);
  }
}

// ── Services panel ────────────────────────────────────────────────────────────
// Each row is one host-side service (a broker or the Postgres sidecar) with a
// running toggle, and for brokers a "survive reboot" toggle (systemd --user
// unit). Switching ON an unconfigured service shows its onboarding instead of
// running anything; every action's output lands under the row.
function serviceStateText(s, hostLifecycle) {
  if (!s.configured) return "not configured";
  if (s.running === null) return hostLifecycle ? "state unknown" : "state unknown (host only)";
  if (!s.running) return s.persistent ? "stopped · systemd unit enabled" : "stopped";
  return s.supervisor === "systemd" ? "running · systemd" : "running";
}

function switchEl(checked, onChange, opts = {}) {
  const input = el("input", { type: "checkbox", checked, disabled: !!opts.disabled });
  if (opts.title) input.title = opts.title;
  input.onchange = () => onChange(input);
  return el("label", { className: "switch" + (opts.small ? " small" : "") }, input, el("span", { className: "slider" }));
}

async function renderServicesPanel(aside) {
  aside.replaceChildren(el("h2", {}, "Services"), el("div", { className: "muted" }, "loading…"));
  let data;
  try { data = await api("/services"); }
  catch (e) { aside.replaceChildren(el("h2", {}, "Services"), el("div", { className: "muted" }, e.message)); return; }
  const hostLifecycle = !!data.host_lifecycle;
  aside.replaceChildren(el("h2", {}, "Services"));
  aside.append(el("div", { className: "muted" },
    hostLifecycle
      ? "Host-side brokers and the Postgres sidecar. Switch one on to start it; a service with no configuration shows its setup steps instead."
      : "Status only: this GUI runs in the sandbox, so start and stop each service on the host with the command shown."));
  for (const s of data.services) aside.append(serviceRow(s, hostLifecycle));
  const refresh = el("button", { className: "act", textContent: "refresh" });
  refresh.onclick = () => renderServicesPanel(aside);
  aside.append(refresh);
}

function serviceRow(s, hostLifecycle) {
  const row = el("div", { className: "service-row" });
  const state = el("div", { className: "service-state muted" });
  const out = el("pre", { className: "doc-body service-out", hidden: true });
  const onboarding = el("div", { className: "service-onboarding", hidden: true });
  let runInput, persistInput;

  // Re-apply a fresh status row in place, so the action's output stays visible.
  const apply = (fresh) => {
    s = fresh;
    state.textContent = serviceStateText(s, hostLifecycle);
    const systemdOwned = !!s.running && s.supervisor === "systemd";
    runInput.checked = !!s.running;
    runInput.disabled = !hostLifecycle || systemdOwned;
    runInput.title = !hostLifecycle ? `on the host: ${s.host_command}`
      : systemdOwned ? "managed by systemd — turn off \"survive reboot\" to stop it" : (s.running ? "stop" : "start");
    if (persistInput) persistInput.checked = !!s.persistent;
    if (s.configured) onboarding.hidden = true;
  };

  const act = async (action, body) => {
    setStatus(`${s.name}: ${action}…`);
    row.classList.add("busy");
    try {
      const r = await sessionFetch(`/api/services/${s.key}/${action}`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
      const data = await r.json();
      out.hidden = false; out.textContent = data.output || "(done)";
      setStatus(data.ok ? `${s.name} ${action} ✓` : `${s.name} ${action} failed`);
      if (data.service) apply(data.service); else apply(s);
    } catch (e) { out.hidden = false; out.textContent = "error: " + e.message; apply(s); }
    finally { row.classList.remove("busy"); }
  };

  const showOnboarding = () => {
    onboarding.replaceChildren(el("div", {}, s.onboarding));
    if (s.key === "vm") {
      const b = el("button", { className: "act primary", textContent: "configure…" });
      b.onclick = openWinVmModal; onboarding.append(b);
    }
    if (s.key === "pg") {
      const b = el("button", { className: "act primary", textContent: "enable & start" });
      b.onclick = () => act("up", { init: true }); onboarding.append(b);
    }
    onboarding.hidden = false;
  };

  const runToggle = switchEl(!!s.running, (input) => {
    if (input.checked && !s.configured) { input.checked = false; showOnboarding(); return; }
    if (!input.checked && s.key === "pg" && !confirm("Stop the Postgres sidecar? The container is removed; its data volume is kept.")) { input.checked = true; return; }
    act(input.checked ? "up" : "down");
  });
  runInput = runToggle.querySelector("input");

  row.append(el("div", { className: "service-head" }, el("span", { className: "service-name" }, s.name), runToggle));
  row.append(el("div", { className: "muted service-desc" }, s.desc), state);
  if (!hostLifecycle) row.append(el("code", { className: "service-cmd" }, s.host_command));
  if (s.kind === "broker" && s.configured && s.persistent !== null) {
    const persist = switchEl(!!s.persistent, (input) => act(input.checked ? "install" : "uninstall"),
      { small: true, disabled: !hostLifecycle, title: "install / remove the systemd --user unit" });
    persistInput = persist.querySelector("input");
    row.append(el("label", { className: "service-persist muted" }, persist, " survive reboot"));
  }
  row.append(onboarding, out);
  apply(s);
  return row;
}

function browserStatusText(st) {
  if (st.supported === false) return st.detail || "unsupported seat";
  return `${st.state} · server ${st.server ? "up" : "down"} · extension ${st.extension || "not connected"} · active shells: ${(st.active_shells || []).join(", ") || "none"}`
    + (st.approval ? `\n${st.approval}` : "")
    + (st.connection_errors?.length ? `\n${st.connection_errors.join("\n")}` : "");
}

async function openBrowserModal(onChange) {
  const st = await api("/browser");
  const cfg = st.config || st.defaults;
  const profile = el("input", { value: "Subfloor", readOnly: true });
  const directory = el("input", { value: cfg.user_data_dir, placeholder: "Auto-detect" });
  const executable = el("input", { value: cfg.executable, placeholder: "Auto-detect" });
  const result = el("pre", { className: "doc-body" }, browserStatusText(st));
  // A container engine seat can reach neither the operator's Chromium profile
  // nor its process table, so setup is refused there rather than failing on a
  // host path it cannot see. Say so instead of offering the buttons.
  const unsupported = st.supported === false;
  const note = el("div", { className: "muted" }, unsupported
    ? `${st.detail || "unsupported seat"} — browser driving needs the host runtime; `
      + "re-run ./sc launch there before linking a profile."
    : "1. Create a Chromium profile named Subfloor. 2. Install the Playwright Extension in it. " +
    "3. Sign in to the accounts you intend shells to use. 4. Check and link below. " +
    "Paths are detected automatically. Agents can open Subfloor. Approve each new connection, " +
    "or opt in once with sc browser token-set in your host terminal. Use token-remove to return to manual approval.");
  const extension = el("a", { href: "https://chromewebstore.google.com/detail/mmlmfjhmonkocbjadbfplnigmagldckm", target: "_blank", rel: "noopener noreferrer" }, "Playwright Extension");
  const form = el("div", { className: "modal-form" },
    el("span", { className: "k" }, "Profile display name"), profile,
    el("span", { className: "k" }, "Chromium user data directory"), directory,
    el("span", { className: "k" }, "Chromium executable or launcher"), executable);
  const candidate = () => ({ profile_name: profile.value,
    ...(directory.value.trim() ? { user_data_dir: directory.value.trim() } : {}),
    ...(executable.value.trim() ? { executable: executable.value.trim() } : {}) });
  const action = async (verb, config) => {
    result.textContent = "checking…";
    try {
      const receipt = await api("/browser", "POST", { action: verb, ...(config ? { config } : {}) });
      result.textContent = JSON.stringify(receipt, null, 2);
      onChange?.();
      return receipt;
    } catch (e) { result.textContent = e.message; return null; }
  };
  const check = el("button", { className: "act", textContent: "check setup", disabled: unsupported });
  check.onclick = async () => { check.disabled = true; await action("validate", candidate()); check.disabled = false; };
  const arm = el("button", { className: "act", textContent: st.armed ? "disarm" : "arm" });
  arm.disabled = unsupported || !st.config;
  arm.onclick = async () => {
    arm.disabled = true;
    const receipt = await action(arm.textContent);
    if (receipt) arm.textContent = receipt.armed ? "disarm" : "arm";
    arm.disabled = false;
  };
  const open = el("button", { className: "act", textContent: "open Subfloor", disabled: unsupported || !st.config });
  open.onclick = () => action("open");
  const doctor = el("button", { className: "act", textContent: "diagnose / repair", disabled: unsupported });
  doctor.onclick = () => action("doctor");
  const disable = el("button", { className: "act", textContent: "disable browser", disabled: unsupported });
  disable.onclick = async () => {
    disable.disabled = true;
    if (await action("disable")) { arm.disabled = true; open.disabled = true; }
    disable.disabled = false;
  };
  const save = el("button", { className: "act primary", textContent: "link profile", disabled: unsupported });
  const cancel = el("button", { className: "act", textContent: "close" });
  const close = openActionModal({ title: "Browser", width: 680, height: 700,
    bodyNode: el("div", {}, note, extension, form, check, open, doctor, arm, disable, result),
    dismissNode: cancel, actionNode: save });
  save.onclick = async () => {
    save.disabled = true;
    if (await action("link", candidate())) { arm.disabled = false; open.disabled = false; arm.textContent = "disarm"; }
    save.disabled = false;
  };
  cancel.onclick = close;
}

// Windows Test VM wizard — a single hand-link modal (the house openModal/el
// pattern). The four checks each hit POST /api/vm/validate/{check} with the
// IN-PROGRESS form, so the operator tests before saving. No secrets here —
// ssh_key_path is a PATH. `./sc vm adopt` writes the same block end to end;
// this is the manual path.
//
// The fields below are a SUBSET of the `vm` block, and PUT /api/vm REPLACES
// the block rather than merging into it. So `collect()` starts from the saved
// block and overlays the form: without that, one save through this wizard
// would silently drop `known_hosts_path` and `mcp_port` — the host-key pin and
// the MCP tunnel target that `adopt` wrote and no field here shows.
const VM_FIELDS = [
  ["domain", "win-test", "libvirt domain name (virsh target)"],
  ["ssh_host", "127.0.0.1", "guest OpenSSH host"],
  ["ssh_port", "22", "guest OpenSSH port"],
  ["ssh_user", "tester", "guest SSH user"],
  ["ssh_key_path", "~/.ssh/sc_win_test", "PATH to the private key — never the key itself"],
  ["snapshot", "baseline", "named baseline snapshot to revert to between runs"],
  ["workspace", "C:\\SubfloorTest", "OPTIONAL — guest-side working directory push/pull default to (default: C:\\SubfloorTest)"],
  ["libvirt_uri", "qemu:///system", "OPTIONAL — virsh connection; set for a system-scope domain (default: qemu:///session)"],
  ["mcp_port", "8765", "OPTIONAL — guest loopback port the dos-win-mcp tunnel forwards to (default: 8765)"],
  ["known_hosts_path", "", "OPTIONAL — host-owned known-hosts file the guest key is pinned into; written by `./sc vm adopt`"],
];
// Fields stored as numbers, not strings.
const VM_NUMERIC_FIELDS = { ssh_port: 22, mcp_port: 8765 };
const VM_CHECKS = [
  ["domain", "VM exists + visible to libvirt"],
  ["ssh", "SSH auth + remote exec work"],
  ["snapshot", "named baseline snapshot exists"],
  ["toolchain", "declared winbox.json checks pass in the guest"],
];

async function openWinVmModal() {
  let saved = {};
  try { saved = (await api("/vm")).vm || {}; } catch { /* none yet */ }

  const inputs = {};
  const form = el("div", { className: "modal-form" });
  for (const [key, ph, hint] of VM_FIELDS) {
    const inp = el("input", { type: "text", placeholder: ph, value: saved[key] ?? "", title: hint });
    inputs[key] = inp;
    form.append(el("span", { className: "k", title: hint }, key), inp);
  }

  // Start from what is SAVED and overlay the form, because PUT /api/vm
  // replaces the whole block. An empty field clears that key rather than
  // resurrecting the saved value, so clearing still works.
  const collect = () => {
    const vm = { ...saved };
    for (const [key] of VM_FIELDS) {
      const raw = inputs[key].value.trim();
      if (raw === "") { delete vm[key]; continue; }
      vm[key] = key in VM_NUMERIC_FIELDS
        ? (Number(raw) || VM_NUMERIC_FIELDS[key])
        : raw;
    }
    return vm;
  };

  // results panel: one row per check (✓/✗ + output), like the Scripts run block
  const results = el("div", {});
  const note = el("div", { className: "muted" },
    "Two-command adoption is the short path: run the bootstrap line printed by `./sc vm adopt` in an elevated " +
    "PowerShell in the guest, then `./sc vm adopt --domain <domain> --ssh-user <account>` on the host — it installs " +
    "the key, provisions the guest, writes this block and takes the baseline snapshot. " +
    "This wizard is the hand-link path (`./sc vm init`) for a guest you prepared yourself: it validates the link, " +
    "it does not set the VM up.");

  const runAll = el("button", { className: "act", textContent: "run all checks" });
  runAll.onclick = async () => {
    const vm = collect();
    results.replaceChildren();
    runAll.disabled = true;
    for (const [check, label] of VM_CHECKS) {
      const row = el("div", { className: "card" });
      const head = el("div", {},
        el("span", { className: "pill", textContent: "…" }),
        el("span", {}, "  " + check + " — " + label));
      const out = el("pre", { className: "doc-body", hidden: true });
      row.append(head, out);
      results.append(row);
      try {
        const r = await sessionFetch("/api/vm/validate/" + check,
          { method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ vm }) });
        const data = await r.json();
        const pill = head.firstChild;
        pill.textContent = data.ok ? "✓" : "✗";
        pill.className = "pill " + (data.ok ? "ok" : "warn");
        out.hidden = false; out.textContent = data.output || "(no output)";
      } catch (e) {
        const pill = head.firstChild;
        pill.textContent = "✗"; pill.className = "pill warn";
        out.hidden = false; out.textContent = "error: " + e.message;
      }
    }
    runAll.disabled = false;
  };

  const save = el("button", { className: "act primary", textContent: "save" });
  const cancel = el("button", { className: "act", textContent: "close" });
  const close = openActionModal({
    title: "Windows Test VM", width: 680, height: 760,
    bodyNode: el("div", {}, form, el("div", { className: "modal-form-foot" }, runAll), note, results),
    dismissNode: cancel, actionNode: save,
  });
  save.onclick = async () => {
    save.disabled = true; setStatus("saving VM config…");
    try {
      await api("/vm", "PUT", { vm: collect() });
      setStatus("VM config saved");
      close();
    } catch (e) { toast("error: " + e.message); save.disabled = false; }
  };
  cancel.onclick = close;
}

function webSearchStatusText(st) {
  if (!st?.configured) return "not configured — shells get a clear 'ask the FnB' error from ./sc search";
  return `configured (${st.provider}, key ${st.key_hint || "…"}, set ${st.updated_at || "?"})`;
}

async function refreshWebSearchStatus(node) {
  try { node.textContent = webSearchStatusText(await api("/web-search")); }
  catch (e) { node.textContent = "status unavailable: " + e.message; }
}

// Web Search modal — set / test / rotate / clear the Tavily key. The key field
// is write-only: the server never echoes a stored key, only its last four
// characters. "test" probes Tavily with the in-progress key (or the stored one
// when the field is empty) via POST /api/web-search/validate before any save.
async function openWebSearchModal(onChange) {
  let st = null;
  try { st = await api("/web-search"); } catch { /* status line says so */ }

  const status = el("div", { className: "muted" }, webSearchStatusText(st));
  const input = el("input", {
    type: "password", placeholder: "tvly-…", autocomplete: "off",
    title: "new Tavily API key — saving replaces the current key",
  });
  const form = el("div", { className: "modal-form" },
    el("span", { className: "k" }, "api_key"), input);
  const result = el("pre", { className: "doc-body", hidden: true });
  const note = el("div", { className: "muted" },
    "Saving rotates: the previous key is replaced at once and the next `./sc search` uses the new one. " +
    "Revoke the old key at Tavily yourself. Keys are stored in a mode-0600 file under the private instance state, never in the repo.");

  const test = el("button", { className: "act", textContent: "test" });
  test.onclick = async () => {
    test.disabled = true; result.hidden = false; result.textContent = "probing Tavily…";
    try {
      const body = input.value.trim() ? { api_key: input.value.trim() } : {};
      const r = await api("/web-search/validate", "POST", body);
      result.textContent = (r.ok ? "✓ " : "✗ ") + (r.output || "(no output)");
    } catch (e) { result.textContent = "error: " + e.message; }
    finally { test.disabled = false; }
  };

  const clear = el("button", { className: "act", textContent: "clear key" });
  clear.hidden = !st?.configured;
  clear.onclick = async () => {
    if (!confirm("Remove the stored Tavily key? Shells lose ./sc search until a new key is saved.")) return;
    clear.disabled = true; setStatus("clearing web search key…");
    try {
      st = await api("/web-search", "DELETE");
      status.textContent = webSearchStatusText(st);
      clear.hidden = true; setStatus("web search key cleared");
      onChange?.();
    } catch (e) { toast("error: " + e.message); clear.disabled = false; }
  };

  const save = el("button", { className: "act primary", textContent: st?.configured ? "rotate" : "save" });
  const cancel = el("button", { className: "act", textContent: "close" });
  const close = openActionModal({
    title: "Web Search (Tavily)", width: 620, height: 460,
    bodyNode: el("div", {}, status, form,
      el("div", { className: "modal-form-foot" }, test, clear), note, result),
    dismissNode: cancel, actionNode: save,
  });
  save.onclick = async () => {
    const key = input.value.trim();
    if (!key) { toast("enter a key first"); return; }
    save.disabled = true; setStatus("saving web search key…");
    try {
      await api("/web-search", "PUT", { api_key: key });
      setStatus("web search key saved");
      onChange?.();
      close();
    } catch (e) { toast("error: " + e.message); save.disabled = false; }
  };
  cancel.onclick = close;
  input.focus();
}

// ── Dependencies (read from the project's tracked manifests per request) ────
// A failed scan shows why it failed, never zero counts: "Dependencies (0)"
// would read as an empty project. Nothing falls back to another repository.
function dependenciesUnavailable(root, reason, project) {
  const c = el("div", { className: "card" });
  c.append(el("h2", {}, "Dependencies unavailable"));
  if (project) c.append(el("div", { className: "grid2" },
    el("span", { className: "k" }, "project"), el("span", { className: "muted" }, project)));
  c.append(el("div", { className: "muted" }, reason));
  root.replaceChildren(c);
}

async function renderDependencies(root) {
  let d;
  try { d = await api("/dependencies"); }
  catch (e) { dependenciesUnavailable(root, "The dependency scan failed: " + e.message); return; }
  if (d.error) { dependenciesUnavailable(root, d.error, d.root); return; }
  root.replaceChildren();
  const head = el("div", { className: "card" });
  head.append(el("h2", {}, `Dependencies (${d.dependencies.length})`));
  const facts = [
    el("span", { className: "k" }, "project"), el("span", { className: "muted" }, d.root),
    el("span", { className: "k" }, "manifests"), el("span", {}, String(d.manifests.length))];
  if (d.problems.length) facts.push(
    el("span", { className: "k" }, "unread"), el("span", {}, String(d.problems.length)));
  head.append(el("div", { className: "grid2" }, ...facts));
  root.append(head);
  if (!d.dependencies.length && !d.problems.length) {
    root.append(el("div", { className: "card muted" },
      "No dependencies declared in tracked package.json, requirements.txt, pyproject.toml, go.mod or Cargo.toml files."));
  } else if (!d.dependencies.length) {
    root.append(el("div", { className: "card muted" },
      "No dependencies could be read. See Unread manifests for details."));
  }
  const bySource = new Map();
  for (const dep of d.dependencies) {
    if (!bySource.has(dep.source_file)) bySource.set(dep.source_file, []);
    bySource.get(dep.source_file).push(dep);
  }
  for (const [source, deps] of [...bySource].sort(([a], [b]) => a.localeCompare(b))) {
    const c = el("div", { className: "card" });
    c.append(el("h2", {}, `${source} (${deps.length})`));
    for (const dep of deps) c.append(el("div", { className: "tag" },
      `${dep.manager} · ${dep.name} ${dep.version || ""}${dep.kind === "dev" ? " (dev)" : ""}`));
    root.append(c);
  }
  if (d.problems.length) {
    const c = el("div", { className: "card" });
    c.append(el("h2", {}, `Unread manifests (${d.problems.length})`));
    for (const p of d.problems) c.append(el("div", { className: "tag" }, `${p.source_file} — ${p.problem}`));
    root.append(c);
  }
  if (d.truncated) root.append(el("div", { className: "card muted" }, "Stopped after the first 2000 manifests."));
}

// ── Worktrees (git hygiene) ──────────────────────────────────────────────────
// Live, report-only view of the repo: which worktrees are dirty (yellow/orange),
// which local branches are stale (PR merged → prunable), what's clean. The
// server computes it on demand from disk in one pass — no shell is ever polled.
// The refresh button is the ONLY trigger; it does the network fetch (origin +
// `gh`) for fresh behind-counts and PR state. Nothing here mutates the repo.
async function renderWorktrees(root, opts = {}) {
  if (!opts.fetch) root.replaceChildren(el("div", { className: "card muted" }, "Reading repo state…"));
  let d;
  try { d = await api("/git-state?fetch=" + (opts.fetch ? "1" : "0")); }
  catch (e) { root.replaceChildren(el("div", { className: "card" }, "error: " + e.message)); return; }
  root.replaceChildren();

  // header: repo + summary pills + provenance + the one trigger (refresh)
  const s = d.summary;
  const head = el("div", { className: "card" });
  head.append(el("h2", {}, d.repo.name));
  head.append(el("div", { className: "wt-summary" },
    el("span", { className: "pill" + (s.dirty_worktrees ? " warn" : " ok") }, `${s.dirty_worktrees} dirty`),
    el("span", { className: "pill" }, `${s.stale_branches} stale`),
    el("span", { className: "pill" + (s.all_clean ? " ok" : "") },
      s.all_clean ? "all clean" : `${s.worktrees} worktree${s.worktrees !== 1 ? "s" : ""}`)));
  head.append(el("div", { className: "muted wt-prov" },
    [`default: ${d.repo.default_branch}`,
     `fetch: ${d.fetched ? "fresh" : "skipped — click refresh"}`,
     `gh: ${d.gh_available ? "ok" : "unavailable — merge state best-effort"}`].join("  ·  ")));
  const refresh = el("button", { className: "act", textContent: "refresh ↻" });
  refresh.title = "re-scan worktrees + fetch origin & gh for fresh behind-counts and PR state";
  refresh.onclick = async () => {
    refresh.disabled = true; setStatus("scanning…");
    try { await renderWorktrees(root, { fetch: true }); setStatus("scanned"); }
    catch { setStatus("scan failed"); }
  };
  head.append(refresh);
  root.append(head);

  // worktrees — dot is green (clean) or yellow/orange (dirty)
  const wc = el("div", { className: "card" });
  wc.append(el("h2", {}, "Worktrees"));
  for (const w of d.worktrees) {
    const dirty = w.dirty > 0;
    const main = el("div", { className: "wt-main" });
    const top = el("div", { className: "wt-top" });
    top.append(el("span", { className: "wt-path" }, w.path === "." ? ".  (main)" : w.path));
    top.append(el("span", { className: "mono wt-branch" }, w.branch || "(detached)"));
    // A subagent's worktree is named for its run, not for a shell: say whose it is.
    if (w.agent) top.append(el("span", { className: "pill wt-agent" }, w.agent.known
      ? `subagent run #${w.agent.run_id} · launched by ${w.agent.owner || `shell ${w.agent.owner_shell_id}`}`
      : `subagent run #${w.agent.run_id} · not in the run ledger`));
    main.append(top);
    const bits = [dirty ? `✎ ${w.dirty} uncommitted` : "clean"];
    if (w.agent?.known) bits.unshift(`${w.agent.harness} · ${w.agent.requested_model}`,
      `latest run #${w.agent.latest_run_id} ${w.agent.state}`);
    if (w.behind) bits.push(`${w.behind} behind`);
    if (w.ahead) bits.push(`${w.ahead} ahead`);
    main.append(el("div", { className: "wt-meta muted" }, bits.join("  ·  ")));
    if (dirty && w.dirty_files.length) {
      const det = el("details", { className: "wt-files" });
      det.append(el("summary", {}, `${w.dirty} changed file${w.dirty !== 1 ? "s" : ""}`));
      const extra = w.dirty > w.dirty_files.length ? `\n… +${w.dirty - w.dirty_files.length} more` : "";
      det.append(el("pre", {}, w.dirty_files.join("\n") + extra));
      main.append(det);
    }
    if (w.agent?.known) main.append(el("div", { className: "wt-meta muted" },
      ["registered", "running"].includes(w.agent.state) ? "A subagent run is live in it."
        : `Kept after its run ended. Its launching shell removes it with \`sc job clean ${w.agent.latest_run_id}\`.`));
    wc.append(el("div", { className: "wt-row" },
      el("span", { className: "wt-dot " + (dirty ? "dirty" : "clean") }), main));
  }
  root.append(wc);

  // stale branches — report only, copy-paste prune command, never auto-deleted
  const stale = d.branches.filter((b) => b.stale);
  const sc = el("div", { className: "card" });
  sc.append(el("h2", {}, `Stale branches — ${stale.length}`));
  sc.append(el("div", { className: "muted wt-prov" },
    "Local branches whose PR is merged. Reported only — copy a command to prune. Nothing is deleted for you."));
  if (!stale.length) sc.append(el("div", { className: "muted" }, "None — no merged branches lingering."));
  for (const b of stale) {
    const main = el("div", { className: "wt-main" });
    const top = el("div", { className: "wt-top" });
    top.append(el("span", { className: "mono wt-branch" }, b.name));
    if (b.pr) top.append(el("span", { className: "pill" }, "PR #" + b.pr.number));
    main.append(top);
    main.append(el("code", { className: "wt-cmd" }, "git branch -D " + b.name));
    sc.append(el("div", { className: "wt-row" },
      el("span", { className: "wt-dot stale" }), main));
  }
  const unknown = d.branches.filter((b) => b.merged === null);
  if (unknown.length) sc.append(el("div", { className: "muted wt-prov" },
    `${unknown.length} branch(es) with unknown merge state (gh unavailable): ${unknown.map((b) => b.name).join(", ")}`));
  root.append(sc);
}

// ── Settings drawer: Tokens, Models, Engine (spec #270) ─────────────────────
// Each renderer is assigned onto its DRAWER_SECTIONS entry, so the section
// order and labels stay with the drawer and only the bodies live here.

// Tokens: how close each provider is to its WEEKLY limit, and to its 5-HOUR
// limit where it reports one, as percent used.
// One GET of the same route the Analytics → Provider Quota view reads. The
// server answers from the stored reading, first re-probing the providers
// itself when its last attempt is older than its 60s TTL — so opening the
// drawer can cost one probe a minute at most. The drawer never calls the
// forced route; that control lives in the full view, which the link opens.
//
// below 75 normal · 75+ amber · 90+ red. These are the drawer's own, earlier
// than the full view's 80/95 (anQuotaClass): this is the early-warning glance.
// The colour is chosen from the figure as DISPLAYED (anPct rounds to one
// decimal), so a row reading "75%" is amber and one reading "74.9%" is not.
// NULL has no class: an absent number is not a low one.
const drawerQuotaClass = (pct) => {
  if (pct == null) return "";
  const shown = Math.round(pct * 10) / 10;
  return shown >= 90 ? " red" : shown >= 75 ? " amber" : "";
};
const DRAWER_WEEKLY_KINDS = ["weekly", "weekly_scoped"];
// The 5-hour window, by the kind each probe stores it under. Codex and Kimi
// expose a duration, so an 18000-second window lands as `five_hour`.
// Claude's usage endpoint exposes none: its 5-hour window arrives as
// limits[kind=session], which carries the same percent and reset as the same
// payload's own `five_hour` block, and is absent exactly when that block is
// null (no window open). `session` is read only when the provider stored no
// `five_hour`, so one window never shows twice.
const DRAWER_FIVE_HOUR_KINDS = ["five_hour", "session"];
function drawerFiveHourWindows(windows) {
  for (const kind of DRAWER_FIVE_HOUR_KINDS) {
    const found = windows.filter((w) => w.window_kind === kind);
    if (found.length) return found;
  }
  return [];
}
// One row per weekly window, and every provider gets at least one row: a
// provider with no weekly window reads "weekly n/a", never 0% and never a
// missing line. A 5-hour row follows only where the provider REPORTED a 5-hour
// window; a provider without one shows weekly only, and nothing is estimated.
// Percent is always percent USED — Kimi included — so the column means one
// thing and the thresholds apply to it directly.
function drawerQuotaRows(providers) {
  const rows = [];
  for (const prov of providers || []) {
    const name = AN_PROVIDER_LABEL[prov.provider] || prov.provider;
    const windows = prov.windows || [];
    const weekly = windows
      .filter((w) => DRAWER_WEEKLY_KINDS.includes(w.window_kind))
      .sort((a, b) => anWindowRank(a) - anWindowRank(b));
    if (!weekly.length) rows.push({ name: name + " · weekly", pct: null, resets_at: null });
    for (const w of weekly) {
      const scope = w.scope || (w.window_kind === "weekly_scoped" ? "scoped" : "");
      rows.push({
        name: name + " · weekly" + (scope ? " · " + scope : ""),
        pct: w.used_percent ?? null, resets_at: w.resets_at || null,
      });
    }
    for (const w of drawerFiveHourWindows(windows)) {
      rows.push({
        name: name + " · 5-hour" + (w.scope ? " · " + w.scope : ""),
        pct: w.used_percent ?? null, resets_at: w.resets_at || null,
      });
    }
  }
  return rows;
}

function renderDrawerTokens(mount, { close }) {
  const link = el("a", {
    className: "drawer-link", href: "#analytics-quota", textContent: "Open full analytics →",
  });
  link.onclick = () => close();  // the href navigates; the drawer just gets out of the way
  const body = el("div", { className: "drawer-note" }, "Loading…");
  mount.replaceChildren(body, link);
  let closed = false;
  api("/analytics/quota").then((data) => {
    if (closed) return;
    // The server lists every provider it knows, read or not, so there is no
    // empty state: a provider never read is a row reading "n/a".
    const providers = data.providers || [];
    const table = el("div", { className: "drawer-quota" });
    table.append(
      el("span", { className: "drawer-quota-head" }, "Limit"),
      el("span", { className: "drawer-quota-head" }, "Resets"),
      el("span", { className: "drawer-quota-head drawer-quota-pct" }, "Used"));
    for (const r of drawerQuotaRows(providers)) {
      const reset = el("span", { className: "drawer-quota-reset" }, anCountdown(r.resets_at));
      if (r.resets_at) reset.title = "resets " + r.resets_at;
      table.append(
        el("span", { className: "drawer-quota-name", title: r.name }, r.name), reset,
        el("span", { className: "drawer-quota-pct" + drawerQuotaClass(r.pct) }, anPct(r.pct)));
    }
    const shown = [table];
    // The age of the OLDEST reading shown: a stale figure is never passed off
    // as fresh, and one line cannot overstate any provider's freshness.
    const oldest = providers.map((p) => p.captured_at).filter(Boolean).sort()[0];
    if (oldest) shown.push(el("div", { className: "drawer-note" }, "as of " + anAge(oldest)));
    mount.replaceChildren(...shown, link);
  }, (error) => { if (!closed) body.textContent = "quota error: " + error.message; });
  return () => { closed = true; };
}

// Models: what the server says about its catalogue cache, and a manual refresh.
const MODEL_STALE_REASONS = {
  ttl: "the cache is older than its time-to-live",
  generation_mismatch: "the catalogue generation changed",
  local_source_changed: "local model sources changed",
};
function catalogueAge(iso, now = Date.now()) {
  const at = iso ? Date.parse(iso) : NaN;
  if (Number.isNaN(at)) return null;
  const minutes = Math.max(0, Math.round((now - at) / 60000));
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} min ago`;
  if (minutes < 48 * 60) return `${Math.round(minutes / 60)} h ago`;
  return `${Math.round(minutes / 1440)} d ago`;
}
// `fetched_at` is the last successful fetch. A failed refresh keeps the old
// catalogue and still stamps `refresh_completed_at`, so that time dates the
// attempt, never the catalogue.
function catalogueFreshness(catalog) {
  const age = catalogueAge(catalog.fetched_at);
  const attempted = catalogueAge(catalog.refresh_completed_at);
  return {
    age: age ? `Fetched ${age} · ${new Date(catalog.fetched_at).toLocaleString()}`
      : "Never fetched",
    stale: Boolean(catalog.stale),
    state: catalog.stale
      ? "Stale — " + (MODEL_STALE_REASONS[catalog.stale_reason]
        || catalog.stale_reason || "refresh pending")
      : "Current",
    attempt: catalog.stale && catalog.error
      ? `Last refresh failed${attempted ? " " + attempted : ""}: ${catalog.error}` : "",
  };
}

function renderDrawerModels(mount) {
  const age = el("div", { className: "drawer-note" }, "Loading…");
  const state = el("div", { className: "drawer-model-state" });
  const attempt = el("div", { className: "drawer-model-state stale" });
  const refresh = el("button", { className: "act", type: "button", textContent: "Refresh models" });
  const paint = (catalog, refreshed = false) => {
    const fresh = catalogueFreshness(catalog);
    age.textContent = fresh.age;
    state.textContent = fresh.state;
    state.className = "drawer-model-state" + (fresh.stale ? " stale" : "");
    attempt.textContent = fresh.attempt
      || (refreshed && fresh.stale ? "The refresh did not complete." : "");
  };
  // Only this section's newest read paints its own answer, so a slow opening
  // read cannot overwrite a refresh that finished first. Adoptions caused
  // elsewhere (Configure, the new-chat watch) arrive through the listener.
  // Closing the drawer removes the listener and retires every pending read.
  let newest = 0;
  let closed = false;
  const read = (refreshing) => {
    const mine = ++newest;
    return loadModelCatalogue(refreshing).then((catalog) => {
      if (!closed && mine === newest) paint(currentCatalogue(catalog), refreshing);
    }, (error) => {
      if (closed || mine !== newest) return;
      age.textContent = "catalogue error: " + error.message;
      state.textContent = attempt.textContent = "";
    });
  };
  const adopted = (catalog) => paint(catalog);
  modelCatalogueListeners.add(adopted);
  refresh.onclick = async () => {
    refresh.disabled = true;
    refresh.textContent = "Refreshing…";
    await read(true);
    refresh.disabled = false;
    refresh.textContent = "Refresh models";
  };
  mount.replaceChildren(age, state, attempt,
    el("div", { className: "drawer-actions" }, refresh));
  read(false);
  return () => { closed = true; modelCatalogueListeners.delete(adopted); };
}

// Engine: version facts and the three engine controls. The verbs run in the
// host-side engine-ops service, never in the review API: this page finds the
// service through GET /api/engine-ops and then talks to it directly. The
// service's own GET /status is the authority on whether it is up, and its
// `ops` facts word every confirmation, so nothing here is keyed on runtime.
const ENGINE_OPS = [
  ["update", "Update engine"],
  ["restart", "Restart engine"],
  ["update-harnesses", "Update harnesses"],
];
// Shown when the engine cannot describe its own operations (an engine
// without the discovery route, or an unreachable review API).
const ENGINE_CLI_FALLBACK = {
  update: "./sc update", restart: "./sc restart", "update-harnesses": "./sc update-harnesses",
};
const ENGINE_FOLLOW_MS = 2000;
const ENGINE_REQUEST_MS = 12000;
const ENGINE_NOT_STARTED_AFTER = 5;

// Bound each read independently. An unreachable review server must not hold
// the follower forever; a late answer is ignored by the caller.
function engineWithin(request) {
  return new Promise((resolve, reject) => {
    const controller = new AbortController();
    const timer = setTimeout(() => {
      controller.abort();
      reject(new Error("request timed out"));
    }, ENGINE_REQUEST_MS);
    Promise.resolve().then(() => {
      if (controller.signal.aborted) throw new DOMException("request timed out", "AbortError");
      return request(controller.signal);
    }).then(
      (value) => { clearTimeout(timer); resolve(value); },
      (error) => { clearTimeout(timer); reject(error); });
  });
}

// The host authority (the engine-ops service) is reached directly, on the
// hostname this page was loaded from: the session cookie is bound to that
// exact host, and cookies ignore ports, so the authority receives it only
// when both use the same name.
function authorityBase(url) {
  if (!url) return null;
  try {
    const target = new URL(url);
    target.hostname = location.hostname;
    return target.origin;
  } catch { return null; }
}
// Every request to the host authority goes through here: sign-in state,
// devices, engine status and the engine operations. It sends the session
// cookie and never an Authorization header; a POST carries a JSON object
// (the authority reads no field of it for /ops/). sign_in_required is
// handled by sessionFetch.
async function engineOpsRequest(base, path, method = "GET", body = {}, signal) {
  const init = { method, credentials: "include", signal };
  if (method === "POST") {
    init.headers = { "Content-Type": "application/json" };
    init.body = JSON.stringify(body);
  }
  const response = await sessionFetch(base + path, init);
  const data = await response.json().catch((error) => {
    if (signal?.aborted) throw error;
    return {};
  });
  return { status: response.status, ok: response.ok, data };
}

const ENGINE_PIN_CLI = "./sc auth origin";
// Only an authority access/origin decision stops follow. A structured 5xx
// error is still a transient status failure, not a refusal of this page.
function engineStatusRefusal(answer) {
  if (!answer || answer.ok) return null;
  const code = answer.data?.error?.code;
  return answer.status === 401 || answer.status === 403
    || (answer.status === 409 && code === "gui_origin_unpinned")
    ? answer.data.error || { code: String(answer.status) } : null;
}
// discovery: where the service is. auth: its /auth/status, asked first
// because it needs no session and says whether a GUI origin is pinned.
// status: /status, which needs the session. refusal: the error the service
// gave instead of an answer (for example this page's origin is not the
// pinned one).
async function engineOpsLoad(signal) {
  let discovery = null;
  try { discovery = await api("/engine-ops", "GET", undefined, {}, signal); }
  catch { /* no route, or the engine is down */ }
  const base = authorityBase(discovery?.url);
  let auth = null, status = null, refusal = null, statusReadFailure = null;
  if (base) {
    try {
      const answer = await engineOpsRequest(base, "/auth/status", "GET", {}, signal);
      if (answer.ok) auth = answer.data;
      else {
        refusal = engineStatusRefusal(answer);
        if (!refusal) statusReadFailure = answer.status;
      }
      if (auth && auth.pinned !== false) {
        if (auth.signed_in === false) {
          goToSignIn();
          return new Promise(() => {});
        }
        const read = await engineOpsRequest(base, "/status", "GET", {}, signal);
        if (read.ok && read.data.pinned !== false) status = read.data;
        else if (read.ok && read.data.pinned === false) auth = read.data;
        else if (!read.ok) {
          refusal = engineStatusRefusal(read);
          if (!refusal) statusReadFailure = read.status;
        }
      }
    } catch { /* the service is not running */ }
  }
  return { discovery, base, auth, status, refusal, statusReadFailure };
}

function engineView({ discovery, auth = null, status, refusal = null, statusReadFailure = null }) {
  const described = status?.ops || discovery?.ops;
  const ops = {};
  for (const [op] of ENGINE_OPS)
    ops[op] = described?.[op] || { cli: ENGINE_CLI_FALLBACK[op] };
  return {
    known: Boolean(discovery),
    up: Boolean(status),
    unpinned: auth && auth.pinned === false ? {
      reason: auth.reason || "No GUI origin is pinned for this install.",
      setupCli: auth.setup_cli || null, pinCli: auth.pin_cli || ENGINE_PIN_CLI,
    } : null,
    refusal,
    statusReadFailure,
    runtime: status?.runtime || discovery?.runtime || null,
    ops,
    recoveryCli: status?.recovery_cli || discovery?.recovery_cli || null,
    startCli: discovery?.start_cli || null,
    engineRef: status?.engine_ref || null,
    running: Boolean(status?.running),
    operation: status?.operation || null,
    logTail: status?.log_tail || "",
    logTruncated: Boolean(status?.log_truncated),
    liveSessions: status?.live_sessions || null,
  };
}

// The confirmation text, from the operation's facts alone.
function engineConfirmLines(op, facts, view) {
  const lines = [`Runs ${facts.cli} on the host.`];
  if (facts.stops_engine)
    lines.push("The engine stops while this runs. This page reconnects when it returns.");
  const live = view.liveSessions;
  // A missing count is said, never guessed.
  const count = (n, noun) => typeof n === "number"
    ? `${n} ${noun}${n === 1 ? "" : "s"} live now.` : "The live count is unavailable.";
  if (facts.ends_sessions === "all")
    lines.push("All live sessions end. " + count(live?.count, "session"));
  else if (facts.ends_sessions === "browser")
    lines.push("Browser chats end; terminal sessions keep running. "
      + count(live?.browser, "browser chat"));
  if (live?.indeterminate && facts.ends_sessions && facts.ends_sessions !== "none")
    lines.push(`${live.indeterminate} more harness processes could not be attributed.`);
  if (facts.takes_effect === "next_restart")
    lines.push("The change takes effect at the next restart; the running engine is unchanged until then.");
  if (op === "update")
    lines.push("A failed update leaves the engine stopped."
      + (view.recoveryCli ? ` Recover with ${view.recoveryCli}.` : ""));
  return lines;
}

// An operation that stops the engine needs its name typed; the rest need a
// plain confirm. Resolves true only on the confirm button.
function engineConfirm(op, label, facts, view) {
  return new Promise((resolve) => {
    const typed = Boolean(facts.stops_engine);
    const cancel = el("button", { className: "act", type: "button", textContent: "Cancel" });
    const confirm = el("button", {
      className: "act primary" + (typed ? " danger" : ""), type: "button",
      textContent: label, disabled: typed,
    });
    const body = el("div", { className: "engine-confirm" });
    for (const line of engineConfirmLines(op, facts, view)) body.append(el("p", {}, line));
    if (typed) {
      const input = el("input", {
        type: "text", className: "engine-confirm-input", autocomplete: "off",
        ariaLabel: `Type ${op} to confirm`,
      });
      input.oninput = () => { confirm.disabled = input.value.trim() !== op; };
      body.append(el("label", { className: "k" }, `Type ${op} to confirm`), input);
    }
    let answer = false;
    const close = openActionModal({
      title: label, bodyNode: body, dismissNode: cancel, actionNode: confirm,
      width: 460, height: 380,
    });
    // Esc and the backdrop go through the overlay's closeModal: wrap it so
    // every way out answers.
    const overlay = body.closest ? body.closest(".modal-overlay") : null;
    const finish = () => { close(); resolve(answer); };
    if (overlay) {
      overlay.closeModal = finish;
      overlay.onmousedown = (event) => { if (event.target === overlay) finish(); };
    }
    if (typed) body.querySelector?.("input")?.focus();
    cancel.onclick = finish;
    confirm.onclick = () => { if (!confirm.disabled) { answer = true; finish(); } };
  });
}

const engineOutcome = (operation) => operation.state === "finished"
  ? (operation.ok ? "finished, exit 0" : `failed, exit ${operation.exit_code ?? "unknown"}`)
  : operation.state;
function engineOperationLine(operation) {
  if (!operation) return "No operation has run yet.";
  const outcome = engineOutcome(operation);
  const when = operation.finished_at || operation.started_at;
  return `${operation.op} — ${outcome}` + (when ? ` · ${new Date(when).toLocaleString()}` : "")
    + (operation.error ? ` · ${operation.error}` : "");
}

// The Update engine button's badge: amber when `./sc update` would move the
// engine, green when it would not, nothing when the check could not be made.
function engineUpdateBadge(check) {
  if (check?.state === "available")
    return el("span", { className: "pill warn engine-update-badge",
      title: `Upstream ${check.branch} is at ${check.upstream.slice(0, 12)}`
        + `; installed ${check.installed.slice(0, 12)}.` }, "Update available");
  if (check?.state === "current")
    return el("span", { className: "pill ok engine-update-badge",
      title: `Installed ${check.installed.slice(0, 12)} matches upstream ${check.branch}.` },
      "Up to date");
  return null;
}

function renderDrawerEngine(mount) {
  const facts = el("div", { className: "engine-facts" });
  const harnesses = el("div", { className: "engine-harnesses" });
  const banner = el("div", { className: "engine-banner", role: "status" });
  const last = el("div", { className: "engine-last" });
  const controls = el("div", { className: "engine-controls" });
  mount.replaceChildren(facts, harnesses, banner, last, controls);
  // Closing the drawer ends this section: nothing paints afterwards, and a
  // wait in progress is woken so its loop can end instead of lingering.
  let closed = false;
  let waitTimer = null, wake = null;
  const alive = () => !closed;
  let following = false;
  let starting = false;
  let updateCheck = null;
  let checkRead = 0;
  let painted = null;   // the last paint's arguments, to repaint the badge
  const checkForUpdate = () => { const read = ++checkRead; return api("/engine-ops/update-check").then((check) => {
    if (read !== checkRead || !alive()) return;
    updateCheck = check;
    if (alive() && painted && !following) paint(...painted);
  }, () => { /* no badge: the check is advisory */ }); };
  let harnessRead = 0;
  const refreshHarnesses = () => {
    const read = ++harnessRead;
    let defaults = null, observed = {};
    const show = () => {
      if (!alive() || read !== harnessRead || !defaults) return;
      const rows = Object.entries(defaults.harness_status || {}).flatMap(([name, status]) => {
        // The probe observes the running review runtime. A future surface
        // may also supply its own version; conversion/catalogue data cannot.
        const version = observed[name] || status.version || "version unknown";
        const health = !status.installed ? "not installed" : !status.enabled ? "disabled"
          : status.healthy ? "ready" : status.unavailable_reason || "unavailable";
        return [el("span", { className: "engine-k" }, name),
          el("span", { className: "engine-v" }, `${version} · ${health}`)];
      });
      harnesses.replaceChildren(...rows);
    };
    api("/flavor-defaults").then((answer) => {
      defaults = answer;
      show();
    }, () => {
      if (alive() && read === harnessRead) harnesses.replaceChildren(
        el("div", { className: "drawer-note" }, "Harness status unavailable."));
    });
    // Independent read: slow version commands never delay controls or status.
    engineWithin((signal) => api("/engine-ops/harness-versions", "GET", undefined, {}, signal)).then((answer) => {
      observed = answer.versions || {};
      show();
    }, () => { /* older review API or an unavailable probe */ });
  };

  const paint = (state, note = null) => {
    if (closed) return;
    painted = [state, note];
    const view = engineView(state);
    facts.replaceChildren(
      el("span", { className: "engine-k" }, "Engine ref"),
      el("span", { className: "engine-v" }, view.engineRef || "unavailable"),
      el("span", { className: "engine-k" }, "Runtime"),
      el("span", { className: "engine-v" }, view.runtime || "unavailable"));
    banner.className = "engine-banner" + (note?.tone ? " " + note.tone : "");
    banner.textContent = note ? note.text
      : !view.known ? "Engine controls are unavailable on this engine. Use the CLI:"
      : view.unpinned ? `${view.unpinned.reason} On the host, run ${view.unpinned.pinCli}`
        + (view.unpinned.setupCli ? ` (or ${view.unpinned.setupCli} if no GUI user exists yet).` : ".")
      : view.refusal ? "The host authority refused this page: "
        + [view.refusal.code, view.refusal.message].filter(Boolean).join(": ")
      : view.statusReadFailure ? `Engine status could not be read (HTTP ${view.statusReadFailure}). Reopen the drawer to retry.`
      : !view.up ? "The engine-ops service is not running."
        + (view.startCli ? ` Start it with ${view.startCli}.` : "")
      : "";
    const logWasOpen = Array.from(last.children).some(
      (node) => node.tagName === "DETAILS" && node.open);
    const tail = [];
    if (view.up) {
      tail.push(el("div", { className: "drawer-note" }, engineOperationLine(view.operation)));
      if (view.logTail) tail.push(el("details", {
        className: "engine-log", open: logWasOpen || note?.tone === "warn" },
        el("summary", {}, view.logTruncated ? "Log tail (truncated)" : "Log tail"),
        el("pre", {}, view.logTail)));
    }
    last.replaceChildren(...tail);
    const busy = starting || following || view.running;
    controls.replaceChildren(...ENGINE_OPS.map(([op, label]) => {
      const button = el("button", {
        className: "act", type: "button", textContent: label,
        disabled: !view.up || busy,
      });
      button.onclick = () => request(op, label, view);
      const row = el("div", { className: "engine-control" }, button);
      const badge = op === "update" ? engineUpdateBadge(updateCheck) : null;
      if (badge) row.append(badge);
      if (!view.up) row.append(el("code", { className: "engine-cli" }, view.ops[op].cli));
      return row;
    }));
    return view;
  };

  // Wait for an operation to end and for the engine to answer again. The
  // review API is expected to disappear when the engine stops, and the
  // service too on a restart, so a failed read here is a tick, not an error.
  const follow = async (state, op, previous, accepted = null, uncertain = false) => {
    following = true;
    const stops = Boolean(engineView(state).ops[op]?.stops_engine);
    const waiting = { text: stops ? "Engine restarting…" : `${op} running…`, tone: "busy" };
    paint(state, waiting);
    let outcome = null;
    let idle = 0;
    let offline = 0;
    let reviewDown = 0;
    let seen = false;
    let legacyStart = null;
    while (alive()) {
      await new Promise((resolve) => {
        wake = resolve;
        waitTimer = setTimeout(resolve, ENGINE_FOLLOW_MS);
      });
      if (!alive()) break;
      const healthy = await engineWithin((signal) => api("/health", "GET", undefined, {}, signal))
        .then(() => true, () => false);
      let next;
      if (healthy) next = await engineWithin((signal) => engineOpsLoad(signal)).catch(() => null);
      else {
        const answer = state.base
          ? await engineWithin((signal) => engineOpsRequest(state.base, "/status", "GET", {}, signal))
            .catch(() => null) : null;
        next = { discovery: state.discovery, base: state.base,
          auth: answer?.ok && answer.data.pinned === false ? answer.data : state.auth,
          refusal: engineStatusRefusal(answer),
          status: answer?.ok && answer.data.pinned !== false ? answer.data : null };
      }
      if (!alive()) break;
      if (!next) next = { discovery: state.discovery, base: state.base,
        auth: state.auth, status: null, refusal: null };
      state = { ...next, discovery: next.discovery || state.discovery, base: next.base || state.base };
      if (next.auth?.pinned === false || next.refusal) {
        following = false;
        paint(state);
        return;
      }
      if (!next.status) {
        if (++offline >= ENGINE_NOT_STARTED_AFTER) paint(state, {
          text: `Still waiting for ${op} status. Check it from the CLI.`
            + (engineView(state).recoveryCli ? ` Recover with ${engineView(state).recoveryCli} if the engine stopped.` : ""),
          tone: "warn",
        });
        continue;
      }
      offline = 0;
      const operation = next.status?.operation;
      if (next.status?.running && operation && operation.op !== op) {
        return follow(state, operation.op, null, operation);
      }
      const match = operation && operation.op === op && (
        accepted?.started_at ? operation.started_at === accepted.started_at
          : legacyStart ? operation.started_at === legacyStart
            : seen || operation.state === "starting" || operation.state === "running"
              || operation.started_at !== previous?.started_at);
      if (match) {
        seen = true;
        if (!accepted?.started_at && operation.started_at) legacyStart = operation.started_at;
      }
      if (next.status?.running || operation?.state === "starting" || operation?.state === "running") {
        idle = 0;
        paint(state, waiting);
        continue;
      }
      if (!match) {
        if (healthy && next.status && ++idle >= ENGINE_NOT_STARTED_AFTER) {
          outcome = { text: uncertain
            ? `Could not confirm whether ${op} started. Check the operation status before trying again.`
            : `${op} was accepted, but its result is unavailable. Check the operation status.`, tone: "warn" };
          break;
        }
        continue;
      }
      if (!operation.ok) {
        const view = engineView(state);
        outcome = {
          text: `${op} did not complete (${engineOutcome(operation)}).`
            + (stops && !healthy && view.recoveryCli
              ? ` The engine is stopped; recover with ${view.recoveryCli}.` : ""),
          tone: "warn",
        };
        break;
      }
      if (!healthy) {
        if (++reviewDown >= ENGINE_NOT_STARTED_AFTER) paint(state, {
          text: `${op} finished; waiting for the review API to return. Check the engine from the CLI.`,
          tone: "warn",
        });
        else paint(state, waiting);
        continue;
      }
      outcome = {
        text: `${op} finished.` + (engineView(state).ops[op]?.takes_effect === "next_restart"
          ? " It takes effect at the next restart." : ""),
        tone: "ok",
      };
      break;
    }
    following = false;
    if (!alive()) return;
    if (outcome) paint(state, outcome);
    if (outcome) {
      if (op === "update") checkForUpdate();
      refreshHarnesses();
    }
  };

  // Closing the drawer withdraws a confirmation that has not been sent yet:
  // after every wait between the confirm button and the POST, a closed
  // section stops, so nothing is posted from a drawer the operator has left.
  const request = async (op, label, view) => {
    if (starting || following || closed) return;
    starting = true;
    if (!await engineConfirm(op, label, view.ops[op], view) || closed) {
      starting = false;
      if (!closed && painted) paint(...painted);
      return;
    }
    const state = await engineWithin((signal) => engineOpsLoad(signal)).catch(() => null);
    if (closed) return;
    if (!state) { starting = false; paint(painted?.[0] || {},
      { text: "Could not reach the engine-ops service. Check its status before trying again.", tone: "warn" }); return; }
    const url = state.base;
    if (!state.status || !url) { starting = false; paint(state); return; }
    const previous = state.status.operation;
    following = true;
    paint(state, { text: `Starting ${op}…`, tone: "busy" });
    let answer = null;
    try { answer = await engineWithin((signal) => engineOpsRequest(url, "/ops/" + op, "POST", {}, signal)); }
    catch { /* no answer: handled below */ }
    starting = false;
    if (closed) return;
    following = false;
    if (answer?.status === 202) return follow(state, op, previous, answer.data.operation || null);
    if (answer?.status === 409 && answer.data.operation) {
      // Someone else's operation is in flight: show it and wait on it.
      const running = answer.data.operation;
      state.status = { ...state.status, running: true, operation: running };
      return follow(state, running.op, null, running);
    }
    if (!answer) return follow(state, op, previous, null, true);
    const problem = answer?.data?.error;
    const fix = problem?.code === "gui_origin_unpinned"
      ? ` On the host, run ${problem.details?.pin_cli || ENGINE_PIN_CLI}.` : "";
    paint(await engineWithin((signal) => engineOpsLoad(signal)).catch(() => state), {
      text: `${op} was not started: ` + (problem
        ? [problem.code, problem.message].filter(Boolean).join(": ") + fix
        : "the engine-ops service did not answer."),
      tone: "warn",
    });
  };

  paint({ discovery: null, status: null }, { text: "Loading…" });
  engineWithin((signal) => engineOpsLoad(signal)).then((state) => {
    if (!alive()) return;
    if (state.status?.running && state.status.operation)
      follow(state, state.status.operation.op, null);
    else paint(state);
  }, () => {
    if (alive()) paint({ discovery: null, status: null }, {
      text: "Engine status did not answer. Check the engine-ops service and reopen this drawer.", tone: "warn",
    });
  });
  checkForUpdate();
  refreshHarnesses();
  return () => {
    closed = true;
    clearTimeout(waitTimer);
    if (wake) wake();
  };
}

// Account (spec #271): who is signed in, this device, the other devices, sign
// out and revoke. All of it is the host authority's: the review server only
// says where the authority is. A revoked device is returned to the sign-in
// screen by its own next request.
const ACCOUNT_SESSIONS_CLI = "./sc auth sessions";
const accountWhen = (iso) => iso ? new Date(iso).toLocaleString() : "unknown";
const accountDevice = (session) => session?.device || "Unnamed device";

async function accountLoad() {
  let where = null;
  try { where = await api("/auth/status"); } catch { /* an engine without sign-in, or down */ }
  const base = authorityBase(where?.authority?.url);
  if (!base) return { base: null, down: true };
  try {
    const status = await engineOpsRequest(base, "/auth/status");
    if (!status.ok) return { base, refusal: status.data.error || { code: String(status.status) } };
    if (status.data.signed_in === false) {
      goToSignIn();
      return new Promise(() => {});
    }
    const listed = await engineOpsRequest(base, "/auth/sessions");
    return { base, user: status.data.user, current: status.data.session,
      sessions: listed.ok ? listed.data.sessions || [] : null };
  } catch { return { base, down: true }; }
}

// Plain confirmation for revoking one device. Resolves true only on confirm.
function accountConfirmRevoke(session) {
  return new Promise((resolve) => {
    const cancel = el("button", { className: "act", type: "button", textContent: "Cancel" });
    const confirm = el("button", {
      className: "act primary danger", type: "button", textContent: "Revoke",
    });
    const body = el("div", { className: "engine-confirm" },
      el("p", {}, `Revoke ${accountDevice(session)}, last seen ${accountWhen(session.last_seen_at)}?`),
      el("p", {}, "That browser is returned to the sign-in screen on its next request."));
    let answer = false;
    const close = openActionModal({
      title: "Revoke device", bodyNode: body, dismissNode: cancel, actionNode: confirm,
      width: 440, height: 260,
    });
    const finish = () => { close(); resolve(answer); };
    const overlay = body.closest ? body.closest(".modal-overlay") : null;
    if (overlay) {
      overlay.closeModal = finish;
      overlay.onmousedown = (event) => { if (event.target === overlay) finish(); };
    }
    cancel.onclick = finish;
    confirm.onclick = () => { answer = true; finish(); };
  });
}

function renderDrawerAccount(mount) {
  let closed = false;
  const note = (text, tone = "") =>
    el("div", { className: "drawer-note" + (tone ? " " + tone : ""), role: "status" }, text);
  const paint = (state, message = null) => {
    if (closed) return;
    if (state.down) {
      mount.replaceChildren(
        note("The host authority is not running, so this page cannot list devices, "
          + "revoke one, or sign out. Start it with ./sc launch."),
        el("div", { className: "drawer-note" }, "From the host: ",
          el("code", { className: "engine-cli" }, ACCOUNT_SESSIONS_CLI)));
      return;
    }
    if (state.refusal) {
      mount.replaceChildren(note("The host authority refused this page: "
        + [state.refusal.code, state.refusal.message].filter(Boolean).join(": ")));
      return;
    }
    const signOut = el("button", { className: "act", type: "button", textContent: "Sign out" });
    signOut.onclick = async () => {
      signOut.disabled = true;
      try {
        const answer = await engineOpsRequest(state.base, "/auth/sign-out", "POST", {});
        if (answer.ok) { location.assign(SIGN_IN_PATH); return; }
        paint(state, "Sign-out failed: " + (answer.data.error?.message || answer.status));
      } catch { paint(state, "Sign-out failed: the host authority did not answer."); }
    };
    const others = (state.sessions || []).filter((session) => !session.current);
    const list = el("div", { className: "account-devices" });
    for (const session of others) {
      const revoke = el("button", { className: "act", type: "button", textContent: "Revoke" });
      revoke.setAttribute("aria-label", `Revoke ${accountDevice(session)}`);
      revoke.onclick = async () => {
        if (!await accountConfirmRevoke(session) || closed) return;
        revoke.disabled = true;
        try {
          const answer = await engineOpsRequest(
            state.base, "/auth/sessions/revoke", "POST", { id: session.id });
          if (answer.ok && answer.data.current) { location.assign(SIGN_IN_PATH); return; }
          const failed = answer.ok ? null
            : "Revoke failed: " + (answer.data.error?.message || answer.status);
          const next = await accountLoad();
          paint(next, failed);
        } catch { paint(state, "Revoke failed: the host authority did not answer."); }
      };
      list.append(el("div", { className: "account-device" },
        el("div", { className: "account-device-name" }, accountDevice(session)),
        el("div", { className: "drawer-note" }, `Last seen ${accountWhen(session.last_seen_at)}`),
        revoke));
    }
    mount.replaceChildren(
      el("div", { className: "engine-facts" },
        el("span", { className: "engine-k" }, "Signed in as"),
        el("span", { className: "engine-v" }, state.user?.username || "unknown"),
        el("span", { className: "engine-k" }, "This device"),
        el("span", { className: "engine-v" },
          `${accountDevice(state.current)} · since ${accountWhen(state.current?.created_at)}`)),
      el("div", { className: "drawer-actions" }, signOut),
      el("div", { className: "account-heading" }, "Other devices"),
      state.sessions === null ? note("The device list could not be read.")
        : others.length ? list : note("No other device is signed in."),
      ...(message ? [note(message, "warn")] : []));
  };
  mount.replaceChildren(note("Loading…"));
  accountLoad().then((state) => paint(state));
  return () => { closed = true; };
}

for (const [id, render] of [
  ["drawer-tokens", renderDrawerTokens],
  ["drawer-models", renderDrawerModels],
  ["drawer-engine", renderDrawerEngine],
  ["drawer-account", renderDrawerAccount],
]) DRAWER_SECTIONS.find((section) => section.id === id).render = render;

// "＋ Chat" asks the server for its catalogue without waiting on the answer:
// the GET alone makes a stale server start its own background refresh. Only
// the server's `stale` flag is read. A stale answer earns one notice and one
// bounded watch that reloads the catalogue when the refresh lands, then stops;
// past the cap it gives up quietly and the next read picks the result up.
const CATALOGUE_WATCH_MS = 3000;
const CATALOGUE_WATCH_LIMIT = 20;
// The watch belongs to the Chats view. Once the operator has left it, the
// new-chat path issues no catalogue request and raises no catalogue notice:
// the router's show() calls stopCatalogueWatch() on every other view, and
// each step below re-checks before it reads or speaks. An answer that was
// already in flight may still update the in-memory catalogue, silently.
let catalogueWatch = null;   // { timer } while one watch is armed, else null
const catalogueWatchInView = () => activeTab === "interface";
function stopCatalogueWatch() {
  if (!catalogueWatch) return;
  clearTimeout(catalogueWatch.timer);
  catalogueWatch = null;
}
function watchCatalogueOnNewChat() {
  if (!catalogueWatchInView()) return;
  loadModelCatalogue(false, { announce: catalogueWatchInView }).then((catalog) => {
    if (!catalog.stale || catalogueWatch || !catalogueWatchInView()) return;
    const watch = catalogueWatch = { timer: null };
    const armed = () => catalogueWatch === watch;
    toast("Model catalogue is stale — refreshing in the background.");
    let polls = 0;
    const poll = async () => {
      if (!armed()) return;
      polls += 1;
      let done = polls >= CATALOGUE_WATCH_LIMIT;
      // loadModelCatalogue adopts a fresh answer as the page's catalogue and
      // announces new models itself, so the successful poll is the reload.
      try { if (!(await loadModelCatalogue(false, { announce: armed })).stale) done = true; }
      catch { /* a transient read failure spends one poll */ }
      if (!armed()) return;   // cancelled while the read was out
      if (done) stopCatalogueWatch();
      else watch.timer = setTimeout(poll, CATALOGUE_WATCH_MS);
    };
    watch.timer = setTimeout(poll, CATALOGUE_WATCH_MS);
  }, () => { /* chat creation never depends on the catalogue */ });
}

// ── Analytics ──────────────────────────────────────────────────────────────
// Token & session analytics (doc #11). Timestamps arrive as UTC ISO; ALL
// day-grouping and displayed times are LOCAL — translated here at render,
// never on the server. The tab load runs an incremental sweep first so the
// view reflects harness data as of now.
let anFilters = { harness: "", model: "" };  // provider intentionally absent — harness + model identify the slice
let anSessions = [];      // accumulated cards across "More" pages
let anNextBefore = null;  // cursor for the next page (null = no older rows)
let anDaysLoaded = 0;     // window size loaded so far (7 per page)
let anClass = null;  // selected stat card; null = combined (all classes summed)
let anView = "tokens";    // 'tokens' | 'quota' — sub-view, carried in the hash

const AN_CLASSES = [
  ["input_tokens", "Input"], ["output_tokens", "Output"],
  ["cache_read_tokens", "Cache read"], ["cache_write_tokens", "Cache write"],
  ["reasoning_tokens", "Reasoning"],
];

const fmtTok = (n) => n == null ? "—"
  : n >= 1e9 ? (n / 1e9).toFixed(1) + "B"
  : n >= 1e6 ? (n / 1e6).toFixed(1) + "M"
  : n >= 1e3 ? (n / 1e3).toFixed(1) + "k" : String(n);
const cardTotal = (c) => ["input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"]
  .reduce((t, k) => t + (c[k] || 0), 0);
const localDay = (iso) => iso ? new Date(iso).toLocaleDateString(undefined,
  { weekday: "short", year: "numeric", month: "short", day: "numeric" }) : "undated";
const localTime = (iso) => iso ? new Date(iso).toLocaleTimeString(undefined,
  { hour: "2-digit", minute: "2-digit" }) : "—";

function anQuery(extra = {}) {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries({ ...anFilters, ...extra })) if (v) p.set(k, v);
  const s = p.toString();
  return s ? "?" + s : "";
}

const AN_RANGES = [["1W", 7], ["1M", 30], ["3M", 90], ["6M", 180]];
let anRange = 7;          // the active time chip, in days

async function anLoadPage(days) {
  const d = await api("/analytics/sessions" + anQuery({
    ...(anNextBefore ? { before: anNextBefore } : {}), days }));
  anSessions.push(...d.sessions);
  anNextBefore = d.next_before;
  anDaysLoaded += days;
}

// ── chart: local-day buckets + a monotone-cubic spline ──
// Buckets come from the loaded session cards (not a second endpoint), so the
// stat cards, the graph, and the list below always agree — same window, same
// filters, same local-day boundaries. Empty days are measured zero, not gaps.
function anBuckets(cls) {  // cls null = combined (the four classes summed)
  const days = anDaysLoaded || anRange;
  const keyOf = (d) => `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`;
  const buckets = [];
  const byKey = {};
  for (let i = days - 1; i >= 0; i--) {
    const d = new Date(Date.now() - i * 864e5);
    const b = { key: keyOf(d), date: d, value: 0 };
    buckets.push(b);
    byKey[b.key] = b;
  }
  for (const c of anSessions) {
    if (!c.started_at) continue;
    const b = byKey[keyOf(new Date(c.started_at))];
    if (b) b.value += cls ? (c[cls] || 0) : cardTotal(c);
  }
  return buckets;
}

// Monotone cubic interpolation (Fritsch–Carlson, d3 curveMonotoneX shape):
// smooth through every point with no overshoot — a spend series never dips
// below what was measured just to look curvy.
function monotonePath(pts) {
  if (pts.length < 2) return "";
  const n = pts.length;
  const dx = [], dy = [], m = [];
  for (let i = 0; i < n - 1; i++) {
    dx.push(pts[i + 1][0] - pts[i][0]);
    dy.push(pts[i + 1][1] - pts[i][1]);
    m.push(dy[i] / (dx[i] || 1));
  }
  const t = [m[0]];
  for (let i = 1; i < n - 1; i++)
    t.push(m[i - 1] * m[i] <= 0 ? 0
      : 3 * (dx[i - 1] + dx[i]) / ((2 * dx[i] + dx[i - 1]) / m[i - 1] + (dx[i] + 2 * dx[i - 1]) / m[i]));
  t.push(m[n - 2]);
  let d = `M${pts[0][0]},${pts[0][1]}`;
  for (let i = 0; i < n - 1; i++) {
    const h = dx[i] / 3;
    d += `C${pts[i][0] + h},${pts[i][1] + h * t[i]} ` +
         `${pts[i + 1][0] - h},${pts[i + 1][1] - h * t[i + 1]} ` +
         `${pts[i + 1][0]},${pts[i + 1][1]}`;
  }
  return d;
}

const niceMax = (v) => {
  if (v <= 0) return 1;
  const p = Math.pow(10, Math.floor(Math.log10(v)));
  for (const s of [1, 2, 5, 10]) if (v <= s * p) return s * p;
  return 10 * p;
};

function anChartLabel() {
  const cls = anClass ? AN_CLASSES.find(([k]) => k === anClass)[1] : "Total";
  const scope = [anFilters.harness || "all harnesses", anFilters.model].filter(Boolean).join(" · ");
  return `${cls} tokens — last ${anDaysLoaded || anRange} days — ${scope}`;
}

const SVG = "http://www.w3.org/2000/svg";
const svgEl = (t, attrs = {}) => {
  const n = document.createElementNS(SVG, t);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  return n;
};

function anChart(cls) {
  const buckets = anBuckets(cls);
  const W = 860, H = 180, L = 48, R = 14, T = 10, B = 22;
  const iw = W - L - R, ih = H - T - B;
  const ymax = niceMax(Math.max(...buckets.map((b) => b.value)));
  const x = (i) => L + (buckets.length === 1 ? iw / 2 : (i / (buckets.length - 1)) * iw);
  const y = (v) => T + ih - (v / ymax) * ih;
  const pts = buckets.map((b, i) => [x(i), y(b.value)]);

  const wrap = el("div", { className: "an-chart-wrap", tabIndex: 0 });
  wrap.append(el("div", { className: "an-chart-title" }, anChartLabel()));
  const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, class: "an-chart" });

  // recessive hairline grid + clean y ticks (0 / mid / max)
  for (const v of [0, ymax / 2, ymax]) {
    svg.append(svgEl("line", { x1: L, x2: W - R, y1: y(v), y2: y(v), class: "an-grid" }));
    const tick = svgEl("text", { x: L - 6, y: y(v) + 3, class: "an-tick", "text-anchor": "end" });
    tick.textContent = fmtTok(v);
    svg.append(tick);
  }
  // x labels: first, middle, last day (local)
  const xLabel = (i, anchor) => {
    const t2 = svgEl("text", { x: x(i), y: H - 6, class: "an-tick", "text-anchor": anchor });
    t2.textContent = buckets[i].date.toLocaleDateString(undefined, { month: "short", day: "numeric" });
    return t2;
  };
  svg.append(xLabel(0, "start"), xLabel(Math.floor(buckets.length / 2), "middle"),
             xLabel(buckets.length - 1, "end"));

  const line = monotonePath(pts);
  svg.append(svgEl("path", { d: `${line}L${x(buckets.length - 1)},${y(0)}L${x(0)},${y(0)}Z`, class: "an-area" }));
  svg.append(svgEl("path", { d: line, class: "an-line" }));

  // crosshair + tooltip: aim at a day, never at the 2px line; arrows work too
  const cross = svgEl("line", { y1: T, y2: T + ih, class: "an-cross", visibility: "hidden" });
  const dot = svgEl("circle", { r: 4, class: "an-dot", visibility: "hidden" });
  svg.append(cross, dot);
  const tip = el("div", { className: "an-tip", hidden: true });
  wrap.append(svg, tip);

  let cur = -1;
  const show = (i) => {
    cur = i;
    const [px, py] = pts[i];
    cross.setAttribute("x1", px); cross.setAttribute("x2", px);
    cross.setAttribute("visibility", "visible");
    dot.setAttribute("cx", px); dot.setAttribute("cy", py);
    dot.setAttribute("visibility", "visible");
    tip.replaceChildren(
      el("b", {}, (buckets[i].value || 0).toLocaleString()),
      " ", el("span", { className: "muted" },
        buckets[i].date.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" })));
    tip.hidden = false;
    const frac = (px - L) / iw;
    tip.style.left = `calc(${(px / W) * 100}% - ${Math.round(frac * tip.offsetWidth)}px)`;
    tip.style.top = `${Math.max(0, (py / H) * 100 - 18)}%`;
  };
  const hide = () => { cur = -1; cross.setAttribute("visibility", "hidden");
    dot.setAttribute("visibility", "hidden"); tip.hidden = true; };
  svg.addEventListener("pointermove", (e) => {
    const r = svg.getBoundingClientRect();
    const px = ((e.clientX - r.left) / r.width) * W;
    let best = 0;
    for (let i = 1; i < pts.length; i++) if (Math.abs(pts[i][0] - px) < Math.abs(pts[best][0] - px)) best = i;
    show(best);
  });
  svg.addEventListener("pointerleave", hide);
  wrap.addEventListener("keydown", (e) => {
    if (e.key === "ArrowRight") { show(Math.min(cur + 1, pts.length - 1)); e.preventDefault(); }
    else if (e.key === "ArrowLeft") { show(Math.max(cur - 1, 0)); e.preventDefault(); }
    else if (e.key === "Escape") hide();
  });
  wrap.addEventListener("blur", hide);
  return wrap;
}

function anSelect(label, key, values, onChange) {
  const wrap = el("label", { className: "an-filter" }, microlabel(label));
  const sel = el("select", { className: "an-select" });
  sel.append(el("option", { value: "" }, "All"));
  for (const v of values) sel.append(el("option", { value: v, selected: anFilters[key] === v }, v));
  sel.onchange = () => onChange(sel.value);
  wrap.append(sel);
  return wrap;
}

function anSessionCard(c) {
  const row = el("details", { className: "sess" });
  const head = el("summary", { className: "sess-head" });
  head.append(el("span", { className: "sess-time" },
    localTime(c.started_at) + "–" + localTime(c.ended_at)));
  head.append(el("span", { className: "pill" + (c.unattributed ? " warn" : "") },
    c.unattributed ? "unattributed" : c.shell || "?"));
  head.append(el("span", { className: "pill" }, c.harness));
  if (c.models) head.append(el("span", { className: "sess-model" }, c.models));
  const title = c.title || "";
  head.append(el("span", { className: "sess-title" },
    title.length > 100 ? title.slice(0, 100) + "…" : title));
  head.append(el("span", { className: "sess-tok" }, fmtTok(cardTotal(c) || null)));
  row.append(head);

  const body = el("div", { className: "sess-body" });
  if (title.length > 100) body.append(el("div", { className: "sess-full-title" }, title));
  body.append(statRow([
    ["input", fmtTok(c.input_tokens)], ["output", fmtTok(c.output_tokens)],
    ["cache read", fmtTok(c.cache_read_tokens)], ["cache write", fmtTok(c.cache_write_tokens)],
    ...(c.reasoning_tokens != null ? [["reasoning", fmtTok(c.reasoning_tokens)]] : []),
  ]));
  const meta = [];
  if (c.providers) meta.push(["provider", c.providers]);
  if (c.shell_session) meta.push(["session", c.shell_session]);
  if (c.status !== "ok") meta.push(["status", c.status]);
  if (meta.length) body.append(statRow(meta));
  body.append(el("code", { className: "sess-ref" }, c.harness_session_ref));
  row.append(body);
  return row;
}

async function anTokenSection(root) {
  root.replaceChildren(el("div", { className: "muted" }, "sweeping harness data…"));
  try { await api("/analytics/sweep", "POST"); } catch { /* sweep is best-effort; show what's stored */ }
  const winDays = anDaysLoaded || anRange;
  const winFrom = new Date(Date.now() - winDays * 864e5).toISOString().slice(0, 10);
  let filters, usage;
  try {
    [filters, usage] = await Promise.all([
      api("/analytics/filters"), api("/analytics/usage" + anQuery({ from: winFrom }))]);
    if (!anSessions.length && !anDaysLoaded) await anLoadPage(anRange);
  } catch (e) {
    root.replaceChildren(el("div", { className: "card" }, "error: " + e.message));
    return;
  }
  root.replaceChildren();

  // filter row — harness + model scope everything below (provider is
  // deliberately absent: harness + model already identify the slice); the
  // segmented time chips sit right and set the whole window
  const reset = (k) => (v) => {
    anFilters[k] = v;
    anSessions = []; anNextBefore = null; anDaysLoaded = 0;
    anTokenSection(root);
  };
  const rangeSeg = el("div", { className: "filters seg an-range" });
  for (const [label, days] of AN_RANGES) {
    const chip = el("button", { className: "chip" + (anRange === days && anDaysLoaded <= days ? " on" : ""),
      type: "button", textContent: label });
    chip.onclick = () => {
      anRange = days;
      anSessions = []; anNextBefore = null; anDaysLoaded = 0;
      anTokenSection(root);
    };
    rangeSeg.append(chip);
  }
  root.append(el("div", { className: "an-filters" },
    anSelect("Harness", "harness", filters.harnesses, reset("harness")),
    anSelect("Model", "model", filters.models, reset("model")),
    rangeSeg));

  // stat cards, then the graph in ITS OWN card: no card selected = the
  // combined total is graphed; clicking a card graphs that class, clicking it
  // again deselects back to combined. Totals and buckets both come from the
  // loaded session cards, so cards, graph, and the list below always agree.
  const totals = {};
  for (const [k] of AN_CLASSES)
    totals[k] = anSessions.reduce((t, c) => c[k] == null ? t : (t ?? 0) + c[k], null);
  if (anClass && totals[anClass] == null) anClass = null;  // slice stopped exposing it
  const graphCard = el("div", { className: "card an-graph" });
  const cardRow = el("div", { className: "an-cards" });
  const drawCards = () => {
    cardRow.replaceChildren();
    for (const [k, label] of AN_CLASSES) {
      if (k === "reasoning_tokens" && totals[k] == null) continue;  // not exposed in this slice
      const c = el("button", { className: "an-card" + (anClass === k ? " on" : ""), type: "button" });
      c.append(el("span", { className: "an-card-label" }, label),
               el("span", { className: "an-card-value" }, fmtTok(totals[k] ?? 0)));
      c.onclick = () => {
        anClass = anClass === k ? null : k;
        drawCards();
        graphCard.replaceChildren(anChart(anClass));
      };
      cardRow.append(c);
    }
  };
  drawCards();
  graphCard.append(anChart(anClass));
  root.append(cardRow, graphCard);

  // usage panels — favorite model by flavor · peak day · features shipped ·
  // specs shipped · docs outstanding. Peak day is client-computed from the
  // combined buckets (all classes, all models in the slice); favorites and
  // shipped counts are window-scoped server-side; outstanding is current-state.
  const panelsTop = el("div", { className: "an-panels" });
  const panels = el("div", { className: "an-panels" });
  // items: strings, or {id, label} — an id renders as #id with a copy button
  // so the number can ride straight into a Roadmap/Docs/Flags search.
  const panel = (label, valueText, items) => {
    const p = el("div", { className: "card an-panel" });
    p.append(microlabel(label), el("div", { className: "an-panel-value" }, valueText));
    for (const it of (items || []).slice(0, 5)) {
      const row = el("div", { className: "an-usage-row" });
      if (it && typeof it === "object") {
        const num = "#" + it.id;
        const btn = el("button", { className: "an-copy", type: "button", title: `copy ${num}` }, "⧉");
        btn.onclick = () => navigator.clipboard.writeText(num)
          .then(() => toast(`copied ${num}`), () => toast("copy failed"));
        row.append(el("span", { className: "an-id" }, num), btn,
                   el("span", { className: "an-row-label" }, it.label || ""));
        row.title = `${num} ${it.label || ""}`;
      } else {
        row.append(it);
      }
      p.append(row);
    }
    return p;
  };
  // row 1: favorite model by flavor + peak day. The favorite card is always
  // rendered — "—" until shell attribution has data to roll up.
  const favP = el("div", { className: "card an-panel" }, microlabel("Favorite model by flavor"));
  const favs = usage.favorite_models || [];
  if (!favs.length) favP.append(el("div", { className: "an-panel-value" }, "—"));
  for (const f of favs)
    favP.append(el("div", { className: "an-usage-row" },
      el("span", { className: "pill" }, f.flavor), " ", f.model,
      el("span", { className: "muted" }, ` — ${f.sessions} session(s)`)));
  panelsTop.append(favP);
  const peak = anBuckets(null).reduce((a, b) => (b.value > a.value ? b : a));
  panelsTop.append(panel("Peak day", peak.value ? fmtTok(peak.value) : "—",
    peak.value ? [peak.date.toLocaleDateString(undefined,
      { weekday: "short", month: "short", day: "numeric" }) + " — all models"] : []));
  // row 2: the shipped/owed trio
  panels.append(panel("Features shipped", String((usage.features_shipped || []).length),
    (usage.features_shipped || []).map((f) => ({ id: f.feature_id, label: f.title }))));
  panels.append(panel("Specs shipped", String((usage.specs_shipped || []).length),
    (usage.specs_shipped || []).map((s) => ({ id: s.document_id, label: s.title || s.feature_title }))));
  panels.append(panel("Docs outstanding", String((usage.docs_outstanding || []).length),
    (usage.docs_outstanding || []).map((f) => ({ id: f.feature_id, label: f.title }))));
  root.append(panelsTop, panels);

  // Session history is grouped by local day, newest first.
  const list = el("div", {});
  root.append(list);
  if (!anSessions.length) {
    list.append(el("div", { className: "muted" }, "No sessions in the loaded window."));
  }
  const byDay = new Map();  // insertion order follows the DESC-sorted rows
  for (const c of anSessions) {
    const day = localDay(c.started_at);
    if (!byDay.has(day)) byDay.set(day, []);
    byDay.get(day).push(c);
  }
  for (const [day, cards] of byDay) {
    const dayCard = el("div", { className: "card an-day" });
    dayCard.append(el("h2", {}, day));
    for (const c of cards) dayCard.append(anSessionCard(c));
    list.append(dayCard);
  }
  if (anNextBefore) {
    const more = el("button", { className: "act", type: "button", textContent: "More ↓ (7 more days)" });
    more.onclick = async () => {
      more.disabled = true;
      try { await anLoadPage(7); anTokenSection(root); }
      catch (e) { toast("error: " + e.message); more.disabled = false; }
    };
    list.append(el("div", { className: "an-more" }, more));
  }
}

// ── Provider Quota — harness quota (spec doc #57, superseding #49) ────────────
// Token Analytics answers *what did we spend*; this answers *how much of each
// provider's limit has been used*.
// ONE CARD PER PROVIDER, showing that provider's most recent reading and the
// age of the reading. Nothing about who is signed in — decision #75.
//
// Three rules carry the whole section, and all three are about not lying:
//
// 1. COLOUR IS THRESHOLD-DRIVEN AND PROVIDER-BLIND. It is computed from
//    used_percent alone, never from a provider's own severity field: anthropic
//    sends severity=normal at 22%, openai limit_reached=true at 100%, moonshot
//    nothing at all. Three vocabularies would be three colour rules on one page.
// 2. A MISSING NUMBER IS NEVER DRAWN AS A ZERO. used_percent NULL renders
//    "n/a" with no bar — a window whose percent could not be derived, or a
//    provider that reports counts against limit_value 0. A 0% meter reads as
//    measured, and "we did not get a number" is not 0%.
// 3. THE CARD NEVER MAKES A CLAIM ABOUT THE OPERATOR'S SESSION. It has no
//    label, no account id, no plan and no sign-in language, so the two defects
//    that shipped as false claims — a 403 rendered "signed out — last known"
//    while the operator was actively using Codex (#196), and a lapsed 15-minute
//    Kimi token rendered "no account identified" (#197) — cannot be expressed
//    here at all. A failed probe leaves the last-known figures standing with
//    their age, and says nothing else.
//
// The per-provider status still comes from the response's status field, never
// inferred from whether windows arrived: no windows is both "nothing
// configured" and "the probe failed", and the operator has to be able to tell
// those apart.
const AN_PROVIDER_LABEL = { anthropic: "Claude", openai: "Codex", moonshot: "Kimi" };
// Where the operator goes to manage the account itself. This panel deliberately
// stops at usage against each limit — the FnB's ruling that retired account identity
// rests on the provider's own page being one click away, so the link is part of
// the design and not a convenience. Each URL is taken from the harness CLI's own
// binary rather than guessed; Kimi links straight to its membership quota tab.
const AN_PROVIDER_USAGE_URL = {
  anthropic: "https://claude.ai/settings/usage",
  openai: "https://chatgpt.com/codex/settings/usage",
  moonshot: "https://www.kimi.ai/membership/subscription?tab=quota",
};
// Display order for a card's windows. Unrecognized kinds sort last rather than
// being dropped — the probe stores a window it could not map under its raw
// duration precisely so the panel still shows it.
const AN_WINDOW_ORDER = ["session", "five_hour", "weekly", "weekly_scoped", "short"];
const AN_WINDOW_LABEL = {
  session: "Session", five_hour: "5-hour", weekly: "Weekly",
  weekly_scoped: "Weekly · scoped", short: "Short",
};
const anWindowRank = (w) => {
  const i = AN_WINDOW_ORDER.indexOf(w.window_kind);
  return i < 0 ? AN_WINDOW_ORDER.length : i;
};
const anWindowName = (w) => (AN_WINDOW_LABEL[w.window_kind] || w.window_kind)
  + (w.scope ? " · " + w.scope : "");

// below 80 normal · 80+ amber · 95+ red. NULL has no class: an absent number is
// not a low one, so it gets no colour rather than the reassuring one.
const anQuotaClass = (pct) => pct == null ? "" : pct >= 95 ? " red" : pct >= 80 ? " amber" : "";
const anPct = (pct) => pct == null ? "n/a" : Math.round(pct * 10) / 10 + "%";

function anDuration(ms) {
  const mins = Math.round(ms / 60000);
  if (mins < 1) return "<1m";
  if (mins < 60) return mins + "m";
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return hrs + "h" + (mins % 60 ? " " + (mins % 60) + "m" : "");
  const days = Math.floor(hrs / 24);
  return days + "d" + (hrs % 24 ? " " + (hrs % 24) + "h" : "");
}
// Reset renders as a countdown, not a timestamp — "in 3h 12m" answers the
// question the operator actually has. A reset already past reads "due" rather
// than a negative duration; an absent or unparseable one reads "—", never now.
function anCountdown(iso) {
  const t = iso ? new Date(iso).getTime() : NaN;
  if (!Number.isFinite(t)) return "—";
  const ms = t - Date.now();
  return ms <= 0 ? "due" : "in " + anDuration(ms);
}
function anAge(iso) {
  const t = iso ? new Date(iso).getTime() : NaN;
  if (!Number.isFinite(t)) return "—";
  const ms = Date.now() - t;
  return ms <= 0 ? "just now" : anDuration(ms) + " ago";
}

function anWindowRow(w, provider) {
  const pct = w.used_percent;
  const isKimi = provider === "moonshot";
  const row = el("div", { className: "an-win" });
  row.append(el("div", { className: "an-win-head" },
    el("span", { className: "an-win-name" }, anWindowName(w)),
    el("span", { className: "an-win-pct" + anQuotaClass(pct) }, anPct(pct))));
  const meter = el("div", { className: "an-meter" });
  if (pct != null) {
    // Clamped: a provider reporting over 100 fills the track, it does not
    // overflow it. NULL draws no fill at all — an empty track is honest.
    const fill = el("div", { className: "an-meter-fill" + anQuotaClass(pct) });
    fill.style.width = Math.max(0, Math.min(100, pct)) + "%";
    meter.append(fill);
  }
  row.append(meter);
  const meta = [];
  if (!isKimi && (w.used != null || w.limit_value != null))
    meta.push(["used", (w.used == null ? "—" : fmt(w.used))
      + " / " + (w.limit_value == null ? "—" : fmt(w.limit_value))]);
  meta.push(["resets", anCountdown(w.resets_at)]);
  if (w.status && w.status !== "ok") meta.push(["status", w.status]);
  const line = statRow(meta);
  if (w.resets_at) line.title = "resets " + w.resets_at;
  row.append(line);
  return row;
}

// The status line a card carries under its heading. It describes THE PROBE, never
// the operator: `unauth` says the token we hold is not usable, which is a fact
// about a credential file, and stops there. The words "signed out" and "no
// account identified" are gone from this section on purpose — both were
// rendered while the operator was signed in and working (#196, #197).
const AN_STATUS_NOTE = {
  na: "no readable credential file",
  unauth: "token not usable",
  error: "probe failed",
};

function anProviderCard(prov) {
  const status = prov.status;
  const card = el("div", { className: "card an-acct" });

  // No muted styling and no dimming, for any status. Muting existed to mark a
  // card as "not the current account", a distinction a provider-level panel
  // does not have — and a dimmed card reads as a lesser truth, when in fact the
  // numbers on a degraded card are exactly as real as the ones on a fresh card.
  // The AGE is what distinguishes them, and it is right there in the footer.
  const head = el("div", { className: "an-acct-head" });
  head.append(el("h2", {}, AN_PROVIDER_LABEL[prov.provider] || prov.provider));
  head.append(el("span", { className: "pill" }, prov.provider));
  if (status && status !== "ok") {
    const note = AN_STATUS_NOTE[status] || status;
    const tokenRefreshes = status === "unauth";
    const badge = el("span", { className: "pill " + (tokenRefreshes ? "info" : "warn") },
      note + (!tokenRefreshes && prov.detail ? " · " + prov.detail : ""));
    if (tokenRefreshes) {
      const provider = AN_PROVIDER_LABEL[prov.provider] || prov.provider;
      badge.title = "Refreshes automatically the next time you use " + provider + "."
        + (prov.detail ? " Last probe: " + prov.detail : "");
    }
    head.append(badge);
  }
  card.append(head);

  const wins = [...(prov.windows || [])].sort((a, b) => anWindowRank(a) - anWindowRank(b));
  // "No reading yet" is not the same sentence as "no windows reported", and the
  // difference is the operator's next move. A provider that has never returned
  // anything has nothing to show; one that returned an intact envelope carrying
  // zero windows is genuinely idle and that IS its reading.
  //
  // THE SIGNAL IS THE STATUS, NOT captured_at, and the distinction is the whole
  // reason this branch exists at all. captured_at is derived from window rows,
  // so a card with no windows never has one — reading it here asked a question
  // whose answer was fixed, and the idle sentence could not be reached by any
  // response the API can emit (L-614-2). `ok` with zero windows is the probe
  // saying it got an intact answer and there was nothing in it; any other
  // status with zero windows means nothing has ever been read, and the pill
  // above already says why.
  if (!wins.length)
    card.append(el("div", { className: "muted" },
      prov.status === "ok" ? "no windows reported" : "no reading yet"));
  for (const w of wins) card.append(anWindowRow(w, prov.provider));

  const foot = el("div", { className: "an-acct-foot" });
  // THE AGE IS NEVER OMITTED AND NEVER SOFTENED. It is the whole of the
  // empty-state rule: a probe that cannot get fresh numbers leaves the last
  // known ones standing, and the only thing that keeps that honest is saying
  // how old they are. A card with no age would present stale figures as fresh.
  if (prov.captured_at)
    foot.append(el("span", { className: "muted" }, "as of " + anAge(prov.captured_at)));
  // NO PER-CARD REFRESH. There was one, and it re-probed all three providers —
  // one probe run is the only thing the route can do. Per-card refresh made
  // sense under the ACCOUNT model, where cards differed in whether they could
  // be refreshed at all; provider cards do not differ that way, so three
  // buttons doing one thing were three labels under-describing it. The
  // section's own "refresh all" says what actually happens and is one control
  // instead of four.
  const actions = el("div", { className: "an-acct-actions" });
  const usageUrl = AN_PROVIDER_USAGE_URL[prov.provider];
  if (usageUrl)
    actions.append(el("a", { className: "act", textContent: "usage page ↗",
      href: usageUrl, target: "_blank", rel: "noopener noreferrer" }));
  foot.append(actions);
  card.append(foot);
  return card;
}

function anDrawQuota(root, d) {
  root.replaceChildren();
  const providers = d.providers || [];

  const head = el("div", { className: "an-acct-bar" });
  head.append(el("span", { className: "muted" }, "most recent reading per provider"));
  const probeAll = el("button", { className: "act", type: "button", textContent: "refresh all ⟳" });
  probeAll.onclick = () => anProbeNow(root, probeAll);
  head.append(probeAll);
  root.append(head);

  if (!providers.length) {
    root.append(el("div", { className: "card muted" }, "No probe has run yet."));
    return;
  }

  // EVERY provider gets a card, including one with no credential file and one
  // that has never been probed. Nothing is filtered out: hiding a card is how a
  // panel stops lying and starts saying nothing, and the operator cannot tell
  // "not configured" from "not readable" from a card that is not there.
  for (const prov of providers) root.append(anProviderCard(prov));
}

// The refresh control — POSTs the probe route, which bypasses the 60s TTL. The
// redraw replaces the button along with everything else, so it is only
// re-enabled on the failure path. It is never disabled by a judgement about
// whether a probe can succeed: the old panel made that judgement from the
// registry's idea of who was signed in and was wrong in exactly the case the
// operator most wants it — a lapsed Kimi token that a re-probe fixes the moment
// they boot the harness.
async function anProbeNow(root, btn) {
  const label = btn.textContent;
  btn.disabled = true;
  btn.textContent = "probing…";
  try {
    anDrawQuota(root, await api("/analytics/quota/probe", "POST"));
  } catch (e) {
    toast("probe error: " + e.message);
    btn.disabled = false;
    btn.textContent = label;
  }
}

// GET is the arrival probe: the route probes for itself when its last attempt
// has aged past the TTL, so the section fires exactly one probe per minute of
// toggling and the client asks for nothing extra.
async function anQuotaSection(root) {
  root.replaceChildren(el("div", { className: "muted" }, "probing providers…"));
  try {
    anDrawQuota(root, await api("/analytics/quota"));
  } catch (e) {
    root.replaceChildren(el("div", { className: "card" }, "error: " + e.message));
  }
}

// The Analytics tab carries its sub-view in the hash, the convention the
// roadmap tab already uses for #roadmap / #roadmap-flow: #analytics = Token
// Analytics, #analytics-quota = Provider Quota. Both keep `analytics` as the
// active nav tab; routeFromHash sets anView and re-renders.
//
// The hash moved with the section's name. #analytics-accounts described a
// per-account panel that no longer exists, and an operator who lands on a URL
// naming a surface they cannot find is exactly the confusion the rename exists
// to prevent — the old hash simply falls through to Token Analytics.
//
// Each section renders into its OWN node, so its replaceChildren() cannot wipe
// the toggle above it — and so arriving at one section never runs the other's
// work: the token sweep and the account probe both fire on entry, and firing
// both would mean three third-party calls every time someone reads their spend.
async function renderAnalytics(root) {
  const seg = el("div", { className: "filters seg an-view" });
  for (const [mode, label] of [["tokens", "Token Analytics"], ["quota", "Provider Quota"]]) {
    const b = el("button", { className: "chip" + (anView === mode ? " on" : ""),
      type: "button", textContent: label });
    b.onclick = () => { location.hash = mode === "quota" ? "analytics-quota" : "analytics"; };
    seg.append(b);
  }
  const body = el("div", {});
  root.replaceChildren(el("div", { className: "an-head" }, seg), body);
  return anView === "quota" ? anQuotaSection(body) : anTokenSection(body);
}

// ── Interface / browser-native conversations ────────────────────────────────
// A browser conversation owns the shell's single session slot until ended. It
// uses the normal CLI preparation path server-side, but deliberately has no
// terminal, tmux controls, or live hand-off between browser and CLI.
const LEGACY_CHAT_HARNESSES = ["opencode", "claude", "codex", "kimi"];
const CHAT_HARNESSES_FROM_SERVER = (defaults) => defaults.harness_status
  ? Object.entries(defaults.harness_status)
    .filter(([, status]) => status.surfaces?.browser)
    .map(([harness]) => harness)
  : LEGACY_CHAT_HARNESSES;
const CHAT_FLAVOR_ORDER = [
  "admin", "planner", "dev", "reviewer", "devops",
];
const CHAT_CONFIGURE_ROUTE = "configure";
const CHAT_HARNESS_DEFAULT_VALUE = "__sc_harness_default__";
const CHAT_HISTORY_POLL_MS = 2000;
const CHAT_PR_POLL_MS = 15000;   // PR discovery itself runs once a minute
const CHAT_MODES = ["chat", "diff"];
const CHAT_TRANSCRIPT_PAGE_TURNS = 20;
const CHAT_TRANSCRIPT_MAX_PAGES = 5;
// Stream events held while a fresh transcript read is in flight, replayed
// past the snapshot it returns; more than this resumes the stream instead.
const CHAT_RECONCILE_REPLAY_MAX = 2048;
let chatRouteShell = "";
let chatRouteConversation = "";
let chatRouteMode = "chat";
let chatSource = null;
let chatReadController = null;
let chatHistoryPollTimer = null;
let chatRenderGeneration = 0;
let chatPendingSend = null;
let chatModeController = null;
// The history pane's "＋ Chat" action (close this chat, start a new one),
// for the open chat's cold-return notice to offer.
let chatNewChatAction = null;
let chatReviewCleanup = null;
let chatConfigurationPromise = null;

function chatLoadConfiguration() {
  if (chatConfigurationPromise) return chatConfigurationPromise;
  const request = (async () => {
    const [catalog, defaults] = await Promise.all([
      loadModelCatalogue(), api("/flavor-defaults"),
    ]);
    return { defaults, catalog };
  })();
  chatConfigurationPromise = request;
  const clear = () => {
    if (chatConfigurationPromise === request) chatConfigurationPromise = null;
  };
  request.then(clear, clear);
  return request;
}

function chatStopStream() {
  stopSessionWatch();
  if (chatSource) chatSource.close();
  chatSource = null;
}

function chatStopReads() {
  chatReadController?.abort();
  chatReadController = null;
  chatRenderGeneration += 1;
}

function chatStopHistoryPoll() {
  if (chatHistoryPollTimer) clearInterval(chatHistoryPollTimer);
  chatHistoryPollTimer = null;
}

function chatStopReview() {
  if (chatReviewCleanup) chatReviewCleanup();
  chatReviewCleanup = null;
  document.body.classList.remove("chat-diff-view");
}

function chatHash(shortname, conversationId = "") {
  return `interface/${encodeURIComponent(shortname)}`
    + (conversationId ? `/${encodeURIComponent(conversationId)}` : "");
}

// A bare SHELL_BUSY leaves the operator hunting for the pid by hand. When the
// API names the chat holding the shell, the toast links straight to it.
function chatBusyToast(error, shortname) {
  const held = error.details || {};
  if (error.code !== "SHELL_BUSY" || !held.conversation_id) {
    toast(`${error.code ? `${error.code}: ` : ""}${error.message}`);
    return;
  }
  const open = el("button", {
    className: "chat-busy-open",
    type: "button",
    textContent: "open that chat",
  });
  open.onclick = () => {
    location.hash = chatHash(shortname, held.conversation_id);
  };
  toast(el("span", {},
    `${error.code}: ${held.conversation_id} (pid ${held.pid}) still holds this shell — `,
    open));
}

// A CLI session holding the shell is not a dead end either: warn with exactly
// what holds it, and when the operator confirms nothing is running there, kill
// those holders (by pid + start ticks) and retry the action once.
function chatShellReleaseWarning(error, holders) {
  const lines = holders.map((holder) => {
    const kind = holder.orphaned ? `orphaned — ${holder.orphaned}`
      : holder.claimed ? "headless worker"
      : "live — someone may be using it right now";
    return `  pid ${holder.pid} (${kind})`;
  });
  return `${error.message}\n\n${lines.join("\n")}\n\n`
    + "Killing ends that session and any work it is running. Continue only if "
    + "nothing is running there.\n\nKill it and continue?";
}

async function chatWithShellRelease(action) {
  try {
    return await action();
  } catch (error) {
    const held = error.details || {};
    const holders = held.holders || [];
    if (error.code !== "SHELL_BUSY" || held.conversation_id || !holders.length)
      throw error;
    if (!confirm(chatShellReleaseWarning(error, holders))) throw error;
    await chatApi("/conversations/shell-release", "POST", {
      shell_id: held.shell_id,
      holders: holders.map(({ pid, start_ticks }) => ({ pid, start_ticks })),
    });
    return action();
  }
}

function chatModeHash(shortname, conversationId, mode = "chat") {
  return chatHash(shortname, conversationId)
    + (mode === "diff" ? "/diff" : "");
}

function chatModelLabel(conversation) {
  const route = conversation.route || {};
  if (route.control_state === "harness-default") return "harness default";
  const model = route.model || "harness default";
  return route.effort ? `${model} · ${route.effort}` : model;
}

function chatHarnessUnavailableReason(status) {
  if (!status) return null;
  if (!status.surfaces?.browser)
    return status.unavailable_reason || "HARNESS_CONVERSATION_UNSUPPORTED";
  if (!status.installed || !status.enabled || !status.healthy)
    return status.unavailable_reason || "HARNESS_UNAVAILABLE";
  return null;
}

function chatOpenHarnessUnavailableReason(_conversation, status) {
  if (!status) return "HARNESS_UNAVAILABLE";
  return chatHarnessUnavailableReason(status);
}

function chatStartedLabel(conversation) {
  if (!conversation.created_at) return "Start time unavailable";
  const raw = String(conversation.created_at);
  const timestamp = /(?:Z|[+-]\d\d:\d\d)$/.test(raw) ? raw : `${raw}Z`;
  const started = new Date(timestamp);
  if (Number.isNaN(started.getTime())) return raw;
  return new Intl.DateTimeFormat(undefined, {
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  }).format(started);
}

function chatMessageTimeLabel(createdAt) {
  if (!createdAt) return "";
  const raw = String(createdAt);
  const normalized = raw.replace(" ", "T");
  const timestamp = /(?:Z|[+-]\d\d:\d\d)$/.test(normalized)
    ? normalized
    : `${normalized}Z`;
  const created = new Date(timestamp);
  if (Number.isNaN(created.getTime())) return "";
  return new Intl.DateTimeFormat(undefined, {
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).format(created);
}

function chatShellLabel(conversation) {
  const shell = conversation?.shell || {};
  return [shell.display_name, shell.shortname].filter(Boolean).join(" | ") || "Shell";
}

// Hover or focus swaps 📩 for a red ✕; the click opens the drain confirm.
// Its own button beside the row's, so it never opens the shell's chat.
function chatUnreadBadge(shell, onDrained) {
  const count = Number(shell.unread_message_count) || 0;
  if (count < 1) return null;
  const label = `${count} unread ${count === 1 ? "message" : "messages"}`;
  const badge = el("button", {
    className: "chat-shell-mail",
    type: "button",
    title: `${label} — click to mark all read`,
    ariaLabel: `${label} — mark all read`,
  }, el("span", { className: "mail-idle", ariaHidden: "true" }, "📩"),
    el("span", { className: "mail-drain", ariaHidden: "true" }, "✕"));
  badge.onclick = () => chatConfirmDrain(
    shell, count, onDrained, badge.closest(".chat-shell-row"));
  return badge;
}

// Slide-out confirm: tucked under the shell's rail row, sliding in from the
// left and overlapping into the history column; flips above the row when the
// row sits too low. Enter confirms, Esc or a backdrop click cancels (the
// global Esc handler closes overlays).
function chatConfirmDrain(shell, count, onDrained, row) {
  const priorFocus = document.activeElement;
  const overlay = el("div", { className: "modal-overlay slide-confirm-overlay" });
  const noun = count === 1 ? "message" : "messages";
  const cancel = el("button", { className: "act", type: "button" }, "Cancel");
  const confirm = el("button", { className: "act primary danger", type: "button" }, "Mark read");
  const titleId = `modal-title-${++modalSequence}`;
  const panel = el("div", { className: "slide-confirm" },
    el("div", { className: "modal-title", id: titleId },
      `Drain ${shell.shortname || shell.display_name}'s inbox?`),
    el("p", { className: "slide-confirm-body" },
      `Mark ${count} unread ${noun} read. They stay in history; the shell will not see them in its check.`),
    el("div", { className: "slide-confirm-actions" }, cancel, confirm));
  panel.setAttribute("role", "alertdialog");
  panel.setAttribute("aria-modal", "true");
  panel.setAttribute("aria-labelledby", titleId);
  let closed = false;
  const close = () => {
    if (closed) return;
    closed = true;
    overlay.remove();
    if (priorFocus?.isConnected) priorFocus.focus();
  };
  overlay.closeModal = close;
  overlay.onmousedown = (e) => { if (e.target === overlay) close(); };
  cancel.onclick = close;
  confirm.onclick = async () => {
    confirm.disabled = cancel.disabled = true;
    try {
      const r = await api(`/shells/${shell.shell_id}/inbox/drain`, "POST",
        { through_message_id: shell.max_unread_message_id });
      toast(`${shell.shortname || shell.display_name}: ${r.drained} marked read`);
      close();
      onDrained?.(r);
    } catch (e) {
      toast("drain failed: " + e.message);
      confirm.disabled = cancel.disabled = false;
    }
  };
  panel.onkeydown = (e) => {
    if (e.key === "Enter" && e.target !== cancel) { e.preventDefault(); confirm.click(); }
  };
  overlay.append(panel);
  document.body.append(overlay);
  const at = row.getBoundingClientRect();
  const height = panel.getBoundingClientRect().height;
  const below = at.bottom + 6;
  panel.style.left = `${at.left}px`;
  panel.style.top = `${below + height > innerHeight - 8 ? at.top - height - 6 : below}px`;
  confirm.focus();
}

function chatWakePendingIndicator(shell, now = Date.now()) {
  const raw = String(shell.pending_wake_available_at || "");
  if (!raw) return null;
  const timestamp = /(?:Z|[+-]\d\d:\d\d)$/.test(raw)
    ? raw
    : `${raw.replace(" ", "T")}Z`;
  const available = new Date(timestamp);
  const seconds = Math.ceil((available.getTime() - now) / 1000);
  if (!Number.isFinite(seconds) || seconds < 1) return null;
  const label = `wake message pending — delivering in ~${seconds}s`;
  return el("span", {
    className: "chat-shell-wake",
    title: label,
    ariaLabel: label,
  }, "◷");
}

function chatSprintBadge(shell) {
  const sprint = shell.sprint;
  if (!sprint) return null;
  const badge = el("button", {
    className: "chat-sprint-badge",
    type: "button",
    title: `Sprint ${sprint.sprint_id} · ${sprint.role} · ${sprint.disposition}`,
    ariaLabel: `Enter Sprint ${sprint.sprint_id} ${sprint.role} conversation`,
  }, `Sprint ${sprint.sprint_id}`);
  badge.onclick = () => {
    location.hash = chatHash(shell.shortname, sprint.current_conversation_id);
  };
  return badge;
}

function chatPaintShellStatus(status, ...items) {
  const visible = items.filter(Boolean);
  status.replaceChildren();
  visible.forEach((item, index) => {
    if (index) status.append(el("span", {
      className: "chat-shell-status-separator",
      ariaHidden: "true",
    }, "|"));
    status.append(item);
  });
  status.hidden = visible.length === 0;
}

function chatPaintShellIndicators(target, shell) {
  const mail = chatUnreadBadge(shell, (left) => chatPaintShellIndicators(
    target, { ...shell, ...left }));
  const badge = chatSprintBadge(shell);
  const wake = chatWakePendingIndicator(shell);
  target.row.classList.toggle("has-assignment", Boolean(badge));
  target.row.classList.toggle("has-mail", Boolean(mail));
  target.row.classList.toggle("has-wake", Boolean(wake));
  chatPaintShellStatus(target.status, mail, badge, wake);
}

function chatHeaderLabel(conversation) {
  return [
    conversation.shell?.shortname,
    chatModelLabel(conversation),
    conversation.route?.harness,
  ].filter(Boolean).join(" | ");
}

// Admin shells stay on the rail but never chat here: they maintain main at
// the repo root, whose single un-attributable session slot would make browser
// turns refuse whenever anyone works anywhere in the repo. The notice hands
// the operator the exact terminal commands instead.
function chatAdminCliOnly(shell) {
  return (shell?.flavor || "") === "admin";
}

function chatAdminCliOnlyNotice(shell, repoRoot) {
  return el("div", { className: "chat-empty chat-admin-cli-only" },
    el("b", {}, "Admin is CLI-only."),
    el("div", {},
      `${shell.display_name} maintains main directly at the repo root, `
      + "so browser chats are disabled for it. Open a terminal and run:"),
    el("pre", { className: "chat-admin-commands" },
      `cd ${repoRoot || "<repo root>"}\nsubfloor enter ${shell.shortname}`));
}

function chatWorkingDots() {
  return el("span", { className: "chat-working-dots", ariaHidden: "true" },
    el("span", {}, "."),
    el("span", {}, "."),
    el("span", {}, "."));
}

// `process` is the conversation projection's process block. A lingering child
// outlived the turn the transcript already shows as finished — typically a
// harness still running its own background tasks. That is work, not a fault:
// the pill says so and animates like a turn; the pid stays in its tooltip.
function chatStatePill(state, process) {
  const lingering = Boolean(process?.lingering);
  const label = lingering
    ? "working in background"
    : ({
      queued: "queued", running: "working", waiting: "waiting",
      error: "failed", idle: "idle", closed: "closed",
    }[state] || state);
  const pill = el("span", {
    className: `chat-state state-${state || "idle"}${lingering ? " lingering" : ""}`,
    title: lingering
      ? `pid ${process.pid} — new messages wait until it finishes; Stop ends it`
      : "",
  });
  if (state !== "running" && !lingering) {
    pill.textContent = label;
    return pill;
  }
  pill.append(label, chatWorkingDots());
  return pill;
}

function chatWorkingIndicator() {
  const indicator = el("div", {
    className: "chat-working-indicator",
    role: "status",
    ariaLabel: "Working",
  });
  indicator.append("<Working>", chatWorkingDots());
  return indicator;
}

// Live subagents and jobs of the open shell, as the rail's Jobs and Sub Agents
// drawers last listed them. Between turns they are what the shell waits on.
let chatRunWaits = { agents: 0, jobs: 0 };

function chatWaitingLabel({ agents, jobs }) {
  const part = (count, noun) =>
    count ? `${count > 1 ? `${count} ` : ""}${noun}${count > 1 ? "s" : ""}` : "";
  const parts = [part(agents, "agent"), part(jobs, "job")].filter(Boolean);
  return parts.length ? `Waiting on ${parts.join(" and ")}` : "";
}

// The transcript's tail line: the animated <Working> while a turn runs; a
// still grey "Waiting on …" between turns while the shell's subagents or jobs
// are live, so an idle chat that will be woken does not read as stalled.
function chatPaintTranscriptTail(transcript) {
  const state = transcript.dataset.conversationState || "idle";
  const label = state === "running" || state === "closed"
    ? "" : chatWaitingLabel(chatRunWaits);
  let working = transcript.querySelector(".chat-working-indicator");
  if (state === "running" && !working)
    transcript.append(chatWorkingIndicator());
  else if (state !== "running" && working)
    working.remove();
  let waiting = transcript.querySelector(".chat-waiting-indicator");
  if (!label) {
    waiting?.remove();
    return;
  }
  if (!waiting) {
    waiting = el("div", {
      className: "chat-waiting-indicator",
      role: "status",
      title: "No turn is running. The live runs are in the rail's Jobs and Sub Agents drawers.",
    });
    transcript.append(waiting);
  }
  waiting.textContent = label;
}

const CHAT_SHELL_STATE_CLASSES = [
  "active-chat", "state-idle", "state-queued", "state-running",
  "state-waiting", "state-error",
];

function chatPaintShellState(button, state) {
  button.classList.remove(...CHAT_SHELL_STATE_CLASSES);
  if (!["idle", "queued", "running", "waiting", "error"].includes(state)) return;
  button.classList.add("active-chat", `state-${state}`);
}

function chatPaintStar(button, starred) {
  button.textContent = starred ? "★" : "☆";
  button.classList.toggle("starred", starred);
  button.title = starred ? "Unstar chat" : "Star chat";
  button.setAttribute("aria-label", button.title);
  button.setAttribute("aria-pressed", String(starred));
}

function chatPaintHistoryItem(item, conversation) {
  item.conversation = conversation;
  item.started.textContent = chatStartedLabel(conversation);
  item.model.textContent = chatModelLabel(conversation);
  item.name.textContent = chatConversationName(conversation);
  item.open.title = [item.name.textContent, item.started.textContent, item.model.textContent].join(" | ");
  const next = chatStatePill(conversation.state || "idle", conversation.process);
  if (item.state.className !== next.className) {
    item.state.replaceWith(next);
    item.state = next;
  }
  item.open.setAttribute("aria-label", `${item.open.title} | ${item.state.textContent}`);
  chatPaintStar(item.star, Boolean(conversation.starred));
}

function chatQueuedCount(messages) {
  return messages.filter(
    (message) => message.message_kind !== "control"
      && ["accepted", "queued"].includes(message.state)
  ).length;
}

function chatConversationName(conversation) {
  return conversation.title || "Untitled chat";
}

async function chatCloseForSwitch(conversation) {
  if (!conversation) return true;
  if (conversation.scope === "sprint") return true;
  try {
    const latest = await chatApi(
      `/conversations/${conversation.conversation_id}`,
    );
    if (latest.state === "closed") return true;
    if (!["idle", "waiting", "error"].includes(latest.state)) {
      toast("Finish the current turn and queued messages before switching chats.");
      return false;
    }
    const closed = await chatApi(
      `/conversations/${conversation.conversation_id}`,
      "PATCH",
      { version: latest.version, state: "closed" },
    );
    Object.assign(conversation, closed);
    return true;
  } catch (error) {
    toast(`${error.code}: ${error.message}`);
    return false;
  }
}

// Feature #95 — the context meter and the compaction marker. Every figure
// here is one the harness reported. A size or a window that was not
// reported is null and renders as nothing: no figure is ever guessed.
// Every percentage is of the chat's auto-compact window (decision #451), not
// of the model's full window: 100% is where the harness compacts. A chat
// with no auto-compact window gets no percentage.
// A reply's label: "84k · 70%" with a compact window, "84k tok" without one.
function chatContextTokenLabel(value, windowTokens = null) {
  const size = chatTokenCount(value);
  if (size === null) return "";
  const percent = chatContextPercent(size, windowTokens);
  return percent
    ? `${chatShortTokens(size)} · ${percent}`
    : `${chatShortTokens(size)} tok`;
}

function chatTokenCount(value) {
  return Number.isSafeInteger(value) && value >= 0 ? value : null;
}

function chatShortTokens(value) {
  return value >= 1000 ? `${Math.round(value / 1000)}k` : String(value);
}

// The share of the window in use, or "" when the window is unknown. Not
// capped: a context past the compact window reads above 100%, which says
// the harness has not compacted at the size the engine asked for.
function chatContextPercent(value, windowTokens) {
  const size = chatTokenCount(value);
  const total = chatTokenCount(windowTokens);
  if (size === null || !total) return "";
  return `${Math.round((size / total) * 100)}%`;
}

// `measured` is true only for a figure an adapter reported as the input side
// of one model request. Any other figure (a reply recorded before that
// existed, or a harness that reports a turn total) is a token count of
// another meaning: it gets no percentage and its tooltip says what it is.
function chatContextTokenTitle(value, windowTokens = null, measured = false) {
  const size = chatTokenCount(value);
  if (size === null) return "";
  if (!measured)
    return `${fmt(size)} tokens reported for this reply; `
      + "not a measured context size";
  const total = chatTokenCount(windowTokens);
  return total
    ? `${fmt(size)} tokens in context on this reply's last model request, `
      + `${chatContextPercent(size, total)} of the ${fmt(total)}-token `
      + "auto-compact window"
    : `${fmt(size)} tokens in context on this reply's last model request; `
      + "no auto-compact window applies to this chat";
}

// The window the percentages are of: the auto-compact window the engine
// applies to this chat, or null when it applies none (Kimi, OpenCode, a
// setting of off, or a model whose window is smaller than the setting).
function chatContextBasis(context) {
  return chatTokenCount(context?.compact_window) || null;
}

function chatUpdateContextTokens(
  node, value, windowTokens = null, measured = false,
) {
  if (!measured) windowTokens = null;
  const text = chatContextTokenLabel(value, windowTokens);
  let label = node.querySelector(".chat-context-tokens");
  if (!text) {
    if (label) label.remove();
    return;
  }
  if (!label) {
    label = el("div", { className: "chat-context-tokens" });
    node.append(label);
  }
  label.textContent = text;
  label.title = chatContextTokenTitle(value, windowTokens, measured);
}

// When the harness compacts against the window. Claude's figure is the
// window it compacts within, so it fires somewhat below 100%.
function chatCompactWindowNote(context, harness) {
  if (!chatContextBasis(context)) return "";
  return harness === "claude"
    ? "Claude compacts within this window, so it fires somewhat below 100%."
    : "The harness compacts when the context reaches 100%.";
}

// The chat-level meter beside the composer: the latest size, and its share
// of the chat's auto-compact window when the engine applies one.
function chatContextMeterText(context) {
  const size = chatTokenCount(context?.context_tokens);
  if (size === null) return "";
  const basis = chatContextBasis(context);
  const percent = chatContextPercent(size, basis);
  return percent
    ? `Context ${chatShortTokens(size)} · ${percent} of ${chatShortTokens(basis)} compact window`
    : `Context ${chatShortTokens(size)}`;
}

function chatPaintContextMeter(node, context, harness = null) {
  const text = chatContextMeterText(context);
  node.hidden = !text;
  node.textContent = text;
  const size = chatTokenCount(context?.context_tokens);
  const basis = chatContextBasis(context);
  const model = chatTokenCount(context?.context_window);
  const parts = [];
  if (text && basis) {
    parts.push(`${fmt(size)} tokens in context on the latest model request, `
      + `${chatContextPercent(size, basis)} of the ${fmt(basis)}-token `
      + "auto-compact window the engine applies to this chat.");
    parts.push(chatCompactWindowNote(context, harness));
    if (size > basis)
      parts.push("Above 100%: the context is past the window and has not "
        + "been compacted yet.");
  } else if (text) {
    parts.push(`${fmt(size)} tokens in context on the latest model request. `
      + "No auto-compact window applies to this chat, so no percentage is shown.");
  }
  if (text && model) parts.push(`The model's full window is ${fmt(model)} tokens.`);
  node.title = parts.join(" ");
  const share = basis ? size / basis : 0;
  node.classList.toggle("chat-context-high", share >= 0.8);
}

// The marker's wording, shared by the live event and the loaded transcript:
// "Context compacted · 123k → 28k · automatic". A figure the harness did not
// state is left out, and an unknown trigger is not named.
// Claude's figure after is the summary alone: the next request also carries
// the system prompt and tools and is several times larger, so its marker
// says "summary". The stored event is the same for every harness.
// A figure after that is not lower than the figure before is not shown as a
// reduction: "Context compacted · 21k, nothing to drop · manual".
// The opening names why the chat compacted (spec #275): the button
// ("compacted"), the trigger, an idle chat, or the harness on its own. A
// marker recorded before causes existed keeps "automatic" / "manual".
const CHAT_COMPACTION_HARNESS_NAMES = {
  claude: "Claude", codex: "Codex", kimi: "Kimi", opencode: "OpenCode",
};
const CHAT_COMPACTION_CAUSES = ["operator", "threshold", "idle", "harness"];

function chatCompactionCausePhrase(cause, harness) {
  if (cause === "threshold") return "Context compacted at the trigger";
  if (cause === "idle") return "Context compacted while idle";
  if (cause === "harness")
    return `Context compacted by ${
      CHAT_COMPACTION_HARNESS_NAMES[harness] || harness || "the harness"}`;
  return "Context compacted";
}

function chatCompactionLabel(payload, harness = null) {
  const before = chatTokenCount(payload?.tokens_before);
  const after = chatTokenCount(payload?.tokens_after);
  const summary = harness === "claude" ? " summary" : "";
  const cause = CHAT_COMPACTION_CAUSES.includes(payload?.cause)
    ? payload.cause : null;
  const parts = [chatCompactionCausePhrase(cause, harness)];
  if (before !== null && after !== null && after >= before)
    parts.push(`${chatShortTokens(before)}, nothing to drop`);
  else if (before !== null && after !== null)
    parts.push(
      `${chatShortTokens(before)} → ${chatShortTokens(after)}${summary}`);
  else if (before !== null) parts.push(`from ${chatShortTokens(before)}`);
  else if (after !== null)
    parts.push(summary
      ? `${chatShortTokens(after)} summary` : `now ${chatShortTokens(after)}`);
  if (cause === null) {
    if (payload?.trigger === "auto") parts.push("automatic");
    else if (payload?.trigger === "manual") parts.push("manual");
  } else if (cause === "threshold") {
    const trigger = chatTokenCount(payload?.trigger_tokens);
    if (trigger !== null && after !== null && after >= trigger)
      parts.push("still at or above the trigger");
  }
  return parts.join(" · ");
}

function chatCompactionMarkerTitle(harness = null) {
  const base = "The harness compacted this chat's context here. "
    + "The figures are the ones it reported.";
  return harness === "claude"
    ? `${base} For Claude the figure after is the summary alone; `
      + "the next request is larger."
    : base;
}

function chatRegroundLabel() {
  return "Re-ground line added to this message (context was compacted)";
}

// The manual compact button (spec #272). Every press ends in exactly one of
// three lines in the chat: the marker above, this error, or this notice.
function chatCompactionFailedLabel(payload) {
  if (payload?.outcome === "cancelled")
    return "Compaction stopped — the context was not compacted";
  const raw = payload?.detail || payload?.error;
  const reason = raw ? String(raw).split(/\s+/).filter(Boolean).join(" ") : "";
  return reason
    ? `Compaction failed — ${reason}`
    : "Compaction failed — the context was not compacted";
}

function chatCompactionNotReportedLabel() {
  return "Compaction not reported — the harness finished without reporting "
    + "a compaction";
}

const CHAT_COMPACT_TOOLTIP = "Compact this chat's context now. "
  + "The harness reads the whole context once to summarise it, "
  + "which costs one model request.";

// What the button shows. `compaction` is the server's reading (supported
// harness, a stored session to compact, a request already in flight); the
// chat's live state is laid over it. Hidden for a harness with no manual
// trigger and for a chat with no session; greyed out and inert during a
// turn and while a requested compaction is still running.
function chatCompactButtonState(conversation, requesting = false) {
  const controls = conversation?.compaction || {};
  const closed = conversation?.state === "closed";
  const visible = Boolean(controls.supported && controls.available) && !closed;
  const pending = Boolean(controls.pending) || Boolean(requesting);
  const working = ["queued", "running", "waiting"].includes(conversation?.state)
    || conversation?.active_run_id != null;
  const closing = Boolean(conversation?.close_requested_at);
  const disabled = !visible || pending || working || closing;
  return {
    visible,
    disabled,
    pending,
    label: pending ? "Compacting…" : "Compact",
    title: !visible ? ""
      : pending ? "A compaction is in progress."
      : working ? "Available when the current turn has finished."
      : closing ? "This chat is closing."
      : CHAT_COMPACT_TOOLTIP,
  };
}

// The cold-return notice (spec #272): a large chat that has sat idle long
// enough to lose its provider cache re-reads its whole context, uncached, on
// the next message. Both thresholds are engine settings the server reports.
const CHAT_COLD_RETURN_TOKENS = 60000;
const CHAT_COLD_RETURN_IDLE_MINUTES = 60;

// Engine timestamps are UTC, written without an offset.
function chatEngineTime(value) {
  if (typeof value !== "string" || !value.trim()) return null;
  const text = value.trim().replace(" ", "T");
  const stamp = Date.parse(/(Z|[+-]\d\d:?\d\d)$/.test(text) ? text : `${text}Z`);
  return Number.isFinite(stamp) ? stamp : null;
}

// The server's cold-return reading, with how far this page's clock is from
// the server's. The rule is then always read on the server's clock, so a
// browser whose clock is wrong does not move it.
function chatColdReturnClock(coldReturn, nowMs, previous = null) {
  if (!coldReturn) return previous;
  const serverNow = chatEngineTime(coldReturn.server_time);
  return {
    ...coldReturn,
    clock_offset_ms: serverNow === null
      ? (previous?.clock_offset_ms ?? 0) : nowMs - serverNow,
  };
}

// A chat the operator can come back to and send into: an idle one, or a
// closed one that a message reopens onto its stored session (opening another
// chat on the shell closes this one, so that is the usual way back).
function chatColdReturnable(conversation) {
  const state = conversation?.state;
  return ["idle", "error"].includes(state)
    || (state === "closed" && conversation?.scope === "normal");
}

// True when the chat is at or above the token setting and its last model
// activity is more than the minute setting ago, on the server's clock.
// Never during a turn or a pending compaction, never for a closing chat,
// and never for a managed participant. A closed chat with no session has no
// recorded context size, so it is never due.
function chatColdReturnDue(conversation, nowMs) {
  const limits = conversation?.cold_return || {};
  const tokens = chatTokenCount(limits.threshold_tokens)
    || CHAT_COLD_RETURN_TOKENS;
  const minutes = chatTokenCount(limits.threshold_minutes)
    || CHAT_COLD_RETURN_IDLE_MINUTES;
  if (!chatColdReturnable(conversation)) return false;
  if (conversation?.active_run_id != null) return false;
  if (conversation?.close_requested_at) return false;
  if (conversation?.sprint_managed) return false;
  if (conversation?.compaction?.pending) return false;
  const size = chatTokenCount(conversation?.context?.context_tokens);
  const last = chatEngineTime(limits.last_model_activity_at);
  if (size === null || last === null || !Number.isFinite(nowMs)) return false;
  if (size < tokens) return false;
  const offset = Number.isFinite(limits.clock_offset_ms)
    ? limits.clock_offset_ms : 0;
  return nowMs - offset - last > minutes * 60000;
}

// The server's button state, keeping the last compact request's id when the
// new reading no longer names one: a late event of that request's run is
// then still recognised as its own, not shown as a failed turn.
function chatKeepCompactionRequest(next, previous) {
  if (!next) return previous;
  const requestId = previous?.message_id ?? null;
  return next.message_id == null && requestId != null
    ? { ...next, message_id: requestId } : { ...next };
}

function chatColdReturnText(conversation) {
  const size = chatTokenCount(conversation?.context?.context_tokens);
  const about = size === null ? "its whole context"
    : `about ${chatShortTokens(size)} tokens`;
  return "This chat is large and its cache has likely expired, "
    + `so the next message re-reads ${about} at full price.`;
}

// What a live usage or compaction event does to the chat's meter. Returns
// true when the window changed, so every reply's percentage is repainted.
function chatApplyContextEvent(context, event) {
  const payload = event.payload || {};
  if (event.event_type === "context.compacted") {
    // A compaction that states no size after leaves the size unknown until
    // the next request: the larger figure from before it is no longer true.
    context.context_tokens = chatTokenCount(payload.tokens_after);
    context.measured_at = event.created_at || null;
    return false;
  }
  if (event.event_type !== "usage") return false;
  const size = chatTokenCount(payload.context_tokens);
  if (payload.scope === "request" && size !== null) {
    context.context_tokens = size;
    context.measured_at = event.created_at || null;
  }
  const total = chatTokenCount(payload.context_window);
  if (!total || total === context.context_window) return false;
  context.context_window = total;
  // A model window below the setting keeps the harness default.
  if (chatTokenCount(context.compact_window) > total) context.compact_window = null;
  return true;
}

function chatCollapseOtherReasoning(disclosure) {
  if (!disclosure.open) return;
  for (const other of document.querySelectorAll(
    ".chat-reasoning-disclosure[open]",
  )) {
    if (other !== disclosure) other.open = false;
  }
}

function chatLocalFileTarget(anchor) {
  const href = anchor.getAttribute("href") || "";
  // The engine's own pages and routes are links, not sources: a path with no
  // directory (`/`, `/index.html`) or under `/api/`, `/_sc/`, `/vendor/`.
  if (!/^\/[^/]+\/./.test(href) || /[?#]/.test(href) || ENGINE_PATH.test(href))
    return null;
  let decoded;
  try { decoded = decodeURIComponent(href); } catch { return null; }
  const cited = decoded.match(/^(.*?):([1-9]\d*)(?::([1-9]\d*))?$/);
  const path = cited ? cited[1] : decoded;
  return {
    path,
    line: cited ? Number(cited[2]) : null,
    column: cited?.[3] ? Number(cited[3]) : null,
  };
}

// A path a shell wrote in chat → `{ href, source }` for its link, or null.
// `kind` is where the path was found, strictest last:
// - "link": a Markdown destination the shell chose to link. Any file name.
// - "code": the whole of an inline code span. Absolute, `file://` or `./`
//   paths to any file; `dir/…` relative paths only to served pages and media.
// - "text": bare prose. Absolute or `file://` paths to any file; relative
//   paths only to served pages and media.
// Literal spaces outside a link need a served suffix (or, in code, a
// `:line` citation with spaces only in its directories) and an absolute,
// `./` or `shared/` start; `%20` is
// unambiguous anywhere. A path must name a file in a directory
// (`/repo/app.py`, not `/2` or `/usr/bin`); `..` and engine routes are refused.
// Absolute: served pages and media → `/api/local-file/…`; code, Markdown and
// `path:line[:column]` citations → the source viewer.
// Relative: the browser never knows the chat's worktree. A page or media link
// goes to `/api/conversations/{id}/file/<path>`, which the server serves from
// the worktree of the conversation it authorizes, at click time, so a page's
// own relative assets get the same check; code and Markdown open the source
// viewer with `relative`. The engine's own relative routes (`signin.html`,
// `vendor/…`, `api/…`) are not project files and are left alone.
const CHAT_PATH_CITATION = /:([1-9]\d*)(?::([1-9]\d*))?$/;
const CHAT_PATH_FILENAME = /\/?[^/]*[^/.]\.[A-Za-z0-9]{1,12}$/;
const CHAT_DOMAIN_LIKE = /^[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,24}$/i;
// Where a path written with literal spaces may start outside a link: an
// absolute path, `./…`, or the `shared/` handoff folder. Anything else with
// spaces reads as prose (`and/or 24/7 x.html`).
const CHAT_SPACED_PATH_START = /^(?:\/|\.\/|shared\/)/;
// The engine's static pages and route prefixes (`_STATIC`, `/vendor/`,
// `/api/`, `/_sc/` in api/server.py): a relative link to one is the GUI's.
const CHAT_ENGINE_FILES = new Set([
  "index.html", "app.js", "theme.js", "style.css",
  "signin.html", "signin.js", "signin.css",
]);
function chatEngineRelative(relative) {
  const first = relative.split(/[/?#]/, 1)[0];
  return /^(?:api|_sc|vendor)$/.test(first)
    || (!relative.includes("/") && CHAT_ENGINE_FILES.has(first));
}
function chatPathHref(raw, conversationId, kind) {
  let text = String(raw ?? "").trim();
  if (!text || text.length > 1024 || /[\n\r\t<>"`|\\]/.test(text)) return null;
  const isFileUrl = /^file:\/\//i.test(text);
  if (isFileUrl) text = text.replace(/^file:\/\/(localhost)?/i, "");
  else if (/^[a-z][a-z0-9+.-]*:/i.test(text)) return null;
  const spaced = /\s/.test(text);  // as written: `%20` is not ambiguous
  try { text = decodeURIComponent(text); } catch { /* keep it as written */ }
  const cited = text.match(CHAT_PATH_CITATION);
  const path = cited ? text.slice(0, cited.index) : text;
  if (!CHAT_PATH_FILENAME.test(path) || /\/\.{1,2}(\/|$)|^\.\.?\/\.\.?(\/|$)/.test(path)) return null;
  const served = !cited && LOCAL_FILE_SUFFIX.test(path);
  // A spaced citation in code may have spaces in its directories only
  // (`/repo/my dir/app.py:2`), not in a command (`/usr/bin/env x run.py:2`).
  const spacedCitation = kind === "code" && cited && !/\s/.test(path.split("/").pop());
  if (kind !== "link" && spaced
    && (!(served || spacedCitation) || !CHAT_SPACED_PATH_START.test(path)
      || /\s[/-]|\s\s/.test(path)))
    return null;
  const line = cited ? Number(cited[1]) : null;
  const column = cited?.[2] ? Number(cited[2]) : null;
  if (path.startsWith("/")) {
    if (path.startsWith("//") || !/^\/[^/]+\/./.test(path) || ENGINE_PATH.test(path))
      return null;
    const href = path.split("/").map(encodeURIComponent).join("/");
    if (served) return { href: localFileHref(href), source: null };
    return { href: href + (cited ? cited[0] : ""), source: { path, line, column } };
  }
  if (isFileUrl || !/^cv_[0-9a-f]{32}$/.test(conversationId || "")) return null;
  const explicit = path.startsWith("./");
  const relative = explicit ? path.slice(2) : path;
  const parts = relative.split("/");
  if (parts.some((part) => !part || part === "." || part === "..")) return null;
  if (chatEngineRelative(relative)) return null;
  if (kind !== "link" && !served && !(kind === "code" && explicit)) return null;
  if (kind !== "link" && !explicit && parts.length < 2) return null;
  if (!explicit && parts.length > 1 && CHAT_DOMAIN_LIKE.test(parts[0])) return null;
  const base = `/api/conversations/${conversationId}`;
  if (served) return { href: `${base}/file/${parts.map(encodeURIComponent).join("/")}`, source: null };
  return {
    href: `${base}/source?relative=${encodeURIComponent(relative)}`,
    source: { relative, line, column },
  };
}

function chatPathAnchor(link) {
  const anchor = document.createElement("a");
  anchor.setAttribute("href", link.href);
  anchor.setAttribute("target", "_blank");
  anchor.setAttribute("rel", "noopener noreferrer");
  if (link.source) anchor.chatSource = link.source;
  return anchor;
}

// One bare path in prose, from a candidate start: the longest run without
// spaces, cut at an unbalanced `)` or at a `,`/`;` that starts another path
// after a file name (`(/r/a.html),/r/b.png` and `shared/a.html;shared/b.png`
// are two; `shared/a,b.html` is one), less trailing punctuation; failing that,
// from an absolute, `./` or `shared/` start, the shortest spaced run ending
// in a served suffix — so `…/Today and the Agent/Today and the Agent.html`
// links whole while `/r/a.html and b.html` stops at `a.html`.
const CHAT_PATH_TRAIL = /[.,;:!?'"’”)\]}*_]/;
// A relative path's first directory, which may be percent-escaped
// (`Review%20Notes/b.png`), as a bare start and after a `,`/`;` split.
const CHAT_RELATIVE_DIR_START = /^(?:[\w.-]|%[0-9A-Fa-f]{2})+\/[^/]/;
let chatSpacedPath = null;  // built on first use, from LOCAL_FILE_SUFFIX
function chatSpacedPathPattern() {
  chatSpacedPath ||= new RegExp(String.raw`^[^\s<>"'\`|]+?(?: [^\s/<>"'\`|-][^\s<>"'\`|]*?)*?\.(?:`
    + LOCAL_FILE_SUFFIX.source.slice(3, -2)
    + String.raw`)(?=$|[\s)\]},;:!?'"’”*_]|\.(?:$|\s))`, "i");
  return chatSpacedPath;
}
function chatPathRun(token) {
  let depth = 0;
  for (let i = 0; i < token.length; i += 1) {
    const char = token[i];
    if (char === "(") depth += 1;
    else if (char === ")" && --depth < 0) return token.slice(0, i);
    else if ((char === "," || char === ";")
      && (/^(?:file:\/\/|\.?\/)/i.test(token.slice(i + 1))
        || (CHAT_RELATIVE_DIR_START.test(token.slice(i + 1))
          && CHAT_PATH_FILENAME.test(token.slice(0, i)))))
      return token.slice(0, i);
  }
  return token;
}
function chatTrimPathTrail(token) {
  while (token && CHAT_PATH_TRAIL.test(token.slice(-1))) {
    if (token.endsWith(")")
      && (token.match(/\(/g) || []).length >= (token.match(/\)/g) || []).length)
      break;
    token = token.slice(0, -1);
  }
  return token;
}
function chatBarePathAt(text, start, conversationId) {
  const rest = text.slice(start, start + 1024);
  const token = chatTrimPathTrail(chatPathRun(rest.match(/^[^\s<>"'`|]+/)?.[0] || ""));
  let link = token && chatPathHref(token, conversationId, "text");
  if (link) return { length: token.length, link };
  const spaced = /^(?:file:\/\/|\/|\.\/|shared\/)/i.test(rest)
    && rest.match(chatSpacedPathPattern())?.[0];
  link = spaced && spaced !== token && chatPathHref(spaced, conversationId, "text");
  return link ? { length: spaced.length, link } : null;
}

const CHAT_BARE_PATH_START =
  /(?<![^\s(\[{"'“‘«,;])(?:file:\/\/(?:localhost)?\/|\.\/|\/(?!\/)|(?:[\w.-]|%[0-9A-Fa-f]{2})+\/(?!\/))/g;
const CHAT_NO_AUTOLINK = "a, pre, code, kbd, samp, script, style, textarea, button";

// Bare and `inline code` paths in a rendered chat message become links, as
// the operator guide promises. Runs on sanitized DOM: fenced blocks, existing
// anchors and code that is not wholly a path are left alone, no new markup is
// parsed, and no path is fetched until the operator clicks it.
function chatAutolinkPaths(content, conversationId) {
  for (const code of [...content.querySelectorAll("code")]) {
    if (code.closest("pre, a")) continue;
    const link = chatPathHref(code.textContent, conversationId, "code");
    if (!link) continue;
    const anchor = chatPathAnchor(link);
    code.replaceWith(anchor);
    anchor.append(code);
  }
  const walker = document.createTreeWalker(content, NodeFilter.SHOW_TEXT);
  const texts = [];
  while (walker.nextNode()) texts.push(walker.currentNode);
  for (const node of texts) {
    if (node.parentElement?.closest(CHAT_NO_AUTOLINK)) continue;
    const text = node.nodeValue;
    if (!text.includes("/")) continue;
    const fragment = document.createDocumentFragment();
    let from = 0;
    CHAT_BARE_PATH_START.lastIndex = 0;
    for (let match; (match = CHAT_BARE_PATH_START.exec(text));) {
      if (match.index < from) continue;
      const found = chatBarePathAt(text, match.index, conversationId);
      if (!found) continue;
      fragment.append(text.slice(from, match.index));
      const anchor = chatPathAnchor(found.link);
      anchor.textContent = text.slice(match.index, match.index + found.length);
      fragment.append(anchor);
      from = match.index + found.length;
      CHAT_BARE_PATH_START.lastIndex = from;
    }
    if (!from) continue;
    fragment.append(text.slice(from));
    node.replaceWith(fragment);
  }
}

// A Markdown link the shell wrote relative to its worktree (`shared/x.html`,
// `./docs/a.md`) would otherwise resolve against the GUI's own URL. A
// `#fragment` is kept for a page; a query means nothing to a file.
function chatResolveRelativeLink(anchor, conversationId) {
  const raw = anchor.getAttribute("href") || "";
  if (!raw || /^(?:[a-z][a-z0-9+.-]*:|[/#?])/i.test(raw)) return;
  const tailAt = raw.search(/[?#]/);
  const link = chatPathHref(tailAt < 0 ? raw : raw.slice(0, tailAt), conversationId, "link");
  if (!link) return;
  const fragment = raw.indexOf("#");
  const tail = fragment < 0 || link.source ? "" : raw.slice(fragment);
  anchor.setAttribute("href", link.href + tail);
  anchor.setAttribute("target", "_blank");
  anchor.setAttribute("rel", "noopener noreferrer");
  if (link.source) anchor.chatSource = link.source;
}

async function openChatSourceModal(conversation, target) {
  try {
    const base = `/conversations/${conversation.conversation_id}`;
    const source = await chatApi(target.relative
      ? `${base}/source?relative=${encodeURIComponent(target.relative)}`
      : `${base}/source?path=${encodeURIComponent(target.path)}`);
    const viewer = el("div", { className: "chat-source-viewer" });
    let selected = null;
    if (/\.(md|markdown)$/i.test(source.relative_path)) {
      viewer.classList.add("chat-source-markdown");
      viewer.append(mdBlock(source.content));
    } else {
      source.content.split("\n").forEach((text, index) => {
        const number = index + 1;
        const row = el("div", {
          className: "chat-source-line" + (number === target.line ? " selected" : ""),
        },
        el("span", { className: "chat-source-number" }, String(number)),
        el("code", { className: "chat-source-code" }, text));
        if (number === target.line) selected = row;
        viewer.append(row);
      });
    }
    const closeButton = el("button", {
      className: "act", type: "button", textContent: "Close",
    });
    const location = target.line
      ? `line ${target.line}${target.column ? `:${target.column}` : ""}`
      : `${fmt(source.bytes)} bytes`;
    const close = openModal({
      title: source.relative_path,
      headExtra: el("div", { className: "modal-count" }, location),
      bodyNode: viewer,
      footerEnd: closeButton,
      width: 1000,
      height: 750,
    });
    closeButton.onclick = close;
    if (selected) requestAnimationFrame(() => selected.scrollIntoView({ block: "center" }));
  } catch (error) {
    toast(`${error.code}: ${error.message}`);
  }
}

function chatWireLocalFileLinks(content, conversation) {
  if (typeof content.querySelectorAll !== "function") return;
  const conversationId = conversation?.conversation_id || "";
  chatAutolinkPaths(content, conversationId);
  for (const anchor of content.querySelectorAll("a[href]")) {
    chatResolveRelativeLink(anchor, conversationId);
    const target = anchor.chatSource || chatLocalFileTarget(anchor);
    if (!target) continue;
    anchor.classList.add("chat-local-file-link");
    anchor.title = "Open local file";
    anchor.onclick = (event) => {
      event.preventDefault();
      openChatSourceModal(conversation, target);
    };
  }
}

function chatBubble(
  kind, body, meta = "", conversation = null, createdAt = "", contextTokens = null,
  segment = "answer", contextMeasured = false,
) {
  const bubble = el("article", { className: `chat-bubble chat-${kind}` });
  const isReasoning = kind === "assistant" && segment === "reasoning";
  if (isReasoning)
    bubble.classList.add("chat-reasoning");
  const label = kind === "user" ? "You"
    : isReasoning ? "Reasoning"
    : kind === "assistant" ? chatShellLabel(conversation)
    : "Activity";
  const time = chatMessageTimeLabel(createdAt);
  const timeNode = () => el("time", {
    className: "chat-message-time",
    dateTime: String(createdAt),
  }, time);
  const content = kind === "activity"
    ? el("div", { className: "chat-activity-text" }, body)
    : mdBlock(body);
  if (kind !== "activity") chatWireLocalFileLinks(content, conversation);
  if (kind === "assistant") content.classList.add("chat-assistant-body");
  if (isReasoning) {
    const disclosure = el("details", { className: "chat-reasoning-disclosure" });
    const summary = el("summary", {}, "Reasoning");
    disclosure.ontoggle = () => chatCollapseOtherReasoning(disclosure);
    if (time) summary.append(timeNode());
    disclosure.append(summary, content);
    bubble.append(disclosure);
  } else {
    const header = el("div", { className: "chat-bubble-head" },
      el("div", { className: "chat-who" }, label));
    if (time) header.append(timeNode());
    bubble.append(header, content);
  }
  if (meta) bubble.append(el("div", { className: "chat-meta" }, meta));
  if (kind === "assistant") {
    const windowTokens = contextMeasured
      ? chatContextBasis(conversation?.context) : null;
    const tokenLabel = chatContextTokenLabel(contextTokens, windowTokens);
    if (tokenLabel)
      bubble.append(el("div", {
        className: "chat-context-tokens",
        title: chatContextTokenTitle(
          contextTokens, windowTokens, contextMeasured),
      }, tokenLabel));
  }
  return bubble;
}

function chatTranscriptAtBottom(transcript) {
  return transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight <= 32;
}

async function chatRefreshConversation(conversationId, generation, onUpdate) {
  try {
    const [next, messagePage] = await Promise.all([
      chatApi(`/conversations/${conversationId}`),
      chatApi(`/conversations/${conversationId}/messages?order=desc&limit=100`),
    ]);
    if (generation === chatRenderGeneration) onUpdate(next, messagePage.items);
  } catch { /* SSE remains authoritative enough to keep the open view usable. */ }
}

function chatOpenStream(
  conversationId, generation, afterSequence, onEvent, onState, resumed = {},
) {
  chatStopStream();
  const source = new EventSource(
    `/api/conversations/${conversationId}/events?after=${afterSequence}`);
  chatSource = source;
  // Events carry their sequence; a reopened stream resumes after the last
  // one seen here rather than replaying from where this one started.
  let resumeAfter = afterSequence;
  // The browser retries a dropped connection by itself, but closes the
  // stream for good when the server refuses it. The watch is this stream's
  // alone: chatStopStream() cancels it with the stream.
  const watch = startSessionWatch({
    ...resumed,
    closed: () => source.readyState === 2,
    reopen: (carried) => {
      if (chatSource === source && generation === chatRenderGeneration)
        chatOpenStream(conversationId, generation, resumeAfter, onEvent, onState, carried);
    },
  });
  source.onopen = () => { watch.opened(); onState("connected"); };
  source.onerror = () => { onState("reconnecting"); watch.errored(); };
  // The gate names the reason on the stream before it closes it.
  source.addEventListener("sign_in_required", () => watch.signedOut());
  const types = [
    "conversation.created", "conversation.updated", "conversation.renamed",
    "conversation.close.requested", "conversation.closed",
    "conversation.reopened",
    "message.accepted", "session.started", "run.started",
    "assistant.delta", "tool.started", "tool.completed", "permission.requested",
    "input.requested", "usage", "context.compacted", "message.reground",
    "message.steered", "message.steer.failed",
    "compaction.requested", "compaction.failed", "compaction.not_reported",
    "run.completed", "run.resumed", "run.failed",
    "run.interrupt.requested", "run.interrupted", "run.unknown",
    "run.deferred", "run.reaped", "run.process.snapshot", "run.process.ended",
  ];
  for (const type of types) {
    source.addEventListener(type, (raw) => {
      if (generation !== chatRenderGeneration) return;
      try {
        const event = JSON.parse(raw.data);
        const sequence = Number(event.sequence);
        if (Number.isFinite(sequence) && sequence > resumeAfter) resumeAfter = sequence;
        onEvent(event);
      } catch { /* malformed frames reconnect */ }
    });
  }
  return source;
}

function chatModelOptions(select, catalog, harness, defaultModel, query = "") {
  select.replaceChildren();
  const models = catalog.harnesses?.[harness]?.models || [];
  const q = String(query || "").trim();
  const matches = (model) =>
    modelSearchHit(q, [model.id, model.name, model.family, model.provider]);
  const available = models.filter((model) =>
    model.availability === "available" && matches(model));
  if (defaultModel) select.append(el("option", {
    value: "",
    textContent: `Use shell default — ${defaultModel}`,
  }));
  else select.append(el("option", {
    value: "",
    textContent: "Use harness default",
  }));
  if (defaultModel) select.append(el("option", {
    value: CHAT_HARNESS_DEFAULT_VALUE,
    textContent: "Use harness default",
  }));
  // Group by family so a long provider list reads as a few labelled blocks;
  // models without family data stay flat after the groups, in catalogue order.
  const families = new Map();
  const ungrouped = [];
  for (const model of available) {
    if (!model.family) { ungrouped.push(model); continue; }
    if (!families.has(model.family)) families.set(model.family, []);
    families.get(model.family).push(model);
  }
  for (const [family, members] of families) {
    const group = el("optgroup", { label: family });
    for (const model of members) {
      group.append(el("option", { value: model.id, textContent: model.id }));
    }
    select.append(group);
  }
  for (const model of ungrouped) {
    select.append(el("option", { value: model.id, textContent: model.id }));
  }
  if (!available.length) {
    select.append(el("option", {
      value: "",
      textContent: q
        ? `No models match "${query.trim()}"`
        : "No connected provider models available",
      disabled: true,
    }));
  }
  return true;
}

// Start-chat model dropdown. Closed, it is one control showing the current
// route; open, the search box sits at the top of the list with the family
// groups beneath it. The hidden native <select> stays the value carrier so
// submit + thinking-level logic read one place; the dropdown mirrors its
// options and dispatches `change` on a pick.
function chatModelDropdown(select, describe = () => "") {
  const trigger = el("button", {
    type: "button",
    className: "chat-model-trigger",
    ariaHasPopup: "listbox",
    ariaExpanded: "false",
  });
  const search = el("input", {
    type: "text",
    className: "dm-search chat-model-search",
    placeholder: "Search models — id, name, family, or provider",
    ariaLabel: "Search models",
    autocomplete: "off",
  });
  const list = el("div", {
    className: "dm-cardlist chat-model-list",
    role: "listbox",
  });
  const panel = el("div", { className: "chat-model-panel", hidden: true },
    search, list);
  const root = el("div", { className: "chat-model-dropdown" },
    trigger, panel, select);
  select.hidden = true;
  let open = false;
  let highlighted = 0;
  let choices = [];
  const label = () => {
    const option = select.options[select.selectedIndex];
    trigger.textContent = option ? option.textContent : "Select a model";
    trigger.title = option?.value || "";
  };
  const groups = () => {
    const out = [];
    for (const node of select.children) {
      if (node.tagName === "OPTGROUP")
        out.push({ label: node.label, options: [...node.children] });
      else out.push({ label: null, options: [node] });
    }
    return out;
  };
  const applyHighlight = () => {
    choices.forEach((choice, j) => {
      choice.node.classList.toggle("dm-highlight", j === highlighted);
      choice.node.ariaSelected = String(j === highlighted);
    });
    choices[highlighted]?.node.scrollIntoView?.({ block: "nearest" });
  };
  const setHighlight = (i) => { highlighted = i; applyHighlight(); };
  const paint = () => {
    list.replaceChildren();
    choices = [];
    if (!open) return;
    const q = search.value.trim();
    const hit = (option, group) => modelSearchHit(
      q, [option.value, option.textContent, group, describe(option.value)]);
    for (const group of groups()) {
      const options = group.options.filter(
        (option) => !option.disabled && hit(option, group.label));
      if (!options.length) continue;
      if (group.label) list.append(el("div", { className: "dm-sect" }, group.label));
      for (const option of options) {
        const index = choices.length;
        const card = el("button", {
          type: "button",
          role: "option",
          className: "dm-mcard",
          title: option.value || option.textContent,
        });
        card.append(el("b", {}, option.textContent));
        card.onmouseenter = () => setHighlight(index);
        card.onclick = () => pick(option.value);
        choices.push({ value: option.value, node: card });
        list.append(card);
      }
    }
    if (!choices.length) list.append(el("div", { className: "dm-note" },
      q ? `No models match "${search.value.trim()}"`
        : "No connected provider models available"));
    highlighted = Math.max(0, Math.min(highlighted, choices.length - 1));
    applyHighlight();
  };
  const close = () => {
    open = false;
    highlighted = 0;
    search.value = "";
    panel.hidden = true;
    trigger.ariaExpanded = "false";
    paint();
  };
  const show = () => {
    open = true;
    panel.hidden = false;
    trigger.ariaExpanded = "true";
    paint();
    const current = choices.findIndex((choice) => choice.value === select.value);
    setHighlight(Math.max(0, current));
    search.focus();
  };
  const pick = (value) => {
    select.value = value;
    label();
    close();
    select.dispatchEvent(new Event("change"));
    trigger.focus();
  };
  trigger.onclick = () => (open ? close() : show());
  search.oninput = () => { highlighted = 0; paint(); };
  search.onkeydown = (event) => {
    if (event.key === "Escape") { close(); trigger.focus(); return; }
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const delta = event.key === "ArrowDown" ? 1 : -1;
      setHighlight(Math.max(0, Math.min(highlighted + delta, choices.length - 1)));
      return;
    }
    if (event.key === "Enter" && choices[highlighted]) {
      event.preventDefault();
      pick(choices[highlighted].value);
    }
  };
  // Outside click collapses; picks land first because the cards live inside
  // `panel`. Self-unregisters once this render generation is detached.
  const outside = (event) => {
    if (!root.isConnected) { document.removeEventListener("mousedown", outside); return; }
    if (open && !root.contains(event.target)) close();
  };
  document.addEventListener("mousedown", outside);
  label();
  return { root, refresh: () => { label(); if (open) paint(); } };
}

function chatCreateConversation(shell, fields = {}) {
  return chatApi(
    "/conversations",
    "POST",
    { shell_id: shell.shell_id, ...fields },
    requestKey(),
  );
}

async function reviewObservationApi(path, { method = "GET", key = "" } = {}) {
  const headers = key ? { "Idempotency-Key": key } : {};
  let response;
  try {
    response = await sessionFetch("/api" + path, { method, headers });
  } catch (cause) {
    const error = new Error("Diff observation could not be reached.");
    error.code = "REVIEW_TARGET_UNAVAILABLE";
    error.cause = cause;
    throw error;
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = data.error || {};
    const error = new Error(detail.message || response.statusText);
    error.code = detail.code || "REVIEW_TARGET_UNAVAILABLE";
    error.details = detail.details || {};
    error.status = response.status;
    throw error;
  }
  return data;
}

function reviewObservedLabel(value) {
  if (!value) return "observed just now";
  const parsed = new Date(/(?:Z|[+-]\d\d:\d\d)$/.test(value) ? value : `${value}Z`);
  return Number.isNaN(parsed.getTime())
    ? `observed ${value}`
    : `observed ${parsed.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;
}

function reviewTypedState(title, detail = "", tone = "") {
  const state = el("div", {
    className: `review-typed-state${tone ? ` ${tone}` : ""}`,
  }, el("strong", {}, title));
  if (detail) state.append(el("span", {}, detail));
  return state;
}

function reviewPatchRows(text) {
  const patch = el("div", { className: "review-patch" });
  const rows = [];
  let oldLine = null;
  let newLine = null;
  for (const line of String(text || "").split("\n")) {
    let kind = "context";
    let oldNumber = "";
    let newNumber = "";
    const hunk = line.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/);
    if (hunk) {
      kind = "hunk";
      oldLine = Number(hunk[1]);
      newLine = Number(hunk[2]);
    } else if (line.startsWith("diff --git ") || line.startsWith("index ")
        || line.startsWith("--- ") || line.startsWith("+++ ")) {
      kind = "header";
    } else if (line.startsWith("+")) {
      kind = "add";
      newNumber = newLine ?? "";
      if (newLine !== null) newLine += 1;
    } else if (line.startsWith("-")) {
      kind = "delete";
      oldNumber = oldLine ?? "";
      if (oldLine !== null) oldLine += 1;
    } else if (line.startsWith("\\")) {
      kind = "notice";
    } else {
      oldNumber = oldLine ?? "";
      newNumber = newLine ?? "";
      if (oldLine !== null) oldLine += 1;
      if (newLine !== null) newLine += 1;
    }
    const row = el("div", { className: `review-line review-line-${kind}` });
    row.append(
      el("span", { className: "review-line-number" }, oldNumber),
      el("span", { className: "review-line-number" }, newNumber),
      el("span", { className: "review-line-code" }, line),
    );
    patch.append(row);
    rows.push({ kind, row });
  }

  const changeBlocks = [];
  for (const entry of rows) {
    if (entry.kind !== "add" && entry.kind !== "delete") continue;
    const previous = changeBlocks.at(-1);
    if (!previous || previous.last !== entry.row.previousElementSibling) {
      changeBlocks.push({ first: entry.row, last: entry.row });
    } else {
      previous.last = entry.row;
    }
  }
  const scrollToChange = (index) => {
    const target = changeBlocks[index]?.first;
    const scroller = target?.closest(".review-patch-wrap");
    if (!target || !scroller) return;
    const targetBox = target.getBoundingClientRect();
    const scrollerBox = scroller.getBoundingClientRect();
    const top = scroller.scrollTop + targetBox.top - scrollerBox.top
      - (scroller.clientHeight - targetBox.height) / 2;
    scroller.scrollTo({
      top: Math.max(0, top),
      left: scroller.scrollLeft,
      behavior: window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches
        ? "auto" : "smooth",
    });
  };
  const changeStep = (direction, targetIndex, customLabel = "") => {
    const label = customLabel
      || (direction === "previous" ? "Previous change" : "Next change");
    const button = el("button", {
      type: "button",
      className: `review-change-step review-change-step-${direction}`,
      ariaLabel: label,
      title: label,
    });
    button.onclick = () => scrollToChange(targetIndex);
    return button;
  };
  if (changeBlocks.length && changeBlocks[0].first !== rows[0]?.row) {
    const firstChange = changeStep("next", 0, "Jump to first change");
    firstChange.classList.add("review-change-step-first");
    rows[0].row.append(firstChange);
  }
  changeBlocks.forEach((block, index) => {
    block.first.classList.add("review-change-first");
    block.last.classList.add("review-change-last");
    if (index > 0) block.first.append(changeStep("previous", index - 1));
    if (index < changeBlocks.length - 1) {
      block.last.append(changeStep("next", index + 1));
    }
  });
  return patch;
}

function reviewFileTree(files, selectedPath, viewed, onSelect) {
  const tree = { directories: new Map(), files: [] };
  for (const file of files) {
    const parts = file.path.split("/");
    let node = tree;
    for (const part of parts.slice(0, -1)) {
      if (!node.directories.has(part))
        node.directories.set(part, { directories: new Map(), files: [] });
      node = node.directories.get(part);
    }
    node.files.push(file);
  }
  const renderNode = (node, depth = 0) => {
    const fragment = document.createDocumentFragment();
    for (const [name, child] of [...node.directories].sort(([a], [b]) => a.localeCompare(b))) {
      fragment.append(el("div", {
        className: "review-tree-directory",
        style: `--review-depth:${depth}`,
      }, el("span", { ariaHidden: "true" }, "▾"), name));
      fragment.append(renderNode(child, depth + 1));
    }
    for (const file of [...node.files].sort((a, b) => a.path.localeCompare(b.path))) {
      const status = file.conflict ? "!" : file.status === "untracked" ? "?"
        : file.status?.slice(0, 1).toUpperCase() || "M";
      const button = el("button", {
        className: "review-file-row"
          + (file.path === selectedPath ? " selected" : "")
          + (viewed.has(file.path) ? " viewed" : ""),
        type: "button",
        style: `--review-depth:${depth}`,
        title: file.old_path ? `${file.old_path} → ${file.path}` : file.path,
      });
      const fileFacts = [
        file.binary ? "binary" : "",
        file.submodule ? "submodule" : "",
        file.oversized ? "large" : "",
        file.generated ? "generated" : "",
      ].filter(Boolean);
      button.append(
        el("span", { className: `review-file-status status-${file.status}` }, status),
        el("span", { className: "review-file-path" }, file.path.split("/").at(-1)),
        el("span", { className: "review-file-counts" },
          fileFacts.length ? fileFacts.join(" · ")
            : [file.additions != null ? `+${file.additions}` : "",
              file.deletions != null ? `−${file.deletions}` : ""]
              .filter(Boolean).join(" ")),
      );
      button.onclick = () => onSelect(file);
      fragment.append(button);
    }
    return fragment;
  };
  const host = el("div", { className: "review-file-tree" });
  host.append(renderNode(tree));
  return host;
}

function chatReviewWorkspace(host, conversation) {
  const state = {
    mode: "chat",
    snapshot: null,
    loaded: false,
    loading: false,
    refreshInFlight: false,
    requestGeneration: 0,
    group: "changes",
    section: "dirty",
    selectedPath: "",
    pathFilter: "",
    statusFilter: "",
    patch: null,
    shellFile: null,
    contentLoading: false,
    contentError: null,
    error: null,
    refreshWarning: "",
  };
  let refreshButton = null;

  const sectionFiles = (snapshot = state.snapshot) => {
    if (!snapshot || state.group !== "changes") return [];
    if (state.section === "dirty") return snapshot.changes.dirty || [];
    if (state.section === "branch") return snapshot.changes.branch || [];
    return [];
  };
  const shellFiles = (snapshot = state.snapshot) => snapshot?.shell_files || [];
  const itemPath = (item) => state.group === "shell"
    ? (item.paths || []).join("\n")
    : item.path;
  const selectedItem = () => {
    const items = state.group === "shell" ? shellFiles() : sectionFiles();
    return items.find((item) => itemPath(item) === state.selectedPath) || null;
  };
  const visibleFiles = () => sectionFiles().filter((file) => {
    if (state.pathFilter
      && !file.path.toLowerCase().includes(state.pathFilter.toLowerCase())) return false;
    if (state.statusFilter && file.status !== state.statusFilter) return false;
    return true;
  });
  const capturePosition = () => {
    const navigator = $(".review-file-tree", host);
    const patch = $(".review-patch-wrap", host);
    return {
      navigatorTop: navigator?.scrollTop || 0,
      navigatorLeft: navigator?.scrollLeft || 0,
      patchTop: patch?.scrollTop || 0,
      patchLeft: patch?.scrollLeft || 0,
    };
  };
  const restorePosition = (position, preservePatch) => queueMicrotask(() => {
    const navigator = $(".review-file-tree", host);
    if (navigator) {
      navigator.scrollTop = position?.navigatorTop || 0;
      navigator.scrollLeft = position?.navigatorLeft || 0;
    }
    const patch = $(".review-patch-wrap", host);
    if (patch && preservePatch) {
      patch.scrollTop = position?.patchTop || 0;
      patch.scrollLeft = position?.patchLeft || 0;
    }
  });
  const typedError = (error) => reviewTypedState(
    error?.code || "REVIEW_TARGET_UNAVAILABLE",
    error?.message || "Diff is unavailable.",
    "error",
  );
  const tabButton = (value, label, active, onclick) => {
    const button = el("button", {
      type: "button",
      role: "tab",
      className: active === value ? "active" : "",
      ariaSelected: String(active === value),
      textContent: label,
    });
    button.onclick = onclick;
    return button;
  };

  const paint = () => {
    if (!state.loaded && state.loading) {
      host.replaceChildren(reviewTypedState(
        "Observing current worktree…",
        "Fetching origin/main once and reading the selected shell.",
      ));
      return;
    }
    if (!state.snapshot) {
      host.replaceChildren(state.error ? typedError(state.error) : reviewTypedState(
        "Diff unavailable",
        "Select Refresh Diff to try the current shell again.",
      ));
      return;
    }
    const snapshot = state.snapshot;
    const status = snapshot.status || {};
    const facts = [
      status.branch || `detached ${String(status.head_sha || "").slice(0, 8)}`,
      `${status.dirty_count || 0} dirty`,
      `${status.ahead_count || 0} ahead`,
    ];
    if (status.behind) facts.push(`${status.behind} behind origin/main`);
    const warning = state.refreshWarning
      || (!snapshot.fetch?.fresh && snapshot.fetch?.base_stale
        ? "Fetch failed; this observation uses stale origin/main."
        : !status.base_available
          ? "Remote main unavailable; only Dirty can be inspected."
          : "");
    refreshButton = el("button", {
      type: "button",
      className: "act review-refresh",
      textContent: state.refreshInFlight ? "Refreshing…" : "Refresh Diff",
      disabled: state.refreshInFlight,
    });
    refreshButton.onclick = () => observe(true);
    let sectionSwitch = null;
    if (state.group === "changes") {
      sectionSwitch = el("div", {
        className: "review-scope-switch review-change-switch",
        role: "tablist",
        ariaLabel: "Changes view",
      });
      for (const [value, label] of [
        ["dirty", "Dirty"], ["branch", "Branch"], ["commits", "Commits"],
      ]) sectionSwitch.append(tabButton(value, label, state.section, () => {
        if (state.section === value) return;
        state.section = value;
        state.selectedPath = value === "commits" ? "" : sectionFiles()[0]?.path || "";
        state.patch = null;
        state.contentError = null;
        paint();
        loadSelected();
      }));
    }
    const summaryStatus = el("div", { className: "review-status" },
      el("div", { className: "review-lifecycle-block" },
        el("span", { className: "review-lifecycle lifecycle-local" }, "ON DISK"),
        el("span", { className: "review-facts" }, facts.slice(1).join(" · "))),
      el("div", { className: "review-freshness" },
        el("span", {}, reviewObservedLabel(snapshot.observed_at)),
        el("span", {
          className: "warning review-refresh-warning",
          textContent: warning,
          hidden: !warning,
        })));
    const summaryActions = el("div", { className: "review-summary-actions" },
      summaryStatus,
      refreshButton);
    const summary = el("div", { className: "review-summary" },
      el("div", { className: "review-target-control" },
        el("label", { className: "k" }, "Current worktree"),
        el("strong", {}, facts[0])),
      ...(sectionSwitch ? [sectionSwitch] : []),
      summaryActions);
    const groupSwitch = el("div", {
      className: "review-scope-switch review-group-switch",
      role: "tablist",
      ariaLabel: "Diff section",
    },
    tabButton("changes", "Changes", state.group, () => {
      if (state.group === "changes") return;
      state.group = "changes";
      state.section = "dirty";
      state.selectedPath = sectionFiles()[0]?.path || "";
      state.patch = null;
      state.shellFile = null;
      state.contentError = null;
      paint();
      loadSelected();
    }),
    tabButton("shell", "Shell files", state.group, () => {
      if (state.group === "shell") return;
      state.group = "shell";
      state.selectedPath = itemPath(
        shellFiles().find((file) => file.available) || {},
      );
      state.patch = null;
      state.shellFile = null;
      state.contentError = null;
      paint();
      loadSelected();
    }));
    const patchHeader = (title, detail, extraClass = "") => el("div", {
      className: `review-patch-head${extraClass ? ` ${extraClass}` : ""}`,
    },
    el("div", { className: "review-patch-title" },
      el("strong", {}, title),
      el("span", { title: detail }, detail)),
    groupSwitch);
    const workspace = el("div", {
      className: `review-workspace review-workspace-${state.group}`,
    }, summary);

    if (state.group === "changes") {
      if (state.section === "commits") {
        const commits = snapshot.changes.commits || [];
        const body = el("div", { className: "review-commits-pane" },
          patchHeader("Commits", "Ahead commits relative to origin/main", "review-commits-head"));
        if (!commits.length) body.append(reviewTypedState("No visible ahead commits."));
        else {
          const list = el("div", { className: "review-commit-list" });
          for (const commit of commits) list.append(el("article", { className: "review-commit" },
            el("code", {}, commit.short_sha),
            el("div", { className: "review-commit-main" },
              el("strong", {}, commit.subject),
              el("span", {}, `${commit.author} · ${reviewObservedLabel(commit.authored_at)}`))));
          body.append(list);
        }
        workspace.append(body);
        host.replaceChildren(workspace);
        return;
      }
      const pathInput = el("input", {
        type: "search",
        className: "review-path-filter",
        placeholder: "Filter paths",
        value: state.pathFilter,
      });
      pathInput.oninput = () => {
        const start = pathInput.selectionStart;
        state.pathFilter = pathInput.value;
        paint();
        const next = $(".review-path-filter", host);
        next?.focus();
        next?.setSelectionRange(start, start);
      };
      const statuses = [...new Set(sectionFiles().map((file) => file.status))].sort();
      const statusSelect = el("select", {
        className: "review-status-filter",
        ariaLabel: "File status",
      }, el("option", { value: "", textContent: "All statuses" }));
      for (const value of statuses) statusSelect.append(el("option", {
        value,
        selected: value === state.statusFilter,
        textContent: value,
      }));
      statusSelect.onchange = () => {
        state.statusFilter = statusSelect.value;
        paint();
      };
      const navigator = el("aside", { className: "review-navigator" },
        el("div", { className: "review-filters" }, pathInput, statusSelect));
      const files = visibleFiles();
      if (!files.length) navigator.append(reviewTypedState(
        snapshot.no_code_changes ? "No code changes" : `No ${state.section} changes.`,
      ));
      else navigator.append(reviewFileTree(
        files,
        state.selectedPath,
        new Set(),
        (file) => selectItem(file),
      ));
      const selected = selectedItem();
      const patchHead = patchHeader(
        selected?.path || "Patch",
        state.section === "dirty"
          ? "staged, unstaged, conflicted, or untracked relative to HEAD"
          : "merge-base(origin/main, HEAD) through HEAD",
      );
      let patchBody;
      if (state.contentError) patchBody = typedError(state.contentError);
      else if (state.contentLoading) patchBody = reviewTypedState("Loading patch…");
      else if (!selected) patchBody = reviewTypedState("Select a changed file.");
      else if (!state.patch) patchBody = reviewTypedState("Patch unavailable.");
      else if (state.patch.binary) patchBody = reviewTypedState("Binary file", "Binary bytes are never transported.");
      else if (state.patch.truncated) patchBody = reviewTypedState(
        "Patch exceeds review limits",
        state.patch.unavailable_reason || "The bounded patch cannot be displayed.",
        "warning",
      );
      else {
        patchBody = el("div", { className: "review-patch-wrap" });
        patchBody.append(reviewPatchRows(state.patch.patch || ""));
      }
      workspace.append(el("div", { className: "review-body" }, navigator, patchHead,
        el("section", { className: "review-patch-pane" }, patchBody)));
    } else {
      const navigator = el("aside", { className: "review-navigator" });
      const list = el("div", { className: "review-file-tree review-shell-tree" });
      for (const file of shellFiles()) {
        const key = itemPath(file);
        const row = el("button", {
          type: "button",
          className: `review-file-row${key === state.selectedPath ? " selected" : ""}`,
          disabled: !file.available,
          title: (file.paths || []).join("\n"),
        },
        el("span", { className: "review-file-status" }, file.available ? "R" : "!"),
        el("span", { className: "review-file-path" }, file.name),
        el("span", { className: "review-file-counts" },
          file.mismatch ? "mirror mismatch" : (file.paths || []).join(" · ")));
        row.onclick = () => selectItem(file);
        list.append(row);
        if (!file.available) list.append(reviewTypedState(
          file.error || "Unavailable",
          (file.paths || []).join(" · "),
          "warning",
        ));
      }
      navigator.append(list);
      const selected = selectedItem();
      const head = patchHeader(
        selected?.name || "Shell file",
        selected ? (selected.paths || []).join(" · ") : "Read-only exact text",
      );
      let body;
      if (state.contentError) body = typedError(state.contentError);
      else if (state.contentLoading) body = reviewTypedState("Loading shell file…");
      else if (!selected) body = reviewTypedState("Select an available Shell file.");
      else if (!state.shellFile) body = reviewTypedState("Shell file unavailable.");
      else body = el("pre", {
        className: "review-shell-file review-patch-wrap",
        textContent: state.shellFile.body,
      });
      workspace.append(el("div", { className: "review-body" }, navigator, head,
        el("section", { className: "review-patch-pane" }, body)));
    }
    host.replaceChildren(workspace);
  };

  const loadSelected = async ({ position = null, preservePatch = false } = {}) => {
    const selected = selectedItem();
    if (!selected || (state.group === "changes" && state.section === "commits")) {
      paint();
      restorePosition(position, false);
      return;
    }
    const request = ++state.requestGeneration;
    state.contentLoading = true;
    state.contentError = null;
    state.patch = null;
    state.shellFile = null;
    paint();
    try {
      const resource = state.group === "shell" ? "shell-file" : "patch";
      const data = await reviewObservationApi(
        `/review-observations/${state.snapshot.fingerprint}/${resource}`
        + `?file=${encodeURIComponent(selected.file_id)}`,
      );
      if (request !== state.requestGeneration) return;
      if (state.group === "shell") state.shellFile = data;
      else state.patch = data;
    } catch (error) {
      if (request !== state.requestGeneration) return;
      state.contentError = error;
    } finally {
      if (request === state.requestGeneration) {
        state.contentLoading = false;
        paint();
        restorePosition(position, preservePatch && !state.contentError);
      }
    }
  };

  const selectItem = (item) => {
    const nextPath = itemPath(item);
    if (!nextPath || nextPath === state.selectedPath) return;
    state.selectedPath = nextPath;
    state.contentError = null;
    loadSelected();
  };

  const observe = async (manual = false) => {
    if (state.refreshInFlight) return;
    state.refreshInFlight = true;
    state.loading = !state.snapshot;
    state.error = null;
    const position = capturePosition();
    const oldSnapshot = state.snapshot;
    const oldItems = state.group === "shell"
      ? shellFiles(oldSnapshot).filter((file) => file.available)
      : sectionFiles(oldSnapshot);
    const oldIndex = oldItems.findIndex((item) => itemPath(item) === state.selectedPath);
    const oldPath = state.selectedPath;
    if (!oldSnapshot) paint();
    if (refreshButton) {
      refreshButton.disabled = true;
      refreshButton.textContent = "Refreshing…";
    }
    try {
      const next = await reviewObservationApi(
        `/conversations/${conversation.conversation_id}/review-observations`,
        { method: "POST", key: requestKey() },
      );
      state.loaded = true;
      if (manual && oldSnapshot && !next.fetch?.fresh) {
        state.refreshWarning = next.fetch?.error
          ? `Refresh failed: ${next.fetch.error}`
          : "Refresh failed; the current observation is retained.";
        const warning = $(".review-refresh-warning", host);
        if (warning) {
          warning.hidden = false;
          warning.textContent = state.refreshWarning;
        }
        return;
      }
      state.refreshWarning = "";
      if (oldSnapshot && oldSnapshot.fingerprint === next.fingerprint) return;
      state.snapshot = next;
      const nextItems = state.group === "shell"
        ? shellFiles(next).filter((file) => file.available)
        : sectionFiles(next);
      const stillPresent = nextItems.find((item) => itemPath(item) === oldPath);
      const nearest = nextItems[Math.min(Math.max(oldIndex, 0), nextItems.length - 1)];
      state.selectedPath = itemPath(stillPresent || nearest || {});
      state.patch = null;
      state.shellFile = null;
      state.contentError = null;
      paint();
      await loadSelected({ position, preservePatch: Boolean(stillPresent) });
    } catch (error) {
      state.error = error;
      state.loaded = true;
      if (!oldSnapshot) paint();
      else {
        state.refreshWarning = error.message || "Refresh failed.";
        const warning = $(".review-refresh-warning", host);
        if (warning) {
          warning.hidden = false;
          warning.textContent = state.refreshWarning;
        }
      }
    } finally {
      state.loading = false;
      state.refreshInFlight = false;
      if (refreshButton) {
        refreshButton.disabled = false;
        refreshButton.textContent = "Refresh Diff";
      }
    }
  };

  const setMode = (mode) => {
    state.mode = mode;
    if (mode === "diff" && !state.loaded && !state.loading) observe(false);
  };
  const cleanup = () => {
    state.requestGeneration += 1;
  };
  chatReviewCleanup = cleanup;
  return { setMode, cleanup };
}

async function chatRenderNew(host, shell, defaults, catalog) {
  const rows = defaults.flavors?.[shell.flavor] || [];
  const byHarness = Object.fromEntries(rows.map((row) => [row.harness, row]));
  const defaultHarness = rows.find((row) => row.is_default)?.harness;
  const availableHarnesses = CHAT_HARNESSES_FROM_SERVER(defaults);
  const healthyHarnesses = availableHarnesses.filter(
    (value) => !chatHarnessUnavailableReason(defaults.harness_status?.[value]),
  );
  let harness = healthyHarnesses.includes(defaultHarness)
    ? defaultHarness : healthyHarnesses[0] || availableHarnesses[0];
  const form = el("form", { className: "chat-new-form" });
  const harnessSelect = el("select");
  for (const value of availableHarnesses) {
    const reason = chatHarnessUnavailableReason(defaults.harness_status?.[value]);
    harnessSelect.append(el("option", {
      value,
      selected: value === harness,
      disabled: Boolean(reason),
      textContent: value
        + (value === defaultHarness ? " — shell default" : "")
        + (reason ? ` — ${reason}` : ""),
    }));
  }
  const modelSelect = el("select");
  const describeModel = (id) => {
    const model = (catalog.harnesses?.[harness]?.models || [])
      .find((entry) => entry.id === id);
    return model
      ? [model.name, model.family, model.provider].filter(Boolean).join(" ")
      : "";
  };
  const modelDropdown = chatModelDropdown(modelSelect, describeModel);
  const effortSelect = el("select", { ariaLabel: "Thinking level" });
  const title = el("input", {
    type: "text",
    placeholder: "Optional chat title",
    maxlength: 200,
  });
  const submit = el("button", {
    className: "act primary",
    type: "submit",
    textContent: "Start chat",
  });
  const routeNote = el("div", { className: "chat-route-note" });
  let effortState;
  const paintEfforts = (selectedEffort) => {
    const row = byHarness[harness] || {};
    const unavailable = chatHarnessUnavailableReason(
      defaults.harness_status?.[harness],
    );
    const harnessDefault = modelSelect.value === CHAT_HARNESS_DEFAULT_VALUE;
    const model = harnessDefault ? null : modelSelect.value || row.model || null;
    // A new model starts with its own supported default. Only an actual
    // Thinking level change carries the current selection into the repaint.
    const preferred = selectedEffort !== undefined
      ? selectedEffort
      : modelSelect.value && !harnessDefault
        ? null
        : row.effort ?? row.effective_effort;
    effortState = renderNativeOptionControl(
      effortSelect, harness, catalog, model, preferred);
    submit.disabled = Boolean(
      unavailable
        || model && (effortState.disabled || effortState.requiresConfirmation
          || (!effortState.native && !effortState.selected)),
    );
    const transport = harness === "opencode"
      ? " OpenCode models come only from connected providers." : "";
    routeNote.textContent = unavailable || effortState.guidance + transport;
  };
  const paintModels = () => {
    harness = harnessSelect.value;
    chatModelOptions(modelSelect, catalog, harness, byHarness[harness]?.model);
    modelDropdown.refresh();
    paintEfforts();
  };
  harnessSelect.onchange = paintModels;
  modelSelect.onchange = () => paintEfforts();
  effortSelect.onchange = () => paintEfforts(effortSelect.value);
  paintModels();
  // Refresh models: fetch a new catalogue and repaint the pickers in place.
  // The harness and title are untouched; the model and thinking level are
  // kept when the refreshed catalogue still offers them, else they fall back
  // to the defaults a first paint would choose.
  const refreshModels = el("button", {
    className: "chat-refresh-models",
    type: "button",
    textContent: "Refresh models",
  });
  const refreshNote = el("span", { className: "chat-refresh-note", role: "status" });
  refreshModels.onclick = async () => {
    refreshModels.disabled = true;
    refreshModels.textContent = "Refreshing…";
    refreshNote.textContent = "";
    try {
      const refreshed = currentCatalogue(await loadModelCatalogue(true));
      const keptModel = modelSelect.value;
      const keptEffort = effortSelect.value;
      catalog = refreshed;
      chatModelOptions(modelSelect, catalog, harness, byHarness[harness]?.model);
      const modelKept = [...modelSelect.options].some(
        (option) => option.value === keptModel);
      if (modelKept) modelSelect.value = keptModel;
      modelDropdown.refresh();
      paintEfforts(modelKept && keptEffort ? keptEffort : undefined);
      refreshNote.textContent = refreshed.stale
        ? "The refresh did not complete; showing the last catalogue."
        : modelKept ? "Models refreshed."
          : "Models refreshed — the selected model is no longer offered.";
    } catch (error) {
      refreshNote.textContent = "Refresh failed: " + error.message;
    }
    refreshModels.disabled = false;
    refreshModels.textContent = "Refresh models";
  };
  form.append(
    el("div", { className: "chat-new-copy" },
      el("h2", {}, `Start a chat with ${shell.display_name}`),
      el("p", { className: "muted" },
        "This prepares the shell through its normal CLI path, then runs each turn headlessly.")),
    el("label", { className: "k" }, "Harness"), harnessSelect,
    el("label", { className: "k" }, "Model"), modelDropdown.root,
    el("div", { className: "chat-refresh-row" }, refreshModels, refreshNote),
    el("label", { className: "k" }, "Thinking level"), effortSelect,
    routeNote,
    el("label", { className: "k" }, "Title"), title,
    submit,
  );
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    submit.disabled = true;
    submit.textContent = "Starting…";
    const body = {
      harness: harnessSelect.value,
      title: title.value.trim() || null,
    };
    if (modelSelect.value === CHAT_HARNESS_DEFAULT_VALUE) body.model = null;
    else if (modelSelect.value) body.model = modelSelect.value;
    if (effortSelect.value) body.effort = effortSelect.value;
    try {
      const conversation = await chatWithShellRelease(
        () => chatCreateConversation(shell, body));
      location.hash = chatHash(shell.shortname, conversation.conversation_id);
    } catch (error) {
      chatBusyToast(error, shell.shortname);
      submit.disabled = false;
      submit.textContent = "Start chat";
    }
  };
  host.replaceChildren(form);
}

function chatTranscriptPageItems(snapshot) {
  if (snapshot.projection_version !== 3)
    throw new Error("Unsupported transcript projection.");
  const items = new Map();
  for (const item of snapshot.items || []) {
    if (!item.item_id || items.has(item.item_id))
      throw new Error("Transcript contains a keyed identity conflict.");
    if (item.kind === "assistant") {
      const anchor = Number(item.segment_anchor_sequence);
      if (item.run_id == null || !Number.isInteger(anchor) || anchor < 0
          || item.item_id !== `run:${item.run_id}:assistant:${anchor}`)
        throw new Error("Transcript contains an invalid assistant segment.");
      if (item.segment != null && !["answer", "reasoning"].includes(item.segment))
        throw new Error("Transcript contains an unknown assistant segment.");
    }
    items.set(item.item_id, { ...item });
  }
  return items;
}

function chatCreateTranscriptState(snapshot) {
  const items = chatTranscriptPageItems(snapshot);
  const activeRunId = snapshot.controls?.active_run_id;
  const cursor = snapshot.assistant_cursor || null;
  if ((activeRunId == null) !== (cursor == null)
      || cursor && (cursor.run_id !== activeRunId
        || !Number.isInteger(Number(cursor.segment_anchor_sequence))
        || Number(cursor.segment_anchor_sequence) < 0
        || Number(cursor.segment_anchor_sequence)
          > Number(snapshot.through_sequence || 0)))
    throw new Error("Transcript contains an invalid assistant cursor.");
  if (cursor && [...items.values()].some((item) =>
    item.kind === "assistant" && item.run_id === activeRunId
      && Number(item.segment_anchor_sequence)
        > Number(cursor.segment_anchor_sequence)))
    throw new Error("Transcript assistant cursor moved backward.");
  const assistantAnchors = new Map();
  const assistantSegments = new Map();
  if (cursor) {
    assistantAnchors.set(
      cursor.run_id,
      Number(cursor.segment_anchor_sequence),
    );
    const cursorItem = [...items.values()].find((item) =>
      item.kind === "assistant" && item.run_id === cursor.run_id
        && Number(item.segment_anchor_sequence)
          === Number(cursor.segment_anchor_sequence));
    if (["answer", "reasoning"].includes(cursorItem?.segment))
      assistantSegments.set(cursor.run_id, cursorItem.segment);
  }
  const order = [...items.keys()].sort((left, right) => {
    const a = items.get(left);
    const b = items.get(right);
    return Number(a.order_sequence) - Number(b.order_sequence)
      || left.localeCompare(right);
  });
  return {
    conversationId: snapshot.conversation_id,
    projectionVersion: snapshot.projection_version,
    throughSequence: Number(snapshot.through_sequence || 0),
    lastSequence: Number(snapshot.through_sequence || 0),
    items,
    assistantAnchors,
    assistantSegments,
    order,
    pages: [{ itemIds: [...order] }],
    nodes: new Map(),
    dirty: new Set(items.keys()),
    evicted: new Set(),
    // Items whose place in the order changed after they were drawn (a
    // message the running turn took moves to where it took it).
    moved: new Set(),
    // Items this window received from the live stream, not from a page.
    liveIds: new Set(),
    fullBuild: true,
    hiddenDirty: false,
    frame: null,
    truncation: snapshot.truncation?.reason === "turn_limit"
      ? null : snapshot.truncation || null,
    olderCursor: snapshot.older_cursor || null,
    olderLoading: false,
    olderError: null,
    pendingPrepend: false,
    windowDisplaced: false,
    reconcileError: null,
  };
}

function chatTranscriptEvictPage(state, index) {
  const [page] = state.pages.splice(index, 1);
  if (!page) return;
  for (const id of page.itemIds) {
    state.items.delete(id);
    state.dirty.delete(id);
    state.moved.delete(id);
    state.liveIds.delete(id);
    state.evicted.add(id);
  }
}

function chatTranscriptCompare(items) {
  return (left, right) => {
    const a = items.get(left);
    const b = items.get(right);
    return Number(a.order_sequence) - Number(b.order_sequence)
      || left.localeCompare(right);
  };
}

// Pages bound what is loaded and unloaded; the order shown is the event
// order. A message a running turn took sits where the turn took it, so an
// older page may hold items that belong between newer ones (decision #496).
function chatTranscriptRebuildOrder(state) {
  state.order = state.pages.flatMap((page) => page.itemIds)
    .sort(chatTranscriptCompare(state.items));
}

function chatMergeOlderTranscriptPage(state, snapshot) {
  if (snapshot.conversation_id !== state.conversationId)
    throw new Error("Transcript conversation identity changed.");
  const incoming = chatTranscriptPageItems(snapshot);
  const incomingOrder = [...incoming.keys()].sort(
    chatTranscriptCompare(incoming));
  if (!incomingOrder.length)
    throw new Error("Transcript history page was empty.");
  const overlap = incomingOrder.filter((id) => state.items.has(id));
  if (overlap.length) {
    // Only an item that arrived live after this window was read (a reply
    // owned by an older prompt) is a recognised overlap: a fresh window
    // places it. Anything else is a real identity conflict.
    const live = overlap.every((id) => state.liveIds.has(id));
    const error = new Error(live
      ? "Transcript history page repeats a live item."
      : "Transcript history page overlaps loaded turns.");
    error.liveOverlap = live;
    throw error;
  }
  for (const [id, item] of incoming) {
    state.items.set(id, item);
    state.dirty.add(id);
  }
  state.pages.unshift({ itemIds: incomingOrder });
  state.olderCursor = snapshot.older_cursor || null;
  state.olderError = null;
  state.pendingPrepend = true;
  if (snapshot.truncation?.reason !== "turn_limit")
    state.truncation = snapshot.truncation || state.truncation;
  while (state.pages.length > CHAT_TRANSCRIPT_MAX_PAGES) {
    chatTranscriptEvictPage(state, state.pages.length - 2);
    state.windowDisplaced = true;
  }
  chatTranscriptRebuildOrder(state);
}

function chatTrackLiveTranscriptItem(state, itemId, startsTurn = false) {
  let page = state.pages.at(-1);
  const turnCount = page.itemIds.filter(
    (id) => state.items.get(id)?.kind === "user",
  ).length;
  if (startsTurn && turnCount >= CHAT_TRANSCRIPT_PAGE_TURNS) {
    page = { itemIds: [] };
    state.pages.push(page);
  }
  if (!page.itemIds.includes(itemId)) page.itemIds.push(itemId);
  state.liveIds.add(itemId);
  while (state.pages.length > CHAT_TRANSCRIPT_MAX_PAGES) {
    chatTranscriptEvictPage(state, 0);
    state.pendingPrepend = true;
    state.windowDisplaced = true;
  }
  chatTranscriptRebuildOrder(state);
}

function chatTranscriptItemNode(item, conversation, retry) {
  if (item.kind === "activity") {
    const activity = chatBubble("activity", item.label || item.activity_type);
    activity.dataset.itemId = item.item_id;
    if (item.activity_type === "context.compacted") {
      // The marker: a full-width rule in the transcript, so a compaction is
      // never mistaken for an ordinary activity line.
      activity.classList.add("chat-compaction-marker");
      activity.setAttribute("role", "separator");
      activity.title = chatCompactionMarkerTitle(conversation?.route?.harness);
    } else if (item.activity_type === "compaction.failed") {
      activity.classList.add("chat-compaction-failed");
      activity.title = "The manual compaction did not happen; "
        + "the session is as it was.";
    } else if (item.activity_type === "compaction.not_reported") {
      activity.classList.add("chat-compaction-unreported");
      activity.title = "The harness accepted the request and finished "
        + "without reporting a compaction; the context meter shows "
        + "whether anything changed.";
    } else if (item.activity_type === "message.reground") {
      activity.classList.add("chat-reground-note");
      activity.title = "Added by the engine to the text sent to the shell; "
        + "your stored message is unchanged.";
    }
    return activity;
  }
  const node = chatBubble(
    item.kind,
    item.text || "",
    item.kind === "user" ? item.state || "" : "",
    conversation,
    item.created_at,
    item.context_tokens,
    item.segment,
    Boolean(item.context_measured),
  );
  // The item's key, so the page can be checked against the transcript API.
  node.dataset.itemId = item.item_id;
  if (item.kind === "user" && item.state === "failed") {
    const button = el("button", {
      className: "chat-retry",
      type: "button",
      textContent: "Retry",
    });
    button.onclick = () => retry(item.text);
    node.append(button);
  }
  return node;
}

function chatUpdateTranscriptNode(node, item, retry, conversation) {
  if (item.kind === "assistant") {
    const body = node.querySelector(".chat-assistant-body");
    const rendered = mdBlock(item.text || "");
    body.replaceChildren(...rendered.childNodes);
    chatWireLocalFileLinks(body, conversation);
    chatUpdateContextTokens(
      node, item.context_tokens, chatContextBasis(conversation?.context),
      Boolean(item.context_measured));
    return;
  }
  if (item.kind !== "user") return;
  let meta = node.querySelector(".chat-meta");
  if (item.state) {
    if (!meta) {
      meta = el("div", { className: "chat-meta" });
      node.append(meta);
    }
    meta.textContent = item.state;
  }
  let retryButton = node.querySelector(".chat-retry");
  if (item.state === "failed" && !retryButton) {
    retryButton = el("button", {
      className: "chat-retry",
      type: "button",
      textContent: "Retry",
    });
    retryButton.onclick = () => retry(item.text);
    node.append(retryButton);
  } else if (item.state !== "failed" && retryButton) {
    retryButton.remove();
  }
}

function chatTranscriptBanner(state) {
  if (!state.truncation) return null;
  return el(
    "div",
    { className: "chat-transcript-omission", role: "status" },
    "Earlier transcript omitted from this view; durable history was not deleted.",
  );
}

function chatReconcileBanner(state, reconcile) {
  if (!state.reconcileError) return null;
  const retry = el("button", {
    className: "act",
    type: "button",
    textContent: "Retry",
  });
  retry.onclick = reconcile;
  return el(
    "div",
    { className: "chat-transcript-reconcile error" },
    `Transcript reconciliation failed — ${state.reconcileError.message} `,
    retry,
  );
}

function chatUpdateTranscriptHistoryControl(transcript, state, loadOlder) {
  let control = transcript.querySelector(".chat-transcript-history");
  const visible = Boolean(
    state.olderCursor || state.olderLoading || state.olderError,
  );
  if (!visible) {
    control?.remove();
    return;
  }
  if (!control) {
    control = el("button", {
      className: "chat-transcript-history",
      type: "button",
    });
  }
  control.disabled = state.olderLoading;
  control.textContent = state.olderLoading
    ? "Loading earlier messages…"
    : state.olderError ? "Retry earlier messages" : "Load earlier messages";
  control.title = state.olderError?.message || "";
  control.onclick = () => loadOlder();
  transcript.insertBefore(control, transcript.firstChild);
}

function chatUpdateTranscriptWindowGap(transcript, state) {
  let gap = transcript.querySelector(".chat-transcript-window-gap");
  if (!state.windowDisplaced || state.pages.length < 2) {
    gap?.remove();
    return;
  }
  if (!gap) {
    gap = el(
      "div",
      { className: "chat-transcript-window-gap", role: "status" },
      "Newer history was unloaded to keep this chat responsive. "
        + "Jump to latest to restore the live window.",
    );
  }
  const livePage = state.pages.at(-1);
  const liveNode = livePage.itemIds
    .map((id) => state.nodes.get(id))
    .find(Boolean);
  transcript.insertBefore(gap, liveNode || null);
}

function chatFlushTranscript(
  transcript,
  state,
  conversation,
  retry,
  reconcile,
  loadOlder,
  shouldFollow,
  onPosition,
) {
  const previousTop = transcript.scrollTop;
  const followTail = shouldFollow();
  const anchor = state.pendingPrepend
    ? [...transcript.children].find((node) =>
      node.classList?.contains("chat-bubble")
        && node.offsetTop + node.offsetHeight >= previousTop)
    : null;
  const anchorOffset = anchor ? anchor.offsetTop - previousTop : 0;
  if (state.fullBuild) {
    state.nodes.clear();
    const nodes = [];
    const banner = chatTranscriptBanner(state);
    const reconcileBanner = chatReconcileBanner(state, reconcile);
    if (banner) nodes.push(banner);
    if (reconcileBanner) nodes.push(reconcileBanner);
    for (const id of state.order) {
      const item = state.items.get(id);
      const node = chatTranscriptItemNode(item, conversation, retry);
      state.nodes.set(id, node);
      nodes.push(node);
    }
    if (!state.order.length) {
      nodes.push(el(
        "div",
        { className: "chat-empty" },
        `Start a conversation with ${conversation.shell.display_name}.`,
      ));
    }
    transcript.replaceChildren(...nodes);
    state.fullBuild = false;
    state.dirty.clear();
    state.moved.clear();
  } else {
    for (const id of state.evicted) {
      state.nodes.get(id)?.remove();
      state.nodes.delete(id);
    }
    state.evicted.clear();
    if (state.order.length && state.nodes.size === 0)
      transcript.querySelector(".chat-empty")?.remove();
    // Placed from the end: each new or moved node goes straight before the
    // node that follows it in order, which is already where it belongs, so a
    // batch of moves (two steered messages read in one frame) cannot place
    // one against a node that is itself about to move.
    const tail = transcript.querySelector(
      ".chat-working-indicator, .chat-waiting-indicator");
    let following = null;
    for (let index = state.order.length - 1; index >= 0; index -= 1) {
      const id = state.order[index];
      let node = state.nodes.get(id);
      if (state.dirty.has(id) || state.moved.has(id)) {
        const item = state.items.get(id);
        const drawn = Boolean(node);
        if (!drawn) {
          node = chatTranscriptItemNode(item, conversation, retry);
          state.nodes.set(id, node);
        } else {
          chatUpdateTranscriptNode(node, item, retry, conversation);
        }
        // A drawn item whose order changed moves with it, so the page reads
        // in the order the API gives.
        if (!drawn || state.moved.has(id))
          transcript.insertBefore(node, following || tail || null);
      }
      if (node) following = node;
    }
    state.dirty.clear();
    state.moved.clear();
  }
  chatUpdateTranscriptHistoryControl(transcript, state, loadOlder);
  chatUpdateTranscriptWindowGap(transcript, state);
  transcript.dataset.conversationState = conversation.state || "idle";
  chatPaintTranscriptTail(transcript);
  transcript.scrollTop = followTail
    ? transcript.scrollHeight
    : anchor?.isConnected ? anchor.offsetTop - anchorOffset : previousTop;
  state.pendingPrepend = false;
  onPosition();
}

async function chatRenderOpen(
  host, initialConversation, initialSnapshot, readSignal,
  onWakeDelivered = null,
) {
  const generation = chatRenderGeneration;
  let harnessStatus = null;
  let availabilityPending = true;
  let availabilityError = null;
  let conversation = initialConversation;
  let transcriptState = chatCreateTranscriptState(initialSnapshot);
  let messages = [...transcriptState.items.values()]
    .filter((item) => item.kind === "user")
    .map((item) => ({
      message_id: item.message_id,
      message_kind: "prompt",
      body: item.text,
      state: item.state,
      created_at: item.created_at,
      completed_at: item.completed_at,
    }));
  conversation = {
    ...conversation,
    version: initialSnapshot.controls.conversation_version,
    state: initialSnapshot.controls.conversation_state,
    close_requested_at: initialSnapshot.controls.close_requested_at,
    active_run_id: initialSnapshot.controls.active_run_id,
    // The snapshot is the single-chat read: it carries the meter, the
    // compact button's state and the cold-return settings, which a
    // conversation taken from the history list does not.
    context: initialSnapshot.context
      ? { ...initialSnapshot.context } : conversation.context,
    compaction: initialSnapshot.controls.compaction || conversation.compaction,
    cold_return: chatColdReturnClock(
      initialSnapshot.cold_return, Date.now(), conversation.cold_return),
  };
  // The page keeps what only the transcript snapshot and the live stream
  // report (the meter, the last model activity and the server's clock) when
  // a conversation read replaces the object.
  const adoptConversation = (next) => {
    const previous = conversation;
    conversation = {
      ...next,
      context: previous.context,
      compaction: chatKeepCompactionRequest(
        next.compaction, previous.compaction),
      cold_return: {
        ...(previous.cold_return || {}),
        ...(next.cold_return || {}),
      },
    };
  };
  let streamStatus = "connecting";
  const onStreamState = (value) => {
    streamStatus = value;
    updateStreamStatus();
  };
  let stopRequest = null;
  let compactRequest = null;
  // The cold-return notice is latched when the operator opens or returns to
  // the chat, and dismissed by sending, compacting or "Continue here".
  let coldReturnShown = false;
  let coldReturnDismissedFor = null;
  let uploading = 0;
  let reconcilePromise = null;
  let reconcileFailures = 0;
  // The stream events seen while a fresh transcript read is in flight, by
  // sequence; null when no read is.
  let replay = null;
  let replayOverflow = false;
  let currentMode = CHAT_MODES.includes(chatRouteMode) ? chatRouteMode : "chat";

  const header = el("div", { className: "chat-pane-head" });
  const title = el("div", { className: "chat-pane-title" });
  const modeSwitch = el("div", {
    className: "chat-mode-switch",
    role: "tablist",
    ariaLabel: "Conversation mode",
  });
  const chatModeButton = el("button", {
    type: "button",
    role: "tab",
    textContent: "Chat",
  });
  const diffModeButton = el("button", {
    type: "button",
    role: "tab",
    textContent: "Diff",
  });
  modeSwitch.append(chatModeButton, diffModeButton);
  const queueState = el("span", { className: "chat-queue-state", hidden: true });
  const actions = el("div", { className: "chat-actions" });
  const transcriptHost = el("div", { className: "chat-transcript-host" });
  const reviewHost = el("div", { className: "chat-review-host", hidden: true });
  const transcript = el("div", { className: "chat-transcript" });
  const jumpToLatest = el("button", {
    className: "chat-jump-latest",
    type: "button",
    title: "Jump to latest",
    ariaLabel: "Jump to latest message",
    textContent: "↓",
    hidden: true,
  });
  transcriptHost.append(transcript, jumpToLatest);
  let followTranscriptTail = true;
  const updateTranscriptFollow = () => {
    if (currentMode !== "chat") return;
    followTranscriptTail = chatTranscriptAtBottom(transcript);
    jumpToLatest.hidden = followTranscriptTail;
  };
  transcript.onscroll = updateTranscriptFollow;
  jumpToLatest.onclick = async () => {
    if (transcriptState.windowDisplaced) {
      await reconcileTranscript(true);
      for (let page = 1; page < CHAT_TRANSCRIPT_MAX_PAGES; page += 1) {
        if (!transcriptState.olderCursor || transcriptState.olderError) break;
        await loadOlder();
      }
    }
    transcript.scrollTop = transcript.scrollHeight;
    updateTranscriptFollow();
  };
  const composer = el("textarea", {
    className: "chat-composer-input",
    placeholder: "Message this shell…",
    rows: 3,
  });
  const imageAttachments = [];
  let nextImageNumber = 1;
  const attachmentChips = el("div", {
    className: "chat-attachment-chips", hidden: true,
    role: "group", ariaLabel: "Attached images",
  });
  const renderAttachmentChips = () => {
    attachmentChips.hidden = imageAttachments.length === 0;
    attachmentChips.replaceChildren(...imageAttachments.map((attachment) => {
      const remove = el("button", {
        className: "chat-attachment-remove", type: "button",
        title: `Remove ${attachment.name}`,
        ariaLabel: `Remove ${attachment.name}`, textContent: "✕",
      });
      remove.onclick = () => {
        imageAttachments.splice(imageAttachments.indexOf(attachment), 1);
        renderAttachmentChips();
        composer.focus();
      };
      return el("span", { className: "chat-attachment-chip" },
        el("span", { className: "chat-attachment-name" }, attachment.name), remove);
    }));
  };
  const clearImageAttachments = () => {
    imageAttachments.length = 0;
    nextImageNumber = 1;
    renderAttachmentChips();
  };
  const send = el("button", { className: "act primary", type: "button", textContent: "Send" });
  const stop = el("button", {
    className: "act danger chat-stop",
    type: "button",
    textContent: "Stop",
    title: "Interrupt the active turn",
  });
  const headerStop = el("button", {
    className: "act danger chat-stop-header",
    type: "button",
    textContent: "Stop",
    title: "Interrupt the active turn",
    hidden: true,
  });
  const pending = el("div", { className: "chat-pending", hidden: true });
  // Bottom left of the composer: the context meter. The left group is also
  // where the manual compact button belongs (spec #272).
  const contextMeter = el("div", {
    className: "chat-context-meter", hidden: true, role: "status",
  });
  const composeLeft = el("div", { className: "chat-compose-left" }, contextMeter);
  // The manual compact button, beside the meter. Hidden until the chat has
  // a session a supported harness can compact.
  const compact = el("button", {
    className: "act chat-compact", type: "button", textContent: "Compact",
    hidden: true, disabled: true,
  });
  composeLeft.append(compact);
  // The cold-return notice: one line above the composer, never in its way.
  const coldReturnText = el("span", { className: "chat-cold-return-text" });
  const coldCompact = el("button", {
    className: "act", type: "button", textContent: "Compact now",
    title: CHAT_COMPACT_TOOLTIP,
  });
  const coldContinue = el("button", {
    className: "act", type: "button", textContent: "Continue here",
    title: "Keep this chat and dismiss this notice.",
  });
  const coldNewChat = el("button", {
    className: "act", type: "button", textContent: "New chat",
    title: "Close this chat and start a new one. "
      + "Only control-plane state carries over.",
  });
  const coldReturn = el("div", {
    className: "chat-cold-return", hidden: true, role: "status",
  }, coldReturnText, coldCompact, coldContinue, coldNewChat);
  const unavailable = el("div", {
    className: "chat-harness-unavailable",
    hidden: true,
  });
  const availabilityRetry = el("button", {
    className: "act",
    type: "button",
    textContent: "Retry availability check",
    hidden: true,
  });
  const composerRow = el("div", { className: "chat-composer" },
    unavailable, availabilityRetry, coldReturn,
    el("div", { className: "chat-composer-field" }, composer, attachmentChips),
    el("div", { className: "chat-compose-actions" },
      composeLeft, pending, send, stop));
  const reviewWorkspace = chatReviewWorkspace(reviewHost, conversation);
  const updateStreamStatus = () => {
    const connected = streamStatus === "connected";
    const connectionLabel = connected
      ? "Connected"
      : streamStatus === "reconnecting" ? "Reconnecting" : "Connecting";
    transcriptHost.title = `Connection: ${connectionLabel}`;
    transcriptHost.setAttribute(
      "aria-label",
      `Conversation transcript; connection ${connectionLabel.toLowerCase()}`,
    );
    transcriptHost.classList.toggle("stream-disconnected", !connected);
  };

  const retry = async (text) => {
    clearImageAttachments();
    composer.value = text;
    composer.focus();
    await submit();
  };
  async function loadOlder(recovering = false) {
    const pageState = transcriptState;
    const cursor = pageState.olderCursor;
    if (!cursor || pageState.olderLoading) return;
    pageState.olderLoading = true;
    pageState.olderError = null;
    scheduleTranscript();
    let liveOverlap = null;
    try {
      const snapshot = await chatRead(
        `/conversations/${conversation.conversation_id}/transcript`
          + `?cursor=${encodeURIComponent(cursor)}`,
        readSignal,
      );
      if (readSignal.aborted || generation !== chatRenderGeneration
          || transcriptState !== pageState
          || pageState.olderCursor !== cursor) return;
      chatMergeOlderTranscriptPage(pageState, snapshot);
    } catch (error) {
      if (!readSignal.aborted && generation === chatRenderGeneration
          && transcriptState === pageState
          && pageState.olderCursor === cursor) {
        if (error.liveOverlap && recovering !== true) liveOverlap = error;
        else pageState.olderError = error;
      }
    } finally {
      if (generation === chatRenderGeneration
          && transcriptState === pageState)
        pageState.olderLoading = false;
      if (!readSignal.aborted) scheduleTranscript();
    }
    if (!liveOverlap) return;
    // The page repeats an item this window received live: a reply that went
    // live after the window was read, owned by an older prompt (a PR notice
    // that waited while later messages joined the turn). A fresh window
    // shows it with that prompt and its cursor skips it; the window then
    // reloads as many older pages as it held. Once per request, bounded by
    // the window: a second overlap is shown as an error to retry.
    const wanted = Math.min(CHAT_TRANSCRIPT_MAX_PAGES, pageState.pages.length + 1);
    await reconcileTranscript(true);
    if (readSignal.aborted || generation !== chatRenderGeneration) return;
    if (transcriptState === pageState) {
      pageState.olderError = liveOverlap;
      scheduleTranscript();
      return;
    }
    while (transcriptState.pages.length < wanted && transcriptState.olderCursor
        && !transcriptState.olderError) {
      const state = transcriptState;
      const loaded = state.pages.length;
      await loadOlder(true);
      if (transcriptState !== state || state.pages.length === loaded) break;
    }
  }
  const flushTranscript = () => chatFlushTranscript(
    transcript,
    transcriptState,
    conversation,
    retry,
    () => reconcileTranscript(true),
    loadOlder,
    () => followTranscriptTail,
    updateTranscriptFollow,
  );
  const scheduleTranscript = () => {
    if (readSignal.aborted || generation !== chatRenderGeneration) return;
    if (currentMode !== "chat") {
      transcriptState.hiddenDirty = true;
      return;
    }
    if (transcriptState.frame !== null) return;
    transcriptState.frame = requestAnimationFrame(() => {
      transcriptState.frame = null;
      if (readSignal.aborted || generation !== chatRenderGeneration) return;
      transcriptState.hiddenDirty = false;
      flushTranscript();
    });
  };
  const installSnapshot = (snapshot) => {
    if (snapshot.conversation_id !== conversation.conversation_id)
      throw new Error("Transcript conversation identity changed.");
    if (transcriptState.frame !== null)
      cancelAnimationFrame(transcriptState.frame);
    transcriptState = chatCreateTranscriptState(snapshot);
    messages = [...transcriptState.items.values()]
      .filter((item) => item.kind === "user")
      .map((item) => ({
        message_id: item.message_id,
        message_kind: "prompt",
        body: item.text,
        state: item.state,
        created_at: item.created_at,
        completed_at: item.completed_at,
      }));
    conversation.version = snapshot.controls.conversation_version;
    conversation.state = snapshot.controls.conversation_state;
    conversation.close_requested_at = snapshot.controls.close_requested_at;
    conversation.active_run_id = snapshot.controls.active_run_id;
    conversation.compaction = chatKeepCompactionRequest(
      snapshot.controls.compaction, conversation.compaction);
    // Only the newest page carries the meter; an older page leaves it be.
    if (snapshot.context) conversation.context = { ...snapshot.context };
    conversation.cold_return = chatColdReturnClock(
      snapshot.cold_return, Date.now(), conversation.cold_return);
  };
  // An event that arrives while the read is in flight, or that sent for it
  // (a gap ahead of the last one applied), may be newer than the snapshot the
  // read returns: it is kept to replay.
  const holdForReplay = (event) => {
    const sequence = Number(event.sequence);
    if (!replay || !Number.isFinite(sequence) || replay.has(sequence)) return;
    if (replay.size >= CHAT_RECONCILE_REPLAY_MAX) replayOverflow = true;
    else replay.set(sequence, event);
  };
  const receiveEvent = (event) => {
    holdForReplay(event);
    reduceEvent(event);
    holdForReplay(event);
  };
  const reconcileTranscript = async (manual = false) => {
    if (manual) reconcileFailures = 0;
    if (reconcilePromise || (!manual && reconcileFailures >= 2))
      return reconcilePromise;
    const request = chatRead(
      `/conversations/${conversation.conversation_id}/transcript`,
      readSignal,
    );
    reconcilePromise = request;
    replay = new Map();
    replayOverflow = false;
    let held = null;
    let overflow = false;
    try {
      const snapshot = await request;
      if (readSignal.aborted || generation !== chatRenderGeneration) return;
      held = replay;
      overflow = replayOverflow;
      replay = null;
      installSnapshot(snapshot);
      reconcileFailures = 0;
      transcriptState.reconcileError = null;
      paint();
    } catch (error) {
      if (readSignal.aborted || generation !== chatRenderGeneration) return;
      reconcileFailures += 1;
      transcriptState.reconcileError = error;
      transcriptState.fullBuild = true;
      if (currentMode === "chat") scheduleTranscript();
    } finally {
      if (reconcilePromise === request) {
        reconcilePromise = null;
        replay = null;
      }
    }
    if (!held) return null;
    // What the stream delivered past the snapshot carries on from it, in
    // order: a reply finished while the read was in flight still shows, and
    // its turn still settles. Too many to hold: the stream resumes from the
    // snapshot instead.
    const through = transcriptState.throughSequence;
    if (overflow)
      chatOpenStream(conversation.conversation_id, generation, through,
        receiveEvent, onStreamState);
    else
      for (const sequence of [...held.keys()].sort((x, y) => x - y))
        if (sequence > through) receiveEvent(held.get(sequence));
    return null;
  };
  const setMode = (mode) => {
    currentMode = CHAT_MODES.includes(mode) ? mode : "chat";
    chatRouteMode = currentMode;
    document.body.classList.toggle("chat-diff-view", currentMode === "diff");
    transcriptHost.hidden = currentMode !== "chat";
    composerRow.hidden = currentMode !== "chat";
    reviewHost.hidden = currentMode !== "diff";
    chatModeButton.classList.toggle("active", currentMode === "chat");
    diffModeButton.classList.toggle("active", currentMode === "diff");
    chatModeButton.setAttribute("aria-selected", String(currentMode === "chat"));
    diffModeButton.setAttribute("aria-selected", String(currentMode === "diff"));
    reviewWorkspace.setMode(currentMode);
    if (currentMode === "chat" && transcriptState.hiddenDirty)
      scheduleTranscript();
  };
  const selectMode = (mode) => {
    if (mode === currentMode) return;
    history.pushState(
      null,
      "",
      `#${chatModeHash(
        conversation.shell.shortname,
        conversation.conversation_id,
        mode,
      )}`,
    );
    routeFromHash();
  };
  chatModeButton.onclick = () => selectMode("chat");
  diffModeButton.onclick = () => selectMode("diff");
  const renameConversation = async () => {
    const value = (prompt("Conversation title", conversation.title || "") || "").trim();
    if (!value) return;
    try {
      adoptConversation(
        await chatApi(`/conversations/${conversation.conversation_id}`,
          "PATCH", { version: conversation.version, title: value }));
      paint();
    } catch (error) { toast(`${error.code}: ${error.message}`); refresh(); }
  };
  // Latch the cold-return notice when the operator opens or returns to a
  // large idle chat. It stays until it is dismissed; it never blocks a send.
  const checkColdReturn = () => {
    if (coldReturnShown || document.hidden) return;
    const lastActivity = conversation.cold_return?.last_model_activity_at;
    if (lastActivity && coldReturnDismissedFor === lastActivity) return;
    if (!chatColdReturnDue(conversation, Date.now())) return;
    coldReturnShown = true;
    paint();
  };
  const dismissColdReturn = () => {
    coldReturnShown = false;
    coldReturnDismissedFor
      = conversation.cold_return?.last_model_activity_at || null;
  };
  const paint = () => {
    const rename = el("button", {
      className: "chat-title-button",
      type: "button",
      title: "Rename conversation",
      textContent: chatConversationName(conversation),
    });
    rename.onclick = renameConversation;
    title.replaceChildren(
      el("h2", {}, chatHeaderLabel(conversation)),
      el("div", { className: "chat-conversation-line" },
        el("span", {}, chatStartedLabel(conversation)),
        el("span", { className: "chat-context-separator" }, " | "),
        rename));
    const queued = chatQueuedCount(messages);
    queueState.hidden = queued === 0;
    queueState.textContent = `${queued} queued`;
    chatPaintContextMeter(
      contextMeter, conversation.context, conversation.route?.harness);
    const compactState = chatCompactButtonState(
      conversation, Boolean(compactRequest));
    compact.hidden = !compactState.visible;
    compact.disabled = compactState.disabled;
    compact.textContent = compactState.label;
    compact.title = compactState.title;
    // The notice is a suggestion for an idle chat. Sending a message or
    // requesting a compaction puts the chat to work, and that dismisses it.
    if (coldReturnShown && (
      !chatColdReturnable(conversation) || compactState.pending))
      dismissColdReturn();
    coldReturn.hidden = !coldReturnShown;
    if (coldReturnShown) {
      coldReturnText.textContent = chatColdReturnText(conversation);
      coldCompact.hidden = !compactState.visible;
      coldCompact.disabled = compactState.disabled;
    }
    updateStreamStatus();
    const closed = conversation.state === "closed";
    const closing = !closed && Boolean(conversation.close_requested_at);
    const sprintScoped = conversation.scope === "sprint";
    // An engine-managed chat is not the operator's to close and replace.
    coldNewChat.hidden = sprintScoped || !chatNewChatAction;
    // Managed = the owning sprint is still armed/paused; close stays engine-
    // owned only for that window. Reopen is scope-blocked server-side forever.
    const sprintManaged = Boolean(conversation.sprint_managed);
    const reopenable = closed && !sprintScoped;
    const unavailableReason = availabilityPending
      ? "Checking harness availability…"
      : availabilityError ? "Harness availability could not be checked."
      : chatOpenHarnessUnavailableReason(conversation, harnessStatus);
    unavailable.hidden = !unavailableReason;
    unavailable.textContent = unavailableReason || "";
    availabilityRetry.hidden = !availabilityError;
    availabilityRetry.disabled = availabilityPending;
    availabilityRetry.title = availabilityError?.message || "";
    composer.disabled = Boolean(unavailableReason)
      || closing || (closed && !reopenable);
    send.disabled = Boolean(unavailableReason)
      || closing || (closed && !reopenable) || uploading > 0;
    // A lingering child is still working even though the turn reads finished,
    // so Stop stays the way out of it.
    const lingering = Boolean(conversation.process?.lingering);
    stop.disabled = (conversation.state !== "running" && !lingering)
      || closing || Boolean(stopRequest);
    stop.textContent = stopRequest ? "Stopping…" : "Stop";
    headerStop.disabled = stop.disabled;
    headerStop.textContent = stop.textContent;
    headerStop.hidden = currentMode !== "diff";
    close.hidden = sprintManaged;
    close.disabled = sprintManaged || closed || closing;
    close.textContent = closing ? "Closing…" : "Close";
    composer.placeholder = unavailableReason
      ? `This harness is unavailable — ${unavailableReason}.`
      : closed
      ? (reopenable
        ? "This conversation is closed — send a message to reopen it."
        : "This conversation is closed.")
      : closing ? "Stopping work and closing…"
      : lingering
      ? "Working in background"
      : "Message this shell…";
    scheduleTranscript();
  };
  const checkHarnessAvailability = async () => {
    availabilityPending = true;
    availabilityError = null;
    paint();
    try {
      const defaults = await chatRead("/flavor-defaults", readSignal);
      if (readSignal.aborted || generation !== chatRenderGeneration) return;
      harnessStatus = defaults.harness_status?.[conversation.route?.harness];
      if (!harnessStatus)
        throw new Error("Harness availability could not be confirmed.");
    } catch (error) {
      if (readSignal.aborted || generation !== chatRenderGeneration) return;
      availabilityError = error;
    }
    availabilityPending = false;
    paint();
  };
  availabilityRetry.onclick = checkHarnessAvailability;
  const refresh = () => chatRefreshConversation(
    conversation.conversation_id,
    generation,
    (next, nextMessages) => {
      adoptConversation(next);
      messages = nextMessages;
      for (const message of nextMessages) {
        const item = transcriptState.items.get(
          `message:${message.message_id}`);
        if (!item || item.state === message.state) continue;
        item.state = message.state;
        item.completed_at = message.completed_at;
        transcriptState.dirty.add(item.item_id);
      }
      paint();
    });

  const analytics = el("button", { className: "act", type: "button", textContent: "Analytics" });
  analytics.onclick = () => {
    anFilters.harness = conversation.route.harness || "";
    anFilters.model = conversation.route.model || "";
    location.hash = "analytics";
  };
  const close = el("button", {
    className: "act danger",
    type: "button",
    textContent: "Close",
  });
  close.onclick = async () => {
    if (close.disabled) return;
    close.disabled = true;
    close.textContent = "Closing…";
    try {
      const latest = await chatApi(
        `/conversations/${conversation.conversation_id}`);
      if (latest.state === "closed") {
        conversation = latest;
        clearImageAttachments();
        paint();
        return;
      }
      conversation = await chatApi(`/conversations/${conversation.conversation_id}`,
        "PATCH", { version: latest.version, state: "closed" });
      clearImageAttachments();
      paint();
    } catch (error) { toast(`${error.code}: ${error.message}`); refresh(); }
  };
  actions.append(analytics, close);
  actions.insertBefore(headerStop, close);
  header.append(title, queueState, actions);
  header.insertBefore(modeSwitch, queueState);

  async function submit() {
    const text = [composer.value.trim(),
      ...imageAttachments.map(({ path }) => `[image: ${path}]`)]
      .filter(Boolean).join(" ");
    if (!text || send.disabled) return;
    if (!chatPendingSend || chatPendingSend.text !== text
        || chatPendingSend.conversationId !== conversation.conversation_id) {
      chatPendingSend = {
        conversationId: conversation.conversation_id,
        text,
        key: requestKey(),
      };
    }
    send.disabled = true;
    pending.hidden = false;
    pending.textContent = "sending…";
    try {
      const result = await chatWithShellRelease(() => chatApi(
        `/conversations/${conversation.conversation_id}/messages`,
        "POST", { text }, chatPendingSend.key));
      if (!messages.some((item) => item.message_id === result.message.message_id))
        messages.push(result.message);
      const userItemId = `message:${result.message.message_id}`;
      if (!transcriptState.items.has(userItemId)) {
        transcriptState.items.set(userItemId, {
          item_id: userItemId,
          kind: "user",
          order_sequence: transcriptState.lastSequence + 1,
          message_id: result.message.message_id,
          run_id: null,
          created_at: result.message.created_at,
          text,
          state: result.message.state,
          completed_at: result.message.completed_at,
          text_truncated: false,
        });
        chatTrackLiveTranscriptItem(transcriptState, userItemId, true);
        transcriptState.dirty.add(userItemId);
      }
      chatPendingSend = null;
      composer.value = "";
      clearImageAttachments();
      pending.hidden = true;
      if (conversation.state !== "running") conversation.state = "queued";
      conversation.closed_at = null;
      conversation.close_requested_at = null;
      paint();
      refresh();
      wakeSessionWatch();   // a closed event stream is retried now, not at its next slot
    } catch (error) {
      pending.hidden = false;
      pending.textContent = `${error.code} — retry keeps this exact send`;
      toast(`${error.code}: ${error.message}`);
    } finally { paint(); }
  }
  send.onclick = submit;
  stop.onclick = async () => {
    if (conversation.state !== "running" && !conversation.process?.lingering)
      return;
    if (!stopRequest) stopRequest = { key: requestKey() };
    paint();
    try {
      await chatApi(
        `/conversations/${conversation.conversation_id}/interruptions`,
        "POST", {}, stopRequest.key);
    } catch (error) {
      stopRequest = null;
      toast(`${error.code}: ${error.message}`);
      refresh();
      paint();
    }
  };
  headerStop.onclick = () => stop.click();
  // The manual compact request. One press is one request: further clicks
  // are ignored until the server answers, and the server refuses a second
  // request while one is pending. The result arrives on the event stream as
  // the marker, an error line or the not-reported notice; a refusal of the
  // request itself is told at once.
  const requestCompaction = async () => {
    if (compactRequest
        || chatCompactButtonState(conversation, false).disabled) return;
    compactRequest = { key: requestKey() };
    paint();
    try {
      const result = await chatApi(
        `/conversations/${conversation.conversation_id}/compactions`,
        "POST", {}, compactRequest.key);
      conversation.compaction = {
        ...(conversation.compaction || {}),
        pending: true,
        message_id: result.compaction?.message_id ?? null,
      };
      if (conversation.state !== "running") conversation.state = "queued";
      refresh();
      wakeSessionWatch();
    } catch (error) {
      toast(`${error.code}: ${error.message}`);
      refresh();
    } finally {
      compactRequest = null;
      paint();
    }
  };
  compact.onclick = requestCompaction;
  coldCompact.onclick = requestCompaction;
  coldContinue.onclick = () => {
    dismissColdReturn();
    paint();
    composer.focus();
  };
  coldNewChat.onclick = () => {
    if (!chatNewChatAction) return;
    if (!confirm("Close this chat and start a new one? "
        + "Only control-plane state carries over: anything that exists "
        + "only in this chat is left behind.")) return;
    dismissColdReturn();
    paint();
    chatNewChatAction();
  };
  // Dropped or pasted files upload to the engine host's shared/chat-uploads
  // and enter the sent message as a plain path, so every harness reads them alike
  // and the bytes ride whatever origin serves this page (tunnel included).
  // The API decides what is accepted; only images are resized here.
  async function uploadFiles(files) {
    const picked = [...files];
    if (!picked.length || composer.disabled) return;
    uploading += 1;
    pending.hidden = false;
    pending.textContent = "uploading file…";
    paint();
    let current = picked[0];
    try {
      for (const file of picked) {
        current = file;
        const body = file.type.startsWith("image/") ? await chatFitImage(file) : file;
        const { path, kind } = await chatApi(
          `/conversations/${conversation.conversation_id}/uploads`
            + `?name=${encodeURIComponent(file.name || "")}`,
          "POST", body);
        if (kind === "image") {
          imageAttachments.push({ path, name: `image ${nextImageNumber++}` });
          renderAttachmentChips();
          continue;
        }
        const at = composer.selectionEnd ?? composer.value.length;
        const before = composer.value.slice(0, at);
        const gap = before && !/\s$/.test(before) ? " " : "";
        composer.value = `${before}${gap}[file: ${path}] ${composer.value.slice(at)}`;
      }
      pending.hidden = true;
    } catch (error) {
      pending.textContent = `${error.code} — ${current.name || "file"} not uploaded`;
      toast(`${error.code}: ${error.message}`);
    } finally {
      uploading -= 1;
      composer.focus();
      paint();
    }
  }
  const hasFiles = (event) => [...(event.dataTransfer?.types || [])].includes("Files");
  composerRow.ondragover = (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    composerRow.classList.add("drop-target");
  };
  composerRow.ondragleave = (event) => {
    if (!composerRow.contains(event.relatedTarget)) composerRow.classList.remove("drop-target");
  };
  composerRow.ondrop = (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    composerRow.classList.remove("drop-target");
    uploadFiles(event.dataTransfer.files);
  };
  composer.onpaste = (event) => {
    const files = [...(event.clipboardData?.files || [])];
    if (!files.length) return;
    event.preventDefault();
    uploadFiles(files);
  };
  composer.onkeydown = (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      submit();
    }
  };
  host.replaceChildren(header, transcriptHost, reviewHost, composerRow);
  chatModeController = {
    shell: conversation.shell.shortname,
    conversationId: conversation.conversation_id,
    setMode: (mode) => {
      setMode(mode);
      paint();
    },
  };
  setMode(currentMode);
  paint();
  const activityLabel = (event) => {
    const payload = event.payload || {};
    if (event.event_type === "context.compacted")
      return chatCompactionLabel(payload, conversation.route?.harness);
    if (event.event_type === "compaction.failed")
      return chatCompactionFailedLabel(payload);
    if (event.event_type === "compaction.not_reported")
      return chatCompactionNotReportedLabel();
    if (event.event_type === "message.reground") return chatRegroundLabel();
    if (event.event_type === "message.steer.failed")
      return "Not confirmed in the running turn — this message was not resent";
    if (event.event_type === "run.process.ended") return payload.label || "Turn process ended";
    if (event.event_type === "permission.requested")
      return "Waiting for permission";
    if (event.event_type === "input.requested") return "Waiting for input";
    if (event.event_type === "run.interrupted") return "Turn interrupted";
    if (event.event_type === "run.unknown")
      return "Turn outcome could not be proven";
    return payload.error
      ? `Turn failed — ${payload.error}`
      : "Turn failed";
  };
  const reduceEvent = (event) => {
    const sequence = Number(event.sequence);
    if (!Number.isFinite(sequence) || sequence <= transcriptState.lastSequence)
      return;
    if (sequence !== transcriptState.lastSequence + 1) {
      reconcileTranscript();
      return;
    }
    const type = event.event_type;
    const message = messages.find(
      (item) => item.message_id === event.message_id);
    const userItem = event.message_id == null
      ? null
      : transcriptState.items.get(`message:${event.message_id}`);
    const boundary = [
      "tool.started",
      "tool.completed",
      "permission.requested",
      "input.requested",
      "message.steered",
    ].includes(type);
    // Events of the manual compact request's own run. It is not a turn: it
    // drives the chat's state like one, but shows nothing of its own. Its
    // result is the marker, the error line or the not-reported notice.
    const compactionRun = event.message_id != null
      && event.message_id === conversation.compaction?.message_id;

    if (boundary && event.run_id != null) {
      const previousAnchor = transcriptState.assistantAnchors.get(event.run_id)
        || 0;
      if (sequence <= previousAnchor) {
        reconcileTranscript();
        return;
      }
      transcriptState.assistantAnchors.set(event.run_id, sequence);
      transcriptState.assistantSegments.delete(event.run_id);
    }

    if (type === "message.accepted") {
      if (!userItem) {
        reconcileTranscript();
        return;
      }
      userItem.order_sequence = sequence;
      userItem.state = "queued";
      transcriptState.order.sort(
        chatTranscriptCompare(transcriptState.items));
      transcriptState.moved.add(userItem.item_id);
      transcriptState.dirty.add(userItem.item_id);
    } else if (type === "message.steered") {
      // The running turn took this queued message: it moves to where the
      // turn took it and ends with that turn (decision #496).
      if (!userItem) {
        reconcileTranscript();
        return;
      }
      userItem.order_sequence = sequence;
      userItem.state = "running";
      if (message) message.state = "running";
      transcriptState.order.sort(
        chatTranscriptCompare(transcriptState.items));
      transcriptState.moved.add(userItem.item_id);
      transcriptState.dirty.add(userItem.item_id);
    } else if (type === "assistant.delta") {
      if (typeof event.payload?.text !== "string") {
        reconcileTranscript();
        return;
      }
      const runId = event.run_id;
      if (runId == null || runId !== conversation.active_run_id) {
        reconcileTranscript();
        return;
      }
      const segment = event.payload?.segment === "reasoning"
        ? "reasoning" : "answer";
      let anchor = transcriptState.assistantAnchors.get(runId) || 0;
      const previousSegment = transcriptState.assistantSegments.get(runId);
      if (previousSegment && previousSegment !== segment) {
        anchor = sequence;
        transcriptState.assistantAnchors.set(runId, anchor);
      }
      transcriptState.assistantSegments.set(runId, segment);
      const itemId = `run:${runId}:assistant:${anchor}`;
      let assistant = transcriptState.items.get(itemId);
      if (assistant && (assistant.message_id !== event.message_id
          || assistant.run_id !== runId
          || Number(assistant.segment_anchor_sequence) !== anchor)) {
        reconcileTranscript();
        return;
      }
      const created = !assistant;
      if (created) {
        assistant = {
          item_id: itemId,
          kind: "assistant",
          order_sequence: sequence,
          message_id: event.message_id,
          run_id: runId,
          created_at: event.created_at,
          text: "",
          outcome: null,
          segment,
          segment_anchor_sequence: anchor,
          first_sequence: sequence,
          last_sequence: sequence,
          context_tokens: null,
          text_truncated: false,
        };
        transcriptState.items.set(itemId, assistant);
        chatTrackLiveTranscriptItem(transcriptState, itemId);
      }
      // A page read after this event (an older page loaded while a resumed
      // stream catches up) already carries its text: only later text is new.
      if (created || !(Number(assistant.last_sequence) >= sequence)) {
        assistant.text += event.payload?.text || "";
        assistant.last_sequence = sequence;
        transcriptState.dirty.add(itemId);
      }
    } else if (type === "usage") {
      const runId = event.run_id;
      const assistant = [...transcriptState.order].reverse()
        .map((itemId) => transcriptState.items.get(itemId))
        .find((item) => item?.kind === "assistant" && item.run_id === runId);
      const contextTokens = event.payload?.context_tokens;
      if (assistant && Number.isSafeInteger(contextTokens) && contextTokens >= 0) {
        assistant.context_tokens = contextTokens;
        assistant.context_measured = event.payload?.scope === "request";
        transcriptState.dirty.add(assistant.item_id);
      }
    } else if (type === "compaction.requested") {
      conversation.compaction = {
        ...(conversation.compaction || {}),
        pending: true,
        message_id: event.message_id ?? null,
      };
      if (conversation.state !== "running") conversation.state = "queued";
    } else if (compactionRun) {
      // Nothing of the request's own run is shown.
    } else if ([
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
    ].includes(type) && !transcriptState.items.has(`event:${sequence}`)) {
      // An activity line a loaded page already shows stays on that page.
      const itemId = `event:${sequence}`;
      const activity = {
        item_id: itemId,
        kind: "activity",
        order_sequence: sequence,
        message_id: event.message_id,
        run_id: event.run_id,
        created_at: event.created_at,
        activity_type: type,
        label: activityLabel(event),
        sequence,
      };
      if (type === "context.compacted")
        activity.compaction = {
          trigger: ["auto", "manual"].includes(event.payload?.trigger)
            ? event.payload.trigger : "unknown",
          cause: CHAT_COMPACTION_CAUSES.includes(event.payload?.cause)
            ? event.payload.cause : null,
          tokens_before: chatTokenCount(event.payload?.tokens_before),
          tokens_after: chatTokenCount(event.payload?.tokens_after),
          // The trigger a threshold compaction was made at, as the server's
          // projection carries it.
          trigger_tokens: chatTokenCount(event.payload?.trigger_tokens),
        };
      transcriptState.items.set(itemId, activity);
      chatTrackLiveTranscriptItem(transcriptState, itemId);
      transcriptState.dirty.add(itemId);
    }

    if (type === "usage" || type === "context.compacted") {
      // The model answered: this is the chat's last model activity.
      if (conversation.cold_return && event.created_at)
        conversation.cold_return.last_model_activity_at = event.created_at;
      conversation.context ||= {
        context_tokens: null, context_window: null, measured_at: null,
      };
      // A model window learned mid-chat can rule out the compact window
      // (a smaller model keeps the harness default): repaint every reply.
      if (chatApplyContextEvent(conversation.context, event))
        for (const item of transcriptState.items.values())
          if (item.kind === "assistant") transcriptState.dirty.add(item.item_id);
    }

    transcriptState.lastSequence = sequence;
    if (message && type === "run.started") message.state = "running";
    if (message && type === "run.completed") message.state = "completed";
    // The lingering child kept working past its terminal: the broker opened a
    // continuation run, so the finished-looking turn goes back to running.
    if (message && type === "run.resumed") message.state = "running";
    if (message && ["run.failed", "run.unknown"].includes(type))
      message.state = "failed";
    if (message && type === "run.interrupted") message.state = "cancelled";
    if (message && type === "message.steer.failed") message.state = "failed";
    if (userItem && message) {
      userItem.state = message.state;
      userItem.completed_at = message.completed_at;
      if (type !== "assistant.delta")
        transcriptState.dirty.add(userItem.item_id);
    }
    if (type === "message.accepted" && conversation.state !== "running")
      conversation.state = "queued";
    if (type === "run.started") {
      conversation.state = "running";
      conversation.active_run_id = event.run_id;
      if (event.run_id != null)
        transcriptState.assistantAnchors.set(event.run_id, 0);
      if (event.run_id != null)
        transcriptState.assistantSegments.delete(event.run_id);
      if (onWakeDelivered) onWakeDelivered(conversation.shell.shell_id);
    }
    if (type === "run.resumed") {
      conversation.state = "running";
      conversation.active_run_id = event.run_id;
    }
    if (type === "conversation.updated" || type === "conversation.renamed")
      Object.assign(conversation, event.payload || {});
    if (type === "conversation.close.requested")
      conversation.close_requested_at = event.created_at || true;
    if (["permission.requested", "input.requested"].includes(type))
      conversation.state = "waiting";
    if (["run.completed", "run.interrupted"].includes(type))
      conversation.state = chatQueuedCount(messages) ? "queued" : "idle";
    if (["run.failed", "run.unknown"].includes(type))
      // A manual compaction that failed leaves the chat as it was.
      conversation.state = compactionRun
        ? (chatQueuedCount(messages) ? "queued" : "idle") : "error";
    if (conversation.compaction?.pending && (
      ["compaction.failed", "compaction.not_reported"].includes(type)
      || (compactionRun && ["run.completed", "run.failed", "run.interrupted",
        "run.unknown"].includes(type))))
      conversation.compaction = { ...conversation.compaction, pending: false };
    if (type === "conversation.closed") {
      conversation.state = "closed";
      clearImageAttachments();
    }
    if (type === "conversation.reopened") {
      conversation.state = "idle";
      conversation.closed_at = null;
      conversation.close_requested_at = null;
    }
    if (["run.completed", "run.failed", "run.interrupted", "run.unknown"]
      .includes(type)) {
      stopRequest = null;
      conversation.active_run_id = null;
      if (event.run_id != null)
        transcriptState.assistantAnchors.delete(event.run_id);
      if (event.run_id != null)
        transcriptState.assistantSegments.delete(event.run_id);
    }

    if (type === "assistant.delta") {
      scheduleTranscript();
      return;
    }
    paint();
    if (["message.accepted", "message.steered", "message.steer.failed",
         "run.completed", "run.failed",
         "run.interrupted", "run.unknown",
         "compaction.requested", "compaction.failed",
         "compaction.not_reported",
         "conversation.updated", "conversation.renamed",
         "conversation.close.requested",
         "conversation.closed", "conversation.reopened"].includes(type))
      refresh();
  };
  chatOpenStream(
    conversation.conversation_id,
    generation,
    transcriptState.throughSequence,
    receiveEvent,
    onStreamState,
  );
  checkHarnessAvailability();
  // "Returns to a chat" is opening it, coming back to a tab that was left
  // open on it, and putting the cursor back in its composer. The document
  // listener ends with this chat's view.
  document.addEventListener(
    "visibilitychange", checkColdReturn, { signal: readSignal });
  composer.onfocus = checkColdReturn;
  checkColdReturn();
}

async function renderInterface(root) {
  chatStopReads();
  const readController = new AbortController();
  chatReadController = readController;
  const readSignal = readController.signal;
  chatStopStream();
  chatStopHistoryPoll();
  chatStopReview();
  chatModeController = null;
  chatNewChatAction = null;
  chatRunWaits = { agents: 0, jobs: 0 };
  const generation = ++chatRenderGeneration;
  root.replaceChildren(
    el("div", { className: "chat-loading" }, "Loading conversations…"));

  const shellRequest = api("/shells");
  const openRequest = chatApi("/conversations?open=true&limit=100")
    .catch((error) => ({ items: [], next_cursor: null, error }));
  const deepLinked = chatRouteConversation
    && chatRouteConversation !== CHAT_CONFIGURE_ROUTE;
  const detailRequest = deepLinked
    ? chatApi(`/conversations/${chatRouteConversation}`)
      .then((conversation) => ({ conversation }))
      .catch((error) => ({ error }))
    : Promise.resolve({ conversation: null });
  const [
    { shells: allShells, repo_root: repoRoot },
    openPage,
    detailResult,
  ] = await Promise.all([
    shellRequest,
    openRequest,
    detailRequest,
  ]);
  if (generation !== chatRenderGeneration) return;

  const shells = allShells;
  if (!shells.length) {
    root.replaceChildren(el("div", { className: "card muted" }, "No shells."));
    return;
  }

  let selectedConversation = detailResult.conversation;
  if (selectedConversation
      && selectedConversation.shell.shortname !== chatRouteShell) {
    chatRouteShell = selectedConversation.shell.shortname;
    history.replaceState(
      null,
      "",
      `#${chatModeHash(
        chatRouteShell,
        selectedConversation.conversation_id,
        chatRouteMode,
      )}`,
    );
  }
  const openConversation = openPage.items.find(
    (item) => item.state !== "closed");
  const shell = selectedConversation?.shell
    ? shells.find(
      (item) => item.shell_id === selectedConversation.shell.shell_id)
    : shells.find((item) => item.shortname === chatRouteShell)
      || (!chatRouteShell && openConversation
        ? shells.find(
          (item) => item.shell_id === openConversation.shell.shell_id)
        : null)
      || shells[0];
  const configuring = chatRouteConversation === CHAT_CONFIGURE_ROUTE;
  if (!selectedConversation && !configuring && !deepLinked) {
    selectedConversation = openPage.items.find(
      (item) => item.shell.shell_id === shell.shell_id
        && item.state !== "closed",
    ) || null;
  }
  const selectedId = selectedConversation?.conversation_id
    || (deepLinked ? chatRouteConversation : "");

  const recentRequest = chatApi(
    `/conversations?shell_id=${shell.shell_id}&starred=false&limit=20`,
  ).catch((error) => ({ items: [], next_cursor: null, error }));
  const recentPage = await recentRequest;
  if (generation !== chatRenderGeneration) return;

  const layout = el("div", { className: "chat-layout" });
  const rail = el("aside", { className: "chat-rail" });
  rail.append(el("div", { className: "chat-rail-title" }, "Shells"));
  const railToggle = el("button", {
    className: "chat-rail-toggle", type: "button", textContent: "Shells",
  });
  const setRailExpanded = (expanded) => {
    rail.classList.toggle("expanded", expanded);
    railToggle.setAttribute("aria-expanded", String(expanded));
    railToggle.title = expanded ? "Collapse shell details" : "Expand shell details";
    railToggle.setAttribute("aria-label", railToggle.title);
  };
  setRailExpanded(false);
  railToggle.onclick = () => setRailExpanded(!rail.classList.contains("expanded"));
  rail.onfocusout = (event) => {
    if (event.relatedTarget && !rail.contains(event.relatedTarget)) setRailExpanded(false);
  };
  rail.onkeydown = (event) => {
    if (event.key === "Escape" && rail.classList.contains("expanded")) {
      setRailExpanded(false);
      railToggle.focus();
    }
  };
  rail.append(railToggle);
  const orderedFlavors = [
    ...CHAT_FLAVOR_ORDER.filter(
      (flavor) => shells.some((item) => item.flavor === flavor)),
    ...[...new Set(shells.map((item) => item.flavor || "bespoke"))]
      .filter((flavor) => !CHAT_FLAVOR_ORDER.includes(flavor)).sort(),
  ];
  const orderedShells = orderedFlavors.flatMap((flavor) =>
    shells.filter((item) => (item.flavor || "bespoke") === flavor));
  const shellItems = new Map();
  const shellStatusItems = new Map();
  const openByShell = new Map();
  for (const conversation of openPage.items) {
    if (conversation.state !== "closed")
      openByShell.set(
        conversation.shell.shell_id,
        conversation.state || "idle",
      );
  }
  let previousFlavor = "";
  for (const item of orderedShells) {
    const flavor = item.flavor || "bespoke";
    if (previousFlavor && flavor !== previousFlavor)
      rail.append(
        el("div", { className: "chat-shell-divider", role: "separator" }));
    previousFlavor = flavor;
    const identity = el("span", { className: "chat-shell-identity" });
    if (item.shortname) identity.append(
      el("span", { className: "chat-shell-shortname" }, item.shortname),
      el("span", { className: "chat-shell-identity-separator", ariaHidden: "true" }, "|"));
    identity.append(el("span", { className: "chat-shell-name" }, item.display_name));
    const button = el("button", {
      className: "chat-shell"
        + (item.shell_id === shell.shell_id ? " selected" : ""),
      type: "button",
      title: item.display_name,
    }, identity);
    chatPaintShellState(button, openByShell.get(item.shell_id));
    shellItems.set(item.shell_id, button);
    button.onclick = () => {
      if (item.shell_id === shell.shell_id) return;
      location.hash = chatHash(item.shortname);
    };
    const shellRow = el("div", {
      className: "chat-shell-row",
    }, button);
    const status = el("span", { className: "chat-shell-status" });
    const statusItem = { row: shellRow, status };
    chatPaintShellIndicators(statusItem, item);
    shellStatusItems.set(item.shell_id, statusItem);
    shellRow.append(status);
    rail.append(shellRow);
  }

  const prPanel = el("details", { className: "chat-pr-panel" });
  const prList = el("div", { className: "chat-pr-list" });
  const prSummary = el("summary", {}, "Pull requests");
  prPanel.append(prSummary, prList);
  // Open PRs only. The card's left bar is its GitHub state: green, red, or
  // amber for anything not yet settled (pending, created, unobserved). The
  // state stays in the tooltip; the card itself opens the PR.
  let prsRefreshedAt = 0;
  const refreshPRs = async () => {
    prsRefreshedAt = Date.now();
    try {
      const { prs, total } = await api(`/runs/prs?shell_id=${shell.shell_id}`);
      if (generation !== chatRenderGeneration) return;
      prSummary.textContent = `Pull requests (${countLabel(prs.length, total)})`;
      prList.replaceChildren(...(prs || []).map((pr) => {
        const state = pr.normalized_state || "unobserved";
        const tone = { green: "green", red: "red" }[state] || "amber";
        return el("article", { className: `chat-pr-row pr-${tone}` },
          el("a", {
            className: "chat-pr-link", href: `https://github.com/${pr.repository}/pull/${pr.pr_number}`,
            target: "_blank", rel: "noopener",
            title: `${pr.repository}#${pr.pr_number} · ${state}`
              + (pr.observed_head_sha ? ` at ${pr.observed_head_sha.slice(0, 12)}` : ""),
          },
          el("span", { className: "chat-pr-number" }, `#${pr.pr_number}`),
          el("span", { className: "chat-pr-title" }, pr.title || pr.repository)),
          ...(pr.receipts?.length ? [receiptRows(pr.receipts)] : []));
      }));
      if (!prs?.length) prList.append(el("div", { className: "muted" }, "No open PRs."));
    } catch (error) { if (generation === chatRenderGeneration) prList.replaceChildren(el("div", { className: "error" }, error.message)); }
  };
  const refreshPRButton = el("button", { className: "act", type: "button" }, "Refresh PRs");
  refreshPRButton.onclick = refreshPRs;
  prPanel.append(refreshPRButton);
  rail.append(prPanel);
  refreshPRs();
  // Jobs (jobs, watchers, dev-kit runs) and Sub Agents each list and count
  // their own kind, so neither crowds the other out of the newest LIST_LIMIT.
  const runDrawers = [
    { label: "Jobs", className: "jobs-drawer", filter: "exclude_kind=agent", part: "watchers", empty: "No jobs." },
    { label: "Sub Agents", className: "subagents-drawer", filter: "kind=agent", part: "agents", empty: "No subagents." },
  ].map((drawer) => ({
    ...drawer,
    node: el("details", { className: `runs-drawer ${drawer.className}` }),
    summary: el("summary", {}, drawer.label),
    list: el("div", { className: "run-list" }),
  }));
  const processTile = el("section", { className: "process-tile" });
  let runsRefreshInFlight = false;
  const refreshRuns = async () => {
    if (runsRefreshInFlight) return;
    runsRefreshInFlight = true;
    try {
      const listed = await Promise.all(runDrawers.map((drawer) =>
        api(`/runs?shell_id=${shell.shell_id}&${drawer.filter}&limit=${LIST_LIMIT}`)));
      if (generation !== chatRenderGeneration) return;
      const liveRuns = (index) => listed[index].runs
        .filter((run) => RUN_LIVE.includes(run.state)).length;
      chatRunWaits = { jobs: liveRuns(0), agents: liveRuns(1) };
      const transcript = root.querySelector(".chat-pane .chat-transcript");
      if (transcript) {
        const atTail = transcript.scrollHeight - transcript.scrollTop
          - transcript.clientHeight < 8;
        chatPaintTranscriptTail(transcript);
        if (atTail) transcript.scrollTop = transcript.scrollHeight;
      }
      runDrawers.forEach((drawer, index) => {
        const { runs, total, limits } = listed[index];
        drawer.summary.textContent = `${drawer.label} (${countLabel(runs.length, total)})`;
        renderRunRows(drawer.list, runs, shells, async () => { await refreshRuns(); await refreshPRs(); },
          { limits, shell, part: drawer.part, empty: drawer.empty });
      });
      if (selectedConversation && (selectedConversation.state === "running" || selectedConversation.process?.alive)) {
        const snapshot = await api(`/runs/processes?conversation_id=${encodeURIComponent(selectedConversation.conversation_id)}`);
        if (generation === chatRenderGeneration) renderProcessTile(processTile, snapshot);
      } else processTile.replaceChildren();
    } catch (error) {
      if (generation === chatRenderGeneration) {
        for (const drawer of runDrawers) drawer.list.replaceChildren(el("div", { className: "error" }, error.message));
        processTile.replaceChildren(el("div", { className: "muted" }, "Process observation unavailable."));
      }
    } finally { runsRefreshInFlight = false; }
  };
  for (const drawer of runDrawers) {
    const refreshButton = el("button", { className: "act", type: "button" }, "Refresh");
    refreshButton.onclick = refreshRuns;
    drawer.node.append(drawer.summary, refreshButton, drawer.list);
    rail.append(drawer.node);
  }
  rail.append(processTile);
  refreshRuns();

  const paintShellIndicators = (nextShells) => {
    for (const next of nextShells) {
      const target = shellStatusItems.get(next.shell_id);
      if (!target) continue;
      chatPaintShellIndicators(target, next);
    }
  };
  const refreshWakeIndicators = async () => {
    try {
      const { shells: nextShells } = await api("/shells");
      if (generation === chatRenderGeneration) paintShellIndicators(nextShells);
    } catch { /* The next shell refresh or SSE event retries. */ }
  };

  const side = el("aside", { className: "chat-history" });
  const adminCliOnly = chatAdminCliOnly(shell);
  const newChat = el("button", {
    className: "act primary",
    type: "button",
    textContent: "＋ Chat",
    disabled: adminCliOnly,
    title: adminCliOnly ? "Admin is CLI-only — see the pane for the commands" : "",
  });
  const configure = el("button", {
    className: "chat-configure",
    type: "button",
    textContent: "Configure",
    disabled: adminCliOnly,
  });
  chatNewChatAction = adminCliOnly ? null : () => newChat.click();
  newChat.onclick = async () => {
    if (!await chatCloseForSwitch(selectedConversation)) return;
    watchCatalogueOnNewChat();  // fire-and-forget: creation never waits on it
    newChat.disabled = true;
    configure.disabled = true;
    newChat.textContent = "Starting…";
    try {
      const conversation = await chatWithShellRelease(
        () => chatCreateConversation(shell));
      location.hash = chatHash(shell.shortname, conversation.conversation_id);
    } catch (error) {
      chatBusyToast(error, shell.shortname);
      newChat.disabled = false;
      configure.disabled = false;
      newChat.textContent = "＋ Chat";
    }
  };
  configure.onclick = async () => {
    configure.disabled = true;
    if (!await chatCloseForSwitch(selectedConversation)) {
      configure.disabled = false;
      return;
    }
    if (chatRouteConversation === CHAT_CONFIGURE_ROUTE)
      renderInterface(root);
    else location.hash = chatHash(shell.shortname, CHAT_CONFIGURE_ROUTE);
  };
  side.append(el("div", { className: "chat-history-head" },
    el("div", { className: "chat-history-shell" },
      el("div", {}, el("b", {}, shell.display_name),
        el("span", { className: "chat-shortname" }, ` /${shell.shortname}`)),
      configure),
    newChat));

  const history = el("div", { className: "chat-history-list" });
  const summaries = new Map();
  const historyItems = new Map();
  const recentIds = [];
  const starredIds = new Set();
  let moreCursor = recentPage.next_cursor;
  let moreInFlight = false;
  let starsInFlight = false;
  const starsStatus = el(
    "div",
    { className: "chat-history-status" },
    "Loading starred chats…",
  );
  const more = el("button", {
    className: "chat-history-more",
    type: "button",
    textContent: "More",
  });

  const acceptSummary = (conversation) => {
    const current = summaries.get(conversation.conversation_id);
    if (current && Number(current.version || 0) > Number(conversation.version || 0))
      return current;
    summaries.set(conversation.conversation_id, conversation);
    return conversation;
  };
  for (const conversation of recentPage.items) {
    acceptSummary(conversation);
    recentIds.push(conversation.conversation_id);
  }
  if (selectedConversation) acceptSummary(selectedConversation);

  const historyOrder = () => {
    const pinned = [...starredIds]
      .map((id) => summaries.get(id))
      .filter(Boolean)
      .sort((left, right) =>
        String(right.last_activity_at || "").localeCompare(
          String(left.last_activity_at || ""))
        || right.conversation_id.localeCompare(left.conversation_id));
    const recent = recentIds
      .map((id) => summaries.get(id))
      .filter((conversation) => conversation && !conversation.starred);
    const selected = selectedId && !pinned.some(
      (item) => item.conversation_id === selectedId)
      && !recent.some((item) => item.conversation_id === selectedId)
      ? summaries.get(selectedId)
      : null;
    return [...pinned, ...recent, ...(selected ? [selected] : [])];
  };

  const historyCard = (conversation) => {
    const card = el("div", {
      className: "chat-history-item"
        + (conversation.conversation_id === selectedId ? " selected" : ""),
    });
    const open = el("button", {
      className: "chat-history-open",
      type: "button",
    });
    const context = el("span", { className: "chat-history-context" });
    const started = el("span", { className: "chat-history-started" });
    const model = el("span", { className: "chat-history-model" });
    context.append(started, el("span", { className: "chat-context-separator" }, "|"), model);
    const name = el("span", { className: "chat-history-name" });
    const state = chatStatePill(conversation.state, conversation.process);
    const star = el("button", {
      className: "chat-history-star",
      type: "button",
    });
    const item = { card, open, started, model, name, state, star, conversation };
    open.append(context, name, state);
    card.append(open, star);
    chatPaintHistoryItem(item, conversation);
    open.onclick = async () => {
      const target = item.conversation;
      if (target.conversation_id === selectedId) return;
      if (await chatCloseForSwitch(selectedConversation))
        location.hash = chatHash(shell.shortname, target.conversation_id);
    };
    star.onclick = async (event) => {
      event.stopPropagation();
      star.disabled = true;
      try {
        const current = item.conversation;
        const updated = await chatApi(
          `/conversations/${current.conversation_id}`,
          "PATCH",
          { version: current.version, starred: !current.starred },
        );
        acceptSummary(updated);
        if (updated.starred) {
          starredIds.add(updated.conversation_id);
          const index = recentIds.indexOf(updated.conversation_id);
          if (index >= 0) recentIds.splice(index, 1);
        } else {
          starredIds.delete(updated.conversation_id);
          if (!recentIds.includes(updated.conversation_id)
              && updated.conversation_id === selectedId)
            recentIds.push(updated.conversation_id);
        }
        if (updated.conversation_id === selectedConversation?.conversation_id)
          selectedConversation = updated;
        renderHistory();
      } catch (error) {
        toast(`${error.code}: ${error.message}`);
      } finally {
        star.disabled = false;
      }
    };
    historyItems.set(conversation.conversation_id, item);
    return item;
  };

  const renderHistory = () => {
    const cards = historyOrder().map((conversation) => {
      let item = historyItems.get(conversation.conversation_id);
      if (!item) item = historyCard(conversation);
      chatPaintHistoryItem(item, conversation);
      item.card.classList.toggle(
        "selected",
        conversation.conversation_id === selectedId,
      );
      return item.card;
    });
    history.replaceChildren(...cards);
    if (!cards.length && !recentPage.error)
      history.append(
        el("div", { className: "chat-history-empty" }, "No chats yet."));
    if (recentPage.error)
      history.append(el(
        "div",
        { className: "chat-history-status error" },
        `Recent chats unavailable — ${recentPage.error.message}`,
      ));
    if (!starsStatus.hidden) history.append(starsStatus);
    if (moreCursor) history.append(more);
  };
  more.onclick = async () => {
    if (moreInFlight || !moreCursor) return;
    moreInFlight = true;
    more.disabled = true;
    more.textContent = "Loading…";
    const requestedCursor = moreCursor;
    try {
      const page = await chatApi(
        `/conversations?shell_id=${shell.shell_id}`
        + `&starred=false&limit=20&cursor=${encodeURIComponent(requestedCursor)}`,
      );
      if (generation !== chatRenderGeneration) return;
      for (const conversation of page.items) {
        acceptSummary(conversation);
        if (!recentIds.includes(conversation.conversation_id))
          recentIds.push(conversation.conversation_id);
      }
      moreCursor = page.next_cursor;
      more.textContent = "More";
      renderHistory();
    } catch (error) {
      moreCursor = requestedCursor;
      more.textContent = "Retry";
      toast(`${error.code}: ${error.message}`);
    } finally {
      moreInFlight = false;
      more.disabled = false;
    }
  };
  side.append(history);
  renderHistory();

  const pane = el("section", { className: "chat-pane" });
  layout.append(rail, side, pane);
  root.replaceChildren(layout);

  const loadStars = async () => {
    if (starsInFlight) return;
    starsInFlight = true;
    starsStatus.hidden = false;
    starsStatus.classList.remove("error");
    starsStatus.textContent = "Loading starred chats…";
    renderHistory();
    let cursor = null;
    try {
      do {
        const suffix = cursor
          ? `&cursor=${encodeURIComponent(cursor)}`
          : "";
        const page = await chatApi(
          `/conversations?shell_id=${shell.shell_id}`
          + `&starred=true&limit=100${suffix}`,
        );
        if (generation !== chatRenderGeneration) return;
        for (const conversation of page.items) {
          acceptSummary(conversation);
          starredIds.add(conversation.conversation_id);
        }
        cursor = page.next_cursor;
        renderHistory();
      } while (cursor);
      starsStatus.hidden = true;
    } catch (error) {
      const retry = el("button", {
        className: "chat-history-retry",
        type: "button",
        textContent: "Retry",
      });
      retry.onclick = loadStars;
      starsStatus.replaceChildren(
        `Starred chats unavailable — ${error.message} `,
        retry,
      );
      starsStatus.classList.add("error");
      starsStatus.hidden = false;
    } finally {
      starsInFlight = false;
    }
    renderHistory();
  };
  loadStars();

  let historyPollInFlight = false;
  const pollHistory = async () => {
    if (document.hidden || historyPollInFlight) return;
    historyPollInFlight = true;
    try {
      const shellProjectionRequest = api("/shells")
        .catch(() => ({ shells: [] }));
      let cursor = null;
      let selectedSeen = false;
      const nextOpenByShell = new Map();
      do {
        const suffix = cursor
          ? `&cursor=${encodeURIComponent(cursor)}`
          : "";
        const page = await chatApi(
          `/conversations?open=true&limit=100${suffix}`,
        );
        for (const conversation of page.items) {
          nextOpenByShell.set(
            conversation.shell.shell_id,
            conversation.state || "idle",
          );
          const item = historyItems.get(conversation.conversation_id);
          if (item) {
            const accepted = acceptSummary(conversation);
            chatPaintHistoryItem(item, accepted);
          }
          if (conversation.conversation_id
              === selectedConversation?.conversation_id) {
            selectedSeen = true;
            selectedConversation = acceptSummary(conversation);
          }
        }
        cursor = page.next_cursor;
      } while (cursor);
      if (selectedConversation
          && selectedConversation.state !== "closed"
          && !selectedSeen) {
        const conversation = await chatApi(
          `/conversations/${selectedConversation.conversation_id}`,
        );
        const accepted = acceptSummary(conversation);
        const item = historyItems.get(conversation.conversation_id);
        if (item) chatPaintHistoryItem(item, accepted);
        selectedConversation = accepted;
      }
      const { shells: nextShells } = await shellProjectionRequest;
      if (generation !== chatRenderGeneration || !chatHistoryPollTimer) return;
      for (const [shellId, button] of shellItems)
        chatPaintShellState(button, nextOpenByShell.get(shellId));
      paintShellIndicators(nextShells);
      await refreshRuns();
      if (Date.now() - prsRefreshedAt >= CHAT_PR_POLL_MS) await refreshPRs();
    } catch { /* The next poll retries without disrupting the open chat. */ }
    finally { historyPollInFlight = false; }
  };
  chatHistoryPollTimer = setInterval(pollHistory, CHAT_HISTORY_POLL_MS);

  if (adminCliOnly && (configuring || !selectedId)) {
    pane.append(chatAdminCliOnlyNotice(shell, repoRoot));
    return;
  }
  if (configuring) {
    const loadConfiguration = async () => {
      pane.replaceChildren(
        el("div", { className: "chat-loading" }, "Loading configuration…"));
      try {
        const { defaults, catalog } = await chatLoadConfiguration();
        if (generation !== chatRenderGeneration) return;
        await chatRenderNew(pane, shell, defaults, catalog);
      } catch (error) {
        if (generation !== chatRenderGeneration) return;
        const retry = el("button", {
          className: "act",
          type: "button",
          textContent: "Retry",
        });
        retry.onclick = loadConfiguration;
        pane.replaceChildren(el(
          "div",
          { className: "card chat-config-error" },
          el("div", {}, `Configuration unavailable — ${error.message}`),
          retry,
        ));
      }
    };
    await loadConfiguration();
    return;
  }
  if (!selectedId) {
    pane.append(el("div", { className: "chat-empty chat-no-selection" },
      "No chat selected."));
    return;
  }
  if (detailResult.error) {
    const retry = el("button", {
      className: "act",
      type: "button",
      textContent: "Retry",
    });
    retry.onclick = () => renderInterface(root);
    pane.replaceChildren(el(
      "div",
      { className: "card" },
      `Conversation unavailable — ${detailResult.error.message}`,
      retry,
    ));
    return;
  }
  const conversation = selectedConversation
    || await chatApi(`/conversations/${selectedId}`);
  const loadTranscript = async () => {
    pane.replaceChildren(
      el("div", { className: "chat-loading" }, "Loading transcript…"));
    try {
      const snapshot = await chatRead(
        `/conversations/${selectedId}/transcript`, readSignal);
      if (readSignal.aborted || generation !== chatRenderGeneration) return;
      await chatRenderOpen(
        pane,
        conversation,
        snapshot,
        readSignal,
        refreshWakeIndicators,
      );
    } catch (error) {
      if (readSignal.aborted || generation !== chatRenderGeneration) return;
      const retry = el("button", {
        className: "act",
        type: "button",
        textContent: "Retry",
      });
      retry.onclick = loadTranscript;
      const close = el("button", {
        className: "act danger",
        type: "button",
        textContent: "Close",
        disabled: Boolean(conversation.sprint_managed)
          || conversation.state === "closed",
        hidden: Boolean(conversation.sprint_managed),
      });
      close.onclick = async () => {
        close.disabled = true;
        try {
          const latest = await chatApi(
            `/conversations/${conversation.conversation_id}`);
          if (latest.state !== "closed") {
            await chatApi(
              `/conversations/${conversation.conversation_id}`,
              "PATCH",
              { version: latest.version, state: "closed" },
            );
          }
          await renderInterface(root);
        } catch (closeError) {
          close.disabled = false;
          toast(`${closeError.code}: ${closeError.message}`);
        }
      };
      pane.replaceChildren(el(
        "div",
        { className: "card chat-transcript-error" },
        el("h2", {}, chatHeaderLabel(conversation)),
        el("div", {}, `Transcript unavailable — ${error.message}`),
        el("div", { className: "row" }, retry, close),
      ));
    }
  };
  await loadTranscript();
}

// ── Sprints v2 FnB board ────────────────────────────────────────────────────
const SPRINTS_REFRESH_MS = 5000;
let sprintRouteId = null;      // null = priority selection; NaN = invalid exact route
let sprintSelectedId = null;
let sprintRenderGeneration = 0;
let sprintPollTimer = null;
let activeTab = "shells";
let sprintOpenUnitId = null;
let sprintLastGoodId = null;
let sprintFeedSprintId = null;
let sprintFeedState = {
  events: { open: false, openRows: new Set(), items: [], cursor: null, loading: false },
  summaries: { open: false, openRows: new Set(), items: [], cursor: null, loading: false },
};
const sprintFeedRefs = {};

const SPRINT_COLUMNS = [
  ["done", "Done"],
  ["review", "Review"],
  ["dev", "Dev"],
  ["waiting", "Waiting"],
  ["blocked", "Blocked"],
];

const SPRINT_HEALTH_LABELS = {
  staged: "Staged",
  progressing: "Progressing",
  waiting_dependency: "Waiting on dependency",
  waiting_external: "Waiting externally",
  waiting_decision: "Decision waiting",
  attention: "Needs attention",
  infrastructure: "Infrastructure failure",
  paused: "Paused",
  terminal: "Terminal",
};

function sprintStopPolling() {
  if (sprintPollTimer !== null) clearTimeout(sprintPollTimer);
  sprintPollTimer = null;
}

function sprintPriority(items) {
  const newest = (rows, field) => rows.slice().sort((a, b) =>
    String(b[field] || "").localeCompare(String(a[field] || ""))
    || b.sprint_id - a.sprint_id)[0];
  return items.find((item) => item.lifecycle === "armed")
    || newest(items.filter((item) => item.lifecycle === "paused"), "paused_at")
    || newest(items.filter((item) => item.lifecycle === "prepared"), "created_at")
    || newest(items.filter((item) => ["completed", "aborted"].includes(item.lifecycle)), "created_at")
    || null;
}

function sprintScheduleRefresh(root, generation) {
  sprintStopPolling();
  if (activeTab !== "sprints" || document.hidden) return;
  sprintPollTimer = setTimeout(() => {
    if (generation !== sprintRenderGeneration || activeTab !== "sprints" || document.hidden) return;
    renderSprints(root, { refresh: true });
  }, SPRINTS_REFRESH_MS);
}

function sprintRoute(sprintId) {
  sprintRouteId = sprintId;
  sprintSelectedId = sprintId;
  location.hash = `sprints/${sprintId}`;
}

function sprintPageShell(list, selectedId) {
  const selector = el("select", {
    className: "sprint-selector",
    title: "Select Sprint",
  });
  for (const item of list) {
    const label = `Sprint ${item.sprint_id} · ${item.lifecycle} · ${item.feature.title}`;
    selector.append(el("option", {
      title: label,
      value: String(item.sprint_id),
      selected: item.sprint_id === selectedId,
      textContent: label.length > 50 ? `${label.slice(0, 49)}…` : label,
    }));
  }
  selector.onchange = () => sprintRoute(Number(selector.value));
  const content = el("div", { className: "sprint-content" });
  return {
    node: el("div", { className: "sprint-page" },
      el("div", { className: "sprint-toolbar" }, selector), content),
    content,
  };
}

function renderSprintRouteState(root, title, detail, retry = null) {
  const card = el("div", { className: "card sprint-route-state" },
    el("h2", {}, title), el("div", { className: "muted" }, detail));
  if (retry) {
    const button = el("button", { className: "act", type: "button", textContent: "Retry" });
    button.onclick = retry;
    card.append(button);
  }
  root.replaceChildren(card);
}

function sprintKeepLastGood(root, generation, error) {
  if (sprintLastGoodId === null || sprintLastGoodId !== sprintSelectedId || !root.firstChild)
    return false;
  root.querySelector?.(".sprint-stale-notice")?.remove();
  const retry = el("button", { className: "act", type: "button", textContent: "Retry now" });
  retry.onclick = () => renderSprints(root, { refresh: true });
  const notice = el("div", { className: "sprint-stale-notice", role: "status" },
    el("span", {}, `Showing the last good Sprint snapshot — refresh failed: ${error.message}`),
    retry);
  root.prepend(notice);
  sprintScheduleRefresh(root, generation);
  return true;
}

function sprintTimestamp(value) {
  if (!value) return null;
  const parsed = new Date(value.replace(" ", "T") + (value.includes("Z") ? "" : "Z"));
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString();
}

function sprintElapsed(sprint) {
  const start = new Date((sprint.armed_at || sprint.created_at).replace(" ", "T") + "Z");
  const endValue = sprint.completed_at || sprint.aborted_at;
  const end = endValue ? new Date(endValue.replace(" ", "T") + "Z") : new Date();
  const seconds = Math.max(0, Math.floor((end - start) / 1000));
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor((seconds % 86400) / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  return [days ? `${days}d` : "", hours ? `${hours}h` : "", `${minutes}m`]
    .filter(Boolean).join(" ");
}

function sprintHealthLabel(value) {
  if (!value) return "Unknown";
  return SPRINT_HEALTH_LABELS[value]
    || String(value).replaceAll("_", " ").replace(/^./, (letter) => letter.toUpperCase());
}

function sprintHealthAge(seconds) {
  if (seconds === null || seconds === undefined || !Number.isFinite(Number(seconds)))
    return "age unavailable";
  const exact = Math.max(0, Math.floor(Number(seconds)));
  if (exact < 60) return `${exact}s`;
  const days = Math.floor(exact / 86400);
  const hours = Math.floor((exact % 86400) / 3600);
  const minutes = Math.floor((exact % 3600) / 60);
  const compact = [days ? `${days}d` : "", hours ? `${hours}h` : "", minutes ? `${minutes}m` : ""]
    .filter(Boolean).slice(0, 2).join(" ");
  return `${compact} (${exact}s)`;
}

function sprintEvidenceAge(value) {
  if (!value) return "fact age unavailable";
  const parsed = new Date(String(value).replace(" ", "T") + (String(value).includes("Z") ? "" : "Z"));
  if (Number.isNaN(parsed.getTime())) return "fact age unavailable";
  return `fact ${sprintHealthAge(Math.max(0, Math.floor((Date.now() - parsed.getTime()) / 1000)))} old`;
}

function sprintOwnerLabel(owner) {
  const participants = owner?.participants || [];
  if (!participants.length) return "No assigned owner";
  const labels = participants.map((person) => `${person.role} ${person.shortname}`);
  return labels.join(owner.mode === "single" ? "" : " or ");
}

function sprintEvidenceLabel(evidence) {
  if (!evidence) return "No durable evidence";
  const kind = String(evidence.kind || "evidence").replaceAll("_", " ");
  return `${kind} #${evidence.id} · ${sprintTimestamp(evidence.at)} · ${sprintEvidenceAge(evidence.at)}`;
}

function sprintNextEventLabel(nextEvent) {
  if (!nextEvent) return "No next event recorded";
  return `${nextEvent.code}: ${nextEvent.detail}`;
}

function sprintUnitList(ids, empty = "None") {
  return ids?.length ? ids.map((id) => `U${id}`).join(", ") : empty;
}

function sprintFindHealthMessage(snapshot, messageId) {
  return (snapshot.health_messages || []).find(
    (message) => message.message_id === messageId) || null;
}

function sprintParticipantLink(person) {
  if (!person?.current_conversation_id) return el("span", {}, person?.shortname || "—");
  return el("a", {
    href: `#interface/${encodeURIComponent(person.shortname)}/${encodeURIComponent(person.current_conversation_id)}/chat`,
    textContent: person.shortname,
  });
}

function sprintAuditSection(title, rows, renderRow) {
  const section = el("div", { className: "sprint-audit-section" }, el("h3", {}, title));
  if (!rows.length) section.append(el("div", { className: "muted" }, "None"));
  else for (const row of rows) section.append(renderRow(row));
  return section;
}

function sprintFeedIdentity(kind, item) {
  return kind === "events" ? `event:${item.event_id}` : `${item.source}:${item.id}`;
}

function sprintFeedRow(kind, item, state) {
  const identity = sprintFeedIdentity(kind, item);
  const detail = el("details", {
    className: "sprint-feed-row",
    open: state.openRows.has(identity),
  });
  detail.ontoggle = () => {
    if (detail.open) state.openRows.add(identity);
    else state.openRows.delete(identity);
  };
  const label = kind === "events"
    ? `${item.actor.shortname || item.actor.kind} · ${item.type}`
    : `${item.author.shortname || "system"} · ${item.kind}`;
  detail.append(el("summary", {},
    el("span", {}, label),
    el("span", { className: "muted" }, sprintTimestamp(item.created_at))));
  if (kind === "events") {
    const keys = Object.keys(item.details || {});
    detail.append(keys.length
      ? el("pre", { className: "sprint-feed-detail" }, JSON.stringify(item.details, null, 2))
      : el("div", { className: "muted sprint-feed-detail" }, "No display details."));
  } else {
    detail.append(el("div", { className: "sprint-feed-detail" },
      item.work_unit_id ? el("div", { className: "muted" }, `Work unit U${item.work_unit_id}`) : "",
      el("div", { className: "sprint-long-text" }, item.body)));
  }
  return detail;
}

function sprintPaintFeed(kind) {
  const refs = sprintFeedRefs[kind];
  if (!refs) return;
  const state = sprintFeedState[kind];
  refs.list.replaceChildren();
  if (!state.items.length) refs.list.append(
    el("div", { className: "muted sprint-feed-empty" }, state.loading ? "Loading…" : "No entries."));
  else for (const item of state.items) refs.list.append(sprintFeedRow(kind, item, state));
  refs.more.hidden = !state.cursor;
  refs.more.disabled = state.loading;
  refs.more.textContent = state.loading ? "Loading…" : "Load more";
}

async function sprintLoadFeed(kind, { more = false, refresh = false } = {}) {
  const state = sprintFeedState[kind];
  if (state.loading || sprintFeedSprintId === null) return;
  const requestedSprintId = sprintFeedSprintId;
  state.loading = true;
  sprintPaintFeed(kind);
  try {
    const cursor = more ? state.cursor : null;
    const suffix = cursor ? `&cursor=${encodeURIComponent(cursor)}` : "";
    const page = await api(`/sprints/${requestedSprintId}/${kind}?limit=50${suffix}`);
    if (
      requestedSprintId !== sprintFeedSprintId
      || requestedSprintId !== sprintSelectedId
      || state !== sprintFeedState[kind]
    ) return;
    if (!state.items.length || more) {
      state.items = more ? [...state.items, ...page.items] : page.items;
      state.cursor = page.next_cursor;
    } else if (refresh) {
      const seen = new Set(state.items.map((item) => sprintFeedIdentity(kind, item)));
      state.items = [
        ...page.items.filter((item) => !seen.has(sprintFeedIdentity(kind, item))),
        ...state.items,
      ];
    }
    const unique = new Set();
    state.items = state.items.filter((item) => {
      const identity = sprintFeedIdentity(kind, item);
      if (unique.has(identity)) return false;
      unique.add(identity);
      return true;
    });
  } catch (error) {
    toast(`${kind} unavailable: ${error.message}`);
  } finally {
    state.loading = false;
    if (state === sprintFeedState[kind]) sprintPaintFeed(kind);
  }
}

function sprintFeedsNode(sprintId) {
  if (sprintFeedSprintId !== sprintId) {
    sprintFeedSprintId = sprintId;
    sprintFeedState = {
      events: { open: false, openRows: new Set(), items: [], cursor: null, loading: false },
      summaries: { open: false, openRows: new Set(), items: [], cursor: null, loading: false },
    };
  }
  const wrap = el("div", { className: "sprint-feeds" });
  for (const [kind, label] of [["events", "Sprint events"], ["summaries", "Sprint summaries"]]) {
    const state = sprintFeedState[kind];
    const list = el("div", { className: "sprint-feed-list" });
    const more = el("button", { className: "act", type: "button", textContent: "Load more" });
    more.onclick = () => sprintLoadFeed(kind, { more: true });
    const detail = el("details", { className: "sprint-feed", open: state.open },
      el("summary", {}, `${label} (${kind === "events" ? "timeline" : "judgments and reports"})`),
      list, more);
    detail.ontoggle = () => {
      state.open = detail.open;
      if (detail.open && !state.items.length) sprintLoadFeed(kind);
    };
    sprintFeedRefs[kind] = { detail, list, more };
    sprintPaintFeed(kind);
    wrap.append(detail);
  }
  return wrap;
}

function sprintScopedFeed(sprintId, workUnitId, kind, label) {
  const detail = el("details", { className: "sprint-audit-section sprint-scoped-feed" },
    el("summary", {}, label));
  const list = el("div", { className: "sprint-feed-list" });
  const more = el("button", { className: "act", type: "button", textContent: "Load more", hidden: true });
  let cursor = null;
  let items = [];
  let loading = false;
  const paint = () => {
    list.replaceChildren(...items.map((item) => sprintFeedRow(kind, item)));
    if (!items.length) list.append(el("div", { className: "muted" }, loading ? "Loading…" : "No entries."));
    more.hidden = !cursor;
    more.disabled = loading;
  };
  const loadPage = async () => {
    if (loading) return;
    loading = true; paint();
    try {
      const suffix = cursor ? `&cursor=${encodeURIComponent(cursor)}` : "";
      const page = await api(
        `/sprints/${sprintId}/${kind}?limit=50&work_unit_id=${workUnitId}${suffix}`);
      items = [...items, ...page.items];
      cursor = page.next_cursor;
    } catch (error) { toast(`${label} unavailable: ${error.message}`); }
    finally { loading = false; paint(); }
  };
  detail.ontoggle = () => { if (detail.open && !items.length) loadPage(); };
  more.onclick = loadPage;
  detail.append(list, more);
  return detail;
}

function openSprintActionModal(sprint, target, label) {
  const reason = el("textarea", {
    rows: 5,
    maxlength: 2000,
    placeholder: `Reason for ${label.toLowerCase()} (required)`,
  });
  const confirmButton = el("button", { className: "act danger", type: "button", textContent: label });
  const cancel = el("button", { className: "act", type: "button", textContent: "Cancel" });
  const body = el("div", { className: "sprint-action-form" },
    target === "aborted" ? el("div", { className: "sprint-abort-note" },
      "Abort stops active work but retains the complete Sprint history and the Planner's durable abort-report request.") : "",
    el("label", { className: "k" }, "Reason"), reason);
  const close = openActionModal({
    title: `${label} · Sprint ${sprint.sprint_id}`,
    bodyNode: body,
    dismissNode: cancel,
    actionNode: confirmButton,
    width: 560,
    height: 360,
  });
  confirmButton.onclick = async () => {
    const value = reason.value.trim();
    if (!value) return toast("reason required");
    confirmButton.disabled = true;
    try {
      const result = await api(`/sprints/${sprint.sprint_id}`, "PATCH", {
        lifecycle: target,
        reason: value,
      });
      close();
      setStatus(result.changed ? `Sprint ${sprint.sprint_id} ${target}` : `Sprint already ${target}`);
      await renderSprints($("#view-sprints"), { refresh: true });
    } catch (error) {
      toast(`action failed: ${error.message}`);
      confirmButton.disabled = false;
    }
  };
  cancel.onclick = close;
  reason.focus();
}

function sprintActionButtons(sprint) {
  const actions = [];
  if (sprint.lifecycle === "armed") actions.push(["paused", "Pause Sprint"]);
  if (sprint.lifecycle === "paused") actions.push(["armed", "Resume Sprint"]);
  if (["prepared", "armed", "paused"].includes(sprint.lifecycle))
    actions.push(["aborted", "Abort Sprint"]);
  const row = el("div", { className: "sprint-actions" });
  for (const [target, label] of actions) {
    const button = el("button", {
      className: `act ${target === "aborted" ? "danger" : ""}`,
      type: "button",
      textContent: label,
    });
    button.onclick = () => openSprintActionModal(sprint, target, label);
    row.append(button);
  }
  return row;
}

function openSprintHealthMessageModal(messageId, root, snapshot) {
  const message = sprintFindHealthMessage(snapshot, messageId);
  const has = (key) => message && Object.prototype.hasOwnProperty.call(message, key);
  const scope = message?.scope === "work_unit" && message.work_unit_id !== null
    ? `Work unit U${message.work_unit_id}`
    : message?.scope === "sprint" ? "Sprint" : "Unavailable";
  const facts = el("div", { className: "grid2 sprint-unit-facts" },
    el("span", { className: "k" }, "message"), el("span", {}, `#${messageId}`),
    el("span", { className: "k" }, "scope"), el("span", {}, scope),
    el("span", { className: "k" }, "health root"), el("span", {}, root.root_id));
  const body = el("div", { className: "sprint-unit-detail" }, facts);
  if (message) {
    const sender = message.sender?.shortname || "system";
    const recipient = message.recipient?.shortname || "Unavailable";
    const replyTo = !has("reply_to_message_id") ? "Unavailable"
      : message.reply_to_message_id === null ? "None" : `#${message.reply_to_message_id}`;
    const linkedReplyIds = has("linked_reply_message_ids")
      ? message.linked_reply_message_ids : null;
    const linkedReplies = linkedReplyIds === null ? "Unavailable"
      : linkedReplyIds.length ? linkedReplyIds.map((id) => `#${id}`).join(", ") : "None";
    const linkedReplySuffix = message.linked_replies_truncated
      ? ` (showing ${linkedReplyIds.length} of ${message.linked_reply_count})` : "";
    body.append(el("div", { className: "grid2 sprint-unit-facts" },
      el("span", { className: "k" }, "route"), el("span", {}, `${sender} → ${recipient}`),
      el("span", { className: "k" }, "kind"), el("span", {}, has("kind") ? String(message.kind) : "Unavailable"),
      el("span", { className: "k" }, "intent"), el("span", {}, has("intent") ? String(message.intent) : "Unavailable"),
      el("span", { className: "k" }, "requires reply"), el("span", {},
        message.requires_reply === true ? "yes" : message.requires_reply === false ? "no" : "Unavailable"),
      el("span", { className: "k" }, "reply to"), el("span", {}, replyTo),
      el("span", { className: "k" }, "linked replies"), el("span", {}, linkedReplies + linkedReplySuffix),
      el("span", { className: "k" }, "created"), el("span", {},
        has("created_at") ? sprintTimestamp(message.created_at) : "Unavailable"),
      el("span", { className: "k" }, "delivered"), el("span", {},
        !has("delivered_at") ? "Unavailable" : message.delivered_at
          ? sprintTimestamp(message.delivered_at) : "Not delivered"),
      el("span", { className: "k" }, "read"), el("span", {},
        !has("read_at") ? "Unavailable" : message.read_at
          ? sprintTimestamp(message.read_at) : "Unread")),
    el("h3", {}, "Bounded message body"),
    el("div", { className: "sprint-long-text" }, message.body));
  } else {
    body.append(el("div", { className: "muted sprint-health-message-note" },
      "Durable message detail is unavailable in this snapshot."));
  }
  const closeButton = el("button", { className: "act", type: "button", textContent: "Close" });
  const close = openModal({
    title: `Message ${messageId} · health evidence`,
    bodyNode: body,
    footerStart: el("span", { className: "muted" }, `Sprint ${snapshot.sprint.sprint_id}`),
    footerEnd: closeButton,
    width: 680,
    height: 600,
  });
  closeButton.onclick = close;
}

function sprintHealthMessageRefs(refs, root, snapshot) {
  const wrap = el("div", { className: "sprint-health-message-refs" });
  if (!refs?.length) {
    wrap.append(el("span", { className: "muted" }, "None"));
    return wrap;
  }
  for (const ref of refs) {
    const button = el("button", {
      className: "act sprint-health-message-ref",
      type: "button",
      textContent: `Message ${ref.message_id}`,
      title: `Open bounded detail for message ${ref.message_id}`,
    });
    button.onclick = () => openSprintHealthMessageModal(ref.message_id, root, snapshot);
    wrap.append(button);
  }
  return wrap;
}

function openSprintHealthRootModal(root, snapshot) {
  const scope = root.scope === "work_unit" ? `Work unit U${root.work_unit_id}`
    : root.root_id.startsWith("sprint:closeout:") ? "Sprint closeout" : "Sprint";
  const body = el("div", { className: "sprint-unit-detail" },
    el("div", { className: "grid2 sprint-unit-facts" },
      el("span", { className: "k" }, "root id"), el("span", {}, root.root_id),
      el("span", { className: "k" }, "scope"), el("span", {}, scope),
      el("span", { className: "k" }, "condition"), el("span", {}, sprintHealthLabel(root.condition)),
      el("span", { className: "k" }, "cause"), el("span", {}, root.cause),
      el("span", { className: "k" }, "episode since"), el("span", {}, root.since ? sprintTimestamp(root.since) : "Not running"),
      el("span", { className: "k" }, "episode age"), el("span", {}, sprintHealthAge(root.age_seconds)),
      el("span", { className: "k" }, "owner"), el("span", {}, sprintOwnerLabel(root.owner)),
      el("span", { className: "k" }, "last evidence"), el("span", {}, sprintEvidenceLabel(root.last_evidence)),
      el("span", { className: "k" }, "next event"), el("span", {}, sprintNextEventLabel(root.next_expected_event))),
    el("h3", {}, "Message references"), sprintHealthMessageRefs(root.message_refs, root, snapshot));
  let close;
  if (root.work_unit_id !== null && root.work_unit_id !== undefined) {
    const unit = snapshot.work_units.find((item) => item.work_unit_id === root.work_unit_id);
    if (unit) {
      const openUnit = el("button", {
        className: "act", type: "button", textContent: `Open U${root.work_unit_id}`,
      });
      openUnit.onclick = () => { close(); openSprintUnitModal(unit, snapshot); };
      body.append(el("h3", {}, "Work unit"), openUnit);
    }
  }
  const closeButton = el("button", { className: "act", type: "button", textContent: "Close" });
  close = openModal({
    title: `${sprintHealthLabel(root.condition)} · ${root.root_id}`,
    bodyNode: body,
    footerStart: el("span", { className: "muted" }, `Sprint ${snapshot.sprint.sprint_id}`),
    footerEnd: closeButton,
    width: 760,
    height: 660,
  });
  closeButton.onclick = close;
}

function sprintHealthRootStrip(health, snapshot) {
  const roots = health?.root_causes || [];
  if (!roots.length) return null;
  const list = el("div", { className: "sprint-health-roots" });
  list.setAttribute("role", "list");
  list.setAttribute("aria-label", "Sprint health root causes");
  for (const root of roots) {
    const scope = root.scope === "work_unit" ? `U${root.work_unit_id}`
      : root.root_id.startsWith("sprint:closeout:") ? "Sprint closeout" : "Sprint";
    const button = el("button", {
      className: `sprint-health-root sprint-health-${root.condition}`,
      type: "button",
      title: `Open health evidence for ${root.root_id}`,
    });
    button.dataset.rootId = root.root_id;
    button.append(
      el("span", { className: "sprint-health-root-head" },
        el("span", { className: `pill sprint-health-${root.condition}` }, sprintHealthLabel(root.condition)),
        el("span", { className: "sprint-health-root-scope" }, scope),
        el("span", { className: "mono" }, root.cause)),
      el("span", { className: "sprint-health-root-meta" },
        `Episode ${sprintHealthAge(root.age_seconds)} · ${sprintOwnerLabel(root.owner)}`),
      el("span", { className: "sprint-health-root-meta" }, sprintEvidenceLabel(root.last_evidence)),
      el("span", { className: "sprint-health-root-next" }, sprintNextEventLabel(root.next_expected_event)));
    button.onclick = () => openSprintHealthRootModal(root, snapshot);
    const item = el("div");
    item.setAttribute("role", "listitem");
    item.append(button);
    list.append(item);
  }
  const total = health.root_cause_count ?? roots.length;
  const wrap = el("section", { className: "sprint-health-strip" },
    el("div", { className: "sprint-health-strip-head" },
      el("strong", {}, `Health roots (${total})`),
      health.root_causes_truncated
        ? el("span", { className: "muted" }, `Showing ${roots.length} of ${total}`)
        : ""),
    list);
  return wrap;
}

function sprintUnitHealthDetail(unit, snapshot) {
  const health = unit.health;
  if (!health) return null;
  const root = {
    root_id: `work_unit:${unit.work_unit_id}:${health.cause}`,
    scope: "work_unit",
    work_unit_id: unit.work_unit_id,
  };
  const detail = el("section", { className: "sprint-unit-health-detail" },
    el("h3", {}, "Progress carrier"),
    el("div", { className: "grid2 sprint-unit-facts" },
      el("span", { className: "k" }, "condition"), el("span", {}, sprintHealthLabel(health.condition)),
      el("span", { className: "k" }, "cause"), el("span", {}, health.cause),
      el("span", { className: "k" }, "episode since"), el("span", {}, health.since ? sprintTimestamp(health.since) : "Not running"),
      el("span", { className: "k" }, "episode age"), el("span", {}, sprintHealthAge(health.age_seconds)),
      el("span", { className: "k" }, "owner"), el("span", {}, sprintOwnerLabel(health.owner)),
      el("span", { className: "k" }, "activity"), el("span", {}, health.activity || "unknown"),
      el("span", { className: "k" }, "last evidence"), el("span", {}, sprintEvidenceLabel(health.last_evidence)),
      el("span", { className: "k" }, "next event"), el("span", {}, sprintNextEventLabel(health.next_expected_event)),
      el("span", { className: "k" }, "waiting on"), el("span", {}, sprintUnitList(health.waiting_on_work_unit_ids)),
      el("span", { className: "k" }, "propagated roots"), el("span", {}, sprintUnitList(health.root_work_unit_ids))));
  if (health.capacity) detail.append(el("div", { className: "sprint-health-capacity" },
    `Capacity: ${health.capacity.provider || "unknown provider"} · ${health.capacity.state}`,
    health.capacity.age_seconds === null ? " · reading age unavailable" : ` · reading ${sprintHealthAge(health.capacity.age_seconds)} old`,
    health.capacity.reset_at ? ` · resets ${sprintTimestamp(health.capacity.reset_at)}` : ""));
  if (health.message_refs?.length) detail.append(
    el("h3", {}, "Carrier messages"), sprintHealthMessageRefs(health.message_refs, root, snapshot));
  if (health.unreadable_signals?.length) detail.append(
    el("h3", {}, "Unreadable evidence"),
    ...health.unreadable_signals.map((signal) => el("div", { className: "muted" },
      `${signal.kind} #${signal.id}${signal.at ? ` · ${sprintTimestamp(signal.at)}` : ""}`)));
  return detail;
}

function openSprintUnitModal(unit, snapshot) {
  sprintOpenUnitId = unit.work_unit_id;
  const body = el("div", { className: "sprint-unit-detail" });
  const facts = el("div", { className: "grid2 sprint-unit-facts" },
    el("span", { className: "k" }, "disposition"), el("span", {}, unit.disposition),
    el("span", { className: "k" }, "wave"), el("span", {}, String(unit.planned_wave)),
    el("span", { className: "k" }, "output kind"), el("span", {}, unit.output_kind),
    el("span", { className: "k" }, "developer"), sprintParticipantLink(unit.developer),
    el("span", { className: "k" }, "reviewer"), sprintParticipantLink(unit.reviewer),
    el("span", { className: "k" }, "prerequisites"),
    el("span", {}, unit.prerequisite_ids.length ? unit.prerequisite_ids.map((id) => `U${id}`).join(", ") : "None"),
    el("span", { className: "k" }, "dependents"),
    el("span", {}, unit.dependent_ids.length ? unit.dependent_ids.map((id) => `U${id}`).join(", ") : "None"));
  body.append(facts);
  const healthDetail = sprintUnitHealthDetail(unit, snapshot);
  if (healthDetail) body.append(healthDetail);
  body.append(
    el("h3", {}, "Expected output"), el("div", { className: "sprint-long-text" }, unit.expected_output));
  if (unit.completion_result) body.append(
    el("h3", {}, unit.disposition === "cancelled" ? "Cancellation result" : "Completion result"),
    el("div", { className: "sprint-long-text" }, unit.completion_result));

  body.append(sprintAuditSection("Included tasks", unit.tasks, (task) =>
    el("div", { className: "sprint-audit-row" },
      el("a", {
        href: `/api/documents/${task.document_id}/open`, target: "_blank", rel: "noopener",
        textContent: `#${task.task_id} ${task.title}`,
      }), el("span", { className: "pill" }, task.status))));
  body.append(sprintAuditSection("Pull requests", unit.pull_requests, (pr) => {
    const label = `${pr.repository}#${pr.pr_number}`;
    const link = pr.url ? el("a", {
      href: pr.url, target: "_blank", rel: "noopener", textContent: label,
    }) : el("span", {}, label);
    return el("div", { className: "sprint-audit-row" }, link,
      el("span", { className: "pill" }, pr.normalized_state || "registered"),
      el("span", { className: "muted" }, pr.observed_head_sha || "no head observed",
        pr.observed_at ? ` · ${sprintTimestamp(pr.observed_at)}` : ""));
  }));
  body.append(sprintAuditSection("Participant messages", unit.messages, (message) =>
    el("div", { className: "sprint-message-audit" },
      el("div", { className: "sprint-audit-row" },
        el("span", {}, `${message.sender?.shortname || "system"} → ${message.recipient.shortname}`),
        el("span", { className: "pill" }, message.kind),
        el("span", { className: "muted" }, sprintTimestamp(message.created_at))),
      el("div", { className: "sprint-long-text" }, message.body))));
  body.append(
    sprintScopedFeed(snapshot.sprint.sprint_id, unit.work_unit_id, "events", "Scoped events"),
    sprintScopedFeed(snapshot.sprint.sprint_id, unit.work_unit_id, "summaries", "Scoped judgments and reports"));

  const closeButton = el("button", { className: "act", type: "button", textContent: "Close" });
  const close = openModal({
    title: `U${unit.work_unit_id} · ${unit.title}`,
    bodyNode: body,
    footerStart: el("span", { className: "muted" }, `Sprint ${snapshot.sprint.sprint_id}`),
    footerEnd: closeButton,
    width: 840,
    height: 760,
  });
  closeButton.onclick = () => { sprintOpenUnitId = null; close(); };
}

function sprintWorkUnitCard(unit, snapshot) {
  const card = el("article", {
    className: `sprint-unit sprint-unit-${unit.disposition}`,
    tabIndex: 0,
    title: `U${unit.work_unit_id} ${unit.title}`,
  });
  card.dataset.unitId = String(unit.work_unit_id);
  const pr = unit.pull_requests[0];
  const health = unit.health;
  card.append(
    el("div", { className: "sprint-unit-title" },
      el("span", { className: "sprint-unit-id" }, `U${unit.work_unit_id}`),
      el("span", {}, unit.title)),
    el("div", { className: "sprint-unit-meta" },
      el("span", { className: "pill" }, unit.disposition),
      el("span", { className: "muted" }, `wave ${unit.planned_wave}`)),
    el("div", { className: "sprint-unit-people" },
      `Dev: ${unit.developer.shortname} · Review: ${unit.reviewer.shortname}`),
    el("div", { className: "sprint-unit-deps" },
      unit.prerequisite_ids.length
        ? `Depends: ${unit.prerequisite_ids.map((id) => `U${id}`).join(", ")}`
        : "Depends: none"),
    el("div", { className: "sprint-unit-foot" },
      el("span", {}, unit.output_kind.replaceAll("_", " ")),
      el("span", {}, pr ? `PR #${pr.pr_number} · ${pr.normalized_state || "registered"}` : "No PR")));
  const receipts = new Map((unit.receipts || []).map((r) => [r.run_id, r]));
  for (const item of unit.pull_requests) for (const r of item.receipts || []) receipts.set(r.run_id, r);
  card.append(receiptRows([...receipts.values()]));
  if (snapshot.sprint.lifecycle === "armed"
      && !["completed", "cancelled"].includes(unit.disposition)
      && health) {
    card.append(el("div", {
      className: `sprint-unit-health sprint-health-${health.condition}`,
      title: `Health condition ${health.condition}; cause ${health.cause}; episode ${health.age_seconds ?? "unknown"} seconds`,
    },
    el("span", { className: `pill sprint-health-${health.condition}` }, sprintHealthLabel(health.condition)),
    el("span", { className: "mono" }, health.cause),
    el("span", { className: "sprint-unit-health-age" }, sprintHealthAge(health.age_seconds))));
    if (health.waiting_on_work_unit_ids?.length || health.root_work_unit_ids?.length) {
      card.append(el("div", { className: "sprint-unit-health-deps" },
        health.waiting_on_work_unit_ids?.length
          ? `Waiting on ${sprintUnitList(health.waiting_on_work_unit_ids)}` : "",
        health.waiting_on_work_unit_ids?.length && health.root_work_unit_ids?.length ? " · " : "",
        health.root_work_unit_ids?.length
          ? `Root causes ${sprintUnitList(health.root_work_unit_ids)}` : ""));
    }
  }
  if (unit.disposition === "cancelled") card.append(
    el("div", { className: "sprint-cancelled-note" }, "Cancelled — not completed"));
  if (unit.pickup) card.append(
    el("div", { className: "workflow-recovery-note" },
      `Pickup exhausted · ${unit.pickup.error_code} · ${unit.pickup.role} ${unit.pickup.shell} · `,
      `message ${unit.pickup.message_id} · wake ${unit.pickup.wake_id} · `,
      `attempt ${unit.pickup.attempt_count}`));
  if (unit.delivery?.state === "runtime_unavailable") card.append(
    el("div", { className: "workflow-health-note" },
      `Runtime ${unit.delivery.runtime_state} — wake ${unit.delivery.wake_id} has `,
      `${unit.delivery.attempt_count} delivery attempts`));
  card.onclick = () => openSprintUnitModal(unit, snapshot);
  card.onkeydown = (event) => { if (event.target === card && ["Enter", " "].includes(event.key)) { event.preventDefault(); openSprintUnitModal(unit, snapshot); } };
  return card;
}

function sprintHealthPathEdgeKeys(unitId, units, dependencies) {
  const byId = Object.fromEntries(units.map((unit) => [String(unit.work_unit_id), unit]));
  const focused = byId[String(unitId)];
  const roots = new Set((focused?.health?.root_work_unit_ids || []).map(String));
  if (!roots.size) return new Set();
  const ancestors = new Set([String(unitId)]);
  const pending = [String(unitId)];
  while (pending.length) {
    const target = pending.pop();
    for (const edge of dependencies) {
      if (String(edge.work_unit_id) !== target) continue;
      const source = String(edge.depends_on_work_unit_id);
      if (!ancestors.has(source)) { ancestors.add(source); pending.push(source); }
    }
  }
  const focusedIsRoot = roots.has(String(unitId));
  const result = new Set();
  for (const edge of dependencies) {
    const source = String(edge.depends_on_work_unit_id);
    const target = String(edge.work_unit_id);
    const targetRoots = new Set((byId[target]?.health?.root_work_unit_ids || []).map(String));
    const sourceRoots = new Set((byId[source]?.health?.root_work_unit_ids || []).map(String));
    const carriesFocusedRoot = [...roots].some((root) => targetRoots.has(root) && sourceRoots.has(root));
    if (carriesFocusedRoot && (focusedIsRoot || ancestors.has(target)))
      result.add(`${source}:${target}`);
  }
  return result;
}

function sprintWireGraph(wrap, canvas, svg, cardById, dependencies, units) {
  const draw = () => {
    if (!canvas.isConnected) return;
    const base = canvas.getBoundingClientRect();
    const width = canvas.scrollWidth;
    const height = canvas.scrollHeight;
    svg.setAttribute("width", width);
    svg.setAttribute("height", height);
    svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
    svg.replaceChildren();
    for (const edge of dependencies) {
      const source = cardById[edge.depends_on_work_unit_id];
      const target = cardById[edge.work_unit_id];
      if (!source || !target) continue;
      const a = source.getBoundingClientRect();
      const b = target.getBoundingClientRect();
      const x1 = a.right - base.left;
      const y1 = a.top - base.top + a.height / 2;
      const x2 = b.left - base.left;
      const y2 = b.top - base.top + b.height / 2;
      const bend = Math.max(36, Math.abs(x2 - x1) * .4);
      const path = document.createElementNS(SVGNS, "path");
      path.setAttribute("d", `M ${x1} ${y1} C ${x1 + bend} ${y1}, ${x2 - bend} ${y2}, ${x2} ${y2}`);
      path.setAttribute("class", "sprint-wire");
      path.dataset.from = String(edge.depends_on_work_unit_id);
      path.dataset.to = String(edge.work_unit_id);
      path.dataset.edgeKey = `${edge.depends_on_work_unit_id}:${edge.work_unit_id}`;
      svg.append(path);
    }
  };
  requestAnimationFrame(draw);
  const onResize = () => canvas.isConnected ? draw() : window.removeEventListener("resize", onResize);
  window.addEventListener("resize", onResize);

  const highlight = (unitId, on) => {
    const direct = new Set([String(unitId)]);
    const healthPaths = on ? sprintHealthPathEdgeKeys(unitId, units, dependencies) : new Set();
    for (const path of svg.querySelectorAll(".sprint-wire")) {
      const lit = path.dataset.from === String(unitId) || path.dataset.to === String(unitId)
        || healthPaths.has(path.dataset.edgeKey);
      path.classList.toggle("lit", on && lit);
      if (lit) { direct.add(path.dataset.from); direct.add(path.dataset.to); }
    }
    wrap.classList.toggle("sprint-wire-focus", on);
    for (const [id, card] of Object.entries(cardById)) card.classList.toggle("lit", on && direct.has(id));
  };
  for (const [id, card] of Object.entries(cardById)) {
    card.onmouseenter = () => highlight(id, true);
    card.onmouseleave = () => highlight(id, false);
    card.onfocus = () => highlight(id, true);
    card.onblur = () => highlight(id, false);
  }
}

function sprintParticipantRoutes(participants) {
  const rows = el("div", { className: "sprint-participant-bindings" });
  for (const participant of participants || []) {
    const model = participant.model || "Harness default";
    const boundControlled = participant.binding_status === "bound"
      && participant.control_state === "controlled";
    const pendingControlled = participant.binding_status === "unbound-intent"
      && participant.intent_control_state === "controlled";
    const thinking = boundControlled
      ? `Thinking level: ${nativeOptionLabel(participant.effective_effort)}`
      : pendingControlled
        ? `Thinking level: ${nativeOptionLabel(participant.intent_effective_effort)}`
        : "Thinking control unavailable";
    const binding = participant.binding_status === "bound"
      ? `route r${participant.route_revision} · ${participant.binding_digest.slice(0, 12)}…`
      : participant.binding_status.replaceAll("-", " ");
    const support = participant.harness_support_state
      ? ` · Support: ${participant.harness_support_state}`
        + (participant.harness_version ? ` (${participant.harness_version})` : "")
      : "";
    rows.append(el("div", { className: "sprint-participant-binding" },
      el("strong", {}, `${participant.role} ${participant.shortname}`),
      el("span", {}, `${participant.harness} · ${model}`),
      el("span", { className: "muted" }, `${thinking} · ${binding}${support}`)));
  }
  return rows;
}

function sprintBoardNode(snapshot) {
  const sprint = snapshot.sprint;
  const health = snapshot.health;
  const header = el("div", { className: "sprint-board-head" });
  const heading = el("div", { className: "sprint-heading" },
    el("h2", {}, `Sprint ${sprint.sprint_id}`),
    el("span", { className: `pill sprint-${sprint.lifecycle}` }, sprint.lifecycle));
  if (health?.condition) heading.append(
    el("span", {
      className: `pill sprint-health-badge sprint-health-${health.condition}`,
      title: `Sprint health ${health.condition}; episode ${health.age_seconds ?? "unknown"} seconds`,
    }, sprintHealthLabel(health.condition)),
    el("span", { className: "sprint-health-age" }, `Episode ${sprintHealthAge(health.age_seconds)}`));
  const feature = el("a", {
    href: `#roadmap-feature-${sprint.feature.feature_id}`,
    textContent: sprint.feature.title,
  });
  const specs = el("span", { className: "sprint-spec-links" });
  for (const spec of snapshot.specs) specs.append(" ", el("a", {
    href: `/api/documents/${spec.document_id}/open`, target: "_blank", rel: "noopener",
    textContent: `${spec.kind} #${spec.document_id}`,
  }));
  const times = [
    ["Created", sprint.created_at], ["Armed", sprint.armed_at],
    ["Paused", sprint.paused_at],
    [sprint.lifecycle === "aborted" ? "Aborted" : "Completed", sprint.aborted_at || sprint.completed_at],
  ].filter(([, value]) => value);
  header.append(heading,
    el("div", { className: "sprint-header-context" },
      el("span", {}, "Feature: ", feature),
      el("span", {}, `Planner: ${sprint.planner.shortname}`), specs),
    el("div", { className: "sprint-header-times" },
      ...times.map(([label, value]) => el("span", {}, `${label}: ${sprintTimestamp(value)}`)),
      el("span", {}, `Elapsed: ${sprintElapsed(sprint)}`)),
    sprintActionButtons(sprint));
  header.append(sprintParticipantRoutes(snapshot.participants));
  if (sprint.terminal_outcome) header.append(
    el("div", { className: "sprint-terminal-outcome" }, `Outcome: ${sprint.terminal_outcome}`));
  if (snapshot.runtime?.state !== "live") {
    const runtime = snapshot.runtime || {state: "missing", beat_at: null, interval_seconds: 5};
    header.append(el("div", { className: "workflow-health-alert" },
      `Runtime ${runtime.state}`,
      runtime.beat_at ? ` · last beat ${sprintTimestamp(runtime.beat_at)}` : " · no successful cycle recorded",
      ` · interval ${runtime.interval_seconds}s`));
  }
  const exhausted = snapshot.pickup?.exhausted;
  if (exhausted) header.append(el("div", { className: "workflow-recovery-alert" },
    el("strong", {}, `Pickup exhausted · ${exhausted.error_code}`),
    el("span", {}, `${exhausted.role} ${exhausted.shell} · U${exhausted.work_unit_id} · `,
      `message ${exhausted.message_id} · wake ${exhausted.wake_id} · `,
      `attempt ${exhausted.attempt_count}`),
    el("span", {}, exhausted.recovery_instruction)));
  const rootStrip = sprintHealthRootStrip(health, snapshot);
  if (rootStrip) header.append(rootStrip);

  const scroll = el("div", { className: "sprint-board-scroll" });
  const canvas = el("div", { className: "sprint-board-canvas" });
  const svg = document.createElementNS(SVGNS, "svg");
  svg.setAttribute("class", "sprint-wires");
  svg.setAttribute("aria-hidden", "true");
  const columns = el("div", { className: "sprint-columns" });
  const cardById = {};
  for (const [key, label] of SPRINT_COLUMNS) {
    const units = snapshot.work_units.filter((unit) => unit.column === key);
    const column = el("section", { className: `sprint-column sprint-column-${key}` },
      el("h3", {}, label, el("span", { className: "count" }, String(units.length))));
    const cards = el("div", { className: "sprint-column-cards" });
    if (!units.length) cards.append(el("div", { className: "sprint-column-empty" }, "No work units"));
    for (const unit of units) {
      const card = sprintWorkUnitCard(unit, snapshot);
      cards.append(card);
      cardById[unit.work_unit_id] = card;
    }
    column.append(cards);
    columns.append(column);
  }
  canvas.append(svg, columns);
  scroll.append(canvas);
  sprintWireGraph(scroll, canvas, svg, cardById, snapshot.dependencies, snapshot.work_units);
  return el("div", { className: "sprint-board-view" }, header, scroll,
    sprintFeedsNode(sprint.sprint_id));
}

async function renderSprints(root, { refresh = false } = {}) {
  const generation = ++sprintRenderGeneration;
  const previousScroll = refresh
    ? root.querySelector?.(".sprint-board-scroll")?.scrollLeft || 0
    : 0;
  const focusedUnitId = refresh ? document.activeElement?.dataset?.unitId || null : null;
  sprintStopPolling();
  if (!refresh || !root.firstChild) root.replaceChildren(el("div", { className: "muted" }, "Loading Sprints…"));
  if (Number.isNaN(sprintRouteId)) {
    renderSprintRouteState(root, "Sprint not found", "The Sprint route must contain a positive integer ID.");
    return;
  }
  let list;
  try {
    list = (await api("/sprints?limit=100")).items;
  } catch (error) {
    if (generation !== sprintRenderGeneration) return;
    if (refresh && sprintKeepLastGood(root, generation, error)) return;
    renderSprintRouteState(root, "Sprints unavailable", error.message, () => renderSprints(root));
    return;
  }
  if (generation !== sprintRenderGeneration) return;
  if (!list.length && sprintRouteId === null) {
    sprintSelectedId = null;
    renderSprintRouteState(
      root,
      "No Sprints yet",
      "Prepared Sprints appear here after declaration.",
    );
    return;
  }

  const preferred = sprintRouteId === null ? sprintPriority(list) : null;
  const selectedId = sprintRouteId ?? preferred?.sprint_id ?? null;
  if (selectedId === null) return;
  sprintSelectedId = selectedId;
  if (sprintRouteId === null && globalThis.history?.replaceState) {
    history.replaceState(null, "", `#sprints/${selectedId}`);
    sprintRouteId = selectedId;
  }

  let board;
  try {
    board = await api(`/sprints/${selectedId}`);
  } catch (error) {
    if (generation !== sprintRenderGeneration) return;
    if (refresh && sprintKeepLastGood(root, generation, error)) return;
    renderSprintRouteState(
      root,
      "Sprint unavailable",
      `Sprint ${selectedId} was not found or is not available: ${error.message}`,
      () => renderSprints(root),
    );
    return;
  }
  if (generation !== sprintRenderGeneration) return;
  if (!list.some((item) => item.sprint_id === selectedId)) {
    list = [{
      sprint_id: selectedId,
      lifecycle: board.sprint.lifecycle,
      feature: board.sprint.feature,
    }, ...list];
  }
  const shell = sprintPageShell(list, selectedId);
  shell.content.append(sprintBoardNode(board));
  root.replaceChildren(shell.node);
  sprintLastGoodId = selectedId;
  setDocumentTitle("sprints");
  requestAnimationFrame(() => {
    const scroll = root.querySelector?.(".sprint-board-scroll");
    if (scroll) scroll.scrollLeft = previousScroll;
    if (focusedUnitId)
      root.querySelector?.(`[data-unit-id="${focusedUnitId}"]`)?.focus();
  });
  for (const kind of ["events", "summaries"])
    if (sprintFeedState[kind].open) sprintLoadFeed(kind, { refresh: true });
  sprintScheduleRefresh(root, generation);
}

// ── Tabs + boot ────────────────────────────────────────────────────────────────
const VIEWS = {
  shells: ["#view-shells", renderShells],
  interface: ["#view-interface", renderInterface],
  sprints: ["#view-sprints", renderSprints],
  roadmap: ["#view-roadmap", renderRoadmap],
  docs: ["#view-docs", renderDocs],
  flags: ["#view-flags", renderFlags],
  worktrees: ["#view-worktrees", renderWorktrees],
  dependencies: ["#view-dependencies", renderDependencies],
  analytics: ["#view-analytics", renderAnalytics],
  scripts: ["#view-scripts", renderScripts],
};
async function load(tab) {
  const [sel, fn] = VIEWS[tab];
  try { await fn($(sel)); } catch (e) { $(sel).replaceChildren(el("div", { className: "card" }, "error: " + e.message)); }
}
// The tab title names the view and the fork (spec #43 U4), replacing a static
// per-fork string that named neither: every tab reads "<tab name> · <fork>".
// <fork> is the repo root basename, read from the same /health field the header
// breadcrumb renders, so the two can never disagree. It stays empty until
// /health answers — the title then omits the fork rather than naming one we
// have not confirmed.
let forkName = "";
function setDocumentTitle(tab) {
  const label = document.querySelector(
    `nav button[data-tab="${tab}"]`,
  )?.textContent || tab;
  const viewLabel = tab === "sprints" && sprintSelectedId
    ? `Sprint ${sprintSelectedId}` : label;
  document.title = forkName ? `${viewLabel} · ${forkName}` : viewLabel;
}
function show(tab) {
  activeTab = tab;
  for (const b of document.querySelectorAll("nav button")) {
    const on = b.dataset.tab === tab;
    b.classList.toggle("active", on);
    // Where the nav scrolls sideways (narrower windows), keep the active tab in view.
    if (on) b.scrollIntoView?.({ block: "nearest", inline: "nearest" });
  }
  for (const k of Object.keys(VIEWS)) $(VIEWS[k][0]).hidden = k !== tab;
  document.body.classList.toggle("interface-view", tab === "interface");
  if (tab !== "interface") {
    stopCatalogueWatch();
    chatStopReads();
    chatStopStream();
    chatStopHistoryPoll();
    chatStopReview();
    chatModeController = null;
  }
  if (tab !== "sprints") sprintStopPolling();
  setDocumentTitle(tab);
  load(tab);
}
// Hash routing: the active tab lives in the URL (#roadmap), so a refresh stays
// put (and re-fetches that tab) instead of snapping back to Shells. Tabs set the
// hash; hashchange drives show — back/forward and deep links work too. The
// roadmap tab carries its sub-view in the hash: #roadmap (board) | #roadmap-flow.
// The analytics tab does the same: #analytics (token) | #analytics-quota.
// Shells: #shells (Harness) | #shells-skill-assignments |
// #shells-default-models | #shells-runs.
let lastRoutedHash = null;
function routeFromHash() {
  const hash = location.hash;
  if (hash === lastRoutedHash) return;
  lastRoutedHash = hash;
  const raw = hash.slice(1);
  if (raw === "interface" || raw.startsWith("interface/")) {
    const [, shell = "", conversation = "", requestedMode = ""] = raw.split("/");
    const nextMode = requestedMode === "diff" ? "diff" : "chat";
    chatRouteShell = decodeURIComponent(shell);
    chatRouteConversation = decodeURIComponent(conversation);
    const sameOpenConversation = Boolean(
      chatModeController
      && chatModeController.shell === chatRouteShell
      && chatModeController.conversationId === chatRouteConversation
    );
    chatRouteMode = nextMode;
    if (sameOpenConversation) {
      chatModeController.setMode(nextMode);
      return;
    }
    show("interface");
    return;
  }
  if (raw === "" || raw === "shells" || raw.startsWith("shells-")) {
    shellTab = Object.entries(SHELL_TAB_HASH).find(([, hash]) => hash === raw)?.[0]
      || "harness";
    show("shells");
    return;
  }
  if (raw === "sprints" || raw.startsWith("sprints/")) {
    const parts = raw.split("/");
    const requested = parts.length === 1 ? null : Number(parts[1]);
    sprintRouteId = parts.length === 1
      ? null
      : (parts.length === 2 && Number.isInteger(requested) && requested > 0 ? requested : NaN);
    show("sprints");
    return;
  }
  if (raw === "roadmap" || raw.startsWith("roadmap-")) {
    const featureMatch = raw.match(/^roadmap-feature-(\d+)$/);
    roadmapFeatureId = featureMatch ? Number(featureMatch[1]) : null;
    roadmapView = raw === "roadmap-flow" ? "flow" : "board";
    show("roadmap");
    return;
  }
  if (raw === "analytics" || raw.startsWith("analytics-")) {
    anView = raw === "analytics-quota" ? "quota" : "tokens";
    show("analytics");
    return;
  }
  if (!VIEWS[raw]) shellTab = "harness";
  show(VIEWS[raw] ? raw : "shells");
}
document.querySelectorAll("nav button").forEach((b) => (b.onclick = () => { location.hash = b.dataset.tab; }));
window.addEventListener("hashchange", routeFromHash);
window.addEventListener("popstate", routeFromHash);
document.addEventListener("visibilitychange", () => {
  if (document.hidden) sprintStopPolling();
  else if (activeTab === "sprints") load("sprints");
});
// A tab coming back, or the network returning, is a good moment to retry a
// closed event stream: both bring the stream watch's next attempt forward.
document.addEventListener("visibilitychange", () => { if (!document.hidden) wakeSessionWatch(); });
window.addEventListener("online", () => wakeSessionWatch());
// Close any open popover menu on an outside click (one handler for all .gmenu).
document.addEventListener("mousedown", (e) => {
  for (const m of document.querySelectorAll(".gmenu:not([hidden])"))
    if (!m.parentElement.contains(e.target)) m.hidden = true;
});
// Esc dismisses the topmost modal.
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    const overlays = document.querySelectorAll(".modal-overlay");
    const overlay = overlays[overlays.length - 1];
    if (overlay?.closeModal) overlay.closeModal();
  }
});
$("#snapshot").onclick = async () => {
  setStatus("saving locally…");
  try {
    const r = await api("/snapshot", "POST");
    toast(r.output || "done");
    setStatus("saved locally");
  }
  catch (e) { toast("error: " + e.message); }
};
// In a window too narrow for all ten tabs the nav scrolls sideways with no
// scrollbar; a plain mouse wheel has no sideways axis, so turn it into one
// there. Everything else is left to the browser: ctrl+wheel and trackpad pinch
// (zoom), a gesture that is already sideways, a nav that fits, and a nav
// already at the end the wheel is heading for — so the page still scrolls.
function navWheel(e) {
  const nav = e.currentTarget;
  const room = nav.scrollWidth - nav.clientWidth;
  if (e.ctrlKey || room <= 0 || Math.abs(e.deltaY) <= Math.abs(e.deltaX)) return;
  if (e.deltaY < 0 ? nav.scrollLeft <= 0 : nav.scrollLeft >= room - 1) return;
  nav.scrollLeft += e.deltaY;
  e.preventDefault();
}
document.querySelector("nav").addEventListener("wheel", navWheel, { passive: false });
// Header chrome (spec #270): the settings drawer button.
$("#drawer-open").onclick = openSettingsDrawer;
(async () => {
  try {
    const h = await api("/health");
    $("#repo").textContent = h.repo;
    forkName = h.repo || "";
  }
  catch { setStatus("offline"); }
  routeFromHash();   // honor #tab on load (refresh / deep link), else Shells
})();
