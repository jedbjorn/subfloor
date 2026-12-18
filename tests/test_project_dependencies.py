#!/usr/bin/env python3
"""The GUI Dependencies list: read on demand from tracked manifests, no map."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / ".super-coder"
sys.path.insert(0, str(ENGINE / "scripts"))
import install  # noqa: E402
import project_dependencies as deps  # noqa: E402
import toml_compat  # noqa: E402


def git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.invalid", *args],
        cwd=root, check=True, capture_output=True,
    )


def _write(path: Path, content: str | bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content)


def make_repo(root: Path, files: dict[str, str | bytes],
              *, untracked: dict[str, str] | None = None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q", "-b", "main")
    for rel, content in files.items():
        _write(root / rel, content)
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")
    for rel, content in (untracked or {}).items():
        _write(root / rel, content)
    return root


def names(payload: dict) -> set[tuple[str, str, str]]:
    return {(d["manager"], d["name"], d["source_file"]) for d in payload["dependencies"]}


class ScanTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_every_supported_manifest_is_read_including_nested_ones(self):
        files = {
            "package.json": '{"dependencies":{"express":"^4"},"devDependencies":{"jest":"29"}}',
            "web/package.json": '{"dependencies":{"svelte":"5"}}',
            "requirements.txt": "httpx==0.27  # pinned\n-r other.txt\n\n",
            "svc/go.mod": "module x\n\nrequire (\n\tgithub.com/pkg/errors v0.9.1\n)\n",
        }
        if toml_compat.AVAILABLE:
            files["pyproject.toml"] = (
                '[project]\ndependencies = ["rich>=13"]\n'
                '[tool.poetry.dependencies]\npython = "^3.11"\nclick = "^8"\n')
            files["crates/a/Cargo.toml"] = '[dependencies]\nserde = "1"\n'
        root = make_repo(self.tmp / "repo", files)
        payload = deps.scan(root)
        self.assertIsNone(payload["error"])
        self.assertEqual(payload["problems"], [])
        found = names(payload)
        expected = {
            ("npm", "express", "package.json"), ("npm", "jest", "package.json"),
            ("npm", "svelte", "web/package.json"),
            ("pip", "httpx", "requirements.txt"),
            ("go", "github.com/pkg/errors", "svc/go.mod"),
        }
        if toml_compat.AVAILABLE:
            expected |= {("pip", "rich", "pyproject.toml"),
                         ("poetry", "click", "pyproject.toml"),
                         ("cargo", "serde", "crates/a/Cargo.toml")}
        self.assertEqual(found, expected)
        jest = next(d for d in payload["dependencies"] if d["name"] == "jest")
        self.assertEqual((jest["version"], jest["kind"]), ("29", "dev"))
        httpx = next(d for d in payload["dependencies"] if d["name"] == "httpx")
        self.assertEqual(httpx["version"], "==0.27")

    def test_only_tracked_manifests_count(self):
        root = make_repo(
            self.tmp / "repo",
            {"package.json": '{"dependencies":{"kept":"1"}}',
             ".gitignore": "node_modules/\n"},
            untracked={"node_modules/left/package.json": '{"dependencies":{"vendored":"1"}}',
                       "scratch/requirements.txt": "untracked==1\n"},
        )
        payload = deps.scan(root)
        self.assertEqual(names(payload), {("npm", "kept", "package.json")})
        self.assertEqual(payload["manifests"], ["package.json"])

    def test_empty_and_malformed_manifests_are_reported_not_fatal(self):
        root = make_repo(self.tmp / "repo", {
            "package.json": "",
            "a/package.json": "{not json",
            "b/package.json": "[1, 2]",
            "c/package.json": '{"dependencies": ["a", "b"]}',
            "d/package.json": '{"dependencies":{"ok":"1"}}',
            "requirements.txt": "",
            "e/requirements.txt": b"\xff\xfe not utf-8\nreqs==1\n",
        })
        payload = deps.scan(root)
        self.assertIsNone(payload["error"])
        self.assertEqual(names(payload), {("npm", "ok", "d/package.json"),
                                          ("pip", "reqs", "e/requirements.txt")})
        problems = {p["source_file"] for p in payload["problems"]}
        self.assertEqual(problems, {"a/package.json", "b/package.json", "c/package.json"})
        self.assertIn("package.json", payload["manifests"])
        self.assertIn("requirements.txt", payload["manifests"])

    @unittest.skipUnless(toml_compat.AVAILABLE, "needs tomllib")
    def test_malformed_toml_is_reported(self):
        root = make_repo(self.tmp / "repo", {
            "pyproject.toml": "[project\n",
            "x/pyproject.toml": '[project]\ndependencies = "rich"\n',
            "Cargo.toml": 'dependencies = 3\n',
        })
        payload = deps.scan(root)
        self.assertEqual(payload["dependencies"], [])
        self.assertEqual({p["source_file"] for p in payload["problems"]},
                         {"pyproject.toml", "x/pyproject.toml", "Cargo.toml"})

    def test_symlinks_never_lead_outside_the_project(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "package.json").write_text('{"dependencies":{"secret":"1"}}')
        root = make_repo(self.tmp / "repo", {"real/package.json": '{"dependencies":{"ok":"1"}}'})
        (root / "package.json").symlink_to(outside / "package.json")
        (root / "linked").symlink_to(outside)
        git(root, "add", "package.json", "linked")
        git(root, "commit", "-qm", "links")
        # A tracked directory swapped for a link after checkout.
        (root / "real" / "package.json").unlink()
        (root / "real").rmdir()
        (root / "real").symlink_to(outside)
        payload = deps.scan(root)
        self.assertNotIn("secret", {d["name"] for d in payload["dependencies"]})
        self.assertEqual({p["source_file"] for p in payload["problems"]},
                         {"package.json", "real/package.json"})

    def test_oversized_manifest_is_skipped(self):
        root = make_repo(self.tmp / "repo", {"requirements.txt": "a==1\n"})
        with mock.patch.object(deps, "MAX_MANIFEST_BYTES", 2):
            payload = deps.scan(root)
        self.assertEqual(payload["dependencies"], [])
        self.assertIn("larger than", payload["problems"][0]["problem"])

    def test_nothing_in_the_project_is_executed_or_written(self):
        marker = self.tmp / "executed"
        hook = self.tmp / "fsmonitor.sh"
        hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
        hook.chmod(0o755)
        root = make_repo(self.tmp / "repo", {
            "package.json": '{"scripts":{"postinstall":"touch pwned"},'
                            '"dependencies":{"left-pad":"1"}}',
            "setup.py": f"open({str(marker)!r}, 'w')\n",
        })
        git(root, "config", "core.fsmonitor", str(hook))
        before = sorted(p.relative_to(root) for p in root.rglob("*") if ".git" not in p.parts)
        payload = deps.scan(root)
        self.assertEqual(names(payload), {("npm", "left-pad", "package.json")})
        self.assertFalse(marker.exists())
        self.assertFalse((root / "pwned").exists())
        after = sorted(p.relative_to(root) for p in root.rglob("*") if ".git" not in p.parts)
        self.assertEqual(before, after)

    def test_inherited_git_environment_cannot_redirect_the_scan(self):
        other = make_repo(self.tmp / "other", {"package.json": '{"dependencies":{"wrong":"1"}}'})
        root = make_repo(self.tmp / "repo", {"package.json": '{"dependencies":{"right":"1"}}'})
        with mock.patch.dict(os.environ, {"GIT_DIR": str(other / ".git"),
                                          "GIT_WORK_TREE": str(other)}):
            payload = deps.scan(root)
        self.assertEqual({d["name"] for d in payload["dependencies"]}, {"right"})

    def test_a_directory_that_is_not_a_checkout_reports_an_error(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        (plain / "package.json").write_text('{"dependencies":{"x":"1"}}')
        with mock.patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(self.tmp)}):
            payload = deps.scan(plain)
        self.assertEqual(payload["dependencies"], [])
        self.assertIn("cannot list tracked files", payload["error"])


class ProjectRootTest(unittest.TestCase):
    def test_declared_work_repo_is_the_project(self):
        with tempfile.TemporaryDirectory() as raw:
            project = make_repo(Path(raw) / "project",
                                {"package.json": '{"dependencies":{"theirs":"1"}}'})
            with mock.patch.object(install, "work_repo", return_value=str(project)):
                payload = deps.scan()
        self.assertEqual(payload["root"], str(project))
        self.assertEqual({d["name"] for d in payload["dependencies"]}, {"theirs"})

    def test_missing_work_repo_is_reported_never_swapped_for_home(self):
        missing = "/nonexistent/work-repo"
        with mock.patch.object(install, "work_repo", return_value=missing):
            payload = deps.scan()
        self.assertIsNone(payload["root"])
        self.assertEqual(payload["dependencies"], [])
        self.assertIn(missing, payload["error"])

    def test_home_repo_without_a_work_repo(self):
        with mock.patch.object(install, "work_repo", return_value=None):
            self.assertEqual(deps.project_root(), (deps.REPO_ROOT, None))

    def test_work_repo_outside_the_sandbox_mounts_is_named_not_called_missing(self):
        # A separate repo can exist on the host yet be invisible to an API
        # server in the Docker sandbox. Report what the sandbox can see.
        host_only = "/srv/host-only/work-repo"
        with mock.patch.dict(os.environ, {"SC_SANDBOX": "1"}), \
                mock.patch.object(install, "work_repo", return_value=host_only):
            payload = deps.scan()
        self.assertIsNone(payload["root"])
        self.assertEqual((payload["dependencies"], payload["manifests"],
                          payload["problems"]), ([], [], []))
        error = payload["error"]
        self.assertIn(host_only, error)
        self.assertIn("not accessible from inside the Docker sandbox", error)
        self.assertIn("outside those mounts", error)
        for claim in ("does not exist", "not a directory", "missing"):
            self.assertNotIn(claim, error)

    def test_unreachable_work_repo_on_the_host_names_the_path(self):
        env = {k: v for k, v in os.environ.items() if k != "SC_SANDBOX"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(install, "work_repo",
                                  return_value="/nonexistent/work-repo"):
            payload = deps.scan()
        self.assertIsNone(payload["root"])
        self.assertEqual(payload["error"], "configured work repo "
                         "/nonexistent/work-repo is not an accessible directory here")

    def test_a_mounted_work_repo_still_reads_in_the_sandbox(self):
        with tempfile.TemporaryDirectory() as raw:
            project = make_repo(Path(raw) / "project",
                                {"package.json": '{"dependencies":{"mounted":"1"}}'})
            with mock.patch.dict(os.environ, {"SC_SANDBOX": "1"}), \
                    mock.patch.object(install, "work_repo", return_value=str(project)):
                payload = deps.scan()
        self.assertIsNone(payload["error"])
        self.assertEqual(payload["root"], str(project))
        self.assertEqual({d["name"] for d in payload["dependencies"]}, {"mounted"})


def ui_slice() -> str:
    app = (ENGINE / "ui" / "app.js").read_text()
    return (app[app.index("const el ="):app.index("const esc =")]
            + app[app.index("function dependenciesUnavailable"):app.index("// ── Worktrees")])


UI_HARNESS = r"""
class FakeElement {
  constructor(tag) { this.tagName = tag; this.nodeType = 1; this.children = []; this.className = ""; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  get textContent() {
    return this.children.map((c) => c.nodeType === 3 ? c.textContent : c.textContent).join("|");
  }
}
globalThis.document = {
  createElement: (tag) => new FakeElement(tag),
  createTextNode: (text) => ({ nodeType: 3, textContent: String(text ?? "") }),
};
let RESPONSE;
async function api() {
  if (RESPONSE instanceof Error) throw RESPONSE;
  return RESPONSE;
}
(async () => {
  const out = {};
  for (const [name, response] of Object.entries(CASES)) {
    RESPONSE = name === "thrown" ? new Error(response) : response;
    const root = new FakeElement("div");
    root.append(new FakeElement("p"));   // stale content must not survive
    await renderDependencies(root);
    out[name] = root.textContent;
  }
  console.log(JSON.stringify(out));
})().catch((error) => { console.error(error.stack || error); process.exit(1); });
"""


@unittest.skipUnless(shutil.which("node"), "node is required")
class DependenciesViewTest(unittest.TestCase):
    """The GUI never shows a failed scan as an empty project."""

    def render(self, cases: dict) -> dict:
        script = (ui_slice() + f"const CASES = {json.dumps(cases)};\n"
                  + UI_HARNESS)
        proc = subprocess.run(["node", "-e", script], text=True,
                              capture_output=True, check=False, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_failed_scans_say_unavailable_and_successes_stay_distinct(self):
        sandbox_error = ("configured work repo /srv/host-only/work-repo is not "
                         "accessible from inside the Docker sandbox. The sandbox "
                         "reads only the paths mounted into it; a separate "
                         "repository can exist on the host and still sit outside "
                         "those mounts.")
        empty = {"root": "/repo", "dependencies": [], "manifests": [],
                 "problems": [], "error": None, "truncated": False}
        dep = {"manager": "npm", "name": "left-pad", "version": "1",
               "kind": "runtime", "source_file": "web/package.json"}
        bad = {"source_file": "pyproject.toml", "problem": "invalid TOML"}
        shown = self.render({
            "sandbox": {**empty, "root": None, "error": sandbox_error},
            "listing": {**empty, "root": "/srv/work", "error": "cannot list tracked files: boom"},
            "thrown": "HTTP 500",
            "empty": empty,
            "unreadable": {**empty, "problems": [bad]},
            "mixed_empty": {**empty, "manifests": ["package.json"],
                            "problems": [{"source_file": "src/package.json",
                                          "problem": "invalid JSON"}]},
            "partial": {**empty, "manifests": ["web/package.json"],
                        "dependencies": [dep], "problems": [bad]},
        })
        for name in ("sandbox", "listing", "thrown"):
            with self.subTest(case=name):
                text = shown[name]
                self.assertTrue(text.startswith("Dependencies unavailable"), text)
                self.assertNotIn("Dependencies (", text)
                self.assertNotIn("manifests", text)
                self.assertNotIn("No dependencies declared", text)
        self.assertIn(sandbox_error, shown["sandbox"])
        self.assertNotIn("project", shown["sandbox"])      # no other repo offered
        self.assertIn("project|/srv/work", shown["listing"])
        self.assertIn("The dependency scan failed: HTTP 500", shown["thrown"])

        self.assertIn("Dependencies (0)", shown["empty"])
        self.assertIn("manifests|0", shown["empty"])
        self.assertIn("No dependencies declared", shown["empty"])
        self.assertNotIn("unavailable", shown["empty"])

        self.assertIn("unread|1", shown["unreadable"])
        self.assertIn("No dependencies could be read", shown["unreadable"])
        self.assertNotIn("No dependencies declared", shown["unreadable"])
        self.assertIn("Unread manifests (1)", shown["unreadable"])

        # One manifest read with no rows, one unreadable: the message must not
        # claim every manifest failed.
        mixed = shown["mixed_empty"]
        self.assertIn("Dependencies (0)", mixed)
        self.assertIn("manifests|1", mixed)
        self.assertIn("unread|1", mixed)
        self.assertIn("No dependencies could be read. See Unread manifests for details.", mixed)
        self.assertIn("Unread manifests (1)|src/package.json — invalid JSON", mixed)
        self.assertNotIn("every manifest", mixed)
        self.assertNotIn("No dependencies declared", mixed)
        self.assertNotIn("unavailable", mixed)

        self.assertIn("Dependencies (1)", shown["partial"])
        self.assertIn("web/package.json (1)", shown["partial"])
        self.assertIn("Unread manifests (1)", shown["partial"])
        self.assertNotIn("No dependencies", shown["partial"])


class DependenciesDocsTest(unittest.TestCase):
    def test_docs_state_the_visibility_requirement(self):
        readme = (ROOT / "docs" / "README.md").read_text()
        api_doc = (ENGINE / "docs" / "http-api.md").read_text()
        self.assertIn("the repository has to be inside the sandbox's mounts", readme)
        self.assertIn("It never falls back to another repository.", readme)
        self.assertIn("outside the Docker sandbox's mounts", api_doc)


if __name__ == "__main__":
    unittest.main()
