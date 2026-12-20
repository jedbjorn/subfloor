"""Synthetic native stores. No harness process, real home or provider access."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import threading
import time
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / ".super-coder" / "scripts")
)

import conversation_retention as policy
import db_driver
import instance_state
import native_session_retention as native
import pytest
import runs
from test_conversation_retention import CHAT, FRESH, NOW, message, seed, terminal_run
from test_conversation_schema import MIGRATIONS, apply_schema

BIRTH = policy.cutoff(NOW)
VERSIONS = {
    "claude": "2.1.322",
    "codex": "0.155.1",
    "kimi": "0.33.0",
    "vibe": "2.22.0",
    "opencode": "1.18.9",
}


def stores_at(path, identity="synthetic-instance"):
    path.mkdir(mode=0o700)
    return native.NativeStores(instance_state.InstanceState(identity, path))


@pytest.fixture
def floor(tmp_path):
    with closing(db_driver.connect(tmp_path / "engine.db")) as engine:
        apply_schema(engine)
        seed(engine)
        yield engine, stores_at(tmp_path / "private-instance")


def native_artifact(home: Path, harness: str, ref: str) -> Path:
    relative = {
        "claude": f"projects/-synthetic/{ref}.jsonl",
        "codex": f"sessions/2026/11/20/rollout-2026-11-20T12-00-00-{ref}.jsonl",
        "kimi": f"sessions/wd_synthetic/{ref}/state.json",
        "vibe": f"logs/session/{ref}/meta.json",
        "opencode": "opencode/opencode.db",
    }[harness]
    path = home / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    if harness == "opencode":
        with closing(sqlite3.connect(path)) as con:
            con.executescript(
                "CREATE TABLE session(id TEXT PRIMARY KEY,parent_id TEXT); CREATE TABLE message(id TEXT,content TEXT);"
            )
            con.execute("INSERT INTO session VALUES(?,NULL)", (ref,))
            con.execute("INSERT INTO session VALUES('child',?)", (ref,))
            con.execute(
                "INSERT INTO message VALUES('child','synthetic transcript content')"
            )
            con.commit()
    elif harness == "vibe":
        path.write_text(json.dumps({"session_id": ref, "start_time": BIRTH.isoformat()}))
    else:
        path.write_text("synthetic transcript content")
    return path


def allocate(
    stores, harness, ref, *, birth=BIRTH, surface="terminal", owner="launch-id"
):
    store_id = stores.allocate(harness, VERSIONS[harness], surface, owner, now=birth)
    with stores.lease(
        store_id,
        harness=harness,
        version=VERSIONS[harness],
        surface=surface,
        owner_ref=owner,
        now=birth,
    ) as lease:
        path = (
            write_birth(lease.path, harness, ref, birth, VERSIONS[harness])
            if harness == "vibe" else native_artifact(lease.path, harness, ref)
        )
        stores.bind(lease, ref, path, created_at=birth, now=birth)
    return store_id, path


@pytest.mark.parametrize("harness", VERSIONS)
def test_interrupted_first_index_open_can_retry(floor, monkeypatch, harness):
    engine, stores = floor
    original = native._sqlite_at
    failed = False

    @contextmanager
    def fail_first_open(parent, name, *, read_only):
        nonlocal failed
        if not failed:
            failed = True
            assert os.stat(name, dir_fd=parent).st_size == 0
            raise OSError("synthetic failure after first file creation")
        with original(parent, name, read_only=read_only) as con:
            yield con

    monkeypatch.setattr(native, "_sqlite_at", fail_first_open)
    with pytest.raises(OSError, match="synthetic failure"):
        stores.allocate(harness, VERSIONS[harness], "terminal", "launch", now=BIRTH)

    _, path = allocate(stores, harness, "retry")
    assert stores.sweep(engine, now=NOW)["removed"] == 1
    assert not path.exists()


@pytest.mark.parametrize("harness", VERSIONS)
def test_exact_owned_store_family_removed_at_inclusive_utc_boundary(
    floor, tmp_path, harness
):
    engine, stores = floor
    ref = "session-owned"
    owned, path = allocate(stores, harness, ref)
    family = stores.root / owned
    # All family data shares the age of its earliest content, including nested
    # subagents, archives, native indexes and DB WAL sidecars.
    nested = family / "subagents" / "nested" / "conversation.jsonl"
    nested.parent.mkdir(parents=True)
    nested.write_text("nested transcript")
    (family / "session-index.jsonl").write_text("index contains conversation title")
    (family / "opencode.db-wal").write_text("sidecar")
    shared = native_artifact(tmp_path / "shared-home", harness, ref)
    foreign = stores_at(tmp_path / "other-instance", "other-instance")
    _, foreign_path = allocate(foreign, harness, ref)
    _, fresh = allocate(
        stores, harness, "session-fresh", birth=BIRTH + timedelta(seconds=1)
    )
    os.utime(path, (NOW.timestamp(), NOW.timestamp()))
    assert stores.sweep(engine, now=NOW, dry_run=True) == {
        "total_due": 1,
        "due": 1,
        "ready": 1,
    }
    assert path.exists() and nested.exists()
    assert stores.sweep(engine, now=NOW) == {"due": 1, "removed": 1}
    assert list(family.iterdir()) == []
    assert shared.exists() and foreign_path.exists() and fresh.exists()
    assert stores.sweep(engine, now=NOW) == {}
    with (
        pytest.raises(native.StoreRefusal, match="session_retired"),
        stores.lease(
            owned,
            harness=harness,
            version=VERSIONS[harness],
            surface="terminal",
            owner_ref="launch-id",
            session_ref=ref,
            now=NOW,
        ),
    ):
        pytest.fail("expired session could be resumed")


def test_binding_uses_birth_not_allocation_or_mtime_and_cannot_refresh(floor):
    engine, stores = floor
    store = stores.allocate(
        "claude",
        VERSIONS["claude"],
        "headless",
        "launch",
        now=BIRTH - timedelta(hours=1),
    )
    birth = BIRTH + timedelta(seconds=1)
    with stores.lease(
        store,
        harness="claude",
        version=VERSIONS["claude"],
        surface="headless",
        owner_ref="launch",
        now=birth,
    ) as lease:
        path = native_artifact(lease.path, "claude", "named")
        stores.bind(lease, "named", path, created_at=birth, now=birth)
        with pytest.raises(native.StoreRefusal, match="session_identity_mismatch"):
            stores.bind(
                lease, "named", path, created_at=birth + timedelta(seconds=1), now=NOW
            )
    os.utime(path, (0, 0))
    assert stores.sweep(engine, now=NOW) == {}
    assert path.exists()
    assert stores.sweep(engine, now=NOW + timedelta(seconds=1))["removed"] == 1


def test_binding_refuses_external_path_override_and_unknown_version(floor, tmp_path):
    _, stores = floor
    with pytest.raises(native.StoreRefusal, match="unknown_version"):
        stores.allocate("codex", "99.99.99", "agent", "1", now=BIRTH)
    store = stores.allocate(
        "claude", VERSIONS["claude"], "terminal", "launch", now=BIRTH
    )
    path = native_artifact(tmp_path / "overridden-home", "claude", "named")
    with (
        stores.lease(
            store,
            harness="claude",
            version=VERSIONS["claude"],
            surface="terminal",
            owner_ref="launch",
            now=BIRTH,
        ) as lease,
        pytest.raises(native.StoreRefusal, match="native_path_outside_store"),
    ):
        stores.bind(lease, "named", path, created_at=BIRTH, now=BIRTH)
    assert path.exists()
    with (
        pytest.raises(native.StoreRefusal, match="unbound_launch_already_used"),
        stores.lease(
            store,
            harness="claude",
            version=VERSIONS["claude"],
            surface="terminal",
            owner_ref="launch",
            now=BIRTH,
        ),
    ):
        pytest.fail("unbound crash could start a second family")


@pytest.mark.parametrize(
    "alias", ["symlink", "hardlink", "renamed-store", "foreign-index"]
)
def test_ambiguous_path_never_deletes_unrelated_bytes(floor, tmp_path, alias):
    engine, stores = floor
    store, primary = allocate(stores, "codex", "owned")
    family = stores.root / store
    unrelated = tmp_path / "unrelated"
    unrelated.write_text("unrelated content")
    if alias == "symlink":
        (family / "link").symlink_to(unrelated)
    elif alias == "hardlink":
        os.link(unrelated, family / "link")
    elif alias == "renamed-store":
        original = family.with_name("moved")
        family.rename(original)
        family.mkdir(mode=0o700)
        primary = native_artifact(family, "codex", "owned")
    else:
        foreign = stores_at(tmp_path / "foreign", "other-instance")
        foreign.root.mkdir(mode=0o700)
        shutil.copy2(stores.index, foreign.index)
        (foreign.root / store).symlink_to(family, target_is_directory=True)
        stores = foreign
    counts = stores.sweep(engine, now=NOW)
    assert counts["deferred"] == 1 and counts.get("removed", 0) == 0
    assert primary.exists() and unrelated.read_text() == "unrelated content"


def test_unknown_stored_version_is_deferred(floor):
    engine, stores = floor
    store, path = allocate(stores, "kimi", "session_owned")
    with stores._index() as index:
        index.execute("UPDATE stores SET version='unknown' WHERE store_id=?", (store,))
        index.commit()
    assert stores.sweep(engine, now=NOW)["unknown_version"] == 1
    assert path.exists()


def test_inherited_lease_blocks_dry_run_and_removal_until_descendant_exits(floor):
    engine, stores = floor
    store, path = allocate(stores, "claude", "named")
    with stores.lease(
        store,
        harness="claude",
        version=VERSIONS["claude"],
        surface="terminal",
        owner_ref="launch-id",
        session_ref="named",
        now=BIRTH,
    ) as lease:
        inherited = os.dup(lease.fd)
    try:
        assert stores.sweep(engine, now=NOW, dry_run=True)["live_lease"] == 1
        assert stores.sweep(engine, now=NOW)["live_lease"] == 1
        assert path.exists()
    finally:
        os.close(inherited)
    assert stores.sweep(engine, now=NOW) == {}  # Deferred retry is indexed.
    assert stores.sweep(engine, now=NOW + timedelta(hours=1))["removed"] == 1


def test_partial_removal_is_retryable_with_durable_retirement(floor, monkeypatch):
    engine, stores = floor
    store, path = allocate(stores, "vibe", "named")
    keep = stores.root / store / "remaining.jsonl"
    keep.write_text("remaining content")
    actual = native._walk

    def interrupted(fd, mount, budget, depth, *, remove):
        if remove:
            os.unlink("remaining.jsonl", dir_fd=fd)
            raise OSError("synthetic interrupted removal")
        actual(fd, mount, budget, depth, remove=remove)

    monkeypatch.setattr(native, "_walk", interrupted)
    assert stores.sweep(engine, now=NOW)["store_io_or_database_busy"] == 1
    assert not keep.exists() and path.exists()
    with stores._index(read_only=True) as index:
        assert index.execute("SELECT status FROM stores").fetchone()[0] == "retiring"
    # Even a clock rollback cannot reopen a retired store.
    with (
        pytest.raises(native.StoreRefusal, match="session_retired"),
        stores.lease(
            store,
            harness="vibe",
            version=VERSIONS["vibe"],
            surface="terminal",
            owner_ref="launch-id",
            session_ref="named",
            now=BIRTH,
        ),
    ):
        pytest.fail("retired store reopened")
    monkeypatch.setattr(native, "_walk", actual)
    assert stores.sweep(engine, now=NOW + timedelta(hours=1))["removed"] == 1
    assert not path.exists()


def test_browser_retirement_honors_lingering_link_preserves_engine_messages(floor):
    engine, stores = floor
    _, path = allocate(
        stores, "codex", "old-native", surface="conversation", owner=CHAT
    )
    msg = message(engine, "newer engine reply", FRESH)
    engine.execute(
        "UPDATE conversations SET session_bound_at=? WHERE conversation_id=?",
        (FRESH, CHAT),
    )
    engine.execute(
        "UPDATE active_shell_chats SET process_pid=999999,process_start_ticks=12 WHERE chat_id=?",
        (CHAT,),
    )
    engine.commit()
    assert stores.sweep(engine, now=NOW)["live_conversation_run"] == 1
    assert path.exists()
    engine.execute(
        "UPDATE active_shell_chats SET process_pid=NULL,process_start_ticks=NULL WHERE chat_id=?",
        (CHAT,),
    )
    engine.commit()
    later = NOW + timedelta(hours=1)
    assert stores.sweep(engine, now=later)["removed"] == 1
    assert (
        engine.execute(
            "SELECT harness_session_ref FROM conversations WHERE conversation_id=?",
            (CHAT,),
        ).fetchone()[0]
        is None
    )
    assert (
        engine.execute(
            "SELECT body FROM conversation_messages WHERE message_id=?", (msg,)
        ).fetchone()[0]
        == "newer engine reply"
    )
    assert [row[3] for row in policy.retired_sessions(engine)] == ["old-native"]
    assert native.legacy_deferrals(engine, stores, now=later) == {}


def insert_agent(engine, rid, *, ref, parent=None, state="done", birth=BIRTH):
    engine.execute(
        "INSERT INTO runs(run_id,owner_shell_id,registration_key,kind,label,argv,cwd,state,created_at,started_at,evidence_path) "
        "VALUES(?,1,?,'agent','synthetic','[]','/same-cwd',?,?,?,'/synthetic/log')",
        (rid, f"run-{rid}", state, birth.isoformat(), birth.isoformat()),
    )
    engine.execute(
        "INSERT INTO run_agents(run_id,harness,requested_model,worktree,base_commit,session_ref,continues_run_id) "
        "VALUES(?,'codex','model','/same-cwd',?,?,?)",
        (rid, "a" * 40, ref, parent),
    )
    engine.commit()


def test_agent_continuation_inflight_and_canonical_reference(
    floor, tmp_path, monkeypatch
):
    engine, stores = floor
    insert_agent(engine, 1, ref="owned")
    insert_agent(engine, 2, ref=None, parent=1, state="registered", birth=NOW)
    _, path = allocate(stores, "codex", "owned", surface="agent", owner="1")
    assert stores.sweep(engine, now=NOW)["live_agent_run"] == 1
    engine.execute("UPDATE runs SET state='done' WHERE run_id=2")
    engine.execute("UPDATE run_agents SET session_ref='owned' WHERE run_id=2")
    engine.commit()
    # A new run timestamp never makes an old native session fresh again.
    monkeypatch.setattr(policy, "utcnow", lambda: NOW)
    store = runs.RunStore(engine, tmp_path / "engine")
    with pytest.raises(ValueError, match="30-day retention"):
        store._continued(
            1,
            {"continues_run_id": 2, "harness": "codex", "requested_model": "model"},
            frozenset(),
        )
    assert stores.sweep(engine, now=NOW + timedelta(hours=1))["removed"] == 1
    assert not path.exists()
    assert (
        engine.execute("SELECT session_ref FROM run_agents WHERE run_id=1").fetchone()[
            0
        ]
        == "owned"
    )


def test_same_ref_in_other_ledger_owner_defers_and_cwd_is_not_ownership(
    floor, tmp_path
):
    engine, stores = floor
    insert_agent(engine, 1, ref="owned")
    insert_agent(engine, 2, ref="owned")  # unrelated root, same cwd and ID
    _, primary = allocate(stores, "codex", "owned", surface="agent", owner="1")
    assert stores.sweep(engine, now=NOW)["conflicting_agent_reference"] == 1
    policy.run_batch(engine, now=NOW)
    shared = native_artifact(tmp_path / "shared-home", "codex", "old-native")
    assert native.legacy_deferrals(engine, stores, now=NOW) == {
        "codex_conversation_missing_provenance": 1,
        "codex_agent_missing_provenance": 1,
    }
    assert primary.exists() and shared.exists()


def test_opencode_private_database_with_another_root_is_deferred(floor):
    engine, stores = floor
    _, path = allocate(stores, "opencode", "owned")
    with closing(sqlite3.connect(path)) as con:
        con.execute("INSERT INTO session VALUES('another-root',NULL)")
        con.commit()
    assert stores.sweep(engine, now=NOW)["conflicting_opencode_family"] == 1
    assert path.exists()


def test_worker_uses_validated_instance_and_removes_due_store(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    config = repo / ".super-coder" / "instance.json"
    config.parent.mkdir(parents=True)
    state_home = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    state = instance_state.resolve(instance_config=config, state_home=state_home)
    with closing(db_driver.connect(state.database)) as con:
        apply_schema(con)
        seed(con)
    stores = native.NativeStores.for_worker(repo, state.database)
    assert stores is not None
    assert native.NativeStores.for_worker(repo, tmp_path / "wrong.db") is None
    _, path = allocate(stores, "vibe", "named")
    monkeypatch.setattr(policy, "utcnow", lambda: NOW)
    monkeypatch.setattr(policy, "SWEEP_SECONDS", 0.02)
    worker = policy.RetentionService(state.database, repo)
    worker.start()
    try:
        for _ in range(150):
            if not path.exists():
                break
            threading.Event().wait(0.02)
        assert not path.exists()
    finally:
        worker.stop()
        worker.join(timeout=3)
        assert not worker.is_alive()


def write_birth(home, harness, ref, birth, version):
    path = native_artifact(home, harness, ref)
    if harness == "codex":
        path.write_text(
            json.dumps(
                {
                    "type": "session_meta",
                    "timestamp": birth.isoformat(),
                    "payload": {
                        "id": ref,
                        "timestamp": birth.isoformat(),
                        "cli_version": version,
                    },
                }
            )
            + "\n"
        )
    elif harness == "claude":
        path.write_text(
            json.dumps(
                {
                    "type": "user",
                    "sessionId": ref,
                    "timestamp": birth.isoformat(),
                    "version": version,
                }
            )
            + "\n"
        )
    elif harness == "kimi":
        path.write_text(json.dumps({"createdAt": int(birth.timestamp() * 1000)}))
    elif harness == "vibe":
        path.write_text(json.dumps({"session_id": ref, "start_time": birth.isoformat()}))
    else:
        with closing(sqlite3.connect(path)) as con:
            con.execute("ALTER TABLE session ADD COLUMN time_created INTEGER")
            con.execute(
                "UPDATE session SET time_created=?", (int(birth.timestamp() * 1000),)
            )
            con.commit()
    return path


@pytest.mark.parametrize("harness", VERSIONS)
def test_crash_before_bind_recovers_exact_birth_after_last_lease(floor, harness):
    engine, stores = floor
    ref = "session-recovered"
    version = VERSIONS[harness]
    store = stores.allocate(harness, version, "terminal", "launch", now=BIRTH)
    with stores.lease(
        store,
        harness=harness,
        version=version,
        surface="terminal",
        owner_ref="launch",
        now=BIRTH,
    ) as lease:
        path = write_birth(lease.path, harness, ref, BIRTH, version)
        inherited = os.dup(lease.fd)
    later = NOW + timedelta(days=30)
    try:
        assert stores.sweep(engine, now=later, dry_run=True)["live_lease"] == 1
    finally:
        os.close(inherited)
    assert stores.sweep(engine, now=later, dry_run=True)["ready"] == 1
    assert path.exists()
    with stores._index(read_only=True) as index:
        assert index.execute("SELECT session_ref FROM stores").fetchone()[0] is None
    assert stores.sweep(engine, now=later)["removed"] == 1
    assert not path.exists()
    with stores._index(read_only=True) as index:
        row = index.execute(
            "SELECT session_ref,created_at,status,recovered FROM stores"
        ).fetchone()
        assert tuple(row) == (ref, BIRTH.timestamp(), "removed", 1)


def test_failed_launch_empty_store_and_unknown_nonempty_store(floor):
    engine, stores = floor
    empty = stores.allocate("codex", VERSIONS["codex"], "terminal", "empty", now=BIRTH)
    with stores.lease(
        empty,
        harness="codex",
        version=VERSIONS["codex"],
        surface="terminal",
        owner_ref="empty",
        now=BIRTH,
    ):
        pass
    unknown = stores.allocate(
        "codex", VERSIONS["codex"], "terminal", "unknown", now=BIRTH
    )
    with stores.lease(
        unknown,
        harness="codex",
        version=VERSIONS["codex"],
        surface="terminal",
        owner_ref="unknown",
        now=BIRTH,
    ) as lease:
        path = lease.path / "unrecognized.jsonl"
        path.write_text("unknown data")
    counts = stores.sweep(engine, now=NOW)
    assert counts["removed"] == 1 and counts["missing_native_reference"] == 1
    assert path.exists()


def test_recovery_checks_native_birth_not_allocation_and_ref_conflict(floor):
    engine, stores = floor
    ref = "old-native"  # Existing browser reference from seed.
    store = stores.allocate("codex", VERSIONS["codex"], "terminal", "launch", now=BIRTH)
    birth = BIRTH + timedelta(hours=1)
    with stores.lease(
        store,
        harness="codex",
        version=VERSIONS["codex"],
        surface="terminal",
        owner_ref="launch",
        now=birth,
    ) as lease:
        path = write_birth(lease.path, "codex", ref, birth, VERSIONS["codex"])
    assert stores.sweep(engine, now=NOW)["fresh_recovered"] == 1
    assert (
        stores.sweep(engine, now=NOW + timedelta(hours=1))[
            "conflicting_conversation_reference"
        ]
        == 1
    )
    assert path.exists()
    with stores._index(read_only=True) as index:
        assert (
            index.execute("SELECT created_at FROM stores").fetchone()[0]
            == birth.timestamp()
        )


@pytest.mark.parametrize("surface", ["conversation", "agent"])
def test_unbound_browser_and_agent_require_quiescent_owner(floor, surface):
    engine, stores = floor
    if surface == "conversation":
        owner = CHAT
        ref = "old-native"
        engine.execute(
            "UPDATE active_shell_chats SET process_pid=999999,process_start_ticks=12 WHERE chat_id=?",
            (CHAT,),
        )
    else:
        owner = "1"
        ref = "unbound-agent"
        insert_agent(engine, 1, ref=None, state="registered")
    engine.commit()
    version = VERSIONS["codex"]
    store = stores.allocate("codex", version, surface, owner, now=BIRTH)
    with stores.lease(
        store,
        harness="codex",
        version=version,
        surface=surface,
        owner_ref=owner,
        now=BIRTH,
    ) as lease:
        path = write_birth(lease.path, "codex", ref, BIRTH, version)
    reason = "live_conversation_run" if surface == "conversation" else "live_agent_run"
    assert stores.sweep(engine, now=NOW)[reason] == 1
    if surface == "conversation":
        engine.execute(
            "UPDATE active_shell_chats SET process_pid=NULL,process_start_ticks=NULL WHERE chat_id=?",
            (CHAT,),
        )
    else:
        engine.execute("UPDATE runs SET state='done' WHERE run_id=1")
    engine.commit()
    assert stores.sweep(engine, now=NOW + timedelta(hours=1))["removed"] == 1
    assert not path.exists()


@pytest.mark.parametrize(
    "harness,version", [("codex", "0.178.0"), ("claude", "2.1.383")]
)
def test_new_build_requires_primary_layout_and_supports_rounded_native_birth(
    floor, harness, version
):
    engine, stores = floor
    precise = BIRTH + timedelta(milliseconds=700)
    store = stores.allocate(harness, version, "terminal", "launch", now=precise)
    with stores.lease(
        store,
        harness=harness,
        version=version,
        surface="terminal",
        owner_ref="launch",
        now=precise,
    ) as lease:
        path = native_artifact(lease.path, harness, "named")
        with pytest.raises(native.StoreRefusal, match="unverified_native_birth"):
            stores.bind(lease, "named", path, created_at=BIRTH, now=precise)
        path = write_birth(lease.path, harness, "named", BIRTH, version)
        stores.bind(lease, "named", path, created_at=precise, now=precise)
    with stores._index(read_only=True) as index:
        assert (
            index.execute("SELECT created_at FROM stores").fetchone()[0]
            == BIRTH.timestamp()
        )
    # The original index schedule uses the rounded observed native clock.
    assert stores.sweep(engine, now=NOW)["removed"] == 1


def test_large_tree_makes_bounded_progress_and_preserves_unsafe_siblings(
    floor, tmp_path
):
    engine, stores = floor
    store, primary = allocate(stores, "vibe", "large")
    directory = stores.root / store / "many"
    directory.mkdir()
    for i in range(4097):
        (directory / str(i)).touch()
    foreign = tmp_path / "foreign"
    foreign.write_text("keep")
    link = directory / "unsafe"
    link.symlink_to(foreign)
    assert stores.sweep(engine, now=NOW)["link_or_special_entry"] == 1
    assert primary.exists() and foreign.read_text() == "keep"
    link.unlink()
    later = NOW + timedelta(hours=1)
    assert stores.sweep(engine, now=later)["progress"] == 1
    with stores._index(read_only=True) as index:
        assert index.execute("SELECT status FROM stores").fetchone()[0] == "retiring"
    assert (
        stores.sweep(engine, now=later + timedelta(seconds=policy.SWEEP_SECONDS))[
            "removed"
        ]
        == 1
    )
    assert foreign.read_text() == "keep"


def test_large_opencode_family_and_disconnected_cycle(floor):
    engine, stores = floor
    ref = "family"
    store = stores.allocate(
        "opencode", VERSIONS["opencode"], "terminal", "launch", now=BIRTH
    )
    with stores.lease(
        store,
        harness="opencode",
        version=VERSIONS["opencode"],
        surface="terminal",
        owner_ref="launch",
        now=BIRTH,
    ) as lease:
        path = native_artifact(lease.path, "opencode", ref)
        with closing(sqlite3.connect(path)) as con:
            con.executemany(
                "INSERT INTO session VALUES(?,?)", ((f"s{i}", ref) for i in range(4097))
            )
            con.commit()
        stores.bind(lease, ref, path, created_at=BIRTH, now=BIRTH)
    with closing(sqlite3.connect(path)) as con:
        con.executemany(
            "INSERT INTO session VALUES(?,?)",
            [("cycle-a", "cycle-b"), ("cycle-b", "cycle-a")],
        )
        con.commit()
    assert stores.sweep(engine, now=NOW)["conflicting_opencode_family"] == 1
    with closing(sqlite3.connect(path)) as con:
        con.execute("DELETE FROM session WHERE id LIKE 'cycle-%'")
        con.commit()
    assert stores.sweep(engine, now=NOW + timedelta(hours=1))["removed"] == 1


def test_darwin_descriptor_paths_and_regular_file_fallback(floor, monkeypatch):
    engine, stores = floor
    monkeypatch.setattr(native, "_PLATFORM", "darwin")
    monkeypatch.setattr(
        native, "_darwin_mount", lambda fd: (os.fstat(fd).st_dev, b"synthetic-mount")
    )

    def descriptor(fd, command, argument):
        assert (
            command == getattr(native.fcntl, "F_GETPATH", 50) and len(argument) == 1024
        )
        return os.fsencode(os.readlink(f"/proc/self/fd/{fd}")) + b"\0"

    monkeypatch.setattr(native.fcntl, "fcntl", descriptor)
    _, path = allocate(stores, "opencode", "darwin-family")
    assert native._file_flags() & os.O_NOFOLLOW
    assert not native._file_flags() & getattr(os, "O_PATH", 0)
    assert stores.sweep(engine, now=NOW, dry_run=True)["ready"] == 1
    assert stores.sweep(engine, now=NOW)["removed"] == 1
    assert not path.exists()


def test_darwin_mount_identity_uses_fsid_and_mountpoint(monkeypatch):
    class FakeStatFS:
        def __call__(self, fd, pointer):
            info = pointer._obj
            info.fsid[:] = (17, 23)
            info.mountpoint = b"/synthetic/mount"
            return 0

    class Library:
        fstatfs = FakeStatFS()

    monkeypatch.setattr(native.ctypes, "CDLL", lambda *_args, **_kw: Library())
    assert native._darwin_mount(11) == ((17, 23), b"/synthetic/mount")


def test_ambiguous_unbound_root_cannot_be_adopted(floor):
    engine, stores = floor
    version = VERSIONS["codex"]
    store = stores.allocate("codex", version, "terminal", "launch", now=BIRTH)
    with stores.lease(
        store,
        harness="codex",
        version=version,
        surface="terminal",
        owner_ref="launch",
        now=BIRTH,
    ) as lease:
        one = write_birth(lease.path, "codex", "one", BIRTH, version)
        two = write_birth(lease.path, "codex", "two", BIRTH, version)
    assert stores.sweep(engine, now=NOW)["ambiguous_unbound_family"] == 1
    assert one.exists() and two.exists()


def test_vibe_directory_name_cannot_supply_native_reference(floor):
    engine, stores = floor
    store = stores.allocate("vibe", VERSIONS["vibe"], "terminal", "launch", now=BIRTH)
    with stores.lease(
        store, harness="vibe", version=VERSIONS["vibe"], surface="terminal",
        owner_ref="launch", now=BIRTH,
    ) as lease:
        path = native_artifact(lease.path, "vibe", "named")
        path.write_text(json.dumps({"start_time": BIRTH.isoformat()}))
        with pytest.raises(native.StoreRefusal, match="unverified_native_layout"):
            stores.bind(lease, "named", path, created_at=BIRTH, now=BIRTH)
    assert stores.sweep(engine, now=NOW)["invalid_native_path"] == 1
    assert path.exists()


@pytest.mark.parametrize("bound", [False, True])
def test_vibe_multiple_roots_defer_even_with_exact_reference(floor, bound):
    engine, stores = floor
    store = stores.allocate("vibe", VERSIONS["vibe"], "terminal", "launch", now=BIRTH)
    with stores.lease(
        store, harness="vibe", version=VERSIONS["vibe"], surface="terminal",
        owner_ref="launch", now=BIRTH,
    ) as lease:
        first = write_birth(lease.path, "vibe", "first", BIRTH, VERSIONS["vibe"])
        if bound:
            stores.bind_observed(lease, "first", now=BIRTH)
        second = write_birth(lease.path, "vibe", "second", BIRTH, VERSIONS["vibe"])
        pointer = lease.path / "logs/session/.last_session/tty-1"
        pointer.parent.mkdir()
        pointer.write_text("second\n")
        with pytest.raises(native.StoreRefusal, match="ambiguous_unbound_family"):
            stores.bind_observed(lease, "first", now=BIRTH)
    assert stores.sweep(engine, now=NOW)["ambiguous_unbound_family"] == 1
    assert first.exists() and second.exists() and pointer.exists()


def test_vibe_bound_metadata_change_defers_expiry(floor):
    engine, stores = floor
    _, path = allocate(stores, "vibe", "named")
    path.write_text(json.dumps({"session_id": "different", "start_time": BIRTH.isoformat()}))
    assert stores.sweep(engine, now=NOW)["session_identity_mismatch"] == 1
    assert path.exists()


def test_vibe_partial_second_root_defers_bound_store(floor):
    engine, stores = floor
    _, path = allocate(stores, "vibe", "named")
    incomplete = path.parent.parent / "partial" / "messages.jsonl"
    incomplete.parent.mkdir()
    incomplete.write_text("synthetic partial session")
    assert stores.sweep(engine, now=NOW)["ambiguous_unbound_family"] == 1
    assert path.exists() and incomplete.exists()


def test_vibe_pointer_is_not_a_primary(floor):
    engine, stores = floor
    _, path = allocate(stores, "vibe", "named")
    pointer = path.parent.parent / ".last_session" / "meta.json"
    pointer.parent.mkdir()
    pointer.write_text("named\n")
    assert stores.sweep(engine, now=NOW)["removed"] == 1
    assert not path.exists() and not pointer.exists()


def test_vibe_colliding_native_references_defer_both_stores(floor):
    engine, stores = floor
    _, first = allocate(stores, "vibe", "same-ref", owner="first")
    _, second = allocate(stores, "vibe", "same-ref", owner="second")
    counts = stores.sweep(engine, now=NOW)
    assert counts["conflicting_store_reference"] == 2
    assert first.exists() and second.exists()


def test_v1_ownership_index_upgrades_without_refreshing_birth(floor):
    engine, stores = floor
    _, path = allocate(stores, "vibe", "named")
    with closing(sqlite3.connect(stores.index)) as con:
        con.execute("DROP INDEX stores_owner")
        con.execute("DROP INDEX stores_owner_due")
        con.execute("DROP INDEX stores_instance")
        con.execute("ALTER TABLE stores DROP COLUMN orphaned")
        con.execute("ALTER TABLE stores DROP COLUMN deferral_attempts")
        con.execute("ALTER TABLE stores DROP COLUMN recovered")
        con.execute("PRAGMA user_version=1")
        con.commit()
    assert stores.sweep(engine, now=NOW, dry_run=True)["ready"] == 1
    with closing(sqlite3.connect(stores.index)) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 1
    assert stores.sweep(engine, now=NOW)["removed"] == 1
    with stores._index(read_only=True) as index:
        assert (
            index.execute("PRAGMA user_version").fetchone()[0] == native._INDEX_VERSION
        )
        assert (
            index.execute("SELECT created_at FROM stores").fetchone()[0]
            == BIRTH.timestamp()
        )
    assert not path.exists()


def test_darwin_rejects_replaced_descriptor_path_and_foreign_mount(
    floor, tmp_path, monkeypatch
):
    engine, stores = floor
    store, path = allocate(stores, "vibe", "named")
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setattr(native, "_PLATFORM", "darwin")
    monkeypatch.setattr(
        native, "_darwin_mount", lambda fd: (os.fstat(fd).st_dev, b"synthetic-mount")
    )
    monkeypatch.setattr(native.fcntl, "fcntl", lambda *_: os.fsencode(other) + b"\0")
    assert stores.sweep(engine, now=NOW)["index_unavailable"] == 1
    assert path.exists()
    monkeypatch.setattr(
        native.fcntl,
        "fcntl",
        lambda fd, *_: os.fsencode(os.readlink(f"/proc/self/fd/{fd}")) + b"\0",
    )
    inode = path.stat().st_ino
    monkeypatch.setattr(
        native,
        "_darwin_mount",
        lambda fd: (
            os.fstat(fd).st_dev,
            b"other" if os.fstat(fd).st_ino == inode else b"synthetic-mount",
        ),
    )
    assert stores.sweep(engine, now=NOW)["changed_entry_or_mount"] == 1
    assert path.exists() and list(other.iterdir()) == []
    assert (stores.root / store).is_dir()


def test_partial_large_store_rechecks_conflicting_reference(floor, monkeypatch):
    engine, stores = floor
    store, _ = allocate(stores, "codex", "large")
    directory = stores.root / store
    for number in range(10):
        (directory / f"file-{number}").touch()
    monkeypatch.setattr(native, "_MAX_ENTRIES", 5)
    assert stores.sweep(engine, now=NOW)["progress"] == 1
    remaining = set(directory.iterdir())
    assert remaining
    insert_agent(engine, 1, ref="large")
    assert (
        stores.sweep(engine, now=NOW + timedelta(seconds=policy.SWEEP_SECONDS))[
            "conflicting_agent_reference"
        ]
        == 1
    )
    assert set(directory.iterdir()) == remaining


def test_recovered_old_browser_store_preserves_new_current_reference(floor):
    engine, stores = floor
    version = VERSIONS["codex"]
    store = stores.allocate("codex", version, "conversation", CHAT, now=BIRTH)
    with stores.lease(
        store,
        harness="codex",
        version=version,
        surface="conversation",
        owner_ref=CHAT,
        now=BIRTH,
    ) as lease:
        path = write_birth(
            lease.path, "codex", "crashed-before-binding", BIRTH, version
        )
    engine.execute(
        "UPDATE conversations SET harness_session_ref='newer-reference',session_bound_at=? WHERE conversation_id=?",
        (FRESH, CHAT),
    )
    engine.commit()
    assert stores.sweep(engine, now=NOW)["removed"] == 1
    assert not path.exists()
    assert (
        engine.execute(
            "SELECT harness_session_ref FROM conversations WHERE conversation_id=?",
            (CHAT,),
        ).fetchone()[0]
        == "newer-reference"
    )


def test_fresh_recovered_session_keeps_exact_resume_available(floor):
    engine, stores = floor
    version = VERSIONS["codex"]
    birth = BIRTH + timedelta(hours=1)
    store = stores.allocate("codex", version, "terminal", "launch", now=BIRTH)
    with stores.lease(
        store,
        harness="codex",
        version=version,
        surface="terminal",
        owner_ref="launch",
        now=birth,
    ) as lease:
        path = write_birth(lease.path, "codex", "fresh-recovered", birth, version)
    assert stores.sweep(engine, now=NOW)["fresh_recovered"] == 1
    with stores.lease(
        store,
        harness="codex",
        version=version,
        surface="terminal",
        owner_ref="launch",
        session_ref="fresh-recovered",
        now=NOW,
    ):
        assert path.exists()
    assert stores.sweep(engine, now=NOW + timedelta(hours=1))["removed"] == 1


def test_legacy_empty_index_is_recovered_only_in_pristine_namespace(floor):
    engine, stores = floor
    stores.root.mkdir(mode=0o700)
    stores.index.touch(mode=0o600)
    empty = stores.index.stat()
    assert stores.sweep(engine, now=NOW, dry_run=True)["index_unavailable"] == 1
    assert stores.index.stat().st_ino == empty.st_ino
    assert stores.index.stat().st_size == 0
    assert stores.sweep(engine, now=NOW) == {}
    (placeholder,) = stores.root.glob(".ownership-empty-*.sqlite")
    assert placeholder.stat().st_ino == empty.st_ino
    assert placeholder.stat().st_size == 0
    with stores._index(read_only=True) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == native._INDEX_VERSION
        assert con.execute("SELECT COUNT(*) FROM stores").fetchone()[0] == 0
    _, path = allocate(stores, "codex", "retry")
    assert path.exists()


@pytest.mark.parametrize(
    "extra", ["store-directory", "ownership.sqlite-journal", "unrelated-file"]
)
def test_legacy_empty_index_with_other_evidence_is_preserved(floor, extra):
    engine, stores = floor
    stores.root.mkdir(mode=0o700)
    stores.index.touch(mode=0o600)
    empty = stores.index.stat()
    other = stores.root / extra
    if extra == "store-directory":
        other.mkdir(mode=0o700)
        other = other / "content.jsonl"
    other.write_text("unrelated synthetic data")
    with pytest.raises(
        native.StoreRefusal, match="unproven_index_initialization|unsafe_index"
    ):
        stores.allocate("codex", VERSIONS["codex"], "terminal", "launch", now=BIRTH)
    assert stores.sweep(engine, now=NOW)["index_unavailable"] == 1
    assert (
        stores.index.stat().st_size == 0 and stores.index.stat().st_ino == empty.st_ino
    )
    assert other.read_text() == "unrelated synthetic data"


@pytest.mark.parametrize(
    "kind",
    [
        "unversioned",
        "unknown_version",
        "unknown_v1_schema",
        "unknown_v2_schema",
        "corrupt",
        "hardlink",
        "symlink",
    ],
)
def test_nonempty_or_foreign_index_is_never_reinitialized(floor, tmp_path, kind):
    engine, stores = floor
    stores.root.mkdir(mode=0o700)
    if kind in {"hardlink", "symlink"}:
        unrelated = tmp_path / "unrelated.sqlite"
        unrelated.write_bytes(b"other owner's synthetic index")
        unrelated.chmod(0o600)
        if kind == "hardlink":
            os.link(unrelated, stores.index)
        else:
            stores.index.symlink_to(unrelated)
    elif kind == "corrupt":
        stores.index.write_bytes(b"not a SQLite database")
        stores.index.chmod(0o600)
    else:
        stores.index.touch(mode=0o600)
        version = {
            "unversioned": 0,
            "unknown_version": 99,
            "unknown_v1_schema": 1,
            "unknown_v2_schema": 2,
        }[kind]
        with closing(sqlite3.connect(stores.index)) as con:
            con.execute("CREATE TABLE stores (unrelated TEXT)")
            con.execute("INSERT INTO stores VALUES ('synthetic unrelated data')")
            con.execute(f"PRAGMA user_version={version}")
            con.commit()
    before = stores.index.read_bytes()
    identity = stores.index.lstat().st_ino
    with pytest.raises((native.StoreRefusal, sqlite3.DatabaseError)):
        stores.allocate("codex", VERSIONS["codex"], "terminal", "launch", now=BIRTH)
    assert stores.sweep(engine, now=NOW)["index_unavailable"] == 1
    assert (
        stores.index.read_bytes() == before and stores.index.lstat().st_ino == identity
    )
    assert [entry.name for entry in stores.root.iterdir()] == [stores.index.name]


def test_foreign_valid_index_does_not_accept_new_allocation_or_mutate_rows(
    floor, tmp_path
):
    engine, stores = floor
    foreign = stores_at(tmp_path / "foreign-index", "other-instance")
    _, path = allocate(foreign, "claude", "foreign")
    stores.root.mkdir(mode=0o700)
    shutil.copy2(foreign.index, stores.index)
    before = stores.index.read_bytes()
    inode = stores.index.stat().st_ino
    with pytest.raises(native.StoreRefusal, match="foreign_index"):
        stores.allocate("codex", VERSIONS["codex"], "terminal", "launch", now=BIRTH)
    assert stores.sweep(engine, now=NOW)["unowned_store"] == 1
    assert stores.index.read_bytes() == before and stores.index.stat().st_ino == inode
    assert path.exists()


def test_index_ddl_is_atomic_even_if_a_late_statement_fails(floor, monkeypatch):
    _, stores = floor
    initial_schema = native._SCHEMA
    with monkeypatch.context() as patch:
        patch.setattr(
            native,
            "_SCHEMA",
            initial_schema + "\nCREATE TABLE stores (duplicate TEXT);\n",
        )
        with pytest.raises(sqlite3.OperationalError, match="already exists"):
            stores.allocate("codex", VERSIONS["codex"], "terminal", "launch", now=BIRTH)
    assert not stores.index.exists()
    (stage,) = stores.root.glob(".ownership-init-*.sqlite")
    with closing(sqlite3.connect(stage.as_uri() + "?mode=ro", uri=True)) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM sqlite_schema").fetchone()[0] == 0
    before = stage.read_bytes()
    _, path = allocate(stores, "codex", "retry")
    assert stage.read_bytes() == before  # Unpublished artifacts are preserved.
    assert path.exists()


@pytest.mark.parametrize("legacy_empty", [False, True])
@pytest.mark.parametrize("after_publication", [False, True])
def test_interrupted_publication_never_replaces_an_index(
    floor, monkeypatch, after_publication, legacy_empty
):
    _, stores = floor
    if legacy_empty:
        stores.root.mkdir(mode=0o700)
        stores.index.touch(mode=0o600)
    original = native._rename_index_noreplace
    with monkeypatch.context() as patch:

        def fail(root, source, target):
            if target != stores.index.name:
                return original(root, source, target)
            if after_publication:
                original(root, source, target)
            raise OSError("synthetic publication interruption")

        patch.setattr(native, "_rename_index_noreplace", fail)
        with pytest.raises(OSError, match="synthetic publication interruption"):
            stores.allocate("codex", VERSIONS["codex"], "terminal", "launch", now=BIRTH)
    assert stores.index.exists() is after_publication
    existing = (
        stores.index
        if after_publication
        else next(stores.root.glob(".ownership-init-*.sqlite"))
    )
    inode = existing.stat().st_ino
    before = existing.read_bytes()
    with closing(sqlite3.connect(existing.as_uri() + "?mode=ro", uri=True)) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == native._INDEX_VERSION
        assert con.execute("SELECT COUNT(*) FROM stores").fetchone()[0] == 0
    _, path = allocate(stores, "vibe", "retry")
    assert existing.stat().st_ino == inode
    if not after_publication:
        assert existing.read_bytes() == before
    assert path.exists()


def test_publication_refuses_a_competing_nonempty_index(floor, monkeypatch):
    _, stores = floor
    original = native._rename_index_noreplace
    unrelated = b"competing synthetic index"

    def competing_publish(root, source, target):
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=root)
        with os.fdopen(fd, "wb") as stream:
            stream.write(unrelated)
        original(root, source, target)

    monkeypatch.setattr(native, "_rename_index_noreplace", competing_publish)
    with pytest.raises(FileExistsError):
        stores.allocate("codex", VERSIONS["codex"], "terminal", "launch", now=BIRTH)
    assert stores.index.read_bytes() == unrelated
    assert len(list(stores.root.glob(".ownership-init-*.sqlite"))) == 1
    with pytest.raises(sqlite3.DatabaseError):
        stores.allocate("codex", VERSIONS["codex"], "terminal", "launch", now=BIRTH)
    assert stores.index.read_bytes() == unrelated


def test_concurrent_first_allocations_share_one_index(floor, monkeypatch):
    _, stores = floor
    first_open = threading.Event()
    release_open = threading.Event()
    contenders = threading.Event()
    attempted: set[int] = set()
    attempted_lock = threading.Lock()
    original_open = native._sqlite_at
    original_flock = native.fcntl.flock

    @contextmanager
    def block_first_open(parent, name, *, read_only):
        if not first_open.is_set():
            first_open.set()
            assert release_open.wait(5)
        with original_open(parent, name, read_only=read_only) as con:
            yield con

    def observe_lock(fd, op):
        if op == native.fcntl.LOCK_EX | native.fcntl.LOCK_NB:
            with attempted_lock:
                attempted.add(threading.get_ident())
                if len(attempted) == len(VERSIONS) + 1:
                    contenders.set()
        return original_flock(fd, op)

    monkeypatch.setattr(native, "_sqlite_at", block_first_open)
    monkeypatch.setattr(native.fcntl, "flock", observe_lock)

    def allocate_one(harness):
        independent = native.NativeStores(stores.state)
        return independent.allocate(
            harness, VERSIONS[harness], "terminal", harness, now=BIRTH
        )

    def inspect_index():
        independent = native.NativeStores(stores.state)
        with independent._index(read_only=True) as con:
            return (
                con.execute("PRAGMA user_version").fetchone()[0],
                con.execute("SELECT COUNT(*) FROM stores").fetchone()[0],
            )

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=len(VERSIONS) + 1) as pool:
        first = pool.submit(allocate_one, "claude")
        try:
            assert first_open.wait(3)
            rest = [
                pool.submit(allocate_one, harness)
                for harness in VERSIONS
                if harness != "claude"
            ]
            reader = pool.submit(inspect_index)
            assert contenders.wait(3)
            assert all(not future.done() for future in [first, *rest, reader])
            assert not stores.index.exists()
        finally:
            release_open.set()
        ids = [future.result(timeout=5) for future in [first, *rest]]
        version, count = reader.result(timeout=5)
        assert version == native._INDEX_VERSION and 1 <= count <= len(VERSIONS)
    assert len(set(ids)) == len(VERSIONS)
    with stores._index(read_only=True) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == native._INDEX_VERSION
        assert {row[0] for row in con.execute("SELECT store_id FROM stores")} == set(
            ids
        )
    assert {entry.name for entry in stores.root.iterdir()} == {*ids, stores.index.name}


def test_darwin_publication_uses_exclusive_atomic_rename(monkeypatch):
    class Rename:
        def __call__(self, source_fd, source, dest_fd, dest, flags):
            assert (source_fd, source, dest_fd, dest, flags) == (
                11,
                b"stage",
                11,
                b"ownership.sqlite",
                4,
            )
            return 0

    class Library:
        renameatx_np = Rename()

    monkeypatch.setattr(native.ctypes, "CDLL", lambda *_args, **_kw: Library())
    native._rename_index_noreplace(11, "stage", "ownership.sqlite", platform="darwin")


def test_legacy_placeholder_that_changes_during_relocation_is_preserved(
    floor, monkeypatch
):
    _, stores = floor
    stores.root.mkdir(mode=0o700)
    stores.index.touch(mode=0o600)
    inode = stores.index.stat().st_ino
    unexpected = b"synthetic competing index bytes"
    original = native._rename_index_noreplace

    def write_before_move(root, source, target):
        if source == stores.index.name and target.startswith(".ownership-empty-"):
            fd = os.open(source, os.O_WRONLY | os.O_NOFOLLOW, dir_fd=root)
            with os.fdopen(fd, "wb") as stream:
                stream.write(unexpected)
        original(root, source, target)

    monkeypatch.setattr(native, "_rename_index_noreplace", write_before_move)
    with pytest.raises(native.StoreRefusal, match="unproven_index_initialization"):
        stores.allocate("codex", VERSIONS["codex"], "terminal", "launch", now=BIRTH)
    assert stores.index.stat().st_ino == inode
    assert stores.index.read_bytes() == unexpected


def insert_browser_owner(engine, owner, ref, *, birth=BIRTH, shell=2):
    engine.execute(
        "INSERT OR IGNORE INTO shells(shell_id,user_id,display_name,shortname,flavor,system_prompt) VALUES(?,1,'Synthetic',?,'dev','prompt')",
        (shell, f"s{shell}"),
    )
    engine.execute(
        "INSERT INTO conversations(conversation_id,shell_id,owner_user_id,harness,worktree,creation_idempotency_key,creation_request_hash,created_at,harness_session_ref) VALUES(?,?,1,'claude','/synthetic',?,?,?,?)",
        (owner, shell, owner, owner, birth.isoformat(), ref),
    )
    engine.commit()


@pytest.mark.parametrize("surface", ["conversation", "agent"])
def test_rollback_pre_owner_store_expires_and_rechecks_after_partial_deletion(
    floor, tmp_path, monkeypatch, surface
):
    engine, stores = floor
    ref = "rollback-native"
    owner = "cv_" + "2" * 32 if surface == "conversation" else "101"
    harness = "claude" if surface == "conversation" else "codex"
    with closing(db_driver.connect(tmp_path / "pre-owner.db")) as restored:
        engine.backup(restored)  # Actual earlier synthetic engine image.
        if surface == "conversation":
            insert_browser_owner(engine, owner, ref)
        else:
            insert_agent(engine, int(owner), ref=ref)
        store, path = allocate(stores, harness, ref, surface=surface, owner=owner)
        for i in range(10):
            (stores.root / store / f"content-{i}").touch()
        monkeypatch.setattr(native, "_MAX_ENTRIES", 5)
        later = NOW + timedelta(days=90)
        assert stores.sweep(restored, now=later, dry_run=True)["ready"] == 1
        assert stores.sweep(restored, now=later)["progress"] == 1
        with stores._index(read_only=True) as index:
            assert tuple(
                index.execute("SELECT status,orphaned FROM stores").fetchone()
            ) == ("retiring", 1)
        # Even with identical reference and original age, a reappearing owner
        # after orphan retirement is ambiguous. Retain the remaining files.
        remaining = list((stores.root / store).iterdir())
        if surface == "conversation":
            insert_browser_owner(restored, owner, ref)
        else:
            insert_agent(restored, int(owner), ref=ref)
        retry = later + timedelta(seconds=policy.SWEEP_SECONDS)
        reason = (
            "reused_conversation_owner"
            if surface == "conversation"
            else "reused_agent_owner"
        )
        assert stores.sweep(restored, now=retry)[reason] == 1
        assert all(p.exists() for p in remaining)
        # Restore the original earlier image again (without deleting fixture
        # rows manually) and allow all remaining verified batches to finish.
    with closing(db_driver.connect(tmp_path / "pre-owner-again.db")) as restored_again:
        apply_schema(restored_again)
        seed(restored_again)
        retry += timedelta(hours=1)
        for _ in range(10):
            outcome = stores.sweep(restored_again, now=retry)
            if outcome.get("removed"):
                break
            assert outcome.get("progress") == 1
            retry += timedelta(seconds=policy.SWEEP_SECONDS)
        assert outcome.get("removed") == 1 and not path.exists()
        assert list((stores.root / store).iterdir()) == []
        with stores._index(read_only=True) as index:
            assert tuple(
                index.execute("SELECT status,orphaned FROM stores").fetchone()
            ) == ("removed", 1)


@pytest.mark.parametrize("surface", ["conversation", "agent"])
@pytest.mark.parametrize(
    "control", ["lease", "collision", "reused", "dangling", "unverified"]
)
def test_rollback_orphan_negative_controls(floor, tmp_path, surface, control):
    engine, stores = floor
    owner = "cv_" + "2" * 32 if surface == "conversation" else "101"
    harness = "claude" if surface == "conversation" else "codex"
    ref = "rollback-native"
    store, path = allocate(stores, harness, ref, surface=surface, owner=owner)
    if control == "lease":
        with stores.lease(
            store,
            harness=harness,
            version=VERSIONS[harness],
            surface=surface,
            owner_ref=owner,
            session_ref=ref,
            now=BIRTH,
        ):
            assert stores.sweep(engine, now=NOW)["live_lease"] == 1
    else:
        if control == "collision":
            if surface == "conversation":
                insert_browser_owner(engine, "cv_" + "3" * 32, ref)
                reason = "conflicting_conversation_reference"
            else:
                insert_agent(engine, 102, ref=ref, state="running")
                reason = "conflicting_agent_reference"
        elif control == "reused":
            if surface == "conversation":
                insert_browser_owner(engine, owner, "new-reference", birth=NOW)
                reason = "missing_conversation_provenance"
            else:
                # A rolled back AUTOINCREMENT ID may be used for a job rather
                # than an agent, even when no run_agents row exists.
                engine.execute(
                    "INSERT INTO runs(run_id,owner_shell_id,registration_key,kind,label,argv,cwd,state,evidence_path) VALUES(101,1,'reused','job','synthetic','[]','/synthetic','running','/synthetic/evidence')"
                )
                engine.commit()
                reason = "missing_agent_provenance"
        elif control == "dangling":
            if surface == "conversation":
                insert_browser_owner(engine, owner, ref)
                engine.execute(
                    "INSERT INTO active_shell_chats(shell_id,chat_id,process_pid,process_start_ticks) VALUES(2,?,999999,12)",
                    (owner,),
                )
                engine.commit()
                engine.execute("PRAGMA foreign_keys=OFF")
                engine.execute(
                    "DELETE FROM conversations WHERE conversation_id=?", (owner,)
                )
                engine.commit()
                reason = "unverified_conversation_reference"
            else:
                engine.execute("PRAGMA foreign_keys=OFF")
                insert_agent(engine, 102, ref=None, parent=101, state="registered")
                reason = "missing_agent_provenance"
        else:
            with stores._index() as index:
                index.execute("UPDATE stores SET launched=0 WHERE store_id=?", (store,))
                index.commit()
            reason = (
                "missing_conversation_provenance"
                if surface == "conversation"
                else "missing_agent_provenance"
            )
        assert stores.sweep(engine, now=NOW)[reason] == 1
    assert path.exists()


def test_missing_index_with_store_directories_is_reported(floor):
    engine, stores = floor
    assert stores.sweep(engine, now=NOW) == {}
    store, path = allocate(stores, "codex", "named")
    # Model a lost index by moving the synthetic DB outside its namespace.
    stores.index.rename(stores.state.root / "saved-ownership.sqlite")
    assert stores.sweep(engine, now=NOW)["missing_index_with_stores"] == 1
    assert (
        native.legacy_deferrals(engine, stores, now=NOW)["missing_index_with_stores"]
        == 1
    )
    with pytest.raises(native.StoreRefusal, match="missing_index_with_stores"):
        stores.allocate("codex", VERSIONS["codex"], "terminal", "launch", now=BIRTH)
    assert path.exists() and (stores.root / store).is_dir()


def test_permanent_deferrals_back_off_and_leave_slots_for_fresh_work(floor):
    engine, stores = floor
    for i in range(8):
        allocate(stores, "codex", f"permanent-{i}")
    with stores._index() as index:
        index.execute(
            "UPDATE stores SET version='unknown',deferral='unknown_version',deferral_attempts=1,retry_at=?",
            ((NOW - timedelta(hours=2)).timestamp(),),
        )
        index.commit()
    _, fresh = allocate(stores, "codex", "fresh-due")
    counts = stores.sweep(engine, now=NOW, limit=4)
    assert counts == {"due": 4, "removed": 1, "unknown_version": 3, "deferred": 3}
    assert not fresh.exists()
    with stores._index(read_only=True) as index:
        retried = index.execute(
            "SELECT retry_at,deferral_attempts FROM stores WHERE deferral_attempts=2"
        ).fetchall()
        assert len(retried) == 3
        assert all(
            tuple(row) == ((NOW + timedelta(hours=2)).timestamp(), 2) for row in retried
        )
    assert native._retry_delay(
        "unknown_version", {"deferral": "unknown_version", "deferral_attempts": 6}
    ) == (6, native._MAX_RETRY_SECONDS)


def test_instance_range_probes_and_due_lanes_are_indexed_at_scale(floor):
    engine, stores = floor
    _, path = allocate(stores, "codex", "named")
    with stores._index() as index:
        query = "SELECT 1 FROM stores INDEXED BY stores_instance WHERE instance_id<? LIMIT 1"
        assert any(
            "SEARCH" in row[3] and "COVERING INDEX stores_instance" in row[3]
            for row in index.execute(
                "EXPLAIN QUERY PLAN " + query, (stores.state.instance_id,)
            )
        )
        lane = index.execute(
            "EXPLAIN QUERY PLAN " + native._DUE_LANE,
            (stores.state.instance_id, 0, NOW.timestamp(), BIRTH.timestamp(), 4),
        ).fetchall()
        assert any("SEARCH" in row[3] and "stores_owner_due" in row[3] for row in lane)
        assert not any("TEMP B-TREE" in row[3] for row in lane)

        def steps():
            count = 0

            def tick():
                nonlocal count
                count += 1
                return 0

            index.set_progress_handler(tick, 1)
            try:
                assert not native._foreign_instance(
                    index, stores.state.instance_id, native._INDEX_VERSION
                )
            finally:
                index.set_progress_handler(None, 0)
            return count

        base = steps()
        index.executemany(
            "INSERT INTO stores(store_id,instance_id,harness,version,surface,owner_ref,allocated_at,created_at,device,inode,status) VALUES(?,?,'codex','0.155.1','terminal','historical',?,?,0,0,'removed')",
            (
                (
                    f"{i:032x}",
                    stores.state.instance_id,
                    BIRTH.timestamp(),
                    BIRTH.timestamp(),
                )
                for i in range(50000)
            ),
        )
        index.commit()
        assert steps() <= base + 20
        # More foreign due rows than the per-cycle limit cannot starve this
        # instance, and are preserved even when their retry is overdue.
        index.executemany(
            "INSERT INTO stores(store_id,instance_id,harness,version,surface,owner_ref,allocated_at,created_at,device,inode) VALUES(?,?,'codex','0.155.1','terminal','foreign',?,?,0,0)",
            (
                (
                    f"{100000 + i:032x}",
                    "foreign" if i % 2 else "z-foreign",
                    BIRTH.timestamp(),
                    BIRTH.timestamp(),
                )
                for i in range(8)
            ),
        )
        index.commit()
        assert native._foreign_instance(
            index, stores.state.instance_id, native._INDEX_VERSION
        )
    with pytest.raises(native.StoreRefusal, match="foreign_index"):
        stores.allocate("codex", VERSIONS["codex"], "terminal", "launch", now=BIRTH)
    counts = stores.sweep(engine, now=NOW, limit=4)
    assert counts["removed"] == 1 and counts["unowned_store"] == 1
    assert not path.exists()
    with stores._index(read_only=True) as index:
        assert (
            index.execute(
                "SELECT COUNT(*) FROM stores WHERE instance_id<>? AND retry_at=0 AND deferral IS NULL",
                (stores.state.instance_id,),
            ).fetchone()[0]
            == 8
        )
        assert (
            index.execute(
                "SELECT COUNT(*) FROM stores WHERE status='removed'"
            ).fetchone()[0]
            == 50001
        )


def test_v2_upgrade_preserves_tombstones_and_dry_run(floor):
    engine, stores = floor
    _, path = allocate(stores, "codex", "named")
    with closing(sqlite3.connect(stores.index)) as con:
        con.execute("DROP INDEX stores_owner")
        con.execute("DROP INDEX stores_owner_due")
        con.execute("DROP INDEX stores_instance")
        con.execute("ALTER TABLE stores DROP COLUMN orphaned")
        con.execute("ALTER TABLE stores DROP COLUMN deferral_attempts")
        con.execute("PRAGMA user_version=2")
        con.commit()
        before = con.execute(
            "SELECT store_id,created_at,retry_at,status FROM stores"
        ).fetchone()
    assert stores.sweep(engine, now=NOW, dry_run=True)["ready"] == 1
    with closing(sqlite3.connect(stores.index)) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 2
    assert stores.sweep(engine, now=NOW)["removed"] == 1
    with stores._index(read_only=True) as index:
        assert (
            index.execute("PRAGMA user_version").fetchone()[0] == native._INDEX_VERSION
        )
        assert tuple(
            index.execute(
                "SELECT store_id,created_at,retry_at,status FROM stores"
            ).fetchone()
        ) == (*before[:3], "removed")
    assert not path.exists()


def test_index_lock_contention_is_bounded_and_retryable(floor, monkeypatch):
    engine, stores = floor
    _, path = allocate(stores, "codex", "named")
    monkeypatch.setattr(native, "_INDEX_LOCK_SECONDS", 0.05)
    with native._directory(stores.root) as holder:
        native.fcntl.flock(holder, native.fcntl.LOCK_EX)
        started = time.monotonic()
        assert stores.sweep(engine, now=NOW)["index_lock_busy"] == 1
        assert time.monotonic() - started < 1
        assert native.legacy_deferrals(engine, stores, now=NOW)["index_lock_busy"] == 1
        assert path.exists()
    assert stores.sweep(engine, now=NOW)["removed"] == 1


def test_engine_expiry_continues_while_native_index_lock_is_held(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    config = repo / ".super-coder" / "instance.json"
    config.parent.mkdir(parents=True)
    state_home = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    state = instance_state.resolve(instance_config=config, state_home=state_home)
    with closing(db_driver.connect(state.database)) as con:
        apply_schema(con)
        seed(con)
    stores = native.NativeStores.for_worker(repo, state.database)
    assert stores is not None
    _, path = allocate(stores, "vibe", "named")
    monkeypatch.setattr(policy, "utcnow", lambda: NOW)
    monkeypatch.setattr(policy, "SWEEP_SECONDS", 0.02)
    monkeypatch.setattr(native, "_INDEX_LOCK_SECONDS", 0.05)
    attempted = threading.Event()
    original = native._index_lock

    def observed_lock(root):
        attempted.set()
        return original(root)

    monkeypatch.setattr(native, "_index_lock", observed_lock)
    worker = policy.RetentionService(state.database, repo)
    with native._directory(stores.root) as holder:
        native.fcntl.flock(holder, native.fcntl.LOCK_EX)
        worker.start()
        try:
            assert attempted.wait(3)
            with closing(db_driver.connect(state.database)) as con:
                mid = message(con, "newly due engine message", BIRTH.isoformat())
                con.commit()
            for _ in range(150):
                with closing(db_driver.connect(state.database)) as con:
                    expired = con.execute(
                        "SELECT content_expired_at FROM conversation_messages WHERE message_id=?",
                        (mid,),
                    ).fetchone()[0]
                if expired:
                    break
                threading.Event().wait(0.02)
            assert expired and path.exists()
        finally:
            worker.stop()
            native.fcntl.flock(holder, native.fcntl.LOCK_UN)
            worker.join(timeout=3)
    assert not worker.is_alive()


def test_ledger_budget_starts_after_writer_contention(floor, monkeypatch):
    engine, stores = floor
    _, path = allocate(stores, "codex", "named")
    db_path = engine.execute("PRAGMA database_list").fetchone()[2]
    attempting = threading.Event()
    original_transaction = db_driver.write_transaction
    original_fence = stores._fence

    @contextmanager
    def observed_transaction(con, operation, **kwargs):
        if operation == "native.retention":
            attempting.set()
        with original_transaction(con, operation, **kwargs) as result:
            yield result

    def costly_fence(con, row, **kwargs):
        # Enough VM instructions to distinguish an already exhausted query
        # budget from a fresh one, but comfortably inside the fresh budget.
        assert (
            con.execute(
                "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<500) SELECT SUM(i) FROM n"
            ).fetchone()[0]
            == 125250
        )
        return original_fence(con, row, **kwargs)

    monkeypatch.setattr(native, "_LEDGER_QUERY_SECONDS", 0.1)
    monkeypatch.setattr(db_driver, "write_transaction", observed_transaction)
    monkeypatch.setattr(stores, "_fence", costly_fence)

    def run_sweep():
        with closing(db_driver.connect(db_path)) as con:
            return stores.sweep(con, now=NOW)

    from concurrent.futures import ThreadPoolExecutor

    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        closing(db_driver.connect(db_path)) as writer,
    ):
        writer.execute("BEGIN IMMEDIATE")
        future = pool.submit(run_sweep)
        try:
            assert attempting.wait(3)
            threading.Event().wait(0.2)
        finally:
            writer.rollback()
        assert future.result(timeout=3)["removed"] == 1
    assert not path.exists()


@pytest.mark.parametrize("surface", ["conversation", "agent"])
def test_reused_owner_with_same_native_reference_and_new_birth_is_protected(
    floor, surface
):
    engine, stores = floor
    ref = "reused-reference"
    owner = "cv_" + "2" * 32 if surface == "conversation" else "101"
    harness = "claude" if surface == "conversation" else "codex"
    _, path = allocate(stores, harness, ref, surface=surface, owner=owner)
    if surface == "conversation":
        insert_browser_owner(engine, owner, ref, birth=NOW)
        reason = "reused_conversation_owner"
    else:
        insert_agent(engine, int(owner), ref=ref, birth=NOW)
        reason = "reused_agent_owner"
    assert stores.sweep(engine, now=NOW)[reason] == 1
    assert path.exists()


def register_synthetic_run(
    store, key, *, kind="job", ref=None, parent=None, argv=None, cwd=None
):
    payload = {
        "kind": kind,
        "registration_key": key,
        "argv": argv or ["printf", "synthetic work"],
    }
    if kind == "agent":
        payload.update(
            commit="a" * 40,
            agent={
                "harness": "codex",
                "requested_model": "synthetic-model",
                "brief_bytes": 20,
                "continues_run_id": parent,
            },
        )
    else:
        payload.update(cwd=str(cwd or store.worktrees.parent))
        if kind == "devkit":
            payload.update(argv=argv or ["./sc", "test"], foreground=True)
        elif kind == "probe":
            payload.update(
                argv=argv or ["sc", "job", "watch", "timer", "--after", "60"],
                inbox_only=True,
                timeout_seconds=60,
            )
        else:
            payload.update(inbox_only=True)
    result = store.register(1, payload)
    if ref is not None:
        store.facts(result["run_id"], 1, {"session_ref": ref})
    return result["run_id"]


@pytest.fixture
def reissued_agent(floor, tmp_path, monkeypatch, request):
    engine, stores = floor
    source = runs.RunStore(engine, tmp_path / "source" / ".super-coder")
    # The fixture has no processes. Registration must not probe the host.
    monkeypatch.setattr(source, "_runs_without_a_process", lambda kind: frozenset())
    assert register_synthetic_run(source, "before-rollback") == 1
    with closing(db_driver.connect(tmp_path / "rolled-back.db")) as restored:
        engine.backup(restored)
        birth = datetime.now(UTC).replace(microsecond=0) - timedelta(
            days=getattr(request, "param", 31)
        )
        ref = "old-private-native-session"
        old_id = register_synthetic_run(source, "original", kind="agent", ref=ref)
        assert old_id == 2
        # Model the historical registry clock; replacement registration below
        # uses the real SQLite default timestamp and the rewound sequence.
        engine.execute(
            "UPDATE runs SET created_at=? WHERE run_id=?", (birth.isoformat(), old_id)
        )
        engine.commit()
        store_id, path = allocate(
            stores, "codex", ref, surface="agent", owner=str(old_id), birth=birth
        )
        replacement = runs.RunStore(restored, tmp_path / "restored" / ".super-coder")
        monkeypatch.setattr(
            replacement, "_runs_without_a_process", lambda kind: frozenset()
        )
        assert (
            restored.execute(
                "SELECT seq FROM sqlite_sequence WHERE name='runs'"
            ).fetchone()[0]
            == 1
        )
        yield restored, replacement, stores, store_id, path, birth, ref


def run_identity_rows(engine):
    return {
        table: [
            tuple(row)
            for row in engine.execute(f"SELECT * FROM {table} ORDER BY run_id")
        ]
        for table in ("runs", "run_agents")
    }


@pytest.mark.parametrize("kind", ["job", "agent", "devkit", "probe"])
@pytest.mark.parametrize("reissued_agent", [32, 61], indirect=True)
def test_reissued_agent_id_expires_only_old_bound_store(
    reissued_agent, kind, monkeypatch
):
    restored, replacement, stores, store_id, path, birth, _ = reissued_agent
    new_ref = "replacement-native-session" if kind == "agent" else None
    assert register_synthetic_run(replacement, "reissued", kind=kind, ref=new_ref) == 2
    assert tuple(
        restored.execute(
            "SELECT kind,foreground,inbox_only FROM runs WHERE run_id=2"
        ).fetchone()
    ) == (kind, int(kind == "devkit"), int(kind in {"job", "probe"}))
    new_birth = datetime.fromisoformat(
        restored.execute("SELECT created_at FROM runs WHERE run_id=2").fetchone()[0]
    ).replace(tzinfo=UTC)
    assert new_birth > birth + timedelta(seconds=1)
    # A running unrelated replacement remains untouched; the actual native
    # store of the replacement agent is separate and stays resumable.
    replacement_path = None
    with ExitStack() as stack:
        if kind == "agent":
            new_owner = native.agent_owner_ref(2, 1, "reissued")
            new_store, replacement_path = allocate(
                stores, "codex", new_ref, surface="agent", owner=new_owner, birth=new_birth
            )
            stack.enter_context(
                stores.lease(
                    new_store,
                    harness="codex",
                    version=VERSIONS["codex"],
                    surface="agent",
                    owner_ref=new_owner,
                    session_ref=new_ref,
                    now=new_birth,
                )
            )
        else:
            replacement_path = replacement.worktrees.parent / "unrelated-job-output"
            replacement_path.parent.mkdir(parents=True, exist_ok=True)
            replacement_path.write_text("replacement data")
        replacement_contents = replacement_path.read_bytes()
        restored.execute("UPDATE runs SET state='running' WHERE run_id=2")
        restored.commit()
        before = run_identity_rows(restored)
        for i in range(10):
            (stores.root / store_id / f"content-{i}").touch()
        monkeypatch.setattr(native, "_MAX_ENTRIES", 5)
        later = datetime.now(UTC) + timedelta(seconds=1)
        assert stores.sweep(restored, now=later, dry_run=True)["ready"] == 1
        assert stores.sweep(restored, now=later)["progress"] == 1
        with stores._index(read_only=True) as index:
            assert tuple(
                index.execute(
                    "SELECT status,orphaned FROM stores WHERE store_id=?", (store_id,)
                ).fetchone()
            ) == ("retiring", 1)
        for _ in range(10):
            later += timedelta(seconds=policy.SWEEP_SECONDS)
            result = stores.sweep(restored, now=later)
            if result.get("removed"):
                break
            assert result.get("progress") == 1
        assert result.get("removed") == 1 and not path.exists()
        assert replacement_path.read_bytes() == replacement_contents
        assert run_identity_rows(restored) == before
        assert list((stores.root / store_id).iterdir()) == []


@pytest.mark.parametrize(
    ("kind", "control"),
    [
        ("agent", "same-ref"),
        ("agent", "pending-ref"),
        *(
            (kind, control)
            for kind in ("job", "devkit", "probe")
            for control in (
                "too-close",
                "malformed-date",
                "future-date",
                "argv-old-ref",
                "argv-store-id",
                "malformed-argv",
                "escaped-argv",
                "cwd-store-id",
                "job-child",
                "agent-facts",
                "dangling-turn",
                "linked-turn",
                "old-lease",
            )
        ),
    ],
)
def test_reissued_agent_id_ambiguous_replacement_is_protected(
    reissued_agent, kind, control
):
    restored, replacement, stores, store_id, path, birth, ref = reissued_agent
    new_ref = ref if control == "same-ref" else None
    argv = (
        ["printf", ref]
        if control == "argv-old-ref"
        else ["printf", store_id]
        if control == "argv-store-id"
        else None
    )
    if control in {"malformed-argv", "escaped-argv"}:
        # A restored ledger may contain identity data not produced by the
        # current registration API. Seed it directly without disabling triggers.
        value = (
            '{"command":"synthetic"}'
            if control == "malformed-argv"
            else ('["printf","\\u006f' + ref[1:] + '"]')
        )
        restored.execute(
            "INSERT INTO runs(run_id,owner_shell_id,registration_key,kind,label,argv,cwd,evidence_path) "
            "VALUES(2,1,'reissued',?,'synthetic',?,'/synthetic','/synthetic/log')",
            (kind, value),
        )
    else:
        assert (
            register_synthetic_run(
                replacement,
                "reissued",
                kind=kind,
                ref=new_ref,
                argv=argv,
                cwd=stores.root / store_id if control == "cwd-store-id" else None,
            )
            == 2
        )
    if control in {"too-close", "malformed-date", "future-date"}:
        date = {
            "too-close": (birth + timedelta(seconds=1)).isoformat(),
            "malformed-date": "2026-02-30 12:00:00",
            "future-date": (datetime.now(UTC) + timedelta(days=200)).isoformat(),
        }[control]
        restored.execute("UPDATE runs SET created_at=? WHERE run_id=2", (date,))
    elif control == "job-child":
        insert_agent(restored, 3, ref="unrelated", parent=2, birth=datetime.now(UTC))
    elif control == "agent-facts":
        restored.execute(
            "INSERT INTO run_agents(run_id,harness,requested_model,worktree,base_commit,session_ref) "
            "VALUES(2,'codex','synthetic','/synthetic',?,'different')",
            ("a" * 40,),
        )
    elif control == "dangling-turn":
        restored.execute("PRAGMA foreign_keys=OFF")
        restored.execute("UPDATE runs SET turn_run_id=999999 WHERE run_id=2")
    elif control == "linked-turn":
        # A reference in a linked turn is evidence even on another harness.
        chat = "cv_" + "3" * 32
        insert_browser_owner(restored, chat, ref)
        msg = restored.execute(
            "INSERT INTO conversation_messages(conversation_id,sender_kind,sender_ref,message_kind,body,idempotency_key,request_hash,state,created_at,completed_at) "
            "VALUES(?,'user','1','prompt','synthetic linked turn','linked','hash','completed',?,?)",
            (chat, FRESH, FRESH),
        ).lastrowid
        turn = restored.execute(
            "INSERT INTO conversation_runs(conversation_id,shell_id,trigger_message_id,state,lease_owner,lease_expires_at,started_at,ended_at,harness_session_after) "
            "VALUES(?,2,?,'failed','synthetic',?,?,?,?)",
            (chat, msg, FRESH, FRESH, FRESH, ref),
        ).lastrowid
        restored.execute("UPDATE runs SET turn_run_id=? WHERE run_id=2", (turn,))
    restored.commit()
    before = run_identity_rows(restored)
    later = datetime.now(UTC) + timedelta(seconds=2)
    with ExitStack() as stack:
        if control == "old-lease":
            stack.enter_context(
                stores.lease(
                    store_id,
                    harness="codex",
                    version=VERSIONS["codex"],
                    surface="agent",
                    owner_ref="2",
                    session_ref=ref,
                    now=birth,
                )
            )
        result = stores.sweep(restored, now=later)
    assert result["deferred"] == 1 and result.get("removed", 0) == 0
    if control == "old-lease":
        assert result["live_lease"] == 1
    assert path.exists() and run_identity_rows(restored) == before


@pytest.mark.parametrize("kind", ["native", "unknown"])
def test_reissued_agent_id_unsupported_replacement_is_protected(reissued_agent, kind):
    restored, _, stores, _, path, _, _ = reissued_agent
    # Native is a legacy ledger kind. An unknown value models a malformed
    # restored ledger, which cannot be registered through the current API.
    if kind == "unknown":
        restored.execute("PRAGMA ignore_check_constraints=ON")
    restored.execute(
        "INSERT INTO runs(run_id,owner_shell_id,registration_key,kind,label,argv,cwd,evidence_path) "
        "VALUES(2,1,'reissued',?,'synthetic','[\"printf\"]','/synthetic','/synthetic/log')",
        (kind,),
    )
    restored.commit()
    restored.execute("PRAGMA ignore_check_constraints=OFF")
    before = run_identity_rows(restored)
    assert (
        stores.sweep(restored, now=datetime.now(UTC) + timedelta(seconds=2))[
            "missing_agent_provenance"
        ]
        == 1
    )
    assert path.exists() and run_identity_rows(restored) == before


@pytest.mark.parametrize(
    "child_ref",
    ["replacement-native-session", None, "old-private-native-session", "other-session"],
)
def test_reissued_agent_family_requires_verified_distinct_continuations(
    reissued_agent, child_ref
):
    restored, replacement, stores, _, path, _, _ = reissued_agent
    assert (
        register_synthetic_run(
            replacement, "replacement", kind="agent", ref="replacement-native-session"
        )
        == 2
    )
    restored.execute(
        "UPDATE runs SET state='done',finished_at=datetime('now') WHERE run_id=2"
    )
    restored.commit()
    assert (
        register_synthetic_run(
            replacement, "continuation", kind="agent", ref=child_ref, parent=2
        )
        == 3
    )
    before = run_identity_rows(restored)
    result = stores.sweep(restored, now=datetime.now(UTC) + timedelta(seconds=2))
    if child_ref == "replacement-native-session":
        assert result["removed"] == 1 and not path.exists()
    else:
        assert result["deferred"] == 1 and path.exists()
    assert run_identity_rows(restored) == before


def test_reissued_agent_partial_deletion_rechecks_replacement_identity(
    reissued_agent, monkeypatch
):
    restored, replacement, stores, store_id, _, _, ref = reissued_agent
    assert (
        register_synthetic_run(replacement, "reissued", kind="agent", ref="different")
        == 2
    )
    for i in range(10):
        (stores.root / store_id / f"content-{i}").touch()
    monkeypatch.setattr(native, "_MAX_ENTRIES", 5)
    now = datetime.now(UTC) + timedelta(seconds=2)
    assert stores.sweep(restored, now=now)["progress"] == 1
    remaining = list((stores.root / store_id).iterdir())
    assert remaining
    # A subsequent restored ledger reports the old ref on the reissued ID.
    restored.execute("UPDATE run_agents SET session_ref=? WHERE run_id=2", (ref,))
    restored.commit()
    before = run_identity_rows(restored)
    assert (
        stores.sweep(restored, now=now + timedelta(seconds=policy.SWEEP_SECONDS))[
            "reused_agent_owner"
        ]
        == 1
    )
    assert list((stores.root / store_id).iterdir()) == remaining
    assert run_identity_rows(restored) == before


@pytest.mark.parametrize("reference_source", ["before", "after", "retired"])
def test_reissued_agent_with_dangling_chat_reference_is_protected(
    reissued_agent, reference_source
):
    restored, replacement, stores, _, path, _, ref = reissued_agent
    assert register_synthetic_run(replacement, "reissued") == 2
    if reference_source == "retired":
        restored.execute(
            "INSERT INTO conversation_retired_sessions VALUES(?,?,?)",
            (CHAT, ref, FRESH),
        )
    else:
        turn = terminal_run(restored, message(restored, "dangling turn", FRESH))
        restored.execute(
            f"UPDATE conversation_runs SET harness_session_{reference_source}=? WHERE run_id=?",
            (ref, turn),
        )
    restored.commit()
    restored.execute("PRAGMA foreign_keys=OFF")
    restored.execute("DELETE FROM conversations WHERE conversation_id=?", (CHAT,))
    restored.commit()
    assert (
        stores.sweep(restored, now=datetime.now(UTC) + timedelta(seconds=2))[
            "unverified_conversation_reference"
        ]
        == 1
    )
    assert path.exists()


def test_reissued_agent_with_dangling_replacement_continuation_is_protected(
    reissued_agent,
):
    restored, replacement, stores, _, path, _, _ = reissued_agent
    assert (
        register_synthetic_run(
            replacement, "replacement", kind="agent", ref="different"
        )
        == 2
    )
    restored.execute(
        "UPDATE runs SET state='done',finished_at=datetime('now') WHERE run_id=2"
    )
    restored.commit()
    assert (
        register_synthetic_run(
            replacement, "child", kind="agent", ref="different", parent=2
        )
        == 3
    )
    restored.execute("PRAGMA foreign_keys=OFF")
    restored.execute("DELETE FROM runs WHERE run_id=3")
    restored.commit()
    assert (
        stores.sweep(restored, now=datetime.now(UTC) + timedelta(seconds=2))[
            "missing_agent_provenance"
        ]
        == 1
    )
    assert path.exists()


def test_reference_index_migration_preserves_populated_ledger(tmp_path):
    with closing(db_driver.connect(tmp_path / "pre-0307.db")) as engine:
        apply_schema(engine, through="0304_conversation_retention.sql")
        seed(engine)
        terminal_run(engine, message(engine, "synthetic turn", FRESH))
        insert_agent(engine, 1, ref="old-agent")
        engine.execute(
            "INSERT INTO conversation_retired_sessions VALUES(?,?,?)",
            (CHAT, "retired-ref", BIRTH.isoformat()),
        )
        engine.commit()
        before = list(engine.iterdump())
        stores = stores_at(tmp_path / "pre-upgrade-instance")
        _, path = allocate(stores, "codex", "upgrade-private-ref")
        assert (
            stores.sweep(engine, now=NOW, dry_run=True)["store_io_or_database_busy"]
            == 1
        )
        assert path.exists()
        migration = (
            MIGRATIONS / "0307_native_retention_reference_indexes.sql"
        ).read_text()
        for _ in range(2):
            engine.executescript(migration)
            after = list(engine.iterdump())
            added = [line for line in after if line not in before]
            assert len(added) == 6 and all(
                line.startswith("CREATE INDEX idx_native_retention_") for line in added
            )
            assert [line for line in after if line not in added] == before
            assert engine.execute("PRAGMA foreign_key_check").fetchall() == []
            assert stores.sweep(engine, now=NOW, dry_run=True)["ready"] == 1
        assert stores.sweep(engine, now=NOW)["removed"] == 1
        assert not path.exists()


def fence_steps(engine, stores, row, expected, *, dry_run=True):
    count = 0

    def tick():
        nonlocal count
        count += 1
        return 0

    engine.set_progress_handler(tick, 1)
    try:
        assert stores._fence(engine, row, now=NOW, dry_run=dry_run) == expected
    finally:
        engine.set_progress_handler(None, 0)
    return count


def test_ref_lookup_vm_cost_does_not_scale_with_unrelated_turns(floor):
    engine, stores = floor
    agent, _ = allocate(stores, "codex", "orphan-scale", surface="agent", owner="101")
    browser, _ = allocate(
        stores, "codex", "old-native", surface="conversation", owner=CHAT
    )
    msg = message(engine, "synthetic unrelated turn", BIRTH.isoformat())
    engine.commit()
    with stores._index(read_only=True) as con:
        rows = [
            con.execute("SELECT * FROM stores WHERE store_id=?", (store,)).fetchone()
            for store in (agent, browser)
        ]

    def measure():
        result = [
            fence_steps(engine, stores, rows[0], "orphan_ready"),
            fence_steps(engine, stores, rows[1], None),
        ]
        engine.execute("BEGIN IMMEDIATE")
        try:
            result.append(fence_steps(engine, stores, rows[1], None, dry_run=False))
            assert (
                engine.execute(
                    "SELECT harness_session_ref FROM conversations WHERE conversation_id=?",
                    (CHAT,),
                ).fetchone()[0]
                is None
            )
        finally:
            engine.rollback()
        return result

    def check_plan(sql, params, indexes):
        plan = [row[3] for row in engine.execute("EXPLAIN QUERY PLAN " + sql, params)]
        for index in indexes:
            assert any("SEARCH" in item and index in item for item in plan), plan

    def check_plans():
        ref = "orphan-scale"
        check_plan(
            native._CHAT_REFERENCES,
            ("codex", ref, ref, ref, ref, "codex"),
            (
                "idx_native_retention_chat_ref",
                "idx_native_retention_run_before",
                "idx_native_retention_run_after",
                "idx_native_retention_retired_ref",
                "idx_native_retention_chat_busy",
                "sqlite_autoindex_conversations_1",
                "sqlite_autoindex_active_shell_chats_1",
            ),
        )
        check_plan(
            native._UNVERIFIED_CHAT_REFERENCE,
            (None, ref, ref, None, ref, None),
            (
                "idx_conversation_runs_conversation_run",
                "idx_native_retention_run_before",
                "idx_native_retention_run_after",
                "idx_native_retention_retired_ref",
                "sqlite_autoindex_conversation_retired_sessions_1",
                "sqlite_autoindex_conversations_1",
                "sqlite_autoindex_active_shell_chats_1",
            ),
        )
        check_plan(
            native._AGENT_REFERENCES,
            ("codex", ref),
            ("idx_native_retention_agent_ref",),
        )

    baseline = measure()
    check_plans()
    count = 0
    for target in (50_000, 250_000):
        engine.executemany(
            "INSERT INTO conversation_runs(conversation_id,shell_id,trigger_message_id,attempt,harness_session_before,harness_session_after,state,lease_owner,lease_expires_at,started_at,ended_at) VALUES(?,1,?,?, 'other-before','other-after','failed','synthetic',?,?,?)",
            (
                (
                    CHAT,
                    msg,
                    i + 1,
                    BIRTH.isoformat(),
                    BIRTH.isoformat(),
                    BIRTH.isoformat(),
                )
                for i in range(count, target)
            ),
        )
        engine.commit()
        count = target
        measured = measure()
        print(
            f"unrelated turns={count}: agent/browser dry/browser write VM instructions {baseline} -> {measured}"
        )
        assert all(
            actual <= original + 100
            for actual, original in zip(measured, baseline, strict=True)
        )
    engine.execute("ANALYZE")
    check_plans()
    analyzed = measure()
    print(f"after ANALYZE: agent/browser dry/browser write VM instructions {analyzed}")
    assert all(
        actual <= original + 100
        for actual, original in zip(analyzed, baseline, strict=True)
    )
    # STAT4 samples can conceal the low-selectivity estimates that SQLite
    # builds with only STAT1 must use. Exercise those same estimates locally.
    if engine.execute(
        "SELECT 1 FROM sqlite_schema WHERE name='sqlite_stat4'"
    ).fetchone():
        engine.execute("DELETE FROM sqlite_stat4")
        engine.execute("ANALYZE sqlite_schema")
        engine.commit()
    check_plans()
    stat1 = measure()
    print(f"with STAT1 only: agent/browser dry/browser write VM instructions {stat1}")
    assert all(
        actual <= original + 100
        for actual, original in zip(stat1, baseline, strict=True)
    )
    # Model stale estimates from a previously dense busy-turn index and
    # expensive, low-selectivity reference indexes. With the unpinned query
    # this can select a full conversation_runs scan even on STAT4 builds.
    engine.execute(
        "UPDATE sqlite_stat1 SET stat=stat||' sz=65536' "
        "WHERE idx IN ('idx_native_retention_run_before','idx_native_retention_run_after')"
    )
    engine.execute(
        "DELETE FROM sqlite_stat1 WHERE idx='idx_native_retention_chat_busy'"
    )
    engine.execute(
        "INSERT INTO sqlite_stat1(tbl,idx,stat) VALUES"
        "('conversation_runs','idx_native_retention_chat_busy','250000 250000 sz=65536')"
    )
    engine.execute("ANALYZE sqlite_schema")
    engine.commit()
    check_plans()
    stale = measure()
    print(f"with stale STAT1: agent/browser dry/browser write VM instructions {stale}")
    assert all(
        actual <= original + 100
        for actual, original in zip(stale, baseline, strict=True)
    )
    # A real reference near the end of the populated ledger must still fence.
    engine.execute(
        "UPDATE conversation_runs SET harness_session_after='orphan-scale' WHERE trigger_message_id=? AND attempt=?",
        (msg, count),
    )
    engine.commit()
    assert (
        stores._fence(engine, rows[0], now=NOW, dry_run=True)
        == "conflicting_conversation_reference"
    )


def test_ref_lookup_vm_cost_does_not_scale_with_unrelated_chats_and_agents(floor):
    engine, stores = floor
    insert_agent(engine, 101, ref="matched-scale")
    insert_agent(engine, 103, parent=101, ref="matched-scale")
    matched, _ = allocate(
        stores, "codex", "matched-scale", surface="agent", owner="101"
    )
    orphan, _ = allocate(stores, "codex", "orphan-scale", surface="agent", owner="102")
    browser, _ = allocate(
        stores, "codex", "old-native", surface="conversation", owner=CHAT
    )
    orphan_browser, _ = allocate(
        stores,
        "codex",
        "orphan-browser",
        surface="conversation",
        owner="cv_" + "f" * 32,
    )
    with stores._index(read_only=True) as index:
        rows = [
            index.execute("SELECT * FROM stores WHERE store_id=?", (store,)).fetchone()
            for store in (matched, orphan, browser, orphan_browser)
        ]

    def measure():
        return [
            fence_steps(engine, stores, rows[0], None),
            fence_steps(engine, stores, rows[1], "orphan_ready"),
            fence_steps(engine, stores, rows[2], None),
            fence_steps(engine, stores, rows[3], "orphan_ready"),
        ]

    baseline = measure()
    count = 30_000
    ids = range(1000, 1000 + count)
    engine.executemany(
        "INSERT INTO conversations(conversation_id,shell_id,owner_user_id,harness,worktree,"
        "creation_idempotency_key,creation_request_hash,state,harness_session_ref,created_at,closed_at) "
        "VALUES(?,1,1,'codex','/synthetic',?,'hash','closed','unrelated-chat',?,?)",
        ((f"cv_{i:032x}", str(i), BIRTH.isoformat(), BIRTH.isoformat()) for i in ids),
    )
    engine.executemany(
        "INSERT INTO conversation_retired_sessions VALUES(?,'unrelated-retired',?)",
        ((f"cv_{i:032x}", BIRTH.isoformat()) for i in ids),
    )
    engine.executemany(
        "INSERT INTO runs(run_id,owner_shell_id,registration_key,kind,label,argv,cwd,"
        "state,created_at,evidence_path) VALUES(?,1,?,'agent','synthetic','[]','/synthetic','done',?,'/synthetic/log')",
        ((i, f"unrelated-{i}", BIRTH.isoformat()) for i in ids),
    )
    engine.executemany(
        "INSERT INTO run_agents(run_id,harness,requested_model,worktree,base_commit,session_ref,continues_run_id) "
        "VALUES(?,'codex','synthetic','/synthetic',?,'unrelated-agent',?)",
        ((i, "a" * 40, 1000 if i != 1000 else None) for i in ids),
    )
    engine.commit()
    engine.execute("ANALYZE")
    if engine.execute(
        "SELECT 1 FROM sqlite_schema WHERE name='sqlite_stat4'"
    ).fetchone():
        engine.execute("DELETE FROM sqlite_stat4")
        engine.execute("ANALYZE sqlite_schema")
        engine.commit()
    measured = measure()
    print(
        f"unrelated chats/agents={count}: matched/orphan agent and browser VM instructions {baseline} -> {measured}"
    )
    assert all(
        actual <= original + 100
        for actual, original in zip(measured, baseline, strict=True)
    )
    engine.execute(
        "UPDATE run_agents SET session_ref='orphan-scale' WHERE run_id=?", (ids[-1],)
    )
    engine.commit()
    assert (
        stores._fence(engine, rows[1], now=NOW, dry_run=True)
        == "conflicting_agent_reference"
    )
