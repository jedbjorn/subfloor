"""Chat file links, end to end in a real Chromium (flag #903, policy #499).

A shell's reply names a report, a screenshot or a source line in every shape
agents actually write: bare absolute paths, `inline code`, `file:///`, paths
with spaces, encoded paths, worktree-relative `shared/…` links, paths beside
punctuation. Each must render as a link through the real chat path — the
shipped `chatTranscriptItemNode` / `chatBubble` for a loaded transcript and
`chatUpdateTranscriptNode` for a streamed update — and a click must open the
page in a new tab through the real session-gated `/api/local-file/` route (or,
for a relative link, the conversation's own `/file/` route), or the source
viewer at the cited line. Fenced code, snippets, existing anchors,
prose, the engine's own relative routes and untrusted schemes stay as they
were, and nothing but a valid image embed is fetched before a click.

The page is served by the real transport and `dispatch_http` under the app
shell's CSP, from a temporary UI directory holding the vendored marked and
DOMPurify and the chat functions sliced verbatim out of `ui/app.js`. The
conversations are real rows in a temporary engine database, read through the
real conversation routes with the signed-in session: the client gets the
real projection (which carries no worktree), relative links resolve on the
server when clicked, confined to that conversation's worktree, and the
source viewer calls the real source route. The
Subfloor directory is a temporary tree; the browser profile is temporary and
headless.

Run:
    python3 -m pytest tests/test_chat_file_links_browser.py
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))

from test_ui_freshness import ENGINE, ServedAssetTestCase, server

ROOT = TESTS.parent
UI = ROOT / ".super-coder" / "ui"
APP = (UI / "app.js").read_text()
DRIVER = TESTS / "chat_file_links_cdp.cjs"


def _chrome() -> str | None:
    # Ubuntu Actions runners publish the packaged Chrome as CHROME_BIN.
    # Their standalone Chromium snapshot may have no usable sandbox.
    for name in (
        os.environ.get("SC_TEST_CHROMIUM"), os.environ.get("CHROME_BIN"),
        "chromium", "chromium-browser", "google-chrome", "google-chrome-stable",
    ):
        if name and shutil.which(name):
            return shutil.which(name)
    return None


CHROME = _chrome()
NODE = shutil.which("node")


def test_browser_selection_prefers_explicit_override_then_runner_chrome():
    with mock.patch.dict(os.environ, {"SC_TEST_CHROMIUM": "", "CHROME_BIN": "/runner/chrome"}), \
            mock.patch.object(shutil, "which", side_effect=lambda name: name):
        assert _chrome() == "/runner/chrome"
        os.environ["SC_TEST_CHROMIUM"] = "/custom/chromium"
        assert _chrome() == "/custom/chromium"
        os.environ["SC_TEST_CHROMIUM"] = os.environ["CHROME_BIN"] = ""
        assert _chrome() == "chromium"


def _function(name: str) -> str:
    match = re.search(rf"^(?:async )?function {name}\(", APP, re.MULTILINE)
    assert match, name
    return APP[match.start():APP.index("\n}\n", match.start()) + 3]


def _slice(start: str, end: str) -> str:
    return APP[APP.index(start):APP.index(end)]


# The shipped code, verbatim: DOM helpers, the session-aware fetch and the
# conversation API client, the Markdown pipeline and its link hooks, and the
# chat transcript path from the reply bubble to the source viewer.
SHIPPED = "\n".join([
    _slice("const $ = ", "// Forgiving model search"),
    _function("toast").replace("function toast(", "function shippedToast("),
    "const fmt = (n) => n.toLocaleString();",
    "let modalSequence = 0;",
    _function("openModal"),
    _slice("const LOCAL_FILE_SUFFIX", "async function api("),
    _function("sessionFetch"),
    _function("chatApi"),
    *(_function(name) for name in (
        "chatMessageTimeLabel", "chatShellLabel", "chatContextTokenLabel",
        "chatTokenCount", "chatContextPercent", "chatContextTokenTitle",
        "chatContextBasis", "chatUpdateContextTokens",
    )),
    _slice("function chatCollapseOtherReasoning", "function chatTranscriptAtBottom"),
    _function("chatTranscriptItemNode"),
    _function("chatUpdateTranscriptNode"),
])

HARNESS = r"""
const harness = { toasts: [], signIn: 0, projections: {} };
window.harness = harness;
function toast(message) { harness.toasts.push(String(message)); }
const isSignInRequired = (status) => status === 401;
function goToSignIn() { harness.signIn += 1; }
const chatShortTokens = (n) => String(n);

harness.render = async () => {
  const host = el("main", { className: "chat-transcript" });
  document.body.append(host);
  const bubbles = {};
  for (const chat of FIXTURE.chats) {
    // The real projection from the real route, as the Chats view gets it.
    const conversation = chat.conversation
      ? await chatApi(`/conversations/${chat.conversation}`)
      : { shell: { display_name: "Shell", shortname: "sh" } };
    if (chat.conversation) harness.projections[chat.name] = conversation;
    const item = {
      item_id: chat.name, kind: chat.kind || "assistant", segment: "answer",
      created_at: "2026-12-20 10:00:00", text: chat.streamFrom ?? chat.text,
    };
    const node = chatTranscriptItemNode(item, conversation, () => {});
    node.dataset.bubble = chat.name;
    host.append(node);
    // A streamed reply: the first frame, then the whole text in place.
    if (chat.streamFrom !== undefined)
      chatUpdateTranscriptNode(node, { ...item, text: chat.text }, () => {}, conversation);
    bubbles[chat.name] = {
      anchors: [...node.querySelectorAll(".md a")].map((a) => ({
        text: a.textContent,
        href: a.getAttribute("href"),
        target: a.getAttribute("target"),
        rel: a.getAttribute("rel"),
        source: a.classList.contains("chat-local-file-link"),
        code: Boolean(a.querySelector("code")),
      })),
      preAnchors: node.querySelectorAll("pre a").length,
      nestedAnchors: node.querySelectorAll("a a").length,
      scripts: node.querySelectorAll("script, iframe, object, embed").length,
      images: [...node.querySelectorAll("img")].map((img) => img.getAttribute("src")),
      text: node.querySelector(".md").textContent,
    };
  }
  // Markdown outside chat (docs, flags, specs) goes through mdBlock alone.
  const plain = {};
  for (const [name, text] of Object.entries(FIXTURE.plain || {})) {
    const block = mdBlock(text);
    document.body.append(block);
    plain[name] = {
      images: [...block.querySelectorAll("img")].map((img) => ({
        src: img.getAttribute("src"), title: img.getAttribute("title") })),
      text: block.textContent,
    };
  }
  return { bubbles, plain, projections: harness.projections };
};

harness.pointAt = (bubble, text, nth = 0) => {
  const node = document.querySelector(`[data-bubble="${bubble}"]`);
  const anchor = [...node.querySelectorAll(".md a")]
    .filter((a) => a.textContent === text)[nth];
  if (!anchor) return null;
  anchor.scrollIntoView({ block: "center" });
  const rect = anchor.getClientRects()[0];
  return { x: rect.left + Math.min(rect.width / 2, 8), y: rect.top + rect.height / 2,
    href: anchor.getAttribute("href") };
};

harness.modalState = async (expected) => {
  // The source viewer opens after its real API call returns.
  for (let i = 0; expected && i < 50 && !document.querySelector(".modal")
       && harness.toasts.length === 0; i += 1)
    await new Promise((resolve) => setTimeout(resolve, 50));
  const modal = document.querySelector(".modal");
  if (!modal) return null;
  return {
    title: modal.querySelector(".modal-title")?.textContent,
    location: modal.querySelector(".modal-count")?.textContent,
    selected: modal.querySelector(".chat-source-line.selected .chat-source-number")?.textContent || null,
    markdown: Boolean(modal.querySelector(".chat-source-markdown")),
  };
};
harness.closeModals = () => {
  for (const overlay of document.querySelectorAll(".modal-overlay")) overlay.closeModal();
};
"""

INDEX = """<!doctype html>
<html><head><meta charset="utf-8"><title>chat links harness</title></head>
<body>
  <script src="/vendor/marked.umd.js"></script>
  <script src="/vendor/purify.min.js"></script>
  <script src="/app.js"></script>
</body></html>
"""

# 1×1 PNG.
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360f8cfc0f01f0005000201e2b3a8"
    "fb0000000049454e44ae426082")

ROOT_CHAT = "cv_" + "1" * 32
AGENT_CHAT = "cv_" + "2" * 32


def route(path: Path | str) -> str:
    return "/api/local-file" + quote(str(path))


def relative_file(conversation: str, relative: str) -> str:
    return (f"/api/conversations/{conversation}/file/"
            + "/".join(quote(part, safe="") for part in relative.split("/")))


@unittest.skipUnless(CHROME and NODE, "chromium and node are required")
class ChatFileLinksBrowserTest(ServedAssetTestCase):

    def setUp(self):
        super().setUp()
        base = Path(self.tmp.name)
        # The directory Subfloor runs from: its `shared/` handoff folder with
        # a report folder whose name has spaces, a dated audit, media, source,
        # and an agent worktree with its own `shared/` and source.
        self.root = base / "subfloor"
        shared = self.root / "shared"
        weekly = shared / "Weekly and the Team Review"
        weekly.mkdir(parents=True)
        self.weekly = weekly / "Weekly and the Team Review.html"
        self.weekly.write_text(
            "<title>Weekly fixture</title><h1>Weekly</h1>"
            '<img src="chart.png" alt="chart"><script>document.title="ran"</script>')
        (weekly / "chart.png").write_bytes(PNG)
        self.audit = shared / "app-audit-2026-01-02.html"
        self.audit.write_text("<title>Audit fixture</title><p>audit</p>")
        self.report = shared / "report.html"
        self.report.write_text("<title>Report fixture</title><p>report</p>")
        self.shot = shared / "shot.png"
        self.shot.write_bytes(PNG)
        (self.root / "src").mkdir()
        self.app_py = self.root / "src" / "app.py"
        self.app_py.write_text("one = 1\ntwo = 2\nthree = 3\n")
        (self.root / "docs").mkdir()
        self.guide = self.root / "docs" / "guide.md"
        self.guide.write_text("# Guide\n\ntext\n")
        self.agent = self.root / ".sc-worktrees" / "agent-7"
        (self.agent / "shared").mkdir(parents=True)
        self.agent_report = self.agent / "shared" / "wt.html"
        self.agent_report.write_text("<title>Agent worktree fixture</title>")
        (self.agent / "my dir").mkdir()
        self.agent_py = self.agent / "my dir" / "tool.py"
        self.agent_py.write_text("a = 1\nb = 2\nc = 3\n")
        outside = base / "elsewhere"
        outside.mkdir()
        (outside / "leak.html").write_text("<title>LEAK</title>")
        patch = mock.patch.object(server, "REPO_ROOT", self.root)
        patch.start()
        self.addCleanup(patch.stop)
        real_read = server._read_local_file
        self.reads: list[str] = []

        def recording_read(raw, within=None):
            self.reads.append(raw)
            return real_read(raw, within)

        patch = mock.patch.object(server, "_read_local_file", side_effect=recording_read)
        patch.start()
        self.addCleanup(patch.stop)

        # A real engine database holding the signed-in operator's two chats:
        # one at the repository root (an admin shell), one in the agent
        # worktree. Nothing about either worktree reaches the browser.
        db = base / "shell.db"
        con = sqlite3.connect(db)
        con.executescript((ENGINE / "schema.sql").read_text())
        for migration in sorted((ENGINE / "migrations").glob("*.sql")):
            con.executescript(migration.read_text())
        con.execute("INSERT INTO users (user_id,username,is_active) VALUES (1,'operator',1)")
        con.execute(
            "INSERT INTO shells (shell_id,display_name,shortname,flavor,system_prompt,"
            "user_id,api_key) VALUES (1,'Admin','ADM1','admin','p',1,'k1'),"
            "(2,'Agent','agent-7','dev','p',1,'k2')")
        for number, (conversation_id, shell_id, worktree) in enumerate(
                ((ROOT_CHAT, 1, self.root), (AGENT_CHAT, 2, self.agent))):
            con.execute(
                "INSERT INTO conversations (conversation_id,shell_id,owner_user_id,"
                "harness,effort,worktree,state,title,starred,creation_idempotency_key,"
                "creation_request_hash,created_at,last_activity_at,closed_at) "
                "VALUES (?,?,1,'codex','high',?,'closed','Fixture',0,?,?,"
                "'2026-12-20 10:00:00','2026-12-20 10:00:00','2026-12-20 10:00:00')",
                (conversation_id, shell_id, str(worktree), f"k{number}", f"h{number}"))
        con.commit()
        con.close()
        patch = mock.patch.object(server.conversation_routes, "DB_PATH", db)
        patch.start()
        self.addCleanup(patch.stop)

        vendor = self.ui / "vendor"
        vendor.mkdir()
        for name in ("marked.umd.js", "purify.min.js"):
            shutil.copy(UI / "vendor" / name, vendor / name)
        (self.ui / "index.html").write_text(INDEX)

    def default_chats(self) -> list[dict]:
        r = str(self.root)
        weekly = str(self.weekly)
        reply = "\n".join([
            f"Report: {r}/shared/report.html.",
            f"Audit: `{r}/shared/app-audit-2026-01-02.html`",
            f"Bare spaced: {weekly}",
            f"[Open weekly]({weekly})",
            f"[Encoded weekly]({quote(weekly)})",
            f"File URL: file://{r}/shared/report.html",
            ("[Relative report](shared/report.html) and "
             "[Dot audit](./shared/app-audit-2026-01-02.html)"),
            "Bare relative shared/report.html and ./shared/shot.png",
            f'(see {r}/shared/shot.png), "{r}/shared/report.html";',
            f"Pair ({r}/shared/report.html),{r}/shared/shot.png",
            (f"Citation {r}/src/app.py:2:3 and [app line]({r}/src/app.py:2) "
             f"and `{r}/src/app.py:3`"),
            f"Guide {r}/docs/guide.md and [Relative guide](docs/guide.md)",
            "[Web](https://example.com/page) [Top](#top) [Status](/api/status)",
            ("[Sign in](signin.html) [Home](./index.html#flags) "
             "[Marked](vendor/marked.umd.js) [Flags](api/flags?x=1#y)"),
        ])
        negatives = "\n".join([
            "```text",
            f"{r}/shared/report.html",
            "```",
            "",
            (f"Snippet `cat {r}/shared/report.html | wc -l` and/or 24/7 km/h "
             "example.com/shared/a.html"),
            f"[label {r}/shared/report.html](https://example.com/x)",
            f"[bad](javascript:alert(1)) [data](data:text/html,hi) javascript:{r}/shared/report.html",
            (f"../secret/x.html /etc/hosts {r}/shared `shared/notes.py` "
             f"`{r}/shared/report.html --flag`"),
            f'<a href="https://example.com/raw">{r}/shared/report.html</a>',
            "",
            f"![Chart]({self.weekly.parent}/chart.png)",
        ])
        return [
            {"name": "reply", "conversation": ROOT_CHAT, "text": reply},
            {"name": "stream", "conversation": ROOT_CHAT, "streamFrom": "Writing the report…",
             "text": f"Done: [Open weekly]({weekly}) and `{r}/shared/app-audit-2026-01-02.html`"},
            {"name": "agent", "conversation": AGENT_CHAT,
             "text": ("[Agent report](shared/wt.html) and ./shared/wt.html and "
                      f"[Agent code](my%20dir/tool.py:2) and `{self.agent}/my dir/tool.py:2:3`")},
            {"name": "legacy", "text":
                f"[Relative report](shared/report.html) and {r}/shared/report.html"},
            {"name": "user", "kind": "user", "conversation": ROOT_CHAT,
             "text": f"Please fix `{r}/shared/report.html`"},
            {"name": "negatives", "conversation": ROOT_CHAT, "text": negatives},
        ]

    def run_browser(self, clicks: list[dict], chats: list[dict] | None = None,
                    plain: dict | None = None) -> dict:
        fixture = {"chats": chats or self.default_chats(), "plain": plain or {}}
        (self.ui / "app.js").write_text(
            "const FIXTURE = " + json.dumps(fixture) + ";\n" + SHIPPED + "\n" + HARNESS)
        name, value = self.browser.cookie.split("=", 1)
        with tempfile.TemporaryDirectory() as profile:
            plan = {
                "chrome": CHROME, "profile": profile,
                "origin": f"http://127.0.0.1:{self.port}",
                "cookie": {"name": name, "value": value},
                "clicks": clicks,
                "noSandbox": os.geteuid() == 0,
            }
            proc = subprocess.run([NODE, str(DRIVER), json.dumps(plan)],
                                  text=True, capture_output=True, timeout=180, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["signIn"], 0)
        # The client holds the real projections, and none names a directory.
        for projection in report["render"]["projections"].values():
            self.assertNotIn("worktree", projection)
            self.assertNotIn(str(self.root), json.dumps(projection))
        return report

    def page_fetches(self, report) -> list[str]:
        # Everything but the page, its scripts and the conversation
        # projections — a relative `/file/` fetch counts.
        return [p for p in report["fetchedBeforeClicks"]
                if not p.startswith("/vendor/")
                and not re.fullmatch(r"/api/conversations/cv_[0-9a-f]{32}", p)
                and p not in {"/app.js", "/favicon.ico"}]

    def test_every_written_shape_links_and_opens(self):
        r = str(self.root)
        clicks = [
            {"bubble": "reply", "text": str(self.weekly), "expect": "tab"},
            {"bubble": "reply", "text": "Open weekly", "expect": "tab"},
            {"bubble": "reply", "text": f"{r}/shared/app-audit-2026-01-02.html", "expect": "tab"},
            {"bubble": "reply", "text": "Relative report", "expect": "tab"},
            {"bubble": "reply", "text": f"{r}/shared/shot.png", "expect": "tab", "nth": 1},
            {"bubble": "reply", "text": f"{r}/src/app.py:2:3", "expect": "modal"},
            {"bubble": "reply", "text": f"{r}/docs/guide.md", "expect": "modal"},
            {"bubble": "reply", "text": "Relative guide", "expect": "modal"},
            {"bubble": "stream", "text": "Open weekly", "expect": "tab"},
            {"bubble": "agent", "text": "Agent report", "expect": "tab"},
            {"bubble": "agent", "text": "Agent code", "expect": "modal"},
            {"bubble": "agent", "text": f"{self.agent}/my dir/tool.py:2:3", "expect": "modal"},
        ]
        report = self.run_browser(clicks)
        bubbles = report["render"]["bubbles"]

        def anchors(name):
            return {a["text"]: a for a in bubbles[name]["anchors"]}

        weekly = route(self.weekly)
        audit = route(self.audit)
        rep = route(self.report)
        shot = route(self.shot)
        got = anchors("reply")
        expected = {
            f"{r}/shared/report.html": rep,           # bare, before a full stop
            f"{r}/shared/app-audit-2026-01-02.html": audit,  # inline code
            str(self.weekly): weekly,                 # bare, with spaces
            "Open weekly": weekly,                    # labelled, unescaped spaces
            "Encoded weekly": weekly,                 # labelled, encoded
            f"file://{r}/shared/report.html": rep,    # file:/// URL
            # worktree-relative: resolved by the server for this conversation
            "Relative report": relative_file(ROOT_CHAT, "shared/report.html"),
            "Dot audit": relative_file(ROOT_CHAT, "shared/app-audit-2026-01-02.html"),
            "shared/report.html": relative_file(ROOT_CHAT, "shared/report.html"),
            "./shared/shot.png": relative_file(ROOT_CHAT, "shared/shot.png"),
            f"{r}/shared/shot.png": shot,             # in parentheses, and after `),`
            f"{r}/src/app.py:2:3": quote(f"{r}/src/app.py") + ":2:3",
            "app line": f"{r}/src/app.py:2",
            f"{r}/src/app.py:3": quote(f"{r}/src/app.py") + ":3",
            f"{r}/docs/guide.md": quote(f"{r}/docs/guide.md"),
            "Relative guide": f"/api/conversations/{ROOT_CHAT}/source?relative=docs%2Fguide.md",
            "Web": "https://example.com/page",
            "Top": "#top",
            "Status": "/api/status",
            # the engine's own relative routes keep their hrefs
            "Sign in": "signin.html",
            "Home": "./index.html#flags",
            "Marked": "vendor/marked.umd.js",
            "Flags": "api/flags?x=1#y",
        }
        self.assertEqual({k: v["href"] for k, v in got.items()}, expected)
        hrefs = [a["href"] for a in bubbles["reply"]["anchors"]]
        # Bare, `file://`, quoted and the `(…),` pair: two report links and two
        # shot links come from the punctuation lines, not one merged anchor.
        self.assertEqual(hrefs.count(rep), 4)
        self.assertEqual(hrefs.count(shot), 2)
        self.assertNotIn(f"{r}/shared/report.html),{r}/shared/shot.png", got)
        engine = {"Sign in", "Home", "Marked", "Flags", "Top"}
        for text, anchor in got.items():
            with self.subTest(text=text):
                if text == "Top":
                    self.assertIsNone(anchor["target"])
                    continue
                self.assertEqual(anchor["target"], "_blank")
                self.assertEqual(anchor["rel"], "noopener noreferrer")
                cited = text in {f"{r}/src/app.py:2:3", "app line", f"{r}/src/app.py:3",
                                 f"{r}/docs/guide.md", "Relative guide"}
                self.assertEqual(anchor["source"], cited and text not in engine)
        self.assertTrue(got[f"{r}/shared/app-audit-2026-01-02.html"]["code"])
        self.assertIn(f"Report: {r}/shared/report.html.", bubbles["reply"]["text"])

        # A streamed update rewires the replaced body.
        self.assertEqual({a["text"]: a["href"] for a in bubbles["stream"]["anchors"]},
                         {"Open weekly": weekly,
                          f"{r}/shared/app-audit-2026-01-02.html": audit})
        # Relative links in the agent chat are scoped to ITS conversation.
        agent = relative_file(AGENT_CHAT, "shared/wt.html")
        self.assertEqual(
            [(a["text"], a["href"]) for a in bubbles["agent"]["anchors"]],
            [("Agent report", agent), ("./shared/wt.html", agent),
             ("Agent code", f"/api/conversations/{AGENT_CHAT}/source?relative=my%20dir%2Ftool.py"),
             (f"{self.agent}/my dir/tool.py:2:3", quote(str(self.agent_py)) + ":2:3")])
        # Without a conversation, absolute paths still link and a relative
        # one is left as written rather than guessing a root.
        self.assertEqual([(a["text"], a["href"]) for a in bubbles["legacy"]["anchors"]],
                         [("Relative report", "shared/report.html"),
                          (f"{r}/shared/report.html", rep)])
        self.assertEqual([a["href"] for a in bubbles["user"]["anchors"]], [rep])

        negatives = bubbles["negatives"]
        self.assertEqual(negatives["preAnchors"], 0)
        self.assertEqual(negatives["nestedAnchors"], 0)
        self.assertEqual(negatives["scripts"], 0)
        # A spaced image embed is never turned into an <img> (that would fetch
        # it unasked); its path is still one click away.
        self.assertEqual(negatives["images"], [])
        chart = self.weekly.parent / "chart.png"
        self.assertEqual(
            [(a["text"], a["href"]) for a in negatives["anchors"]],
            [(f"label {r}/shared/report.html", "https://example.com/x"),
             ("bad", None), ("data", None),
             (f"{r}/shared/report.html", "https://example.com/raw"),
             (str(chart), route(chart))])

        # History alone fetched no file.
        self.assertEqual(self.page_fetches(report), [])

        results = {(c["bubble"], c["text"]): c for c in report["clicks"]}
        for click in clicks:
            entry = results[(click["bubble"], click["text"])]
            with self.subTest(click=click["text"], bubble=click["bubble"]):
                self.assertNotIn("error", entry)
                if click["expect"] == "tab":
                    self.assertIsNone(entry["modal"])
                    tab = entry["tab"]
                    self.assertEqual(tab["href"], entry["anchorHref"])
                    self.assertEqual(tab["status"], 200)
                    self.assertTrue(tab["openerIsNull"])
                    self.assertNotEqual(tab["title"], "ran")  # scripts blocked
                else:
                    self.assertNotIn("tab", entry)
                    self.assertIsNotNone(entry["modal"])
        tabs = {c["text"] + "@" + c["bubble"]: c["tab"] for c in report["clicks"] if "tab" in c}
        self.assertEqual(tabs[f"{self.weekly}@reply"]["title"], "Weekly fixture")
        self.assertEqual(tabs[f"{self.weekly}@reply"]["images"], [True])
        self.assertEqual(tabs["Open weekly@stream"]["title"], "Weekly fixture")
        self.assertEqual(tabs[f"{r}/shared/app-audit-2026-01-02.html@reply"]["title"],
                         "Audit fixture")
        self.assertEqual(tabs["Relative report@reply"]["title"], "Report fixture")
        self.assertEqual(tabs["Agent report@agent"]["title"], "Agent worktree fixture")

        modals = {(c["bubble"], c["text"]): c["modal"] for c in report["clicks"]
                  if c["expect"] == "modal"}
        self.assertEqual(modals[("reply", f"{r}/src/app.py:2:3")],
                         {"title": "src/app.py", "location": "line 2:3", "selected": "2",
                          "markdown": False})
        self.assertEqual(modals[("reply", f"{r}/docs/guide.md")]["title"], "docs/guide.md")
        self.assertTrue(modals[("reply", f"{r}/docs/guide.md")]["markdown"])
        self.assertEqual(modals[("reply", "Relative guide")]["title"], "docs/guide.md")
        self.assertEqual(modals[("agent", "Agent code")],
                         {"title": "my dir/tool.py", "location": "line 2", "selected": "2",
                          "markdown": False})
        self.assertEqual(modals[("agent", f"{self.agent}/my dir/tool.py:2:3")]["selected"], "2")
        self.assertEqual(report["toasts"], [])

        # Only the clicked files (and the report's own image) were read, all
        # through the gated route.
        self.assertEqual(sorted(set(self.reads)), sorted({
            str(self.weekly), str(self.weekly.parent / "chart.png"), str(self.audit),
            str(self.report), str(self.shot), str(self.agent_report)}))

    def test_valid_image_embeds_load_as_before(self):
        """A valid Markdown image, with or without a title — escaped
        apostrophes and punctuation included — renders as an image and loads
        when the message renders, as before this change, in an ordinary and
        a streamed reply and outside chat. Ordinary links do not load, and a
        malformed spaced image stays text and is never fetched."""
        r = str(self.root)
        valid = f"![Screenshot]({r}/shared/shot.png 'Bob\\'s screenshot, v2!')"
        text = "\n".join([
            valid,
            f"![Plain]({r}/shared/shot.png)",
            f"![Spaced]({r}/shared/a b.png)",
            f"See [the report]({r}/shared/report.html).",
        ])
        chats = [
            {"name": "images", "conversation": ROOT_CHAT, "text": text},
            {"name": "streamed", "conversation": ROOT_CHAT, "streamFrom": "Writing…",
             "text": text},
        ]
        report = self.run_browser([], chats, plain={"doc": text})
        shot = route(self.shot)
        for name in ("images", "streamed"):
            with self.subTest(bubble=name):
                bubble = report["render"]["bubbles"][name]
                self.assertEqual(bubble["images"], [shot, shot])
                self.assertIn(f"![Spaced]({r}/shared/a b.png)", bubble["text"])
                self.assertNotIn("Bob", bubble["text"])
                # the malformed embed's path is a link, one click away
                self.assertEqual([a["href"] for a in bubble["anchors"]],
                                 [route(self.root / "shared" / "a b.png"), route(self.report)])
        doc = report["render"]["plain"]["doc"]
        self.assertEqual(doc["images"], [
            {"src": shot, "title": "Bob's screenshot, v2!"},
            {"src": shot, "title": None}])
        self.assertIn(f"![Spaced]({r}/shared/a b.png)", doc["text"])
        self.assertEqual(set(self.page_fetches(report)), {shot})
        self.assertEqual(set(self.reads), {str(self.shot)})

    def test_a_replaced_worktree_fails_closed(self):
        """The chat's recorded worktree is replaced by a symlink to another
        checkout holding files with the same names. Clicking a relative page,
        its media and a relative source citation shows none of the other
        checkout's bytes, offers no project copy and names no path."""
        sibling = self.root / ".sc-worktrees" / "sibling"
        (sibling / "shared").mkdir(parents=True)
        (sibling / "shared" / "wt.html").write_text("<title>FOREIGN</title>")
        (sibling / "shared" / "wt.png").write_bytes(PNG)
        (sibling / "shared" / "wt.py").write_text("FOREIGN = 1\n")
        (self.root / "shared" / "wt.html").write_text("<title>Project copy</title>")
        self.agent.rename(self.agent.with_name("agent-7-saved"))
        self.agent.symlink_to(sibling, target_is_directory=True)
        chats = [{"name": "moved", "conversation": AGENT_CHAT, "text": (
            "[Report](shared/wt.html) and [Shot](shared/wt.png) and "
            "[Code](shared/wt.py:1)")}]
        clicks = [
            {"bubble": "moved", "text": "Report", "expect": "tab",
             "follow": "#project-shared"},
            {"bubble": "moved", "text": "Shot", "expect": "tab"},
            {"bubble": "moved", "text": "Code", "expect": "modal"},
        ]
        report = self.run_browser(clicks, chats)
        results = {c["text"]: c for c in report["clicks"]}
        for label in ("Report", "Shot"):
            with self.subTest(click=label):
                tab = results[label]["tab"]
                self.assertEqual(tab["status"], 404)
                self.assertEqual(tab["text"], "outside this chat's worktree")
                self.assertEqual(tab["links"], [])
                self.assertNotEqual(tab["title"], "FOREIGN")
                self.assertEqual(tab["images"], [])
        self.assertIsNone(results["Report"]["followed"])
        self.assertIsNone(results["Code"]["modal"])
        self.assertEqual(len(report["toasts"]), 1)
        self.assertNotIn("FOREIGN", report["toasts"][0])
        self.assertNotIn(str(self.root), report["toasts"][0])

    def test_a_project_root_chat_stays_out_of_a_relocated_container(self):
        """The `.sc-worktrees` container is moved and left behind as a
        symlink. A project-root chat's relative links into it — by name, by
        its new name, page or source — open nothing of the other checkout."""
        (self.root / ".sc-worktrees").rename(self.root / "moved")
        (self.root / ".sc-worktrees").symlink_to(self.root / "moved")
        chats = [{"name": "root", "conversation": ROOT_CHAT, "text": (
            "[By name](.sc-worktrees/agent-7/shared/wt.html) and "
            "[Moved](moved/agent-7/shared/wt.html) and "
            "[Moved code](moved/agent-7/my%20dir/tool.py:2) and [Own](shared/report.html)")}]
        clicks = [
            {"bubble": "root", "text": "By name", "expect": "tab"},
            {"bubble": "root", "text": "Moved", "expect": "tab"},
            {"bubble": "root", "text": "Moved code", "expect": "modal"},
            {"bubble": "root", "text": "Own", "expect": "tab"},
        ]
        report = self.run_browser(clicks, chats)
        results = {c["text"]: c for c in report["clicks"]}
        self.assertEqual(results["By name"]["tab"]["status"], 403)
        self.assertEqual((results["Moved"]["tab"]["status"], results["Moved"]["tab"]["text"]),
                         (404, "outside this chat's worktree"))
        for label in ("By name", "Moved"):
            self.assertNotIn("Agent worktree fixture", results[label]["tab"]["title"])
            self.assertNotIn("Agent worktree fixture", results[label]["tab"]["text"])
        self.assertIsNone(results["Moved code"]["modal"])
        self.assertEqual(len(report["toasts"]), 1)
        self.assertEqual((results["Own"]["tab"]["status"], results["Own"]["tab"]["title"]),
                         (200, "Report fixture"))

    def test_relative_shared_links_in_a_separate_worktree(self):
        """Production shape: the project handoff folder `REPO_ROOT/shared`
        and a chat running in its own worktree, whose `shared/` holds one
        report (also in the project folder, as a different copy); a second
        report, with spaces in its name, exists only in the project folder;
        a third entry is a symlink to another checkout's report. The
        worktree copy opens with its own sibling image; the project-only
        report misses honestly and its miss page names the project copy as a
        separate link that opens that exact report; the link into another
        checkout is refused; an exact absolute link to the missing file fails
        without an offer; spaced, encoded and punctuation-joined relative
        paths in prose, code and a streamed update link and open on their
        own."""
        wt = self.agent
        notes = wt / "shared" / "Team Review Notes"
        notes.mkdir()
        (notes / "Team Review Notes.html").write_text(
            '<title>Worktree notes</title><img src="note shot.png" alt="n">')
        (notes / "note shot.png").write_bytes(PNG)
        (wt / "shared" / "one.html").write_text("<title>Worktree copy</title>")
        (wt / "shared" / "a.html").write_text("<title>Pair A</title>")
        (wt / "shared" / "b.png").write_bytes(PNG)
        (wt / "shared" / "x,y.html").write_text("<title>Comma name</title>")
        (wt / "Review Notes").mkdir()
        (wt / "Review Notes" / "b.png").write_bytes(PNG)
        # A page whose images name `pic.png;v2.png`, literally and as `%3B`;
        # `pic.png` is a real file that is not an image, so a server that cut
        # the name at `;` would serve it and the image would not load.
        params = wt / "shared" / "params"
        params.mkdir()
        # The same for names whose `;`-cut stem is a review API suffix.
        (params / "page.html").write_text(
            '<title>Params</title><img src="pic.png;v2.png" alt="literal">'
            '<img src="pic.png%3Bv2.png" alt="escaped">'
            '<img src="review-targets;v2.png"><img src="review-targets%3Bv2.png">'
            '<img src="review-observations;v2.png"><img src="review-observations%3Bv2.png">')
        (params / "pic.png").write_bytes(b"NOT AN IMAGE")
        for name in ("pic.png", "review-targets", "review-observations"):
            (params / f"{name};v2.png").write_bytes(PNG)
        project_one = self.root / "shared" / "one.html"
        project_one.write_text("<title>Project copy</title>")
        root_only_dir = self.root / "shared" / "Root Only Review"
        root_only_dir.mkdir()
        root_only = root_only_dir / "Root Only Review.html"
        root_only.write_text("<title>Project only</title>")
        other = self.root / ".sc-worktrees" / "other" / "shared"
        other.mkdir(parents=True)
        (other / "report.html").write_text("<title>FOREIGN</title>")
        (wt / "shared" / "linked.html").symlink_to(other / "report.html")
        root_only_rel = "shared/Root Only Review/Root Only Review.html"
        spaced = "shared/Team Review Notes/Team Review Notes.html"
        encoded = spaced.replace(" ", "%20")
        text = "\n".join([
            f"Bare spaced: {spaced}",
            f"Code spaced: `./{spaced}`",
            f"Encoded: {encoded}.",
            f"[One](shared/one.html) and [Root only]({root_only_rel.replace(' ', '%20')})",
            "[Linked](shared/linked.html)",
            f"[Params rel](shared/params/page.html) and [Params abs]({params}/page.html)",
            f"Exact miss: {wt}/{root_only_rel}",
            (f"[Cite](file://{wt}/my dir/tool.py:3) and "
             f"[Remote](file://other.example{wt}/my dir/tool.py:3)"),
            "```",
            spaced,
            "```",
            f"Snippet `open {spaced} now` and prose shared/ is where/when reports go.",
        ])
        pairs = "\n".join([
            "Comma shared/a.html,shared/b.png",
            "Semicolon shared/a.html;shared/b.png",
            f"Mixed {wt}/shared/a.html,shared/b.png",
            "Kept shared/x,y.html",
            "Escaped comma shared/a.html,Review%20Notes/b.png",
            "Escaped semicolon shared/a.html;Review%20Notes/b.png",
            "Escaped start Review%20Notes/b.png",
        ])
        chats = [
            {"name": "wt", "conversation": AGENT_CHAT, "text": text},
            {"name": "wt-stream", "conversation": AGENT_CHAT, "streamFrom": "Writing…",
             "text": f"Ready: {spaced}"},
            {"name": "pairs", "conversation": AGENT_CHAT, "text": pairs},
        ]
        clicks = [
            {"bubble": "wt", "text": spaced, "expect": "tab"},
            {"bubble": "wt", "text": f"./{spaced}", "expect": "tab"},
            {"bubble": "wt", "text": encoded, "expect": "tab"},
            {"bubble": "wt", "text": "One", "expect": "tab"},
            {"bubble": "wt", "text": "Root only", "expect": "tab", "follow": "#project-shared"},
            {"bubble": "wt", "text": "Linked", "expect": "tab", "follow": "#project-shared"},
            {"bubble": "wt", "text": f"{wt}/{root_only_rel}", "expect": "tab",
             "follow": "#project-shared"},
            {"bubble": "wt", "text": "Cite", "expect": "modal"},
            {"bubble": "wt", "text": "Params rel", "expect": "tab"},
            {"bubble": "wt", "text": "Params abs", "expect": "tab"},
            {"bubble": "wt-stream", "text": spaced, "expect": "tab"},
            {"bubble": "pairs", "text": "shared/a.html", "expect": "tab"},
            {"bubble": "pairs", "text": "shared/b.png", "expect": "tab"},
            {"bubble": "pairs", "text": "shared/a.html", "expect": "tab", "nth": 1},
            {"bubble": "pairs", "text": "shared/b.png", "expect": "tab", "nth": 1},
            {"bubble": "pairs", "text": f"{wt}/shared/a.html", "expect": "tab"},
            {"bubble": "pairs", "text": "shared/b.png", "expect": "tab", "nth": 2},
            {"bubble": "pairs", "text": "shared/x,y.html", "expect": "tab"},
            {"bubble": "pairs", "text": "shared/a.html", "expect": "tab", "nth": 2},
            {"bubble": "pairs", "text": "Review%20Notes/b.png", "expect": "tab"},
            {"bubble": "pairs", "text": "shared/a.html", "expect": "tab", "nth": 3},
            {"bubble": "pairs", "text": "Review%20Notes/b.png", "expect": "tab", "nth": 1},
            {"bubble": "pairs", "text": "Review%20Notes/b.png", "expect": "tab", "nth": 2},
        ]
        report = self.run_browser(clicks, chats)
        notes_link = relative_file(AGENT_CHAT, spaced)
        got = [(a["text"], a["href"]) for a in report["render"]["bubbles"]["wt"]["anchors"]]
        self.assertEqual(got, [
            (spaced, notes_link),
            (f"./{spaced}", notes_link),
            (encoded, notes_link),
            ("One", relative_file(AGENT_CHAT, "shared/one.html")),
            ("Root only", relative_file(AGENT_CHAT, root_only_rel)),
            ("Linked", relative_file(AGENT_CHAT, "shared/linked.html")),
            ("Params rel", relative_file(AGENT_CHAT, "shared/params/page.html")),
            ("Params abs", route(params / "page.html")),
            (f"{wt}/{root_only_rel}", route(wt / root_only_rel)),
            ("Cite", f"{quote(str(wt))}/my%20dir/tool.py:3"),
            ("Remote", None),  # a file URL naming another host stays dropped
        ])
        self.assertEqual(report["render"]["bubbles"]["wt"]["preAnchors"], 0)
        self.assertEqual(
            [(a["text"], a["href"])
             for a in report["render"]["bubbles"]["wt-stream"]["anchors"]],
            [(spaced, notes_link)])
        a_link = relative_file(AGENT_CHAT, "shared/a.html")
        b_link = relative_file(AGENT_CHAT, "shared/b.png")
        notes_b = relative_file(AGENT_CHAT, "Review Notes/b.png")
        self.assertEqual(
            [(a["text"], a["href"]) for a in report["render"]["bubbles"]["pairs"]["anchors"]],
            [("shared/a.html", a_link), ("shared/b.png", b_link),
             ("shared/a.html", a_link), ("shared/b.png", b_link),
             (f"{wt}/shared/a.html", route(wt / "shared" / "a.html")), ("shared/b.png", b_link),
             ("shared/x,y.html", relative_file(AGENT_CHAT, "shared/x,y.html")),
             ("shared/a.html", a_link), ("Review%20Notes/b.png", notes_b),
             ("shared/a.html", a_link), ("Review%20Notes/b.png", notes_b),
             ("Review%20Notes/b.png", notes_b)])
        self.assertEqual(self.page_fetches(report), [])

        results = {(c["bubble"], c["text"]): c for c in report["clicks"]}
        for key in [("wt", spaced), ("wt", f"./{spaced}"), ("wt", encoded),
                    ("wt-stream", spaced)]:
            with self.subTest(click=key):
                tab = results[key]["tab"]
                self.assertEqual((tab["status"], tab["title"]), (200, "Worktree notes"))
                self.assertEqual(tab["href"], notes_link)
                # its sibling image came through the same scoped route
                self.assertEqual(tab["images"], [True])
        # Each half of a punctuation-joined pair opens on its own.
        pair_tabs = [entry["tab"] for click, entry in zip(clicks, report["clicks"])
                     if click["bubble"] == "pairs"]
        self.assertEqual([(t["status"], t["href"]) for t in pair_tabs], [
            (200, a_link), (200, b_link), (200, a_link), (200, b_link),
            (200, route(wt / "shared" / "a.html")), (200, b_link),
            (200, relative_file(AGENT_CHAT, "shared/x,y.html")),
            (200, a_link), (200, notes_b), (200, a_link), (200, notes_b), (200, notes_b)])
        self.assertEqual([t["title"] for t in pair_tabs if t["href"].endswith(".html")],
                         ["Pair A", "Pair A", "Pair A", "Comma name", "Pair A", "Pair A"])
        # A `;` in a sibling image's name is part of the name on both routes:
        # both images load (the `pic.png` prefix is not an image).
        for label in ("Params rel", "Params abs"):
            with self.subTest(click=label):
                tab = results[("wt", label)]["tab"]
                self.assertEqual((tab["status"], tab["title"]), (200, "Params"))
                self.assertEqual(tab["images"], [True] * 6)
        # The worktree copy wins over the project's conflicting copy.
        one = results[("wt", "One")]["tab"]
        self.assertEqual((one["status"], one["title"]), (200, "Worktree copy"))
        # The project-only report: an honest miss that names the project copy
        # as a different file, and that link opens exactly that report.
        miss = results[("wt", "Root only")]
        self.assertEqual(miss["tab"]["status"], 404)
        self.assertEqual(miss["tab"]["title"], "Not in this chat's worktree")
        self.assertIn(f"No such file in this chat's worktree: {root_only_rel}",
                      miss["tab"]["text"])
        self.assertNotIn(str(wt), miss["tab"]["text"])
        self.assertIn("different copy", miss["tab"]["text"])
        self.assertEqual(miss["tab"]["links"], [route(root_only)])
        self.assertEqual(miss["followed"]["status"], 200)
        self.assertEqual(miss["followed"]["title"], "Project only")
        self.assertEqual(miss["followed"]["href"], route(root_only))
        # A link into another checkout is refused, with nothing offered.
        linked = results[("wt", "Linked")]
        self.assertEqual(linked["tab"]["status"], 404)
        self.assertEqual(linked["tab"]["text"], "outside this chat's worktree")
        self.assertEqual(linked["tab"]["links"], [])
        self.assertIsNone(linked["followed"])
        # An exact absolute link stays exact: a plain miss, nothing offered.
        exact = results[("wt", f"{wt}/{root_only_rel}")]
        self.assertEqual(exact["tab"]["status"], 404)
        self.assertEqual(exact["tab"]["links"], [])
        self.assertEqual(exact["tab"]["text"], "no such file on the API server's filesystem")
        self.assertIsNone(exact["followed"])
        # A local file:/// citation keeps its source target.
        cite = results[("wt", "Cite")]["modal"]
        self.assertEqual((cite["title"], cite["selected"]), ("my dir/tool.py", "3"))
        self.assertEqual(report["toasts"], [])
        # The project's conflicting copy and the foreign report were never
        # read; the misses were tried at the worktree path only, and the
        # project-only report was read once, when its link was clicked.
        self.assertNotIn(str(project_one), self.reads)
        self.assertNotIn(str(other / "report.html"), self.reads)
        self.assertEqual(self.reads.count(str(root_only)), 1)
        self.assertEqual(self.reads.count(str(wt / root_only_rel)), 2)


if __name__ == "__main__":
    unittest.main()
