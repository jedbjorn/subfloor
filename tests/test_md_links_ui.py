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
    assert got == hrefs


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
