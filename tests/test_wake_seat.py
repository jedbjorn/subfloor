"""Flag #823 follow-up: the CLI-recipient seat read works on Darwin and Linux.

The wake seat probe asks each incarnation-checked live process of a shell for
its launcher-written ``SC_SEAT`` marker through ``process_identity.environ_has``
(``/proc/<pid>/environ`` on Linux, ``KERN_PROCARGS2`` on Darwin). A Darwin
host has no ``/proc``, so reading that path directly found no marker and a CLI
dev still received browser wake turns.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / ".super-coder"
sys.path[:0] = [str(ENGINE / "scripts"), str(ENGINE / "api"), str(ROOT / "tests")]

import process_identity  # noqa: E402
import shell_liveness  # noqa: E402
import wake_seat  # noqa: E402

PID, TICKS = 4242, 777_000


def snapshot(*processes: dict) -> dict:
    return {"supported": True, "processes": list(processes)}


def proc(pid: int = PID, ticks: int | None = TICKS, shortname: str = "dev7") -> dict:
    return {"pid": pid, "start_ticks": ticks, "shortname": shortname,
            "orphaned": False, "claimed": False}


class DarwinFixture:
    """A Darwin host: no /proc, libproc answers identity and procargs."""

    def darwin(self, env: list[bytes], *, ticks=(TICKS,), args=(b"codex",)):
        missing = Path(tempfile.mkdtemp(prefix="sc823-noproc-")) / "proc"
        self.assertFalse(missing.exists())
        sequence = list(ticks)
        reads: list[int] = []

        def read(pid):
            if pid != PID:
                raise ProcessLookupError(pid)
            reads.append(pid)
            value = sequence[min(len(reads) - 1, len(sequence) - 1)]
            if value is None:
                raise ProcessLookupError(pid)
            return process_identity.Process(value, 1, pid, False, "codex", 0)

        procargs: list[int] = []

        def args_and_env(pid):
            procargs.append(pid)
            return list(args), list(env)

        for patch in (
            mock.patch.object(process_identity, "DARWIN", True),
            mock.patch.object(shell_liveness, "PROC", missing),
            mock.patch.object(process_identity, "PROC", missing),
            mock.patch.object(process_identity, "read", side_effect=read),
            mock.patch.object(process_identity, "_darwin_args_and_env",
                              side_effect=args_and_env),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        return procargs


class DarwinMarkerReadTest(DarwinFixture, unittest.TestCase):
    def test_marked_cli_process_reads_tui_through_procargs(self):
        procargs = self.darwin([b"HOME=/x", b"SC_SEAT=tui"])
        self.assertTrue(process_identity.environ_has(PID, b"SC_SEAT=tui"))

        self.assertEqual(["tui"], wake_seat.live_process_seats("DEV7", snapshot(proc())))
        self.assertEqual(
            "tui",
            wake_seat.seat_of(
                "dev", "DEV7",
                lambda name: wake_seat.live_process_seats(name, snapshot(proc())),
            ),
        )
        self.assertIn(PID, procargs)

    def test_gui_and_unmarked_processes_are_not_cli(self):
        for env, expected in (([b"SC_SEAT=gui"], ["gui"]), ([b"PATH=/bin"], [None])):
            with self.subTest(env=env):
                self.darwin(env)
                seats = wake_seat.live_process_seats("dev7", snapshot(proc()))
                self.assertEqual(expected, seats)
                self.assertIsNone(
                    wake_seat.seat_of("dev", "dev7", lambda _name, s=seats: s)
                )

    def test_stale_recycled_and_unreadable_pids_answer_nothing(self):
        cases = {
            "stale ticks": (TICKS + 1,),
            "recycled mid-read": (TICKS, TICKS + 5),
            "exited": (None,),
        }
        for name, ticks in cases.items():
            with self.subTest(name):
                procargs = self.darwin([b"SC_SEAT=tui"], ticks=ticks)
                self.assertEqual([], wake_seat.live_process_seats("dev7", snapshot(proc())))
                if name != "recycled mid-read":
                    self.assertEqual([], procargs)  # never read an unverified pid

    def test_no_ticks_other_shell_and_bad_procargs_are_skipped(self):
        self.darwin([b"SC_SEAT=tui"])
        self.assertEqual([], wake_seat.live_process_seats(
            "dev7", snapshot(proc(ticks=None), proc(shortname="dev8"))))
        with mock.patch.object(process_identity, "_darwin_args_and_env",
                               side_effect=OSError(5, "invalid process argument data")):
            self.assertEqual([], wake_seat.live_process_seats("dev7", snapshot(proc())))
        self.assertEqual([], wake_seat.live_process_seats("dev7", {"supported": False}))


@unittest.skipIf(process_identity.DARWIN or not Path("/proc").is_dir(), "Linux /proc")
class LinuxMarkedChildTest(unittest.TestCase):
    def child(self, seat: str | None):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        if seat:
            env["SC_SEAT"] = seat
        process = subprocess.Popen(["sleep", "30"], env=env)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        deadline = time.monotonic() + 5
        while (ticks := shell_liveness._start_ticks(process.pid)) is None:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        # Wait until exec has replaced the forked image's environment.
        while process_identity.cmdline(process.pid)[:1] != ["sleep"]:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        return process.pid, ticks

    def test_actual_marked_children(self):
        for seat, expected in (("tui", ["tui"]), ("gui", ["gui"]), (None, [None])):
            with self.subTest(seat=seat):
                pid, ticks = self.child(seat)
                self.assertEqual(
                    expected,
                    wake_seat.live_process_seats("dev7", snapshot(proc(pid, ticks))),
                )

    def test_actual_child_with_stale_ticks_answers_nothing(self):
        pid, ticks = self.child("tui")
        self.assertEqual(
            [], wake_seat.live_process_seats("dev7", snapshot(proc(pid, ticks + 1)))
        )


class DarwinDefaultProbeEndToEndTest(DarwinFixture, unittest.TestCase):
    """The default probe (no injected seats) keeps a Darwin CLI dev's wake
    out of the browser, at delivery and at the launch edge."""

    def setUp(self):
        from test_sprint_message_delivery import apply_schema

        self.tmp = Path(tempfile.mkdtemp(prefix="sc823-db-"))
        self.db_path = self.tmp / "shell.db"
        con = sqlite3.connect(self.db_path)
        apply_schema(con)
        con.execute("INSERT INTO users (user_id,username) VALUES (1,'operator')")
        con.execute(
            "INSERT INTO shells (shell_id,display_name,shortname,flavor,"
            "system_prompt,user_id) VALUES (7,'Dev Seven','DEV7','dev','p',1)"
        )
        con.commit()
        con.close()
        self.con = sqlite3.connect(self.db_path)
        self.con.row_factory = sqlite3.Row
        self.addCleanup(self.con.close)

    def live(self, env: list[bytes]):
        self.darwin(env)
        patch = mock.patch.object(shell_liveness, "compute",
                                  return_value=snapshot(proc()))
        patch.start()
        self.addCleanup(patch.stop)

    def deliver(self):
        import sprint_message_delivery as delivery

        delivery.SprintMessageStore(self.con).send_to_shell(
            7, message_kind="notification", body="GitHub PR event: number=42.",
            idempotency_key="pr-transition:darwin:shell:7", declared_type="re-enter",
        )
        observed: list[str] = []
        outcome = delivery.SprintWakeDeliveryService(self.con).deliver_once(
            "darwin-worker",
            lambda chat, _prompt, _key: observed.append(chat) or "native-run",
        )
        return outcome, observed

    def test_darwin_cli_dev_wake_goes_to_inbox(self):
        self.live([b"SC_SEAT=tui"])
        outcome, observed = self.deliver()
        self.assertEqual("inbox", outcome.state)
        self.assertEqual([], observed)
        self.assertEqual(0, self.con.execute(
            "SELECT count(*) FROM conversations").fetchone()[0])
        self.assertEqual(1, self.con.execute(
            "SELECT count(*) FROM shell_messages WHERE to_shell_id=7").fetchone()[0])

    def test_darwin_gui_dev_wake_still_reaches_its_browser_chat(self):
        self.live([b"SC_SEAT=gui"])
        chat = "cv_" + "b" * 32
        self.con.execute(
            "INSERT INTO conversations (conversation_id,shell_id,owner_user_id,"
            "harness,worktree,state,creation_idempotency_key,creation_request_hash) "
            "VALUES (?,7,1,'codex','/fixture','idle','gui-k','gui-h')", (chat,))
        self.con.execute(
            "INSERT INTO active_shell_chats (shell_id,chat_id) VALUES (7,?)", (chat,))
        self.con.commit()
        outcome, observed = self.deliver()
        self.assertEqual("delivered", outcome.state)
        self.assertEqual([chat], observed)
        self.assertEqual(0, self.con.execute(
            "SELECT count(*) FROM shell_messages").fetchone()[0])

    def test_darwin_launch_guard_refuses_cli_dev_engine_wake(self):
        from conversation_launch import ConversationLaunchError, ConversationLaunchPreparer
        from test_conversation_launch import make_run

        self.darwin([b"SC_SEAT=tui"])
        worktree = self.tmp / ".sc-worktrees" / "dev7"
        worktree.mkdir(parents=True)
        chat = "cv_" + "a" * 32
        self.con.execute(
            "INSERT INTO conversations (conversation_id,shell_id,owner_user_id,"
            "harness,worktree,state,creation_idempotency_key,creation_request_hash) "
            "VALUES (?,7,1,'codex',?,'idle','k','h')", (chat, str(worktree)))
        self.con.execute(
            "INSERT INTO conversation_messages (message_id,conversation_id,"
            "sender_kind,sender_ref,message_kind,body,idempotency_key,"
            "request_hash,state) VALUES (8,?,'engine','sprint-runtime','prompt',"
            "'wake','t8','h8','queued')", (chat,))
        self.con.commit()
        prepared: list = []
        preparer = ConversationLaunchPreparer(
            self.db_path,
            prepare_launch=lambda **kw: prepared.append(kw),
            liveness=lambda: snapshot(proc()),
        )
        run = make_run(worktree)
        run = run.__class__(**{**run.__dict__, "shell_id": 7})
        with self.assertRaises(ConversationLaunchError) as refused:
            preparer(run)
        self.assertEqual(wake_seat.LAUNCH_REFUSAL, refused.exception.code)
        self.assertEqual([], prepared)


if __name__ == "__main__":
    unittest.main()
