"""Launch ownership through real job verbs and synthetic native writers only."""

from __future__ import annotations

import argparse
import os
import sqlite3
import subprocess
import sys
import threading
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
import native_launch
import native_session_retention as native
from job_agent_fixtures import STUBS, DelegationCase
from test_conversation_schema import apply_schema

VIBE_ROUTE = partial(
    native_launch.vibe_session_route, session_prefix="session", enabled=True
)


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
        """Inject a *synthetic* storage-only capability into the real job path.

        The real Codex launch cannot use this projection because CODEX_HOME also
        contains login/config. The fixture has no native auth/config at all.
        """
        threads = []
        prepare = native_launch.prepare_launch

        def test_route(path, env):
            return {**env, "CODEX_HOME": str(path)}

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
                harness="codex",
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
                binding = self.native.binding("codex", "agent", str(root["run_id"]))
                self.assertIsNotNone(binding)
                self.assertEqual(
                    self.native.sweep(
                        self.con,
                        now=datetime.now(UTC) + policy.MAX_AGE,
                        dry_run=True,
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
                self.assertTrue(self.config.exists())
                self.assertTrue(self.unrelated.exists())
                self.assertEqual(
                    self.native.binding("codex", "agent", str(root["run_id"])).status,
                    "removed",
                )
                with self.assertRaises(SystemExit) as refused:
                    launch("RESULT:expired", second["run_id"], receipt["session_ref"])
                self.assertIn("session_retired", str(refused.exception))
                failed = self.finished(
                    launch("SESSION:thr-stub-failure\nEXIT:3\nNORESULT:1")
                )
                self.assertEqual(failed["state"], "failed")
                self.assertIsNone(failed["agent"]["native_launch"]["reason"])
                expired = self.finished(
                    launch("SESSION:thr-stub-timeout\nSLEEP:30", timeout=1)
                )
                self.assertEqual(expired["state"], "timeout")
                recovered = expired["agent"]["native_launch"]
                self.assertEqual(recovered["session_ref"], "thr-stub-timeout")
                self.assertIsNone(recovered["reason"])
                self.assertTrue(Path(recovered["native_path"]).exists())
            finally:
                for thread in threads:
                    thread.join(timeout=25)
                    self.assertFalse(thread.is_alive())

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
