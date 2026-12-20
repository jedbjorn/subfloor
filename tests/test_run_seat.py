"""GUI/TUI policy at launch, including nested Admin exemption."""
from __future__ import annotations

import io
import sqlite3
import sys
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / ".super-coder" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import mem
import run
import run_seat
import shell_liveness
from test_mem import build_engine_db


@pytest.mark.parametrize("flavor,headless,expected", [
    ("dev", False, "tui"), ("dev", True, "gui"),
    ("planner", True, "gui"), ("admin", False, None),
    ("admin", True, None),
])
def test_explicit_launch_seat_overrides_inherited_seat(flavor, headless, expected):
    seat = run_seat.select(flavor, headless=headless)
    env = {"SC_SEAT": "tui" if headless else "gui", "SC_HARNESS": "claude"}
    env["SC_JOB_EVIDENCE"] = "/parent/log"
    run_seat.inject(env, seat)
    assert "SC_JOB_EVIDENCE" not in env
    assert env.get("SC_SEAT") == expected
    assert env["SC_HARNESS"] == "claude"
    block = run_seat.boot_block(flavor, seat)
    assert ("## SEAT" in block) == (expected is not None)
    if expected == "tui":
        assert block.startswith("## SEAT — CLI\n")
        assert "native background tools and subagents" in block
        assert "messages wait\n  for your next boot" in block
        assert "Set up your own bounded monitors" in block
    if expected == "gui":
        assert block.startswith("## SEAT — GUI\n")
        assert "Run long work with `sc job start`" in block
        assert "`pending` and exit 75" in block
        assert "sc job status <id>" in block
        assert "Do not schedule in-session timers" in block
        assert 'sc mem title "' in block and "35 chars max" in block
        assert "your own bounded monitors" not in block
        # The report handoff (flag #903): a persistent in-worktree file,
        # checked, linked with a label and an encoded absolute path.
        assert "not `/tmp`" in block
        assert "`shared/` and `<repo root>/shared` are different folders" in block
        assert "`realpath <file>` and `test -f`" in block
        assert "[Open report](/abs/path/shared/Release%20review.html)" in block
        assert "Files for the FnB" not in run_seat.CLI_SEAT


@pytest.mark.parametrize("receipt,expected", [
    ({"applied": True, "title": "Auto chat titles"}, "mem: chat titled 'Auto chat titles'"),
    ({"applied": False, "reason": "already titled", "title": "FnB name"},
     "mem: chat already titled 'FnB name' — left unchanged"),
    ({"applied": False, "reason": "no active chat"}, "mem: no active chat — nothing to title"),
])
def test_mem_title_posts_and_reports_the_outcome(receipt, expected):
    out = io.StringIO()
    args = mem.build_parser().parse_args(["title", "Auto chat titles"])
    with mock.patch.object(mem, "_api", return_value=receipt) as api, redirect_stdout(out):
        assert args.fn(args) == 0
    api.assert_called_once_with(
        "POST", "/_sc/mem/title", {"title": "Auto chat titles"}, idempotent=True)
    assert out.getvalue().splitlines()[0] == expected


def test_admin_render_ignores_even_explicit_gui_seat():
    assert run_seat.boot_block("admin", "gui") == ""


@pytest.mark.parametrize("flavor,seat,shown", [
    ("dev", "gui", True), ("dev", "tui", True),
    ("admin", "gui", False), ("dev", "invalid", False),
])
def test_which_reports_invoking_seat_only_for_nonadmin(flavor, seat, shown):
    out = io.StringIO()
    with mock.patch.object(mem, "_api", return_value={"flavor": flavor}), \
            mock.patch.dict(mem.os.environ, {"SC_SEAT": seat}), redirect_stdout(out):
        assert mem.cmd_which(None) == 0
    assert ("seat       :" in out.getvalue()) == shown


def test_live_seat_requires_instance_shell_and_process_incarnation(tmp_path, monkeypatch):
    monkeypatch.setattr(shell_liveness, "PROC", tmp_path)
    process = tmp_path / "42"
    process.mkdir()
    (process / "environ").write_bytes(b"SECRET=not-projected\0SC_SEAT=gui\0")
    snapshot = {"processes": [{"pid": 42, "start_ticks": 123, "shortname": "dev4"}]}
    with mock.patch.object(shell_liveness, "_start_ticks", return_value=123):
        assert run_seat.live_seat("DEV4", "dev", snapshot=snapshot) == "gui"
        assert run_seat.live_seat("DEV3", "dev", snapshot=snapshot) is None
        assert run_seat.live_seat("DEV4", "admin", snapshot=snapshot) is None
    with mock.patch.object(shell_liveness, "_start_ticks", side_effect=[123, 124]):
        assert run_seat.live_seat("DEV4", "dev", snapshot=snapshot) is None


@pytest.mark.parametrize("mode,flavor,expected", [
    ("enter", "dev", "tui"), ("headless", "dev", "gui"),
    ("browser", "dev", "gui"), ("admin", "admin", None),
])
@pytest.mark.parametrize("render_only", [True, False])
def test_launch_plan_matches_boot(mode, flavor, expected, tmp_path, monkeypatch, render_only):
    database = tmp_path / "engine.db"
    build_engine_db(database)
    with sqlite3.connect(database) as con:
        con.execute("UPDATE shells SET flavor=? WHERE shell_id=1", (flavor,))

    def connect():
        con = sqlite3.connect(database)
        con.row_factory = sqlite3.Row
        return con

    if render_only:
        monkeypatch.setenv("RENDER_ONLY", "1")
    else:
        monkeypatch.delenv("RENDER_ONLY", raising=False)
    scratch_dir = tmp_path / "scratch"
    scratch_dir.mkdir(mode=0o700)
    # This test checks launch environment delivery; storage classification is
    # covered by test_agent_scratch, independent of the actual pytest temp root.
    monkeypatch.setattr(run.agent_scratch, "disk_backed", lambda path: path == scratch_dir.resolve())
    monkeypatch.setenv("TMPDIR", str(scratch_dir))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(run.global_pointer, "reconcile", lambda: None)
    monkeypatch.setattr(run.seed_skills, "sync_engine_skills", lambda con: [])
    monkeypatch.setitem(sys.modules, "analytics", SimpleNamespace(sweep=lambda **k: None))
    monkeypatch.setattr(run.run_seat, "launch_seats", lambda *a, **k: None)
    monkeypatch.setattr(run, "ensure_harness_path", lambda: None)
    monkeypatch.setattr(run, "_shell_path", lambda *a: "fixture-path")
    monkeypatch.setenv("SC_SEAT", "wrong-inherited-seat")
    monkeypatch.setattr(run, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(run, "open_db", connect)
    monkeypatch.setattr(run, "authenticate", lambda *a, **k: {"user_id": 1, "username": "T"})
    monkeypatch.setattr(run, "shell_work_dir", lambda *a: tmp_path)
    monkeypatch.setattr(run, "open_session", lambda *a, **k: ("0001", 1))
    monkeypatch.setattr(run, "main_checkout_note", lambda *a: "fixture")
    monkeypatch.setattr(run, "declared_work_repo_note", lambda *a: None)
    monkeypatch.setattr(run, "collect_dev_tools", lambda *a, **k: {})
    monkeypatch.setattr(run, "_cli_version", lambda *a: "fixture")
    monkeypatch.setattr(run, "resolve_headless_route", lambda **k: SimpleNamespace(model=None, effort=None))
    monkeypatch.setattr(run.ports_mod, "resolve", lambda **k: {})
    monkeypatch.setattr(run.install, "is_source_repo", lambda: False)
    monkeypatch.setattr(run.run_seat, "conversion_status", lambda *a, **k: {"tier": "disarmed", "error": "fixture"})
    plan = run.prepare_launch(shell_id=1, harness="claude",
                              headless_prompt="test" if mode in {"headless", "browser"} else None,
                              conversation_owned=mode == "browser")
    assert plan.env.get("SC_SEAT") == expected
    if not render_only:
        assert [plan.env[key] for key in ("TMPDIR", "TMP", "TEMP")] == [str(scratch_dir.resolve())] * 3
    assert ("## SEAT" in plan.boot_content) == (expected is not None)
    assert (tmp_path / "AGENTS.md").read_text() == plan.boot_content
    if expected is not None:
        # SEAT is the section directly before WAKES.
        assert plan.boot_content.index("## SEAT") < plan.boot_content.index("## WAKES")
        between = plan.boot_content.split("## SEAT", 1)[1].split("## WAKES", 1)[0]
        assert between.count("\n## ") == 0
    if expected == "gui":
        assert "conversion is disarmed" in plan.boot_content
