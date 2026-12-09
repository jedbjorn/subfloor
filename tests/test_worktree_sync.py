#!/usr/bin/env python3
"""Tests for the launcher's worktree handling: the drift check
(run.sync_worktree), the shared boot-cwd resolver (run.shell_work_dir),
and on-demand worktree provisioning (run.ensure_worktree, flag #61).

Stdlib `unittest`, no pytest — matching the engine's no-dependency style.
Each test builds a throwaway origin + clone + shell worktree with real git in
a tmpdir, then drives the one decision that matters per case: auto-sync only
when provably nothing can be lost.

Run:
    python3 tests/test_worktree_sync.py
"""
from __future__ import annotations

import ast
import inspect
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / ".super-coder" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import run as run_mod  # noqa: E402
from run import ensure_worktree, shell_work_dir, sync_worktree  # noqa: E402

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
}


def git(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(cwd), *args],
                         capture_output=True, text=True, env=GIT_ENV)
    if res.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {res.stderr}")
    return res.stdout.strip()


def head(cwd: Path) -> str:
    return git(cwd, "rev-parse", "HEAD")


class WorktreeSyncTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        # Bare origin with one commit on main.
        self.origin = base / "origin.git"
        seed = base / "seed"
        seed.mkdir()
        git(seed, "init", "-q", "-b", "main")
        (seed / "f.txt").write_text("v1\n")
        git(seed, "add", "f.txt")
        git(seed, "commit", "-qm", "c1")
        subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(self.origin)],
                       check=True, capture_output=True, env=GIT_ENV)
        # The fork's main checkout + the shell's worktree (born at HEAD, like
        # ensure_worktree does).
        self.repo = base / "fork"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.repo)],
                       check=True, capture_output=True, env=GIT_ENV)
        self.wt = self.repo / ".sc-worktrees" / "dev1"
        git(self.repo, "worktree", "add", str(self.wt), "-b", "shell/dev1")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def advance_origin(self, msg: str = "c2") -> str:
        """Land a new commit on origin/main (another shell's PR merging)."""
        other = Path(self.tmp.name) / f"other-{msg}"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(other)],
                       check=True, capture_output=True, env=GIT_ENV)
        (other / "f.txt").write_text(f"{msg}\n")
        git(other, "commit", "-qam", msg)
        git(other, "push", "-q", "origin", "main")
        return head(other)

    def test_in_sync_reports_clean(self) -> None:
        note = sync_worktree(self.wt, "DEV1")
        self.assertIn("current", note)
        self.assertIn("remote verified", note)

    def test_behind_and_clean_auto_syncs(self) -> None:
        tip = self.advance_origin()
        note = sync_worktree(self.wt, "DEV1")
        self.assertIn("auto_advanced", note)
        self.assertIn("auto-advanced", note)
        self.assertEqual(head(self.wt), tip)
        # Still on the base branch, not detached.
        self.assertEqual(git(self.wt, "symbolic-ref", "--short", "HEAD"),
                         "shell/dev1")

    def test_dirty_tree_blocks_and_is_surfaced(self) -> None:
        self.advance_origin()
        (self.wt / "f.txt").write_text("local edit\n")
        before = head(self.wt)
        note = sync_worktree(self.wt, "DEV1")
        self.assertIn("preserved", note)
        self.assertIn("dirty state", note)
        self.assertEqual(head(self.wt), before)
        self.assertEqual((self.wt / "f.txt").read_text(), "local edit\n")

    def test_local_commits_block_and_are_surfaced(self) -> None:
        self.advance_origin()
        (self.wt / "mine.txt").write_text("x\n")
        git(self.wt, "add", "mine.txt")
        git(self.wt, "commit", "-qm", "local work")
        before = head(self.wt)
        note = sync_worktree(self.wt, "DEV1")
        self.assertIn("preserved", note)
        self.assertIn("local-only commits", note)
        self.assertEqual(head(self.wt), before)

    def test_feature_branch_left_alone(self) -> None:
        git(self.wt, "checkout", "-qb", "feat/x")
        self.advance_origin()
        before = head(self.wt)
        note = sync_worktree(self.wt, "DEV1")
        self.assertIn("active_branch", note)
        self.assertIn("branch `feat/x`", note)
        self.assertEqual(head(self.wt), before)
        self.assertEqual(git(self.wt, "symbolic-ref", "--short", "HEAD"), "feat/x")

    def test_no_remote_soft_fails(self) -> None:
        git(self.repo, "remote", "remove", "origin")
        note = sync_worktree(self.wt, "DEV1")
        self.assertIn("freshness unverified", note)
        self.assertIn("ahead/behind unknown", note)

    def test_in_sync_with_local_commits_notes_them(self) -> None:
        (self.wt / "mine.txt").write_text("x\n")
        git(self.wt, "add", "mine.txt")
        git(self.wt, "commit", "-qm", "local work")
        note = sync_worktree(self.wt, "DEV1")
        self.assertIn("preserved", note)
        self.assertIn("local-only commits", note)

    def test_reviewer_exact_head_is_never_advanced(self) -> None:
        self.advance_origin()
        before = head(self.wt)

        note = sync_worktree(self.wt, "DEV1", "reviewer")

        self.assertIn("reviewer_exact_head", note)
        self.assertIn("reviewer head pinned", note)
        self.assertEqual(head(self.wt), before)

    def test_declared_work_repo_is_not_substituted_by_local_only_substrate(self) -> None:
        substrate = Path(self.tmp.name) / "substrate"
        substrate.mkdir()
        git(substrate, "init", "-q", "-b", "main")
        (substrate / "home.txt").write_text("home\n")
        git(substrate, "add", "home.txt")
        git(substrate, "commit", "-qm", "home")
        self.advance_origin()

        with mock.patch.object(run_mod.install, "work_repo", return_value=str(self.repo)):
            floor = run_mod.main_checkout_note(substrate)
            work = run_mod.declared_work_repo_note(substrate)

        self.assertIn(f"live_engine_checkout: `{substrate.resolve()}`", floor)
        self.assertIn("remote unverified", floor)
        self.assertIn(f"shared_work_repo: `{self.repo.resolve()}`", work)
        self.assertIn("remote verified", work)
        self.assertIn("behind 1", work)
        self.assertNotIn(str(substrate.resolve()), work)


class LaunchPathFreshnessWiringTest(unittest.TestCase):
    def test_interactive_headless_and_interface_compositions_receive_work_repo(self) -> None:
        tree = ast.parse(inspect.getsource(run_mod))
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "compose_boot"
        ]
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertIn("work_repo_note", {item.arg for item in call.keywords})

        self.assertIn("declared_work_repo_note", inspect.getsource(run_mod.main))
        self.assertIn(
            "declared_work_repo_note",
            inspect.getsource(run_mod.prepare_launch),
        )


class ShellWorkDirTest(unittest.TestCase):
    """The shared boot-cwd resolver (flag #61): admin boots at the repo
    root; every other flavor — dev, planner, reviewer — boots in its own
    .sc-worktrees/<shortname> worktree."""

    def test_role_resolution(self) -> None:
        root = Path("/repo")
        with mock.patch.object(run_mod, "REPO_ROOT", root):
            for flavor in ("dev", "planner", "reviewer", None):
                with self.subTest(flavor=flavor):
                    self.assertEqual(
                        shell_work_dir("PLN1", flavor),
                        root / ".sc-worktrees" / "pln1")
            self.assertEqual(shell_work_dir("ADMIN", "admin"), root)
            self.assertEqual(shell_work_dir("", "dev"), root)


class EnsureWorktreeTest(unittest.TestCase):
    """ensure_worktree is the provisioning the Interface reserve path now
    shares with the CLI boot (flag #61): it must create a missing shell
    worktree on branch shell/<shortname>, idempotently."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "fork"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "f.txt").write_text("v1\n")
        git(self.repo, "add", "f.txt")
        git(self.repo, "commit", "-qm", "c1")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_provisions_missing_worktree(self) -> None:
        wt = self.repo / ".sc-worktrees" / "pln1"
        with mock.patch.object(run_mod, "REPO_ROOT", self.repo):
            ensure_worktree(wt, "PLN1")
            self.assertTrue(wt.is_dir())
            self.assertIn("shell/pln1",
                          git(self.repo, "branch", "--list", "shell/pln1"))
            self.assertIn(str(wt), git(self.repo, "worktree", "list"))
            ensure_worktree(wt, "PLN1")  # second call is a no-op
        self.assertEqual(git(wt, "symbolic-ref", "--short", "HEAD"),
                         "shell/pln1")

    def test_git_that_never_returns_ends_the_boot_with_a_clear_error(self) -> None:
        """A share that restarts directory listings makes Git spin forever on
        its worktree records; the boot must stop and say so."""
        wt = self.repo / ".sc-worktrees" / "pln1"
        with mock.patch.object(run_mod, "REPO_ROOT", self.repo):
            ensure_worktree(wt, "PLN1")

        def never_returns(command, **kwargs):
            self.assertEqual(kwargs["timeout"], run_mod.WORKTREE_GIT_TIMEOUT_S)
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        for existing, expected in ((wt, "worktree repair"),
                                   (self.repo / ".sc-worktrees" / "dev9", "worktree list")):
            with self.subTest(expected=expected), \
                    mock.patch.object(run_mod, "REPO_ROOT", self.repo), \
                    mock.patch.object(run_mod.subprocess, "run", side_effect=never_returns) as git_run, \
                    self.assertRaises(SystemExit) as stopped:
                ensure_worktree(existing, existing.name.upper())
            message = str(stopped.exception)
            self.assertIn(expected, message)
            self.assertIn(f"did not finish within {run_mod.WORKTREE_GIT_TIMEOUT_S} seconds", message)
            self.assertIn("restarting directory listings", message)
            self.assertEqual(git_run.call_count, 1)
        self.assertFalse((self.repo / ".sc-worktrees" / "dev9").exists())

    def test_repairs_existing_worktree_after_repo_relocation(self) -> None:
        wt = self.repo / ".sc-worktrees" / "pln1"
        with mock.patch.object(run_mod, "REPO_ROOT", self.repo):
            ensure_worktree(wt, "PLN1")

        moved = Path(self.tmp.name) / "Repos" / "fork"
        moved.parent.mkdir()
        self.repo.rename(moved)
        moved_wt = moved / ".sc-worktrees" / "pln1"

        with mock.patch.object(run_mod, "REPO_ROOT", moved):
            ensure_worktree(moved_wt, "PLN1")

        self.assertEqual(
            Path(git(moved_wt, "rev-parse", "--show-toplevel")),
            moved_wt.resolve(),
        )
        self.assertIn(str(moved_wt.resolve()), git(moved, "worktree", "list"))


if __name__ == "__main__":
    unittest.main()
