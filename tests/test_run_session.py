#!/usr/bin/env python3
"""Regression tests for atomic, contention-safe launcher session opening."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import venv
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / ".super-coder" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import db_driver  # noqa: E402
import run  # noqa: E402


def _run_vibe_terminal_fixture(root: Path) -> None:
    """Use main's real launch/exec path with a private synthetic boot ledger."""
    shell = {"shell_id": 1, "display_name": "Synthetic", "shortname": "DEV1",
             "flavor": "dev", "api_key": "synthetic-shell-key"}
    con = mock.Mock()
    con.execute.return_value.fetchone.return_value = shell
    analytics = SimpleNamespace(sweep=lambda **_: {"inserted": 0, "updated": 0})
    with ExitStack() as stack:
        stack.enter_context(mock.patch.dict(sys.modules, {"analytics": analytics}))
        for owner, name, value in (
            (run, "REPO_ROOT", root),
            (run.install, "is_source_repo", mock.Mock(return_value=True)),
            (run.subprocess, "run", mock.Mock(return_value=SimpleNamespace(returncode=0))),
            (run.callable_floor, "require_callable_floor", mock.Mock()),
            (run.global_pointer, "reconcile", mock.Mock()),
            (run, "open_db", mock.Mock(return_value=con)),
            (run.seed_skills, "sync_engine_skills", mock.Mock(return_value=[])),
            (run, "authenticate", mock.Mock(return_value={"user_id": 1})),
            (run, "flavor_defaults", mock.Mock(return_value={"dev": {
                "default_harness": "vibe", "models": {}, "efforts": {}}})),
            (run, "list_shells", mock.Mock(return_value=[shell])),
            (run, "pick_shell", mock.Mock(return_value=shell)),
            (run, "browser_conversation_active", mock.Mock(return_value=False)),
            (run, "confirm_live", mock.Mock(return_value=True)),
            (run, "ensure_harness_path", mock.Mock()),
            (run.harness_cli, "native_login_notice", mock.Mock(return_value=None)),
            (run, "open_session", mock.Mock(return_value=("synthetic", 1))),
            (run.ports_mod, "resolve", mock.Mock(return_value={})),
            (run, "shell_work_dir", mock.Mock(return_value=root)),
            (run, "main_checkout_note", mock.Mock(return_value=None)),
            (run, "declared_work_repo_note", mock.Mock(return_value=None)),
            (run, "compose_boot", mock.Mock(return_value="Synthetic boot\n")),
            (run, "collect_dev_tools", mock.Mock(return_value=[])),
            (run.run_seat, "launch_seats", mock.Mock(return_value=["tui"])),
            (run, "render_harness_skills", mock.Mock(return_value={
                "written": [], "deleted": [], "skipped": [], "dirs": []})),
            (run, "resolve_opencode_plugins", mock.Mock()),
            (run, "set_terminal_tab_title", mock.Mock()),
            (run.agent_scratch, "environment", mock.Mock(return_value={})),
            (run, "_shell_path", mock.Mock(side_effect=lambda _, inherited: inherited)),
        ):
            stack.enter_context(mock.patch.object(owner, name, value))
        sys.argv = ["run.py", "DEV1", "--harness", "vibe"]
        run.main()


class VibeTerminalCoverageTest(unittest.TestCase):
    def test_shared_terminal_exec_preserves_native_settings_and_usage(self):
        cases = ((False, True, False), (True, True, False), (True, False, False),
                 (False, True, True))
        for sandbox, enabled, alternate in cases:
            with self.subTest(sandbox=sandbox, enabled=enabled, alternate=alternate), \
                    tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                home = root / "home"
                vibe_home = home / ".vibe"
                vibe_home.mkdir(parents=True)
                sentinel = vibe_home / ".env"
                sentinel.write_text("SYNTHETIC_KEY=sentinel\n")
                config = vibe_home / "config.toml"
                config.write_text('[session_logging]\nsession_prefix = "custom"\n')
                stub = root / "vibe"
                stub.write_text(f"#!{sys.executable}\n" + '''
import json, os, signal, sys
from pathlib import Path
home = Path(os.environ["VIBE_HOME"])
assert (home / ".env").read_text() == "SYNTHETIC_KEY=sentinel\\n"
assert os.environ["MISTRAL_API_KEY"] == "synthetic-api-key"
assert os.environ["VIBE_ACTIVE_MODEL"] == "synthetic-model"
assert os.environ["VIBE_SESSION_LOGGING__SESSION_PREFIX"] == "custom"
assert os.environ["SC_SEAT"] == "tui"
assert sys.argv[1:] == (["--trust", "--agent", "auto-approve"] if os.environ.get("SC_SANDBOX") else ["--trust"])
(home / "vibehistory").write_text("synthetic prompt\\n")
if os.environ["VIBE_SESSION_LOGGING__ENABLED"] == "true":
    path = Path(os.environ["VIBE_SESSION_LOGGING__SAVE_DIR"]) / "custom_20261220_000000_ref" / "meta.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "session_id": "synthetic-ref", "start_time": "2026-12-20T00:00:00Z",
        "environment": {"working_directory": str(Path.cwd())},
        "stats": {"session_prompt_tokens": 12, "session_completion_tokens": 3},
        "config": {"active_model": "synthetic-model"},
    }))
if os.environ.get("STUB_ABRUPT_EXIT"):
    os.kill(os.getpid(), signal.SIGKILL)
sys.exit(23)
''')
                stub.chmod(0o700)
                default_dir = vibe_home / "logs/session"
                save_dir = root / "custom-sessions" if alternate else default_dir
                env = {
                    "HOME": str(home), "VIBE_HOME": str(vibe_home),
                    "PATH": f"{root}{os.pathsep}{os.defpath}", "SC_NO_AUTOPRUNE": "1",
                    "VIBE_SESSION_LOGGING__SAVE_DIR": str(save_dir),
                    "VIBE_SESSION_LOGGING__SESSION_PREFIX": "custom",
                    "VIBE_SESSION_LOGGING__ENABLED": str(enabled).lower(),
                    "MISTRAL_API_KEY": "synthetic-api-key", "VIBE_ACTIVE_MODEL": "synthetic-model",
                    "PYTHONPATH": str(Path(__file__).parent), "PYTHONDONTWRITEBYTECODE": "1",
                }
                if sandbox:
                    env["SC_SANDBOX"] = "1"
                if alternate:
                    env["STUB_ABRUPT_EXIT"] = "1"
                result = subprocess.run(
                    [sys.executable, "-c", (
                        "from test_run_session import _run_vibe_terminal_fixture; "
                        "from pathlib import Path; _run_vibe_terminal_fixture(Path.cwd())"
                    )],
                    cwd=root, env=env, capture_output=True, text=True, timeout=15, check=False,
                )
                self.assertEqual(result.returncode, -9 if alternate else 23, result.stderr)
                self.assertIn(
                    "Vibe native history uses shared storage; automatic 30-day native expiry unavailable",
                    result.stderr,
                )
                self.assertNotIn("synthetic-api-key", result.stderr)
                self.assertEqual(sentinel.read_text(), "SYNTHETIC_KEY=sentinel\n")
                self.assertEqual(config.read_text(), '[session_logging]\nsession_prefix = "custom"\n')
                self.assertEqual((vibe_home / "vibehistory").read_text(), "synthetic prompt\n")
                from token_parsers import vibe
                self.assertEqual(save_dir.exists(), enabled)
                with mock.patch.object(vibe, "DATA_DIR", default_dir):
                    rows = vibe.sweep(root, lambda _: None, lambda _: None)
                self.assertEqual(len(rows), int(enabled and not alternate))
                if rows:
                    self.assertEqual((rows[0]["input_tokens"], rows[0]["output_tokens"]), (12, 3))


SCHEMA = """
CREATE TABLE shells (
    shell_id INTEGER PRIMARY KEY,
    active_archive_id INTEGER
);
CREATE TABLE shell_memory_archives (
    archive_id INTEGER PRIMARY KEY AUTOINCREMENT,
    shell_id INTEGER NOT NULL,
    session_id TEXT NOT NULL,
    date TEXT NOT NULL,
    full_narrative TEXT NOT NULL,
    started_at TEXT,
    harness TEXT,
    provider TEXT,
    model TEXT,
    UNIQUE (shell_id, session_id)
);
CREATE TABLE session_token_usage (
    archive_id INTEGER
);
CREATE TABLE skills (
    skill_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL,
    category TEXT NOT NULL,
    command TEXT,
    common INTEGER NOT NULL,
    content TEXT NOT NULL,
    is_deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE lock_probe (
    probe_id INTEGER PRIMARY KEY,
    value INTEGER NOT NULL
);
INSERT INTO shells (shell_id, active_archive_id) VALUES (1, NULL);
INSERT INTO lock_probe (probe_id, value) VALUES (1, 0);
"""


class RenderOnlyAuthenticationTest(unittest.TestCase):
    def test_render_only_is_noninteractive_even_with_a_tty(self) -> None:
        self.assertFalse(
            run.interactive_authentication(headless=False, render_only=True)
        )

    def test_normal_terminal_boot_remains_interactive(self) -> None:
        self.assertTrue(
            run.interactive_authentication(headless=False, render_only=False)
        )


class FlavorRouteDefaultsTest(unittest.TestCase):
    def test_loader_projects_nullable_per_harness_effort(self) -> None:
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        self.addCleanup(con.close)
        con.execute(
            "CREATE TABLE flavor_defaults ("
            "flavor TEXT,harness TEXT,model TEXT,effort TEXT,is_default INTEGER)"
        )

        con.executemany(
            "INSERT INTO flavor_defaults VALUES (?,?,?,?,?)",
            [
                ("dev", "codex", "gpt-test", "low", 1),
                ("dev", "kimi", None, None, 0),
            ],
        )
        self.assertEqual(
            run.flavor_defaults(con),
            {"dev": {
                "default_harness": "codex",
                "models": {"codex": "gpt-test", "kimi": None},
                "efforts": {"codex": "low", "kimi": None},
            }},
        )

    def test_provider_family_route_is_owned_by_opencode(self) -> None:
        self.assertEqual(
            "ollama-cloud",
            run.session_provider(
                "opencode", "ollama-cloud/deepseek-v4-pro:0813"
            ),
        )


class ShellPathTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "repo"
        self.worktree = self.root / ".sc-worktrees" / "dev1"
        self.worktree.mkdir(parents=True)
        self.root_patch = mock.patch.object(run, "REPO_ROOT", self.root)
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)
        self.wrapper = Path(self.tmp.name) / "home" / ".local" / "bin" / "sc"
        self.wrapper.parent.mkdir(parents=True)
        self.wrapper.write_bytes(run.sc_wrapper.WRAPPER_BYTES)
        self.wrapper.chmod(0o755)
        wrapper_patch = mock.patch.object(
            run.sc_wrapper, "wrapper_path", return_value=self.wrapper
        )
        wrapper_patch.start()
        self.addCleanup(wrapper_patch.stop)

    def _python(self, *, executable: bool = True) -> Path:
        project_bin = self.worktree / ".venv" / "bin"
        project_bin.mkdir(parents=True)
        python = project_bin / "python"
        python.write_text("probe fixture")
        python.chmod(0o755 if executable else 0o644)
        return python

    def _completed_probe(
        self,
        *,
        version: tuple[int, int] = (3, 14),
        prefix: Path | None = None,
        base_prefix: Path | None = None,
        returncode: int = 0,
    ) -> subprocess.CompletedProcess:
        prefix = prefix or self.worktree / ".venv"
        base_prefix = base_prefix or self.root / "baseline-python"
        return subprocess.CompletedProcess(
            args=[],
            returncode=returncode,
            stdout=json.dumps({
                "version": list(version),
                "prefix": str(prefix),
                "base_prefix": str(base_prefix),
            }),
            stderr="",
        )

    def _path_and_warning(self, completed=None) -> tuple[str, str]:
        stderr = io.StringIO()
        patcher = (
            mock.patch.object(run.subprocess, "run", return_value=completed)
            if completed is not None
            else nullcontext()
        )
        with patcher, redirect_stderr(stderr):
            path = run._shell_path(self.worktree, "/usr/local/bin:/usr/bin")
        return path, stderr.getvalue()

    def test_python_314_virtualenv_precedes_inherited_tools(self) -> None:
        python = self._python()
        completed = self._completed_probe()

        with mock.patch.object(
            run.subprocess, "run", return_value=completed
        ) as probe:
            path = run._shell_path(
                self.worktree, "/usr/local/bin:/usr/bin"
            )

        self.assertEqual(
            path,
            f"{self.wrapper.parent}:{python.parent}:/usr/local/bin:/usr/bin",
        )
        probe.assert_called_once_with(
            [
                str(python),
                "-I",
                "-S",
                "-c",
                run.VENV_PROBE_SCRIPT,
            ],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )

    def test_real_python_314_virtualenv_is_admitted(self) -> None:
        project_venv = self.worktree / ".venv"
        venv.EnvBuilder(with_pip=False).create(project_venv)

        path, warning = self._path_and_warning()

        self.assertEqual(
            path,
            f"{self.wrapper.parent}:{project_venv / 'bin'}:/usr/local/bin:/usr/bin",
        )
        self.assertEqual(warning, "")

    def test_sibling_worktree_symlinked_environment_is_omitted(self) -> None:
        sibling_venv = self.root / ".sc-worktrees" / "dev2" / ".venv"
        sibling_bin = sibling_venv / "bin"
        sibling_bin.mkdir(parents=True)
        sibling_python = sibling_bin / "python"
        sibling_python.write_text("probe fixture")
        sibling_python.chmod(0o755)
        (self.worktree / ".venv").symlink_to(
            Path("..") / "dev2" / ".venv"
        )
        stderr = io.StringIO()

        with mock.patch.object(
            run.subprocess,
            "run",
            return_value=self._completed_probe(prefix=sibling_venv),
        ) as probe, redirect_stderr(stderr):
            path = run._shell_path(
                self.worktree, "/usr/local/bin:/usr/bin"
            )

        self.assertEqual(path, f"{self.wrapper.parent}:/usr/local/bin:/usr/bin")
        self.assertIn("symlinked .venv root", stderr.getvalue())
        self.assertIn("run `sc deps`", stderr.getvalue())
        probe.assert_not_called()

    def test_symlinked_bin_escape_is_omitted(self) -> None:
        project_venv = self.worktree / ".venv"
        project_venv.mkdir()
        sibling_bin = (
            self.root / ".sc-worktrees" / "dev2" / ".venv" / "bin"
        )
        sibling_bin.mkdir(parents=True)
        sibling_python = sibling_bin / "python"
        sibling_python.write_text("probe fixture")
        sibling_python.chmod(0o755)
        (project_venv / "bin").symlink_to(sibling_bin)
        stderr = io.StringIO()

        with mock.patch.object(
            run.subprocess,
            "run",
            return_value=self._completed_probe(prefix=project_venv),
        ) as probe, redirect_stderr(stderr):
            path = run._shell_path(
                self.worktree, "/usr/local/bin:/usr/bin"
            )

        self.assertEqual(path, f"{self.wrapper.parent}:/usr/local/bin:/usr/bin")
        warning = stderr.getvalue()
        self.assertIn(".venv/bin resolves outside assigned .venv", warning)
        self.assertIn("run `sc deps`", warning)
        probe.assert_not_called()

    def test_absent_environment_is_omitted_without_warning(self) -> None:
        path, warning = self._path_and_warning()
        self.assertEqual(path, f"{self.wrapper.parent}:/usr/local/bin:/usr/bin")
        self.assertEqual(warning, "")

    def test_non_directory_bin_is_omitted_with_remedy(self) -> None:
        project_bin = self.worktree / ".venv" / "bin"
        project_bin.parent.mkdir(parents=True)
        project_bin.write_text("not a directory")
        path, warning = self._path_and_warning()
        self.assertEqual(path, f"{self.wrapper.parent}:/usr/local/bin:/usr/bin")
        self.assertIn(str(self.worktree), warning)
        self.assertIn(".venv/bin is not a directory", warning)
        self.assertIn("run `sc deps`", warning)

    def test_missing_interpreter_is_omitted_with_remedy(self) -> None:
        (self.worktree / ".venv" / "bin").mkdir(parents=True)
        path, warning = self._path_and_warning()
        self.assertEqual(path, f"{self.wrapper.parent}:/usr/local/bin:/usr/bin")
        self.assertIn("missing .venv/bin/python", warning)
        self.assertIn("run `sc deps`", warning)

    def test_dangling_interpreter_is_omitted_with_remedy(self) -> None:
        project_bin = self.worktree / ".venv" / "bin"
        project_bin.mkdir(parents=True)
        (project_bin / "python").symlink_to(self.root / "missing-python")
        path, warning = self._path_and_warning()
        self.assertEqual(path, f"{self.wrapper.parent}:/usr/local/bin:/usr/bin")
        self.assertIn("dangling .venv/bin/python symlink", warning)
        self.assertTrue((project_bin / "python").is_symlink())

    def test_non_executable_interpreter_is_omitted_with_remedy(self) -> None:
        python = self._python(executable=False)
        path, warning = self._path_and_warning()
        self.assertEqual(path, f"{self.wrapper.parent}:/usr/local/bin:/usr/bin")
        self.assertIn("not an executable regular file", warning)
        self.assertEqual(python.stat().st_mode & 0o777, 0o644)

    def test_timed_out_probe_is_omitted_with_remedy(self) -> None:
        self._python()
        stderr = io.StringIO()
        with mock.patch.object(
            run.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired("python", 3),
        ), redirect_stderr(stderr):
            path = run._shell_path(self.worktree, "/usr/bin")
        self.assertEqual(path, f"{self.wrapper.parent}:/usr/bin")
        self.assertIn("Python probe timed out after 3 seconds", stderr.getvalue())

    def test_foreign_prefix_is_omitted_with_remedy(self) -> None:
        self._python()
        foreign = self.root / "other-worktree" / ".venv"
        path, warning = self._path_and_warning(
            self._completed_probe(prefix=foreign)
        )
        self.assertEqual(path, f"{self.wrapper.parent}:/usr/local/bin:/usr/bin")
        self.assertIn(f"Python reported foreign prefix {foreign}", warning)

    def test_python_313_environment_is_omitted_with_remedy(self) -> None:
        self._python()
        path, warning = self._path_and_warning(
            self._completed_probe(version=(3, 13))
        )
        self.assertEqual(path, f"{self.wrapper.parent}:/usr/local/bin:/usr/bin")
        self.assertIn("Python 3.14 is required; found 3.13", warning)

    def test_python_315_environment_is_omitted_with_remedy(self) -> None:
        self._python()
        path, warning = self._path_and_warning(
            self._completed_probe(version=(3, 15))
        )
        self.assertEqual(path, f"{self.wrapper.parent}:/usr/local/bin:/usr/bin")
        self.assertIn("Python 3.14 is required; found 3.15", warning)

    def test_nonzero_probe_is_omitted_with_remedy(self) -> None:
        self._python()
        path, warning = self._path_and_warning(
            self._completed_probe(returncode=9)
        )
        self.assertEqual(path, f"{self.wrapper.parent}:/usr/local/bin:/usr/bin")
        self.assertIn("Python probe exited 9", warning)

    def test_invalid_probe_report_is_omitted_with_remedy(self) -> None:
        self._python()
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="not-json", stderr=""
        )
        path, warning = self._path_and_warning(completed)
        self.assertEqual(path, f"{self.wrapper.parent}:/usr/local/bin:/usr/bin")
        self.assertIn("Python probe returned an invalid report", warning)

    def test_non_virtual_prefix_is_omitted_with_remedy(self) -> None:
        self._python()
        prefix = self.worktree / ".venv"
        path, warning = self._path_and_warning(
            self._completed_probe(prefix=prefix, base_prefix=prefix)
        )
        self.assertEqual(path, f"{self.wrapper.parent}:/usr/local/bin:/usr/bin")
        self.assertIn("Python reported no virtual environment", warning)

    def test_interactive_and_prepared_launches_share_the_path_builder(self) -> None:
        source = (SCRIPTS / "run.py").read_text()
        assignment = 'env["PATH"] = _shell_path(work_dir, env.get("PATH", ""))'
        self.assertEqual(source.count(assignment), 2)

    def test_bare_sc_selects_linked_worktree_even_with_main_on_inherited_path(self) -> None:
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.root)], check=True)
        launcher = self.root / "sc"
        launcher.write_text("#!/bin/sh\nprintf 'main:%s\\n' \"$1\"\n")
        launcher.chmod(0o755)
        subprocess.run(["git", "-C", str(self.root), "add", "sc"], check=True)
        subprocess.run(
            ["git", "-C", str(self.root), "-c", "user.name=Fixture",
             "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture"],
            check=True,
        )
        caller = Path(self.tmp.name) / "linked"
        subprocess.run(
            ["git", "-C", str(self.root), "worktree", "add", "-qb", "linked", str(caller)],
            check=True,
        )
        (caller / "sc").write_text("#!/bin/sh\nprintf 'linked:%s\\n' \"$1\"\n")
        (caller / "sc").chmod(0o755)
        path = run._shell_path(caller, f"{self.root}:/usr/bin")
        env = {**os.environ, "PATH": path}
        resolved = subprocess.run(
            ["sh", "-c", "command -v sc"], cwd=caller, env=env,
            text=True, capture_output=True, check=True,
        )
        self.assertEqual(resolved.stdout.strip(), str(self.wrapper))
        bare = subprocess.run(
            ["sc", "test"], cwd=caller, env=env,
            text=True, capture_output=True, check=True,
        )
        self.assertEqual(bare.stdout, "linked:test\n")
        explicit = subprocess.run(
            [str(launcher), "test"], cwd=caller, env=env,
            text=True, capture_output=True, check=True,
        )
        self.assertEqual(explicit.stdout, "main:test\n")

    def test_missing_wrapper_does_not_fall_back_to_main_launcher(self) -> None:
        self.wrapper.unlink()
        self.assertEqual(
            run._shell_path(self.worktree, f"{self.root}:/usr/bin"), "/usr/bin"
        )

    def test_unset_home_does_not_abort_launch_path(self) -> None:
        with mock.patch.object(
            run.sc_wrapper, "wrapper_path",
            side_effect=run.sc_wrapper.WrapperError("HOME is unset"),
        ):
            self.assertEqual(
                run._shell_path(self.worktree, f"{self.root}:/usr/bin"),
                "/usr/bin",
            )

    def test_docker_keeps_inherited_wrapper_without_host_path(self) -> None:
        with mock.patch.dict(os.environ, {"SC_SANDBOX": "1"}):
            self.assertEqual(
                run._shell_path(self.worktree, f"{self.root}:/usr/local/bin:/usr/bin"),
                "/usr/local/bin:/usr/bin",
            )


class _FailAfterArchive:
    """Connection proxy that injects a lock after the archive INSERT."""

    def __init__(self, con: sqlite3.Connection) -> None:
        self._con = con

    def execute(self, sql: str, parameters=()):
        if sql.startswith("UPDATE shells SET active_archive_id"):
            raise sqlite3.OperationalError("database is locked")
        return self._con.execute(sql, parameters)

    def __getattr__(self, name: str):
        return getattr(self._con, name)


class _RollbackSignal:
    """Connection proxy that exposes the first failed attempt to the test."""

    def __init__(self, con: sqlite3.Connection, rolled_back: threading.Event) -> None:
        self._con = con
        self._rolled_back = rolled_back
        self.rollback_count = 0

    def rollback(self) -> None:
        self._con.rollback()
        self.rollback_count += 1
        self._rolled_back.set()

    def __getattr__(self, name: str):
        return getattr(self._con, name)


class _StopAfterSession(RuntimeError):
    """Stop main after the real boot prelude and session-open path complete."""


class OpenSessionContentionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.path = Path(self.tempdir.name) / "shell.db"
        con = db_driver.connect(self.path)
        con.executescript(SCHEMA)
        con.commit()
        con.close()

    def _connect(self, busy_timeout_ms: int = 5000):
        con = db_driver.connect(self.path)
        con.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
        self.addCleanup(con.close)
        return con

    def _seed_fresh_engine_skills(self, con) -> None:
        for skill in run.seed_skills._engine_specs():
            con.execute(
                "INSERT INTO skills "
                "(name, description, category, command, common, content) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    skill["name"],
                    skill["description"],
                    skill["category"],
                    skill["command"],
                    skill["common"],
                    skill["content"],
                ),
            )
        con.commit()

    def test_retries_from_clean_boundary_after_concurrent_writer(self) -> None:
        holder = self._connect()
        holder.execute("BEGIN IMMEDIATE")
        holder.execute("UPDATE lock_probe SET value=1 WHERE probe_id=1")
        outcome: list[tuple[str, int]] = []
        errors: list[BaseException] = []
        first_attempt_rolled_back = threading.Event()
        contender_proxy: list[_RollbackSignal] = []

        def open_contender() -> None:
            contender = db_driver.connect(self.path)
            contender.execute("PRAGMA busy_timeout=30")
            proxy = _RollbackSignal(contender, first_attempt_rolled_back)
            contender_proxy.append(proxy)
            try:
                with mock.patch.object(
                        run, "SESSION_OPEN_RETRY_DELAYS_S", (0.1,)):
                    outcome.append(run.open_session(
                        proxy, 1, lifecycle={"harness": "claude"}))
            except BaseException as exc:
                errors.append(exc)
            finally:
                contender.close()

        contender_thread = threading.Thread(target=open_contender)
        contender_thread.start()
        self.assertTrue(
            first_attempt_rolled_back.wait(2),
            "the first bounded SQLite wait should expire while the writer holds",
        )
        holder.commit()
        contender_thread.join(2)

        self.assertFalse(contender_thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(contender_proxy[0].rollback_count, 1)
        self.assertEqual(outcome, [("0001", 1)])
        verifier = self._connect()
        archive = verifier.execute(
            "SELECT shell_id, session_id, harness FROM shell_memory_archives"
        ).fetchone()
        self.assertEqual(tuple(archive), (1, "0001", "claude"))
        self.assertEqual(
            verifier.execute(
                "SELECT active_archive_id FROM shells WHERE shell_id=1"
            ).fetchone()[0],
            1,
        )

    def test_terminal_busy_failure_rolls_back_partial_archive(self) -> None:
        con = self._connect(busy_timeout_ms=1)
        failing = _FailAfterArchive(con)

        with mock.patch.object(run, "SESSION_OPEN_RETRY_DELAYS_S", (0,)), \
                self.assertRaises(run.SessionOpenError) as raised:
            run.open_session(failing, 1)

        message = str(raised.exception)
        self.assertIn("2 bounded session-open attempt(s)", message)
        self.assertIn("no session or archive was created", message)
        self.assertIn("Retry after the concurrent engine write finishes", message)
        self.assertEqual(
            con.execute("SELECT COUNT(*) FROM shell_memory_archives").fetchone()[0],
            0,
        )
        self.assertIsNone(
            con.execute(
                "SELECT active_archive_id FROM shells WHERE shell_id=1"
            ).fetchone()[0]
        )
        self.assertFalse(con.in_transaction)

    def test_real_headless_boot_prelude_retries_from_clean_boundary(self) -> None:
        setup = self._connect()
        self._seed_fresh_engine_skills(setup)

        first_attempt_rolled_back = threading.Event()
        contender = db_driver.connect(self.path)
        contender.execute("PRAGMA busy_timeout=30")
        self.addCleanup(contender.close)
        proxy = _RollbackSignal(contender, first_attempt_rolled_back)
        holder_ready = threading.Event()
        holder_errors: list[BaseException] = []
        outcome: list[tuple[str, int]] = []

        def hold_concurrent_write() -> None:
            holder = db_driver.connect(self.path)
            holder.execute("PRAGMA busy_timeout=30")
            try:
                try:
                    holder.execute("BEGIN IMMEDIATE")
                    holder.execute(
                        "UPDATE lock_probe SET value=1 WHERE probe_id=1"
                    )
                except BaseException as exc:
                    holder_errors.append(exc)
                    holder_ready.set()
                    return
                holder_ready.set()
                if first_attempt_rolled_back.wait(2):
                    holder.commit()
                else:
                    holder.rollback()
            finally:
                holder.close()

        holder_thread: list[threading.Thread] = []
        chosen = {"shell_id": 1, "shortname": "DEV1", "flavor": "dev"}
        fdefaults = {
            "dev": {"default_harness": "claude", "models": {"claude": "sonnet"}}
        }
        analytics = mock.Mock()
        analytics.sweep.return_value = {"inserted": 0, "updated": 0}
        real_open_session = run.open_session

        def pick_after_prelude(*_args):
            thread = threading.Thread(target=hold_concurrent_write)
            holder_thread.append(thread)
            thread.start()
            self.assertTrue(holder_ready.wait(2))
            return chosen

        def stop_after_session(*args, **kwargs):
            outcome.append(real_open_session(*args, **kwargs))
            raise _StopAfterSession

        @contextmanager
        def spinner(_label: str, *, enabled: bool):
            self.assertFalse(enabled)
            yield SimpleNamespace(label="")

        with mock.patch.dict(run.os.environ, {}, clear=True), \
                mock.patch.dict(sys.modules, {"analytics": analytics}), \
                mock.patch.object(
                    run.sys, "argv",
                    ["run.py", "--headless", "DEV1", "--harness", "claude"]), \
                mock.patch.object(run, "open_db", return_value=proxy), \
                mock.patch.object(
                    run, "authenticate", return_value={"user_id": 1}), \
                mock.patch.object(run, "flavor_defaults", return_value=fdefaults), \
                mock.patch.object(run, "list_shells", return_value=[chosen]), \
                mock.patch.object(run, "pick_shell", side_effect=pick_after_prelude), \
                mock.patch.object(
                    run.execution_view,
                    "build",
                    return_value=run.execution_view.ExecutionView(mode="test")), \
                mock.patch.object(
                    run.shell_liveness, "compute",
                    return_value={"supported": False, "indeterminate": 0}), \
                mock.patch.object(run, "ensure_harness_path"), \
                mock.patch.object(run, "load_adapter", return_value={}), \
                mock.patch.object(run, "validate_headless_request"), \
                mock.patch.object(run.style, "spinner", side_effect=spinner), \
                mock.patch.object(
                    run, "SESSION_OPEN_RETRY_DELAYS_S", (0.1,)), \
                mock.patch.object(
                    run, "open_session", side_effect=stop_after_session), \
                self.assertRaises(_StopAfterSession):
            run.main()

        holder_thread[0].join(2)
        self.assertFalse(holder_thread[0].is_alive())
        self.assertEqual(holder_errors, [])
        self.assertTrue(first_attempt_rolled_back.is_set())
        self.assertEqual(proxy.rollback_count, 1)
        self.assertEqual(outcome, [("0001", 1)])

        verifier = self._connect()
        archives = verifier.execute(
            "SELECT shell_id, session_id, harness "
            "FROM shell_memory_archives ORDER BY archive_id"
        ).fetchall()
        self.assertEqual(
            [tuple(row) for row in archives],
            [(1, "0001", "claude")],
        )
        self.assertEqual(
            verifier.execute(
                "SELECT active_archive_id FROM shells WHERE shell_id=1"
            ).fetchone()[0],
            1,
        )


class HeadlessSessionFailureTest(unittest.TestCase):
    def test_host_admin_refuses_sandbox_before_boot_artifacts_or_database(self) -> None:
        with mock.patch.dict(run.os.environ, {"SC_SANDBOX": "1"}, clear=True), \
                mock.patch.object(run.sys, "argv", ["run.py", "--host-admin"]), \
                mock.patch.object(run.global_pointer, "reconcile") as pointers, \
                mock.patch.object(run, "open_db") as open_db, \
                self.assertRaises(SystemExit) as raised:
            run.main()

        self.assertTrue(str(raised.exception).startswith(
            "sc admin: Admin maintains the host instance; the container has no host "
            "state to maintain."), str(raised.exception))
        self.assertIn("Run `subfloor admin` from a host terminal", str(raised.exception))
        pointers.assert_not_called()
        open_db.assert_not_called()

    def test_host_admin_missing_harness_refuses_before_session_creation(self) -> None:
        con = mock.Mock()
        chosen = {"shell_id": 1, "shortname": "ADM1", "flavor": "admin"}
        fdefaults = {
            "admin": {"default_harness": "codex", "models": {"codex": "gpt-test"}}
        }
        open_session = mock.Mock()
        liveness = mock.Mock()

        with mock.patch.dict(run.os.environ, {}, clear=True), \
                mock.patch.object(
                    run.sys, "argv", ["run.py", "--host-admin", "--harness", "codex"]
                ), \
                mock.patch.object(
                    run.global_pointer, "reconcile"
                ) as pointers, \
                mock.patch.object(run, "open_db", return_value=con), \
                mock.patch.object(run.seed_skills, "sync_engine_skills", return_value=[]), \
                mock.patch.object(run, "authenticate", return_value={"user_id": 1}), \
                mock.patch.object(run, "flavor_defaults", return_value=fdefaults), \
                mock.patch.object(run, "select_host_admin", return_value=chosen), \
                mock.patch.object(run, "browser_conversation_active", return_value=False), \
                mock.patch.object(run.sys.stdin, "isatty", return_value=True), \
                mock.patch.object(run.shell_liveness, "compute", liveness), \
                mock.patch.object(run, "ensure_harness_path"), \
                mock.patch.object(
                    run, "load_adapter", return_value={"harness": "codex", "launch": ["codex"]}
                ), \
                mock.patch.object(run.shutil, "which", return_value=None), \
                mock.patch.object(run, "open_session", open_session), \
                self.assertRaises(SystemExit) as raised:
            run.main()

        self.assertEqual(
            str(raised.exception),
            "sc admin: host harness 'codex' is not installed; run ./sc "
            "ensure-harness or use subfloor enter for the container Admin route",
        )
        con.close.assert_called_once_with()
        pointers.assert_not_called()
        liveness.assert_not_called()
        open_session.assert_not_called()

    def test_host_admin_reaches_session_open_when_api_is_unavailable(self) -> None:
        con = mock.Mock()
        chosen = {"shell_id": 1, "shortname": "ADM1", "flavor": "admin"}
        fdefaults = {
            "admin": {"default_harness": "codex", "models": {"codex": "gpt-test"}}
        }
        open_session = mock.Mock(side_effect=_StopAfterSession)
        liveness = mock.Mock()

        with mock.patch.dict(
                run.os.environ,
                {
                    "SC_API_BASE": "http://127.0.0.1:1",
                    "SC_API_TOKEN": "unreachable-test-token",
                },
                clear=True,
            ), \
                mock.patch.object(
                    run.sys, "argv", ["run.py", "--host-admin", "--harness", "codex"]
                ), \
                mock.patch.object(run.global_pointer, "reconcile"), \
                mock.patch.object(run, "open_db", return_value=con), \
                mock.patch.object(run.seed_skills, "sync_engine_skills", return_value=[]), \
                mock.patch.object(run, "authenticate", return_value={"user_id": 1}), \
                mock.patch.object(run, "flavor_defaults", return_value=fdefaults), \
                mock.patch.object(run, "select_host_admin", return_value=chosen), \
                mock.patch.object(run, "browser_conversation_active", return_value=False), \
                mock.patch.object(run.sys.stdin, "isatty", return_value=False), \
                mock.patch.object(run.shell_liveness, "compute", liveness), \
                mock.patch.object(run, "ensure_harness_path"), \
                mock.patch.object(
                    run, "load_adapter", return_value={"launch": ["codex"]}
                ), \
                mock.patch.object(run, "require_host_harness"), \
                mock.patch.object(run, "open_session", open_session), \
                self.assertRaises(_StopAfterSession):
            run.main()

        open_session.assert_called_once_with(
            con,
            1,
            lifecycle={"harness": "codex", "provider": "openai", "model": "gpt-test"},
        )
        liveness.assert_not_called()

    def test_host_admin_preserves_explicit_opencode_model_to_session_boundary(self) -> None:
        con = mock.Mock()
        chosen = {"shell_id": 1, "shortname": "ADM1", "flavor": "admin"}
        fdefaults = {
            "admin": {
                "default_harness": "opencode",
                "models": {"opencode": "ollama-cloud/glm-5.2"},
                "efforts": {},
            }
        }
        open_session = mock.Mock(side_effect=_StopAfterSession)

        with mock.patch.dict(run.os.environ, {}, clear=True), \
                mock.patch.object(
                    run.sys,
                    "argv",
                    [
                        "run.py", "--host-admin", "--harness", "opencode",
                        "--model", "deepseek-v4-flash:cloud",
                    ],
                ), \
                mock.patch.object(run.global_pointer, "reconcile"), \
                mock.patch.object(run, "open_db", return_value=con), \
                mock.patch.object(run.seed_skills, "sync_engine_skills", return_value=[]), \
                mock.patch.object(run, "authenticate", return_value={"user_id": 1}), \
                mock.patch.object(run, "flavor_defaults", return_value=fdefaults), \
                mock.patch.object(run, "select_host_admin", return_value=chosen), \
                mock.patch.object(run, "browser_conversation_active", return_value=False), \
                mock.patch.object(run.sys.stdin, "isatty", return_value=False), \
                mock.patch.object(run, "ensure_harness_path"), \
                mock.patch.object(
                    run,
                    "load_adapter",
                    return_value={
                        "harness": "opencode",
                        "launch": ["opencode"],
                        "headless": {"model_flag": "--model"},
                    },
                ), \
                mock.patch.object(run, "require_host_harness"), \
                mock.patch.object(run, "preflight_controlled_opencode_route"), \
                mock.patch.object(run, "open_session", open_session), \
                self.assertRaises(_StopAfterSession):
            run.main()

        open_session.assert_called_once_with(
            con,
            1,
            lifecycle={
                "harness": "opencode",
                "provider": "ollama-cloud",
                "model": "deepseek-v4-flash:cloud",
            },
        )

    def test_host_admin_refuses_unavailable_controlled_route_before_session(self) -> None:
        con = mock.Mock()
        chosen = {"shell_id": 1, "shortname": "ADM1", "flavor": "admin"}
        fdefaults = {
            "admin": {
                "default_harness": "opencode",
                "models": {"opencode": "ollama-cloud/glm-5.2"},
                "efforts": {},
            }
        }
        open_session = mock.Mock()

        with mock.patch.dict(run.os.environ, {}, clear=True), \
                mock.patch.object(
                    run.sys, "argv", [
                        "run.py", "--host-admin", "--harness", "opencode",
                        "--model", "deepseek-v4-flash:cloud",
                    ],
                ), \
                mock.patch.object(run.global_pointer, "reconcile"), \
                mock.patch.object(run, "open_db", return_value=con), \
                mock.patch.object(run.seed_skills, "sync_engine_skills", return_value=[]), \
                mock.patch.object(run, "authenticate", return_value={"user_id": 1}), \
                mock.patch.object(run, "flavor_defaults", return_value=fdefaults), \
                mock.patch.object(run, "select_host_admin", return_value=chosen), \
                mock.patch.object(run, "browser_conversation_active", return_value=False), \
                mock.patch.object(run.sys.stdin, "isatty", return_value=False), \
                mock.patch.object(run, "ensure_harness_path"), \
                mock.patch.object(
                    run, "load_adapter", return_value={
                        "harness": "opencode",
                        "launch": ["opencode"],
                        "headless": {"model_flag": "--model"},
                    },
                ), \
                mock.patch.object(run, "require_host_harness"), \
                mock.patch.object(
                    run, "preflight_controlled_opencode_route",
                    side_effect=ValueError(
                        "controlled OpenCode route unavailable before launch: "
                        "requested=deepseek-v4-flash:cloud "
                        "selector=ollama-cloud/deepseek-v4-flash"
                    ),
                ), \
                mock.patch.object(run, "open_session", open_session), \
                self.assertRaises(SystemExit) as raised:
            run.main()

        self.assertIn("route unavailable before launch", str(raised.exception))
        con.close.assert_called_once_with()
        open_session.assert_not_called()

    def test_host_admin_non_admin_reference_refuses_before_boot_artifacts(self) -> None:
        con = mock.Mock()
        pointers = mock.Mock()
        with mock.patch.dict(run.os.environ, {}, clear=True), \
                mock.patch.object(run.sys, "argv", ["run.py", "--host-admin", "DEV1"]), \
                mock.patch.object(
                    run.global_pointer, "reconcile", pointers
                ), \
                mock.patch.object(run, "open_db", return_value=con), \
                mock.patch.object(run.seed_skills, "sync_engine_skills", return_value=[]), \
                mock.patch.object(run, "authenticate", return_value={"user_id": 1}), \
                mock.patch.object(run, "flavor_defaults", return_value={}), \
                mock.patch.object(
                    run,
                    "select_host_admin",
                    side_effect=run.LaunchError(
                        "shell 'DEV1' is not the sole active Admin ('ADM1')"
                    ),
                ), \
                self.assertRaises(SystemExit) as raised:
            run.main()

        self.assertEqual(
            str(raised.exception),
            "sc admin: shell 'DEV1' is not the sole active Admin ('ADM1')",
        )
        con.close.assert_called_once_with()
        pointers.assert_not_called()

    def test_host_admin_db_failure_points_to_global_repair_before_artifacts(self) -> None:
        failure = run.db_driver.OperationalError("database disk image is malformed")
        with mock.patch.dict(run.os.environ, {}, clear=True), \
                mock.patch.object(run.sys, "argv", ["run.py", "--host-admin"]), \
                mock.patch.object(
                    run.global_pointer, "reconcile"
                ) as pointers, \
                mock.patch.object(run, "open_db", side_effect=failure), \
                self.assertRaises(SystemExit) as raised:
            run.main()

        message = str(raised.exception)
        self.assertIn(str(run.DB_PATH), message)
        self.assertIn("database disk image is malformed", message)
        self.assertIn("global repair-mode instructions", message)
        pointers.assert_not_called()

    def test_removed_launch_context_flags_fail_before_database_access(self) -> None:
        for option in ("--slot", "--sprint", "--await-sprint-active"):
            with self.subTest(option=option), mock.patch.object(
                    run.sys, "argv", ["run.py", "--headless", "DEV1", option]
                ), mock.patch.object(run, "open_db") as open_db, \
                    self.assertRaises(SystemExit) as raised:
                run.main()
            self.assertIn("unknown option", str(raised.exception))
            open_db.assert_not_called()

    def test_help_prints_usage_before_any_launch_state(self) -> None:
        for argv in (["--headless", "--help"], ["--headless", "pln1", "-h"],
                     ["--help"]):
            with self.subTest(argv=argv), mock.patch.object(
                    run.sys, "argv", ["run.py", *argv]
                ), mock.patch.object(run, "open_db") as open_db, \
                    mock.patch.object(run.global_pointer, "reconcile") as pointers, \
                    mock.patch.object(run.callable_floor,
                                      "require_callable_floor") as floor, \
                    mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                run.main()
            self.assertIn("Usage:", out.getvalue())
            open_db.assert_not_called()
            pointers.assert_not_called()
            floor.assert_not_called()
        # A prompt that merely reads "--help" is a prompt, not a help request.
        self.assertFalse(run._asks_for_help(["--headless", "pln1", "-p", "--help"]))

    def test_sc_run_exits_before_worktree_or_harness_artifacts(self) -> None:
        con = mock.Mock()
        con.execute.return_value.fetchall.return_value = []
        chosen = {"shell_id": 1, "shortname": "DEV1", "flavor": "dev"}
        fdefaults = {
            "dev": {"default_harness": "claude", "models": {"claude": "sonnet"}}
        }
        analytics = mock.Mock()
        analytics.sweep.return_value = {"inserted": 0, "updated": 0}
        ensure_worktree = mock.Mock()
        atomic_write = mock.Mock()
        execvpe = mock.Mock()

        @contextmanager
        def spinner(_label: str, *, enabled: bool):
            self.assertFalse(enabled)
            yield SimpleNamespace(label="")

        with mock.patch.dict(run.os.environ, {}, clear=True), \
                mock.patch.dict(sys.modules, {"analytics": analytics}), \
                mock.patch.object(
                    run.sys, "argv",
                    ["run.py", "--headless", "DEV1", "--harness", "claude"]), \
                mock.patch.object(run, "open_db", return_value=con), \
                mock.patch.object(
                    run.seed_skills, "sync_engine_skills", return_value=[]), \
                mock.patch.object(
                    run, "authenticate", return_value={"user_id": 1}), \
                mock.patch.object(run, "flavor_defaults", return_value=fdefaults), \
                mock.patch.object(run, "list_shells", return_value=[chosen]), \
                mock.patch.object(run, "pick_shell", return_value=chosen), \
                mock.patch.object(
                    run.execution_view,
                    "build",
                    return_value=run.execution_view.ExecutionView(mode="test")), \
                mock.patch.object(
                    run.shell_liveness, "compute",
                    return_value={"supported": False, "indeterminate": 0}), \
                mock.patch.object(run, "ensure_harness_path"), \
                mock.patch.object(run, "load_adapter", return_value={}), \
                mock.patch.object(run, "validate_headless_request"), \
                mock.patch.object(run.style, "spinner", side_effect=spinner), \
                mock.patch.object(
                    run, "open_session",
                    side_effect=run.SessionOpenError(
                        "engine DB remained busy; no session or archive was created")), \
                mock.patch.object(run, "ensure_worktree", ensure_worktree), \
                mock.patch.object(run, "atomic_write", atomic_write), \
                mock.patch.object(run.os, "execvpe", execvpe):
            with self.assertRaises(SystemExit) as raised:
                run.main()

        self.assertIn("sc run: engine DB remained busy", str(raised.exception))
        self.assertIn("no session or archive was created", str(raised.exception))
        con.close.assert_called_once_with()
        ensure_worktree.assert_not_called()
        atomic_write.assert_not_called()
        execvpe.assert_not_called()

    def test_sc_run_headless_refuses_missing_model_before_session_creation(self) -> None:
        con = mock.Mock()
        con.execute.return_value.fetchall.return_value = []
        chosen = {"shell_id": 1, "shortname": "DEV1", "flavor": "dev"}
        fdefaults = {
            "dev": {"default_harness": "kimi", "models": {}}
        }
        open_session = mock.Mock()
        ensure_worktree = mock.Mock()
        execvpe = mock.Mock()

        with mock.patch.dict(run.os.environ, {}, clear=True), \
                mock.patch.object(
                    run.sys, "argv",
                    ["run.py", "--headless", "DEV1", "--harness", "kimi"]), \
                mock.patch.object(run, "open_db", return_value=con), \
                mock.patch.object(
                    run.seed_skills, "sync_engine_skills", return_value=[]), \
                mock.patch.object(
                    run, "authenticate", return_value={"user_id": 1}), \
                mock.patch.object(run, "flavor_defaults", return_value=fdefaults), \
                mock.patch.object(run, "list_shells", return_value=[chosen]), \
                mock.patch.object(run, "pick_shell", return_value=chosen), \
                mock.patch.object(
                    run.execution_view,
                    "build",
                    return_value=run.execution_view.ExecutionView(mode="test")), \
                mock.patch.object(
                    run.shell_liveness, "compute",
                    return_value={"supported": False, "indeterminate": 0}), \
                mock.patch.object(run, "ensure_harness_path"), \
                mock.patch.object(
                    run, "load_adapter",
                    return_value={
                        "harness": "kimi",
                        "headless": {
                            "launch": ["kimi", "--prompt", "{prompt}"],
                            "model_flag": "--model",
                            "effort": {"flag": "--effort"},
                        },
                    },
                ), \
                mock.patch.object(run, "open_session", open_session), \
                mock.patch.object(run, "ensure_worktree", ensure_worktree), \
                mock.patch.object(run.os, "execvpe", execvpe), \
                self.assertRaises(SystemExit) as raised:
            run.main()

        self.assertEqual(
            str(raised.exception),
            "sc run: harness 'kimi' cannot resolve a model: no model was "
            "supplied and no flavor default exists for it; supply an explicit model",
        )
        open_session.assert_not_called()
        ensure_worktree.assert_not_called()
        execvpe.assert_not_called()


LAUNCH_RECORDS = """
CREATE TABLE shell_launch_records (
    shell_id    INTEGER PRIMARY KEY,
    pid         INTEGER NOT NULL,
    start_ticks INTEGER NOT NULL,
    worktree    TEXT    NOT NULL,
    harness     TEXT,
    launched_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
"""


class RecordLaunchTest(unittest.TestCase):
    """Spec #76 H-25: the launch claims the pid it is about to become."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.worktree = self.root / ".sc-worktrees" / "dev6"
        self.worktree.mkdir(parents=True)
        self.db = self.root / "shell.db"
        seed = sqlite3.connect(self.db)
        seed.executescript(LAUNCH_RECORDS)
        seed.commit()
        seed.close()
        # A stat line whose comm carries a space and parens, so the reader
        # cannot pass by splitting naively.
        rest = ["0"] * 30
        rest[19] = "5150"                      # field 22 — starttime
        self.proc = self.root / "proc"
        pid = str(os.getpid())
        process = self.proc / pid
        process.mkdir(parents=True)
        (process / "stat").write_text(f"{pid} (co dex (x)) " + " ".join(rest) + "\n")
        fake_proc = mock.patch.multiple(run.process_identity, PROC=self.proc, DARWIN=False)
        fake_proc.start()
        self.addCleanup(fake_proc.stop)

    def _rows(self, sql: str = "SELECT shell_id, pid, start_ticks, worktree, "
                                "harness FROM shell_launch_records"):
        con = sqlite3.connect(self.db)
        try:
            return con.execute(sql).fetchall()
        finally:
            con.close()

    def _record(self, *, headless: bool = True):
        # record_launch owns the connection it opens, so every call gets a fresh one.
        with mock.patch.object(
                run, "open_db",
                side_effect=lambda: sqlite3.connect(self.db)):
            run.record_launch(1, self.worktree, "codex", headless=headless)
        return self._rows()

    def test_headless_launch_claims_this_pid_and_its_start_ticks(self):
        rows = self._record()
        self.assertEqual(
            [(1, os.getpid(), 5150, str(self.worktree), "codex")], rows)

    def test_an_interactive_boot_makes_no_claim(self):
        # Recording one would arrive pre-claimed on a closed terminal's
        # survivor and suppress the orphan verdict the operator needs.
        self.assertEqual([], self._record(headless=False))

    def test_relaunch_restamps_one_row_rather_than_accumulating(self):
        con = sqlite3.connect(self.db)
        con.execute(
            "INSERT INTO shell_launch_records "
            "(shell_id, pid, start_ticks, worktree, harness) "
            "VALUES (1, 999, 1, ?, 'claude')", (str(self.worktree),))
        con.commit()
        con.close()
        rows = self._record()
        self.assertEqual(1, len(rows))
        self.assertEqual((os.getpid(), 5150, "codex"), rows[0][1:3] + rows[0][4:])

    def test_an_unmigrated_fork_does_not_fail_the_boot(self):
        con = sqlite3.connect(self.db)
        con.execute("DROP TABLE shell_launch_records")
        con.commit()
        con.close()
        with mock.patch.object(
                run, "open_db",
                side_effect=lambda: sqlite3.connect(self.db)):
            run.record_launch(1, self.worktree, "codex", headless=True)

    def test_unreadable_start_ticks_makes_no_claim(self):
        missing = self.root / "absent"
        with mock.patch.object(
                run, "open_db",
                side_effect=lambda: sqlite3.connect(self.db)), \
                mock.patch.object(run.process_identity, "PROC", missing):
            run.record_launch(1, self.worktree, "codex", headless=True)
        self.assertEqual([], self._rows())


if __name__ == "__main__":
    unittest.main()
