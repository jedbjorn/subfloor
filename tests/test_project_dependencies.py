#!/usr/bin/env python3
"""The GUI Dependencies list: read on demand from tracked manifests, no map."""
from __future__ import annotations

import os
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


if __name__ == "__main__":
    unittest.main()
