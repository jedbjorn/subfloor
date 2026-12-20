"""Synthetic native stores. No harness process, real home or provider access."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import threading
from contextlib import closing, contextmanager
from datetime import timedelta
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
from test_conversation_retention import CHAT, FRESH, NOW, message, seed
from test_conversation_schema import apply_schema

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
        path = native_artifact(lease.path, harness, ref)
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
        path.write_text(json.dumps({"start_time": birth.isoformat()}))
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


def test_v1_ownership_index_upgrades_without_refreshing_birth(floor):
    engine, stores = floor
    _, path = allocate(stores, "vibe", "named")
    with closing(sqlite3.connect(stores.index)) as con:
        con.execute("ALTER TABLE stores DROP COLUMN recovered")
        con.execute("PRAGMA user_version=1")
        con.commit()
    assert stores.sweep(engine, now=NOW, dry_run=True)["ready"] == 1
    with closing(sqlite3.connect(stores.index)) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 1
    assert stores.sweep(engine, now=NOW)["removed"] == 1
    with stores._index(read_only=True) as index:
        assert index.execute("PRAGMA user_version").fetchone()[0] == 2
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
        assert con.execute("PRAGMA user_version").fetchone()[0] == 2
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
        assert con.execute("PRAGMA user_version").fetchone()[0] == 2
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
    attempted = 0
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
        nonlocal attempted
        if op == native.fcntl.LOCK_EX:
            with attempted_lock:
                attempted += 1
                if attempted == len(VERSIONS) + 1:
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
        assert version == 2 and 1 <= count <= len(VERSIONS)
    assert len(set(ids)) == len(VERSIONS)
    with stores._index(read_only=True) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 2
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
