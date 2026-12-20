"""Rendered markdown links open in a new tab, and links to pages, pictures,
video and PDFs on disk go through the server's `/api/local-file/` route (a
browser will not follow `file://` from an http page). Code citations keep the
chat source viewer. The DOMPurify hooks run against minimal stand-ins; marked
is the real vendored build."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / ".super-coder" / "ui"
APP = (UI / "app.js").read_text()
LINKS = APP[APP.index("const LOCAL_FILE_SUFFIX"):APP.index("function mdBlock")]
TARGET = APP[APP.index("function chatLocalFileTarget"):APP.index("async function openChatSourceModal")]

sys.path.insert(0, str(ROOT / ".super-coder" / "api"))

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is required"
)

MARKED = json.dumps(str(UI / "vendor" / "marked.umd.js"))
HARNESS = f"const marked = require({MARKED});\n" + """
const hooks = {};
const DOMPurify = { addHook: (name, fn) => { hooks[name] = fn; } };
// What DOMPurify does with an attribute: run the hook, keep its value.
function sanitized(attrName, attrValue) {
  const data = { attrName, attrValue };
  hooks.uponSanitizeAttribute({}, data);
  return data.attrValue;
}
function anchor(href) {
  const attrs = { href, target: "_self" };
  const node = {
    tagName: "A",
    hasAttribute: (k) => k in attrs,
    getAttribute: (k) => attrs[k],
    setAttribute: (k, v) => { attrs[k] = v; },
    removeAttribute: (k) => { delete attrs[k]; },
  };
  hooks.afterSanitizeAttributes(node);
  return attrs;
}
"""


def run_js(body: str):
    proc = subprocess.run(["node", "-e", HARNESS + LINKS + TARGET + body],
                          text=True, capture_output=True, check=False)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_disk_pages_and_media_route_through_the_local_file_endpoint():
    got = run_js(r"""
console.log(JSON.stringify([
  "file:///tmp/qa/report.html",
  "file://localhost/tmp/qa/shot.PNG",
  "/home/j3d1/my%20shots/a%231.png",
  "file:///tmp/enc%20oded.mp4",
  "file:///repo/report.pdf#page=2",
  "/repo/docs/guide.html#install",
  "/repo/r.html?view=1#summary",
  "/home/j3d1/my%20shots/a#1.png",
  "/repo/shots/a?1.png",
  "file:///tmp/b#2.mp4",
].map(localFileHref)));
""")
    assert got == [
        "/api/local-file/tmp/qa/report.html",
        "/api/local-file/tmp/qa/shot.PNG",
        "/api/local-file/home/j3d1/my%20shots/a%231.png",
        "/api/local-file/tmp/enc%20oded.mp4",
        "/api/local-file/repo/report.pdf#page=2",
        "/api/local-file/repo/docs/guide.html#install",
        "/api/local-file/repo/r.html?view=1#summary",
        # Before the `#`/`?` is no served file, the whole is: a filename.
        "/api/local-file/home/j3d1/my%20shots/a%231.png",
        "/api/local-file/repo/shots/a%3F1.png",
        "/api/local-file/tmp/b%232.mp4",
    ]


def test_code_citations_web_engine_and_anchor_links_are_left_alone():
    """A code citation must still reach the chat source viewer, and the
    engine's own pages and routes must not be sent to the file route."""
    hrefs = ["/repo/app.py:42", "/repo/notes.md", "/repo/report.html:12",
             "file:///repo/app.py", "https://example.com/a.png", "/api/runs",
             "/_sc/mem", "/vendor/x.svg", "//cdn.example/x.png", "#flags",
             "/index.html#flags", "/signin.html", "mailto:a@b.c",
             # A `/` inside the query is not a directory.
             "/signin.html?next=/index.html", "/?next=/repo/x.png",
             "/api/x?p=/repo/y.png"]
    got = run_js(f"console.log(JSON.stringify({json.dumps(hrefs)}.map(localFileHref)));")
    # A local `file:///` code link becomes the plain path the viewer opens.
    assert got == [h if h != "file:///repo/app.py" else "/repo/app.py" for h in hrefs]


def test_local_file_urls_keep_their_source_target_and_nothing_else_revives():
    """DOMPurify drops `file:` URLs, so a labelled `file:///repo/app.py:3`
    citation lost its href. A LOCAL file URL (`file:///`, `file://localhost/`)
    becomes its absolute path; a remote host, a UNC-style path, an engine
    route and a URL with a query or fragment are left for DOMPurify."""
    hrefs = ["file:///repo/app.py:3", "file://localhost/repo/notes.md",
             "file:///repo/my%20dir/app.py:3:9", "file://evil.example/repo/app.py",
             "file:////host/share/app.py", "file:///api/x.py", "file:///app.py",
             "file:///repo/app.py#L3", "file:///repo/app.py?x=1"]
    got = run_js(f"console.log(JSON.stringify({json.dumps(hrefs)}.map(localFileHref)));")
    assert got == ["/repo/app.py:3", "/repo/notes.md", "/repo/my%20dir/app.py:3:9",
                   *hrefs[3:]]
    got = run_js(r"""
const a = (href) => ({ getAttribute: () => href });
console.log(JSON.stringify(chatLocalFileTarget(a(sanitized("href", "file:///repo/app.py:3")))));
""")
    assert got == {"path": "/repo/app.py", "line": 3, "column": None}


def test_the_rewrite_runs_inside_the_sanitizer_so_raw_html_is_covered():
    """Markdown and raw HTML both reach DOMPurify; rewriting there (before it
    drops `file:` URLs) covers `<img src>` and `<a href>` written by hand."""
    got = run_js(r"""
console.log(JSON.stringify({
  img: sanitized("src", "/repo/shot.png"),
  a: sanitized("href", "file:///repo/report.html"),
  other: sanitized("title", "/repo/shot.png"),
  md: marked.parse("[r](file:///repo/report.html) ![s](/repo/s.png)"),
}));
""")
    assert got["img"] == "/api/local-file/repo/shot.png"
    assert got["a"] == "/api/local-file/repo/report.html"
    assert got["other"] == "/repo/shot.png"
    # marked hands the original URLs to the sanitizer, which rewrites them.
    assert 'href="file:///repo/report.html"' in got["md"]
    assert 'src="/repo/s.png"' in got["md"]


def test_the_source_viewer_does_not_capture_file_route_links():
    got = run_js(r"""
const a = (href) => ({ getAttribute: () => href });
console.log(JSON.stringify({
  route: chatLocalFileTarget(a(localFileHref("/repo/report.html"))),
  code: chatLocalFileTarget(a(localFileHref("/repo/app.py:42"))),
}));
""")
    assert got["route"] is None
    assert got["code"] == {"path": "/repo/app.py", "line": 42, "column": None}


def test_every_link_but_an_anchor_opens_in_a_new_tab():
    got = run_js(r"""
console.log(JSON.stringify(["https://example.com", "/api/local-file/tmp/a.html",
  "http://127.0.0.1:8837/x", "#docs"].map(anchor)));
""")
    for attrs in got[:3]:
        assert attrs["target"] == "_blank"
        assert attrs["rel"] == "noopener noreferrer"
    assert "target" not in got[3]


def test_the_client_suffix_list_matches_the_server_allowlist():
    import server

    pattern = re.search(r"const LOCAL_FILE_SUFFIX = /(.*)/i;", APP).group(1)
    js = re.compile(pattern, re.IGNORECASE)
    served = set(server._LOCAL_FILE_TYPES)
    for suffix in served:
        assert js.search("/x/y" + suffix), suffix
    for suffix in (".py", ".md", ".json", ".txt", ".js", ".css", ".key"):
        assert not js.search("/x/y" + suffix), suffix


def test_a_path_destination_with_unescaped_spaces_is_one_link():
    """CommonMark ends a destination at a space, so `[Open](/a b.html)` used to
    render as literal brackets. A disk-path destination is now taken whole;
    web URLs, titles and code are not touched."""
    got = run_js(r"""
console.log(JSON.stringify([
  "[Open](/repo/out/Release review.html)",
  "[Open](/repo/out/Release%20review.html)",
  "[Rel](shared/Weekly and the Team Review/Weekly and the Team Review.html)",
  "[Dot](./shared/a b.png) after",
  "[File](file:///repo/a b.pdf)",
  "[Cite](/repo/my dir/app.py:12:3)",
  "[Web](https://example.com/a b)",
  "[T](/repo/a.html \"Title\")",
  "[Angle](</repo/a b.html>)",
  "`[Code](/repo/a b.html)`",
  "```\n[Fence](/repo/a b.html)\n```",
  "[Words](not a path)",
  "![Shot](/repo/a b.png)",
].map((s) => marked.parse(s))));
""")
    assert 'href="/repo/out/Release%20review.html">Open</a>' in got[0]
    assert 'href="/repo/out/Release%20review.html">Open</a>' in got[1]
    assert ('href="shared/Weekly%20and%20the%20Team%20Review/'
            'Weekly%20and%20the%20Team%20Review.html">Rel</a>') in got[2]
    assert 'href="./shared/a%20b.png">Dot</a> after' in got[3]
    assert 'href="file:///repo/a%20b.pdf">File</a>' in got[4]
    assert 'href="/repo/my%20dir/app.py:12:3">Cite</a>' in got[5]
    assert "[Web](" in got[6]                      # marked's own handling
    assert 'href="/repo/a.html" title="Title"' in got[7]
    assert 'href="/repo/a%20b.html">Angle</a>' in got[8]
    assert "<code>[Code](/repo/a b.html)</code>" in got[9]
    assert "<a" not in got[10]
    assert "<a" not in got[11]
    # A spaced image embed is not turned into an image (that would fetch the
    # file unasked) nor half into a link.
    assert got[12] == "<p>![Shot](/repo/a b.png)</p>\n"


CV = "cv_" + "a" * 32
FILE = f"/api/conversations/{CV}/file/"
SOURCE = f"/api/conversations/{CV}/source?relative="


def test_chat_path_hrefs_for_each_place_a_path_is_written():
    """`chatPathHref(raw, conversationId, kind)`: absolute pages and media go
    to the file route, code and citations to the source viewer; a relative
    path goes to the conversation-scoped routes, which the SERVER resolves
    against the chat it authorizes — the browser holds no worktree."""
    cases = [
        # absolute, in prose
        ("/repo/shared/report.html", "text", "/api/local-file/repo/shared/report.html"),
        ("file:///repo/shared/report.html", "text", "/api/local-file/repo/shared/report.html"),
        ("file://localhost/repo/a.png", "text", "/api/local-file/repo/a.png"),
        ("/repo/a%20b.html", "text", "/api/local-file/repo/a%20b.html"),
        ("/repo/Team Review/Team Review.html", "text",
         "/api/local-file/repo/Team%20Review/Team%20Review.html"),
        ("/repo/app.py:42", "text", "/repo/app.py:42"),
        ("/repo/app.py:42:7", "text", "/repo/app.py:42:7"),
        ("/repo/docs/guide.md", "text", "/repo/docs/guide.md"),
        ("/repo/report.html:12", "text", "/repo/report.html:12"),
        # a spaced directory in a whole-code citation
        ("/repo/my dir/app.py:2:3", "code", "/repo/my%20dir/app.py:2:3"),
        # relative: conversation-scoped, resolved by the server on click
        ("shared/report.html", "text", FILE + "shared/report.html"),
        ("./shared/report.html", "text", FILE + "shared/report.html"),
        ("shared/report.html", "code", FILE + "shared/report.html"),
        ("shared/a b.html", "link", FILE + "shared/a%20b.html"),
        ("shared/Team Review/Team Review.html", "text",
         FILE + "shared/Team%20Review/Team%20Review.html"),
        ("shared/Team%20Review/Team%20Review.html", "text",
         FILE + "shared/Team%20Review/Team%20Review.html"),
        ("./shared/Team Review/Team Review.html", "code",
         FILE + "shared/Team%20Review/Team%20Review.html"),
        ("out/Team%20Review.html", "text", FILE + "out/Team%20Review.html"),
        ("./out/a b.html", "code", FILE + "out/a%20b.html"),
        ("report.html", "link", FILE + "report.html"),
        ("shared/notes.py", "link", SOURCE + "shared%2Fnotes.py"),
        ("./src/app.py:3", "code", SOURCE + "src%2Fapp.py"),
        ("docs/guide.md", "link", SOURCE + "docs%2Fguide.md"),
        # refused
        ("/usr/bin", "text", None),
        ("/2.png", "text", None),
        ("//cdn.example/x.png", "text", None),
        ("/api/local-file/repo/a.html", "text", None),
        ("/vendor/x.svg", "text", None),
        ("/repo/../etc/a.html", "text", None),
        ("../secret/a.html", "link", None),
        ("./../a.html", "link", None),
        ("javascript:alert(1)", "link", None),
        ("data:text/html,x.html", "link", None),
        ("https://example.com/a.html", "text", None),
        ("example.com/shared/a.html", "text", None),
        ("shared/notes.py", "text", None),
        ("shared/notes.py", "code", None),
        ("report.html", "text", None),
        ("report.html", "code", None),
        ("out/a b.html", "text", None),
        ("cp a.html shared/b.html", "code", None),
        ("shared/a b.py", "code", None),
        ("/repo/my dir/app.py", "code", None),
        ("/repo/my dir/app.py:2", "text", None),
        ("/usr/bin/env python3 run.py:2", "code", None),
        ("/repo/app notes.py", "text", None),
        ("/repo/a.html --flag", "code", None),
        ("/repo/a.html /repo/b.html", "code", None),
        ("cat /repo/a.html | wc", "code", None),
        ("/repo/a\n.html", "text", None),
        # the engine's own relative routes are not project files
        ("signin.html", "link", None),
        ("./index.html", "link", None),
        ("app.js", "link", None),
        ("vendor/marked.umd.js", "link", None),
        ("./vendor/purify.min.js", "code", None),
        ("api/local-file/x.html", "link", None),
        ("_sc/mem/x.md", "link", None),
    ]
    raws = json.dumps([[raw, kind] for raw, kind, _ in cases])
    got = run_js(f"console.log(JSON.stringify({raws}.map(([raw, kind]) => "
                 f"chatPathHref(raw, {json.dumps(CV)}, kind)?.href ?? null)));")
    assert got == [want for _, _, want in cases]
    got = run_js(f"""console.log(JSON.stringify([
  chatPathHref('./src/app.py:3:9', {json.dumps(CV)}, 'code').source,
  chatPathHref('/repo/my dir/app.py:2:3', {json.dumps(CV)}, 'code').source,
  chatPathHref('shared/r.html', {json.dumps(CV)}, 'text').source,
  // No conversation: relative paths are not guessed; absolute still link.
  chatPathHref('shared/report.html', '', 'link'),
  chatPathHref('/repo/a.html', '', 'text').href,
]));""")
    assert got == [{"relative": "src/app.py", "line": 3, "column": 9},
                   {"path": "/repo/my dir/app.py", "line": 2, "column": 3},
                   None, None, "/api/local-file/repo/a.html"]


def test_relative_engine_routes_keep_their_href_with_query_and_fragment():
    hrefs = ["signin.html", "signin.html?next=/index.html", "./index.html#flags",
             "vendor/marked.umd.js", "./vendor/purify.min.js?v=1", "api/flags",
             "api/runs?x=1#y", "_sc/mem/flags", "style.css", "theme.js#t"]
    got = run_js(f"""
const out = {json.dumps(hrefs)}.map((href) => {{
  const attrs = {{ href }};
  const anchor = {{ getAttribute: (k) => attrs[k], setAttribute: (k, v) => {{ attrs[k] = v; }} }};
  chatResolveRelativeLink(anchor, {json.dumps(CV)});
  return attrs.href;
}});
console.log(JSON.stringify(out));""")
    assert got == hrefs


def test_the_client_engine_file_list_matches_the_server_static_routes():
    import server

    names = set(re.search(r"const CHAT_ENGINE_FILES = new Set\(\[(.*?)\]\);", APP, re.DOTALL)
                .group(1).replace('"', "").replace("\n", "").replace(" ", "").split(","))
    names.discard("")
    assert names == {path.lstrip("/") for path in server._STATIC if path != "/"}


def test_valid_titled_links_and_images_render_as_before():
    """The spaced-destination extension must not swallow valid Markdown: a
    titled image or link (local or external) renders as marked always did,
    while a malformed spaced image stays text (no new eager fetch)."""
    got = run_js(r"""
console.log(JSON.stringify([
  "![Screenshot](/repo/shared/shot.png 'Screenshot caption')",
  "![Ext](https://example.com/a.png 'Caption')",
  "![Dq](/repo/a.png \"Caption\")",
  "[Link](/repo/a.html 'Title')",
  "![Plain](/repo/shared/shot.png)",
  "![Spaced](/repo/a b.png)",
  "![Screenshot](/repo/shared/shot.png 'Bob\\'s screenshot')",
  "[Notes](/repo/a.html \"Q: what's (new), v2.1!\")",
  "![Paren](/repo/a.png (Caption, with comma))",
  "![Spaced title](/repo/a b.png 'Bob\\'s')",
].map((s) => marked.parse(s))));
""")
    assert '<img src="/repo/shared/shot.png" alt="Screenshot" title="Screenshot caption">' in got[0]
    assert '<img src="https://example.com/a.png" alt="Ext" title="Caption">' in got[1]
    assert '<img src="/repo/a.png" alt="Dq" title="Caption">' in got[2]
    assert '<a href="/repo/a.html" title="Title">Link</a>' in got[3]
    assert '<img src="/repo/shared/shot.png" alt="Plain">' in got[4]
    assert got[5] == "<p>![Spaced](/repo/a b.png)</p>\n"
    # Escaped apostrophes and punctuation in a valid title: marked's parse.
    assert ('<img src="/repo/shared/shot.png" alt="Screenshot" '
            'title="Bob&#39;s screenshot">') in got[6]
    assert '<a href="/repo/a.html" title="Q: what&#39;s (new), v2.1!">Notes</a>' in got[7]
    assert '<img src="/repo/a.png" alt="Paren" title="Caption, with comma">' in got[8]
    # Not valid Markdown (spaced destination): literal text, no <img>.
    assert "<img" not in got[9]


def test_prose_scan_splits_pairs_with_an_escaped_first_directory():
    """The same scan `chatAutolinkPaths` runs over a text node: every start
    `CHAT_BARE_PATH_START` finds, then `chatBarePathAt`. A percent-escaped
    first directory (`Review%20Notes/`) starts a relative path on its own and
    after a `,`/`;` split; punctuation inside one file name stays."""
    got = run_js(r"""
const scan = (text) => {
  const found = [];
  let from = 0;
  CHAT_BARE_PATH_START.lastIndex = 0;
  for (let match; (match = CHAT_BARE_PATH_START.exec(text));) {
    if (match.index < from) continue;
    const hit = chatBarePathAt(text, match.index, "cv_" + "a".repeat(32));
    if (!hit) continue;
    found.push([text.slice(match.index, match.index + hit.length), hit.link.href]);
    from = match.index + hit.length;
    CHAT_BARE_PATH_START.lastIndex = from;
  }
  return found;
};
console.log(JSON.stringify([
  "shared/a.html,Review%20Notes/b.png",
  "shared/a.html;Review%20Notes/b.png",
  "See Review%20Notes/b.png now",
  "shared/a.html,shared/b.png",
  "shared/a,b.html", "shared/a;b.png", "shared/a.html,b%20c.png",
  "100%25/x.html", "bad%zz/x.html",
].map(scan)));
""")
    file = f"/api/conversations/{CV}/file/"
    assert got == [
        [["shared/a.html", file + "shared/a.html"],
         ["Review%20Notes/b.png", file + "Review%20Notes/b.png"]],
        [["shared/a.html", file + "shared/a.html"],
         ["Review%20Notes/b.png", file + "Review%20Notes/b.png"]],
        [["Review%20Notes/b.png", file + "Review%20Notes/b.png"]],
        [["shared/a.html", file + "shared/a.html"], ["shared/b.png", file + "shared/b.png"]],
        [["shared/a,b.html", file + "shared/a%2Cb.html"]],
        [["shared/a;b.png", file + "shared/a%3Bb.png"]],
        [["shared/a.html,b%20c.png", file + "shared/a.html%2Cb%20c.png"]],
        [["100%25/x.html", file + "100%25/x.html"]],
        # an invalid escape is not a directory start, and nothing inside it is
        [],
    ]


def test_bare_paths_stop_at_punctuation_and_prose():
    got = run_js(r"""
const at = (text) => {
  const start = text.search(/(?:file:\/\/|\.?\/|\w+\/)/);
  const found = chatBarePathAt(text, start, "cv_" + "a".repeat(32));
  return found && text.slice(start, start + found.length);
};
console.log(JSON.stringify([
  "/repo/a.html.", "/repo/a.html,", "/repo/a.html)", "/repo/shot (1).png",
  "/repo/a.html\"", "/repo/app.py:42.", "/repo/a.html and b.html",
  "/repo/Team Review/Team Review.html is ready",
  "/repo/Team Review/Team Review.html.",
  "/repo/a b /repo/c.html", "and/or 24/7 x.html", "/repo/notes",
  "shared/Team Review/Team Review.html is ready", "./out/a b.html.",
  "docs/Team Review.html",
  "/repo/shared/report.html),/repo/shared/shot.png",
  "/repo/a.html,/repo/b.png", "/repo/a.html;./b/c.png",
  "shared/a.html,shared/b.png", "shared/a.html;shared/b.png",
  "/repo/shared/a.html,shared/b.png", "shared/a,b.html", "shared/v1.2,final.html",
  "shared/a;b.png", "/repo/data,2024/report.html",
].map(at)));
""")
    # A download-style `shot (1).png` is one file; its `)` is balanced.
    assert got == ["/repo/a.html", "/repo/a.html", "/repo/a.html", "/repo/shot (1).png",
                   "/repo/a.html", "/repo/app.py:42", "/repo/a.html",
                   "/repo/Team Review/Team Review.html",
                   "/repo/Team Review/Team Review.html",
                   None, None, None,
                   "shared/Team Review/Team Review.html", "./out/a b.html", None,
                   "/repo/shared/report.html", "/repo/a.html", "/repo/a.html",
                   "shared/a.html", "shared/a.html", "/repo/shared/a.html",
                   # punctuation inside ordinary file and directory names stays
                   "shared/a,b.html", "shared/v1.2,final.html", "shared/a;b.png",
                   "/repo/data,2024/report.html"]
