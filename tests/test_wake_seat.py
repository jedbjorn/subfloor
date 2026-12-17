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
from types import SimpleNamespace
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


# ── Review follow-ups (#1919): lasting coverage for the reviewer's probes ──

import pytest  # noqa: E402

import db_driver  # noqa: E402
import run as run_mod  # noqa: E402
import run_wakes  # noqa: E402
import sprint_message_delivery as delivery  # noqa: E402
import sprint_runtime  # noqa: E402
from conversation_broker import BrokerStore  # noqa: E402
from conversation_launch import (  # noqa: E402
    ConversationLaunchError,
    ConversationLaunchPreparer,
)


@pytest.fixture
def wake_db(tmp_path, monkeypatch):
    from test_conversation_launch import apply_schema

    path = tmp_path / "wake.db"
    con = db_driver.connect(path)
    apply_schema(con)
    con.execute("INSERT INTO users(user_id,username) VALUES(1,'local')")
    con.executemany(
        "INSERT INTO shells(shell_id,display_name,shortname,flavor,system_prompt,"
        "user_id) VALUES(?,?,?,?,'',1)",
        [(1, "Dev", "DEV", "dev"), (2, "Admin", "ADM", "admin")],
    )
    con.commit()
    monkeypatch.setattr(run_mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(run_mod, "_configured_harness", lambda: "codex")
    seats: dict[str, list[str]] = {}
    monkeypatch.setattr(
        wake_seat, "live_process_seats",
        lambda name, snapshot=None: list(seats.get(name, [])),
    )
    yield path, con, seats
    con.close()


def _fact(con, key="engine-pr", body="PR fact", receiver=1):
    return delivery.SprintMessageStore(con).send_to_shell(
        receiver, message_kind="notification", idempotency_key=key, body=body
    )


def _engine_enqueue(path):
    """The runtime's own deliver: binds each turn's facts as it queues it."""
    return lambda *args, **kw: sprint_runtime.enqueue_conversation_turn(
        path, *args, **kw)


class WorkerStopped(BaseException):
    """The delivery worker dies mid-delivery; its lease stays held."""


def _deliver_to_browser(path, con):
    """GUI-time delivery: the engine opens a wake chat and queues the turn."""
    outcome = delivery.SprintWakeDeliveryService(con).deliver_once(
        "worker", _engine_enqueue(path)
    )
    assert outcome.state == "delivered"
    return BrokerStore(path)


def _preparer(path, prepare=None):
    return ConversationLaunchPreparer(
        path,
        prepare_launch=prepare or (lambda **_: pytest.fail("native launch prepared")),
        liveness=lambda: {"supported": True, "processes": []},
        liveness_retries=0,
    )


def _refuse(path, broker, prepare=None):
    run = broker.claim_next("broker")
    with pytest.raises(ConversationLaunchError) as refusal:
        _preparer(path, prepare)(run)
    broker.finish_run(run.run_id, "failed", error_code=refusal.value.code,
                      event_type="run.failed")
    return refusal.value


def _count(con, sql, *args):
    return con.execute(sql, args).fetchone()[0]


def test_cli_after_delivery_releases_only_the_unused_wake_chat(wake_db):
    path, con, seats = wake_db
    _fact(con)
    broker = _deliver_to_browser(path, con)
    seats["DEV"] = ["tui"]  # a terminal opened after the seat check

    refusal = _refuse(path, broker)
    assert refusal.code == wake_seat.LAUNCH_REFUSAL
    assert run_mod.browser_conversation_active(con, 1)
    run_wakes.reconcile(con)

    assert not run_mod.browser_conversation_active(con, 1)  # next `enter` is free
    assert _count(con, "SELECT count(*) FROM active_shell_chats") == 0
    assert [tuple(r) for r in con.execute("SELECT to_shell_id,body FROM shell_messages")] \
        == [(1, "PR fact")]
    assert _count(con, "SELECT count(*) FROM conversation_events WHERE "
                  "event_type='conversation.closed'") == 1


@pytest.mark.parametrize("taint", ["user_message", "preexisting_chat", "ran"])
def test_wake_chat_with_any_use_is_kept_open(wake_db, taint):
    path, con, seats = wake_db
    if taint == "preexisting_chat":
        con.execute(
            "INSERT INTO conversations (conversation_id,shell_id,owner_user_id,"
            "harness,worktree,state,creation_idempotency_key,creation_request_hash) "
            "VALUES ('cv_' || hex(randomblob(16)),1,1,'codex','/w','idle','user-chat','h')")
        con.execute("INSERT INTO active_shell_chats (shell_id,chat_id) SELECT 1,"
                    "conversation_id FROM conversations WHERE creation_idempotency_key='user-chat'")
        con.commit()
    _fact(con)
    broker = _deliver_to_browser(path, con)
    chat = con.execute("SELECT chat_id FROM active_shell_chats").fetchone()[0]
    if taint == "user_message":
        con.execute(
            "INSERT INTO conversation_messages (conversation_id,sender_kind,sender_ref,"
            "message_kind,body,idempotency_key,request_hash,state,completed_at) "
            "VALUES (?,'user','1','prompt','mine','u1','hu1','completed',"
            "datetime('now'))", (chat,))
        con.commit()
    seats["DEV"] = ["tui"]
    _refuse(path, broker)
    if taint == "ran":
        # A run that reached a harness process is use, whatever its outcome.
        con.execute("UPDATE conversation_runs SET started_at=datetime('now')")
        con.commit()
    run_wakes.reconcile(con)

    assert _count(con, "SELECT count(*) FROM shell_messages") == 1  # still inboxed
    assert _count(con, "SELECT count(*) FROM conversations WHERE conversation_id=? "
                  "AND state<>'closed'", chat) == 1


def test_terminal_opened_during_preparation_is_refused_at_dispatch(wake_db):
    from datetime import datetime, timedelta, timezone

    path, con, seats = wake_db
    _fact(con)
    broker = _deliver_to_browser(path, con)
    run = broker.claim_next("broker")
    worktree = run.worktree

    def prepare(**_):
        seats["DEV"] = ["tui"]
        return SimpleNamespace(cwd=worktree, archive_id=1)

    with pytest.raises(ConversationLaunchError) as refusal:
        _preparer(path, prepare)(run)
    assert refusal.value.code == wake_seat.LAUNCH_REFUSAL  # not SHELL_BUSY
    assert "at dispatch" in refusal.value.detail
    broker.finish_run(run.run_id, "failed", error_code=refusal.value.code,
                      event_type="run.failed")
    seats.clear()  # the terminal exits: still no replay
    now = datetime.now(timezone.utc)
    for later in (0, 16, 900):
        run_wakes.reconcile(con, now=now + timedelta(seconds=later))
    assert _count(con, "SELECT count(*) FROM conversation_messages") == 1
    assert _count(con, "SELECT count(*) FROM shell_messages") == 1


def test_shared_batch_routing_is_decided_once(wake_db):
    from datetime import datetime, timedelta, timezone

    path, con, seats = wake_db
    _fact(con, key="run-101-terminal", body="First result")
    _fact(con, key="run-102-terminal", body="Second result")
    broker = _deliver_to_browser(path, con)
    run = broker.claim_next("broker")
    broker.finish_run(run.run_id, "failed", error_code="SHELL_BUSY", event_type="run.failed")
    now = datetime.now(timezone.utc)
    probes = []
    run_wakes.reconcile(con, now=now, process_seats=lambda n: probes.append(n) or [])
    assert len(probes) == 1  # one probe for the whole turn
    answers = iter([["tui"], []])
    run_wakes.reconcile(con, now=now + timedelta(seconds=16),
                        process_seats=lambda _n: next(answers))
    assert next(answers) == []  # the second answer was never asked for
    assert _count(con, "SELECT count(*) FROM conversation_messages") == 1
    assert sorted(r[0] for r in con.execute("SELECT body FROM shell_messages")) == [
        "First result", "Second result"]
    assert _count(con, "SELECT count(*) FROM engine_wake_receipts "
                  "WHERE settled_at IS NULL") == 0


def test_inbox_handoff_ignores_a_client_row_with_a_matching_key(wake_db):
    _, con, _ = wake_db
    con.execute("INSERT INTO shell_messages (from_shell_id,to_shell_id,kind,body,"
                "dedupe_key) VALUES (1,1,'shell','unrelated','wake-inbox:engine-pr')")
    con.commit()
    fact = _fact(con, receiver=2)
    outcome = delivery.SprintWakeDeliveryService(con).deliver_once(
        "worker", lambda *_: pytest.fail("browser queued"))
    assert outcome.state == "inbox"
    assert [tuple(r) for r in con.execute(
        "SELECT to_shell_id,body FROM shell_messages ORDER BY message_id")] == [
        (1, "unrelated"), (2, "PR fact")]
    with db_driver.write_transaction(con, "test.repeat"):
        assert wake_seat.divert_to_inbox_in_transaction(
            con, [fact.message_id], "admin") == []  # exactly once
    assert _count(con, "SELECT count(*) FROM shell_messages") == 2


@pytest.mark.parametrize(
    ("shell_id", "seat", "inboxed"),
    [(1, "tui", True), (2, None, True), (1, "gui", False), (1, None, False)],
)
def test_named_watch_uses_ledger_routing(wake_db, monkeypatch, capsys, shell_id,
                                          seat, inboxed):
    import job
    import runs

    path, con, _ = wake_db
    store = runs.RunStore(con, path.parent)
    rows = []
    monkeypatch.setattr(job, "SC_API_TOKEN", "token")
    monkeypatch.setattr(job, "SC_API_BASE", "test-double")
    monkeypatch.setattr(job.project_root, "invocation_cwd", lambda: path.parent)
    monkeypatch.setattr(job, "_api", lambda _m, _e, data: rows.append(
        store.register(shell_id, data)) or rows[-1])
    monkeypatch.setattr(job, "_detach_supervisor", lambda *_: SimpleNamespace(pid=0))
    monkeypatch.setattr(job, "_await_supervisor", lambda *_: True)
    if seat:
        monkeypatch.setenv("SC_SEAT", seat)
    else:
        monkeypatch.delenv("SC_SEAT", raising=False)

    job.cmd_watch(SimpleNamespace(form="timer", after=30, label=None))
    out = capsys.readouterr().out
    done = store.terminal(rows[0]["run_id"], shell_id, {
        "state": "done", "exit_code": 0, "finished_at": "2026-10-04T10:00:00Z"})

    assert bool(rows[0]["inbox_only"]) is inboxed
    assert (done["message_id"] is None) is inboxed
    assert done["inbox_message_id"]
    assert ("goes to your inbox" in out) is inboxed
    assert ("it wakes you once" in out) is (not inboxed)


def _queue_user_turn(con, chat, body="mine"):
    message = con.execute(
        "INSERT INTO conversation_messages (conversation_id,sender_kind,sender_ref,"
        "message_kind,body,idempotency_key,request_hash,state) "
        "VALUES (?,'user','1','prompt',?,'u-queued','hq','queued')", (chat, body)
    ).lastrowid
    con.execute("INSERT INTO conversation_outbox (conversation_id,message_id) "
                "VALUES (?,?)", (chat, message))
    con.commit()


@pytest.mark.parametrize("user_turn", [False, True])
def test_later_engine_turns_route_with_the_refused_one(wake_db, user_turn):
    """Every undispatched engine fact queued in the chat goes to the inbox
    once with the refused turn; a user's queued turn is never touched."""
    path, con, seats = wake_db
    _fact(con, key="pr-first", body="First PR fact")
    _fact(con, key="pr-second", body="Second PR fact")
    broker = _deliver_to_browser(path, con)
    chat = con.execute("SELECT chat_id FROM active_shell_chats").fetchone()[0]
    assert _count(con, "SELECT count(*) FROM conversation_messages") == 2
    if user_turn:
        _queue_user_turn(con, chat)
    seats["DEV"] = ["tui"]

    assert _refuse(path, broker).code == wake_seat.LAUNCH_REFUSAL
    run_wakes.reconcile(con)
    run_wakes.reconcile(con)

    assert sorted(r[0] for r in con.execute("SELECT body FROM shell_messages")) == [
        "First PR fact", "Second PR fact"]
    assert _count(con, "SELECT count(*) FROM engine_wake_receipts "
                  "WHERE settled_at IS NULL") == 0
    assert con.execute("SELECT state FROM conversation_messages WHERE body LIKE "
                       "'%Second PR fact%'").fetchone()[0] == "cancelled"
    if user_turn:
        # The FnB's own message stays queued in a chat that stays open.
        assert run_mod.browser_conversation_active(con, 1)
        assert tuple(con.execute(
            "SELECT m.state,o.state FROM conversation_messages m JOIN "
            "conversation_outbox o USING (message_id) WHERE m.body='mine'"
        ).fetchone()) == ("queued", "pending")
    else:
        assert broker.claim_next("broker") is None
        assert not run_mod.browser_conversation_active(con, 1)


def _crash_after(path, con, stage, now, *, turns=1, resolve_hook=None):
    """A worker that stops at ``stage`` of a GUI-time delivery, lease held.

    The real ``deliver_once`` runs; the worker dies before queueing a turn
    (``chat``) or right after the engine's own enqueue of its last turn.
    """
    service = delivery.SprintWakeDeliveryService(con, now=lambda: now)
    if resolve_hook is not None:
        resolve = service._resolve_conversation
        service._resolve_conversation = lambda lease: (resolve_hook(lease),
                                                       resolve(lease))[1]
    queued = []

    def deliver(*args, **kw):
        if stage == "chat":
            raise WorkerStopped
        queued.append(_engine_enqueue(path)(*args, **kw))
        if len(queued) == turns:
            raise WorkerStopped
        return queued[-1]

    with pytest.raises(WorkerStopped):
        service.deliver_once("before-crash", deliver)
    if stage == "claimed":
        assert BrokerStore(path).claim_next("broker") is not None
    return con.execute("SELECT conversation_id FROM conversations").fetchone()[0]


@pytest.mark.parametrize("stage", ["chat", "enqueued"])
def test_lease_recovery_to_cli_withdraws_what_never_dispatched(wake_db, stage):
    from datetime import datetime, timedelta, timezone

    path, con, seats = wake_db
    _fact(con)
    now = datetime.now(timezone.utc)
    chat = _crash_after(path, con, stage, now)
    seats["DEV"] = ["tui"]
    recovery = delivery.SprintWakeDeliveryService(
        con, now=lambda: now + timedelta(seconds=61))

    outcome = recovery.deliver_once("after-crash", lambda *_: pytest.fail("enqueued"))

    assert outcome.state == "inbox"
    assert [r[0] for r in con.execute("SELECT body FROM shell_messages")] == ["PR fact"]
    assert BrokerStore(path).claim_next("broker") is None
    run_wakes.reconcile(con)
    assert _count(con, "SELECT count(*) FROM shell_messages") == 1
    assert _count(con, "SELECT count(*) FROM conversation_messages "
                  "WHERE state<>'cancelled'") == 0
    assert con.execute("SELECT state FROM conversations WHERE conversation_id=?",
                       (chat,)).fetchone()[0] == "closed"
    assert not run_mod.browser_conversation_active(con, 1)
    assert recovery.claim_next("again") is None


def test_lease_recovery_to_cli_preserves_a_claimed_turn(wake_db):
    """A broker already holds the turn: that delivery stands, nothing is
    replayed or inboxed twice, and its receipt is left for reconciliation."""
    from datetime import datetime, timedelta, timezone

    path, con, seats = wake_db
    fact = _fact(con)
    now = datetime.now(timezone.utc)
    chat = _crash_after(path, con, "claimed", now)
    seats["DEV"] = ["tui"]
    recovery = delivery.SprintWakeDeliveryService(
        con, now=lambda: now + timedelta(seconds=61))

    recovery.deliver_once("after-crash", lambda *_: pytest.fail("enqueued"))

    assert _count(con, "SELECT count(*) FROM shell_messages") == 0
    assert con.execute("SELECT state FROM conversation_outbox").fetchone()[0] == "dispatched"
    assert con.execute("SELECT state FROM conversation_messages").fetchone()[0] != "cancelled"
    assert con.execute("SELECT settled_at IS NULL FROM engine_wake_receipts "
                       "WHERE message_id=?", (fact.message_id,)).fetchone()[0] == 1
    assert con.execute("SELECT delivered_at IS NOT NULL FROM wake_message "
                       "WHERE message_id=?", (fact.message_id,)).fetchone()[0] == 1
    assert con.execute("SELECT state FROM sprint_wake_outbox WHERE wake_id=?",
                       (fact.wake_id,)).fetchone()[0] == "delivered"
    assert con.execute("SELECT state FROM conversations WHERE conversation_id=?",
                       (chat,)).fetchone()[0] != "closed"
    assert recovery.claim_next("again") is None


def test_lease_recovery_for_gui_recipient_reuses_the_queued_turn(wake_db):
    from datetime import datetime, timedelta, timezone

    path, con, seats = wake_db
    _fact(con)
    now = datetime.now(timezone.utc)
    chat = _crash_after(path, con, "enqueued", now)
    seats["DEV"] = ["gui"]
    recovery = delivery.SprintWakeDeliveryService(
        con, now=lambda: now + timedelta(seconds=61))

    outcome = recovery.deliver_once(
        "after-crash",
        lambda *args: sprint_runtime.enqueue_conversation_turn(path, *args))

    assert outcome.state == "delivered"
    assert _count(con, "SELECT count(*) FROM shell_messages") == 0
    assert _count(con, "SELECT count(*) FROM conversation_messages") == 1
    assert BrokerStore(path).claim_next("broker").conversation_id == chat


def test_enqueue_binds_the_turns_facts_atomically(wake_db):
    path, con, _ = wake_db
    fact = _fact(con)
    service = delivery.SprintWakeDeliveryService(con)
    lease = service.claim_next("w")
    chat = service._resolve_conversation(lease)

    ref = sprint_runtime.enqueue_conversation_turn(
        path, chat, lease.prompts[0], lease.idempotency_key,
        wake_message_ids=lease.turn_message_ids[0])

    assert [tuple(r) for r in con.execute(
        "SELECT message_id,conversation_message_id FROM engine_wake_receipts")] == [
        (fact.message_id, int(ref.split(":")[1]))]
    # One transaction: a turn whose facts can't all be bound is not queued,
    # and no fact is bound to a turn that was not queued.
    late = _fact(con, key="late", body="Late fact")
    with pytest.raises(Exception):
        sprint_runtime.enqueue_conversation_turn(
            path, chat, "prompt", "late-key",
            wake_message_ids=(late.message_id, 999999))
    assert _count(con, "SELECT count(*) FROM conversation_messages "
                  "WHERE idempotency_key='late-key'") == 0
    assert _count(con, "SELECT count(*) FROM engine_wake_receipts "
                  "WHERE message_id=?", late.message_id) == 0


def test_recovery_keeps_the_facts_a_finished_turn_carried(wake_db, tmp_path):
    """A turn that already ran keeps exactly its own fact; a newer fact
    claimed into the recovered lease goes to the inbox, not the other way."""
    import json
    from datetime import datetime, timedelta, timezone

    import active_chat_registry
    from conversation_adapters import NativeTurn

    path, con, seats = wake_db
    _fact(con, key="pr-red", body="First PR is red")
    now = datetime.now(timezone.utc)
    _crash_after(path, con, "enqueued", now)
    broker = BrokerStore(path)
    turn = broker.claim_next("broker")
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": turn.body}) + "\n")
    broker.mark_starting(turn.run_id, "broker")
    broker.mark_native_started(turn.run_id, "broker", NativeTurn(
        turn.harness, "session", "run", turn.worktree,
        metadata={"transcript_path": str(transcript), "transcript_offset": 0}))
    assert broker.finish_run(turn.run_id, "succeeded", event_type="run.completed")
    with db_driver.write_transaction(con, "test.close_idle_browser"):
        assert active_chat_registry.close_active(con, 1)
    seats["DEV"] = ["tui"]
    _fact(con, key="pr-merged", body="Second PR was merged")
    recovery = delivery.SprintWakeDeliveryService(
        con, now=lambda: now + timedelta(seconds=61))

    assert recovery.deliver_once(
        "after-crash", lambda *_a, **_k: pytest.fail("replayed")).state == "inbox"
    run_wakes.reconcile(con)

    assert recovery.deliver_once(
        "after-crash", lambda *_a, **_k: pytest.fail("replayed")) is None
    assert [r[0] for r in con.execute("SELECT body FROM shell_messages")] == [
        "Second PR was merged"]
    assert _count(con, "SELECT count(*) FROM engine_wake_receipts "
                  "WHERE settled_at IS NULL") == 0
    assert _count(con, "SELECT count(*) FROM conversation_messages") == 1


def test_refusal_carries_to_a_turn_queued_by_a_stopped_worker(wake_db):
    from datetime import datetime, timedelta, timezone

    path, con, seats = wake_db
    _fact(con, key="pr-red", body="First PR is red")
    _fact(con, key="pr-merged", body="Second PR was merged")
    now = datetime.now(timezone.utc)
    _crash_after(path, con, "enqueued", now, turns=2,
                 resolve_hook=lambda _lease: seats.__setitem__("DEV", ["tui"]))
    broker = BrokerStore(path)
    assert _refuse(path, broker).code == wake_seat.LAUNCH_REFUSAL
    seats.clear()  # the terminal exits before reconciliation
    run_wakes.reconcile(con)
    recovery = delivery.SprintWakeDeliveryService(
        con, now=lambda: now + timedelta(seconds=61))
    recovery.deliver_once("after-crash", _engine_enqueue(path))
    run_wakes.reconcile(con)

    assert [r[0] for r in con.execute("SELECT body FROM shell_messages "
                                      "ORDER BY message_id")] == [
        "First PR is red", "Second PR was merged"]
    assert broker.claim_next("broker") is None
    assert not run_mod.browser_conversation_active(con, 1)


def _run_turn(path, tmp_path, *, consumed):
    """The broker runs the queued wake turn to its end."""
    import json

    from conversation_adapters import NativeTurn

    broker = BrokerStore(path)
    turn = broker.claim_next("broker")
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        json.dumps({"type": "user", "message": turn.body}) + "\n" if consumed else "")
    broker.mark_starting(turn.run_id, "broker")
    broker.mark_native_started(turn.run_id, "broker", NativeTurn(
        turn.harness, "session", "run", turn.worktree,
        metadata={"transcript_path": str(transcript), "transcript_offset": 0}))
    if consumed:
        assert broker.finish_run(turn.run_id, "succeeded", event_type="run.completed")
    else:
        assert broker.finish_run(turn.run_id, "failed", error_code="HARNESS_EXITED",
                                 event_type="run.failed")


@pytest.mark.parametrize("outcome", ["consumed", "blocked"])
@pytest.mark.parametrize("seat", ["tui", "gui"])
def test_fact_settled_by_a_stopped_workers_turn_is_never_sent_again(
        wake_db, tmp_path, outcome, seat):
    """Reconcile settles the turn's receipt before the expired lease is
    recovered; recovery (CLI or GUI) treats the fact as delivered, and the
    next wake after the terminal exits carries only the new fact."""
    from datetime import datetime, timedelta, timezone

    import active_chat_registry

    path, con, seats = wake_db
    first = _fact(con, key="pr-red", body="First PR is red")
    now = datetime.now(timezone.utc)
    _crash_after(path, con, "enqueued", now)
    _run_turn(path, tmp_path, consumed=outcome == "consumed")
    run_wakes.reconcile(con)  # the pulse reconciles before it recovers leases
    receipt = con.execute("SELECT settled_at,blocked_reason FROM engine_wake_receipts "
                          "WHERE message_id=?", (first.message_id,)).fetchone()
    assert receipt["settled_at"]
    assert (receipt["blocked_reason"] is None) is (outcome == "consumed")
    with db_driver.write_transaction(con, "test.close_idle_browser"):
        active_chat_registry.close_active(con, 1)
    seats["DEV"] = [seat]
    if seat == "gui":  # the new fact joins the recovered lease itself
        _fact(con, key="pr-merged", body="Second PR was merged")
    recovery = delivery.SprintWakeDeliveryService(
        con, now=lambda: now + timedelta(seconds=61))

    # The runtime drains every claimable wake in one pulse.
    states = []
    while (result := recovery.deliver_once("after-crash", _engine_enqueue(path))):
        states.append(result.state)
    assert states == (["inbox"] if seat == "tui" else ["delivered", "delivered"])
    if seat == "tui":
        assert _count(con, "SELECT count(*) FROM shell_messages") == 0
        seats.clear()  # back in the browser
        _fact(con, key="pr-merged", body="Second PR was merged")
        assert recovery.deliver_once("worker", _engine_enqueue(path)).state == "delivered"

    queued = [r[0] for r in con.execute(
        "SELECT body FROM conversation_messages WHERE state='queued'")]
    assert len(queued) == 1 and "Second PR was merged" in queued[0]
    assert "First PR is red" not in queued[0]
    assert con.execute("SELECT delivered_at IS NOT NULL FROM wake_message "
                       "WHERE message_id=?", (first.message_id,)).fetchone()[0] == 1
    assert tuple(con.execute("SELECT settled_at,blocked_reason FROM engine_wake_receipts "
                             "WHERE message_id=?", (first.message_id,)).fetchone()) \
        == tuple(receipt)  # consumed vs blocked evidence is kept
    assert _count(con, "SELECT count(*) FROM shell_messages") == 0
    assert recovery.deliver_once("again", _engine_enqueue(path)) is None


@pytest.mark.parametrize("seat", ["tui", "gui"])
def test_busy_retry_queued_by_a_dead_worker(wake_db, monkeypatch, seat):
    """The retry turn and the move of its receipts commit together; a proven
    live terminal withdraws the unclaimed retry and inboxes the fact once,
    while a GUI recipient keeps its legitimate retry."""
    from datetime import datetime, timedelta, timezone

    path, con, seats = wake_db
    fact = _fact(con, key="pr-green", body="PR green")
    broker = _deliver_to_browser(path, con)
    run = broker.claim_next("broker")
    broker.finish_run(run.run_id, "failed", error_code="SHELL_BUSY",
                      event_type="run.failed")
    now = datetime.now(timezone.utc)
    run_wakes.reconcile(con, now=now)
    enqueue = sprint_runtime.enqueue_conversation_turn

    def enqueue_then_die(*args, **kwargs):
        enqueue(*args, **kwargs)
        raise WorkerStopped

    with monkeypatch.context() as patch:
        patch.setattr(sprint_runtime, "enqueue_conversation_turn", enqueue_then_die)
        with pytest.raises(WorkerStopped):
            run_wakes.reconcile(con, now=now + timedelta(seconds=16))
    retry = con.execute("SELECT max(message_id) FROM conversation_messages").fetchone()[0]
    assert tuple(con.execute(
        "SELECT conversation_message_id,retry_at,busy_attempts FROM engine_wake_receipts "
        "WHERE message_id=?", (fact.message_id,)).fetchone()) == (retry, None, 1)
    seats["DEV"] = [seat]
    run_wakes.reconcile(con, now=now + timedelta(seconds=17))
    run_wakes.reconcile(con, now=now + timedelta(seconds=18))
    seats.clear()

    if seat == "tui":
        assert [r[0] for r in con.execute("SELECT body FROM shell_messages")] == [
            "PR green"]
        assert broker.claim_next("broker") is None
    else:
        assert _count(con, "SELECT count(*) FROM shell_messages") == 0
        assert broker.claim_next("broker").message_id == retry


@pytest.mark.parametrize("seat", ["gui", "tui"])
def test_recovery_enqueues_only_facts_no_turn_owns(wake_db, tmp_path, seat):
    """A stopped worker queued A and B; A was consumed, B still waits; N is
    new. Recovery gives only N a new turn: GUI keeps B's own turn, a late
    CLI withdraws it and inboxes B and N once; A is never sent again."""
    from datetime import datetime, timedelta, timezone

    path, con, seats = wake_db
    a = _fact(con, key="pr-a", body="Fact A")
    b = _fact(con, key="pr-b", body="Fact B")
    now = datetime.now(timezone.utc)
    _crash_after(path, con, "enqueued", now, turns=2)
    _run_turn(path, tmp_path, consumed=True)  # the broker consumes A's turn
    run_wakes.reconcile(con)
    n = _fact(con, key="pr-n", body="Fact N")
    seats["DEV"] = [seat]
    recovery = delivery.SprintWakeDeliveryService(
        con, now=lambda: now + timedelta(seconds=61))
    while recovery.deliver_once("after-crash", _engine_enqueue(path)):
        pass
    run_wakes.reconcile(con)

    def turns_carrying(fact):
        return _count(con, "SELECT count(*) FROM conversation_messages "
                      "WHERE body LIKE ?", f"%wake_message #{fact.message_id} %")

    assert turns_carrying(a) == 1
    assert turns_carrying(b) == 1
    inbox = sorted(r[0] for r in con.execute("SELECT body FROM shell_messages"))
    if seat == "gui":
        assert turns_carrying(n) == 1
        assert inbox == []
        queued = [r[0] for r in con.execute(
            "SELECT body FROM conversation_messages WHERE state='queued' "
            "ORDER BY message_id")]
        assert len(queued) == 2 and "Fact B" in queued[0] and "Fact N" in queued[1]
    else:
        assert turns_carrying(n) == 0
        assert inbox == ["Fact B", "Fact N"]
        assert BrokerStore(path).claim_next("broker") is None
    assert _count(con, "SELECT count(*) FROM wake_message "
                  "WHERE delivered_at IS NULL") == 0
    assert recovery.deliver_once("again", _engine_enqueue(path)) is None


def test_lease_recovery_keeps_a_busy_retry_as_the_owner(wake_db, monkeypatch):
    """The first turn met SHELL_BUSY after its worker died; the pulse queues
    the retry before recovering the lease. Recovery leaves the retry as the
    fact's owner, and a later terminal routes it to the inbox once."""
    from datetime import datetime, timedelta, timezone

    path, con, seats = wake_db
    fact = _fact(con, key="pr-green", body="PR green")
    now = datetime.now(timezone.utc)
    _crash_after(path, con, "enqueued", now)
    broker = BrokerStore(path)
    first = broker.claim_next("broker")
    broker.finish_run(first.run_id, "failed", error_code="SHELL_BUSY",
                      event_type="run.failed")
    run_wakes.reconcile(con, now=now)
    run_wakes.reconcile(con, now=now + timedelta(seconds=16))  # queues the retry
    retry = con.execute("SELECT conversation_message_id FROM engine_wake_receipts "
                        "WHERE message_id=?", (fact.message_id,)).fetchone()[0]
    assert retry != first.message_id
    recovery = delivery.SprintWakeDeliveryService(
        con, now=lambda: now + timedelta(seconds=61))
    while recovery.deliver_once("after-crash", _engine_enqueue(path)):
        pass

    assert con.execute("SELECT conversation_message_id FROM engine_wake_receipts "
                       "WHERE message_id=?", (fact.message_id,)).fetchone()[0] == retry
    assert _count(con, "SELECT count(*) FROM conversation_messages") == 2
    seats["DEV"] = ["tui"]
    run_wakes.reconcile(con, now=now + timedelta(seconds=62))
    assert [r[0] for r in con.execute("SELECT body FROM shell_messages")] == ["PR green"]
    assert broker.claim_next("broker") is None


def test_receipt_owner_only_moves_forward_while_open(wake_db):
    _, con, _ = wake_db
    fact = _fact(con)
    chat = con.execute(
        "INSERT INTO conversations (conversation_id,shell_id,owner_user_id,harness,"
        "worktree,creation_idempotency_key,creation_request_hash) VALUES "
        "('cv_owner',1,1,'codex','/w','owner','h') RETURNING conversation_id"
    ).fetchone()[0]
    turns = [con.execute(
        "INSERT INTO conversation_messages (conversation_id,sender_kind,sender_ref,"
        "message_kind,body,idempotency_key,request_hash,state) VALUES "
        "(?,'engine','sprint-runtime','prompt','b',?,'h','queued') RETURNING message_id",
        (chat, f"k{i}")).fetchone()[0] for i in range(3)]
    con.commit()

    def bind(turn):
        with db_driver.write_transaction(con, "test.bind"):
            run_wakes.record_enqueue_in_transaction(
                con, fact.message_id, f"conversation-message:{turn}")
        return con.execute("SELECT conversation_message_id FROM engine_wake_receipts "
                           "WHERE message_id=?", (fact.message_id,)).fetchone()[0]

    assert bind(turns[1]) == turns[1]
    assert bind(turns[0]) == turns[1]  # a replayed older binding is ignored
    assert bind(turns[2]) == turns[2]  # a newer (retry) owner takes over
    con.execute("UPDATE engine_wake_receipts SET settled_at=datetime('now')")
    con.commit()
    assert bind(turns[1]) == turns[2]  # a settled owner never changes


@pytest.mark.parametrize("retries", [1, 2])
@pytest.mark.parametrize("taint", [None, "user_message", "started"])
def test_chat_whose_busy_turns_were_superseded_is_released(wake_db, retries, taint):
    """Each SHELL_BUSY turn that never reached a process hands its receipt to
    a retry of the same prompt. When a terminal then takes the shell, the
    retry is withdrawn, the fact inboxed once, and the unused chat released,
    unless anything shows real use."""
    from datetime import datetime, timedelta, timezone

    path, con, seats = wake_db
    _fact(con, key="pr-green", body="PR green")
    broker = _deliver_to_browser(path, con)
    now = datetime.now(timezone.utc)
    clock = 0
    for _attempt in range(retries):
        run = broker.claim_next("broker")
        broker.finish_run(run.run_id, "failed", error_code="SHELL_BUSY",
                          event_type="run.failed")
        run_wakes.reconcile(con, now=now + timedelta(seconds=clock))
        clock += 400  # past any rung of the busy ladder: the retry is queued
        run_wakes.reconcile(con, now=now + timedelta(seconds=clock))
    assert _count(con, "SELECT count(*) FROM conversation_messages") == retries + 1
    chat = con.execute("SELECT chat_id FROM active_shell_chats").fetchone()[0]
    if taint == "user_message":
        con.execute(
            "INSERT INTO conversation_messages (conversation_id,sender_kind,sender_ref,"
            "message_kind,body,idempotency_key,request_hash,state,completed_at) "
            "VALUES (?,'user','1','prompt','mine','u1','hu1','completed',"
            "datetime('now'))", (chat,))
    if taint == "started":
        con.execute("UPDATE conversation_runs SET started_at=datetime('now') "
                    "WHERE run_id=(SELECT min(run_id) FROM conversation_runs)")
    con.commit()
    seats["DEV"] = ["tui"]

    run_wakes.reconcile(con, now=now + timedelta(seconds=clock + 1))
    seats.clear()

    assert [r[0] for r in con.execute("SELECT body FROM shell_messages")] == ["PR green"]
    assert broker.claim_next("broker") is None
    assert run_mod.browser_conversation_active(con, 1) is (taint is not None)


def _operator_prompt_behind_refusal(path, con, seats, *, error_code=None):
    import conversation_routes

    _fact(con)
    worker = delivery.SprintWakeDeliveryService(con)
    resolve = worker._resolve_conversation
    worker._resolve_conversation = lambda lease: (
        seats.__setitem__("DEV", ["tui"]), resolve(lease))[1]
    assert worker.deliver_once("worker", _engine_enqueue(path)).state == "delivered"
    chat = con.execute("SELECT chat_id FROM active_shell_chats").fetchone()[0]
    conversation_routes._create_message(
        con, {"user_id": 1}, chat, {"Idempotency-Key": "manual"},
        {"text": "Finish the audit"})
    broker = BrokerStore(path)
    if error_code is None:
        assert _refuse(path, broker).code == wake_seat.LAUNCH_REFUSAL
    else:
        run = broker.claim_next("broker")
        broker.finish_run(run.run_id, "failed", error_code=error_code,
                          event_type="run.failed")
    return broker, chat


def _manual_state(con):
    return tuple(con.execute(
        "SELECT c.state,m.state,o.state FROM conversations c "
        "JOIN conversation_messages m USING (conversation_id) "
        "JOIN conversation_outbox o USING (message_id) "
        "WHERE m.body='Finish the audit'").fetchone())


def test_operator_prompt_behind_cli_refusal_dispatches_once_the_terminal_exits(
        wake_db):
    path, con, seats = wake_db
    broker, _chat = _operator_prompt_behind_refusal(path, con, seats)

    run_wakes.reconcile(con)  # the terminal is still live: no contention
    assert [r[0] for r in con.execute("SELECT body FROM shell_messages")] == ["PR fact"]
    assert _manual_state(con) == ("error", "queued", "pending")
    assert broker.claim_next("broker") is None

    seats.clear()  # the terminal exits; a later pulse restores dispatch
    run_wakes.reconcile(con)
    manual = broker.claim_next("broker")
    assert manual is not None and manual.body == "Finish the audit"
    assert _count(con, "SELECT count(*) FROM shell_messages") == 1


@pytest.mark.parametrize("control", ["other_error", "stopped"])
def test_operator_prompt_restore_leaves_other_errors_and_stops_alone(
        wake_db, control):
    path, con, seats = wake_db
    broker, chat = _operator_prompt_behind_refusal(
        path, con, seats,
        error_code="HARNESS_ROUTE_MISMATCH" if control == "other_error" else None)
    if control == "stopped":
        # The operator withdrew their prompt (Stop): nothing is to dispatch.
        con.execute("UPDATE conversation_outbox SET state='cancelled',claim_owner=NULL,"
                    "claimed_at=NULL,lease_expires_at=NULL WHERE state='pending'")
        con.execute("UPDATE conversation_messages SET state='cancelled',"
                    "completed_at=datetime('now') WHERE state='queued'")
        con.commit()
    seats.clear()
    run_wakes.reconcile(con)
    assert con.execute("SELECT state FROM conversations WHERE conversation_id=?",
                       (chat,)).fetchone()[0] == "error"
    assert broker.claim_next("broker") is None


from test_sprint_message_delivery import SprintMessageCase  # noqa: E402


class MixedScopeCliLeaseTest(SprintMessageCase):
    """A CLI reviewer's wake holding paused Sprint backlog plus an engine fact."""

    def service(self):
        return delivery.SprintWakeDeliveryService(
            self.con, process_seats=lambda name: ["tui"] if name == "REV1" else []
        )

    def test_paused_backlog_stays_pending_and_fact_goes_to_inbox_once(self):
        scoped = self.send("review-backlog", to_participant_id=self.reviewer_id)
        self.con.execute("UPDATE sprints SET lifecycle='paused' WHERE sprint_id=?",
                         (self.sprint_id,))
        self.con.commit()
        fact = _fact(self.con, receiver=2)
        self.assertEqual(fact.wake_id, scoped.wake_id)
        sent = []

        outcome = self.service().deliver_once("w", lambda *a: sent.append(a))

        self.assertEqual("inbox", outcome.state)
        self.assertEqual([], sent)
        self.assertEqual(["PR fact"], [r[0] for r in self.con.execute(
            "SELECT body FROM shell_messages WHERE to_shell_id=2")])
        self.assertEqual(("pending", None), tuple(self.con.execute(
            "SELECT w.state,m.delivered_at FROM wake_message m JOIN "
            "sprint_wake_messages j USING(message_id) JOIN sprint_wake_outbox w "
            "USING(wake_id) WHERE m.message_id=?", (scoped.message_id,)).fetchone()))
        # Paused: nothing claimable, nothing retried, nothing re-inboxed.
        self.assertIsNone(self.service().deliver_once("w", lambda *a: sent.append(a)))

        self.con.execute("UPDATE sprints SET lifecycle='armed' WHERE sprint_id=?",
                         (self.sprint_id,))
        self.con.commit()
        resumed = self.service().deliver_once(
            "w", lambda chat, prompt, _k: sent.append(prompt) or "native")
        self.assertEqual("delivered", resumed.state)
        self.assertEqual(1, len(sent))
        self.assertIn("body for review-backlog", sent[0])
        self.assertNotIn("PR fact", sent[0])
        self.assertEqual(1, self.con.execute(
            "SELECT count(*) FROM shell_messages WHERE to_shell_id=2").fetchone()[0])

    def test_gui_shell_route_holds_paused_backlog_until_resume(self):
        scoped = self.send("review-backlog", to_participant_id=self.reviewer_id)
        self.con.execute("UPDATE sprints SET lifecycle='paused' WHERE sprint_id=?",
                         (self.sprint_id,))
        self.con.commit()
        _fact(self.con, receiver=2)
        sent = []
        gui = delivery.SprintWakeDeliveryService(self.con, process_seats=lambda _n: [])

        outcome = gui.deliver_once(
            "w", lambda chat, prompt, _k: sent.append(prompt) or "native")

        self.assertEqual("delivered", outcome.state)
        self.assertEqual(1, len(sent))
        self.assertIn("PR fact", sent[0])
        self.assertNotIn("review-backlog", sent[0])
        self.assertIsNone(self.con.execute(
            "SELECT delivered_at FROM wake_message WHERE message_id=?",
            (scoped.message_id,)).fetchone()[0])
        self.assertIsNone(gui.claim_next("still-paused"))
        self.con.execute("UPDATE sprints SET lifecycle='armed' WHERE sprint_id=?",
                         (self.sprint_id,))
        self.con.commit()
        resumed = gui.claim_next("resumed")
        self.assertEqual((scoped.message_id,), resumed.message_ids)
        self.assertEqual(self.sprint_id, resumed.sprint_id)

    def test_armed_sprint_route_keeps_sprint_delivery(self):
        self.send("armed-review", to_participant_id=self.reviewer_id)
        _fact(self.con, receiver=2)
        sent = []
        outcome = self.service().deliver_once(
            "w", lambda chat, prompt, _k: sent.append(prompt) or "native")
        self.assertEqual("delivered", outcome.state)
        self.assertTrue(sent)
        self.assertEqual(0, self.con.execute(
            "SELECT count(*) FROM shell_messages WHERE to_shell_id=2").fetchone()[0])


class MixedSprintRouteRecoveryTest(SprintMessageCase):
    """An armed Sprint developer's wake holds a scoped actionable notification
    and an engine job result; the worker dies after queueing a turn. Recovery
    keeps the Sprint route's own turn keys and prompts (idempotent enqueue),
    so no fact is queued twice, whichever arrived first."""

    def recover(self, *, job_first: bool, stop_after: int):
        import tempfile

        from runs import RunStore

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "wake.db"
        con = db_driver.connect(path)
        self.addCleanup(con.close)
        self.con.backup(con)
        store = RunStore(con, engine=Path(temp.name) / "engine")

        def job():
            run = store.register(1, {"kind": "job", "registration_key": "gui-job",
                                     "argv": ["true"], "cwd": temp.name,
                                     "label": "Job completion"})
            store.terminal(run["run_id"], 1, {"state": "done", "exit_code": 0,
                                              "finished_at": "2026-12-17T10:00:00Z"})

        def scoped():
            delivery.SprintMessageStore(con).send(
                self.sprint_id, to_participant_id=self.developer_id,
                from_participant_id=self.planner_id, work_unit_id=self.unit_id,
                message_kind="notification", body="body for scoped-action",
                actionable=True, declared_type="re-enter",
                idempotency_key="scoped-action")

        for send in ((job, scoped) if job_first else (scoped, job)):
            send()
        runtime = sprint_runtime.SprintRuntimeService(path)
        enqueue = sprint_runtime.enqueue_conversation_turn
        calls = []

        def die_after(*args, **kwargs):
            ref = enqueue(*args, **kwargs)
            calls.append(ref)
            if len(calls) == stop_after:
                raise WorkerStopped
            return ref

        with mock.patch.object(sprint_runtime, "enqueue_conversation_turn", die_after):
            with self.assertRaises(WorkerStopped):
                runtime._deliver_wakes(con)
        before = {tuple(r) for r in con.execute(
            "SELECT idempotency_key,body FROM conversation_messages")}
        with db_driver.write_transaction(con, "test.elapsed"):
            con.execute("UPDATE sprint_wake_outbox SET lease_expires_at="
                        "datetime('now','-1 second') WHERE state='delivering'")
        self.assertTrue(runtime._deliver_wakes(con))
        after = {tuple(r) for r in con.execute(
            "SELECT idempotency_key,body FROM conversation_messages")}
        return path, con, before, after

    def test_recovered_sprint_route_queues_each_turn_once(self):
        for job_first in (False, True):
            for stop_after in (1, 2):
                with self.subTest(job_first=job_first, stop_after=stop_after):
                    path, con, before, after = self.recover(
                        job_first=job_first, stop_after=stop_after)
                    self.assertEqual(stop_after, len(before))
                    self.assertLessEqual(before, after)  # same keys, same prompts
                    self.assertEqual(2, len(after))
                    self.assertEqual(1, sum("body for scoped-action" in body
                                            for _key, body in after))
                    self.assertEqual(1, sum("Job completion" in body
                                            for _key, body in after))
                    temp = Path(str(path)).parent
                    _run_turn(path, temp, consumed=True)
                    _run_turn(path, temp, consumed=True)
                    self.assertIsNone(BrokerStore(path).claim_next("broker"))


class ShellTurnOwnershipAcrossRouteChangeTest(SprintMessageCase):
    """An armed Sprint developer's shell-only PR fact was queued (receipt bound)
    before its worker died; a scoped actionable Sprint message then arrives.
    Recovery keeps the PR fact with its earlier turn, whether that turn is
    still queued or already consumed, and gives the scoped message one turn
    of its own, even when recovery itself crashes between claim and finish."""

    def scenario(self, *, owner: str, crash_in_recovery: bool):
        import json
        import tempfile

        from conversation_adapters import NativeTurn

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "wake.db"
        con = db_driver.connect(path)
        self.addCleanup(con.close)
        self.con.backup(con)
        store = delivery.SprintMessageStore(con)
        store.send_to_shell(1, message_kind="notification",
                            idempotency_key="direct-pr", body="First PR green")
        runtime = sprint_runtime.SprintRuntimeService(path)
        enqueue = sprint_runtime.enqueue_conversation_turn

        def enqueue_then_die(*args, **kwargs):
            enqueue(*args, **kwargs)
            raise WorkerStopped

        with mock.patch.object(sprint_runtime, "enqueue_conversation_turn",
                               enqueue_then_die):
            with self.assertRaises(WorkerStopped):
                runtime._deliver_wakes(con)
        broker = BrokerStore(path)
        if owner == "consumed":
            turn = broker.claim_next("broker")
            transcript = Path(temp.name) / "transcript.jsonl"
            transcript.write_text(json.dumps({"type": "user", "message": turn.body}) + "\n")
            broker.mark_starting(turn.run_id, "broker")
            broker.mark_native_started(turn.run_id, "broker", NativeTurn(
                turn.harness, "session", "run", turn.worktree,
                metadata={"transcript_path": str(transcript), "transcript_offset": 0}))
            self.assertTrue(broker.finish_run(turn.run_id, "succeeded",
                                              event_type="run.completed"))
            run_wakes.reconcile(con)
        store.send(self.sprint_id, to_participant_id=self.developer_id,
                   from_participant_id=self.planner_id, work_unit_id=self.unit_id,
                   message_kind="notification", body="Scoped action", actionable=True,
                   declared_type="re-enter", idempotency_key="late-scoped-action")

        def expire():
            with db_driver.write_transaction(con, "test.elapsed"):
                con.execute("UPDATE sprint_wake_outbox SET lease_expires_at="
                            "datetime('now','-1 second') WHERE state='delivering'")

        expire()
        if crash_in_recovery:
            with mock.patch.object(delivery.SprintWakeDeliveryService,
                                   "_route_cli_recipient", side_effect=WorkerStopped):
                with self.assertRaises(WorkerStopped):
                    runtime._deliver_wakes(con)
            expire()
        self.assertTrue(runtime._deliver_wakes(con))
        return path, con, broker

    def test_shell_fact_keeps_its_turn_when_a_scoped_message_arrives(self):
        for owner in ("queued", "consumed"):
            for crash_in_recovery in (False, True):
                with self.subTest(owner=owner, crash_in_recovery=crash_in_recovery):
                    path, con, broker = self.scenario(
                        owner=owner, crash_in_recovery=crash_in_recovery)

                    def turns(text):
                        return con.execute(
                            "SELECT count(*) FROM conversation_messages WHERE body LIKE ?",
                            (f"%{text}%",)).fetchone()[0]

                    self.assertEqual(1, turns("First PR green"))
                    self.assertEqual(1, turns("Scoped action"))
                    self.assertEqual(0, con.execute(
                        "SELECT count(*) FROM wake_message WHERE delivered_at IS NULL"
                    ).fetchone()[0])
                    self.assertEqual(0, con.execute(
                        "SELECT count(*) FROM sprint_wake_outbox "
                        "WHERE state IN ('pending','delivering')").fetchone()[0])
                    bodies = []
                    while (claimed := broker.claim_next("broker")) is not None:
                        bodies.append(claimed.body)
                        broker.finish_run(claimed.run_id, "failed",
                                          error_code="TEST_DONE", event_type="run.failed")
                        con.execute("UPDATE conversations SET state='queued' WHERE "
                                    "state='error' AND conversation_id IN (SELECT "
                                    "conversation_id FROM conversation_outbox "
                                    "WHERE state='pending')")
                        con.commit()
                    expected = (["First PR green", "Scoped action"]
                                if owner == "queued" else ["Scoped action"])
                    self.assertEqual(len(expected), len(bodies))
                    for text, body in zip(expected, bodies):
                        self.assertIn(text, body)
                    self.assertFalse(any("First PR green" in b for b in bodies[1:]))
