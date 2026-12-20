"""Chat file links, end to end in a real Chromium (flag #903, policy #499).

A shell's reply names a report, a screenshot or a source line in every shape
agents actually write: bare absolute paths, `inline code`, `file:///`, paths
with spaces, encoded paths, worktree-relative `shared/…` links, paths beside
punctuation. Each must render as a link through the real chat path — the
shipped `chatTranscriptItemNode` / `chatBubble` for a loaded transcript and
`chatUpdateTranscriptNode` for a streamed update — and a click must open the
page in a new tab through the real session-gated `/api/local-file/` route, or
the source viewer at the cited line. Fenced code, snippets, existing anchors,
prose and untrusted schemes stay as they were, and nothing is fetched before a
click.

The page is served by the real transport and `dispatch_http` under the app
shell's CSP, from a temporary UI directory holding the vendored marked and
DOMPurify and the chat functions sliced verbatim out of `ui/app.js`. Only the
source API answer and the transcript data are stand-ins. The Subfloor
directory is a temporary tree; the browser profile is temporary and headless.

Run:
    python3 -m pytest tests/test_chat_file_links_browser.py
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))

from test_ui_freshness import ServedAssetTestCase, server

ROOT = TESTS.parent
UI = ROOT / ".super-coder" / "ui"
APP = (UI / "app.js").read_text()
DRIVER = TESTS / "chat_file_links_cdp.cjs"


def _chrome() -> str | None:
    for name in (os.environ.get("SC_TEST_CHROMIUM"), "chromium", "chromium-browser",
                 "google-chrome", "google-chrome-stable"):
        if name and shutil.which(name):
            return shutil.which(name)
    return None


CHROME = _chrome()
NODE = shutil.which("node")


def _function(name: str) -> str:
    match = re.search(rf"^(?:async )?function {name}\(", APP, re.MULTILINE)
    assert match, name
    return APP[match.start():APP.index("\n}\n", match.start()) + 3]


def _slice(start: str, end: str) -> str:
    return APP[APP.index(start):APP.index(end)]


# The shipped code, verbatim: DOM helpers, the Markdown pipeline and its link
# hooks, and the chat transcript path from the reply bubble to the source
# viewer. Stand-ins below cover only what lives behind the network.
SHIPPED = "\n".join([
    _slice("const $ = ", "// Forgiving model search"),
    _function("toast").replace("function toast(", "function shippedToast("),
    "const fmt = (n) => n.toLocaleString();",
    "let modalSequence = 0;",
    _function("openModal"),
    _slice("const LOCAL_FILE_SUFFIX", "async function api("),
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
const harness = { toasts: [], sourceRequests: [] };
window.harness = harness;
function toast(message) { harness.toasts.push(String(message)); }
const chatShortTokens = (n) => String(n);
// The source API's answer for a file in the fixture tree (the API itself is
// covered by the conversation API suite).
async function chatApi(path) {
  harness.sourceRequests.push(path);
  const requested = new URLSearchParams(path.split("?")[1]).get("path");
  const file = FIXTURE.sources[requested];
  if (!file) throw Object.assign(new Error("source file is unavailable"),
    { code: "SOURCE_UNAVAILABLE" });
  return { relative_path: file.relative, bytes: file.content.length, content: file.content };
}

harness.render = () => {
  const host = el("main", { className: "chat-transcript" });
  document.body.append(host);
  const bubbles = {};
  for (const chat of FIXTURE.chats) {
    const conversation = {
      conversation_id: "cv_" + "a".repeat(32),
      shell: { display_name: "Shell", shortname: "sh" },
      ...(chat.worktree ? { worktree: chat.worktree } : {}),
    };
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
      images: node.querySelectorAll("img").length,
      text: node.querySelector(".md").textContent,
    };
  }
  return bubbles;
};

harness.pointAt = (bubble, text) => {
  const node = document.querySelector(`[data-bubble="${bubble}"]`);
  const anchor = [...node.querySelectorAll(".md a")].find((a) => a.textContent === text);
  if (!anchor) return null;
  anchor.scrollIntoView({ block: "center" });
  const rect = anchor.getClientRects()[0];
  return { x: rect.left + Math.min(rect.width / 2, 8), y: rect.top + rect.height / 2,
    href: anchor.getAttribute("href") };
};

harness.modalState = () => {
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


def route(path: Path | str) -> str:
    return "/api/local-file" + quote(str(path))


@unittest.skipUnless(CHROME and NODE, "chromium and node are required")
class ChatFileLinksBrowserTest(ServedAssetTestCase):

    def setUp(self):
        super().setUp()
        base = Path(self.tmp.name)
        # The directory Subfloor runs from, with a report folder whose name
        # has spaces, a dated audit, media, source and an agent worktree.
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
        (shared / "shot.png").write_bytes(PNG)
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
        outside = base / "elsewhere"
        outside.mkdir()
        (outside / "leak.html").write_text("<title>LEAK</title>")
        patch = mock.patch.object(server, "REPO_ROOT", self.root)
        patch.start()
        self.addCleanup(patch.stop)
        real_read = server._read_local_file
        self.reads: list[str] = []

        def recording_read(raw):
            self.reads.append(raw)
            return real_read(raw)

        patch = mock.patch.object(server, "_read_local_file", side_effect=recording_read)
        patch.start()
        self.addCleanup(patch.stop)

        vendor = self.ui / "vendor"
        vendor.mkdir()
        for name in ("marked.umd.js", "purify.min.js"):
            shutil.copy(UI / "vendor" / name, vendor / name)
        (self.ui / "index.html").write_text(INDEX)

    def fixture(self, chats: list[dict] | None = None) -> dict:
        r = str(self.root)
        weekly = str(self.weekly)
        weekly_encoded = quote(weekly)
        reply = "\n".join([
            f"Report: {r}/shared/report.html.",
            f"Audit: `{r}/shared/app-audit-2026-01-02.html`",
            f"Bare spaced: {weekly}",
            f"[Open weekly]({weekly})",
            f"[Encoded weekly]({weekly_encoded})",
            f"File URL: file://{r}/shared/report.html",
            ("[Relative report](shared/report.html) and "
             "[Dot audit](./shared/app-audit-2026-01-02.html)"),
            "Bare relative shared/report.html and ./shared/shot.png",
            f'(see {r}/shared/shot.png), "{r}/shared/report.html";',
            (f"Citation {r}/src/app.py:2:3 and [app line]({r}/src/app.py:2) "
             f"and `{r}/src/app.py:3`"),
            f"Guide {r}/docs/guide.md",
            "[Web](https://example.com/page) [Top](#top) [Status](/api/status)",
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
        return {
            "chats": chats or [
                {"name": "reply", "worktree": r, "text": reply},
                {"name": "stream", "worktree": r, "streamFrom": "Writing the report…",
                 "text": f"Done: [Open weekly]({weekly}) and `{r}/shared/app-audit-2026-01-02.html`"},
                {"name": "agent", "worktree": str(self.agent),
                 "text": "[Agent report](shared/wt.html) and ./shared/wt.html"},
                {"name": "legacy", "text":
                    f"[Relative report](shared/report.html) and {r}/shared/report.html"},
                {"name": "user", "kind": "user", "worktree": r,
                 "text": f"Please fix `{r}/shared/report.html`"},
                {"name": "negatives", "worktree": r, "text": negatives},
            ],
            "sources": {
                str(self.app_py): {"relative": "src/app.py", "content": self.app_py.read_text()},
                str(self.guide): {"relative": "docs/guide.md", "content": self.guide.read_text()},
            },
        }

    def run_browser(self, clicks: list[dict], chats: list[dict] | None = None) -> dict:
        (self.ui / "app.js").write_text(
            "const FIXTURE = " + json.dumps(self.fixture(chats)) + ";\n"
            + SHIPPED + "\n" + HARNESS)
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
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_every_written_shape_links_and_opens(self):
        r = str(self.root)
        clicks = [
            {"bubble": "reply", "text": str(self.weekly), "expect": "tab"},
            {"bubble": "reply", "text": "Open weekly", "expect": "tab"},
            {"bubble": "reply", "text": f"{r}/shared/app-audit-2026-01-02.html", "expect": "tab"},
            {"bubble": "reply", "text": "Relative report", "expect": "tab"},
            {"bubble": "reply", "text": f"{r}/src/app.py:2:3", "expect": "modal"},
            {"bubble": "reply", "text": f"{r}/docs/guide.md", "expect": "modal"},
            {"bubble": "stream", "text": "Open weekly", "expect": "tab"},
            {"bubble": "agent", "text": "Agent report", "expect": "tab"},
        ]
        report = self.run_browser(clicks)
        self.assertEqual(report["errors"], [])
        bubbles = report["render"]

        def anchors(name):
            return {a["text"]: a for a in bubbles[name]["anchors"]}

        weekly = route(self.weekly)
        audit = route(self.audit)
        rep = route(self.report)
        shot = route(self.root / "shared" / "shot.png")
        got = anchors("reply")
        expected = {
            f"{r}/shared/report.html": rep,           # bare, before a full stop
            f"{r}/shared/app-audit-2026-01-02.html": audit,  # inline code
            str(self.weekly): weekly,                 # bare, with spaces
            "Open weekly": weekly,                    # labelled, unescaped spaces
            "Encoded weekly": weekly,                 # labelled, encoded
            f"file://{r}/shared/report.html": rep,    # file:/// URL
            # worktree-relative `shared/…`, marked for the miss page
            "Relative report": rep + "?shared=report.html",
            "Dot audit": audit + "?shared=app-audit-2026-01-02.html",
            "shared/report.html": rep + "?shared=report.html",
            "./shared/shot.png": shot + "?shared=shot.png",
            f"{r}/shared/shot.png": shot,             # inside parentheses
            f"{r}/src/app.py:2:3": quote(f"{r}/src/app.py") + ":2:3",
            "app line": f"{r}/src/app.py:2",
            f"{r}/src/app.py:3": quote(f"{r}/src/app.py") + ":3",
            f"{r}/docs/guide.md": quote(f"{r}/docs/guide.md"),
            "Web": "https://example.com/page",
            "Top": "#top",
            "Status": "/api/status",
        }
        self.assertEqual({k: v["href"] for k, v in got.items()}, expected)
        # Bare, `file://` and quoted: `"…report.html";` shares its text with
        # the first, so the dict above holds one of the two.
        self.assertEqual(
            [a["href"] for a in bubbles["reply"]["anchors"]].count(rep), 3)
        for text, anchor in got.items():
            with self.subTest(text=text):
                if text == "Top":
                    self.assertIsNone(anchor["target"])
                    continue
                self.assertEqual(anchor["target"], "_blank")
                self.assertEqual(anchor["rel"], "noopener noreferrer")
                cited = text in {f"{r}/src/app.py:2:3", "app line",
                                 f"{r}/src/app.py:3", f"{r}/docs/guide.md"}
                self.assertEqual(anchor["source"], cited)
        self.assertTrue(got[f"{r}/shared/app-audit-2026-01-02.html"]["code"])
        self.assertIn(f"Report: {r}/shared/report.html.", bubbles["reply"]["text"])

        # A streamed update rewires the replaced body.
        self.assertEqual({a["text"]: a["href"] for a in bubbles["stream"]["anchors"]},
                         {"Open weekly": weekly,
                          f"{r}/shared/app-audit-2026-01-02.html": audit})
        # Relative links resolve against the chat's own worktree.
        agent = route(self.agent_report) + "?shared=wt.html"
        self.assertEqual([(a["text"], a["href"]) for a in bubbles["agent"]["anchors"]],
                         [("Agent report", agent), ("./shared/wt.html", agent)])
        # A chat projection without a worktree still links absolute paths and
        # leaves a relative one as written rather than guessing a root.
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
        self.assertEqual(negatives["images"], 0)
        chart = self.weekly.parent / "chart.png"
        self.assertEqual(
            [(a["text"], a["href"]) for a in negatives["anchors"]],
            [(f"label {r}/shared/report.html", "https://example.com/x"),
             ("bad", None), ("data", None),
             (f"{r}/shared/report.html", "https://example.com/raw"),
             (str(chart), route(chart))])

        # History alone fetched no file: only the harness's own assets.
        self.assertEqual(
            [p for p in report["fetchedBeforeClicks"] if not p.startswith("/vendor/")
             and p not in {"/app.js", "/favicon.ico"}], [])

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
        tabs = {c["text"] + "@" + c["bubble"]: c["tab"] for c in report["clicks"] if "tab" in c}
        self.assertEqual(tabs[f"{self.weekly}@reply"]["title"], "Weekly fixture")
        self.assertEqual(tabs[f"{self.weekly}@reply"]["images"], [True])
        self.assertEqual(tabs["Open weekly@stream"]["title"], "Weekly fixture")
        self.assertEqual(tabs[f"{r}/shared/app-audit-2026-01-02.html@reply"]["title"],
                         "Audit fixture")
        self.assertEqual(tabs["Relative report@reply"]["title"], "Report fixture")
        self.assertEqual(tabs["Agent report@agent"]["title"], "Agent worktree fixture")

        citation = results[("reply", f"{r}/src/app.py:2:3")]["modal"]
        self.assertEqual(citation["title"], "src/app.py")
        self.assertEqual(citation["location"], "line 2:3")
        self.assertEqual(citation["selected"], "2")
        guide = results[("reply", f"{r}/docs/guide.md")]["modal"]
        self.assertEqual(guide["title"], "docs/guide.md")
        self.assertTrue(guide["markdown"])
        self.assertEqual(report["toasts"], [])
        self.assertEqual(
            [q.split("path=", 1)[1] for q in report["sourceRequests"]],
            [quote(str(self.app_py), safe=""), quote(str(self.guide), safe="")])

        # Only the clicked files (and the report's own image) were read, all
        # through the gated route.
        self.assertEqual(sorted(set(self.reads)), sorted({
            str(self.weekly), str(self.weekly.parent / "chart.png"), str(self.audit),
            str(self.report), str(self.agent_report)}))


    def test_relative_shared_links_in_a_separate_worktree(self):
        """Production shape: the project handoff folder `REPO_ROOT/shared`
        and a chat running in its own worktree, whose `shared/` holds one
        report (also in the project folder, as a different copy); a second
        report exists only in the project folder. The worktree copy opens;
        the project-only report misses honestly and its miss page names the
        project copy as a separate link that works; an exact absolute link to
        the missing file fails without an offer; spaced and encoded relative
        paths in prose, code and a streamed update link and open."""
        r = str(self.root)
        wt = self.agent
        notes = wt / "shared" / "Team Review Notes"
        notes.mkdir()
        (notes / "Team Review Notes.html").write_text("<title>Worktree notes</title>")
        (wt / "shared" / "one.html").write_text("<title>Worktree copy</title>")
        project_one = self.root / "shared" / "one.html"
        project_one.write_text("<title>Project copy</title>")
        root_only = self.root / "shared" / "root-only.html"
        root_only.write_text("<title>Project only</title>")
        spaced = "shared/Team Review Notes/Team Review Notes.html"
        encoded = spaced.replace(" ", "%20")
        text = "\n".join([
            f"Bare spaced: {spaced}",
            f"Code spaced: `./{spaced}`",
            f"Encoded: {encoded}.",
            "[One](shared/one.html) and [Root only](shared/root-only.html)",
            f"Exact miss: {wt}/shared/root-only.html",
            f"[Cite](file://{r}/src/app.py:3) and [Remote](file://other.example{r}/src/app.py:3)",
            "```",
            spaced,
            "```",
            f"Snippet `open {spaced} now` and prose shared/ is where/when reports go.",
        ])
        chats = [
            {"name": "wt", "worktree": str(wt), "text": text},
            {"name": "wt-stream", "worktree": str(wt), "streamFrom": "Writing…",
             "text": f"Ready: {spaced}"},
        ]
        clicks = [
            {"bubble": "wt", "text": spaced, "expect": "tab"},
            {"bubble": "wt", "text": f"./{spaced}", "expect": "tab"},
            {"bubble": "wt", "text": encoded, "expect": "tab"},
            {"bubble": "wt", "text": "One", "expect": "tab"},
            {"bubble": "wt", "text": "Root only", "expect": "tab", "follow": "#project-shared"},
            {"bubble": "wt", "text": f"{wt}/shared/root-only.html", "expect": "tab",
             "follow": "#project-shared"},
            {"bubble": "wt", "text": "Cite", "expect": "modal"},
            {"bubble": "wt-stream", "text": spaced, "expect": "tab"},
        ]
        report = self.run_browser(clicks, chats)
        self.assertEqual(report["errors"], [])
        notes_href = (route(notes / "Team Review Notes.html")
                      + "?shared=" + quote("Team Review Notes/Team Review Notes.html", safe=""))
        got = [(a["text"], a["href"]) for a in report["render"]["wt"]["anchors"]]
        self.assertEqual(got, [
            (spaced, notes_href),
            (f"./{spaced}", notes_href),
            (encoded, notes_href),
            ("One", route(wt / "shared" / "one.html") + "?shared=one.html"),
            ("Root only", route(wt / "shared" / "root-only.html") + "?shared=root-only.html"),
            (f"{wt}/shared/root-only.html", route(wt / "shared" / "root-only.html")),
            ("Cite", f"{r}/src/app.py:3"),
            ("Remote", None),  # a file URL naming another host stays dropped
        ])
        self.assertEqual(report["render"]["wt"]["preAnchors"], 0)
        self.assertEqual(
            [(a["text"], a["href"]) for a in report["render"]["wt-stream"]["anchors"]],
            [(spaced, notes_href)])
        self.assertEqual(
            [p for p in report["fetchedBeforeClicks"] if not p.startswith("/vendor/")
             and p not in {"/app.js", "/favicon.ico"}], [])

        results = {(c["bubble"], c["text"]): c for c in report["clicks"]}
        for key in [("wt", spaced), ("wt", f"./{spaced}"), ("wt", encoded),
                    ("wt-stream", spaced)]:
            with self.subTest(click=key):
                tab = results[key]["tab"]
                self.assertEqual((tab["status"], tab["title"]), (200, "Worktree notes"))
                self.assertEqual(tab["href"], notes_href)
        # The worktree copy wins over the project's conflicting copy.
        one = results[("wt", "One")]["tab"]
        self.assertEqual((one["status"], one["title"]), (200, "Worktree copy"))
        # The project-only report: an honest miss that names the project copy
        # as a different file, and that link works through the gated route.
        miss = results[("wt", "Root only")]
        self.assertEqual(miss["tab"]["status"], 404)
        self.assertEqual(miss["tab"]["title"], "Not in this chat's worktree")
        self.assertIn(f"No such file: {wt}/shared/root-only.html", miss["tab"]["text"])
        self.assertIn("different copy", miss["tab"]["text"])
        self.assertEqual(miss["tab"]["links"], [route(root_only)])
        self.assertEqual(miss["followed"]["status"], 200)
        self.assertEqual(miss["followed"]["title"], "Project only")
        self.assertEqual(miss["followed"]["href"], route(root_only))
        # An exact absolute link stays exact: a plain miss, nothing offered.
        exact = results[("wt", f"{wt}/shared/root-only.html")]
        self.assertEqual(exact["tab"]["status"], 404)
        self.assertEqual(exact["tab"]["links"], [])
        self.assertEqual(exact["tab"]["text"], "no such file on the API server's filesystem")
        self.assertIsNone(exact["followed"])
        # A local file:/// citation keeps its source target.
        cite = results[("wt", "Cite")]["modal"]
        self.assertEqual((cite["title"], cite["selected"]), ("src/app.py", "3"))
        self.assertEqual(report["toasts"], [])
        # The project's conflicting copy was never read; the misses were
        # tried at the worktree path only, and the project-only report was
        # read once, when its link was clicked.
        self.assertNotIn(str(project_one), self.reads)
        self.assertEqual(self.reads.count(str(root_only)), 1)
        self.assertEqual(self.reads.count(str(wt / "shared" / "root-only.html")), 2)


if __name__ == "__main__":
    unittest.main()
