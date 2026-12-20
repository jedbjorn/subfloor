"""Browser turns use the canonical shell launch path before native dispatch."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / ".super-coder"
sys.path.insert(0, str(ENGINE / "scripts"))
sys.path.insert(0, str(ENGINE / "api"))

import route_bindings  # noqa: E402
import run as run_mod  # noqa: E402
import shell_liveness
from conversation_boot import BootDirective  # noqa: E402
from conversation_broker import BrokerRun  # noqa: E402
from conversation_launch import (  # noqa: E402
    ConversationLaunchError,
    ConversationLaunchPreparer,
)


def apply_schema(con: sqlite3.Connection) -> None:
    con.executescript((ENGINE / "schema.sql").read_text())
    for migration in sorted((ENGINE / "migrations").glob("*.sql")):
        con.executescript(migration.read_text())


def make_run(
    worktree: Path,
    *,
    conversation_id: str = "cv_" + "a" * 32,
    harness: str = "codex",
    model: str | None = "gpt-test",
    session_before: str | None = None,
) -> BrokerRun:
    return BrokerRun(
        run_id=7,
        conversation_id=conversation_id,
        message_id=8,
        shell_id=1,
        harness=harness,
        provider="openai",
        model=model,
        effort="high",
        worktree=worktree,
        title="A chat",
        body="Do the work",
        session_before=session_before,
        session_after=None,
        runner_ref=None,
        state="leased",
    )


def harness_default_binding(harness: str = "kimi") -> dict:
    binding = {
        "contract_version": 2,
        "control_state": "harness-default",
        "harness": harness,
        "requested_model": None,
        "provider_model": None,
        "requested_effort": None,
        "effective_effort": None,
        "native_variant_id": None,
        "transport": "native-default",
        "catalogue_generation": None,
        "evidence_digest": None,
        "selector_binding": None,
        "adapter_metadata": {},
    }
    route_bindings.validate_v2_binding(binding)
    return binding


def controlled_opencode_binding() -> dict:
    binding = {
        "contract_version": 2,
        "control_state": "controlled",
        "harness": "opencode",
        "requested_model": "openai/gpt-test",
        "provider_model": "openai/gpt-test",
        "requested_effort": "high",
        "effective_effort": "high",
        "native_variant_id": "high",
        "transport": "opencode-route-agent",
        "catalogue_generation": "a" * 32,
        "evidence_digest": "b" * 64,
        "selector_binding": {"kind": "exact-model"},
        "adapter_metadata": {"variant_options": {"reasoningEffort": "high"}},
    }
    route_bindings.validate_v2_binding(binding)
    return binding


def test_bound_headless_route_preserves_harness_default_nulls() -> None:
    binding = harness_default_binding()
    route = run_mod.resolve_bound_headless_route(
        harness="kimi",
        model=None,
        effort=None,
        binding=binding,
        binding_digest=route_bindings.digest_json(binding),
    )

    assert route.harness == "kimi"
    assert route.model is None
    assert route.effort is None


def test_bound_headless_route_uses_exact_controlled_native_variant() -> None:
    binding = controlled_opencode_binding()
    route = run_mod.resolve_bound_headless_route(
        harness="opencode",
        model="openai/gpt-test",
        effort="high",
        binding=binding,
        binding_digest=route_bindings.digest_json(binding),
    )

    assert route.model == "openai/gpt-test"
    assert route.effort == binding["native_variant_id"] == "high"


@pytest.fixture
def launch_case():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        db_path = root / "shell.db"
        con = sqlite3.connect(db_path)
        apply_schema(con)
        con.execute(
            "INSERT INTO users (user_id,username,is_active) VALUES (1,'operator',1)"
        )
        con.execute(
            "INSERT INTO shells "
            "(shell_id,display_name,shortname,flavor,system_prompt,user_id) "
            "VALUES (1,'Dev','dev','dev','prompt',1)"
        )
        con.execute(
            "INSERT INTO conversations "
            "(conversation_id,shell_id,owner_user_id,harness,provider,model,"
            "effort,worktree,state,creation_idempotency_key,"
            "creation_request_hash) "
            "VALUES (?,1,1,'codex','openai','gpt-test','high',"
            "?,'idle','normal-create','normal-hash')",
            ("cv_" + "a" * 32, str(root / ".sc-worktrees" / "dev")),
        )
        con.commit()
        con.close()
        worktree = root / ".sc-worktrees" / "dev"
        worktree.mkdir(parents=True)
        yield db_path, worktree


def test_preparer_returns_canonical_environment_and_archive(launch_case):
    db_path, worktree = launch_case
    called = []

    def prepare(**kwargs):
        called.append(kwargs)
        return SimpleNamespace(
            cwd=str(worktree),
            archive_id=42,
            harness="codex",
            model="gpt-test",
            effort="high",
            env={"SC_API_TOKEN": "shell-token", "MARKER": "prepared"},
            boot_content="immutable boot bytes",
        )

    preparer = ConversationLaunchPreparer(
        db_path,
        prepare_launch=prepare,
        liveness=lambda: {"supported": True, "processes": []},
    )
    context, archive_id = preparer(make_run(worktree))

    assert archive_id == 42
    assert context.worktree == worktree
    assert context.env["SC_API_TOKEN"] == "shell-token"
    assert context.env["SC_CONVERSATION_SURFACE"] == "browser"
    assert context.conversation_id == "cv_" + "a" * 32
    assert context.boot_content == "immutable boot bytes"
    assert not hasattr(context, "execution_prefix")
    assert context.permission_mode == "unrestricted"
    assert called == [{
        "shell_id": 1,
        "harness": "codex",
        "model": "gpt-test",
        "effort": "high",
        "headless_prompt": "Do the work",
        "conversation_owned": True,
        "boot": BootDirective(
            conversation_id="cv_" + "a" * 32,
            phase="start",
        ),
    }]


@pytest.mark.parametrize("surface", ["browser", "sprint"])
def test_recovery_withholds_maintenance_paths_without_a_view_wrapper(
    launch_case, monkeypatch, surface
):
    """Decision #427: recovery rebuilds identity and environment only.

    No view is preflighted and nothing wraps the harness argv; the one
    surviving environment guard still withholds the main checkout's engine and
    root paths from an ordinary shell, even when the broker inherited them.
    """
    db_path, worktree = launch_case
    con = sqlite3.connect(db_path)
    con.execute("UPDATE shells SET api_key='canonical-token' WHERE shell_id=1")
    con.commit()
    con.close()
    monkeypatch.setattr(run_mod, "shell_work_dir", lambda *_: worktree)
    monkeypatch.setattr(run_mod.ports_mod, "resolve", lambda: {"port": 8837})
    monkeypatch.setenv("SC_ROOT", "/spoofed/root")
    monkeypatch.setenv("SC_ENGINE_DIR", "/spoofed/engine")
    preparer = ConversationLaunchPreparer(db_path)
    monkeypatch.setattr(preparer, "_conversation_surface", lambda _: surface)

    context = preparer.recovery(make_run(worktree))

    assert not hasattr(context, "execution_prefix")
    assert context.env["SC_API_TOKEN"] == "canonical-token"
    assert context.env["TMPDIR"] == context.env["TMP"] == context.env["TEMP"]
    assert context.env["SC_CONVERSATION_SURFACE"] == surface
    assert "SC_ROOT" not in context.env
    assert "SC_ENGINE_DIR" not in context.env
    assert "SC_EXECUTION_VIEW" not in context.env


def test_recovery_admin_receives_maintenance_paths(launch_case, monkeypatch):
    db_path, worktree = launch_case
    con = sqlite3.connect(db_path)
    con.execute(
        "UPDATE shells SET flavor='admin',api_key='canonical-token' "
        "WHERE shell_id=1"
    )
    con.commit()
    con.close()
    monkeypatch.setattr(run_mod, "shell_work_dir", lambda *_: worktree)
    monkeypatch.setattr(run_mod.ports_mod, "resolve", lambda: {"port": 8837})

    context = ConversationLaunchPreparer(db_path).recovery(make_run(worktree))

    assert context.env["SC_ROOT"] == str(run_mod.REPO_ROOT)
    assert context.env["SC_ENGINE_DIR"] == str(run_mod.ENGINE)
    assert "SC_EXECUTION_VIEW" not in context.env


def test_preparer_marks_a_resume_turn_with_the_resume_phase(launch_case):
    db_path, worktree = launch_case
    called = []
    preparer = ConversationLaunchPreparer(
        db_path,
        prepare_launch=lambda **kwargs: called.append(kwargs) or SimpleNamespace(
            cwd=str(worktree),
            archive_id=42,
            harness="codex",
            model="gpt-test",
            effort="high",
            env={},
        ),
        liveness=lambda: {"supported": True, "processes": []},
    )
    preparer(make_run(worktree, session_before="native-session-1"))
    assert called[0]["boot"] == BootDirective(
        conversation_id="cv_" + "a" * 32,
        phase="resume",
    )


def test_preexisting_null_model_chat_refuses_turn_and_preserves_row(launch_case):
    db_path, worktree = launch_case
    conversation_id = "cv_" + "a" * 32
    con = sqlite3.connect(db_path)
    con.execute(
        "DELETE FROM conversations WHERE conversation_id=?", (conversation_id,)
    )
    con.execute(
        "INSERT INTO conversations "
        "(conversation_id,shell_id,owner_user_id,harness,provider,model,"
        "effort,worktree,state,creation_idempotency_key,creation_request_hash) "
        "VALUES (?,1,1,'kimi','kimi',NULL,'high',?,'idle',"
        "'legacy-null-create','legacy-null-hash')",
        (conversation_id, str(worktree)),
    )
    con.commit()
    con.close()

    adapter = {
        "harness": "kimi",
        "headless": {
            "launch": ["kimi", "--prompt", "{prompt}"],
            "model_flag": "--model",
            "effort": {"flag": "--effort"},
        },
    }

    def prepare(**kwargs):
        try:
            run_mod.resolve_headless_route(
                harness=kwargs["harness"],
                adapter=adapter,
                flavor_model=None,
                model=kwargs["model"],
                effort=kwargs["effort"],
            )
        except ValueError as exc:
            raise run_mod.LaunchError(str(exc)) from exc
        raise AssertionError("a legacy NULL route must not become dispatchable")

    preparer = ConversationLaunchPreparer(
        db_path,
        prepare_launch=prepare,
        liveness=lambda: {"supported": True, "processes": []},
    )
    with pytest.raises(ConversationLaunchError) as caught:
        preparer(make_run(worktree, harness="kimi", model=None))

    assert caught.value.code == "CONVERSATION_LAUNCH_REFUSED"
    assert caught.value.detail == (
        "harness 'kimi' cannot resolve a model: no model was supplied and no "
        "flavor default exists for it; supply an explicit model"
    )
    con = sqlite3.connect(db_path)
    try:
        assert con.execute(
            "SELECT harness,provider,model,state FROM conversations "
            "WHERE conversation_id=?",
            (conversation_id,),
        ).fetchone() == ("kimi", "kimi", None, "idle")
        assert con.execute(
            "SELECT COUNT(*) FROM conversation_runs WHERE conversation_id=?",
            (conversation_id,),
        ).fetchone()[0] == 0
    finally:
        con.close()


def test_preparer_refuses_a_cli_process_holding_the_shell(launch_case):
    db_path, worktree = launch_case
    called = False

    def prepare(**_kwargs):
        nonlocal called
        called = True

    preparer = ConversationLaunchPreparer(
        db_path,
        prepare_launch=prepare,
        liveness=lambda: {
            "supported": True,
            "processes": [{
                "pid": 99,
                "shortname": "dev",
                "orphaned": False,
                "claimed": False,
            }],
        },
        liveness_retries=0,
    )
    with pytest.raises(ConversationLaunchError) as caught:
        preparer(make_run(worktree))

    assert caught.value.code == "SHELL_BUSY"
    assert not called


def browser_snapshot(*sessions: dict) -> dict:
    # Unit B's shape, built by hand: one browser-owned pid per entry.
    return {
        "supported": True,
        "processes": [
            {
                "pid": session["pid"],
                "shortname": "dev",
                "orphaned": False,
                "claimed": True,
                "browser_conversation": session["conversation_id"],
                "lingering": session.get("lingering", True),
            }
            for session in sessions
        ],
        "browser_sessions": {"dev": list(sessions)},
    }


def test_preparer_waits_on_its_own_lingering_browser_process(
    launch_case, monkeypatch
):
    """Two print-mode processes on one native session file is the hazard:
    the chat's own lingering turn refuses with SHELL_LINGERING, never
    SHELL_BUSY, and never dispatches over it."""
    db_path, worktree = launch_case
    called = False

    def prepare(**_kwargs):
        nonlocal called
        called = True

    monkeypatch.setattr(
        shell_liveness, "session_state", lambda shortname, snap: "browser"
    )
    preparer = ConversationLaunchPreparer(
        db_path,
        prepare_launch=prepare,
        liveness=lambda: browser_snapshot(
            {"pid": 4242, "conversation_id": "cv_" + "a" * 32, "lingering": True}
        ),
        liveness_retries=0,
    )
    with pytest.raises(ConversationLaunchError) as caught:
        preparer(make_run(worktree))

    assert caught.value.code == "SHELL_LINGERING"
    assert "pid 4242" in caught.value.detail
    assert "Stop" in caught.value.detail
    assert not called


def test_preparer_names_a_foreign_browser_chat_holding_the_shell(
    launch_case, monkeypatch
):
    db_path, worktree = launch_case
    called = False

    def prepare(**_kwargs):
        nonlocal called
        called = True

    monkeypatch.setattr(
        shell_liveness, "session_state", lambda shortname, snap: "browser"
    )
    holder = "cv_" + "b" * 32
    preparer = ConversationLaunchPreparer(
        db_path,
        prepare_launch=prepare,
        liveness=lambda: browser_snapshot(
            {"pid": 4242, "conversation_id": holder, "lingering": True}
        ),
        liveness_retries=0,
    )
    with pytest.raises(ConversationLaunchError) as caught:
        preparer(make_run(worktree))

    assert caught.value.code == "SHELL_BUSY"
    assert holder in caught.value.detail
    assert "pid 4242" in caught.value.detail
    assert not called


def test_preparer_refuses_an_admin_cli_process_at_the_repo_root(launch_case):
    db_path, worktree = launch_case
    con = sqlite3.connect(db_path)
    con.execute("UPDATE shells SET flavor='admin' WHERE shell_id=1")
    con.commit()
    con.close()
    preparer = ConversationLaunchPreparer(
        db_path,
        prepare_launch=lambda **_: None,
        liveness=lambda: {
            "supported": True,
            "processes": [],
            "admin_root_pids": [99],
        },
        liveness_retries=0,
    )
    with pytest.raises(ConversationLaunchError) as caught:
        preparer(make_run(worktree))
    assert caught.value.code == "SHELL_BUSY"


def test_preparer_rejects_route_or_worktree_drift(launch_case):
    db_path, worktree = launch_case
    other = worktree.parent / "other"
    other.mkdir()
    preparer = ConversationLaunchPreparer(
        db_path,
        prepare_launch=lambda **_: SimpleNamespace(
            cwd=str(other),
            archive_id=42,
            harness="codex",
            model="gpt-test",
            effort="high",
            env={},
        ),
        liveness=lambda: {"supported": True, "processes": []},
    )
    with pytest.raises(ConversationLaunchError) as caught:
        preparer(make_run(worktree))
    assert caught.value.code == "HARNESS_WORKTREE_MISMATCH"


def test_preparer_rechecks_liveness_after_canonical_preparation(launch_case):
    db_path, worktree = launch_case
    snapshots = iter((
        {"supported": True, "processes": []},
        {
            "supported": True,
            "processes": [{
                "pid": 100,
                "shortname": "dev",
                "orphaned": False,
                "claimed": False,
            }],
        },
    ))
    preparer = ConversationLaunchPreparer(
        db_path,
        prepare_launch=lambda **_: SimpleNamespace(
            cwd=str(worktree),
            archive_id=42,
            harness="codex",
            model="gpt-test",
            effort="high",
            env={},
        ),
        liveness=lambda: next(snapshots),
        liveness_retries=0,
    )
    with pytest.raises(ConversationLaunchError) as caught:
        preparer(make_run(worktree))
    assert caught.value.code == "SHELL_BUSY"


def test_preparer_waits_for_a_prior_browser_process_to_exit(launch_case):
    db_path, worktree = launch_case
    busy = {
        "supported": True,
        "processes": [{
            "pid": 100,
            "shortname": "dev",
            "orphaned": False,
            "claimed": True,
        }],
    }
    clear = {"supported": True, "processes": []}
    snapshots = iter((busy, clear, clear))
    sleeps = []
    preparer = ConversationLaunchPreparer(
        db_path,
        prepare_launch=lambda **_: SimpleNamespace(
            cwd=str(worktree),
            archive_id=42,
            harness="codex",
            model="gpt-test",
            effort="high",
            env={},
        ),
        liveness=lambda: next(snapshots),
        liveness_retries=1,
        liveness_delay=0.05,
        sleep=sleeps.append,
    )

    context, archive_id = preparer(make_run(worktree))

    assert context.worktree == worktree
    assert archive_id == 42
    assert sleeps == [0.05]


def test_idle_chat_refusal_explains_the_cli_handoff(launch_case, monkeypatch):
    db_path, _ = launch_case
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    monkeypatch.setattr(run_mod, "open_db", lambda: con)
    monkeypatch.setenv("RENDER_ONLY", "1")
    monkeypatch.setenv("SC_USER", "operator")
    monkeypatch.setattr(sys, "argv", ["run.py", "dev"])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)

    with pytest.raises(SystemExit) as caught:
        run_mod.main()

    message = str(caught.value)
    assert "shell 'dev': Browser chat is open." in message
    assert "idle chat counts" in message
    assert "ordinary chat" in message
    assert "Chats" in message and "choose Close" in message
    assert "Sprint-managed chats do not offer Close" in message
    assert "Interface" not in message


def test_cli_launch_is_reserved_until_the_browser_chat_is_ended(launch_case):
    db_path, worktree = launch_case
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        assert run_mod.browser_conversation_active(con, 1)
        assert not run_mod.browser_conversation_active(con, 999)
        assert [
            (shell["shortname"], shell["browser_active"])
            for shell in run_mod.list_shells(con, 1)
        ] == [("dev", True)]
        con.execute(
            "UPDATE conversations SET state='closed',closed_at=datetime('now') "
            "WHERE shell_id=1"
        )
        con.commit()
        assert not run_mod.browser_conversation_active(con, 1)
        assert [
            (shell["shortname"], shell["browser_active"])
            for shell in run_mod.list_shells(con, 1)
        ] == [("dev", False)]
    finally:
        con.close()


# ── Decision #424: an engine wake never becomes a browser turn for CLI ─────


def _queue_turn(db_path: Path, *, sender_kind: str, sender_ref: str) -> None:
    """The broker run's trigger message (message_id 8 in make_run)."""
    con = sqlite3.connect(db_path)
    con.execute(
        "INSERT INTO conversation_messages "
        "(message_id,conversation_id,sender_kind,sender_ref,message_kind,body,"
        "idempotency_key,request_hash,state) "
        "VALUES (8,?,?,?,'prompt','Wake-message delivery.','turn-8','hash-8','queued')",
        ("cv_" + "a" * 32, sender_kind, sender_ref),
    )
    con.commit()
    con.close()


def _recording_prepare(worktree: Path, called: list):
    def prepare(**kwargs):
        called.append(kwargs)
        return SimpleNamespace(
            cwd=str(worktree), archive_id=42, harness="codex", model="gpt-test",
            effort="high", env={}, boot_content=None,
        )
    return prepare


def _marked_liveness(pid_seat: dict[str, str]):
    """A liveness snapshot whose single process carries one SC_SEAT marker."""
    import wake_seat

    def seats(shortname, snapshot=None):
        return [pid_seat[shortname]] if shortname in pid_seat else []

    return seats, wake_seat


@pytest.mark.parametrize(
    ("flavor", "live_seats", "seat"),
    [("admin", {}, "admin"), ("dev", {"dev": "tui"}, "tui")],
)
def test_engine_wake_turn_for_cli_recipient_is_refused_before_any_process(
    launch_case, monkeypatch, flavor, live_seats, seat
):
    db_path, worktree = launch_case
    con = sqlite3.connect(db_path)
    con.execute("UPDATE shells SET flavor=? WHERE shell_id=1", (flavor,))
    con.commit()
    con.close()
    _queue_turn(db_path, sender_kind="engine", sender_ref="sprint-runtime")
    seats, wake_seat = _marked_liveness(live_seats)
    monkeypatch.setattr(wake_seat, "live_process_seats", seats)
    # The service's own environment is not seat evidence.
    monkeypatch.setenv("SC_SEAT", "gui")
    called: list = []
    preparer = ConversationLaunchPreparer(
        db_path,
        prepare_launch=_recording_prepare(worktree, called),
        liveness=lambda: {"supported": True, "processes": []},
    )

    with pytest.raises(ConversationLaunchError) as refused:
        preparer(make_run(worktree))

    assert refused.value.code == wake_seat.LAUNCH_REFUSAL
    assert f"({seat} seat)" in refused.value.detail
    assert called == []  # nothing prepared, nothing launched


@pytest.mark.parametrize(
    ("sender_kind", "sender_ref", "code"),
    [
        ("engine", "sprint-runtime", "CLI_SEAT_WAKE"),
        # Normal dispatch is unchanged: the FnB's turn still meets SHELL_BUSY.
        ("user", "1", "SHELL_BUSY"),
    ],
)
def test_terminal_seen_by_the_generic_slot_wait_refuses_an_engine_wake(
    launch_case, monkeypatch, sender_kind, sender_ref, code
):
    """A terminal that opens while the slot wait drains is judged on the very
    snapshot that shows it: an engine wake is a seat refusal (inbox), never a
    SHELL_BUSY retry that would boot a browser turn once the terminal exits."""
    import shell_liveness

    db_path, worktree = launch_case
    _queue_turn(db_path, sender_kind=sender_kind, sender_ref=sender_ref)
    live: dict[str, str] = {}
    seats, wake_seat = _marked_liveness(live)
    monkeypatch.setattr(wake_seat, "live_process_seats", seats)
    monkeypatch.setattr(
        shell_liveness, "session_state", lambda _name, snap: snap["state"]
    )
    snapshots = []

    def liveness():
        snapshots.append(
            {"supported": True, "processes": [],
             "state": "busy" if live else "orphan"}
        )
        return snapshots[-1]

    called: list = []
    preparer = ConversationLaunchPreparer(
        db_path,
        prepare_launch=_recording_prepare(worktree, called),
        liveness=liveness,
        liveness_retries=1,
        # The terminal opens between two scans of the generic wait.
        sleep=lambda _delay: live.setdefault("dev", "tui"),
    )

    with pytest.raises(ConversationLaunchError) as refused:
        preparer(make_run(worktree))

    assert refused.value.code == code
    assert len(snapshots) == 2
    assert called == []


@pytest.mark.parametrize(
    ("sender_kind", "sender_ref", "live_seats"),
    [
        # GUI positive control: the same engine wake for a GUI-seat dev.
        ("engine", "sprint-runtime", {"dev": "gui"}),
        # A dormant dev (no live process) keeps genuine headless delivery.
        ("engine", "sprint-runtime", {}),
        # The FnB typing in the browser is never refused by the wake guard.
        ("user", "1", {"dev": "tui"}),
    ],
)
def test_wake_guard_leaves_gui_dormant_and_fnb_turns_alone(
    launch_case, monkeypatch, sender_kind, sender_ref, live_seats
):
    db_path, worktree = launch_case
    _queue_turn(db_path, sender_kind=sender_kind, sender_ref=sender_ref)
    seats, wake_seat = _marked_liveness(live_seats)
    monkeypatch.setattr(wake_seat, "live_process_seats", seats)
    monkeypatch.setenv("SC_SEAT", "tui")
    called: list = []
    preparer = ConversationLaunchPreparer(
        db_path,
        prepare_launch=_recording_prepare(worktree, called),
        liveness=lambda: {"supported": True, "processes": []},
    )

    _context, archive_id = preparer(make_run(worktree))

    assert archive_id == 42
    assert len(called) == 1
