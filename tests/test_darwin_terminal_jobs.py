"""Native process and terminal ownership regressions for the Darwin seat."""
from __future__ import annotations

import os
import pty
import select
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

ENGINE = Path(__file__).resolve().parents[1] / ".super-coder"
sys.path[:0] = [str(ENGINE / "scripts"), str(ENGINE / "api")]

import engine_ops
import harness_cli
import process_identity
import run
import runs
import shell_liveness


def test_engine_ops_requires_the_process_identity_and_exact_script(tmp_path):
    script_path = tmp_path / "engine ops fixture.py"
    # The script reports readiness itself, so its argv is published before any identity read.
    script_path.write_text("import sys, time; sys.stdout.write('ready\\n'); sys.stdout.flush(); time.sleep(30)\n")
    with subprocess.Popen(
        [sys.executable, script_path.name, "", "last"], cwd=tmp_path,
        start_new_session=True, env={**os.environ, "SC_TEST_MARKER": "sample"},
        stdout=subprocess.PIPE, bufsize=0,
    ) as child:
        try:
            ready = child.stdout.fileno()
            assert select.select([ready], [], [], 10)[0], "fixture never signalled readiness"
            assert os.read(ready, 6) == b"ready\n"
            ticks = engine_ops.pid_start_ticks(child.pid)
            assert ticks is not None
            assert engine_ops.pid_alive(child.pid, ticks)
            assert not engine_ops.pid_alive(child.pid, ticks + 1)
            assert process_identity.cmdline(child.pid)[1:] == [script_path.name, "", "last"]
            assert process_identity.environ_has(child.pid, b"SC_TEST_MARKER=sample")
            assert not process_identity.environ_has(child.pid, b"last")
            assert engine_ops.runs_script(child.pid, script_path)
            assert not engine_ops.runs_script(child.pid, tmp_path / "elsewhere" / script_path.name)

            record = {"pid": child.pid, "pid_start_ticks": ticks, "boot_id": engine_ops.boot_id()}
            assert record["boot_id"]
            assert engine_ops.operation_pids(record) == [child.pid]
            assert engine_ops.operation_pids({**record, "pid_start_ticks": ticks - 1}) == []
            assert engine_ops.operation_pids({**record, "boot_id": "previous-boot"}) == []
        finally:
            child.terminate()
            child.wait(timeout=5)
    assert not engine_ops.pid_alive(child.pid, ticks)


@pytest.mark.skipif(sys.platform != "darwin", reason="requires Darwin libproc and audit-token signals")
def test_darwin_worktree_holder_survives_exec_and_releases_only_confirmed_process(tmp_path):
    worktree = tmp_path / ".sc-worktrees" / "dev1"
    worktree.mkdir(parents=True)
    launcher = worktree / "claude"
    launcher.symlink_to("/bin/sleep")
    script = """
import fcntl, os, signal, sys, termios
signal.signal(signal.SIGHUP, signal.SIG_IGN)
terminal = os.open(sys.argv[1], os.O_RDWR)
fcntl.ioctl(terminal, termios.TIOCSCTTY)
os.set_inheritable(terminal, True)
print("ready", flush=True)
sys.stdin.readline()
os.execv(sys.argv[2], ["claude", "30"])
"""
    master, slave = pty.openpty()
    child = subprocess.Popen(
        [sys.executable, "-c", script, os.ttyname(slave), str(launcher)],
        cwd=worktree, start_new_session=True,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    os.close(slave)
    try:
        assert child.stdout.readline().strip() == "ready"
        identity = process_identity.read(child.pid)
        assert identity.tty != 0
        boot = runs.boot_id()
        assert process_identity.cwd(child.pid) == str(worktree.resolve())
        assert child.pid in process_identity.pids(group=child.pid)
        assert runs.process_alive(child.pid, identity.start_ticks + 1, boot) is False
        assert runs.process_alive(child.pid, identity.start_ticks, "other-boot") is False
        assert not process_identity.signal_darwin(child.pid, identity.start_ticks + 1, signal.SIGTERM)
        assert child.poll() is None

        child.stdin.write("\n")
        child.stdin.flush()
        deadline = time.monotonic() + 3
        while process_identity.read(child.pid).comm != "sleep":
            assert time.monotonic() < deadline
            time.sleep(0.02)

        os.close(master)
        master = None
        assert runs.process_alive(child.pid, identity.start_ticks, boot) is True
        with (
            patch.object(shell_liveness, "REPO_ROOT", tmp_path),
            patch.object(shell_liveness, "DB_PATH", tmp_path / "unused.db"),
            patch.object(shell_liveness, "harness_binaries", return_value={"claude"}),
        ):
            first = shell_liveness.compute()
            holders = shell_liveness.cli_holders("dev1", first)
            assert [(holder["pid"], holder["start_ticks"]) for holder in holders] == [
                (child.pid, identity.start_ticks),
            ]
            stale = [dict(holders[0], start_ticks=identity.start_ticks + 1)]
            with pytest.raises(shell_liveness.HoldersChanged):
                shell_liveness.release("dev1", stale)
            assert child.poll() is None
            with patch("builtins.input", return_value="y"):
                assert run.confirm_live({"shortname": "dev1", "flavor": "dev"}, first)
            assert child.wait(timeout=3) == -signal.SIGTERM
            assert shell_liveness.session_state("dev1", shell_liveness.compute()) is None
    finally:
        if master is not None:
            os.close(master)
        if child.poll() is None:
            child.kill()
            child.wait(timeout=3)
        child.stdin.close()
        child.stdout.close()


@pytest.mark.parametrize(("harness", "argv", "output", "code", "expected"), [
    ("claude", ["auth", "status", "--json"], '{"loggedIn":true}', 0, True),
    ("claude", ["auth", "status", "--json"], '{"loggedIn":false}', 1, False),
    ("claude", ["auth", "status", "--json"], 'keychain unavailable', 1, None),
    ("codex", ["login", "status"], 'Logged in using ChatGPT', 0, True),
    ("codex", ["login", "status"], 'Not logged in', 1, False),
    ("codex", ["login", "status"], 'unknown option', 1, None),
])
def test_login_status_uses_native_cli_without_exposing_account_output(
    harness, argv, output, code, expected, capsys,
):
    with patch.object(harness_cli.subprocess, "run", return_value=subprocess.CompletedProcess(
        argv, code, stdout=output if harness == "claude" else "", stderr=output,
    )) as invoke:
        assert harness_cli.login_status(harness, f"/fixture/{harness}") is expected
    assert invoke.call_args.args[0] == [f"/fixture/{harness}", *argv]
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(("harness", "selector", "effort_args"), [
    ("codex", "gpt-6.2-sol", ["-c", 'model_reasoning_effort="medium"']),
    ("claude", "claude-sonnet-5-5", ["--effort", "medium"]),
])
def test_terminal_model_and_medium_effort_use_exact_native_selectors(harness, selector, effort_args):
    adapter = run.load_adapter(harness)
    model, binding = run.resolve_interactive_model(
        harness=harness, flavor_model="other-model", requested_model=selector, host_admin=False,
    )
    assert model == selector and binding is None
    assert run._headless_effort_args(adapter["headless"], "medium", harness) == effort_args
