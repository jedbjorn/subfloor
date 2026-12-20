"""Synthetic writer and stdio app-server only, with no installed harness fallback."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / ".super-coder" / "scripts")
)

import codex_retirement as retirement
import conversation_retention as policy
import instance_state
import native_launch
import native_session_retention as native
from test_conversation_schema import apply_schema

WRITER = """
import datetime, json, os, pathlib, sqlite3, sys, time
root = pathlib.Path(os.environ['CODEX_HOME'])
stamp = f'{time.time_ns() // 1_000_000:012x}'
ref = stamp[:8] + '-' + stamp[8:] + '-7000-8000-000000000001'
birth = datetime.datetime.now(datetime.UTC).isoformat(timespec='milliseconds')
day = datetime.datetime.now(datetime.UTC).strftime('%Y/%m/%d')
path = root / 'sessions' / day / ('rollout-' + day.replace('/', '-') + 'T00-00-00-' + ref + '.jsonl')
path.parent.mkdir(parents=True, exist_ok=True)
meta = dict(id=ref, session_id=ref, source='exec', originator='codex_exec', cli_version='0.178.0', cwd=os.getcwd(), timestamp=birth)
path.write_text(json.dumps({'type':'session_meta','payload':meta})+'\\n'+'synthetic conversation\\n')
con = sqlite3.connect(root / 'state_5.sqlite')
con.executescript("CREATE TABLE threads(id TEXT PRIMARY KEY, rollout_path TEXT, created_at_ms INTEGER); CREATE TABLE thread_spawn_edges(parent_thread_id TEXT, child_thread_id TEXT PRIMARY KEY); CREATE TABLE backfill_state(id INTEGER PRIMARY KEY, status TEXT); INSERT INTO backfill_state VALUES(1,'complete');")
con.execute('INSERT INTO threads VALUES(?,?,?)', (ref, str(path), round(datetime.datetime.fromisoformat(birth).timestamp()*1000)))
con.commit()
extra = [sqlite3.connect(root / name) for name in ('logs_2.sqlite','goals_1.sqlite','memories_1.sqlite','queue_1.sqlite')]
for db in extra:
    db.execute('CREATE TABLE synthetic_thread_data(thread_id TEXT, body TEXT)')
    db.executemany('INSERT INTO synthetic_thread_data VALUES(?,?)', [(ref,'owned'),('foreign','unrelated')])
    db.commit()
print(json.dumps({'type':'thread.started','thread_id':ref}), flush=True)
sys.stdin.readline()
time.sleep(float(os.environ.get('FAKE_WRITER_TAIL', '0')))
con.close()
"""
RPC = """
import json, os, pathlib, sqlite3, sys
proof = json.loads(os.environ['FAKE_PROOF'])
root = pathlib.Path(os.environ['CODEX_HOME'])
state = open(root / 'state_5.sqlite', 'rb')
extra = [open(root / name, 'rb') for name in ('logs_2.sqlite','goals_1.sqlite','memories_1.sqlite','queue_1.sqlite')]
thread = dict(id=proof['thread_id'], sessionId=proof['thread_id'], path=proof['path'], createdAt=int(__import__('datetime').datetime.fromisoformat(proof['birth']).timestamp()), cliVersion='0.178.0', source='exec', cwd=proof['cwd'], originator='codex_exec', ephemeral=False, parentThreadId=None, forkedFromId=None, status={'type':'notLoaded'})
mode = os.environ.get('FAKE_MODE')
for line in sys.stdin:
    request = json.loads(line)
    method = request['method']
    with open(os.environ['FAKE_CALLS'], 'a') as calls:
        calls.write(method+'\\n')
    if method == 'initialize':
        assert request['params']['capabilities']['experimentalApi'] is True
        result = dict(codexHome=str(root), platformOs='linux', platformFamily='unix', userAgent='synthetic/0.178.0')
    elif method == 'initialized':
        continue
    elif method == 'config/read':
        features = dict.fromkeys(('local_thread_store_compression','background_paginated_rollout_migration','memories','external_agent_memory_import','remote_control','remote_plugin','plugins','apps'), False)
        if mode == 'config-conflict': features['background_paginated_rollout_migration'] = True
        result = {'config': {'features':features}, 'origins':{}}
    elif method == 'configRequirements/read':
        result = {'requirements':None}
    elif method == 'thread/read':
        assert request['params'] == {'threadId':proof['thread_id'], 'includeTurns':False}
        if mode == 'active': thread['status'] = {'type':'active', 'activeFlags':[]}
        if mode == 'wrong-path': thread['path'] += '.other'
        result = {'thread':thread}
    elif method == 'thread/list':
        assert request['params']['limit'] == 1 and request['params']['useStateDbOnly'] is True
        result = {'data':[{'id':'foreign-child'}] if mode == 'child' else [], 'nextCursor':None}
    elif method == 'thread/loaded/list':
        result = {'data':[], 'nextCursor':None}
        if mode == 'wal-drift': (root / 'state_5.sqlite-wal').write_bytes(b'uncheckpointed')
        if mode == 'graph-drift':
            db = sqlite3.connect(root / 'state_5.sqlite')
            db.execute('INSERT OR IGNORE INTO thread_spawn_edges VALUES(?,?)', (proof['thread_id'],'hidden-child'))
            db.commit(); db.close()
    elif method == 'thread/delete':
        assert request['params'] == {'threadId':proof['thread_id']}
        if mode == 'delete-error':
            print(json.dumps({'id':request['id'], 'error':{'code':-32600,'message':'synthetic active writer'}}), flush=True)
            continue
        if mode != 'delete-noop':
            pathlib.Path(proof['path']).unlink()  # fake native implementation, synthetic data only
            con = sqlite3.connect(root / 'state_5.sqlite')
            con.execute('DELETE FROM threads WHERE id=?', (proof['thread_id'],))
            con.commit()
            con.close()
            for name in ('logs_2.sqlite','goals_1.sqlite','memories_1.sqlite','queue_1.sqlite'):
                db = sqlite3.connect(root / name)
                db.execute('DELETE FROM synthetic_thread_data WHERE thread_id=?', (proof['thread_id'],))
                db.commit(); db.close()
        result = {}
    else:
        raise AssertionError('unexpected RPC '+method)
    if mode == 'malformed':
        print('oops', flush=True)
    else:
        print(json.dumps({'id':request['id'], 'result':result}), flush=True)
"""


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    if sys.platform != "linux":
        pytest.skip("direct native process observation is Linux-only")
    root = tmp_path / "codex"
    root.mkdir()
    private = tmp_path / "instance"
    private.mkdir(mode=0o700)
    cwd = tmp_path / "worktree"
    cwd.mkdir()
    binary = Path(sys.executable).resolve()
    # The synthetic writer is executed directly by the private interpreter.
    # It holds a synthetic DB descriptor until the supervisor observes it.
    (cwd / "exec").write_text(WRITER)
    (root / "auth.json").write_text("synthetic auth")
    (root / "config.toml").write_text("synthetic config")
    stores = native.NativeStores(instance_state.InstanceState("synthetic", private))
    owner = native.agent_owner_ref(1, 1, "registration")
    env = {"HOME": str(tmp_path), "CODEX_HOME": str(root), "PATH": str(binary.parent)}
    launch = SimpleNamespace(
        harness="codex",
        version=retirement.VERSION,
        lease=None,
        prior=None,
        stores=stores,
        env=env,
        cwd=cwd,
    )
    stores.state.database.touch()
    monkeypatch.setattr(
        native_launch, "observed_version", lambda *a, **k: retirement.VERSION
    )
    witness = retirement.LaunchWitness.begin(
        launch, [str(binary), "exec"], owner, tmp_path / "engine"
    )
    assert witness is not None
    # Timestamp serialization has millisecond precision in upstream.
    time.sleep(0.01)
    with subprocess.Popen(
        [str(binary), "exec"],
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as writer:
        ref = json.loads(writer.stdout.readline())["thread_id"]
        witness.observe(writer.pid)
        assert witness.sqlite_identity is not None
        writer.stdin.write(b"\n")
        writer.stdin.flush()
        assert writer.wait(timeout=3) == 0
    (path,) = retirement.rollout_paths(root)
    birth, _ = retirement.root_birth(path, ref, cwd)
    receipt = {
        "mode": "shared",
        "owner_ref": "1",
        "version": retirement.VERSION,
        "session_ref": ref,
        "native_path": str(path),
        "created_at": birth.isoformat(),
    }
    assert witness.finish(receipt, ref, 0)
    assert not witness.finish(receipt, ref, 0)  # immutable one-time publication
    proof = retirement.load_receipt(stores, owner)
    rpc = tmp_path / "fake_rpc.py"
    rpc.write_text(RPC)
    calls = tmp_path / "rpc_calls"
    env.update(FAKE_PROOF=json.dumps(proof), FAKE_CALLS=str(calls))
    popen = subprocess.Popen

    def fake_server(argv, **kwargs):
        assert argv[:4] == [str(binary), "app-server", "--listen", "stdio://"]
        assert kwargs["env"]["CODEX_INTERNAL_APP_SERVER_REMOTE_CONTROL_DISABLED"] == "1"
        return popen([str(binary), str(rpc)], **kwargs)

    monkeypatch.setattr(retirement.subprocess, "Popen", fake_server)
    monkeypatch.setattr(
        native_launch, "observed_version", lambda *a, **k: retirement.VERSION
    )
    monkeypatch.setattr(retirement, "process_alive", lambda *a: False)
    with closing(sqlite3.connect(stores.state.database)) as con:
        con.row_factory = sqlite3.Row
        apply_schema(con)
        con.execute("INSERT INTO users(user_id,username) VALUES(1,'synthetic')")
        con.execute(
            "INSERT INTO shells(shell_id,display_name,shortname,flavor,system_prompt,user_id) VALUES(1,'Synthetic','s1','dev','x',1)"
        )
        con.execute(
            "INSERT INTO runs(run_id,owner_shell_id,registration_key,kind,label,argv,cwd,state,exit_code,evidence_path,created_at) VALUES(1,1,'registration','agent','x','[]',?,'done',0,?,?)",
            (str(cwd), str(tmp_path / "log"), witness.started.isoformat()),
        )
        con.execute(
            "INSERT INTO run_agents(run_id,harness,requested_model,session_ref,worktree,base_commit,native_launch_json) VALUES(1,'codex','x',?,?,?,?)",
            (ref, str(cwd), "a" * 40, json.dumps(receipt)),
        )
        yield SimpleNamespace(
            con=con,
            stores=stores,
            env=env,
            birth=birth,
            path=path,
            root=root,
            proof=proof,
            calls=calls,
            witness=witness,
            receipt=receipt,
            engine=tmp_path / "engine",
        )


def inspect(case, *, now=None, quiescent=True, apply=False):
    case.con.commit()
    return retirement.inspect_candidate(
        case.engine,
        case.stores,
        1,
        now=now or case.birth + policy.MAX_AGE,
        offline_quiescent=quiescent,
        env=case.env,
        apply=apply,
    )


def test_exact_candidate_and_no_deletion(candidate):
    before = {
        p: p.read_bytes()
        for p in (
            candidate.path,
            candidate.root / "state_5.sqlite",
            candidate.root / "auth.json",
            candidate.root / "config.toml",
        )
    }
    with pytest.raises(native.StoreRefusal, match="cutoff"):
        inspect(
            candidate, now=candidate.birth + policy.MAX_AGE - timedelta(microseconds=1)
        )
    with pytest.raises(native.StoreRefusal, match="quiescence"):
        inspect(candidate, quiescent=False)
    assert not candidate.calls.exists()
    result = inspect(candidate)
    assert (
        result["thread_id"] == candidate.proof["thread_id"]
        and result["status"] == "offline_candidate"
    )
    assert result["deletion_authorized"] is False
    assert candidate.calls.read_text().splitlines() == [
        "initialize",
        "initialized",
        "thread/read",
        *["thread/list"] * 4,
        "thread/loaded/list",
        "thread/read",
    ]
    assert {p: p.read_bytes() for p in before} == before


@pytest.mark.parametrize(
    "mode,reason",
    [("active", "liveness"), ("wrong-path", "identity"), ("child", "family_conflict")],
)
def test_rpc_deferrals(candidate, mode, reason):
    candidate.env["FAKE_MODE"] = mode
    with pytest.raises(native.StoreRefusal, match=reason):
        inspect(candidate)
    assert "thread/delete" not in candidate.calls.read_text()


def test_spawn_orphan_fails_before_rpc(candidate):
    # The native list API joins threads and would omit this edge.
    with closing(sqlite3.connect(candidate.root / "state_5.sqlite")) as con:
        con.execute(
            "INSERT INTO thread_spawn_edges VALUES(?, 'missing-row')",
            (candidate.proof["thread_id"],),
        )
        con.commit()
    with pytest.raises(native.StoreRefusal, match="native_state_family_conflict"):
        inspect(candidate)
    assert not candidate.calls.exists()


def test_continuation_and_liveness_fences(candidate, monkeypatch):
    monkeypatch.setattr(retirement, "process_alive", lambda *a: None)
    with pytest.raises(native.StoreRefusal, match="liveness"):
        inspect(candidate)
    monkeypatch.setattr(retirement, "process_alive", lambda *a: False)
    candidate.con.execute(
        "INSERT INTO runs(run_id,owner_shell_id,registration_key,kind,label,argv,cwd,evidence_path) VALUES(2,1,'continue','agent','x','[]','/synthetic','/synthetic/log')"
    )
    candidate.con.execute(
        "INSERT INTO run_agents(run_id,harness,requested_model,worktree,base_commit,continues_run_id) VALUES(2,'codex','x','/synthetic','abc',1)"
    )
    with pytest.raises(native.StoreRefusal, match="continuation"):
        inspect(candidate)
    assert not candidate.calls.exists()


def test_changed_rollout_and_reissued_registration(candidate):
    candidate.path.write_text(candidate.path.read_text() + "later external writer\n")
    with pytest.raises(native.StoreRefusal, match="storage_changed"):
        inspect(candidate)
    # Simulate restored/reissued numeric ID using a distinct registration.
    candidate.con.execute("DROP TRIGGER runs_identity_immutable")
    candidate.con.execute(
        "UPDATE runs SET registration_key='replacement' WHERE run_id=1"
    )
    with pytest.raises(FileNotFoundError):
        inspect(candidate)
    assert not candidate.calls.exists()


def test_preexisting_reference_is_never_minted(candidate):
    witness = candidate.witness
    witness.before = [candidate.path]
    witness.owner = native.agent_owner_ref(2, 1, "new-registration")
    assert not witness.finish(candidate.receipt, candidate.proof["thread_id"], 0)
    with pytest.raises(FileNotFoundError):
        retirement.load_receipt(candidate.stores, witness.owner)
    assert not candidate.calls.exists()


def test_supervisor_publishes_original_witness(tmp_path, monkeypatch):
    """Use the production supervisor and native_launch with a synthetic writer."""
    if sys.platform != "linux":
        pytest.skip("direct native process observation is Linux-only")
    import job
    import job_agent

    engine = tmp_path / "repo" / ".super-coder"
    jobdir = engine / "run" / "runs" / "1"
    jobdir.mkdir(parents=True)
    cwd = engine.parent / ".sc-worktrees" / "agent-1"
    cwd.mkdir(parents=True)
    root = tmp_path / "codex"
    root.mkdir()
    private = tmp_path / "instance"
    private.mkdir(mode=0o700)
    stores = native.NativeStores(instance_state.InstanceState("synthetic", private))
    stores.state.database.touch()
    owner = native.agent_owner_ref(1, 1, "registration")
    binary = Path(sys.executable).resolve()
    (cwd / "exec").write_text(WRITER)
    env = {
        "HOME": str(tmp_path),
        "CODEX_HOME": str(root),
        "PATH": str(binary.parent),
        "FAKE_WRITER_TAIL": "0.4",
    }
    meta = {
        "run_id": 1,
        "cwd": str(cwd),
        "started_at": job._now(),
        "cmd": [str(binary), "exec"],
        "agent": {
            "harness": "codex",
            "base_commit": "a" * 40,
            "ownership_ref": owner,
            "result": {"source": "file"},
            "session": {
                "source": "event",
                "select": {"type": "thread.started"},
                "field": "thread_id",
            },
        },
    }
    job.write_meta(jobdir, meta)
    monkeypatch.setattr(job_agent, "create_worktree_or_fail", lambda *a, **k: cwd)
    monkeypatch.setattr(job_agent, "materialize_argv", lambda *a: (meta["cmd"], None))
    monkeypatch.setattr(job_agent, "child_environment", lambda *a, **k: env.copy())
    monkeypatch.setattr(job.agent_scratch, "environment", lambda *a, **k: {})
    monkeypatch.setattr(
        native_launch, "observed_version", lambda *a, **k: retirement.VERSION
    )
    monkeypatch.setattr(native_launch, "stores_for_launch", lambda *a: stores)
    monkeypatch.setattr(job, "_api", lambda *a, **k: {})
    monkeypatch.setattr(job, "_kill_group", lambda *a: None)
    monkeypatch.setattr(job, "_in_worktree", lambda *a: {})
    monkeypatch.setattr(job, "_stop_strays", lambda *a: None)
    monkeypatch.setattr(job, "POLL", 0.02)
    monkeypatch.setattr(
        job_agent,
        "worktree_state",
        lambda *a: {"unchanged": False, "head_commit": None, "uncommitted": False},
    )
    assert job.supervise_agent(jobdir, meta, lambda *a: None) == 0
    facts = json.loads((jobdir / job_agent.AGENT_FACTS_FILE).read_text())
    proof = retirement.load_receipt(stores, owner)
    assert proof["thread_id"] == facts["session_ref"]
    assert proof["birth"] == facts["native_launch"]["created_at"]
    assert facts["native_launch"]["mode"] == "shared"
    assert Path(proof["path"]).exists()


def test_checkpoint_and_alias_deferrals(candidate):
    wal = candidate.root / "state_5.sqlite-wal"
    wal.touch()
    with pytest.raises(native.StoreRefusal, match="checkpoint"):
        inspect(candidate)
    wal.rename(candidate.root / "synthetic-wal-saved")
    alias = candidate.path.with_name("rollout-2026-12-20T00-00-00-alternate.jsonl")
    alias.write_bytes(candidate.path.read_bytes())
    with pytest.raises(native.StoreRefusal, match="family_conflict"):
        inspect(candidate)
    assert not candidate.calls.exists()


def test_engine_replacement_defers(candidate):
    database = Path(candidate.proof["database"])
    candidate.con.commit()
    database.rename(database.with_suffix(".prior"))
    with closing(sqlite3.connect(database)) as replacement:
        candidate.con.backup(replacement)
    with pytest.raises(native.StoreRefusal, match="engine_database_changed"):
        inspect(candidate)
    assert not candidate.calls.exists()


def capture_usage(candidate):
    captured = (candidate.birth + timedelta(seconds=2)).isoformat()
    candidate.con.execute(
        "INSERT INTO session_token_usage(harness,harness_session_ref,model,status,parser_version,captured_at,run_id,shell_id) VALUES('codex',?,'model','ok','1',?,1,1)",
        (str(candidate.path), captured),
    )
    candidate.con.execute(
        "UPDATE run_agents SET usage_json=? WHERE run_id=1",
        (json.dumps({"swept_at": captured, "input_tokens": 7}),),
    )


def test_offline_native_apply_uses_exact_rpc(candidate):
    with pytest.raises(native.StoreRefusal, match="usage_capture_required"):
        inspect(candidate, apply=True)
    assert not candidate.calls.exists()
    capture_usage(candidate)
    unrelated = candidate.path.with_name(
        "rollout-2026-12-20T00-00-00-01933ac2-3c00-7000-8000-000000000003.jsonl"
    )
    foreign = {"id": "foreign", "session_id": "foreign", "source": "cli"}
    unrelated.write_text(
        json.dumps({"type": "session_meta", "payload": foreign}) + "\n"
    )
    before = {
        p: p.read_bytes()
        for p in (
            unrelated,
            candidate.root / "auth.json",
            candidate.root / "config.toml",
        )
    }
    result = inspect(candidate, apply=True)
    assert result["status"] == "native_logical_deleted"
    assert result["coverage"] == "native_logical_only"
    assert candidate.calls.read_text().splitlines().count("thread/delete") == 1
    assert not candidate.path.exists()
    assert {p: p.read_bytes() for p in before} == before
    for name in retirement.CORE_DATABASES[1:]:
        with closing(sqlite3.connect(candidate.root / name)) as db:
            assert db.execute(
                "SELECT thread_id,body FROM synthetic_thread_data"
            ).fetchall() == [("foreign", "unrelated")]
    assert (
        candidate.con.execute("SELECT run_id FROM session_token_usage").fetchone()[0]
        == 1
    )
    with pytest.raises((native.StoreRefusal, FileNotFoundError)):
        inspect(candidate, apply=True)
    assert candidate.calls.read_text().splitlines().count("thread/delete") == 1


@pytest.mark.parametrize(
    "mode,reason",
    [
        ("config-conflict", "maintenance_config"),
        ("wal-drift", "checkpoint"),
        ("graph-drift", "family_conflict"),
    ],
)
def test_apply_pre_rpc_conflicts(candidate, mode, reason):
    capture_usage(candidate)
    candidate.env["FAKE_MODE"] = mode
    with pytest.raises(native.StoreRefusal, match=reason):
        inspect(candidate, apply=True)
    assert "thread/delete" not in candidate.calls.read_text()
    assert candidate.path.exists()


@pytest.mark.parametrize("mode", ["delete-error", "delete-noop"])
def test_native_apply_indeterminate_never_retries(candidate, mode):
    capture_usage(candidate)
    candidate.env["FAKE_MODE"] = mode
    with pytest.raises(native.StoreRefusal, match="outcome_indeterminate"):
        inspect(candidate, apply=True)
    assert candidate.calls.read_text().splitlines().count("thread/delete") == 1
    with pytest.raises(native.StoreRefusal, match="already_attempted"):
        inspect(candidate, apply=True)
    assert candidate.calls.read_text().splitlines().count("thread/delete") == 1


def test_shared_instance_lease_excludes_apply(candidate):
    import state_relocation

    capture_usage(candidate)
    with (
        state_relocation.shared_runtime(
            candidate.stores.state, command="synthetic-test"
        ),
        pytest.raises(state_relocation.MaintenanceLeaseContended),
    ):
        inspect(candidate, apply=True)
    assert not candidate.calls.exists()


def test_duplicate_native_state_path_fails_before_rpc(candidate):
    with closing(sqlite3.connect(candidate.root / "state_5.sqlite")) as con:
        con.execute("INSERT INTO threads VALUES('foreign',?,0)", (str(candidate.path),))
        con.commit()
    with pytest.raises(native.StoreRefusal, match="native_state_path_conflict"):
        inspect(candidate)
    assert not candidate.calls.exists()


def test_rpc_output_budget_refuses(candidate, monkeypatch):
    monkeypatch.setattr(retirement, "MAX_RPC", 32)
    with pytest.raises(native.StoreRefusal, match="output_budget"):
        inspect(candidate)
    assert "thread/delete" not in candidate.calls.read_text()
