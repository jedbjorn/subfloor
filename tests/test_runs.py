"""Runs ledger acceptance: real HTTP, processes, outage evidence and broker turns."""

from __future__ import annotations

import dataclasses
import errno
import io
import json
import os
import pty
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ENGINE = Path(__file__).resolve().parents[1] / ".super-coder"
sys.path.insert(0, str(ENGINE / "scripts"))
sys.path.insert(0, str(ENGINE / "api"))

import conversation_compaction
import job
import run_wakes
import runs
import server
import shell_liveness
import sprint_message_delivery as delivery
import sprint_runtime
import test_sprint_work_dispatch as sprint_fixture
import wake_seat
from conversation_launch import ConversationLaunchPreparer
from sprint_message_delivery import SprintMessageStore, SprintWakeDeliveryService
from test_conversation_broker import ConversationBrokerCase, FakeAdapter
from test_job import TOKEN, build_db


def wait_for(fn, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(0.03)
    raise AssertionError("timed out waiting for fixture evidence")


class ApiFixture:
    def start_api(self, *, engine=None):
        self.engine = engine or self.root / "engine"
        self.patches = [
            mock.patch.object(server, "DB_PATH", str(self.db_path)),
            mock.patch.object(server, "ENGINE", self.engine),
            mock.patch.object(job, "SC_API_TOKEN", TOKEN),
        ]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.http_thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True
        )
        self.http_thread.start()
        self.addCleanup(self.stop_api)
        base = f"http://127.0.0.1:{self.httpd.server_port}"
        patch = mock.patch.object(job, "SC_API_BASE", base)
        patch.start()
        self.addCleanup(patch.stop)
        self.env = {**os.environ, "SC_API_TOKEN": TOKEN, "SC_API_BASE": base}
        self.env.pop("SC_SEAT", None)

    def stop_api(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.http_thread.join(2)

    def cli(self, *args, env=None):
        return subprocess.run(
            [sys.executable, str(ENGINE / "scripts/job.py"), *args],
            cwd=self.root,
            env=env or self.env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

    def register(self, **data):
        return job._api(
            "POST",
            "/_sc/runs",
            {
                "registration_key": "test",
                "argv": ["sh", "-c", "exit 0"],
                "cwd": str(self.root),
                "label": "suite",
                **data,
            },
        )

    def terminal(self, row, code=0):
        return job._api(
            "POST",
            f"/_sc/runs/{row['run_id']}/terminal",
            {
                "state": "done" if code == 0 else "failed",
                "exit_code": code,
                "finished_at": "2026-10-04T10:00:00Z",
            },
        )

    def quiet_batch(self):
        """Age pending run results past the batch quiet window (#497)."""
        con = sqlite3.connect(self.db_path)
        try:
            con.execute(
                "UPDATE wake_message SET created_at=datetime(created_at,?) "
                "WHERE delivered_at IS NULL",
                (f"-{delivery.RUN_BATCH_QUIET_SECONDS} seconds",),
            )
            con.commit()
        finally:
            con.close()

    def start_job(self, script, *args):
        result = self.cli("start", *args, "--", "sh", "-c", script)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return job._api("GET", "/_sc/runs")["runs"][0]

    def finished(self, row):
        return wait_for(
            lambda: (
                r
                if (r := job._api("GET", f"/_sc/runs/{row['run_id']}"))["state"]
                in runs.TERMINAL
                else None
            )
        )


class TerminalJobReentryTest(ApiFixture, unittest.TestCase):
    def test_job_finishes_after_exit_and_preserves_terminal_reentry(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        engine = self.root / ".super-coder"
        engine.mkdir()
        for name in ("adapters", "api", "assets", "render", "scripts", "templates"):
            shutil.copytree(ENGINE / name, engine / name,
                            ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy2(ENGINE / "schema.sql", engine / "schema.sql")
        shutil.copy2(ENGINE.parent / "sc", self.root / "sc")
        self.db_path = engine / "shell_db.db"
        build_db(str(self.db_path))
        con = sqlite3.connect(self.db_path)
        self.addCleanup(con.close)
        con.execute("UPDATE shells SET flavor='dev' WHERE shell_id=1")
        con.commit()
        self.start_api(engine=engine)
        (engine / "instance.json").write_text(json.dumps({
            "runtime": "host", "port": self.httpd.server_port,
        }), encoding="utf-8")
        home = self.root / "fixture-home"
        bin_dir = home / "bin"
        bin_dir.mkdir(parents=True)
        harness = bin_dir / "codex"
        harness.write_text("""#!/bin/sh
set -eu
test -t 0
test "$SC_SEAT" = tui
if [ ! -e "$RELEASE_TERMINAL_JOB" ]; then
    exec ./sc job start --timeout 30 --label terminal-reentry -- /bin/sh -c '
        while [ ! -e "$RELEASE_TERMINAL_JOB" ]; do sleep 0.1; done
        printf "terminal-job-ok\\n"
    '
fi
./sc job status "$TERMINAL_JOB_ID"
./sc job tail "$TERMINAL_JOB_ID"
./sc mem message check
""", encoding="utf-8")
        harness.chmod(0o755)
        release = self.root / "release-job"
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("SC_", "CODEX_", "GIT_", "XDG_"))}
        env.update(HOME=str(home), PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                   SC_PYTHON=sys.executable, SC_USER="T", SC_NO_AUTOPRUNE="1",
                   RELEASE_TERMINAL_JOB=str(release))
        for args in (
            ["init", "-q", "-b", "main"],
            ["add", "sc", ".super-coder/schema.sql", ".super-coder/scripts/run.py"],
            ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             "commit", "-qm", "Terminal job fixture"],
        ):
            subprocess.run(["git", *args], cwd=self.root, env=env, check=True)

        def enter():
            master, slave = pty.openpty()
            try:
                result = subprocess.run(
                    ["./sc", "enter", "dev1", "--harness", "codex"],
                    cwd=self.root, env=env, stdin=slave,
                    capture_output=True, text=True, timeout=30,
                )
            finally:
                os.close(slave)
                os.close(master)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout

        self.addCleanup(release.touch)
        self.assertIn("completion goes to your inbox", enter())
        (row,) = job._api("GET", "/_sc/runs")["runs"]
        self.assertEqual(row["state"], "running")
        release.touch()
        row = self.finished(row)
        self.assertEqual((row["state"], row["exit_code"]), ("done", 0))
        self.assertIsNotNone(row["inbox_message_id"])
        self.assertIsNone(SprintWakeDeliveryService(con).claim_next("worker"))
        env["TERMINAL_JOB_ID"] = str(row["run_id"])
        output = enter()
        self.assertIn('"wake_state": "none"', output)
        self.assertIn("terminal-job-ok", output)
        self.assertIn(f"Run {row['run_id']} (job: terminal-reentry) done; exit=0", output)


class RunLedgerTest(ApiFixture, unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / "test.db"
        build_db(str(self.db_path))
        self.con = sqlite3.connect(self.db_path)
        self.con.row_factory = sqlite3.Row
        self.addCleanup(self.con.close)
        self.con.execute(
            "INSERT INTO shells(shell_id,display_name,shortname,system_prompt,user_id,api_key) "
            "VALUES(2,'Other','other','x',1,'other-token')"
        )
        self.con.commit()
        self.store = runs.RunStore(self.con, self.root / "engine")
        self.start_api()

    def _devkit(self, key, **data):
        return self.store.register(
            1,
            {
                "registration_key": key,
                "kind": "devkit",
                "argv": ["./sc", "test"],
                "cwd": str(self.root),
                "label": "devkit-test",
                **data,
            },
        )

    def _done(self, row):
        return self.store.terminal(
            row["run_id"],
            1,
            {"state": "done", "exit_code": 0, "finished_at": "2026-10-06T10:00:00Z"},
        )

    def test_parallel_devkit_outcomes_deliver_as_one_turn(self):
        first, second = self._devkit("first"), self._devkit("second")
        now = datetime.now(timezone.utc)
        clock = [now]
        service = SprintWakeDeliveryService(self.con, now=lambda: clock[0])
        first = self._done(first)
        self.assertIsNone(service.claim_next("worker"))
        second = self._done(second)
        self.assertEqual(first["wake_id"], second["wake_id"])
        # The batch waits out its quiet window after the latest result.
        clock[0] = now + timedelta(seconds=delivery.RUN_BATCH_QUIET_SECONDS + 1)
        prompts = []
        with mock.patch.object(service, "_resolve_conversation", return_value="chat"):
            outcome = service.deliver_once(
                "worker", lambda _c, prompt, key: prompts.append(prompt) or key
            )
        self.assertEqual(outcome.state, "delivered")
        (prompt,) = prompts
        for row in (first, second):
            self.assertIn(f"wake_message #{row['message_id']} ", prompt)

    def test_outcome_wake_waits_only_for_background_devkit_siblings(self):
        # A long job (a server) and a foreground hook never hold a dev-kit
        # result beyond its quiet window.
        self.register(registration_key="server")
        self._devkit("foreground", foreground=True)
        self._done(self._devkit("quick"))
        now = datetime.now(timezone.utc)
        later = now + timedelta(seconds=delivery.RUN_BATCH_QUIET_SECONDS + 1)
        released = SprintWakeDeliveryService(self.con, now=lambda: later)
        self.assertIsNotNone(released.claim_next("worker"))

    def test_hung_sibling_releases_outcome_after_hold_window(self):
        self._devkit("hung")
        self._done(self._devkit("quick"))
        now = datetime.now(timezone.utc)
        held = SprintWakeDeliveryService(self.con, now=lambda: now)
        self.assertIsNone(held.claim_next("worker"))
        later = now + timedelta(seconds=delivery.RUN_BATCH_CAP_SECONDS + 1)
        released = SprintWakeDeliveryService(self.con, now=lambda: later)
        self.assertIsNotNone(released.claim_next("worker"))

    def test_non_run_message_releases_held_wake_as_its_own_turn(self):
        self._devkit("slow")
        row = self._done(self._devkit("quick"))
        note = SprintMessageStore(self.con).send_to_shell(
            1,
            message_kind="notification",
            body="PR checks passed",
            idempotency_key="pr-green",
            declared_type="re-enter",
        )
        self.assertEqual(row["wake_id"], note.wake_id)
        lease = SprintWakeDeliveryService(self.con).claim_next("worker")
        self.assertEqual(
            lease.turn_message_ids, ((row["message_id"],), (note.message_id,))
        )

    def test_legacy_ids_remain_unambiguous_without_retroactive_wakes(self):
        legacy = self.engine / "run" / "jobs" / "18"
        legacy.mkdir(parents=True)
        job.write_meta(
            legacy, {"job_id": "18", "exit_code": 0, "finished_at": job._now()}
        )
        row = self.register()
        self.assertGreater(row["run_id"], 18)
        with mock.patch.object(job, "JOBS", legacy.parent):
            self.assertEqual(job.cmd_status(type("Args", (), {"id": "18"})()), 0)
        self.assertEqual(
            self.con.execute("SELECT count(*) FROM wake_message").fetchone()[0], 0
        )

    def test_oversized_spawn_error_submits_bounded_terminal_payload(self):
        result = self.cli("start", "--label", "long-argv", "--", "x" * 5000)
        self.assertEqual(result.returncode, 0, result.stderr)
        row = self.finished(job._api("GET", "/_sc/runs")["runs"][0])
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["exit_code"], 127)
        self.assertLess(len(row["terminal_json"].encode()), 4096)
        self.assertIsNotNone(row["message_id"])
        meta = job.read_meta(Path(row["evidence_path"]).parent)
        self.assertGreater(len(meta["spawn_error"]), 4096)
        meta["spawn_error"] = "😀" * 5000
        self.assertLess(len(json.dumps(runs.terminal_payload(meta)).encode()), 4096)

    def test_local_reads_during_api_outage_for_ledger_and_decimal_legacy(self):
        row = self.register()
        directory = Path(row["evidence_path"]).parent
        legacy = self.engine / "run" / "jobs" / "42"
        for path in (directory, legacy):
            path.mkdir(parents=True)
            (path / "log").write_text("persisted command output\n")
            job.write_meta(
                path,
                {
                    "job_id": path.name,
                    "run_id": row["run_id"] if path == directory else None,
                    "cmd": ["echo", "proof"],
                    "exit_code": 19,
                    "finished_at": job._now(),
                    "log": str(path / "log"),
                    "submission_error": "URLError: submission unavailable",
                    "submission_attempted_at": "2026-10-05T10:00:00Z",
                    "submission_attempt": 2,
                },
            )
        self.stop_api()  # exercise the actual refused connection, not a mock
        with (
            mock.patch.object(job, "RUNS", directory.parent),
            mock.patch.object(job, "JOBS", legacy.parent),
        ):
            for path in (directory, legacy):
                args = SimpleNamespace(id=path.name, n=10, for_seconds=1)
                for command in (job.cmd_status, job.cmd_tail, job.cmd_wait):
                    with self.subTest(path=path.name, command=command.__name__):
                        out, err = io.StringIO(), io.StringIO()
                        with redirect_stdout(out), redirect_stderr(err):
                            self.assertEqual(command(args), 0)
                        self.assertIn("API unreachable", err.getvalue())
                        self.assertIn("unauthoritative", err.getvalue())
                        if command == job.cmd_status:
                            self.assertIn("exit_code: 19", out.getvalue())
                            self.assertIn("submission_error: URLError", out.getvalue())
                            self.assertIn("2026-10-05T10:00:00Z", out.getvalue())
                        if command == job.cmd_tail:
                            self.assertIn("persisted command output", out.getvalue())
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                self.assertEqual(job.cmd_list(SimpleNamespace(all=True)), 0)
            self.assertEqual(
                out.getvalue().count("local evidence (unauthoritative)"), 2
            )
            self.assertIn("submission_attempted_at", out.getvalue())
            with self.assertRaisesRegex(SystemExit, "cancellation requires the API"):
                job.cmd_kill(SimpleNamespace(id=directory.name))

    def test_forbidden_api_read_never_falls_back_to_local_evidence(self):
        row = self.register()
        with (
            mock.patch.object(job, "SC_API_TOKEN", "other-token"),
            mock.patch.object(job, "job_dir") as local,
        ):
            with self.assertRaisesRegex(SystemExit, "HTTP 403"):
                job.cmd_status(SimpleNamespace(id=str(row["run_id"])))
            local.assert_not_called()

    def test_registration_concurrent_retry_and_label_never_path(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            rows = list(
                pool.map(
                    lambda n: self.register(
                        registration_key=str(n), label="../../elsewhere"
                    ),
                    range(12),
                )
            )
        self.assertEqual(len({r["run_id"] for r in rows}), 12)
        self.assertTrue(
            all(Path(r["evidence_path"]).parent.name == str(r["run_id"]) for r in rows)
        )
        self.assertEqual(
            self.register(registration_key="0", label="../../elsewhere")["run_id"],
            rows[0]["run_id"],
        )
        with self.assertRaises(urllib.error.HTTPError):
            self.register(registration_key="0", argv=["different"])

    def test_atomic_terminal_and_duplicate_conflict(self):
        row = self.register()
        payload = {
            "state": "done",
            "exit_code": 0,
            "finished_at": "2026-10-04T10:00:00Z",
        }
        with (
            mock.patch.object(
                SprintMessageStore,
                "send_to_shell_in_transaction",
                side_effect=RuntimeError("fault"),
            ),
            self.assertRaises(RuntimeError),
        ):
            self.store.terminal(row["run_id"], 1, payload)
        self.assertEqual(self.store.get(row["run_id"])["state"], "registered")
        self.assertEqual(
            self.con.execute("SELECT count(*) FROM shell_messages").fetchone()[0], 0
        )
        first = self.terminal(row)
        second = self.terminal(row)
        self.assertEqual(first["wake_id"], second["wake_id"])
        self.assertEqual(first["message_id"], second["message_id"])
        self.assertEqual(
            self.con.execute("SELECT count(*) FROM wake_message").fetchone()[0], 1
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.terminal(row, code=9)
        self.assertEqual(caught.exception.code, 409)
        self.assertEqual(self.store.get(row["run_id"])["exit_code"], 0)

    def test_owner_and_auth_containment(self):
        row = self.register()
        with mock.patch.object(job, "SC_API_TOKEN", "other-token"):
            self.assertEqual(job._api("GET", "/_sc/runs")["runs"], [])
            for method, suffix in [
                ("GET", ""),
                ("GET", "/tail"),
                ("POST", "/kill"),
                ("POST", "/terminal"),
            ]:
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    job._api(
                        method,
                        f"/_sc/runs/{row['run_id']}{suffix}",
                        {} if method == "POST" else None,
                    )
                self.assertEqual(caught.exception.code, 403)
        marker = self.root / "unauth-launched"
        result = self.cli(
            "start", "--", "touch", str(marker), env={**self.env, "SC_API_TOKEN": ""}
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(marker.exists())
        result = self.cli("start", "--timeout", "0", "--", "touch", str(marker))
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(marker.exists())

    def test_real_success_failure_spawn_timeout_and_kill(self):
        for script, code in [("echo exact-output; exit 0", 0), ("exit 23", 23)]:
            row = self.finished(self.start_job(script))
            self.assertEqual(row["exit_code"], code)
            self.assertEqual(row["state"], "done" if code == 0 else "failed")
            self.assertIsNotNone(row["message_id"])
        result = self.cli("start", "--", "/no/such/command")
        self.assertEqual(result.returncode, 0, result.stderr)
        row = self.finished(job._api("GET", "/_sc/runs")["runs"][0])
        self.assertEqual((row["state"], row["exit_code"]), ("failed", 127))
        row = self.finished(self.start_job("sleep 60", "--timeout", "1"))
        self.assertEqual(row["state"], "timeout")
        row = self.start_job("sleep 60")
        self.assertEqual(self.cli("kill", str(row["run_id"])).returncode, 0)
        self.assertEqual(self.finished(row)["state"], "killed")

    def test_job_client_and_supervisor_do_not_resolve_private_database(self):
        guard = self.root / "restricted-client"
        guard.mkdir()
        activations = guard / "active-pids"
        denied = guard / "denied"
        # Enforce the managed Developer boundary in each fresh interpreter,
        # including the detached supervisor. The API server keeps its own
        # database authority in this test process.
        (guard / "sitecustomize.py").write_text(
            "import os\nfrom pathlib import Path\nimport instance_state\n"
            f"with open({str(activations)!r}, 'a') as f: f.write(str(os.getpid()) + '\\n')\n"
            "def deny_private_resolution(*args, **kwargs):\n"
            f"    Path({str(denied)!r}).touch()\n"
            "    raise PermissionError(13, 'private owner metadata denied')\n"
            "instance_state.active_database_path = deny_private_resolution\n"
        )
        env = {
            **self.env,
            "PYTHONPATH": os.pathsep.join((str(guard), str(ENGINE / "scripts"))),
        }
        result = self.cli(
            "start",
            "--label",
            "restricted-client",
            "--",
            "sh",
            "-c",
            "echo restricted-job-completed; exit 17",
            env=env,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        row = self.finished(job._api("GET", "/_sc/runs")["runs"][0])
        self.assertEqual((row["state"], row["exit_code"]), ("failed", 17))
        self.assertIsNotNone(row["message_id"])
        self.assertIsNotNone(row["wake_id"])
        for action in ("status", "tail"):
            result = self.cli(action, str(row["run_id"]), env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("restricted-job-completed", result.stdout)
        self.assertGreaterEqual(len(set(activations.read_text().splitlines())), 4)
        self.assertFalse(denied.exists())

    def test_killed_launcher_does_not_kill_supervisor(self):
        launcher = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import subprocess,time,sys; subprocess.run(sys.argv[1:],check=True); time.sleep(60)",
                sys.executable,
                str(ENGINE / "scripts/job.py"),
                "start",
                "--",
                "sh",
                "-c",
                "sleep 1; echo survived; exit 17",
            ],
            cwd=self.root,
            env=self.env,
            stdout=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            row = wait_for(
                lambda: next(iter(job._api("GET", "/_sc/runs")["runs"]), None)
            )
            wait_for(lambda: self.store.get(row["run_id"])["pid"])
            os.killpg(launcher.pid, signal.SIGKILL)
            launcher.wait(3)
            row = self.finished(row)
            self.assertEqual(row["exit_code"], 17)
            self.assertEqual(Path(row["evidence_path"]).read_text().strip(), "survived")
        finally:
            if launcher.poll() is None:
                launcher.kill()
                launcher.wait(3)

    def assert_lost_note(self, row, expected):
        lost = self.store.get(row["run_id"])
        self.assertEqual(lost["state"], "lost")
        self.assertIsNone(lost["exit_code"])
        note = json.loads(lost["terminal_json"])["spawn_error"]
        self.assertIn(expected, note)
        for table, key in (("shell_messages", "inbox_message_id"), ("wake_message", "message_id")):
            body = self.con.execute(
                f"SELECT body FROM {table} WHERE message_id=?", (lost[key],)
            ).fetchone()[0]
            self.assertIn(f"When the run was marked lost: {note}", body)
        return note

    def test_supervisor_loss_stops_command_group_before_delayed_write(self):
        for kind in ("job", "devkit"):
            with self.subTest(kind=kind):
                row = self.start_job(
                    f"echo started >> starts; (sleep 1.5; touch {kind}-late) & echo $! > {kind}-pid; wait",
                    "--kind", kind, "--timeout", "1",
                )
                rid = row["run_id"]
                wait_for(lambda: self.store.get(rid)["start_ticks"])
                row = self.store.get(rid)
                child = int(wait_for(lambda: (self.root / f"{kind}-pid").read_text().strip()))
                ticks = job._start_ticks(child)
                self.assertIsNotNone(ticks)
                os.kill(row["supervisor_pid"], signal.SIGKILL)
                wait_for(lambda: runs.process_alive(
                    row["supervisor_pid"], row["supervisor_start_ticks"], row["boot_id"]
                ) is False)
                try:
                    self.store.reconcile()
                    self.store.reconcile()
                    time.sleep(1.6)
                    self.assertFalse((self.root / f"{kind}-late").exists())
                    for pid, start in ((row["pid"], row["start_ticks"]), (child, ticks)):
                        self.assertFalse(runs.process_alive(pid, start, row["boot_id"]))
                    self.assert_lost_note(row, "command group")
                finally:
                    if runs.process_alive(row["pid"], row["start_ticks"], row["boot_id"]):
                        os.killpg(row["pid"], signal.SIGKILL)
        self.assertEqual((self.root / "starts").read_text().splitlines(), ["started"] * 2)
        self.assertEqual(self.con.execute("SELECT count(*) FROM wake_message").fetchone()[0], 2)

    def test_orphan_command_needs_ledger_identity_and_run_ownership(self):
        for case in ("unrelated", "recycled", "missing", "metadata"):
            with self.subTest(case=case):
                row = self.register(registration_key=case)
                env = {} if case == "unrelated" else {"SC_JOB_EVIDENCE": row["evidence_path"]}
                other = subprocess.Popen(["sleep", "60"], cwd=self.root, env=env, start_new_session=True)
                self.addCleanup(other.wait)
                self.addCleanup(other.kill)
                identity = dict(pid=other.pid, start_ticks=job._start_ticks(other.pid))
                supervisor = dict(supervisor_pid=os.getpid(), supervisor_start_ticks=1,
                                  boot_id=runs.boot_id())
                if case == "recycled":
                    identity["start_ticks"] += 1
                checked = {} if case in ("metadata", "missing") else identity
                self.store.running(row["run_id"], 1, {**supervisor, **checked})
                if case == "metadata":
                    directory = Path(row["evidence_path"]).parent
                    directory.mkdir(parents=True)
                    job.write_meta(directory, dict(run_id=row["run_id"], **identity, **supervisor))
                    with mock.patch.object(runs, "process_alive", return_value=True):
                        self.store.reconcile()
                    self.assertIsNone(self.store.get(row["run_id"])["pid"])
                self.store.reconcile()
                self.assertIsNone(other.poll())
                self.assert_lost_note(row, "may still be running")

    def orphan_command(self, *argv, key="test"):
        row = self.register(registration_key=key)
        child = subprocess.Popen(argv, cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 start_new_session=True,
                                 env={"SC_JOB_EVIDENCE": row["evidence_path"]})
        self.addCleanup(child.stdin.close)
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.store.running(row["run_id"], 1, dict(
            pid=child.pid, start_ticks=job._start_ticks(child.pid), boot_id=runs.boot_id(),
            supervisor_pid=os.getpid(), supervisor_start_ticks=1))
        return row, child

    def individual_pidfds_only(self):
        real_send = signal.pidfd_send_signal

        def individual_only(fd, sig, siginfo=None, flags=0):
            if flags:
                self.assertEqual(flags, runs._PIDFD_SIGNAL_PROCESS_GROUP)
                raise OSError(errno.EINVAL, "group signal unsupported")
            return real_send(fd, sig, siginfo, flags)

        return mock.patch.object(signal, "pidfd_send_signal", side_effect=individual_only)

    def assert_individual_warning(self, note):
        self.assertIn("individually", note)
        self.assertIn("Children may have started", note)
        self.assertIn("The command or its children may still be running", note)
        self.assertNotIn("sent a stop signal to command group", note)

    @unittest.skipUnless(hasattr(os, "pidfd_open"), "Linux pidfds")
    def test_native_group_signal_keeps_group_outcome(self):
        row, leader = self.orphan_command("sleep", "60")
        # Simulate native success even on hosts without the group flag.
        with mock.patch.object(signal, "pidfd_send_signal") as send:
            self.store.reconcile()
            send.assert_called_once_with(mock.ANY, signal.SIGKILL, None, runs._PIDFD_SIGNAL_PROCESS_GROUP)
        note = self.assert_lost_note(row, f"sent a stop signal to command group {leader.pid}")
        self.assertNotIn("may still be running", note)

    @unittest.skipUnless(hasattr(os, "pidfd_open"), "Linux pidfds")
    def test_unsupported_group_flag_stops_only_owned_command_and_children(self):
        row, leader = self.orphan_command(
            "sh", "-c", "trap '' TERM; (sleep 1; touch late) & echo $!; wait")
        member = int(leader.stdout.readline())
        ticks = job._start_ticks(member)
        self.assertIsNotNone(ticks)
        other = subprocess.Popen(["sleep", "60"], cwd=self.root, start_new_session=True)
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        with self.individual_pidfds_only() as send, \
                mock.patch.object(os, "kill") as numeric, mock.patch.object(os, "killpg") as group:
            self.store.reconcile()
            numeric.assert_not_called()
            group.assert_not_called()
            self.assertEqual(send.call_args_list[0].args[3], runs._PIDFD_SIGNAL_PROCESS_GROUP)
        time.sleep(1.1)
        self.assertFalse((self.root / "late").exists())
        self.assertIsNotNone(leader.poll())
        self.assertIs(runs.process_alive(member, ticks, runs.boot_id()), False)
        self.assertIsNone(other.poll())
        self.assert_individual_warning(self.assert_lost_note(row, "verified members"))

    @unittest.skipUnless(hasattr(os, "pidfd_open"), "Linux pidfds")
    def test_child_started_after_group_scan_still_requires_a_lost_warning(self):
        row, leader = self.orphan_command("sh", "-c", "read go; sleep 30 & echo $!; wait")
        scan = shell_liveness._group_members
        child_fd = None

        def scan_then_spawn(fd, pid, known):
            nonlocal child_fd
            members = scan(fd, pid, known)
            if child_fd is None:
                # The first snapshot is complete. Start exactly one child
                # before the engine signals the still-pinned leader.
                leader.stdin.write(b"go\n")
                leader.stdin.flush()
                late = int(leader.stdout.readline())
                child_fd = os.pidfd_open(late)
                self.addCleanup(os.close, child_fd)
                self.addCleanup(shell_liveness._send, child_fd, signal.SIGKILL)
                self.assertEqual(os.getpgid(late), leader.pid)
            return members

        with self.individual_pidfds_only(), \
                mock.patch.object(shell_liveness, "_group_members", side_effect=scan_then_spawn):
            self.store.reconcile()
        self.assertIsNotNone(child_fd)
        self.assert_individual_warning(self.assert_lost_note(row, "verified members"))
        self.assertEqual(leader.wait(timeout=3), -signal.SIGKILL)
        self.assertEqual(shell_liveness._wait_exit([child_fd], 3), [])
        self.store.reconcile()
        self.assertEqual(self.con.execute("SELECT count(*) FROM wake_message").fetchone()[0], 1)

    @unittest.skipUnless(hasattr(os, "pidfd_open"), "Linux pidfds")
    def test_blocked_command_keeps_individual_warning_after_leader_exits(self):
        row, child = self.orphan_command("sleep", "60")
        self.con.execute("UPDATE runs SET wake_state='blocked', last_error='reconciliation blocked' "
                         "WHERE run_id=?", (row["run_id"],))
        self.con.commit()
        with self.individual_pidfds_only():
            self.store.reconcile()
        child.wait(timeout=3)
        error = self.store.get(row["run_id"])["last_error"]
        self.assert_individual_warning(error)
        self.store.reconcile()
        after = self.store.get(row["run_id"])
        self.assertEqual((after["wake_state"], after["last_error"]), ("blocked", error))

    @unittest.skipUnless(hasattr(os, "pidfd_open"), "Linux pidfds")
    def test_unavailable_group_signal_reports_uncertainty_without_numeric_fallback(self):
        for errors in ([OSError(errno.EIO, "failed")],
                       [OSError(errno.EINVAL, "group signal unsupported"), PermissionError()]):
            with self.subTest(errors=errors):
                row, child = self.orphan_command("sleep", "60", key=str(errors[0].errno))
                with mock.patch.object(signal, "pidfd_send_signal", side_effect=errors) as send, \
                        mock.patch.object(os, "kill") as numeric, mock.patch.object(os, "killpg") as group:
                    self.store.reconcile()
                    self.assertEqual(send.call_count, len(errors))
                    numeric.assert_not_called()
                    group.assert_not_called()
                self.assertIsNone(child.poll())
                self.assert_lost_note(row, "may still be running")

    def test_blocked_command_retains_stop_note_on_later_pulses(self):
        row, child = self.orphan_command("sleep", "60")
        self.con.execute("UPDATE runs SET wake_state='blocked', last_error='reconciliation blocked' "
                         "WHERE run_id=?", (row["run_id"],))
        self.con.commit()
        self.store.reconcile()
        child.wait(timeout=3)
        stopped = self.store.get(row["run_id"])["last_error"]
        self.assertIn(f"command group {child.pid}", stopped)
        self.store.reconcile()
        self.assertEqual(self.store.get(row["run_id"])["last_error"], stopped)

    def test_no_supervisor_check_in_does_not_imply_a_command_is_running(self):
        row = self.register()
        self.con.execute("UPDATE runs SET created_at=datetime('now','-60 seconds') WHERE run_id=?",
                         (row["run_id"],))
        self.con.commit()
        self.store.reconcile()
        self.assert_lost_note(row, "no supervisor check-in")
        note = json.loads(self.store.get(row["run_id"])["terminal_json"])["spawn_error"]
        self.assertNotIn("may still be running", note)

    def test_terminal_write_during_liveness_check_wins_over_orphan_stop(self):
        row = self.register()
        path = Path(row["evidence_path"]).parent
        path.mkdir(parents=True)
        self.store.running(row["run_id"], 1, dict(
            supervisor_pid=os.getpid(), supervisor_start_ticks=1, boot_id=runs.boot_id()))

        def finish(*_):
            job.write_meta(path, dict(run_id=row["run_id"], finished_at=job._now(), exit_code=9))
            return False

        with mock.patch.object(runs, "process_alive", side_effect=finish), \
                mock.patch.object(self.store, "_stop_orphan") as stop:
            self.store.reconcile()
            stop.assert_not_called()
        self.assertEqual(self.store.get(row["run_id"])["exit_code"], 9)

    def test_terminal_gap_reconciles_without_token(self):
        row = self.register(registration_key="terminal-gap")
        path = Path(row["evidence_path"]).parent
        path.mkdir(parents=True)
        job.write_meta(
            path,
            {
                "run_id": row["run_id"],
                "finished_at": "2026-10-04T10:00:00Z",
                "exit_code": 7,
            },
        )
        self.store.reconcile()
        self.store.reconcile()
        self.assertEqual(self.store.get(row["run_id"])["exit_code"], 7)
        self.assertEqual(
            self.con.execute("SELECT count(*) FROM wake_message").fetchone()[0], 1
        )

    def test_recycled_pid_boot_and_deleted_owner(self):
        row = self.register()
        data = {
            "pid": os.getpid(),
            "start_ticks": job._start_ticks(os.getpid()) + 1,
            "supervisor_pid": os.getpid(),
            "supervisor_start_ticks": job._start_ticks(os.getpid()),
            "boot_id": runs.boot_id(),
            "started_at": job._now(),
        }
        self.store.running(row["run_id"], 1, data)
        with mock.patch.object(os, "killpg") as kill:
            with self.assertRaises(ValueError):
                self.store.kill(row["run_id"], 1)
            kill.assert_not_called()
        with self.assertRaisesRegex(ValueError, "conflicting run incarnation"):
            self.store.running(row["run_id"], 1, {**data, "boot_id": "different-boot"})
        with mock.patch.object(runs, "boot_id", return_value="new-boot"):
            self.con.execute("UPDATE shells SET is_deleted=1 WHERE shell_id=1")
            self.con.commit()
            self.store.reconcile()
        lost = self.store.get(row["run_id"])
        self.assertEqual((lost["state"], lost["wake_state"]), ("lost", "blocked"))
        self.assertIn("owner unavailable", lost["last_error"])

    def test_recovered_terminal_job_retains_its_inbox_delivery_choice(self):
        row = self.register(inbox_only=True)
        self.assertEqual(self.register(inbox_only=True)["run_id"], row["run_id"])
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.register(inbox_only=False)
        self.assertEqual(error.exception.code, 400)
        self.assertIn("registration key reused with different input", job._refused(error.exception))
        path = Path(row["evidence_path"]).parent
        path.mkdir(parents=True)
        job.write_meta(path, {
            "run_id": row["run_id"], "finished_at": "2026-10-04T10:00:00Z", "exit_code": 7,
        })
        self.store.reconcile()
        self.store.reconcile()
        result = self.store.get(row["run_id"])
        self.assertEqual((result["state"], result["exit_code"]), ("failed", 7))
        self.assertEqual((result["wake_state"], result["message_id"]), ("none", None))
        (message,) = self.con.execute("SELECT * FROM shell_messages").fetchall()
        self.assertEqual(message["message_id"], result["inbox_message_id"])
        self.assertIn("failed; exit=7", message["body"])

    def test_populated_run_and_wake_survive_snapshot_rebuild(self):
        import snapshot

        row = self.terminal(self.register())
        content = snapshot.serialize_instance(self.con)
        rebuilt = self.root / "rebuilt.db"
        build_db(str(rebuilt))
        con = sqlite3.connect(rebuilt)
        try:
            con.executescript(content)
            restored = runs.RunStore(con, self.engine).get(row["run_id"])
            self.assertEqual(restored, row)
            self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])
        finally:
            con.close()

    def test_migration_repeat_preserves_terminal_wake_and_references(self):
        row = self.terminal(self.register())
        migration = (ENGINE / "migrations/0275_runs_ledger.sql").read_text()
        self.con.executescript(migration)
        self.con.executescript(migration)
        self.assertEqual(self.store.get(row["run_id"]), row)
        self.assertEqual(self.con.execute("PRAGMA foreign_key_check").fetchall(), [])
        with self.assertRaises(sqlite3.IntegrityError):
            self.con.execute(
                "UPDATE runs SET owner_shell_id=2 WHERE run_id=?", (row["run_id"],)
            )
        self.con.rollback()


class RunContinuationTest(ApiFixture, ConversationBrokerCase):
    def setUp(self):
        super().setUp()
        con = self.connect()
        con.execute("UPDATE shells SET api_key=? WHERE shell_id=1", (TOKEN,))
        con.commit()
        con.close()
        self.start_api()

    def _adapter(self, *, start_job=False):
        case = self

        class TranscriptAdapter(FakeAdapter):
            def start(self, context, message):
                if start_job:
                    case.start_job("sleep .3; echo continued; exit 19")
                return self._turn(super().start(context, message), message)

            def resume(self, session_ref, context, message):
                return self._turn(
                    super().resume(session_ref, context, message), message
                )

            def _turn(self, turn, message):
                path = case.root / f"{turn.run_ref}.jsonl"
                path.write_text(
                    json.dumps({"type": "user", "message": {"content": message}}) + "\n"
                )
                return dataclasses.replace(
                    turn,
                    metadata={"transcript_path": str(path), "transcript_offset": 0},
                )

        return TranscriptAdapter()

    def test_codex_server_transcript_proves_consumption_without_a_local_path(self):
        self._codex_consumption(non_run=False)

    def test_codex_non_run_receipt_settles_without_a_local_transcript(self):
        self._codex_consumption(non_run=True)

    def _codex_consumption(self, *, non_run):
        self.add_conversation(state="idle")
        con = self.connect()
        self.addCleanup(con.close)
        if non_run:
            receipt = SprintMessageStore(con).send_to_shell(
                1,
                message_kind="notification",
                body="PR checks passed",
                idempotency_key="non-run-codex",
                declared_type="re-enter",
            )
            mid = receipt.message_id
        else:
            row = self.terminal(self.register())
            mid = row["message_id"]
        from conversation_adapters.base import SessionInspection

        class ServerTranscript(FakeAdapter):
            def start(self, context, message):
                self.prompt = message
                turn = super().start(context, message)
                self.turn_id = turn.run_ref
                return turn

            def inspect(self, session_ref, context):
                return SessionInspection(
                    session_ref,
                    True,
                    "completed",
                    context.worktree,
                    {
                        "turns": [
                            {
                                "id": self.turn_id,
                                "items": [
                                    {
                                        "type": "userMessage",
                                        "content": [
                                            {"type": "inputText", "text": self.prompt}
                                        ],
                                    }
                                ],
                            }
                        ]
                    },
                )

        adapter = ServerTranscript()
        broker = self.start_broker(lambda _: adapter)
        runtime = sprint_runtime.SprintRuntimeService(self.db_path)
        runtime.pulse_once()
        broker.notify()
        wait_for(
            lambda: (
                (
                    receipt := con.execute(
                        "SELECT settled_at FROM engine_wake_receipts WHERE message_id=?",
                        (mid,),
                    ).fetchone()
                )
                and receipt[0]
            )
        )
        if not non_run:
            self.assertEqual(
                job.ledger_run(str(row["run_id"]))["wake_state"], "consumed"
            )
        self.assertTrue(broker.wait_idle(3))
        with mock.patch.object(run_wakes, "_contains_prompt") as read:
            run_wakes.reconcile(con)
            read.assert_not_called()

    def test_kimi_main_wire_prompt_proves_consumption(self):
        self._kimi_consumption(compacted=False)

    def test_kimi_compacted_prompt_with_reground_line_proves_consumption(self):
        self._kimi_consumption(compacted=True)

    def _kimi_consumption(self, *, compacted):
        self.add_conversation(state="idle", harness="kimi")
        con = self.connect()
        self.addCleanup(con.close)
        row = self.terminal(self.register())

        class WireTranscript(FakeAdapter):
            def start(self, context, message):
                if compacted:
                    message = conversation_compaction.with_reground(message)
                self.prompt = message
                return super().start(context, message)

            def turn_prompt(self, turn):
                return self.prompt

        adapter = WireTranscript(harness="kimi")
        broker = self.start_broker(lambda _: adapter)
        runtime = sprint_runtime.SprintRuntimeService(self.db_path)
        runtime.pulse_once()
        broker.notify()
        wait_for(lambda: job.ledger_run(str(row["run_id"]))["wake_state"] == "consumed")
        self.assertTrue(broker.wait_idle(3))
        run_wakes.reconcile(con)
        self.assertEqual(job.ledger_run(str(row["run_id"]))["wake_state"], "consumed")

    def test_kimi_turn_without_the_wake_prompt_stays_unproven(self):
        self.add_conversation(state="idle", harness="kimi")
        con = self.connect()
        self.addCleanup(con.close)
        row = self.terminal(self.register())

        class OtherPrompt(FakeAdapter):
            def turn_prompt(self, turn):
                return "an unrelated operator message"

        broker = self.start_broker(lambda _: OtherPrompt(harness="kimi"))
        runtime = sprint_runtime.SprintRuntimeService(self.db_path)
        runtime.pulse_once()
        mid = con.execute(
            "SELECT conversation_message_id FROM engine_wake_receipts WHERE message_id=?",
            (row["message_id"],),
        ).fetchone()[0]
        broker.notify()
        wait_for(lambda: self._message_state(mid) == "completed")
        run_wakes.reconcile(con)
        self.assertEqual(job.ledger_run(str(row["run_id"]))["wake_state"], "blocked")

    def test_non_run_receipt_settles_and_is_never_read_again(self):
        self.add_conversation(state="idle")
        con = self.connect()
        self.addCleanup(con.close)
        receipt = SprintMessageStore(con).send_to_shell(
            1,
            message_kind="notification",
            body="PR checks passed",
            idempotency_key="non-run-pr-wake",
            declared_type="re-enter",
        )
        broker = self.start_broker(lambda _: self._adapter())
        runtime = sprint_runtime.SprintRuntimeService(self.db_path)
        runtime.pulse_once()
        mid = con.execute(
            "SELECT conversation_message_id FROM engine_wake_receipts WHERE message_id=?",
            (receipt.message_id,),
        ).fetchone()[0]
        broker.notify()
        wait_for(lambda: self._message_state(mid) == "completed")
        run_wakes.reconcile(con)
        self.assertIsNotNone(
            con.execute(
                "SELECT settled_at FROM engine_wake_receipts WHERE message_id=?",
                (receipt.message_id,),
            ).fetchone()[0]
        )
        with mock.patch.object(run_wakes, "_contains_prompt") as read:
            for _ in range(5):
                run_wakes.reconcile(con)
            read.assert_not_called()
        self.assertEqual(con.execute("SELECT count(*) FROM runs").fetchone()[0], 0)

    def test_cancelled_before_dispatch_receipt_settles_without_a_run(self):
        self.add_conversation(state="idle")
        con = self.connect()
        self.addCleanup(con.close)
        SprintMessageStore(con).send_to_shell(
            1,
            message_kind="notification",
            body="cancelled wake",
            idempotency_key="cancelled-before-dispatch",
            declared_type="re-enter",
        )
        sprint_runtime.SprintRuntimeService(self.db_path).pulse_once()
        mid = con.execute(
            "SELECT conversation_message_id FROM engine_wake_receipts"
        ).fetchone()[0]
        con.execute(
            "UPDATE conversation_messages SET state='cancelled',completed_at=datetime('now') WHERE message_id=?",
            (mid,),
        )
        con.commit()
        run_wakes.reconcile(con)
        receipt = con.execute(
            "SELECT settled_at,blocked_reason FROM engine_wake_receipts"
        ).fetchone()
        self.assertIsNotNone(receipt["settled_at"])
        self.assertIn("without transcript", receipt["blocked_reason"])
        self.assertEqual(
            con.execute("SELECT count(*) FROM conversation_runs").fetchone()[0], 0
        )
        with mock.patch.object(run_wakes, "_contains_prompt") as read:
            run_wakes.reconcile(con)
            read.assert_not_called()

    def test_completed_turn_without_evidence_settles_as_blocked(self):
        self.add_conversation(state="idle")
        row = self.terminal(self.register())
        broker = self.start_broker(lambda _: FakeAdapter())
        runtime = sprint_runtime.SprintRuntimeService(self.db_path)
        runtime.pulse_once()
        con = self.connect()
        self.addCleanup(con.close)
        mid = con.execute(
            "SELECT conversation_message_id FROM engine_wake_receipts"
        ).fetchone()[0]
        broker.notify()
        wait_for(lambda: self._message_state(mid) == "completed")
        run_wakes.reconcile(con)
        self.assertEqual(job.ledger_run(str(row["run_id"]))["wake_state"], "blocked")
        receipt = con.execute("SELECT * FROM engine_wake_receipts").fetchone()
        self.assertIsNotNone(receipt["settled_at"])
        self.assertIn("without transcript", receipt["last_error"])
        with mock.patch.object(run_wakes, "_contains_prompt") as read:
            runtime.pulse_once(startup=True)
            read.assert_not_called()

    def test_bad_receipt_is_isolated_from_healthy_receipt_and_heartbeat(self):
        self.add_conversation(state="idle")
        bad = self.terminal(self.register(registration_key="bad"))
        good = self.terminal(self.register(registration_key="good"))
        self.quiet_batch()
        broker = self.start_broker(lambda _: self._adapter())
        runtime = sprint_runtime.SprintRuntimeService(self.db_path)
        runtime.pulse_once()
        con = self.connect()
        self.addCleanup(con.close)
        mids = con.execute(
            "SELECT conversation_message_id FROM engine_wake_receipts"
        ).fetchall()
        broker.notify()
        wait_for(
            lambda: all(self._message_state(mid[0]) == "completed" for mid in mids)
        )
        contains = run_wakes._contains_prompt

        def invalid_one(path, offset, marker, body):
            if marker == f"wake_message #{bad['message_id']} ":
                raise ValueError("bad transcript evidence " + "x" * 5000)
            return contains(path, offset, marker, body)

        with mock.patch.object(run_wakes, "_contains_prompt", side_effect=invalid_one):
            runtime.pulse_once(startup=True)
        bad_receipt = con.execute(
            "SELECT * FROM engine_wake_receipts WHERE message_id=?",
            (bad["message_id"],),
        ).fetchone()
        self.assertIsNotNone(bad_receipt["settled_at"])
        self.assertLess(len(bad_receipt["last_error"]), 600)
        self.assertEqual(job.ledger_run(str(bad["run_id"]))["wake_state"], "blocked")
        self.assertEqual(job.ledger_run(str(good["run_id"]))["wake_state"], "consumed")
        self.assertEqual(
            con.execute(
                "SELECT count(*) FROM daemon_heartbeats WHERE name='sprint-runtime'"
            ).fetchone()[0],
            1,
        )
        with mock.patch.object(run_wakes, "_contains_prompt") as read:
            runtime.pulse_once()
            read.assert_not_called()

    def test_job_from_turn_one_resumes_same_chat_with_exact_outcome(self):
        chat = self.add_conversation()
        first = self.add_message(chat)
        adapter = self._adapter(start_job=True)
        broker = self.start_broker(lambda _: adapter)
        wait_for(lambda: self._message_state(first) == "completed")
        row = job._api("GET", "/_sc/runs")["runs"][0]
        self.finished(row)
        runtime = sprint_runtime.SprintRuntimeService(self.db_path)

        def continued():
            runtime.pulse_once()
            broker.notify()
            return (
                result
                if (result := job._api("GET", f"/_sc/runs/{row['run_id']}"))[
                    "wake_state"
                ]
                == "consumed"
                else None
            )

        result = wait_for(continued)
        self.assertEqual(result["exit_code"], 19)
        self.assertIsNotNone(result["turn_run_id"])
        self.assertEqual(adapter.started, 1)
        self.assertEqual(adapter.resumed, 1)
        con = self.connect()
        body = con.execute(
            "SELECT m.body FROM conversation_runs r JOIN conversation_messages m "
            "ON r.trigger_message_id=m.message_id WHERE r.run_id=?",
            (result["turn_run_id"],),
        ).fetchone()[0]
        self.assertIn("exit=19", body)
        self.assertIn(f"Run {row['run_id']}", body)
        self.assertEqual(
            con.execute("SELECT count(*) FROM wake_message").fetchone()[0], 1
        )
        con.close()
        self.assertTrue(broker.wait_idle(3))

    def _message_state(self, mid):
        con = self.connect()
        try:
            return con.execute(
                "SELECT state FROM conversation_messages WHERE message_id=?", (mid,)
            ).fetchone()[0]
        finally:
            con.close()

    def _busy_setup(self, outcomes=1):
        self.add_conversation(state="idle")
        self.outcomes = [
            self.terminal(self.register(registration_key=f"busy-{n}"))
            for n in range(outcomes)
        ]
        self.quiet_batch()
        row = self.outcomes[0]
        held = {"busy": True}
        native_preparer = ConversationLaunchPreparer(
            self.db_path,
            liveness_retries=0,
            liveness=lambda: {
                "supported": True,
                "processes": [
                    {
                        "pid": os.getpid(),
                        "shortname": "sh1",
                        "orphaned": False,
                        "claimed": False,
                    }
                ]
                if held["busy"]
                else [],
            },
        )

        def prepare(run):
            if held["busy"]:
                return native_preparer(
                    run
                )  # real liveness refusal before native dispatch
            return run.context(), None

        adapter = self._adapter()
        broker = self.start_broker(lambda _: adapter, launch_preparer=prepare)
        runtime = sprint_runtime.SprintRuntimeService(self.db_path)
        runtime.pulse_once()
        broker.notify()
        con = self.connect()
        self.addCleanup(con.close)
        mid = con.execute(
            "SELECT conversation_message_id FROM engine_wake_receipts WHERE message_id=?",
            (row["message_id"],),
        ).fetchone()[0]
        wait_for(lambda mid=mid: self._message_state(mid) == "failed")
        return row, held, adapter, broker, runtime, con, mid

    def test_busy_cli_slot_queues_then_consumes_original_message(self):
        row, held, adapter, broker, _runtime, con, mid = self._busy_setup()
        run_wakes.reconcile(con)
        self.assertEqual(job.ledger_run(str(row["run_id"]))["wake_state"], "pending")
        held["busy"] = False
        run_wakes.reconcile(con, now=datetime.now(timezone.utc) + timedelta(seconds=16))
        mid = con.execute(
            "SELECT conversation_message_id FROM engine_wake_receipts WHERE message_id=?",
            (row["message_id"],),
        ).fetchone()[0]
        broker.notify()
        wait_for(lambda: self._message_state(mid) == "completed")
        run_wakes.reconcile(con)
        result = job.ledger_run(str(row["run_id"]))
        self.assertEqual(result["wake_state"], "consumed")
        self.assertEqual(adapter.started, 1)
        attempts = con.execute(
            "SELECT error_code FROM conversation_runs ORDER BY run_id"
        ).fetchall()
        self.assertEqual([r[0] for r in attempts], ["SHELL_BUSY", None])

    def test_busy_retry_replays_a_batched_turn_once(self):
        _row, held, adapter, broker, _runtime, con, _mid = self._busy_setup(
            outcomes=2
        )
        now = datetime.now(timezone.utc)
        run_wakes.reconcile(con, now=now)
        held["busy"] = False
        run_wakes.reconcile(con, now=now + timedelta(seconds=16))
        (mid,) = {
            r[0]
            for r in con.execute(
                "SELECT conversation_message_id FROM engine_wake_receipts"
            )
        }
        broker.notify()
        wait_for(lambda: self._message_state(mid) == "completed")
        run_wakes.reconcile(con)
        for row in self.outcomes:
            self.assertEqual(
                job.ledger_run(str(row["run_id"]))["wake_state"], "consumed"
            )
        self.assertEqual(adapter.started, 1)
        self.assertEqual(
            con.execute(
                "SELECT count(*) FROM conversation_runs WHERE error_code IS NULL"
            ).fetchone()[0],
            1,
        )

    def test_busy_retry_enqueue_outage_retains_retry_and_does_not_halt_pulse(self):
        row, held, _adapter, broker, runtime, con, _mid = self._busy_setup()
        now = datetime.now(timezone.utc)
        run_wakes.reconcile(con, now=now)
        held["busy"] = False
        with mock.patch.object(
            sprint_runtime, "enqueue_conversation_turn", side_effect=OSError("offline")
        ):
            run_wakes.reconcile(con, now=now + timedelta(seconds=16))
        receipt = con.execute("SELECT * FROM engine_wake_receipts").fetchone()
        self.assertIsNone(receipt["settled_at"])
        self.assertIn("enqueue unavailable", receipt["last_error"])
        runtime.pulse_once(startup=True)
        run_wakes.reconcile(con, now=now + timedelta(seconds=317))
        mid = con.execute(
            "SELECT conversation_message_id FROM engine_wake_receipts"
        ).fetchone()[0]
        broker.notify()
        wait_for(lambda: self._message_state(mid) == "completed")
        run_wakes.reconcile(con)
        self.assertEqual(job.ledger_run(str(row["run_id"]))["wake_state"], "consumed")

    def test_busy_ladder_exhaustion_is_visible_and_does_not_reboot(self):
        row, _held, adapter, broker, runtime, con, mid = self._busy_setup()
        now = datetime.now(timezone.utc)
        for delay in run_wakes.BACKOFF:
            run_wakes.reconcile(con, now=now)
            now += timedelta(seconds=delay + 1)
            run_wakes.reconcile(con, now=now)
            mid = con.execute(
                "SELECT conversation_message_id FROM engine_wake_receipts WHERE message_id=?",
                (row["message_id"],),
            ).fetchone()[0]
            broker.notify()
            wait_for(lambda mid=mid: self._message_state(mid) == "failed")
        run_wakes.reconcile(con, now=now)
        result = job.ledger_run(str(row["run_id"]))
        self.assertEqual(result["wake_state"], "blocked")
        self.assertIn("SHELL_BUSY", result["last_error"])
        self.assertEqual(adapter.started, 0)
        before = con.execute("SELECT count(*) FROM conversation_runs").fetchone()[0]
        runtime.pulse_once(startup=True)
        self.assertEqual(
            con.execute("SELECT count(*) FROM conversation_runs").fetchone()[0], before
        )

    def test_transport_outage_beyond_old_budget_retains_one_intent(self):
        self.add_conversation(state="idle")
        self.terminal(self.register())
        con = self.connect()
        self.addCleanup(con.close)
        from sprint_message_delivery import SprintWakeDeliveryService

        now = datetime.now(timezone.utc)
        service = SprintWakeDeliveryService(con, now=lambda: now)
        for _ in range(7):
            outcome = service.deliver_once(
                "test", lambda *_: (_ for _ in ()).throw(OSError("offline"))
            )
            self.assertEqual(outcome.state, "pending")
            now += timedelta(seconds=301)
        runtime = sprint_runtime.SprintRuntimeService(self.db_path)
        outcome = service.deliver_once("test", runtime.deliver)
        self.assertEqual(outcome.state, "delivered")
        self.assertEqual(
            con.execute("SELECT count(*) FROM wake_message").fetchone()[0], 1
        )
        self.assertEqual(
            con.execute("SELECT count(*) FROM sprint_wake_outbox").fetchone()[0], 1
        )
        self.assertEqual(
            con.execute("SELECT attempts FROM engine_wake_failures").fetchone()[0], 7
        )


class RunBatchTimingTest(unittest.TestCase):
    """Decision #497 / flag #833: ordinary background run results gather per
    receiver across delivery pulses on the service's injected clock, and
    deliver as one turn with a results header."""

    QUIET = delivery.RUN_BATCH_QUIET_SECONDS
    CAP = delivery.RUN_BATCH_CAP_SECONDS

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db_path = self.root / "test.db"
        build_db(str(self.db_path))
        self.con = sqlite3.connect(self.db_path)
        self.con.row_factory = sqlite3.Row
        self.addCleanup(self.con.close)
        self.con.execute(
            "INSERT INTO shells(shell_id,display_name,shortname,system_prompt,user_id,api_key) "
            "VALUES(2,'Other','other','x',1,'other-token')"
        )
        self.con.commit()
        self.store = runs.RunStore(self.con, self.root / "engine")
        # Wake rows default available_at to the database's real clock; the
        # injected clock starts after it, whole seconds like stored stamps.
        self.T0 = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=1)
        self.clock = [self.T0]
        self.seats: dict[str, list[str]] = {}
        self.service = SprintWakeDeliveryService(
            self.con,
            now=lambda: self.clock[0],
            process_seats=lambda name: list(self.seats.get(name, [])),
        )
        self.keys = 0

    def at(self, seconds):
        self.clock[0] = self.T0 + timedelta(seconds=seconds)

    def start(self, kind="job", owner=1, **data):
        self.keys += 1
        return self.store.register(owner, {
            "registration_key": f"run-{self.keys}",
            "kind": kind,
            "argv": ["./sc", "test"] if kind == "devkit" else ["sh", "-c", "true"],
            "cwd": str(self.root),
            "label": f"{kind}-{self.keys}",
            **data,
        })

    def finish(self, row, state="done", code=0, owner=1, **extra):
        """Record a terminal result at the injected clock's current time."""
        payload = {"state": state, "finished_at": "2026-12-01T12:00:00Z", **extra}
        if code is not None:
            payload["exit_code"] = code
        row = self.store.terminal(row["run_id"], owner, payload)
        with self.con:
            self.con.execute(
                "UPDATE wake_message SET created_at=? WHERE message_id=?",
                (self.clock[0].strftime("%Y-%m-%d %H:%M:%S"), row["message_id"]),
            )
        return row

    def claim(self):
        return self.service.claim_next("worker")

    def receipt(self, row, code, counts=None):
        summary = None if counts is None else {
            "framework": "pytest", "passed": counts[0], "failed": counts[1],
            "errors": 0, "skipped": 1, "failing": ["tests/test_a.py::test_x"] * counts[1],
        }
        return self.store.receipt(row["run_id"], 1, {
            "hook": "test", "run_id": row["run_id"], "commit": "c0ffee",
            "exit_status": code, "duration_s": 41.25, "argv": ["pytest"],
            "checkout": str(self.root), "log": "logs/test.log", "summary": summary,
        })

    def body(self, row):
        return self.con.execute(
            "SELECT body FROM wake_message WHERE message_id=?", (row["message_id"],)
        ).fetchone()[0]

    def deliver(self):
        """One delivery pulse: each queued turn's (facts, prompt), or None."""
        turns = []

        def send(_chat, prompt, key, *, wake_message_ids):
            turns.append((wake_message_ids, prompt))
            return key

        with mock.patch.object(self.service, "_resolve_conversation", return_value="c"):
            outcome = self.service.deliver_once("worker", send)
        if outcome is None:
            return None
        self.assertEqual(outcome.state, "delivered")
        return turns

    def test_staggered_devkit_runs_wake_once(self):
        # The FnB's case: each hook registers and finishes on its own pulse.
        rows = []
        for t in (0, 5, 10, 15, 20):
            self.at(t)
            rows.append(self.finish(self.start("devkit")))
            self.assertIsNone(self.claim(), f"t={t}")
        self.at(20 + self.QUIET - 1)
        self.assertIsNone(self.claim())
        self.at(20 + self.QUIET)
        lease = self.claim()
        ids = tuple(row["message_id"] for row in rows)
        self.assertEqual(lease.turn_message_ids, (ids,))
        self.assertEqual({row["wake_id"] for row in rows}, {lease.wake_id})
        (prompt,) = lease.prompts
        self.assertIn("Run results: 5 (5 done). All done.", prompt)
        self.assertEqual(
            self.con.execute("SELECT count(*) FROM sprint_wake_outbox").fetchone()[0], 1
        )

    def test_parallel_ordinary_jobs_wake_once_and_a_lone_job_stays_fast(self):
        self.at(0)
        lone = self.finish(self.start())
        (turn,) = self.deliver()  # same pulse: nothing else ran
        self.assertEqual(turn[0], (lone["message_id"],))

        # Five `sc job start` suites launched together finish two seconds apart.
        jobs = [self.start() for _ in range(5)]
        done = []
        for index, row in enumerate(jobs):
            self.at(100 + 2 * index)
            done.append(self.finish(row, "failed" if index == 2 else "done",
                                    1 if index == 2 else 0))
            self.assertIsNone(self.claim(), f"job {index}")
        self.at(108 + self.QUIET - 1)
        self.assertIsNone(self.claim())
        self.at(108 + self.QUIET)
        ((ids, prompt),) = self.deliver()
        self.assertEqual(ids, tuple(row["message_id"] for row in done))
        self.assertIn(
            f"Run results: 5 (4 done, 1 failed). Not done: run {done[2]['run_id']} failed.",
            prompt,
        )

    def test_long_unrelated_command_never_holds_a_result_for_the_cap(self):
        self.start()  # a server or watch command that outlives the cap
        self.at(0)
        quick = self.finish(self.start())
        self.at(self.QUIET - 1)
        self.assertIsNone(self.claim())  # short grace: another job is running
        self.at(self.QUIET)
        self.assertEqual(self.deliver()[0][0], (quick["message_id"],))

        self.at(100)
        hook = self.finish(self.start("devkit"))
        self.at(100 + self.QUIET - 1)
        self.assertIsNone(self.claim())
        self.at(100 + self.QUIET)
        self.assertEqual(self.deliver()[0][0], (hook["message_id"],))

    def test_mixed_failures_header_counts_exceptions_over_compact_bodies(self):
        passed = self.start("devkit", commit="c0ffee")
        failed = self.start("devkit", commit="c0ffee")
        self.receipt(passed, 0, (12, 0))
        self.receipt(failed, 1, (10, 2))
        lint = self.start("devkit")
        suite, hung, gone = self.start(), self.start(), self.start()
        rows = [
            self.finish(passed),
            self.finish(failed, "failed", 1),
            self.finish(lint, "failed", 2),
            self.finish(suite, "timeout", None),
            self.finish(hung, "killed", None),
            self.finish(gone, "lost", None, spawn_error="supervisor never checked in"),
        ]
        self.at(self.QUIET)
        (prompt,) = self.claim().prompts
        rid = [row["run_id"] for row in rows]
        lead, header, first = prompt.split("\n\n")[:3]
        self.assertEqual(lead, "Wake-message delivery. Act on every message below.")
        self.assertEqual(header, (
            "Run results: 6 (1 done, 2 failed, 1 timeout, 1 killed, 1 lost). "
            f"Not done: run {rid[1]} failed, run {rid[2]} failed, run {rid[3]} timeout, "
            f"run {rid[4]} killed, run {rid[5]} lost. "
            "Each result follows with its own record and handling."
        ))
        self.assertTrue(first.startswith("## wake_message #"))
        # Each run's record appears once, in its own verbatim body.
        for row in rows:
            body = self.body(row)
            self.assertIn(
                f"## wake_message #{row['message_id']} (declared Re-Enter)\n\n{body}",
                prompt,
            )
            self.assertEqual(prompt.count(f"Run {row['run_id']} ("), 1)
            self.assertIn("This outcome grants no review, merge, or Sprint authority.", body)
            self.assertIn(
                f"For detail or a problem: `sc job status {row['run_id']}`, "
                f"`sc job tail {row['run_id']}`.",
                body,
            )
            self.assertNotIn("Inspect `sc job status", body)
        self.assertEqual(self.body(rows[0]).splitlines()[:2], [
            f"Run {rid[0]} (devkit: devkit-1) done; exit=0; cwd={self.root}.",
            "Receipt: test exit 0 in 41.2s; pytest 12 passed, 0 failed, 0 errors, 1 skipped.",
        ])
        self.assertIn(
            "Receipt: test exit 1 in 41.2s; pytest 10 passed, 2 failed, 0 errors, 1 skipped.",
            self.body(rows[1]),
        )
        self.assertIn("Receipt: none recorded.", self.body(rows[2]))
        self.assertNotIn("Receipt", self.body(rows[3]))
        self.assertEqual(self.body(rows[5]).splitlines()[1:], [
            "When the run was marked lost: supervisor never checked in.",
            (
                f"For detail or a problem: `sc job status {rid[5]}`, `sc job tail {rid[5]}`. "
                "Check for unfinished work before retrying. "
                "This outcome grants no review, merge, or Sprint authority."
            ),
        ])

    def test_late_receipt_never_changes_a_retried_batch_prompt(self):
        first = self.finish(self.start("devkit", commit="c0ffee"))
        second = self.finish(self.start("devkit", commit="c0ffee"))
        self.at(self.QUIET)
        calls = []

        def deliver(chat, prompt, key, *, wake_message_ids):
            calls.append((prompt, key, wake_message_ids))
            if len(calls) == 1:
                raise OSError("broker offline")
            return key

        with mock.patch.object(self.service, "_resolve_conversation", return_value="c"):
            self.assertEqual(self.service.deliver_once("worker", deliver).state, "pending")
            # The receipt lands after the outcome was published.
            self.receipt(first, 0, (3, 0))
            self.at(self.QUIET + run_wakes.BACKOFF[0])
            self.assertEqual(self.service.deliver_once("worker", deliver).state, "delivered")
        self.assertEqual(calls[0], calls[1])
        self.assertIn("Receipt: none recorded.", calls[1][0])
        self.assertEqual(calls[1][2], (first["message_id"], second["message_id"]))
        self.assertIsNotNone(self.store.get(first["run_id"])["receipt_json"])

    def test_cap_releases_on_first_pulse_after_oldest_result_and_never_slides(self):
        self.start("devkit")  # a hung sibling hook
        self.at(0)
        first = self.finish(self.start("devkit"))
        self.at(55)
        straggler = self.finish(self.start("devkit"))
        self.at(self.CAP - 1)
        self.assertIsNone(self.claim())
        self.at(self.CAP + 3)  # the first pulse at or after the deadline
        ((ids, _prompt),) = self.deliver()
        self.assertEqual(ids, (first["message_id"], straggler["message_id"]))

        # A steady stream that never goes quiet is still capped by its oldest.
        stream = []
        for t in range(100, 100 + self.CAP + 5, 5):
            self.at(t)
            stream.append(self.finish(self.start("devkit")))
            if t < 100 + self.CAP:
                self.assertIsNone(self.claim(), f"t={t}")
            else:
                break
        ((ids, _prompt),) = self.deliver()
        self.assertEqual(ids, tuple(row["message_id"] for row in stream))
        # A straggler after the release starts its own batch (the sibling
        # hook is still active, so it waits for the cap again).
        late = self.finish(self.start("devkit"))
        self.at(100 + self.CAP + self.CAP - 1)
        self.assertIsNone(self.claim())
        self.at(100 + self.CAP + self.CAP)
        self.assertEqual(self.deliver()[0][0], (late["message_id"],))

    def test_batches_are_isolated_per_receiver(self):
        self.start("devkit", owner=2)  # another shell's active hook
        self.start("devkit")  # this shell's active sibling
        self.at(0)
        mine = self.finish(self.start("devkit"))
        theirs = self.finish(self.start(owner=2), owner=2)
        # Shell 2's lone job waits only the quiet grace for its own running
        # hook; shell 1's batch waits for its own sibling hook, up to the cap.
        self.assertIsNone(self.claim())
        self.at(self.QUIET)
        lease = self.claim()
        self.assertEqual(lease.receiver_shell_id, 2)
        self.assertEqual(lease.message_ids, (theirs["message_id"],))
        self.assertIsNone(self.claim())
        self.at(self.CAP)
        lease = self.claim()
        self.assertEqual(
            (lease.receiver_shell_id, lease.message_ids), (1, (mine["message_id"],))
        )

    def test_non_ordinary_messages_release_the_batch_at_once_in_order(self):
        self.start("devkit")  # active sibling: the batch would wait
        self.at(0)
        held = self.finish(self.start("devkit"))
        self.assertIsNone(self.claim())
        probe = self.finish(self.start("probe", argv=["sh", "-c", "true"]))
        # A probe outcome is never held; consecutive outcomes share a turn.
        ((ids, prompt),) = self.deliver()
        self.assertEqual(ids, (held["message_id"], probe["message_id"]))
        self.assertIn("Run results: 2 (2 done). All done.", prompt.split("## wake_message")[0])
        self.assertIn("(probe: probe-", self.body(probe))

        self.at(10)
        result = self.finish(self.start("devkit"))
        note = SprintMessageStore(self.con).send_to_shell(
            1, message_kind="notification", body="PR #42 checks passed",
            idempotency_key="pr-green", declared_type="re-enter",
        )
        lease = self.claim()
        self.assertEqual(
            lease.turn_message_ids, ((result["message_id"],), (note.message_id,))
        )
        self.assertNotIn("Run results:", "".join(lease.prompts))

    def test_agent_completion_is_never_held_and_keeps_its_own_handling(self):
        self.start("devkit")  # active sibling hooks and jobs
        self.start()
        self.at(0)
        result = self.finish(self.start("devkit"))
        self.assertIsNone(self.claim())
        agent = self.finish(self.start(
            "agent", argv=["x"], cwd=None, commit="a" * 40,
            agent={"harness": "codex", "requested_model": "m", "brief_bytes": 1},
        ))
        ((ids, prompt),) = self.deliver()  # released at once, in order
        self.assertEqual(ids, (result["message_id"], agent["message_id"]))
        header = prompt.split("\n\n")[1]
        self.assertEqual(
            header,
            "Run results: 2 (2 done). All done. "
            "Each result follows with its own record and handling.",
        )
        # Nothing in the header relaxes the agent's review duty.
        agent_body = self.body(agent)
        self.assertIn(agent_body, prompt)
        self.assertIn("You are accountable for what this subagent did", agent_body)
        self.assertNotIn("sc job", header)

    def test_transport_retry_replays_the_same_batched_prompt_and_identity(self):
        rows = []
        for t in (0, 3):
            self.at(t)
            rows.append(self.finish(self.start("devkit")))
        self.at(3 + self.QUIET)
        calls = []

        def deliver(chat, prompt, key, *, wake_message_ids):
            calls.append((prompt, key, wake_message_ids))
            if len(calls) == 1:
                raise OSError("broker offline")
            return key

        with mock.patch.object(self.service, "_resolve_conversation", return_value="c"):
            first = self.service.deliver_once("worker", deliver)
            self.assertEqual(first.state, "pending")
            self.assertIsNone(self.service.deliver_once("worker", deliver))
            # Backoff elapses; the batch is past its quiet window, so no new hold.
            self.at(3 + self.QUIET + run_wakes.BACKOFF[0])
            second = self.service.deliver_once("worker", deliver)
        self.assertEqual(second.state, "delivered")
        self.assertEqual(first.wake_id, second.wake_id)
        ids = tuple(row["message_id"] for row in rows)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(calls[0][2], ids)
        self.assertEqual(
            self.con.execute(
                "SELECT count(*) FROM wake_message WHERE delivered_at IS NOT NULL"
            ).fetchone()[0],
            2,
        )

    def test_cli_recipient_batch_settles_in_its_inbox_once(self):
        self.seats = {"dev1": ["tui"]}
        rows = []
        for t in (0, 4):
            self.at(t)
            rows.append(self.finish(self.start("devkit")))
        self.assertIsNone(self.service.deliver_once("worker", self.fail_deliver))
        self.at(4 + self.QUIET)
        outcome = self.service.deliver_once("worker", self.fail_deliver)
        self.assertEqual(outcome.state, "inbox")
        self.assertIsNone(self.service.deliver_once("worker", self.fail_deliver))
        # Each run keeps its single inbox row from the terminal transaction.
        self.assertEqual(
            self.con.execute(
                "SELECT count(*) FROM shell_messages WHERE to_shell_id=1"
            ).fetchone()[0],
            2,
        )

    @staticmethod
    def fail_deliver(*_args, **_kwargs):
        raise AssertionError("a CLI recipient never gets a browser turn")


class _GuardPassed(Exception):
    """The launch preparer cleared the CLI-seat guard and would prepare."""


class CliSeatWakeTest(ApiFixture, ConversationBrokerCase):
    """Flag #823 / decision #424: an engine wake for a CLI recipient (Admin, or
    a shell with a live SC_SEAT=tui process) never starts a browser turn; it
    lands once in the inbox. GUI recipients keep their browser wake."""

    def setUp(self):
        super().setUp()
        con = self.connect()
        con.execute("UPDATE shells SET api_key=? WHERE shell_id=1", (TOKEN,))
        con.commit()
        con.close()
        self.start_api()
        # Authoritative seat evidence: the launcher's SC_SEAT marker on the
        # recipient's live processes, stubbed here per shortname.
        self.seats: dict[str, list[str]] = {}
        seats = mock.patch.object(
            wake_seat,
            "live_process_seats",
            lambda name, snapshot=None: list(self.seats.get(name, [])),
        )
        seats.start()
        self.addCleanup(seats.stop)
        # The API service's own environment is never seat evidence.
        env = mock.patch.dict(os.environ, {"SC_SEAT": "gui"})
        env.start()
        self.addCleanup(env.stop)
        self.busy = {"busy": False}
        self.con = self.connect()
        self.addCleanup(self.con.close)

    def preparer(self):
        native = ConversationLaunchPreparer(
            self.db_path,
            prepare_launch=lambda **_: (_ for _ in ()).throw(_GuardPassed()),
            liveness_retries=0,
            liveness=lambda: {
                "supported": True,
                "processes": [
                    {"pid": os.getpid(), "shortname": "sh1",
                     "orphaned": False, "claimed": False}
                ] if self.busy["busy"] else [],
            },
        )

        def prepare(run):
            try:
                native(run)
            except _GuardPassed:
                return run.context(), None
            raise AssertionError("the native preparer must refuse or pass")

        return prepare

    def settle(self, broker):
        broker.notify()
        self.assertTrue(broker.wait_idle(3))

    def inbox(self):
        return self.con.execute(
            "SELECT kind,body,from_shell_id FROM shell_messages "
            "WHERE to_shell_id=1 ORDER BY message_id"
        ).fetchall()

    def chat_turns(self, chat):
        return self.con.execute(
            "SELECT count(*) FROM conversation_messages WHERE conversation_id=?",
            (chat,),
        ).fetchone()[0]

    def pr_wake(self, key="pr-transition:t1:shell:1"):
        return SprintMessageStore(self.con).send_to_shell(
            1,
            message_kind="notification",
            body="GitHub PR event: repository=acme/repo, number=42, event=green.",
            idempotency_key=key,
            declared_type="re-enter",
        )

    def assert_no_browser_work(self, adapter, chat):
        self.assertEqual(adapter.started, 0)
        self.assertEqual(adapter.resumed, 0)
        self.assertEqual(self.chat_turns(chat), 0)
        self.assertEqual(
            self.con.execute("SELECT count(*) FROM conversation_runs").fetchone()[0], 0
        )
        self.assertEqual(
            self.con.execute(
                "SELECT chat_id FROM active_shell_chats WHERE shell_id=1"
            ).fetchone()[0],
            chat,
        )
        self.assertEqual(
            self.con.execute(
                "SELECT state FROM conversations WHERE conversation_id=?", (chat,)
            ).fetchone()[0],
            "idle",
        )
        self.assertIsNone(self.registry_pid())

    def test_cli_dev_job_outcome_lands_in_inbox_once_without_browser_turn(self):
        self.seats = {"sh1": ["tui"]}
        chat = self.add_conversation(state="idle")
        # No client-side inbox hint: the engine decides from the recipient.
        row = self.terminal(self.register())
        adapter = FakeAdapter()
        broker = self.start_broker(lambda _: adapter, launch_preparer=self.preparer())
        runtime = sprint_runtime.SprintRuntimeService(self.db_path)

        runtime.pulse_once()
        self.settle(broker)
        runtime.pulse_once()
        self.settle(broker)

        self.assert_no_browser_work(adapter, chat)
        result = job.ledger_run(str(row["run_id"]))
        self.assertEqual(result["wake_state"], "none")
        self.assertIsNone(result["last_error"])
        inbox = self.inbox()
        self.assertEqual(len(inbox), 1)  # the run's own inbox row, no duplicate
        self.assertEqual(inbox[0]["kind"], "result")
        self.assertIn(f"Run {row['run_id']}", inbox[0]["body"])
        outbox = self.con.execute(
            "SELECT state,last_error FROM sprint_wake_outbox"
        ).fetchone()
        self.assertEqual(outbox["state"], "cancelled")
        self.assertIn("CLI inbox", outbox["last_error"])
        self.assertEqual(
            self.con.execute("SELECT count(*) FROM sprint_wake_attempts").fetchone()[0],
            0,
        )

    def test_gui_dev_positive_control_still_gets_its_browser_wake(self):
        self.seats = {"sh1": ["gui"]}
        os.environ["SC_SEAT"] = "tui"  # still not evidence
        chat = self.add_conversation(state="idle")
        self.pr_wake()
        adapter = FakeAdapter()
        broker = self.start_broker(lambda _: adapter, launch_preparer=self.preparer())

        sprint_runtime.SprintRuntimeService(self.db_path).pulse_once()
        broker.notify()
        wait_for(lambda: adapter.started == 1)
        self.assertTrue(broker.wait_idle(3))

        self.assertEqual(self.chat_turns(chat), 1)
        self.assertEqual(self.inbox(), [])
        self.assertEqual(
            self.con.execute("SELECT state FROM sprint_wake_outbox").fetchone()[0],
            "delivered",
        )

    def test_admin_pr_wake_and_jobs_never_reach_the_browser(self):
        self.con.execute("UPDATE shells SET flavor='admin' WHERE shell_id=1")
        self.con.commit()
        chat = self.add_conversation(state="idle")  # a stale pre-fix chat
        self.pr_wake()
        registered = self.register(registration_key="admin-job")
        self.assertEqual(registered["inbox_only"], 1)
        finished = self.terminal(registered)
        self.assertEqual(finished["wake_state"], "none")
        self.assertIsNone(finished["message_id"])
        adapter = FakeAdapter()
        broker = self.start_broker(lambda _: adapter, launch_preparer=self.preparer())

        sprint_runtime.SprintRuntimeService(self.db_path).pulse_once()
        self.settle(broker)

        self.assert_no_browser_work(adapter, chat)
        bodies = [r["body"] for r in self.inbox()]
        self.assertEqual(len(bodies), 2)
        self.assertTrue(bodies[0].startswith("Run "))
        self.assertTrue(bodies[1].startswith("GitHub PR event:"))
        # `sc job start` reports the ledger's routing, not a browser wake.
        env = {k: v for k, v in self.env.items() if k != "SC_SEAT"}
        started = self.cli("start", "--label", "adm", "--", "sh", "-c", "exit 0", env=env)
        self.assertEqual(started.returncode, 0, started.stderr + started.stdout)
        self.assertIn("completion goes to your inbox", started.stdout)
        self.assertNotIn("completion wakes you", started.stdout)

    def test_wake_queued_before_a_terminal_opened_is_refused_then_inboxed(self):
        self.seats = {"sh1": ["gui"]}
        chat = self.add_conversation(state="idle")
        sent = self.pr_wake()
        sprint_runtime.SprintRuntimeService(self.db_path).pulse_once()
        self.assertEqual(self.chat_turns(chat), 1)  # pending browser work
        self.seats = {"sh1": ["tui"]}  # the FnB opened a CLI session
        adapter = FakeAdapter()
        broker = self.start_broker(lambda _: adapter, launch_preparer=self.preparer())
        broker.notify()
        wait_for(lambda: self.con.execute(
            "SELECT 1 FROM conversation_runs WHERE error_code IS NOT NULL").fetchone())
        self.assertTrue(broker.wait_idle(3))
        self.assertEqual(
            self.con.execute("SELECT error_code FROM conversation_runs").fetchone()[0],
            wake_seat.LAUNCH_REFUSAL,
        )

        now = datetime.now(timezone.utc)
        run_wakes.reconcile(self.con, now=now)
        self.seats = {}  # the terminal closed: still no delayed browser boot
        for later in (16, 400, 4000):
            run_wakes.reconcile(self.con, now=now + timedelta(seconds=later))
            self.settle(broker)

        self.assertEqual(adapter.started, 0)
        self.assertEqual(self.chat_turns(chat), 1)
        self.assertEqual(
            self.con.execute("SELECT count(*) FROM conversation_runs").fetchone()[0], 1
        )
        receipt = self.con.execute(
            "SELECT settled_at,blocked_reason FROM engine_wake_receipts WHERE message_id=?",
            (sent.message_id,),
        ).fetchone()
        self.assertIsNotNone(receipt["settled_at"])
        self.assertIsNone(receipt["blocked_reason"])
        inbox = self.inbox()
        self.assertEqual(len(inbox), 1)
        self.assertTrue(inbox[0]["body"].startswith("GitHub PR event:"))

    def test_one_pulse_settles_every_cli_recipient_and_keeps_delivering(self):
        self.seats = {"sh1": ["tui"], "sh2": ["gui"]}
        gui_chat = self.add_conversation(shell_id=2, state="idle")
        self.pr_wake()
        SprintMessageStore(self.con).send_to_shell(
            2, message_kind="notification", body="gui fact",
            idempotency_key="gui-after-cli", declared_type="re-enter",
        )
        delivered = []
        runtime = sprint_runtime.SprintRuntimeService(
            self.db_path,
            deliver=lambda chat, _prompt, _key: delivered.append(chat) or "native",
        )
        runtime.pulse_once()
        self.assertEqual(
            [("cancelled", 1), ("delivered", 2)],
            [tuple(r) for r in self.con.execute(
                "SELECT state,receiver_shell_id FROM sprint_wake_outbox ORDER BY wake_id")],
        )
        self.assertEqual(delivered, [gui_chat])

    def test_busy_retry_for_a_cli_recipient_is_inboxed_not_replayed(self):
        self.busy["busy"] = True  # an unmarked holder: plain SHELL_BUSY
        chat = self.add_conversation(state="idle")
        row = self.terminal(self.register())
        adapter = FakeAdapter()
        broker = self.start_broker(lambda _: adapter, launch_preparer=self.preparer())
        sprint_runtime.SprintRuntimeService(self.db_path).pulse_once()
        broker.notify()
        wait_for(lambda: self.con.execute(
            "SELECT 1 FROM conversation_runs WHERE error_code IS NOT NULL").fetchone())
        self.assertTrue(broker.wait_idle(3))
        now = datetime.now(timezone.utc)
        run_wakes.reconcile(self.con, now=now)
        self.assertEqual(job.ledger_run(str(row["run_id"]))["wake_state"], "pending")

        self.seats = {"sh1": ["tui"]}  # the holder is a marked CLI session
        self.busy["busy"] = False
        for later in (16, 400):
            run_wakes.reconcile(self.con, now=now + timedelta(seconds=later))
            self.settle(broker)

        self.assertEqual(adapter.started, 0)
        self.assertEqual(self.chat_turns(chat), 1)
        result = job.ledger_run(str(row["run_id"]))
        self.assertEqual(result["wake_state"], "none")
        self.assertEqual(len(self.inbox()), 1)


class RunPulseIsolationTest(sprint_fixture.SprintWorkDispatchCase):
    def test_invalid_run_does_not_stop_healthy_run_sprint_wake_or_heartbeat(self):
        self.create_unit(developer=1)
        self.lifecycle.arm(self.sprint_id, 3, conformance_reviewer_shell_id=2)
        store = runs.RunStore(self.con, self.db_path.parent / "engine")
        bad_rows = []
        for key, evidence in (
            ("bad-terminal", {"finished_at": "invalid", "exit_code": 0}),
            ("bad-incarnation", {"supervisor_pid": -1, "boot_id": "fixture"}),
            ("bad-json-shape", []),
            ("healthy", {"finished_at": job._now(), "exit_code": 0}),
        ):
            row = store.register(
                4,
                {
                    "registration_key": key,
                    "label": key,
                    "argv": ["true"],
                    "cwd": str(self.db_path.parent),
                },
            )
            path = Path(row["evidence_path"]).with_name("meta.json")
            path.parent.mkdir(parents=True)
            if isinstance(evidence, dict):
                evidence["run_id"] = row["run_id"]
            path.write_text(json.dumps(evidence))
            if key != "healthy":
                bad_rows.append(row)
            else:
                good = row
        runtime = sprint_runtime.SprintRuntimeService(self.db_path)
        runtime.pulse_once(startup=True)
        for row in bad_rows:
            result = store.get(row["run_id"])
            self.assertEqual(result["wake_state"], "blocked")
            self.assertIn("reconciliation blocked", result["last_error"])
        self.assertEqual(store.get(good["run_id"])["state"], "done")
        self.assertGreater(
            self.con.execute(
                "SELECT count(*) FROM wake_message WHERE sprint_id=? AND delivered_at IS NOT NULL",
                (self.sprint_id,),
            ).fetchone()[0],
            0,
        )
        first = self.con.execute(
            "SELECT beat_at FROM daemon_heartbeats WHERE name='sprint-runtime'"
        ).fetchone()[0]
        runtime.pulse_once()
        second = self.con.execute(
            "SELECT beat_at FROM daemon_heartbeats WHERE name='sprint-runtime'"
        ).fetchone()[0]
        self.assertGreater(second, first)
