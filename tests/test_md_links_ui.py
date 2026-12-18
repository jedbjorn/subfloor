"""Rendered markdown links open in a new tab, and links to files on disk go
through the server's `/api/local-file/` route (a browser will not follow
`file://` from an http page). Runs the real vendored `marked`; the DOMPurify
hook is exercised against a minimal element."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / ".super-coder" / "ui"
APP = (UI / "app.js").read_text()
LINKS = APP[APP.index("const ENGINE_PATH"):APP.index("function mdBlock")]

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is required"
)

MARKED = json.dumps(str(UI / "vendor" / "marked.umd.js"))
HARNESS = f"const marked = require({MARKED});\n" + """
let hook;
const DOMPurify = { addHook: (_name, fn) => { hook = fn; } };
function anchor(href) {
  const attrs = { href, target: "_self" };
  const node = {
    tagName: "A",
    hasAttribute: (k) => k in attrs,
    getAttribute: (k) => attrs[k],
    setAttribute: (k, v) => { attrs[k] = v; },
    removeAttribute: (k) => { delete attrs[k]; },
  };
  hook(node);
  return attrs;
}
"""


def run_js(body: str):
    proc = subprocess.run(["node", "-e", HARNESS + LINKS + body],
                          text=True, capture_output=True, check=False)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_disk_links_and_images_route_through_the_local_file_endpoint():
    html = run_js(r"""
console.log(JSON.stringify(marked.parse(
  "[report](file:///tmp/qa/report.html) " +
  "[shot](</home/j3d1/my shots/a#1.png>) " +
  "![img](/tmp/x.png) " +
  "<file:///tmp/enc%20oded.mp4>")));
""")
    assert 'href="/api/local-file/tmp/qa/report.html"' in html
    assert 'href="/api/local-file/home/j3d1/my%20shots/a%231.png"' in html
    assert 'src="/api/local-file/tmp/x.png"' in html
    assert 'href="/api/local-file/tmp/enc%20oded.mp4"' in html


def test_web_engine_and_anchor_links_are_not_rewritten():
    got = run_js(r"""
console.log(JSON.stringify(["https://example.com/a", "/api/runs", "/_sc/mem",
  "/vendor/x.js", "//cdn.example/x", "#flags", "mailto:a@b.c"].map(localFileHref)));
""")
    assert got == ["https://example.com/a", "/api/runs", "/_sc/mem",
                   "/vendor/x.js", "//cdn.example/x", "#flags", "mailto:a@b.c"]


def test_every_link_but_an_anchor_opens_in_a_new_tab():
    got = run_js(r"""
console.log(JSON.stringify(["https://example.com", "/api/local-file/tmp/a.html",
  "http://127.0.0.1:8837/x", "#docs"].map(anchor)));
""")
    for attrs in got[:3]:
        assert attrs["target"] == "_blank"
        assert attrs["rel"] == "noopener noreferrer"
    assert "target" not in got[3]
