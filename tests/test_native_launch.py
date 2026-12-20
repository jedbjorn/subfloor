"""Launch ownership through real job verbs and synthetic native writers only."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / ".super-coder" / "scripts")
)

import conversation_retention as policy
import instance_state
import job
import migrate
import migration
import native_launch
import native_session_retention as native
import runs
from job_agent_fixtures import STUBS, DelegationCase
from test_conversation_schema import MIGRATIONS, apply_schema
from test_job_agent_ledger import agent_payload
from test_runs import wait_for

VIBE_ROUTE = partial(
    native_launch.vibe_session_route, session_prefix="session", enabled=True
)


def test_kimi_exact_probe_legacy_deadline_and_invalid_evidence(tmp_path):
    cwd = tmp_path / "worktree"
    cwd.mkdir()
    root = tmp_path / "kimi"
    ref = "session_1234abcd"
    path = root / "sessions" / "wd_original" / ref / "state.json"
    path.parent.mkdir(parents=True)
    now = datetime.now(UTC).replace(microsecond=0)
    metadata = {"id": ref, "cwd": str(cwd), "createdAt": now.timestamp() * 1000}
    path.write_text(json.dumps(metadata))
    args = {
        "stores": None,
        "harness": "kimi",
        "version": "2.5.3",
        "surface": "agent",
        "owner_ref": "1",
        "cwd": cwd,
        "env": {"HOME": str(tmp_path), "KIMI_CODE_HOME": str(root)},
        "started_at": now,
        "now": now,
    }

    def observe(**overrides):
        with native_launch.prepare_launch(**{**args, **overrides}) as launch:
            return launch.evidence(ref, now=now)

    def resume(prior=None, **overrides):
        with native_launch.prepare_launch(
            **{**args, **overrides}, session_ref=ref, prior=prior
        ) as launch:
            return launch.evidence(ref, now=now)

    initial = observe()
    assert initial["native_path"] == str(path)
    assert initial["created_at"] == now.isoformat()
    assert resume(initial) == initial
    assert resume()["created_at"] == initial["created_at"]

    # A legacy Kimi state has previously been accepted without an explicit
    # ID or cwd. It still requires a unique exact directory and valid birth.
    path.write_text(json.dumps({"createdAt": now.isoformat()}))
    legacy = observe(version="0.33.0")
    assert legacy["created_at"] == now.isoformat()
    assert resume(legacy, version="0.33.0") == legacy
    assert observe()["reason"] == "shared_evidence_unavailable"

    for bad in (
        {**metadata, "id": "different-session"},
        {**metadata, "cwd": str(tmp_path / "other")},
        {**metadata, "workDir": str(tmp_path / "other")},
        {**metadata, "createdAt": -1e300},
        {key: value for key, value in metadata.items() if key != "id"},
    ):
        path.write_text(json.dumps(bad))
        assert observe()["reason"] == "shared_evidence_unavailable"
        with pytest.raises(native.StoreRefusal, match="unverified_native_birth"):
            resume(initial)
        with pytest.raises(native.StoreRefusal, match="unverified_native_birth"):
            resume()
    path.write_text("[" * 2000 + "0" + "]" * 2000)
    assert observe()["reason"] == "shared_evidence_unavailable"
    with pytest.raises(native.StoreRefusal, match="unverified_native_birth"):
        resume(initial)

    # A hit with missing or linked state is an invalid hit, never a miss.
    path.unlink()
    with pytest.raises(native.StoreRefusal, match="shared_session_unverified"):
        resume(initial)
    other = tmp_path / "unrelated-state.json"
    other.write_text(json.dumps(metadata))
    path.symlink_to(other)
    assert observe()["reason"] == "shared_evidence_unavailable"
    with pytest.raises(native.StoreRefusal, match="unsafe_native_artifact|shared_session_unverified"):
        resume(initial)
    path.unlink()
    path.write_text(json.dumps(metadata))
    duplicate_bucket = root / "sessions" / "wd_duplicate"
    duplicate_bucket.mkdir()
    (duplicate_bucket / ref).symlink_to(path.parent, target_is_directory=True)
    with pytest.raises(native.StoreRefusal, match="unsafe_native_artifact"):
        resume(initial)
    (duplicate_bucket / ref).unlink()
    duplicate_bucket.rmdir()
    duplicate = duplicate_bucket / ref / "state.json"
    duplicate.parent.mkdir(parents=True)
    duplicate.write_text(json.dumps({**metadata, "createdAt": metadata["createdAt"] - 1000}))
    ambiguous = observe()
    assert ambiguous["reason"] == "shared_evidence_unavailable"
    with pytest.raises(native.StoreRefusal, match="ambiguous_shared_reference"):
        resume()
    with pytest.raises(native.StoreRefusal, match="shared_session_unverified"):
        resume(ambiguous)
    duplicate.unlink()
    duplicate.parent.rmdir()
    duplicate_bucket.rmdir()
    duplicate_bucket.symlink_to(path.parent.parent, target_is_directory=True)
    with pytest.raises(native.StoreRefusal, match="unsafe_native_artifact"):
        resume(initial)
    duplicate_bucket.unlink()

    # Expiry applies even when the ledger has no prior native receipt.
    path.write_text(json.dumps({**metadata, "createdAt": (now - timedelta(days=31)).timestamp() * 1000}))
    with pytest.raises(native.StoreRefusal, match="session_retired"):
        resume()
    assert observe()["reason"] == "shared_reference_predates_launch"
    path.write_text(json.dumps(metadata))

    # A deadline or cancellation after the only hit still invalidates the
    # entire scan. A partial scan can neither admit a legacy resume nor
    # return an otherwise valid receipt.
    with mock.patch.object(native_launch.time, "monotonic", side_effect=[0, 0, 0, 6]):
        assert observe()["reason"] == "shared_evidence_unavailable"
    with (
        mock.patch.object(native_launch.time, "monotonic", side_effect=[0, 0, 0, 6]),
        pytest.raises(native.StoreRefusal, match="shared_lookup_budget"),
    ):
        resume(initial)
    with (
        mock.patch.object(native_launch.time, "monotonic", side_effect=[0, 0, 0, 6]),
        pytest.raises(native.StoreRefusal, match="shared_lookup_budget"),
    ):
        resume()
    cancelled = iter((False, False, True))
    with pytest.raises(native.StoreRefusal, match="shared_lookup_cancelled"):
        resume(initial, cancelled=lambda: next(cancelled))
    assert resume(initial) == initial


def test_kimi_workspace_probe_only_fully_validates_exact_hit(tmp_path):
    root = tmp_path / "home"
    sessions = root / "sessions"
    sessions.mkdir(parents=True)
    for n in range(5000):
        (sessions / f"wd_unrelated_{n:012x}").mkdir()
    cwd = tmp_path / "worktree"
    cwd.mkdir()
    now = datetime.now(UTC).replace(microsecond=0)
    ref = "session_1234abcd"
    path = sessions / "wd_original" / ref / "state.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"id": ref, "cwd": str(cwd), "createdAt": now.timestamp() * 1000}))
    with (
        mock.patch.object(native, "_native_path", wraps=native._native_path) as validate,
        mock.patch.object(native, "_metadata", wraps=native._metadata) as metadata,
    ):
        assert native_launch._shared_primary("kimi", "2.5.3", root, ref, cwd, now, None) == (
            path, now.timestamp()
        )
        validate.assert_called_once()
        metadata.assert_called_once()


class NativeJobLaunchTest(DelegationCase, unittest.TestCase):
    def setUp(self):
        super().setUp()
        base = Path(self.temp.name)
        home = base / "home"
        home.mkdir(mode=0o700)
        self.engine.mkdir(parents=True, exist_ok=True)
        (self.engine / "instance.json").write_text("{}")
        self.env.update(
            HOME=str(home),
            XDG_STATE_HOME=str(base / "state"),
            STUB_NATIVE_STORAGE="1",
            CLAUDE_CONFIG_DIR=str(home / ".claude"),
            CODEX_HOME=str(home / ".codex"),
            KIMI_CODE_HOME=str(home / ".kimi-code"),
            XDG_DATA_HOME=str(home / ".local/share"),
            OPENCODE_DB=str(home / ".local/share/opencode/opencode.db"),
        )
        state = instance_state.resolve(
            instance_config=self.engine / "instance.json", environ=self.env
        )
        self.native = native.NativeStores(state)
        self.config = home / "config-sentinel"
        self.config.write_text("synthetic auth and configuration sentinel")
        self.unrelated = home / "unrelated-session.jsonl"
        self.unrelated.write_text("unrelated synthetic transcript")

    def test_detached_probe_and_launch_use_same_disk_scratch(self):
        scratch = Path(self.temp.name) / "scratch"
        scratch.mkdir(mode=0o700)
        probes = Path(self.temp.name) / "probe-scratch.jsonl"
        self.env.update(TMPDIR=str(scratch), STUB_PROBE_TMP=str(probes))
        first = self.finished(self.launch("RESULT:first", harness="claude"))
        second = self.finished(self.continue_run(first, "RESULT:second"))
        expected = dict.fromkeys(("TMPDIR", "TMP", "TEMP"), str(scratch))
        self.assertEqual([json.loads(line) for line in probes.read_text().splitlines()],
                         [expected, expected])
        for start in self.starts():
            self.assertEqual({key: start["env"][key] for key in expected}, expected)
        self.assertEqual(len(self.starts()), 2)
        self.assertEqual(first["agent"]["native_launch"], second["agent"]["native_launch"])

    def test_codex_detached_current_rollout_ignores_large_archive(self):
        archive = Path(self.env["CODEX_HOME"]) / "archived_sessions"
        archive.mkdir(parents=True)
        for n in range(native_launch._MAX_CANDIDATES + 1):
            (archive / f"rollout-2026-01-01T12-00-00-unrelated-{n}.jsonl").touch()
        sentinel = archive / "rollout-2026-01-01T12-00-00-unrelated-0.jsonl"
        sentinel.write_text("synthetic unrelated archive")
        first = self.finished(self.launch("RESULT:first", harness="codex"))
        receipt = first["agent"]["native_launch"]
        self.assertEqual(receipt["version"], "0.178.0")
        self.assertIsNotNone(receipt["created_at"], receipt)
        self.assertTrue(Path(receipt["native_path"]).is_relative_to(archive.parent / "sessions"))
        continued = self.finished(self.continue_run(first, "RESULT:continued"))
        self.assertEqual(continued["agent"]["native_launch"], receipt)
        self.assertEqual(len(self.starts()), 2)
        self.assertEqual(len(list(archive.iterdir())), native_launch._MAX_CANDIDATES + 1)
        self.assertEqual(sentinel.read_text(), "synthetic unrelated archive")

    def test_codex_shared_writers_and_owned_expiry_control(self):
        """The shipped job route cannot claim mixed Codex storage as its own."""
        root = Path(self.env["CODEX_HOME"])
        root.mkdir()
        sql = root.parent / "configured-sqlite"
        sql.mkdir()
        self.env.update(CODEX_SQLITE_HOME=str(sql), SC_INVOCATION_CWD=str(self.root),
                        SC_PROJECT_ENGINE=str(job.ENGINE))
        for name in ("auth.json", "config.toml", "hooks.json"):
            (root / name).write_text(f"synthetic {name}")
        external = root / "archived_sessions" / "unrelated.jsonl"
        external.parent.mkdir()
        external.write_text("unrelated synthetic transcript")
        for name in ("state_5.sqlite", "logs_2.sqlite", "thread_history_1.sqlite"):
            with closing(sqlite3.connect(sql / name)) as db:
                db.execute("CREATE TABLE content(ref TEXT, body TEXT)")
                db.execute("INSERT INTO content VALUES('external', 'unrelated')")
                db.commit()

        supervisors = []

        def detach(jobdir):
            # Run the real supervisor in a separate process, with only the
            # host-wide process enumeration replaced. This fake writer does
            # not spawn strays, and the test need not observe other processes.
            child = subprocess.Popen([
                sys.executable, "-c",
                ("import sys; sys.path.insert(0, sys.argv[1]); import job; "
                 "job._processes = lambda: {}; sys.exit(job.main(sys.argv[2:]))"),
                str(Path(job.__file__).parent), "_supervise", str(jobdir),
            ], cwd=self.root, env=self.env, start_new_session=True)
            supervisors.append(child)
            return child

        def newest():
            return self.finished(job._api("GET", "/_sc/runs")["runs"][0])

        brief = "CODEX_SIDECARS:1\nRESULT:synthetic"
        with (mock.patch.dict(os.environ, self.env, clear=True),
              mock.patch.object(job, "_detach_supervisor", side_effect=detach)):
            try:
                self.assertEqual(job.main(["agent", "--harness", "codex", "--model", "model-x",
                                           "--brief", brief]), 0)
                first = newest()
                receipt = first["agent"]["native_launch"]
                self.assertEqual(receipt["mode"], "shared")
                self.assertEqual(receipt["version"], "0.178.0")
                self.assertIsNone(receipt["store_id"])
                self.assertEqual(receipt["reason"], "config_auth_rollouts_and_indexes_coupled")
                primary = Path(receipt["native_path"])
                self.assertTrue(primary.is_relative_to(root / "sessions"))
                self.assertEqual(job.main(["continue", str(first["run_id"]), "--brief", brief]), 0)
                second = newest()
                self.assertEqual(second["agent"]["native_launch"], receipt)
                boundary = datetime.fromisoformat(receipt["created_at"]) + policy.MAX_AGE
                with (mock.patch.object(policy, "utcnow", return_value=boundary),
                      self.assertRaisesRegex(SystemExit, "30-day retention boundary")):
                    job.main(["continue", str(second["run_id"]), "--brief", brief])
                self.assertEqual(len(self.starts()), 2)
            finally:
                for child in supervisors:
                    self.assertEqual(child.wait(timeout=25), 0)

        self.assertIn(str(sql / "state_*.sqlite*"), receipt["uncovered"])
        for name in ("auth.json", "config.toml", "hooks.json"):
            self.assertEqual((root / name).read_text(), f"synthetic {name}")
        for database in sql.glob("*.sqlite"):
            with closing(sqlite3.connect(database)) as db:
                self.assertEqual(db.execute("SELECT ref FROM content ORDER BY ref").fetchall(),
                                 [("external",), (receipt["session_ref"],), (receipt["session_ref"],)])
        def shared_bytes():
            return {path: path.read_bytes() for directory in (root, sql)
                    for path in directory.rglob("*") if path.is_file()}

        before = shared_bytes()

        # A separate, explicitly exclusive synthetic writer is a positive
        # control for the parent's byte deletion, not a real Codex route.
        allocated = datetime.now(UTC)
        ref = "synthetic-exclusive"
        store_id = self.native.allocate("codex", "0.178.0", "terminal", "test-control", now=allocated)
        with self.native.lease(store_id, harness="codex", version="0.178.0",
                               surface="terminal", owner_ref="test-control", now=allocated) as lease:
            subprocess.run(["codex", "exec"], cwd=self.root, input=f"SESSION:{ref}\n{brief}",
                           text=True, check=True, stdout=subprocess.DEVNULL,
                           env={**self.env, "CODEX_HOME": str(lease.path),
                                "CODEX_SQLITE_HOME": str(lease.path / "sqlite")},
                           pass_fds=(lease.fd,))
            binding = self.native.bind_observed(lease, ref)
            family = lease.path
            self.assertTrue((family / "session_index.jsonl").is_file())
            self.assertTrue((family / "sqlite" / "thread_history_1.sqlite").is_file())
            # Represent residual sidecars from an interrupted fake writer.
            for name in ("state_5.sqlite-wal", "state_5.sqlite-shm", "logs_2.sqlite-journal"):
                (family / "sqlite" / name).write_bytes(b"synthetic residual bytes")
            cutoff = datetime.fromtimestamp(binding.created_at, UTC) + policy.MAX_AGE
            self.assertEqual(self.native.sweep(self.con, now=cutoff, dry_run=True)["live_lease"], 1)
        self.assertEqual(self.native.sweep(self.con, now=cutoff - timedelta(microseconds=1)), {})
        self.assertEqual(self.native.sweep(self.con, now=cutoff), {"due": 1, "removed": 1})
        self.assertEqual(list(family.iterdir()), [])
        self.assertEqual(shared_bytes(), before)
        self.assertEqual(external.read_text(), "unrelated synthetic transcript")

    def test_codex_current_and_archive_lookup_fences(self):
        root = Path(self.env["CODEX_HOME"])
        archive = root / "archived_sessions"
        archive.mkdir(parents=True)
        now = datetime.now(UTC)
        ref = "synthetic-codex-ref"
        filename = f"rollout-{now:%Y-%m-%dT%H-%M-%S}-{ref}.jsonl"
        current = root / "sessions" / now.strftime("%Y/%m/%d") / filename
        current.parent.mkdir(parents=True)
        duplicate = root / "sessions" / (now + timedelta(days=1)).strftime("%Y/%m/%d") / filename
        duplicate.parent.mkdir(parents=True)
        archived = archive / filename
        metadata = {"type": "session_meta", "payload": {
            "id": ref, "timestamp": now.isoformat(), "cli_version": "0.178.0",
        }}
        content = json.dumps(metadata) + "\n"
        current.write_text(content)
        args = {"stores": None, "harness": "codex", "version": "0.178.0", "surface": "agent",
                "owner_ref": "1", "cwd": self.root, "env": self.env, "started_at": now, "now": now}

        def observe():
            with native_launch.prepare_launch(**args) as launch:
                return launch.evidence(ref, now=now)

        def resume(receipt):
            with native_launch.prepare_launch(**args, session_ref=ref, prior=receipt) as launch:
                return launch.evidence(ref, now=now)

        initial = observe()
        self.assertEqual(initial["created_at"], now.isoformat())
        self.assertEqual(initial["native_path"], str(current))
        self.assertEqual(resume(initial), initial)

        duplicate.write_text(content)
        self.assertEqual(observe()["reason"], "shared_evidence_unavailable")
        with self.assertRaisesRegex(native.StoreRefusal, "ambiguous_shared_reference"):
            resume(initial)
        duplicate.unlink()
        changed = {**metadata, "payload": {
            **metadata["payload"], "timestamp": (now + timedelta(seconds=1)).isoformat(),
        }}
        current.write_text(json.dumps(changed) + "\n")
        with self.assertRaisesRegex(native.StoreRefusal, "shared_session_identity_changed"):
            resume(initial)

        # A valid archive is no escape from malformed, mismatched or unsafe
        # current evidence. No other session's metadata can supply the clock.
        archived.write_text(content)
        for bad in ("[invalid JSON", json.dumps({**metadata, "payload": {
            **metadata["payload"], "id": "different-ref",
        }}), json.dumps({**metadata, "payload": {
            **metadata["payload"], "cli_version": "0.155.1",
        }})):
            current.write_text(bad + "\n")
            self.assertEqual(observe()["reason"], "shared_evidence_unavailable")
            with self.assertRaises(native.StoreRefusal):
                resume(initial)
        current.unlink()
        current.symlink_to(archived)
        self.assertEqual(observe()["reason"], "shared_evidence_unavailable")
        with self.assertRaisesRegex(native.StoreRefusal, "unsafe_native_artifact|shared_session_unverified"):
            resume(initial)
        current.unlink()

        # A moved rollout keeps its original birth, and ambiguous or oversized
        # archive fallback remains fail-closed when no current rollout exists.
        moved = resume(initial)
        self.assertEqual(moved["created_at"], initial["created_at"])
        self.assertEqual(moved["native_path"], str(archived))
        archive_duplicate = archive / f"rollout-{now:%Y-%m-%dT%H-%M}-59-{ref}.jsonl"
        if archive_duplicate == archived:
            archive_duplicate = archive / f"rollout-{now:%Y-%m-%dT%H-%M}-58-{ref}.jsonl"
        archive_duplicate.write_text(content)
        self.assertEqual(observe()["reason"], "shared_evidence_unavailable")
        with self.assertRaisesRegex(native.StoreRefusal, "ambiguous_shared_reference"):
            resume(initial)
        archive_duplicate.unlink()
        # A current search that runs out of budget cannot infer absence and
        # therefore cannot fall back to the valid archive.
        for n in range(native_launch._MAX_CANDIDATES + 1):
            (current.parent / f"unrelated-{n}.jsonl").touch()
        self.assertEqual(observe()["reason"], "shared_evidence_unavailable")
        with self.assertRaisesRegex(native.StoreRefusal, "shared_lookup_budget"):
            resume(initial)
        for n in range(native_launch._MAX_CANDIDATES + 1):
            (current.parent / f"unrelated-{n}.jsonl").unlink()
        for n in range(native_launch._MAX_CANDIDATES):
            (archive / f"unrelated-{n}.jsonl").touch()
        self.assertEqual(observe()["reason"], "shared_evidence_unavailable")
        with self.assertRaisesRegex(native.StoreRefusal, "shared_lookup_budget"):
            resume(initial)
        self.assertEqual(resume(moved)["created_at"], initial["created_at"])

    def test_kimi_detached_lookup_and_continuation_across_many_workspaces(self):
        sessions = Path(self.env["KIMI_CODE_HOME"]) / "sessions"
        sessions.mkdir(parents=True)
        for n in range(4097):
            (sessions / f"wd_unrelated_{n:012x}").mkdir()
        unrelated = sessions / "wd_unrelated_000000000000" / "session_other" / "state.json"
        unrelated.parent.mkdir()
        unrelated.write_text("unrelated invalid metadata must never be opened")
        ref = "session_1234abcd"
        first = self.finished(self.launch(f"SESSION:{ref}\nRESULT:first", harness="kimi"))
        receipt = first["agent"]["native_launch"]
        self.assertEqual(receipt["version"], "2.5.3")
        self.assertEqual(receipt["session_ref"], ref)
        self.assertIsNotNone(receipt["created_at"], receipt)
        path = Path(receipt["native_path"])
        original = json.loads(path.read_text())
        self.assertEqual(original["cwd"], self.starts()[0]["cwd"])
        self.assertEqual(path.parent.name, ref)
        self.assertRegex(path.parent.parent.name, r"^wd_agent-\d+_[0-9a-f]{12}$")
        continued = self.finished(self.continue_run(first, "RESULT:continued"))
        self.assertEqual(continued["agent"]["native_launch"], receipt)
        self.assertEqual(len(self.starts()), 2)

        duplicate = sessions / "wd_conflicting_ffffffffffff" / ref / "state.json"
        duplicate.parent.mkdir(parents=True)
        duplicate.write_text(json.dumps({**original, "createdAt": original["createdAt"] - 1000}))
        denied = self.cli("continue", str(continued["run_id"]), "--brief", "RESULT:no")
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("ambiguous_shared_reference", denied.stderr)
        self.assertEqual(len(self.starts()), 2)
        duplicate.unlink()
        duplicate.parent.rmdir()
        duplicate.parent.parent.rmdir()

        path.write_text(json.dumps({**original, "createdAt": original["createdAt"] + 1000}))
        denied = self.cli("continue", str(continued["run_id"]), "--brief", "RESULT:no")
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("shared_session_identity_changed", denied.stderr)
        self.assertEqual(len(self.starts()), 2)
        path.write_text(json.dumps({**original, "cwd": str(self.root / "other")}))
        denied = self.cli("continue", str(continued["run_id"]), "--brief", "RESULT:no")
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("unverified_native_birth", denied.stderr)
        self.assertEqual(len(self.starts()), 2)
        self.assertEqual(unrelated.read_text(), "unrelated invalid metadata must never be opened")

    def test_malformed_shared_metadata_preserves_result_and_refuses_resume(self):
        for harness, malformed in (("claude", "1"), ("kimi", "clock")):
            with self.subTest(harness=harness):
                before = len(self.starts())
                first = self.finished(self.launch(f"MALFORMED:{malformed}\nRESULT:valid result", harness=harness))
                self.assertEqual(first["state"], "done")
                self.assertEqual(self.store.result(first["run_id"], 1)["text"], "valid result")
                self.assertIn("Result: 12 bytes", self.wake(first))
                receipt = first["agent"]["native_launch"]
                self.assertEqual(receipt["reason"], "shared_evidence_unavailable")
                self.assertIsNone(receipt["created_at"])
                refused = self.cli("continue", str(first["run_id"]), "--brief", "RESULT:no")
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("shared_session_unverified", refused.stderr)
                self.assertEqual(len(self.starts()), before + 1)

    def test_fresh_agent_cannot_pass_resume_argument(self):
        with mock.patch.object(job, "_api") as api, self.assertRaises(SystemExit) as refused:
            job._launch_agent(argparse.Namespace(timeout=None), harness="claude", model="model-x",
                              effort=None, base_commit=self.base, branch=None, label="synthetic",
                              resume_session="old-session")
        self.assertIn("authenticated continuation", str(refused.exception))
        api.assert_not_called()

    def test_reissued_agent_id_does_not_inherit_removed_store(self):
        run_id = self.newest_id() + 1
        owner = str(run_id)
        old_identity = native.agent_owner_ref(run_id, 1, "old-registration")
        birth = datetime.now(UTC) - timedelta(days=31)
        receipts = []
        for index_owner, ref in ((owner, "legacy-ref"), (old_identity, "old-ref")):
            store_id = self.native.allocate("claude", "2.1.383", "agent", index_owner, now=birth)
            with self.native.lease(store_id, harness="claude", version="2.1.383",
                                   surface="agent", owner_ref=index_owner, now=birth) as lease:
                path = lease.path / "projects" / "synthetic" / f"{ref}.jsonl"
                path.parent.mkdir(parents=True)
                path.write_text(json.dumps({"sessionId": ref, "timestamp": birth.isoformat(),
                                            "version": "2.1.383"}) + "\n")
                self.native.bind(lease, ref, path, created_at=birth, now=birth)
            receipts.append((index_owner, store_id, ref))
        self.assertEqual(self.native.sweep(self.con, now=datetime.now(UTC)), {"due": 2, "removed": 2})
        # Exercise the v3 -> v4 index upgrade on real persisted tombstones.
        with closing(sqlite3.connect(self.native.index)) as index:
            index.execute("DROP INDEX stores_owner")
            index.execute("PRAGMA user_version=3")
            index.commit()
        first = self.finished(self.launch("RESULT:new registration", harness="claude"))
        self.assertEqual(first["run_id"], run_id)
        self.assertEqual(first["state"], "done")
        origin = self.store.native_origin(run_id, 1)
        self.assertNotEqual(origin["ownership_ref"], old_identity)
        second = self.finished(self.continue_run(first, "RESULT:new continuation"))
        self.assertEqual(second["agent"]["native_launch"], first["agent"]["native_launch"])
        for index_owner, store_id, ref in receipts:
            binding = self.native.binding("claude", "agent", index_owner)
            self.assertEqual((binding.store_id, binding.status), (store_id, "removed"))
            for identity, reason in ((old_identity, "session_retired"),
                                     (origin["ownership_ref"], "legacy_owner_unverified")):
                with self.assertRaisesRegex(native.StoreRefusal, reason), native_launch.prepare_launch(
                    stores=self.native, harness="claude", version="2.1.383", surface="agent",
                    owner_ref=owner, ownership_ref=identity, cwd=self.root, env=self.env,
                    started_at=birth, session_ref=ref, now=birth + timedelta(days=1),
                ):
                    self.fail("an old or uncertain resume was admitted")
        self.assertTrue(self.config.is_file() and self.unrelated.is_file())
        with self.native._index() as index:
            index.executemany(
                "INSERT INTO stores(store_id,instance_id,harness,version,surface,owner_ref,allocated_at,created_at,device,inode,status) "
                "VALUES(?,?,'claude','2.1.383','agent',?,?,?,0,0,'removed')",
                ((f"{n:032x}", self.native.state.instance_id, f"history-{n}", birth.timestamp(), birth.timestamp())
                 for n in range(50000)),
            )
            index.commit()
            plan = index.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM stores INDEXED BY stores_owner WHERE surface=? AND owner_ref=? LIMIT 2",
                ("agent", old_identity),
            ).fetchall()
            self.assertTrue(any("SEARCH" in row[3] and "stores_owner" in row[3] for row in plan))
            steps = 0

            def tick():
                nonlocal steps
                steps += 1
                return 0

            index.set_progress_handler(tick, 1)
            try:
                index.execute(
                    "SELECT * FROM stores INDEXED BY stores_owner WHERE surface=? AND owner_ref=? LIMIT 2",
                    ("agent", old_identity),
                ).fetchall()
            finally:
                index.set_progress_handler(None, 0)
            self.assertLess(steps, 100)
        self.assertEqual(self.native.binding("claude", "agent", old_identity).status, "removed")

    def test_supported_job_harnesses_capture_shared_evidence_and_keep_original_owner(
        self,
    ):
        for harness in ("claude", "codex", "kimi", "opencode"):
            with self.subTest(harness=harness):
                first = self.finished(self.launch("RESULT:first", harness=harness))
                receipt = first["agent"]["native_launch"]
                self.assertEqual(receipt["mode"], "shared")
                self.assertEqual(receipt["owner_ref"], str(first["run_id"]))
                self.assertEqual(receipt["session_ref"], first["agent"]["session_ref"])
                self.assertIsNone(receipt["store_id"])
                self.assertTrue(receipt["uncovered"])
                if harness != "opencode":
                    self.assertTrue(Path(receipt["native_path"]).is_file(), receipt)
                    self.assertIsNotNone(receipt["created_at"])
                else:
                    self.assertIsNone(receipt["created_at"])
                    self.assertIn(self.env["OPENCODE_DB"], receipt["uncovered"])
                second = self.finished(self.continue_run(first, "RESULT:second"))
                again = second["agent"]["native_launch"]
                self.assertEqual(again["owner_ref"], receipt["owner_ref"])
                self.assertEqual(again["created_at"], receipt["created_at"])
                self.assertEqual(again["session_ref"], receipt["session_ref"])
                self.assertEqual(again["native_path"], receipt["native_path"])
                self.con.execute(
                    "UPDATE runs SET started_at=datetime('now','-30 days'),created_at=datetime('now','-30 days') WHERE run_id=?",
                    (first["run_id"],),
                )
                self.con.commit()
                denied = self.cli(
                    "continue", str(second["run_id"]), "--brief", "expired"
                )
                self.assertNotEqual(denied.returncode, 0)
                self.assertIn("30-day retention boundary", denied.stderr)
                self.assertIsNone(
                    self.native.binding(harness, "agent", str(first["run_id"]))
                )
                if receipt["native_path"]:
                    self.assertTrue(Path(receipt["native_path"]).exists())
        self.assertEqual(
            self.config.read_text(), "synthetic auth and configuration sentinel"
        )
        self.assertEqual(self.unrelated.read_text(), "unrelated synthetic transcript")

    def test_private_route_contract_through_job_supervisor(self):
        self._private_route_contract("codex", "CODEX_HOME", "thr-stub")

    def test_kimi_private_route_contract_through_job_supervisor(self):
        self._private_route_contract("kimi", "KIMI_CODE_HOME", "session_stub")

    def _private_route_contract(self, harness, home_variable, ref_prefix):
        """Inject a *synthetic* storage-only capability into the real job path.

        The fixture's writer uses the projected home exclusively for session
        data. Neither real CLI offers this property for its home override.
        """
        threads = []
        prepare = native_launch.prepare_launch
        shared_home = Path(self.env[home_variable])
        shared_home.mkdir(parents=True)
        shared_files = {
            shared_home / "config.toml": b"synthetic provider and credentials",
            shared_home / "skills" / "managed" / "SKILL.md": b"synthetic skill",
            shared_home / "sessions" / "other-project" / "wire.jsonl": b"unrelated transcript",
        }
        for path, content in shared_files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)

        def test_route(path, env):
            return {**env, home_variable: str(path)}

        def prepare_synthetic(**kwargs):
            return prepare(**kwargs, route=test_route)

        def detach(jobdir):
            thread = threading.Thread(target=job.supervise, args=(jobdir,))
            threads.append(thread)
            thread.start()

        def launch(brief, continues=None, ref=None, timeout=None):
            args = argparse.Namespace(brief=brief, brief_file=None, timeout=timeout)
            code = job._launch_agent(
                args,
                harness=harness,
                model="model-x",
                effort=None,
                base_commit=self.base,
                branch=None,
                label="synthetic",
                continues=continues,
                resume_session=ref,
            )
            self.assertEqual(code, 0)
            return job._api("GET", "/_sc/runs")["runs"][0]

        with (
            mock.patch.dict(os.environ, self.env, clear=True),
            mock.patch.object(
                native_launch, "prepare_launch", side_effect=prepare_synthetic
            ),
            mock.patch.object(job, "_detach_supervisor", side_effect=detach),
        ):
            try:
                root = launch("SLEEP:2\nRESULT:first")
                owner = self.store.native_origin(root["run_id"], 1)["ownership_ref"]
                binding = self.native.binding(harness, "agent", owner)
                self.assertIsNotNone(binding)
                self.assertEqual(
                    self.native.sweep(
                        self.con,
                        now=datetime.now(UTC) + policy.MAX_AGE,
                        dry_run=True,
                    )["live_lease"],
                    1,
                )
                self.assertEqual(
                    self.native.sweep(
                        self.con, now=datetime.now(UTC) + policy.MAX_AGE
                    )["live_lease"],
                    1,
                )
                first = self.finished(root)
                receipt = first["agent"]["native_launch"]
                self.assertEqual(receipt["mode"], "owned")
                self.assertIsNone(receipt["reason"], receipt)
                self.assertEqual(receipt["store_id"], binding.store_id)
                birth = datetime.fromisoformat(receipt["created_at"])
                primary = Path(receipt["native_path"])
                self.assertTrue(primary.exists())
                family = self.native.root / binding.store_id
                if harness == "kimi":
                    self.assertEqual(
                        (primary.parent / "messages.jsonl").read_bytes(),
                        b"synthetic transcript",
                    )
                second = self.finished(
                    launch("RESULT:again", first["run_id"], receipt["session_ref"])
                )
                again = second["agent"]["native_launch"]
                self.assertEqual(again["store_id"], receipt["store_id"])
                self.assertEqual(again["owner_ref"], receipt["owner_ref"])
                self.assertEqual(again["created_at"], receipt["created_at"])
                self.assertEqual(
                    self.native.sweep(
                        self.con, now=birth + policy.MAX_AGE - timedelta(microseconds=1)
                    ),
                    {},
                )
                self.assertEqual(
                    self.native.sweep(self.con, now=birth + policy.MAX_AGE),
                    {"due": 1, "removed": 1},
                )
                self.assertFalse(primary.exists())
                self.assertEqual(list(family.iterdir()), [])
                for path, content in shared_files.items():
                    self.assertEqual(path.read_bytes(), content)
                self.assertTrue(self.config.exists())
                self.assertTrue(self.unrelated.exists())
                self.assertEqual(
                    self.native.binding(harness, "agent", owner).status,
                    "removed",
                )
                with self.assertRaises(SystemExit) as refused:
                    launch("RESULT:expired", second["run_id"], receipt["session_ref"])
                self.assertIn("session_retired", str(refused.exception))
                failed = self.finished(
                    launch(f"SESSION:{ref_prefix}-failure\nEXIT:3\nNORESULT:1")
                )
                self.assertEqual(failed["state"], "failed")
                self.assertIsNone(failed["agent"]["native_launch"]["reason"])
                expired = self.finished(
                    launch(f"SESSION:{ref_prefix}-timeout\nSLEEP:30", timeout=1)
                )
                self.assertEqual(expired["state"], "timeout")
                recovered = expired["agent"]["native_launch"]
                self.assertEqual(recovered["session_ref"], f"{ref_prefix}-timeout")
                self.assertIsNone(recovered["reason"])
                self.assertTrue(Path(recovered["native_path"]).exists())
            finally:
                for thread in threads:
                    thread.join(timeout=25)
                    self.assertFalse(thread.is_alive())

    def test_kimi_shared_family_does_not_acquire_deletion_authority(self):
        first = self.finished(self.launch("RESULT:first", harness="kimi"))
        receipt = first["agent"]["native_launch"]
        self.assertEqual(receipt["version"], "2.5.3")
        self.assertEqual(receipt["mode"], "shared")
        self.assertIsNone(receipt["store_id"])
        birth = datetime.fromisoformat(receipt["created_at"])
        primary = Path(receipt["native_path"])
        home = Path(self.env["KIMI_CODE_HOME"])
        sentinels = {
            home / "credentials" / "sentinel.json": b"synthetic credential",
            home / "config.toml": b"synthetic configuration",
            home / "skills" / "managed" / "SKILL.md": b"synthetic managed skill",
            home / "session_index.jsonl": b"synthetic shared index",
            home / "sessions" / "wd_other" / "session_other" / "wire.jsonl": b"unrelated history",
        }
        for path, content in sentinels.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        second = self.finished(self.continue_run(first, "RESULT:second"))
        self.assertEqual(second["agent"]["native_launch"], receipt)
        sentinels[primary] = primary.read_bytes()
        messages = primary.parent / "messages.jsonl"
        sentinels[messages] = messages.read_bytes()

        origin = self.store.native_origin(first["run_id"], 1)
        self.assertIsNone(self.native.binding("kimi", "agent", origin["ownership_ref"]))
        expires = birth + policy.MAX_AGE
        self.assertEqual(self.native.sweep(self.con, now=expires), {})
        self.assertEqual(
            native.legacy_deferrals(
                self.con, self.native, now=expires + timedelta(seconds=1)
            ),
            {"kimi_agent_missing_provenance": 1},
        )
        for path, content in sentinels.items():
            self.assertEqual(path.read_bytes(), content)

        # Native removal and the existing lineage admission cutoff are
        # independent. Advancing the ledger clock must still refuse resume.
        self.con.execute(
            "UPDATE runs SET started_at=datetime('now','-30 days'),created_at=datetime('now','-30 days') WHERE run_id=?",
            (first["run_id"],),
        )
        self.con.commit()
        denied = self.cli("continue", str(second["run_id"]), "--brief", "expired")
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("30-day retention boundary", denied.stderr)
        self.assertEqual(len(self.starts()), 2)

    def test_tracked_shared_resume_refuses_a_missing_exact_artifact(self):
        first = self.finished(self.launch("RESULT:first", harness="claude"))
        receipt = first["agent"]["native_launch"]
        primary = Path(receipt["native_path"])
        primary.unlink()
        before = len(self.starts())
        denied = self.cli("continue", str(first["run_id"]), "--brief", "missing")
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("shared_session_identity_changed", denied.stderr)
        self.assertEqual(len(self.starts()), before)

    def test_resume_reporting_another_native_ref_fails(self):
        first = self.finished(self.launch("RESULT:first", harness="kimi"))
        original = first["agent"]["native_launch"]
        second = self.finished(
            self.continue_run(first, "SESSION:session_different\nRESULT:other")
        )
        self.assertEqual(second["state"], "failed")
        self.assertIsNone(second["agent"]["session_ref"])
        self.assertEqual(
            second["agent"]["native_launch"]["reason"], "session_identity_mismatch"
        )
        self.assertTrue(Path(original["native_path"]).exists())

    def test_startup_signal_during_version_probe_prevents_harness_spawn(self):
        marker = Path(self.temp.name) / "version-probe-pid"
        with subprocess.Popen(
            [
                sys.executable,
                str(Path(job.__file__)),
                "agent",
                "--harness",
                "codex",
                "--model",
                "model-x",
                "--brief",
                "RESULT:must not launch",
            ],
            cwd=self.root,
            env={**self.env, "STUB_VERSION_WAIT": str(marker)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as caller:
            wait_for(marker.is_file)
            row = self.store.get(self.newest_id())
            self.assertTrue(
                runs.process_alive(
                    row["supervisor_pid"], row["supervisor_start_ticks"], row["boot_id"]
                )
            )
            os.kill(row["supervisor_pid"], signal.SIGTERM)
            _, stderr = caller.communicate(timeout=10)
            self.assertNotEqual(caller.returncode, 0)
            self.assertIn(b"startup cancelled before harness spawn", stderr)
        terminal = self.finished(row)
        self.assertEqual(terminal["exit_code"], -signal.SIGTERM)
        self.assertIsNone(terminal["agent"]["session_ref"])
        self.assertEqual(self.starts(), [])
        self.assert_gone(int(marker.read_text()), row["supervisor_pid"])

    def test_oversized_version_probe_does_not_prevent_actual_launch(self):
        self.env["STUB_VERSION_FLOOD"] = "1"
        row = self.finished(self.launch("RESULT:still launched", harness="codex"))
        self.assertEqual(row["state"], "done")
        self.assertIsNone(row["agent"]["native_launch"]["version"])
        self.assertEqual(len(self.starts()), 1)
        self.assertLess(Path(row["evidence_path"]).stat().st_size, 4096)

    def test_combined_agent_evidence_expiry_preserves_native_origin(self):
        # This test is also runnable on the combined archive before the
        # sibling evidence-retention changes have landed in this branch.
        try:
            import agent_evidence_retention as retention
        except ModuleNotFoundError as exc:
            if exc.name != "agent_evidence_retention":
                raise
            self.skipTest("sibling evidence-retention changes are not in this tree")
        rows = []
        origins = {}
        for harness in ("claude", "codex", "kimi", "opencode"):
            first = self.finished(self.launch("RESULT:first", harness=harness))
            second = self.finished(self.continue_run(first, "RESULT:continued"))
            for row in (first, second):
                self.assertEqual(row["state"], "done")
                self.assert_gone(row["pid"], row["supervisor_pid"])
                rows.append(row)
                origins[row["run_id"]] = self.store.native_origin(row["run_id"], 1)
                self.assertEqual(origins[row["run_id"]]["run_id"], first["run_id"])
                self.assertEqual(
                    origins[row["run_id"]]["session_ref"], first["agent"]["session_ref"]
                )
                self.assertEqual(
                    origins[row["run_id"]]["native_launch"],
                    first["agent"]["native_launch"],
                )
        unrelated = self.finished(self.start_job("printf unrelated"))
        self.assert_gone(unrelated["pid"], unrelated["supervisor_pid"])
        unrelated_log = Path(unrelated["evidence_path"])
        unrelated_body = self.wake_bodies(unrelated)
        saved = {}
        expected_files = 0
        for row in rows:
            path = Path(row["evidence_path"]).parent
            names = {"brief.md", "log", "stderr.log", "result.md"}
            if row["agent"]["harness"] == "codex":
                names.add("last-message.md")
            self.assertTrue(all((path / name).is_file() for name in names))
            expected_files += len(names)
            (path / "unrelated.txt").write_text("synthetic unrelated file")
            if "last-message.md" not in names:
                (path / "last-message.md").write_text("not owned by this adapter")
            saved[row["run_id"]] = (
                self.store.get(row["run_id"], 1),
                names,
                {p.name: p.read_bytes() for p in path.iterdir() if p.name not in names},
            )
        now = datetime.now(UTC) + timedelta(days=31)
        counts = retention.run_batch(self.con, self.engine, now=now)
        self.assertEqual(counts["files"], expected_files, counts)
        self.assertEqual(counts["wake_bodies"], 2 * len(rows), counts)
        self.assertEqual((counts["unsafe"], counts["deferred"]), (0, 0), counts)
        for row in rows:
            rid = row["run_id"]
            previous, names, preserved = saved[rid]
            path = Path(row["evidence_path"]).parent
            self.assertFalse(any((path / name).exists() for name in names))
            self.assertEqual(
                {p.name: p.read_bytes() for p in path.iterdir()}, preserved
            )
            self.assertEqual(self.store.get(rid, 1), previous)
            self.assertEqual(self.store.native_origin(rid, 1), origins[rid])
            self.assertFalse(self.store.result(rid, 1)["available"])
            for table, link in (
                ("shell_messages", "inbox_message_id"),
                ("wake_message", "message_id"),
            ):
                body = self.con.execute(
                    f"SELECT body FROM {table} WHERE message_id=?", (row[link],)
                ).fetchone()[0]
                self.assertIn(policy.EXPIRED_BODY, body)
            if row["agent"]["native_launch"]["native_path"]:
                self.assertTrue(
                    Path(row["agent"]["native_launch"]["native_path"]).exists()
                )
        self.assertEqual(unrelated_log.read_text(), "unrelated")
        self.assertEqual(self.wake_bodies(unrelated), unrelated_body)
        self.assertTrue(self.config.is_file() and self.unrelated.is_file())
        self.assertTrue(Path(self.env["OPENCODE_DB"]).is_file())
        again = retention.run_batch(self.con, self.engine, now=now)
        self.assertEqual((again["files"], again["wake_bodies"]), (0, 0))
        with (
            mock.patch.object(policy, "utcnow", return_value=now),
            self.assertRaisesRegex(ValueError, "30-day retention boundary"),
        ):
            self.store._continued(
                1,
                {
                    "continues_run_id": rows[-1]["run_id"],
                    "harness": "opencode",
                    "requested_model": "model-x",
                },
                frozenset(),
            )


@pytest.mark.parametrize(
    "legacy", ["0304_conversation_retention.sql", "0305_run_inbox_ownership_index.sql"]
)
def test_native_launch_migration_upgrade(tmp_path, legacy):
    migration.validate_unique_numbers(MIGRATIONS)
    if not (MIGRATIONS / legacy).exists():
        pytest.skip("sibling evidence-retention migration is not in this tree")
    with closing(sqlite3.connect(":memory:")) as con:
        con.row_factory = sqlite3.Row
        apply_schema(con, through=legacy)
        con.execute("INSERT INTO users(user_id,username) VALUES(1,'synthetic')")
        con.execute(
            "INSERT INTO shells(shell_id,user_id,display_name,shortname,flavor,system_prompt) VALUES(1,1,'Synthetic','synthetic','dev','fixture')"
        )
        con.commit()
        store = runs.RunStore(con, tmp_path / "engine")
        prior = store.register(1, agent_payload("legacy"))
        migrate.applied_set(con)
        con.executemany(
            "INSERT INTO schema_migrations(filename) VALUES(?)",
            ((p.name,) for p in MIGRATIONS.glob("*.sql") if p.name <= legacy),
        )
        con.commit()
        target = "0306_agent_native_launch.sql"
        pending = [path for path in migrate.pending(con) if path.name <= target]
        expected = (
            ["0305_run_inbox_ownership_index.sql"]
            if legacy < "0305_run_inbox_ownership_index.sql"
            and (MIGRATIONS / "0305_run_inbox_ownership_index.sql").exists()
            else []
        )
        expected.append(target)
        assert [p.name for p in pending] == expected
        for path in pending:
            migrate.apply(con, path)
        assert all(path.name > target for path in migrate.pending(con))
        assert store.get(prior["run_id"], 1) == prior
        assert (
            con.execute("SELECT native_launch_json FROM run_agents").fetchone()[0]
            is None
        )
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []


def test_observed_version_unknown_binary_and_stderr(tmp_path):
    probe = tmp_path / "version"
    probe.write_text(
        f"#!{sys.executable}\nimport sys\nprint('codex-cli 0.178.0', file=sys.stderr)\n"
    )
    probe.chmod(0o700)
    assert (
        native_launch.observed_version("codex", str(probe), os.environ, tmp_path)
        == "0.178.0"
    )
    assert (
        native_launch.observed_version("unsupported", str(probe), os.environ, tmp_path)
        is None
    )


def test_observed_version_times_out_without_waiting_for_silent_probe(
    tmp_path, monkeypatch
):
    probe = tmp_path / "slow-version"
    probe.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
    probe.chmod(0o700)
    monkeypatch.setattr(native_launch, "_VERSION_TIMEOUT", 0.1)
    started = time.monotonic()
    assert (
        native_launch.observed_version("codex", str(probe), os.environ, tmp_path)
        is None
    )
    assert time.monotonic() - started < 5


def test_vibe_route_and_subprocess_lease(tmp_path):
    state = tmp_path / "instance"
    state.mkdir(mode=0o700)
    stores = native.NativeStores(instance_state.InstanceState("synthetic", state))
    now = datetime.now(UTC)
    env = {**os.environ, "STUB_NATIVE_STORAGE": "1", "HOME": str(tmp_path)}
    with native_launch.prepare_launch(
        stores=stores,
        harness="vibe",
        version="2.22.0",
        surface="terminal",
        owner_ref="vibe-launch",
        cwd=tmp_path,
        env=env,
        started_at=now,
        route=VIBE_ROUTE,
    ) as launch:
        child = subprocess.Popen(
            [sys.executable, str(STUBS / "stub_harness.py"), "vibe"],
            cwd=tmp_path,
            env={**launch.env, "STUB_RECORD": str(tmp_path / "starts")},
            pass_fds=launch.pass_fds,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        child.communicate(b"RESULT:vibe\n", timeout=10)
        assert child.returncode == 0
        receipt = launch.evidence(None)
        assert receipt["session_ref"] == "vibe-stub-0001"
        assert receipt["reason"] is None
        assert Path(receipt["native_path"]).name == "meta.json"
        store_id = receipt["store_id"]
        # The inherited descriptor continues to fence after the owner closes.
        lingering = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(20)"],
            pass_fds=launch.pass_fds,
        )
    try:
        with (
            pytest.raises(native.StoreRefusal, match="live_lease"),
            stores.lease(
                store_id,
                harness="vibe",
                version="2.22.0",
                surface="terminal",
                owner_ref="vibe-launch",
                session_ref=receipt["session_ref"],
                now=now,
            ),
        ):
            pytest.fail("an inherited writer lease was lost")
        birth = datetime.fromisoformat(receipt["created_at"])
        with closing(sqlite3.connect(":memory:")) as engine:
            apply_schema(engine)
            assert stores.sweep(
                engine, now=birth + policy.MAX_AGE, dry_run=True
            )["live_lease"] == 1
    finally:
        lingering.terminate()
        lingering.wait(timeout=10)
    with native_launch.prepare_launch(
        stores=stores,
        harness="vibe",
        version="2.22.0",
        surface="terminal",
        owner_ref="vibe-launch",
        cwd=tmp_path,
        env=env,
        started_at=now,
        session_ref=receipt["session_ref"],
        prior=receipt,
        route=VIBE_ROUTE,
    ) as launch:
        assert (
            launch.evidence(receipt["session_ref"])["created_at"]
            == receipt["created_at"]
        )
    unrelated = tmp_path / "vibe-config.toml"
    unrelated.write_text("synthetic configuration")
    birth = datetime.fromisoformat(receipt["created_at"])
    with closing(sqlite3.connect(":memory:")) as engine:
        apply_schema(engine)
        assert (
            stores.sweep(engine, now=birth + policy.MAX_AGE - timedelta(microseconds=1))
            == {}
        )
        assert stores.sweep(engine, now=birth + policy.MAX_AGE) == {
            "due": 1,
            "removed": 1,
        }
    assert unrelated.read_text() == "synthetic configuration"
    assert not Path(receipt["native_path"]).exists()


def test_recover_unbound_launch_through_fresh_helper(tmp_path):
    state = tmp_path / "instance"
    state.mkdir(mode=0o700)
    identity = instance_state.InstanceState("synthetic", state)
    stores = native.NativeStores(identity)
    # A previous owner crashed after creating the zero-byte legacy index.
    # The parent publication protocol permits fresh initialization here.
    stores.root.mkdir(mode=0o700)
    stores.index.touch(mode=0o600)
    now = datetime.now(UTC)
    env = {
        **os.environ,
        "STUB_NATIVE_STORAGE": "1",
        "HOME": str(tmp_path),
        "STUB_RECORD": str(tmp_path / "starts"),
    }
    with native_launch.prepare_launch(
        stores=stores,
        harness="vibe",
        version="2.22.0",
        surface="terminal",
        owner_ref="crashed",
        cwd=tmp_path,
        env=env,
        started_at=now,
        route=VIBE_ROUTE,
    ) as launch:
        subprocess.run(
            [sys.executable, str(STUBS / "stub_harness.py"), "vibe"],
            cwd=tmp_path,
            env=launch.env,
            pass_fds=launch.pass_fds,
            input=b"RESULT:before crash",
            capture_output=True,
            check=True,
        )
        store_id = launch.lease.store_id
        # Simulate the supervisor disappearing before evidence was bound.
    restarted = native.NativeStores(identity)
    assert restarted.binding("vibe", "terminal", "crashed").session_ref is None
    with native_launch.prepare_launch(
        stores=restarted,
        harness="vibe",
        version="2.22.0",
        surface="terminal",
        owner_ref="crashed",
        cwd=tmp_path,
        env=env,
        started_at=now,
        session_ref="vibe-stub-0001",
        route=VIBE_ROUTE,
    ) as launch:
        receipt = launch.evidence("vibe-stub-0001")
        assert receipt["store_id"] == store_id
        birth = datetime.fromisoformat(receipt["created_at"])
        assert now <= birth <= datetime.now(UTC)
    with (
        pytest.raises(native.StoreRefusal, match="session_retired"),
        native_launch.prepare_launch(
            stores=restarted,
            harness="vibe",
            version="2.22.0",
            surface="terminal",
            owner_ref="crashed",
            cwd=tmp_path,
            env=env,
            started_at=now,
            session_ref="vibe-stub-0001",
            prior=receipt,
            route=VIBE_ROUTE,
            now=birth + policy.MAX_AGE,
        ),
    ):
        pytest.fail("recovered age was refreshed")
