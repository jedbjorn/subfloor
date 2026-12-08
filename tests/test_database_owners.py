"""The macOS database-ownership gate: reliable, fail-closed and diagnosable."""
from __future__ import annotations

import contextlib
import io
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

ENGINE = Path(__file__).resolve().parents[1] / ".super-coder"
sys.path.insert(0, str(ENGINE / "scripts"))
import database_owners  # noqa: E402
import snapshot  # noqa: E402
import state_relocation  # noqa: E402

HOME = "/Users/operator"
GONE = "lsof: status error on {path}-wal: No such file or directory\n"


_OPEN = (
    "import sqlite3, sys, time\n"
    "def opened():\n"
    "    connection = sqlite3.connect(sys.argv[1])\n"
    "    connection.execute('SELECT count(*) FROM sqlite_master').fetchone()\n"
    "    return connection\n"
    "connection = opened()\n"
    "print('open', flush=True)\n"
)
HOLD = _OPEN + "time.sleep(60)\n"
BRIEF = _OPEN + "time.sleep(1.0)\n"
REOPEN = _OPEN + (
    "while True:\n"
    "    time.sleep(0.45)\n"
    "    connection.close()\n"
    "    time.sleep(0.05)\n"
    "    connection = opened()\n"
)


class FakeHost:
    """Scripted lsof, ps and liveness answers, plus a clock the gate cannot outrun.

    Each lsof answer is (exit, stdout, stderr), optionally followed by the set
    of other pids still running from that probe on. The last answer repeats.
    """

    def __init__(self, *answers, command=None, alive=(4242,), protected=()):
        self.answers = list(answers)
        self.command = (
            f"/usr/bin/python3 {HOME}/fork/api/server.py --port 8831 --token s3cret"
            if command is None else command
        )
        self.alive = set(alive)
        self.protected = set(protected)
        self.probes = []
        self.now = 0.0

    def run(self, argv, **_kwargs):
        if argv[0] == database_owners.PS:
            return subprocess.CompletedProcess(argv, 0, self.command + "\n", "")
        self.probes.append(list(argv))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BaseException):
            raise answer
        if len(answer) == 4:
            self.alive = set(answer[3])
        code, stdout, stderr = answer[:3]
        return subprocess.CompletedProcess(argv, code, stdout, stderr)

    def kill(self, pid, signal):
        assert signal == 0, "the gate must never signal another process"
        if pid in self.protected:
            raise PermissionError(1, "Operation not permitted")
        if pid not in self.alive:
            raise ProcessLookupError(3, "No such process")

    def sleep(self, seconds):
        self.now += seconds

    def clock(self):
        return self.now


class DarwinOwnershipGateTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "shell_db.db"
        self.database.write_bytes(b"")
        Path(str(self.database) + "-wal").write_bytes(b"")

    def refuse(self, host: FakeHost) -> str:
        """Run the gate against `host`; return what it printed to stderr."""
        stderr = io.StringIO()
        with mock.patch.object(database_owners.subprocess, "run", host.run), \
             mock.patch.object(database_owners.os, "kill", host.kill), \
             mock.patch.dict(os.environ, {"HOME": HOME}), \
             contextlib.redirect_stderr(stderr):
            try:
                database_owners.refuse(self.database, sleep=host.sleep, clock=host.clock)
            finally:
                self.stderr = stderr.getvalue()
        return self.stderr

    def refused(self, host: FakeHost) -> str:
        with self.assertRaises(state_relocation.MaintenanceBusy) as refused:
            self.refuse(host)
        self.assertLessEqual(host.now, database_owners.SETTLE_SECONDS + 1)
        self.assertGreater(len(host.probes), 1)
        return str(refused.exception)

    def test_no_database_file_passes_without_probing(self):
        host = FakeHost((2, "", "must not run"))
        with mock.patch.object(database_owners.subprocess, "run", host.run):
            database_owners.refuse(
                self.database.with_name("absent.db"), sleep=host.sleep, clock=host.clock
            )
        self.assertEqual(host.probes, [])

    def test_probe_names_only_the_files_that_exist(self):
        host = FakeHost((1, "", ""))
        self.assertEqual(self.refuse(host), "")
        self.assertEqual(
            host.probes,
            [[
                "/usr/sbin/lsof", "-nP", "-w", "-Fp", "--",
                str(self.database), str(self.database) + "-wal",
            ]],
        )

    def test_this_process_holding_the_database_is_not_another_owner(self):
        # lsof prints the caller's descriptor lines beside its pid. Reading
        # them as owners refused an updater for its own connection.
        host = FakeHost((0, f"p{os.getpid()}\nftxt\nf3\nf4\n", ""))
        self.assertEqual(self.refuse(host), "")
        self.assertEqual(len(host.probes), 1)

    def test_sidecar_removed_during_the_probe_is_probed_again_and_reported(self):
        host = FakeHost((1, "", GONE.format(path=f"{HOME}/state/shell_db.db")), (1, "", ""))
        self.assertEqual(
            self.refuse(host),
            "database ownership: proven after waiting 0.2s; a probe reported "
            "lsof exit 1: lsof: status error on ~/state/shell_db.db-wal: "
            "No such file or directory\n",
        )
        self.assertEqual(len(host.probes), 2)

    def test_owner_that_exits_within_the_wait_passes_and_is_reported(self):
        host = FakeHost(
            (0, "p4242\nf3\n", ""),
            (0, "p4242\nf3\n", ""),
            (1, "", "", set()),
        )
        self.assertEqual(
            self.refuse(host),
            "database ownership: proven after waiting 0.5s; pid 4242 "
            "(/usr/bin/python3 ~/fork/api/server.py) held it and has exited\n",
        )
        self.assertEqual(len(host.probes), 3)

    def test_owner_that_let_go_but_still_runs_is_refused(self):
        # A process that reopens the database every few hundred milliseconds
        # shows a clear probe between two opens. It is still a live owner.
        host = FakeHost((0, "p4242\nf3\n", ""), (1, "", ""))
        self.assertEqual(
            self.refused(host),
            "runtime_active: a live process still owns the canonical database "
            "(pid 4242: /usr/bin/python3 ~/fork/api/server.py, not holding it "
            "at the last probe but still running); "
            "stop the repo runtime with ./sc down and retry",
        )
        self.assertEqual(self.stderr, "")

    def test_owner_that_exits_after_letting_go_passes(self):
        host = FakeHost(
            (0, "p4242\nf3\n", ""),
            (1, "", ""),
            (1, "", ""),
            (1, "", "", set()),
        )
        self.assertIn("pid 4242 (", self.refuse(host))
        self.assertEqual(len(host.probes), 4)

    def test_owner_this_user_may_not_signal_counts_as_running(self):
        host = FakeHost((0, "p4242\nf3\n", ""), (1, "", "", set()), protected={4242})
        self.assertIn("pid 4242: ", self.refused(host))

    def test_one_exited_owner_does_not_excuse_another(self):
        host = FakeHost(
            (0, "p4242\nf3\np4343\nf3\n", "", {4242, 4343}),
            (1, "", "", {4343}),
        )
        message = self.refused(host)
        self.assertIn("pid 4343: ", message)
        self.assertNotIn("pid 4242", message)

    def test_live_owner_is_refused_by_pid_and_command_after_a_bounded_wait(self):
        host = FakeHost((0, f"p{os.getpid()}\nf3\np4242\nf3\nf4\n", ""))
        self.assertEqual(
            self.refused(host),
            "runtime_active: a live process still owns the canonical database "
            "(pid 4242: /usr/bin/python3 ~/fork/api/server.py, holding it open "
            "at the last probe); stop the repo runtime with ./sc down and retry",
        )

    def test_owner_on_one_file_is_refused_when_lsof_exits_one(self):
        # Exit 1 only says some named file is open nowhere.
        host = FakeHost((1, "p4242\nf3\n", ""))
        self.assertIn("pid 4242: ", self.refused(host))

    def test_only_the_executable_and_first_argument_are_printed(self):
        for command, shown in (
            ("/usr/bin/python3", "/usr/bin/python3"),
            (f"{HOME}/bin/tool {HOME}/data", "~/bin/tool ~/data"),
            (f"/bin/sh {HOME}/run.sh {HOME}/secret-dir s3cret", "/bin/sh ~/run.sh"),
            ("", "command unavailable"),
        ):
            with self.subTest(command=command):
                host = FakeHost((0, "p4242\nf3\n", ""), command=command)
                message = self.refused(host)
                self.assertIn(f"(pid 4242: {shown}, holding", message)
                self.assertNotIn(HOME, message)
                self.assertNotIn("secret-dir", message)

    def test_lasting_probe_error_is_refused_with_its_status_and_text(self):
        host = FakeHost((1, "", f"lsof: unexpected\n  failure in {HOME}/state\n"))
        self.assertEqual(
            self.refused(host),
            "runtime_active: could not prove exclusive database ownership "
            "(lsof exit 1: lsof: unexpected failure in ~/state); "
            "stop the repo runtime with ./sc down and retry",
        )

    def test_unknown_exit_status_is_never_read_as_no_owner(self):
        host = FakeHost((2, "", ""))
        self.assertRegex(
            self.refused(host),
            r"^runtime_active: could not prove .*\(lsof exit 2: no error text\)",
        )

    def test_exit_zero_that_names_no_process_is_refused(self):
        host = FakeHost((0, "", ""))
        self.assertIn("lsof exit 0 named no process", self.refused(host))

    def test_unreadable_listing_is_refused(self):
        host = FakeHost((0, "garbage\n", ""))
        self.assertIn("unreadable line 'garbage'", self.refused(host))

    def test_lsof_that_cannot_run_is_refused(self):
        host = FakeHost(FileNotFoundError(2, "No such file", "/usr/sbin/lsof"))
        self.assertRegex(
            self.refused(host),
            r"^runtime_active: could not prove .*\(lsof could not run: ",
        )

    def test_lsof_that_hangs_is_refused(self):
        host = FakeHost(subprocess.TimeoutExpired(["/usr/sbin/lsof"], 10))
        self.assertRegex(
            self.refused(host),
            r"^runtime_active: could not prove .*\(lsof could not run: .*timed out",
        )

    def test_owner_and_probe_error_are_both_named(self):
        host = FakeHost((1, "p4242\nf3\n", "lsof: partial listing\n"))
        self.assertRegex(
            self.refused(host),
            r"pid 4242: .*\(the last probe also reported lsof exit 1: lsof: partial listing\)",
        )


class GateRoutingTest(unittest.TestCase):
    def test_mac_maintenance_gate_uses_the_bounded_probe(self):
        database = Path("/nonexistent/shell_db.db")
        with mock.patch.object(state_relocation.sys, "platform", "darwin"), \
             mock.patch.object(database_owners, "refuse") as refuse:
            state_relocation.refuse_live_database_owners(database)
        refuse.assert_called_once_with(database)

    def test_linux_maintenance_gate_never_runs_the_mac_probe(self):
        with tempfile.TemporaryDirectory() as raw, \
             mock.patch.object(state_relocation.sys, "platform", "linux"), \
             mock.patch.object(database_owners, "refuse") as refuse, \
             mock.patch.object(
                 database_owners.subprocess, "run", side_effect=AssertionError("lsof ran")
             ):
            database = Path(raw) / "shell_db.db"
            database.write_bytes(b"")
            proc = Path(raw) / "proc"
            proc.mkdir()
            state_relocation.refuse_live_database_owners(database, proc_root=proc)
        refuse.assert_not_called()

    def test_snapshot_beside_an_older_updater_runs_the_current_mac_probe(self):
        # An older updater's state_relocation stays loaded while this
        # snapshot.py is imported fresh from the new floor.
        older = types.SimpleNamespace(
            refuse_live_database_owners=mock.Mock(
                side_effect=AssertionError("older engine's probe ran")
            )
        )
        database = Path("/private/state/shell_db.db")
        with mock.patch.object(snapshot.sys, "platform", "darwin"), \
             mock.patch.object(snapshot, "state_relocation", older), \
             mock.patch.object(snapshot, "_db_path", return_value=database), \
             mock.patch.object(database_owners, "refuse") as refuse:
            snapshot._refuse_live_database_owners()
        refuse.assert_called_once_with(database)

    def test_snapshot_beside_the_current_engine_keeps_one_gate(self):
        database = Path("/private/state/shell_db.db")
        for platform in ("darwin", "linux"):
            with self.subTest(platform=platform), \
                 mock.patch.object(snapshot.sys, "platform", platform), \
                 mock.patch.object(snapshot, "_db_path", return_value=database), \
                 mock.patch.object(
                     snapshot.state_relocation, "refuse_live_database_owners"
                 ) as gate, mock.patch.object(database_owners, "refuse") as refuse:
                snapshot._refuse_live_database_owners()
            gate.assert_called_once_with(database)
            refuse.assert_not_called()

    def test_snapshot_beside_an_older_linux_updater_keeps_its_gate(self):
        older = types.SimpleNamespace(refuse_live_database_owners=mock.Mock())
        database = Path("/private/state/shell_db.db")
        with mock.patch.object(snapshot.sys, "platform", "linux"), \
             mock.patch.object(snapshot, "state_relocation", older), \
             mock.patch.object(snapshot, "_db_path", return_value=database), \
             mock.patch.object(database_owners, "refuse") as refuse:
            snapshot._refuse_live_database_owners()
        older.refuse_live_database_owners.assert_called_once_with(database)
        refuse.assert_not_called()


@unittest.skipUnless(sys.platform == "darwin", "exercises the real macOS lsof")
class RealLsofTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name).resolve() / "shell_db.db"
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("CREATE TABLE payload (value TEXT)")
            connection.commit()
        finally:
            connection.close()

    def test_own_open_connection_passes(self):
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("INSERT INTO payload VALUES ('held')")
            connection.commit()
            self.assertTrue(Path(str(self.database) + "-wal").exists())
            state_relocation.refuse_live_database_owners(self.database)
        finally:
            connection.close()

    def spawn(self, code: str) -> subprocess.Popen:
        process = subprocess.Popen(
            [sys.executable, "-c", code, str(self.database)],
            stdout=subprocess.PIPE, text=True,
        )
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.assertEqual(process.stdout.readline().strip(), "open")
        return process

    def test_other_process_holding_the_database_is_named(self):
        holder = self.spawn(HOLD)
        with mock.patch.object(database_owners, "SETTLE_SECONDS", 1.0), \
             self.assertRaisesRegex(
                 state_relocation.MaintenanceBusy,
                 rf"^runtime_active: a live process still owns the canonical "
                 rf"database \(pid {holder.pid}: \S+ -c, holding it open at the last probe\)",
             ):
            state_relocation.refuse_live_database_owners(self.database)

    def test_process_that_keeps_reopening_the_database_is_refused(self):
        # Open 0.45 s of every 0.5 s: some probes land in the gap and see
        # nothing, but the process is alive, so the gate must not pass.
        opener = self.spawn(REOPEN)
        with mock.patch.object(database_owners, "SETTLE_SECONDS", 3.0), \
             self.assertRaisesRegex(
                 state_relocation.MaintenanceBusy,
                 rf"^runtime_active: a live process still owns the canonical "
                 rf"database \(pid {opener.pid}: \S+ -c, (holding it open at the "
                 rf"last probe|not holding it at the last probe but still running)\)",
             ):
            state_relocation.refuse_live_database_owners(self.database)
        self.assertIsNone(opener.poll())

    def test_process_that_exits_within_the_wait_passes_and_is_reported(self):
        brief = self.spawn(BRIEF)
        # Reap it as its parent would, so the exit is visible to the gate.
        threading.Thread(target=brief.wait, daemon=True).start()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            state_relocation.refuse_live_database_owners(self.database)
        self.assertRegex(
            stderr.getvalue(),
            rf"^database ownership: proven after waiting \d+\.\ds; "
            rf"pid {brief.pid} \(\S+ -c\) held it and has exited\n$",
        )


if __name__ == "__main__":
    unittest.main()
